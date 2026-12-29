"""Native feasibility of scoped capabilities under one registered profile.

The generated oracle is a test executable, not another production launcher.
All resources belong to the existing platform runner and native pilot lease.
"""
from __future__ import annotations

import ctypes
import json
import sys
import threading
import uuid
from contextlib import ExitStack, contextmanager
from ctypes import wintypes
from pathlib import Path

import pytest

from mediadl.utils import processes
from tests.integration.test_windows_media_sandbox import media as media
from tests.integration.test_windows_media_sandbox import pilot as pilot
from tests.integration.windows_native_oracle import compile_native_oracle

ROOT = Path(__file__).resolve().parents[2]
EVIDENCE = ROOT / "Windows/work/windows-capability-identity-20261104"
pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="native Windows identity access checks")


class SidAttributes(ctypes.Structure):
    _fields_ = [("sid", wintypes.LPVOID), ("attributes", wintypes.DWORD)]


class Trustee(ctypes.Structure):
    _fields_ = [("multiple", wintypes.LPVOID), ("operation", ctypes.c_int),
                ("form", ctypes.c_int), ("kind", ctypes.c_int), ("name", wintypes.LPVOID)]


class ExplicitAccess(ctypes.Structure):
    _fields_ = [("permissions", wintypes.DWORD), ("mode", ctypes.c_int),
                ("inheritance", wintypes.DWORD), ("trustee", Trustee)]


@contextmanager
def file_grant(api, path, sid, access):
    """Only new test-owned files; pin, grant and restore via the exact handle."""
    pointer = wintypes.LPVOID
    api._bind(api.security, "GetSecurityInfo", [wintypes.HANDLE, ctypes.c_int, wintypes.DWORD,
              pointer, pointer, ctypes.POINTER(pointer), pointer, ctypes.POINTER(pointer)], wintypes.DWORD)
    api._bind(api.security, "SetEntriesInAclW", [wintypes.ULONG, ctypes.POINTER(ExplicitAccess),
              pointer, ctypes.POINTER(pointer)], wintypes.DWORD)
    api._bind(api.security, "SetSecurityInfo", [wintypes.HANDLE, ctypes.c_int, wintypes.DWORD,
              pointer, pointer, pointer, pointer], wintypes.DWORD)
    api._bind(api.kernel, "LocalFree", [pointer], pointer)
    handle = api.kernel.CreateFileW(str(path), 0x60000, 3, None, 3, 0x00200000, None)
    api.checked(handle not in (None, ctypes.c_void_p(-1).value))
    old_dacl, descriptor, new_dacl = pointer(), pointer(), pointer()
    changed = False
    try:
        api.status(api.security.GetSecurityInfo(handle, 1, 4, None, None,
                                               ctypes.byref(old_dacl), None, ctypes.byref(descriptor)))
        # Protect only this new test file from subsequent inherited grants.
        api.status(api.security.SetSecurityInfo(handle, 1, 0x80000004, None, None, old_dacl, None))
        entry = ExplicitAccess(access, 1, 0, Trustee(None, 0, 0, 0, sid))
        api.status(api.security.SetEntriesInAclW(1, ctypes.byref(entry), old_dacl, ctypes.byref(new_dacl)))
        api.status(api.security.SetSecurityInfo(handle, 1, 0x80000004, None, None, new_dacl, None))
        changed = True
        yield handle
    finally:
        try:
            if changed:
                api.status(api.security.SetSecurityInfo(handle, 1, 0x80000004, None, None, old_dacl, None))
        finally:
            api.kernel.CloseHandle(handle)
            if new_dacl:
                api.kernel.LocalFree(new_dacl)
            if descriptor:
                api.kernel.LocalFree(descriptor)


def parse_access(output):
    values = {}
    for line in output.decode("ascii").splitlines():
        key, value = line.split("=", 1)
        opened, error = value.split(":")
        values[key] = {"opened": bool(int(opened)), "error": int(error)}
    return values


def test_custom_capability_native_peer_feasibility(pilot, media, tmp_path, request, monkeypatch):
    EVIDENCE.mkdir(parents=True, exist_ok=True)
    api = pilot.candidate._Windows()
    allocations, kept, readers = [], [], []
    stack = ExitStack()

    def cleanup():
        try:
            try:
                pilot.close()
            finally:
                try:
                    for reader in readers:
                        reader.join(5)
                        assert not reader.is_alive()
                finally:
                    stack.close()
        finally:
            for pointer in reversed(allocations):
                api.kernel.LocalFree(pointer)
            allocations.clear()

    request.addfinalizer(cleanup)  # before compiler/process/file/profile acquisition
    binary = compile_native_oracle(tmp_path)
    base = ctypes.WinDLL("kernelbase", use_last_error=True, winmode=0x800)
    pointer = wintypes.LPVOID
    sid_array = ctypes.POINTER(pointer)
    api._bind(base, "DeriveCapabilitySidsFromName", [wintypes.LPCWSTR, ctypes.POINTER(sid_array),
              ctypes.POINTER(wintypes.DWORD), ctypes.POINTER(sid_array), ctypes.POINTER(wintypes.DWORD)], wintypes.BOOL)
    api._bind(api.kernel, "LocalFree", [pointer], pointer)
    capabilities = []
    for _ in range(2):
        groups, caps = sid_array(), sid_array()
        n_groups, n_caps = wintypes.DWORD(), wintypes.DWORD()
        api.checked(base.DeriveCapabilitySidsFromName("MDA.Test.Native." + uuid.uuid4().hex,
                    ctypes.byref(groups), ctypes.byref(n_groups), ctypes.byref(caps), ctypes.byref(n_caps)))
        # Free both individual SID allocations and the two array allocations.
        allocations.extend([ctypes.cast(groups, pointer), ctypes.cast(caps, pointer)])
        allocations.extend(groups[index] for index in range(n_groups.value))
        allocations.extend(caps[index] for index in range(n_caps.value))
        assert n_caps.value == 1
        capabilities.append(caps[0])
    active = [capabilities[0]]
    original_capabilities = pilot.candidate._Capabilities

    def scoped_capabilities(package_sid, _unused, _count, reserved):
        values = (SidAttributes * 1)(SidAttributes(active[0], 4))  # SE_GROUP_ENABLED
        kept.append(values)  # retain backing storage through CreateProcess
        return original_capabilities(package_sid, ctypes.cast(values, pointer), 1, reserved)

    monkeypatch.setattr(pilot.candidate, "_Capabilities", scoped_capabilities)
    with api.profile() as package_sid:
        stack.enter_context(file_grant(api, binary, package_sid, 0x001200A9))
    own, peer_file = tmp_path / "scope-a.mp4", tmp_path / "scope-b.mp4"
    own.write_bytes(b"owned capability A sentinel")
    peer_file.write_bytes(b"owned capability B sentinel")
    stack.enter_context(file_grant(api, own, capabilities[0], 0x0012019F))
    stack.enter_context(file_grant(api, peer_file, capabilities[1], 0x0012019F))
    parent_acl = pilot.native.dacl(tmp_path)
    limits = processes.ProcessLimits(512 * 1024 * 1024, 60)
    active[0] = capabilities[1]
    peer = pilot.spawn(binary, ["wait"], media, owned=True, resource_limits=limits)
    lines = []
    reader = threading.Thread(target=lambda: lines.append(peer.process.stdout.readline(256)), daemon=True)
    readers.append(reader)
    reader.start()
    reader.join(10)
    assert not reader.is_alive(), "native peer did not reach its readiness event"
    if not lines or not lines[0].startswith(b"READY="):
        assert peer.process.poll() is not None, "peer is alive without native readiness"
        _out, error = peer.process.communicate(timeout=5)
        raise AssertionError((lines, peer.process.returncode, error))
    ids = lines[0].decode("ascii").strip().split("=", 1)[1].split(":")
    assert int(ids[0]) == peer.process.pid and peer.process.poll() is None
    assert pilot.native.token(peer.process) == {"appcontainer": 1, "capabilities": 1}
    arguments = ["probe", *ids, str(own), str(peer_file)]
    ordinary = pilot.run(binary, arguments, media, sandbox=False, owned=True, resource_limits=limits)
    assert ordinary.returncode == 0, ordinary.stderr
    ordinary_access = parse_access(ordinary.stdout)
    assert ordinary_access and all(value["opened"] for value in ordinary_access.values()), ordinary_access
    active[0] = capabilities[0]
    candidate = pilot.run(binary, arguments, media, owned=True, resource_limits=limits)
    assert candidate.returncode == 0, candidate.stderr
    access = parse_access(candidate.stdout)
    unsafe = {key: value for key, value in access.items()
              if key.startswith(("process.", "thread.", "token.", "handle.")) and value["opened"]}
    (EVIDENCE / "native-peer.json").write_text(json.dumps({
        "ordinary_control": ordinary_access, "candidate": access,
        "peer_still_alive": peer.process.poll() is None,
        "production_recommendation": False, "peer_access_observed": unsafe,
        "profile_shared": True, "capability_count": 1, "network_capabilities": False,
        "parent_acl_unchanged": pilot.native.dacl(tmp_path) == parent_acl,
    }, indent=2), encoding="utf8")
    assert access["file.own"] == {"opened": True, "error": 0}
    assert access["file.peer"] == {"opened": False, "error": 5}
    assert peer.process.poll() is None
    assert own.read_bytes() == b"owned capability A sentinel"
    assert peer_file.read_bytes() == b"owned capability B sentinel"
    assert pilot.native.dacl(tmp_path) == parent_acl
    # This is an experiment: peer access is recorded, not claimed absent.
