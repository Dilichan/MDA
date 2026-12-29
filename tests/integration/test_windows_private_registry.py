"""Actual pre-resume registry sealing of newly owned native media profiles.

An API-returned HKEY, independently matched to the exact child token, supplies
the observed NT name to the native attacker. No HKCU path is constructed or
searched. API-bootstrap denial inside LPAC is recorded separately, never used
as the mutation-denial oracle. All profiles and keys belong to this scenario.

DeleteAppContainerProfile follows REG_LINK (raw feasibility 05.11: profile A's
link deleted profile B's root). A production deletion hook never removes a
link first: the real call must meet its actual inventory. Only test cleanup,
after assertions, deletes the link itself by its OPEN_LINK handle and then the
own retained profile.
"""
from __future__ import annotations

import ctypes
import hashlib
import json
import os
import subprocess
import sys
import uuid
from contextlib import contextmanager
from ctypes import wintypes
from pathlib import Path

import pytest

from mediadl.utils import paths
from tests.integration.test_windows_atomic_job import CREATOR, KernelOracle
from tests.integration.test_windows_atomic_job import selected_sources as selected_sources
from tests.integration.test_windows_media_identity import file_grant, parse_access
from tests.integration.test_windows_media_sandbox import media as media
from tests.integration.test_windows_media_sandbox import pilot as pilot
from tests.integration.test_windows_profile_lifecycle import (
    output_security_text,
    profile_directory,
    registry_fatal_creator,
)
from tests.integration.test_windows_profile_lifecycle import profile_case as profile_case
from tests.integration.test_windows_remux_sandbox import (
    copy_arguments,
    decoded_payload,
    mp4_atoms,
    spawn_remux,
    vendor_ffmpeg,
)
from tests.integration.windows_native_oracle import compile_native_oracle

ROOT = Path(__file__).resolve().parents[2]
# Receipts of the registry-retention package; earlier private-registry receipts
# in windows-resource-boundary-20261104 remain unchanged historical evidence.
EVIDENCE = ROOT / "Windows/work/windows-registry-retention-20261106"
STATUS_KEY_DELETED = 0xC000017C
ALREADY_EXISTS = 0x800700B7
pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="native Windows private registry")


class UnicodeName(ctypes.Structure):
    _fields_ = [("length", wintypes.USHORT), ("maximum", wintypes.USHORT), ("buffer", wintypes.LPWSTR)]


class ObjectAttributes(ctypes.Structure):
    _fields_ = [("length", wintypes.ULONG), ("root", wintypes.HANDLE), ("name", ctypes.POINTER(UnicodeName)),
               ("attributes", wintypes.ULONG), ("security", wintypes.LPVOID), ("quality", wintypes.LPVOID)]


class RegistryOracle:
    """Bound exact handles; a production deletion meets its actual links."""
    def __init__(self, case, request):
        self.case, self.rows, self.handles, self.links = case, [], [], []
        self.active, self.seed = None, None
        self.link_cleanup = []
        self.nt = ctypes.WinDLL("ntdll", use_last_error=True, winmode=0x800)
        self.nt.NtQueryKey.argtypes = [wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID,
                                      wintypes.ULONG, ctypes.POINTER(wintypes.ULONG)]
        self.nt.NtQueryKey.restype = ctypes.c_long
        self.nt.NtOpenKey.argtypes = [ctypes.POINTER(wintypes.HANDLE), wintypes.DWORD,
                                     ctypes.POINTER(ObjectAttributes)]
        self.nt.NtOpenKey.restype = ctypes.c_long
        self.nt.NtDeleteKey.argtypes, self.nt.NtDeleteKey.restype = [wintypes.HANDLE], ctypes.c_long
        self.nt.NtClose.argtypes, self.nt.NtClose.restype = [wintypes.HANDLE], ctypes.c_long
        request.addfinalizer(self.close)  # before the first registry/profile allocation
        case.on_process = self.created
        # Never remove a link before the production call: that adaptation hid
        # DeleteAppContainerProfile following it to a neighbouring profile.
        case.on_delete = self.releasing

    def bind(self, api):
        for library, name, arguments, result in (
            (api.security, "OpenThreadToken", [wintypes.HANDLE, wintypes.DWORD, wintypes.BOOL,
                ctypes.POINTER(wintypes.HANDLE)], wintypes.BOOL),
            (api.security, "ImpersonateLoggedOnUser", [wintypes.HANDLE], wintypes.BOOL),
            (api.security, "RevertToSelf", [], wintypes.BOOL),
            (api.kernel, "GetCurrentThread", [], wintypes.HANDLE),
        ):
            api._bind(library, name, arguments, result)
        for name, arguments in (
            ("RegCreateKeyExW", [wintypes.HANDLE, wintypes.LPCWSTR, wintypes.DWORD, wintypes.LPWSTR,
                wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID, ctypes.POINTER(wintypes.HANDLE),
                ctypes.POINTER(wintypes.DWORD)]),
            ("RegSetValueExW", [wintypes.HANDLE, wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
                wintypes.LPVOID, wintypes.DWORD]),
            ("RegQueryValueExW", [wintypes.HANDLE, wintypes.LPCWSTR, wintypes.LPVOID,
                ctypes.POINTER(wintypes.DWORD), wintypes.LPVOID, ctypes.POINTER(wintypes.DWORD)]),
            ("RegOpenKeyExW", [wintypes.HANDLE, wintypes.LPCWSTR, wintypes.DWORD,
                wintypes.DWORD, ctypes.POINTER(wintypes.HANDLE)]),
            ("RegCloseKey", [wintypes.HANDLE]),
        ):
            api._bind(api.security, name, arguments, ctypes.c_long)
        api._bind(api.userenv, "GetAppContainerRegistryLocation",
                  [wintypes.DWORD, ctypes.POINTER(wintypes.HANDLE)], ctypes.c_long)

    def token_sid(self, api, token):
        size = wintypes.DWORD()
        api.security.GetTokenInformation(token, 31, None, 0, ctypes.byref(size))
        assert ctypes.sizeof(wintypes.LPVOID) <= size.value <= 4096
        storage = ctypes.create_string_buffer(size.value)
        api.checked(api.security.GetTokenInformation(token, 31, storage, len(storage), ctypes.byref(size)))
        return api.sid_text(ctypes.cast(storage, ctypes.POINTER(wintypes.LPVOID))[0])

    def set_dacl(self, api, key, sddl):
        descriptor, dacl = wintypes.LPVOID(), wintypes.LPVOID()
        api.checked(api.security.ConvertStringSecurityDescriptorToSecurityDescriptorW(
            sddl, 1, ctypes.byref(descriptor), None))
        try:
            present, defaulted = wintypes.BOOL(), wintypes.BOOL()
            api.checked(api.security.GetSecurityDescriptorDacl(descriptor, ctypes.byref(present),
                ctypes.byref(dacl), ctypes.byref(defaulted)))
            assert present and dacl
            api.status(api.security.SetSecurityInfo(key, 4, 0x80000004, None, None, dacl, None))
        finally:
            api.kernel.LocalFree(descriptor)

    def keep(self, api, key, profile):
        value = int(key.value if hasattr(key, "value") else key)
        self.handles.append((api, value, profile))
        return value

    def set_text(self, api, key, name, value):
        text = ctypes.create_unicode_buffer(value)
        status = api.security.RegSetValueExW(key, name, 0, 1, text, ctypes.sizeof(text))
        assert status == 0, (name, status)

    def query_text(self, api, key, name):
        """Non-asserting read for evidence; 1018 means a deleted key."""
        value, kind = ctypes.create_unicode_buffer(512), wintypes.DWORD()
        size = wintypes.DWORD(ctypes.sizeof(value))
        status = api.security.RegQueryValueExW(key, name, None, ctypes.byref(kind), value, ctypes.byref(size))
        if status == 0:
            assert kind.value == 1 and size.value <= ctypes.sizeof(value)
        return status, value.value if status == 0 else None

    def read_text(self, api, key, name):
        status, value = self.query_text(api, key, name)
        assert status == 0, (name, status)
        return value

    def dacl(self, api, key):
        descriptor, acl = wintypes.LPVOID(), wintypes.LPVOID()
        api.status(api.security.GetSecurityInfo(key, 4, 4, None, None, ctypes.byref(acl), None, ctypes.byref(descriptor)))
        try:
            assert acl
            size = int.from_bytes(ctypes.string_at(acl, 4)[2:4], "little")
            assert 8 <= size <= 65535
            return ctypes.string_at(acl, size)
        finally:
            api.kernel.LocalFree(descriptor)

    def new_key(self, api, row, parent, name, *, link=False):
        key, disposition = wintypes.HANDLE(), wintypes.DWORD()
        # Deliberately omit WRITE_OWNER, which was already denied by baseline.
        status = api.security.RegCreateKeyExW(parent, name, 0, None, 2 if link else 0,
            0x7003F, None, ctypes.byref(key), ctypes.byref(disposition))
        assert status == 0 and disposition.value == 1, (name, status, disposition.value)
        value = self.keep(api, key, row["profile"])
        if link:
            self.links.append((value, row["profile"]))
        return value

    def exact_name(self, handle):
        size = wintypes.ULONG()
        assert self.nt.NtQueryKey(handle, 3, None, 0, ctypes.byref(size)) < 0
        assert 4 < size.value <= 65536
        storage = ctypes.create_string_buffer(size.value)
        assert self.nt.NtQueryKey(handle, 3, storage, len(storage), ctypes.byref(size)) == 0
        length = int.from_bytes(storage.raw[:4], "little")
        assert 0 < length <= len(storage) - 4
        return storage.raw[4:4 + length].decode("utf-16-le")

    def name_status(self, handle):
        """NTSTATUS of our exact handle's key; STATUS_KEY_DELETED once consumed."""
        storage, size = ctypes.create_string_buffer(65536), wintypes.ULONG()
        return hex(self.nt.NtQueryKey(handle, 3, storage, len(storage), ctypes.byref(size)) & 0xFFFFFFFF)

    def created(self, api, info):
        row = self.active
        assert row is not None
        row["pid"], row["profile"] = int(info.pid), self.case.created[-1]
        token, thread = wintypes.HANDLE(), wintypes.HANDLE()
        impersonated = False
        temporary = []
        try:
            self.bind(api)
            api.checked(api.security.OpenProcessToken(info.process, 0xA, ctypes.byref(token)))
            row["sid"] = self.token_sid(api, token)
            assert row["profile"].startswith("MDA.Test.Registry.v1.")
            api.checked(api.security.ImpersonateLoggedOnUser(token))
            impersonated = True
            api.checked(api.security.OpenThreadToken(api.kernel.GetCurrentThread(), 8, True, ctypes.byref(thread)))
            assert self.token_sid(api, thread) == row["sid"]
            for view in (0, 0x200, 0x100):
                key = wintypes.HANDLE()
                api.status(api.userenv.GetAppContainerRegistryLocation(0x6003F | view, ctypes.byref(key)))
                temporary.append(key)
        except BaseException as error:
            row["setup_error"] = repr(error)
        finally:
            if thread:
                api.kernel.CloseHandle(thread)
            if impersonated:
                api.checked(api.security.RevertToSelf())
            if token:
                api.kernel.CloseHandle(token)
        try:
            assert "setup_error" not in row, row
            row["roots"] = [self.keep(api, key, row["profile"]) for key in temporary]
            temporary.clear()
            row["api"] = api
            row["exact"] = self.exact_name(row["roots"][0])
            assert row["exact"].startswith("\\REGISTRY\\USER\\")
            assert row["exact"].rsplit("\\", 1)[-1].casefold() == row["profile"].casefold()
            for root in row["roots"]:
                self.set_text(api, root, "MDA_Seed", row["marker"])
                self.set_text(api, root, "MDA_DeleteMe", "owned deletion sentinel")
            if self.seed is not None:
                self.seed(api, row)
            if row.get("input") is not None:
                row["input"].write_text(row["exact"] + "\n" + row.get("peer", "") + "\n", encoding="utf8")
            row["observer"] = api.duplicate(int(info.process), 0x101000, inherit=False)
            self.case.host_events.append(row["observer"])
        except BaseException as error:
            row["setup_error"] = repr(error)
        finally:
            for key in temporary:
                assert api.security.RegCloseKey(key) == 0
        # Never raise out of the successful raw CreateProcessW callback before
        # the real production creation context can own/terminate that child.

    def releasing(self, _api, profile):
        """Production deletion hook: restore seed access, close OUR ordinary HKEYs.

        A link and its exact OPEN_LINK handle stay intact, so the production
        call meets the actual inventory (as in the raw OS-deleter proof).
        """
        for row in self.rows:
            if row.get("profile") != profile:
                continue
            for handle in row.get("protected_seeds", []):
                if not any(value == handle and owner == profile for _api, value, owner in self.handles):
                    continue
                api, fresh = row["api"], wintypes.HANDLE()
                status = api.security.RegOpenKeyExW(handle, "", 0, 0x40000, ctypes.byref(fresh))
                if fresh:
                    api.security.RegCloseKey(fresh)
                if status == 5:
                    # Only our original seed handle, retained before its ACL
                    # change. An invalid test seed must not orphan an OS key.
                    self.set_dacl(api, handle, f"D:P(A;CI;KA;;;{api.parent_user()})(A;CI;KA;;;{row['sid']})(A;CI;RC;;;OW)")
                    row["safety_seed_acl_restored"] = True
                else:
                    assert status == 0, ("seed cleanup access", status)
        links = {handle for handle, owner in self.links if owner == profile}
        for api, handle, owner in list(self.handles):
            if owner == profile and handle not in links:
                assert api.security.RegCloseKey(handle) == 0
                self.handles.remove((api, handle, owner))

    def deleting(self, api, profile):
        """Cleanup after assertions only: the exact link itself, then our HKEYs."""
        for handle, owner in list(self.links):
            if owner == profile:
                status = self.nt.NtDeleteKey(handle) & 0xFFFFFFFF
                # STATUS_KEY_DELETED: an earlier OS deletion already consumed
                # it (baseline RED). Recorded; never a reason to search HKCU.
                self.link_cleanup.append({"profile": profile, "link_self_delete": hex(status)})
                self.links.remove((handle, owner))
                assert status in {0, STATUS_KEY_DELETED}, ("delete exact link itself", hex(status))
        self.releasing(api, profile)
        for api_, handle, owner in list(self.handles):
            if owner == profile:
                assert api_.security.RegCloseKey(handle) == 0
                self.handles.remove((api_, handle, owner))

    def retire_retained(self, row):
        """Test-owned cleanup of an intentionally retained profile, after assertions."""
        profile = row["profile"]
        assert profile.startswith("MDA.Test.Registry.v1.") and profile in self.case.created
        links = sum(owner == profile for _handle, owner in self.links)
        self.deleting(None, profile)
        assert not any(owner == profile for *_rest, owner in self.handles)
        assert not any(owner == profile for _handle, owner in self.links)
        code = self.case.pilot.native.userenv.DeleteAppContainerProfile(profile) & 0xFFFFFFFF
        row["retained_cleanup"] = {"links_removed_first": links, "delete_hresult": hex(code),
                                   "link_self": [item for item in self.link_cleanup if item["profile"] == profile]}
        assert code == 0, row["retained_cleanup"]

    def cleanup_retained(self, row):
        """Case-stack safety net if a test stopped before its own retirement.

        It runs after close() removed every link itself, before the evidence
        residue check. A failed assertion already recorded the behavior.
        """
        profile = row.get("profile")
        if profile is None or "retained_cleanup" in row:
            return
        assert profile.startswith("MDA.Test.Registry.v1.") and profile in self.case.created
        self.deleting(None, profile)
        code = self.case.pilot.native.userenv.DeleteAppContainerProfile(profile) & 0xFFFFFFFF
        row["retained_safety_cleanup"] = hex(code)
        assert code in {0, 0x80070002, 0x80070490}, hex(code)

    def close(self):
        for profile in list(self.case.created):
            self.deleting(None, profile)
        assert not self.links and not self.handles

    def row(self, tmp_path, label, *, peer=""):
        row = {"label": label, "marker": label + "-" + uuid.uuid4().hex, "peer": peer}
        row["input"] = tmp_path / (label + ".input")
        row["input"].write_bytes(b"")
        self.rows.append(row)
        self.active = row
        return row

    def save(self, request):
        label = "baseline" if request.config.getoption("--security-baseline-revision", default="") else "current"
        EVIDENCE.mkdir(parents=True, exist_ok=True)
        proof = [{key: value for key, value in row.items() if key not in {"api", "input", "roots"}}
                 for row in self.rows]
        if self.link_cleanup:
            proof.append({"link_cleanup": self.link_cleanup})
        (EVIDENCE / (request.node.name + "-" + label + ".json")).write_text(json.dumps(proof, indent=2), encoding="utf8")

    def open_status(self, row):
        """Native open of only the exact recorded root name; no path is guessed."""
        name = row["exact"]
        buffer = ctypes.create_unicode_buffer(name)
        text = UnicodeName(len(name) * 2, (len(name) + 1) * 2, ctypes.cast(buffer, wintypes.LPWSTR))
        attrs = ObjectAttributes(ctypes.sizeof(ObjectAttributes), None, ctypes.pointer(text), 0x40, None, None)
        key = wintypes.HANDLE()
        status = self.nt.NtOpenKey(ctypes.byref(key), 1, ctypes.byref(attrs)) & 0xFFFFFFFF
        if key:
            assert self.nt.NtClose(key) == 0
        return status

    def assert_absent(self, row):
        status = self.open_status(row)
        assert status in {0xC0000034, 0xC000003A}, (row["exact"], hex(status))
        row["retired_nt_status"] = hex(status)


@pytest.fixture
def registry_case(profile_case, monkeypatch, request):
    case = profile_case
    monkeypatch.setattr(case.candidate, "PROFILE_NAME", "MDA.Test.Registry.v1")
    oracle = RegistryOracle(case, request)

    def evidence():
        oracle.save(request)
        assert not oracle.handles and not oracle.links
        assert not case.records()
        assert all(not directory.exists() for directory in case.profile_directories.values())
        assert all(child.poll() is not None for child in case.children)
        for row in oracle.rows:
            if "exact" in row:
                oracle.assert_absent(row)
        oracle.save(request)

    case.stack.callback(evidence)  # before compiler, profile, key or child
    return case, oracle


@pytest.fixture(scope="module")
def registry_binary(tmp_path_factory):
    return compile_native_oracle(tmp_path_factory.mktemp("registry-native-image"))


def grant_image(case, binary, monkeypatch):
    windows_class = case.candidate._Windows().__class__
    original = windows_class.attributes

    @contextmanager
    def attributes(api, sid, handles, job=None):
        case.stack.enter_context(file_grant(api, binary, sid, 0x1200A9))
        with original(api, sid, handles, job) as storage:
            yield storage

    monkeypatch.setattr(windows_class, "attributes", attributes)
    return windows_class


@pytest.mark.parametrize("nested", [False, True])
def test_actual_registry_roots_and_protected_children_are_readonly_before_first_instruction(
        registry_case, registry_binary, tmp_path, monkeypatch, request, nested):
    case, oracle = registry_case
    windows_class = grant_image(case, registry_binary, monkeypatch)

    def seed(api, row):
        scopes = [row["roots"][0]]
        if nested:
            child = oracle.new_key(api, row, row["roots"][0], "owned-protected")
            oracle.set_text(api, child, "MDA_Seed", row["marker"])
            oracle.set_text(api, child, "MDA_DeleteMe", "nested owned deletion sentinel")
            # Protected package-FA subtree must not retain its write grant.
            # The normal-user grant is also necessary for a healthy LPAC
            # positive control; Pkg-only+OWRC did not pass the normal SID check.
            scopes.append(child)
        for scope in scopes:
            for view in ("default", "32", "64"):
                for operation in ("delete", "rename"):
                    oracle.new_key(api, row, scope, f"owned-{operation}-{view}")
        if nested:
            oracle.set_dacl(api, child, f"D:P(A;CI;KA;;;{api.parent_user()})(A;CI;KA;;;{row['sid']})(A;CI;RC;;;OW)")
            row["protected_seeds"] = [child]

    oracle.seed = seed
    first = oracle.row(tmp_path, "sealed-A")
    child = case.spawn(registry_binary, ["private-registry", first["marker"], "nested" if nested else "root"], first["input"])
    out, error = child.communicate(timeout=15)
    first["native"] = parse_access(out)
    first["returncode"] = child.returncode
    first["image_sha256"] = hashlib.sha256(registry_binary.read_bytes()).hexdigest()
    assert child.returncode == 0 and "setup_error" not in first, (first, out, error)
    assert case.pilot.native.token(child) == {"appcontainer": 1, "capabilities": 0}
    # A remains leased while the separate B profile exercises healthy writes.
    second = oracle.row(tmp_path, "unsealed-B-control", peer=first["exact"])
    with monkeypatch.context() as control:
        if hasattr(windows_class, "seal_private_registry"):
            control.setattr(windows_class, "seal_private_registry", lambda *_args: None)
        peer = case.spawn(registry_binary, ["private-registry", second["marker"], "nested" if nested else "root"], second["input"])
    out, error = peer.communicate(timeout=15)
    second["native"], second["returncode"] = parse_access(out), peer.returncode
    oracle.save(request)
    assert peer.returncode == 0 and "setup_error" not in second, (second, out, error)
    assert first["sid"] != second["sid"]
    for scope in ("root", "nested") if nested else ("root",):
        for view in ("default", "32", "64"):
            for row, readonly in ((first, True), (second, False)):
                actual = row["native"]
                assert actual[f"{scope}.{view}.read"] == {"opened": True, "error": 0}
                for operation in ("set", "create", "delete_value", "delete_access", "delete_key", "rename", "dac"):
                    assert actual[f"{scope}.{view}.{operation}"] == {"opened": not readonly, "error": 5 if readonly else 0}, row
                # The unsealed fixture can already deny this right depending
                # on its default ACL; only the new sealed guarantee is claimed.
                if readonly:
                    assert actual[f"{scope}.{view}.owner_access"] == {"opened": False, "error": 5}
    for key, result in second["native"].items():
        if key.startswith("peer."):
            assert result == {"opened": False, "error": 5}, (key, result)
    # New parent ACE supports actual administration while the LPAC cannot write.
    parent = wintypes.HANDLE()
    api = first["api"]
    assert api.security.RegOpenKeyExW(first["roots"][0], "", 0, 0xF003F, ctypes.byref(parent)) == 0
    try:
        oracle.set_text(api, parent, "MDA_ParentAfter", "healthy parent administration")
    finally:
        api.security.RegCloseKey(parent)
    for process in (peer, child):
        case.api.release_owned(process)
    assert not case.records()


def fd_remux_arguments(source, output):
    """The existing real copy-remux policy arguments with parent-opened input."""
    arguments = ["-hide_banner", "-nostdin", "-loglevel", "error", "-y", *copy_arguments(source, output)]
    index = arguments.index("-i")
    arguments[index:index + 2] = ["-fd", "0", "-i", "fd:"]
    arguments[-1:-1] = ["-progress", "pipe:1"]
    return arguments


def still_registered(case, name):
    """Actual OS registration: a fresh creation of the same name is refused."""
    api, sid = case.candidate._Windows(), wintypes.LPVOID()
    code = api.userenv.CreateAppContainerProfile(name, "MDA retained check", "Existing own profile",
                                                 None, 0, ctypes.byref(sid)) & 0xFFFFFFFF
    if sid:
        api.security.FreeSid(sid)
    return hex(code)


def track_resume(case, monkeypatch):
    resumed = []
    real_resume = case.api._WindowsJob.assign_and_resume

    def resume(job, child, **options):
        resumed.append(child.pid)
        return real_resume(job, child, **options)

    monkeypatch.setattr(case.api._WindowsJob, "assign_and_resume", resume)
    return resumed


REFUSALS = {"wide": "inventory budget", "deep": "inventory budget", "link": "redirected key",
            "denied": "inventory is incomplete"}


@pytest.mark.parametrize("kind", ["wide", "deep", "link", "denied"])
def test_unsafe_registry_inventory_refuses_before_resume_and_retains_profile_without_following_it(
        registry_case, media, tmp_path, kind, request, monkeypatch):
    case, oracle = registry_case
    monkeypatch.setattr(paths, "temp_root", lambda: tmp_path)
    resumed = track_resume(case, monkeypatch)
    canary = oracle.row(tmp_path, "owned-B-canary")
    peer = case.probe(media)
    assert "setup_error" not in canary
    target = canary["exact"]
    root_before = canary["api"].security.RegOpenKeyExW
    dacl_before = oracle.dacl(canary["api"], canary["roots"][0])
    output = tmp_path / f"rejected-{kind}.mp4"
    links = []

    def seed(api, row):
        root = row["roots"][0]
        if kind == "wide":
            for index in range(129):
                oracle.new_key(api, row, root, f"owned-{index}")
        elif kind == "deep":
            for _ in range(9):
                root = oracle.new_key(api, row, root, "owned-depth")
        elif kind == "denied":
            # A real OS refusal inside the walk (not a link or the budget): the
            # package may read but not administer this own key, so the
            # production OPEN_LINK|WRITE_DAC open under the child token fails 5.
            # The parent keeps full access for cleanup.
            denied = oracle.new_key(api, row, root, "owned-denied")
            oracle.set_text(api, denied, "MDA_Seed", row["marker"])
            oracle.set_dacl(api, denied, f"D:P(A;CI;KA;;;{api.parent_user()})(A;CI;KR;;;{row['sid']})(A;CI;RC;;;OW)")
            row["protected_seeds"] = [denied]
        else:
            link = oracle.new_key(api, row, root, "owned-link", link=True)
            text = ctypes.create_unicode_buffer(target)
            assert api.security.RegSetValueExW(link, "SymbolicLinkValue", 0, 6, text,
                len(target.encode("utf-16-le"))) == 0
            links.append(link)
            row["link_exact"] = oracle.exact_name(link)
        # The exact output grant exists while the suspended child is alive.
        row["output_before"] = output_security_text(case, api, output)

    oracle.seed = seed
    rejected = oracle.row(tmp_path, "rejected-A")
    case.stack.callback(oracle.cleanup_retained, rejected)  # before the OS profile exists
    binary, _checksum = vendor_ffmpeg()
    with pytest.raises(OSError) as refused:
        spawn_remux(case, binary, fd_remux_arguments(media, output), media, output)
    oracle.seed = None
    assert "setup_error" not in rejected, rejected
    name = rejected["profile"]
    directory = case.profile_directories[name]
    seed_status, seed_value = oracle.query_text(canary["api"], canary["roots"][0], "MDA_Seed")
    facts = rejected["retention"] = {
        "production_delete_calls": case.deleted.count(name),
        "exact_child_wait": KernelOracle().kernel.WaitForSingleObject(rejected["observer"], 0),
        "resume_calls": list(resumed),
        "receipts": sorted(record.name for record in case.records()),
        "profile_directory_exists": directory.is_dir(),
        "registry_root_ntstatus": hex(oracle.open_status(rejected)),
        "link_self_ntstatus": oracle.name_status(links[0]) if links else None,
        "output_grant_before": rejected["sid"] in rejected.get("output_before", ""),
        "output_grant_after": rejected["sid"] in output_security_text(case, rejected["api"], output)
        if output.is_file() else None,
        "output_bytes": output.stat().st_size if output.is_file() else None,
        "peer_seed_status": seed_status, "peer_seed_unchanged": seed_value == canary["marker"],
        "refusal": str(refused.value),
        "refusal_winerror": getattr(refused.value, "winerror", None),
        "refusal_cause_winerror": getattr(refused.value.__cause__, "winerror", None),
    }
    oracle.save(request)
    # Baseline RED: the rejected profile reaches DeleteAppContainerProfile;
    # for the link that call removes the live neighbour B (1018).
    assert facts["production_delete_calls"] == 0, ("unsafe rejected profile was deleted", facts)
    assert REFUSALS[kind] in facts["refusal"], facts
    if kind == "denied":
        assert facts["refusal_cause_winerror"] == 5, "walk refusal was not the actual OS access denial"
    assert facts["peer_seed_status"] == 0 and facts["peer_seed_unchanged"], facts
    assert facts["exact_child_wait"] == 0 and rejected["pid"] not in resumed, facts
    assert canary["pid"] in resumed, "positive resume control was not observed"
    assert facts["output_grant_before"] and facts["output_grant_after"] is False, facts
    assert facts["output_bytes"] == 0, "rejected native output was written before refusal"
    owned = canary["profile"].rsplit(".", 1)[-1]
    assert facts["receipts"] == [owned + ".json"], "retained profile kept its recovery receipt"
    # The OS profile intentionally remains: folder, exact registry root,
    # registration and, for the link case, the link key itself.
    assert facts["profile_directory_exists"] and facts["registry_root_ntstatus"] == "0x0", facts
    facts["registered"] = still_registered(case, name)
    assert facts["registered"] == hex(ALREADY_EXISTS), facts
    if kind == "link":
        assert facts["link_self_ntstatus"] == "0x0" and rejected["link_exact"].endswith("\\owned-link")
    # The B target was never deleted/followed and still has its exact marker.
    assert oracle.dacl(canary["api"], canary["roots"][0]) == dacl_before
    key = wintypes.HANDLE()
    assert root_before(canary["roots"][0], "", 0, 0xF003F, ctypes.byref(key)) == 0
    try:
        oracle.set_text(canary["api"], key, "MDA_ParentAfter", "peer preserved after refused A")
    finally:
        canary["api"].security.RegCloseKey(key)
    # No explicit recovery/workaround is needed for the following legal launch.
    following = oracle.row(tmp_path, "following-healthy")
    next_child = case.probe(media)
    assert "setup_error" not in following and following["pid"] in resumed
    case.api.release_owned(next_child)
    assert name not in case.deleted, "a later lease or recovery deleted the retained profile"
    # Own cleanup after every assertion, while B is still live: the link
    # itself through its OPEN_LINK handle, only then the OS profile.
    oracle.retire_retained(rejected)
    assert not directory.exists()
    oracle.assert_absent(rejected)
    assert oracle.read_text(canary["api"], canary["roots"][0], "MDA_Seed") == canary["marker"]
    assert oracle.dacl(canary["api"], canary["roots"][0]) == dacl_before
    case.api.release_owned(peer)
    assert not case.records()
    oracle.save(request)


INFLATE = r'''a=ctypes.WinDLL('advapi32',use_last_error=True);u=ctypes.WinDLL('userenv',use_last_error=True);n=ctypes.WinDLL('ntdll')
for lib,name,args,res in (
 (a,'OpenProcessToken',[wintypes.HANDLE,wintypes.DWORD,ctypes.POINTER(wintypes.HANDLE)],wintypes.BOOL),
 (a,'ImpersonateLoggedOnUser',[wintypes.HANDLE],wintypes.BOOL),(a,'RevertToSelf',[],wintypes.BOOL),
 (a,'RegCreateKeyExW',[wintypes.HANDLE,wintypes.LPCWSTR,wintypes.DWORD,wintypes.LPWSTR,wintypes.DWORD,wintypes.DWORD,wintypes.LPVOID,ctypes.POINTER(wintypes.HANDLE),ctypes.POINTER(wintypes.DWORD)],ctypes.c_long),
 (a,'RegCloseKey',[wintypes.HANDLE],ctypes.c_long),
 (u,'GetAppContainerRegistryLocation',[wintypes.DWORD,ctypes.POINTER(wintypes.HANDLE)],ctypes.c_long),
 (n,'NtQueryKey',[wintypes.HANDLE,ctypes.c_int,wintypes.LPVOID,wintypes.ULONG,ctypes.POINTER(wintypes.ULONG)],ctypes.c_long)):
 f=getattr(lib,name);f.argtypes=args;f.restype=res
def own_profile():
 # The records root is shared with the test process: select this creator's own receipt.
 own=[v['profile'] for v in (json.loads(p.read_text()) for p in sandbox.profile_records_root().glob('*.json')) if v.get('pid')==os.getpid()]
 assert len(own)==1,own
 return own[0]
def inflate(process):
 # Only the exact suspended child's API-mapped root; 129 own ordinary keys.
 token=wintypes.HANDLE();root=wintypes.HANDLE();hr=None
 assert a.OpenProcessToken(process,0xA,ctypes.byref(token)),ctypes.WinError(ctypes.get_last_error())
 try:
  assert a.ImpersonateLoggedOnUser(token),ctypes.WinError(ctypes.get_last_error())
  try:hr=u.GetAppContainerRegistryLocation(0x6003F|0x100,ctypes.byref(root))
  finally:assert a.RevertToSelf()
 finally:k.CloseHandle(token)
 assert hr==0 and root.value,hr
 try:
  size=wintypes.ULONG();storage=ctypes.create_string_buffer(65536)
  assert n.NtQueryKey(root,3,storage,len(storage),ctypes.byref(size))==0
  exact=storage.raw[4:4+int.from_bytes(storage.raw[:4],'little')].decode('utf-16-le')
  for index in range(129):
   key=wintypes.HANDLE();disposition=wintypes.DWORD()
   status=a.RegCreateKeyExW(root,'owned-retained-%d'%index,0,None,0,0x20019,None,ctypes.byref(key),ctypes.byref(disposition))
   assert status==0 and disposition.value==1,(index,status,disposition.value)
   a.RegCloseKey(key)
 finally:a.RegCloseKey(root)
 print(json.dumps({'exact':exact,'owned_keys':129}),flush=True)
lease_type=sandbox._ProfileLease
original_retain=getattr(lease_type,'retain_profile',None)
if original_retain is not None:
 def retain(self):
  original_retain(self)
  print(json.dumps({'retained_checkpoint':sorted(p.name for p in sandbox.profile_records_root().iterdir())}),flush=True)
  os._exit(73)
 lease_type.retain_profile=retain
'''


def retained_creator():
    """Reuse the actual atomic creator/observer; crash after durable retention."""
    source = CREATOR.replace("binary,media,profile,observer,data=sys.argv[4:]",
                             "binary,media,profile,observer,data,output=sys.argv[4:]")
    source = source.replace("paths.app_data_dir=lambda:Path(data)",
                            "paths.app_data_dir=lambda:Path(data)\npaths.temp_root=lambda:Path(output).parent")
    source = source.replace("'atomic_requested':bool(job)}", "'atomic_requested':bool(job),'profile':own_profile()}")
    source = source.replace("  os._exit(73)\n", "  inflate(child.process)\n  return result\n")
    source = source.replace(" actual.kernel.CreateProcessW=create\n",
        " actual.kernel.CreateProcessW=create\n real_delete=actual.userenv.DeleteAppContainerProfile\n"
        " def delete(name):\n  print(json.dumps({'delete':name}),flush=True)\n  return real_delete(name)\n"
        " actual.userenv.DeleteAppContainerProfile=delete\n")
    source = source.replace("sandbox._Windows=windows\n", "sandbox._Windows=windows\n" + INFLATE)
    source = source.replace("sandbox.popen_factory(Path(binary))",
                            "sandbox.popen_factory(Path(binary),output_path=Path(output))")
    source = source.replace("raise AssertionError('CreateProcessW crash checkpoint was not reached')\n", "")
    assert source.count("inflate(child.process)") == 1 and "def delete(name)" in source
    assert "'profile':own_profile()" in source and "glob('*.json')).read_text()" not in source
    assert "output_path=Path(output)" in source and "raise AssertionError" not in source
    return source


def test_creator_crash_after_durable_retention_recovers_receipt_and_grant_without_deletion(
        registry_case, selected_sources, media, tmp_path, monkeypatch, request):
    case, oracle = registry_case
    _api, owner_source, sandbox_source = selected_sources
    kernel = KernelOracle()
    monkeypatch.setattr(paths, "temp_root", lambda: tmp_path)
    helper = tmp_path / "retained_creator.py"
    helper.write_text(retained_creator(), encoding="utf8")
    output = tmp_path / "retained-owned-output.mp4"
    # The existing owner and case own the creator, the observer duplicate and
    # every allocated name; no second process owner or cleanup is introduced.
    # Safety recovery (LIFO: after the profile safety net) of a stopped test.
    case.stack.callback(case.candidate.recover_profiles)
    creator = case.api.popen_owned([sys.executable, str(helper), str(ROOT / "src"),
        str(owner_source), str(sandbox_source), str(case.pilot.directory / "ffprobe.exe"), str(media),
        case.candidate.PROFILE_NAME, str(os.getpid()), str(paths.app_data_dir()), str(output)],
        stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        **case.api.quiet_kwargs())
    case.children.append(creator)
    stdout, stderr = creator.communicate(timeout=30)
    lines = [json.loads(line) for line in stdout.decode("utf8").splitlines() if line.startswith("{")]
    observed = lines[0]
    case.host_events.append(observed["handle"])
    name = observed["profile"]
    assert name.startswith("MDA.Test.Registry.v1.")
    case.created.append(name)  # observed successful native allocation in our creator
    inflated = next(line for line in lines if "exact" in line)
    assert inflated["exact"].rsplit("\\", 1)[-1].casefold() == name.casefold()
    row = {"label": "crashed-retained-A", "profile": name, "pid": observed["pid"],
           "exact": inflated["exact"], "api": case.candidate._Windows()}
    oracle.rows.append(row)
    case.stack.callback(oracle.cleanup_retained, row)
    records = case.records()
    receipt = json.loads(records[0].read_text()) if len(records) == 1 else None
    facts = row["crash"] = {
        "creator_exit": creator.returncode, "stderr_tail": stderr.decode("utf8", "replace")[-600:],
        "delete_calls": [line["delete"] for line in lines if "delete" in line],
        "retained_checkpoint": [line["retained_checkpoint"] for line in lines if "retained_checkpoint" in line],
        "exact_child_wait": kernel.kernel.WaitForSingleObject(observed["handle"], 3000),
        "member_before_factory_return": observed["member_before_factory_return"],
        "receipt": receipt, "registry_root_ntstatus": hex(oracle.open_status(row)),
    }
    oracle.save(request)
    # Baseline RED: the creator itself passes the unsafe profile to deletion.
    assert not facts["delete_calls"], ("creator deleted its unsafe profile", facts)
    assert facts["creator_exit"] == 73 and facts["retained_checkpoint"], facts
    assert facts["exact_child_wait"] == 0 and facts["member_before_factory_return"], facts
    assert receipt is not None and receipt["retained"] is True and receipt["profile"] == name, facts
    assert receipt["child_pid"] == observed["pid"] and receipt["output"]["path"] == str(output), facts
    api, sid = row["api"], wintypes.LPVOID()
    api.status(api.userenv.DeriveAppContainerSidFromAppContainerName(name, ctypes.byref(sid)))
    try:
        package = api.sid_text(sid)
        directory = profile_directory(api, sid).parent
    finally:
        api.security.FreeSid(sid)
    case.profile_directories[name] = directory
    facts.update(profile_directory_exists=directory.is_dir(),
                 output_grant_before_recovery=package in output_security_text(case, api, output))
    assert facts["profile_directory_exists"] and facts["registry_root_ntstatus"] == "0x0", facts
    assert facts["output_grant_before_recovery"] is True, facts
    deleted = list(case.deleted)
    facts["recovered"] = case.candidate.recover_profiles()
    after = output_security_text(case, api, output)
    facts.update(production_delete_calls=case.deleted[len(deleted):], receipts_after=[
        record.name for record in case.records()], output_grant_after=package in after,
        output_bytes=output.stat().st_size, profile_directory_after=directory.is_dir(),
        registry_root_after=hex(oracle.open_status(row)))
    facts["registered"] = still_registered(case, name) if facts["profile_directory_after"] else None
    oracle.save(request)
    assert facts["production_delete_calls"] == [], ("recovery deleted a retained profile", facts)
    assert facts["recovered"] is True and facts["receipts_after"] == [], facts
    assert facts["output_grant_after"] is False and facts["output_bytes"] == 0, facts
    assert facts["profile_directory_after"] and facts["registry_root_after"] == "0x0", facts
    assert facts["registered"] == hex(ALREADY_EXISTS), facts
    # A second recovery has nothing left and still never deletes the profile.
    assert case.candidate.recover_profiles() is True and case.deleted == deleted
    following = oracle.row(tmp_path, "following-healthy")
    healthy = case.probe(media)
    assert "setup_error" not in following
    case.api.release_owned(healthy)
    assert name not in case.deleted
    # Own cleanup after every assertion. This profile has only ordinary own
    # keys and no link (the creator made none), so the OS deletion is safe.
    oracle.retire_retained(row)
    assert not directory.exists()
    oracle.assert_absent(row)
    assert not case.records()
    oracle.save(request)


REVERT_LINK = r'''a=ctypes.WinDLL('advapi32',use_last_error=True);u=ctypes.WinDLL('userenv',use_last_error=True);n=ctypes.WinDLL('ntdll')
for lib,name,args,res in (
 (a,'OpenProcessToken',[wintypes.HANDLE,wintypes.DWORD,ctypes.POINTER(wintypes.HANDLE)],wintypes.BOOL),
 (a,'ImpersonateLoggedOnUser',[wintypes.HANDLE],wintypes.BOOL),(a,'RevertToSelf',[],wintypes.BOOL),
 (a,'RegCreateKeyExW',[wintypes.HANDLE,wintypes.LPCWSTR,wintypes.DWORD,wintypes.LPWSTR,wintypes.DWORD,wintypes.DWORD,wintypes.LPVOID,ctypes.POINTER(wintypes.HANDLE),ctypes.POINTER(wintypes.DWORD)],ctypes.c_long),
 (a,'RegSetValueExW',[wintypes.HANDLE,wintypes.LPCWSTR,wintypes.DWORD,wintypes.DWORD,wintypes.LPVOID,wintypes.DWORD],ctypes.c_long),
 (a,'RegCloseKey',[wintypes.HANDLE],ctypes.c_long),
 (u,'GetAppContainerRegistryLocation',[wintypes.DWORD,ctypes.POINTER(wintypes.HANDLE)],ctypes.c_long),
 (n,'NtQueryKey',[wintypes.HANDLE,ctypes.c_int,wintypes.LPVOID,wintypes.ULONG,ctypes.POINTER(wintypes.ULONG)],ctypes.c_long)):
 f=getattr(lib,name);f.argtypes=args;f.restype=res
def own_profile():
 # The live B receipt shares this records root: select this creator's own one.
 own=[v['profile'] for v in (json.loads(p.read_text()) for p in sandbox.profile_records_root().glob('*.json')) if v.get('pid')==os.getpid()]
 assert len(own)==1,own
 return own[0]
def exact(handle):
 size=wintypes.ULONG();storage=ctypes.create_string_buffer(65536)
 assert n.NtQueryKey(handle,3,storage,len(storage),ctypes.byref(size))==0
 return storage.raw[4:4+int.from_bytes(storage.raw[:4],'little')].decode('utf-16-le')
def link(process):
 # This creator's own advapi instance; production's RevertToSelf is the failing one.
 token=wintypes.HANDLE();root=wintypes.HANDLE();hr=None
 assert a.OpenProcessToken(process,0xA,ctypes.byref(token)),ctypes.WinError(ctypes.get_last_error())
 try:
  assert a.ImpersonateLoggedOnUser(token),ctypes.WinError(ctypes.get_last_error())
  try:hr=u.GetAppContainerRegistryLocation(0x6003F|0x100,ctypes.byref(root))
  finally:assert a.RevertToSelf()
 finally:k.CloseHandle(token)
 assert hr==0 and root.value,hr
 key=wintypes.HANDLE();disposition=wintypes.DWORD()
 try:
  status=a.RegCreateKeyExW(root,'owned-link',0,None,2,0x7003F,None,ctypes.byref(key),ctypes.byref(disposition))
  assert status==0 and disposition.value==1,(status,disposition.value)
  text=ctypes.create_unicode_buffer(link_target)
  assert a.RegSetValueExW(key,'SymbolicLinkValue',0,6,text,len(link_target.encode('utf-16-le')))==0
  print(json.dumps({'root_exact':exact(root),'link_exact':exact(key)}),flush=True)
 finally:
  if key:a.RegCloseKey(key)
  a.RegCloseKey(root)
'''


def revert_failure_link_creator():
    """The existing fatal-revert creator plus an own link A->B before the seal."""
    source = registry_fatal_creator()
    source = source.replace("binary,media,profile,observer,data,output=sys.argv[4:]",
                            "binary,media,profile,observer,data,output,link_target=sys.argv[4:]")
    assert source.count("  return result\n") == 1
    source = source.replace("  return result\n", "  link(child.process)\n  return result\n")
    source = source.replace("sandbox._Windows=windows\n", "sandbox._Windows=windows\n" + REVERT_LINK)
    selected = "json.loads(next(sandbox.profile_records_root().glob('*.json')).read_text())['profile']"
    assert source.count(selected) == 1
    source = source.replace(selected, "own_profile()")
    assert "link(child.process)" in source and "data,output,link_target=sys.argv[4:]" in source
    return source


def open_exact_link(oracle, row, name):
    """Own the creator-made link at once through its exact OPEN_LINK handle."""
    text = ctypes.create_unicode_buffer(name)
    unicode = UnicodeName(len(name) * 2, (len(name) + 1) * 2, ctypes.cast(text, wintypes.LPWSTR))
    attrs = ObjectAttributes(ctypes.sizeof(ObjectAttributes), None, ctypes.pointer(unicode), 0x140, None, None)
    handle = wintypes.HANDLE()
    status = oracle.nt.NtOpenKey(ctypes.byref(handle), 0x10001, ctypes.byref(attrs)) & 0xFFFFFFFF
    assert status == 0 and handle.value, hex(status)
    oracle.links.append((int(handle.value), row["profile"]))
    oracle.handles.append((row["api"], int(handle.value), row["profile"]))
    return int(handle.value)


def test_fatal_revert_after_unsafe_inventory_keeps_durable_retention_and_recovery_never_deletes(
        registry_case, selected_sources, media, tmp_path, monkeypatch, request):
    case, oracle = registry_case
    _api, owner_source, sandbox_source = selected_sources
    monkeypatch.setattr(paths, "temp_root", lambda: tmp_path)
    canary = oracle.row(tmp_path, "owned-B-canary")
    peer = case.probe(media)
    assert "setup_error" not in canary
    helper = tmp_path / "revert_failure_link_creator.py"
    helper.write_text(revert_failure_link_creator(), encoding="utf8")
    output = tmp_path / "revert-failure-output.mp4"
    creator = case.api.popen_owned([sys.executable, str(helper), str(ROOT / "src"),
        str(owner_source), str(sandbox_source), str(case.pilot.directory / "ffprobe.exe"), str(media),
        case.candidate.PROFILE_NAME, str(os.getpid()), str(paths.app_data_dir()), str(output), canary["exact"]],
        stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, **case.api.quiet_kwargs())
    case.children.append(creator)
    stdout, stderr = creator.communicate(timeout=30)
    lines = [json.loads(line) for line in stdout.decode("utf8").splitlines() if line.startswith("{")]
    observed, linked = lines[0], next((line for line in lines if "link_exact" in line), None)
    case.host_events.append(observed["handle"])
    name = observed["profile"]
    assert name.startswith("MDA.Test.Registry.v1.")
    case.created.append(name)
    assert linked is not None, (creator.returncode, stderr.decode("utf8", "replace")[-1500:])
    assert linked["link_exact"] == linked["root_exact"] + "\\owned-link"
    row = {"label": "revert-failed-A", "profile": name, "exact": linked["root_exact"],
           "api": case.candidate._Windows()}
    oracle.rows.append(row)
    link = open_exact_link(oracle, row, linked["link_exact"])
    refused = []

    def refuse(api, profile):
        if profile == name:
            # Never let a production call reach the live link: on the old
            # build this is exactly the deletion that would follow it.
            refused.append(profile)
            return ctypes.c_long(0x80070005).value
        return oracle.releasing(api, profile)

    def safety():
        case.on_delete = oracle.releasing
        oracle.cleanup_retained(row)  # close() already deleted the link itself
        case.candidate.recover_profiles()  # drop any receipt a stopped test left

    case.stack.callback(safety)
    api, sid = row["api"], wintypes.LPVOID()
    api.status(api.userenv.DeriveAppContainerSidFromAppContainerName(name, ctypes.byref(sid)))
    try:
        package = api.sid_text(sid)
        directory = profile_directory(api, sid).parent
    finally:
        api.security.FreeSid(sid)
    case.profile_directories[name] = directory
    receipts = [json.loads(record.read_text()) for record in case.records()]
    own = [value for value in receipts if value["profile"] == name]
    facts = row["revert"] = {
        "creator_exit": creator.returncode,
        "throwing_handler": b"THROWING_CRITICAL_HANDLER" in stdout,
        "exact_child_wait": KernelOracle().kernel.WaitForSingleObject(observed["handle"], 3000),
        "receipt": own[0] if own else None,
        "link_self_ntstatus": oracle.name_status(link),
        "output_grant_before_recovery": package in output_security_text(case, api, output),
    }
    case.on_delete = refuse
    facts["recovered"] = case.candidate.recover_profiles()
    case.on_delete = oracle.releasing
    seed_status, seed = oracle.query_text(canary["api"], canary["roots"][0], "MDA_Seed")
    facts.update(recovery_delete_calls=list(refused), receipts_after=sorted(r.name for r in case.records()),
                 output_grant_after=package in output_security_text(case, api, output),
                 output_bytes=output.stat().st_size, profile_directory_after=directory.is_dir(),
                 registry_root_after=hex(oracle.open_status(row)), link_self_after=oracle.name_status(link),
                 peer_seed_status=seed_status, peer_seed_unchanged=seed == canary["marker"])
    oracle.save(request)
    assert facts["creator_exit"] == 126 and facts["throwing_handler"] and facts["exact_child_wait"] == 0, facts
    # Baseline RED: the receipt lacks the marker and recovery passes the
    # profile, with its live link, to DeleteAppContainerProfile (refused here).
    assert facts["recovery_delete_calls"] == [], ("recovery would delete through a live link", facts)
    assert facts["receipt"] is not None and facts["receipt"].get("retained") is True, facts
    assert facts["receipt"]["child_pid"] == observed["pid"], facts
    owned = canary["profile"].rsplit(".", 1)[-1]
    # False only because live B vetoes; A's own receipt and grant are retired.
    assert facts["recovered"] is False and facts["receipts_after"] == [owned + ".json"], facts
    assert facts["output_grant_before_recovery"] and not facts["output_grant_after"], facts
    assert facts["output_bytes"] == 0, facts
    assert facts["profile_directory_after"] and facts["registry_root_after"] == "0x0", facts
    assert facts["link_self_after"] == "0x0" and facts["peer_seed_status"] == 0 and facts["peer_seed_unchanged"], facts
    facts["registered"] = still_registered(case, name)
    assert facts["registered"] == hex(ALREADY_EXISTS), facts
    # Own cleanup while B is live: the link itself first, then the profile.
    oracle.retire_retained(row)
    assert not directory.exists()
    oracle.assert_absent(row)
    assert oracle.read_text(canary["api"], canary["roots"][0], "MDA_Seed") == canary["marker"]
    case.api.release_owned(peer)
    assert case.candidate.recover_profiles() is True and not case.records()
    oracle.save(request)


@pytest.mark.parametrize("launch", ["probe", "remux"])
def test_verified_registry_withdraws_pessimistic_retention_and_release_deletes_profile(
        registry_case, media, tmp_path, monkeypatch, request, launch):
    case, oracle = registry_case
    monkeypatch.setattr(paths, "temp_root", lambda: tmp_path)
    windows_class = case.candidate._Windows().__class__
    original_seal = windows_class.seal_private_registry
    at_seal = []

    def observed_seal(api, child, sid):
        # Observation only: the durable receipt as the real seal begins.
        at_seal.append([json.loads(record.read_text()) for record in case.records()])
        return original_seal(api, child, sid)

    monkeypatch.setattr(windows_class, "seal_private_registry", observed_seal)
    row = oracle.row(tmp_path, f"healthy-{launch}")
    if launch == "probe":
        child = case.probe(media)
    else:
        output = tmp_path / "healthy-copy.mp4"
        child = spawn_remux(case, vendor_ffmpeg()[0], fd_remux_arguments(media, output), media, output)
        out, error = child.communicate(timeout=20)
        assert child.returncode == 0 and b"progress=end" in out, error
    assert "setup_error" not in row
    name = row["profile"]
    directory = case.profile_directories[name]
    after_seal = [json.loads(record.read_text()) for record in case.records()]
    facts = row["normal_path"] = {
        "at_seal": at_seal, "after_seal_before_release": after_seal,
        "profile_directory_before_release": directory.is_dir(),
    }
    case.api.release_owned(child)
    facts.update(delete_calls=case.deleted.count(name), receipts_after=[r.name for r in case.records()],
                 profile_directory_after=directory.exists(), registry_root_after=hex(oracle.open_status(row)))
    oracle.save(request)
    # The receipt is pessimistic from binding until the seal is verified.
    assert len(at_seal) == 1 and len(at_seal[0]) == 1, facts
    assert at_seal[0][0]["child_pid"] == row["pid"] and at_seal[0][0].get("retained") is True, facts
    # After the verified seal the ordinary path is deletable again.
    assert len(after_seal) == 1 and "retained" not in after_seal[0] and after_seal[0]["child_pid"] == row["pid"], facts
    assert facts["profile_directory_before_release"], facts
    assert facts["delete_calls"] == 1 and facts["receipts_after"] == [], facts
    assert not facts["profile_directory_after"] and facts["registry_root_after"] in {"0xc0000034", "0xc000003a"}, facts


@pytest.mark.parametrize("kind", ["wide", "deep"])
def test_legal_registry_inventory_bound_keeps_the_native_probe_healthy(registry_case, media, tmp_path, kind):
    case, oracle = registry_case

    def seed(api, row):
        root = row["roots"][0]
        if kind == "wide":
            # Leave room for Windows-created profile keys: they are part of
            # the actual128-object inventory, not an assumed empty root.
            for index in range(31):
                oracle.new_key(api, row, root, f"owned-bound-{index}")
        else:
            for _ in range(8):
                root = oracle.new_key(api, row, root, "owned-bound-depth")

    oracle.seed = seed
    row = oracle.row(tmp_path, "legal-inventory-bound")
    child = case.probe(media)
    assert "setup_error" not in row
    case.api.release_owned(child)
    assert not case.records()


def test_registry_sealed_vendor_faststart_preserves_all_decoded_audio_video_records(
        registry_case, media, tmp_path, monkeypatch, request):
    case, oracle = registry_case
    monkeypatch.setattr(paths, "temp_root", lambda: tmp_path)
    binary, checksum = vendor_ffmpeg()
    oracle.row(tmp_path, "actual-codec")
    # This is the existing real native remux policy, not an ordinary actor seam.
    output = tmp_path / "registry-sealed-copy.mp4"
    child = spawn_remux(case, binary, fd_remux_arguments(media, output), media, output)
    out, error = child.communicate(timeout=20)
    assert child.returncode == 0 and b"progress=end" in out, error
    assert case.pilot.native.token(child) == {"appcontainer": 1, "capabilities": 0}
    case.api.release_owned(child)
    atoms = mp4_atoms(output)
    assert atoms.index(b"moov") < atoms.index(b"mdat")
    source, copied = decoded_payload(binary, media), decoded_payload(binary, output)
    assert source == copied and len(copied) == 16010
    oracle.rows[-1]["readback"] = {"records": len(copied), "ffmpeg_sha256": checksum,
        "output_sha256": hashlib.sha256(output.read_bytes()).hexdigest(), "atoms": [kind.decode("ascii") for kind in atoms]}
    oracle.save(request)
