"""Real Windows profile identity, cleanup and crash recovery boundaries."""
from __future__ import annotations

import ctypes
import hashlib
import importlib.util
import json
import os
import struct
import subprocess
import sys
import threading
import uuid
from contextlib import ExitStack, contextmanager
from ctypes import wintypes
from pathlib import Path

import psutil
import pytest

from mediadl.utils import processes
from tests.integration.test_windows_atomic_job import CREATOR, KernelOracle
from tests.integration.test_windows_atomic_job import selected_sources as selected_sources
from tests.integration.test_windows_media_identity import file_grant, parse_access
from tests.integration.test_windows_media_sandbox import media as media
from tests.integration.test_windows_media_sandbox import pilot as pilot
from tests.integration.windows_native_oracle import compile_native_oracle

ROOT = Path(__file__).resolve().parents[2]
EVIDENCE = ROOT / "Windows/work/windows-profiles-20261104"
REGISTRY_EVIDENCE = ROOT / "Windows/work/windows-registry-20261105"
RETENTION_EVIDENCE = ROOT / "Windows/work/windows-registry-retention-20261106"
pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="native Windows media profiles")


def package_sid(native, child):
    token, text = wintypes.HANDLE(), wintypes.LPWSTR()
    pointer = wintypes.LPVOID
    native.security.ConvertSidToStringSidW.argtypes = [pointer, ctypes.POINTER(wintypes.LPWSTR)]
    native.security.ConvertSidToStringSidW.restype = wintypes.BOOL
    native.check(native.security.OpenProcessToken(int(child._handle), 8, ctypes.byref(token)))
    try:
        required = wintypes.DWORD()
        native.security.GetTokenInformation(token, 31, None, 0, ctypes.byref(required))
        storage = ctypes.create_string_buffer(required.value)
        native.check(native.security.GetTokenInformation(token, 31, storage, len(storage), ctypes.byref(required)))
        sid = ctypes.cast(storage, ctypes.POINTER(pointer))[0]
        native.check(native.security.ConvertSidToStringSidW(sid, ctypes.byref(text)))
        return text.value
    finally:
        if text:
            native.kernel.LocalFree(ctypes.cast(text, pointer))
        native.kernel.CloseHandle(token)


class ProfileCase:
    def __init__(self, api, candidate, pilot, request):
        self.api, self.candidate, self.pilot = api, candidate, pilot
        self.children, self.readers, self.created = [], [], []
        self.deleted, self.profile_directories = [], {}
        self.on_create = self.on_delete = self.on_process = None
        self.stack = ExitStack()
        self.host_events = []
        request.addfinalizer(self.close)

    def close(self):
        try:
            for child in reversed(self.children):
                self.api.stop_tree(child)
                child.wait(timeout=5)
                self.api.release_owned(child)
                for stream in (child.stdout, child.stderr):
                    if stream is not None:
                        stream.close()
                child._handle.Close()
            for reader in self.readers:
                reader.join(5)
                assert not reader.is_alive()
        finally:
            try:
                self.stack.close()
            finally:
                for handle in self.host_events:
                    self.pilot.native.kernel.CloseHandle(handle)
                # Safety cleanup only profiles observed at our actual API call.
                # Assertions run before this fallback; a cleanup defect stays RED.
                for name in set(self.created):
                    assert name.startswith(self.candidate.PROFILE_NAME[:30])
                    self.pilot.native.delete_profile(name)
                root_getter = getattr(self.candidate, "profile_records_root", None)
                if root_getter is not None:
                    root = root_getter()
                    if root.exists():
                        for entry in root.iterdir():
                            if entry.suffix not in {".json", ".tmp"} or entry.is_symlink() or entry.is_junction():
                                continue
                            with entry.open("rb") as stream:
                                raw = stream.read(4097)
                            if len(raw) > 4096:
                                continue
                            try:
                                value = json.loads(raw)
                            except (ValueError, UnicodeDecodeError):
                                continue
                            if (value.get("profile") in self.created and value.get("pid") == os.getpid()
                                    and value.get("born") == psutil.Process().create_time()
                                    and entry.stem == value["profile"].rsplit(".", 1)[-1]):
                                entry.unlink()

    def spawn(self, binary, arguments, media):
        policy = self.api.media_probe_policy(binary.resolve())
        with media.open("rb") as stream:
            child = self.api.popen_owned([str(binary), *arguments], popen_factory=policy.popen_factory,
                stdin=stream, stdout=-1, stderr=-1, close_fds=True,
                resource_limits=policy.resource_limits, atomic_job=policy.atomic_job,
                **self.api.quiet_kwargs())
        self.children.append(child)
        return child

    def probe(self, media):
        from tests.integration.test_windows_media_sandbox import probe_args
        child = self.spawn(self.pilot.directory / "ffprobe.exe", probe_args(["-fd", "0", "fd:"]), media)
        output, error = child.communicate(timeout=15)
        assert child.returncode == 0 and json.loads(output)["streams"], error
        return child

    def records(self):
        root = self.candidate.profile_records_root()
        return list(root.glob("*.json")) + list(root.glob("*.tmp")) if root.exists() else []

    def ready(self, child):
        lines = []
        reader = threading.Thread(target=lambda: lines.append(child.stdout.readline(256)), daemon=True)
        self.readers.append(reader)
        reader.start()
        reader.join(10)
        assert not reader.is_alive(), "native peer did not reach readiness"
        if not lines or not lines[0].startswith(b"READY="):
            assert child.poll() is not None
            _out, error = child.communicate(timeout=5)
            raise AssertionError((lines, child.returncode, error))
        values = lines[0].decode("ascii").strip().split("=", 1)[1].split(":")
        assert int(values[0]) == child.pid and child.poll() is None
        return values


@pytest.fixture
def profile_case(selected_sources, pilot, tmp_path, request, monkeypatch):
    api, _owner, source = selected_sources
    if source == ROOT / "src/mediadl/utils/windows_media_sandbox.py":
        candidate = pilot.candidate
    else:
        spec = importlib.util.spec_from_file_location("mediadl.utils._profiles_baseline", source)
        candidate = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = candidate
        request.addfinalizer(lambda: sys.modules.pop(spec.name, None))
        spec.loader.exec_module(candidate)
        candidate.PROFILE_NAME = pilot.candidate.PROFILE_NAME
    monkeypatch.setitem(sys.modules, "mediadl.utils.windows_media_sandbox", candidate)
    case = ProfileCase(api, candidate, pilot, request)
    original_windows = candidate._Windows

    def windows():
        actual = original_windows()
        create = actual.userenv.CreateAppContainerProfile
        delete = actual.userenv.DeleteAppContainerProfile
        native_create = actual.kernel.CreateProcessW

        def tracked_create(name, *args):
            case.created.append(str(name))
            result = case.on_create(actual, str(name), args) if case.on_create is not None else None
            if result is None:
                result = create(name, *args)
            if result == 0:
                sid = ctypes.cast(args[-1], ctypes.POINTER(wintypes.LPVOID))[0]
                case.profile_directories[str(name)] = profile_directory(actual, sid).parent
            return result

        def tracked_delete(name):
            case.deleted.append(str(name))
            result = case.on_delete(actual, str(name)) if case.on_delete is not None else None
            return delete(name) if result is None else result

        def tracked_process(*args):
            result = native_create(*args)
            if result and case.on_process is not None:
                info = ctypes.cast(args[-1], ctypes.POINTER(candidate._ProcessInfo)).contents
                case.on_process(actual, info)
            return result

        actual.userenv.CreateAppContainerProfile = tracked_create
        actual.userenv.DeleteAppContainerProfile = tracked_delete
        actual.kernel.CreateProcessW = tracked_process
        return actual

    monkeypatch.setattr(candidate, "_Windows", windows)
    return case


def test_lpac_attribute_refusal_retires_profile_without_native_creation_and_next_probe_works(
        profile_case, media, monkeypatch):
    case = profile_case
    original = case.candidate._Windows
    updates, created = [], []
    case.on_process = lambda _api, info: created.append(info.pid)

    def unsupported_windows():
        api = original()
        update = api.kernel.UpdateProcThreadAttribute

        def unsupported(storage, flags, key, value, size, previous, returned):
            if key == 0x2000F:
                updates.append(True)
                ctypes.set_last_error(50)
                return False
            return update(storage, flags, key, value, size, previous, returned)

        api.kernel.UpdateProcThreadAttribute = unsupported
        return api

    with monkeypatch.context() as failure:
        failure.setattr(case.candidate, "_Windows", unsupported_windows)
        with pytest.raises(OSError) as rejected:
            case.probe(media)
    assert rejected.value.winerror == 50
    assert updates == [True] and created == []
    assert not case.records() and all(not item.exists() for item in case.profile_directories.values())
    following = case.probe(media)
    case.api.release_owned(following)
    assert len(created) == 1
    assert not case.records() and all(not item.exists() for item in case.profile_directories.values())


def test_owned_policy_profiles_isolate_native_peer_and_host_with_healthy_controls(
        profile_case, pilot, media, tmp_path, monkeypatch):
    case, native = profile_case, pilot.native
    binary = compile_native_oracle(tmp_path)
    own, peer_file = tmp_path / "owned-a.bin", tmp_path / "owned-b.bin"
    own.write_bytes(b"owned A sentinel")
    peer_file.write_bytes(b"owned B sentinel")
    active_file = [peer_file]
    windows_class = case.candidate._Windows().__class__
    original_attributes = windows_class.attributes

    @contextmanager
    def granted_attributes(api, sid, handles, job=None):
        case.stack.enter_context(file_grant(api, binary, sid, 0x001200A9))
        case.stack.enter_context(file_grant(api, active_file[0], sid, 0x0012019F))
        with original_attributes(api, sid, handles, job) as attributes:
            yield attributes

    monkeypatch.setattr(windows_class, "attributes", granted_attributes)
    peer = case.spawn(binary, ["wait"], media)
    peer_ids = case.ready(peer)
    sid_b = package_sid(native, peer)
    assert native.token(peer) == {"appcontainer": 1, "capabilities": 0}
    event = native.kernel.CreateEventW(None, True, False, None)
    native.check(event)
    case.host_events.append(event)
    native.kernel.GetCurrentThreadId.argtypes, native.kernel.GetCurrentThreadId.restype = [], wintypes.DWORD
    host_ids = [str(os.getpid()), str(native.kernel.GetCurrentThreadId()), str(event)]
    arguments = ["probe", *peer_ids, str(own), str(peer_file), *host_ids]
    ordinary = processes.run_owned([str(binary), *arguments], timeout=15, **processes.quiet_kwargs())
    assert ordinary.returncode == 0, ordinary.stderr
    control = parse_access(ordinary.stdout)
    assert control and all(value["opened"] for value in control.values()), control
    active_file[0] = own
    contender = case.spawn(binary, arguments, media)
    sid_a = package_sid(native, contender)
    assert native.token(contender) == {"appcontainer": 1, "capabilities": 0}
    output, error = contender.communicate(timeout=15)
    assert contender.returncode == 0, error
    access = parse_access(output)
    EVIDENCE.mkdir(parents=True, exist_ok=True)
    label = "current" if sid_a != sid_b else "baseline"
    (EVIDENCE / f"peer-host-{label}.json").write_text(json.dumps({
        "distinct_package_sids": sid_a != sid_b, "sid_a": sid_a, "sid_b": sid_b,
        "control": control, "actual": access, "peer_still_alive": peer.poll() is None,
        "tracked_profiles": len(set(case.created)),
    }, indent=2), encoding="utf8")
    assert sid_a != sid_b, "two actual owned policy jobs shared their package identity"
    assert access["file.own"] == {"opened": True, "error": 0}
    assert access["file.peer"] == {"opened": False, "error": 5}
    denied = {key: value for key, value in access.items() if key != "file.own"}
    assert all(not value["opened"] and value["error"] == 5 for value in denied.values()), denied
    assert peer.poll() is None and own.read_bytes() == b"owned A sentinel"
    assert peer_file.read_bytes() == b"owned B sentinel"


def profile_directory(api, sid):
    pointer = wintypes.LPVOID
    api._bind(api.security, "ConvertSidToStringSidW", [pointer, ctypes.POINTER(wintypes.LPWSTR)], wintypes.BOOL)
    api._bind(api.userenv, "GetAppContainerFolderPath", [wintypes.LPCWSTR, ctypes.POINTER(wintypes.LPWSTR)], ctypes.c_long)
    api._bind(api.kernel, "LocalFree", [pointer], pointer)
    text, folder = wintypes.LPWSTR(), wintypes.LPWSTR()
    api.checked(api.security.ConvertSidToStringSidW(sid, ctypes.byref(text)))
    try:
        api.status(api.userenv.GetAppContainerFolderPath(text, ctypes.byref(folder)))
        assert folder.value
        return Path(folder.value)
    finally:
        if folder:
            api.ole.CoTaskMemFree(ctypes.cast(folder, pointer))
        api.kernel.LocalFree(ctypes.cast(text, pointer))


def create_junction(api, link, target):
    """Native mount-point reparse point; no shell or symlink privilege."""
    api._bind(api.kernel, "DeviceIoControl", [wintypes.HANDLE, wintypes.DWORD, wintypes.LPVOID,
              wintypes.DWORD, wintypes.LPVOID, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD), wintypes.LPVOID], wintypes.BOOL)
    link.mkdir()
    handle = api.kernel.CreateFileW(str(link), 0x40000000, 7, None, 3, 0x02200000, None)
    api.checked(handle not in (None, ctypes.c_void_p(-1).value))
    try:
        substitute = ("\\??\\" + str(target.resolve(strict=True))).encode("utf-16-le")
        printed = str(target.resolve(strict=True)).encode("utf-16-le")
        names = substitute + b"\0\0" + printed + b"\0\0"
        payload = struct.pack("<IHHHHHH", 0xA0000003, 8 + len(names), 0,
                              0, len(substitute), len(substitute) + 2, len(printed)) + names
        storage, returned = ctypes.create_string_buffer(payload), wintypes.DWORD()
        api.checked(api.kernel.DeviceIoControl(handle, 0x000900A4, storage, len(payload),
                                               None, 0, ctypes.byref(returned), None))
    finally:
        api.kernel.CloseHandle(handle)
    assert link.is_junction()


def test_delete_profile_does_not_follow_hostile_junction_to_owned_outside_canary(pilot, tmp_path, request):
    """Profile API may remove our profile, never its junction target content."""
    api = pilot.candidate._Windows()
    api._bind(api.kernel, "RemoveDirectoryW", [wintypes.LPCWSTR], wintypes.BOOL)
    state = {"link": None, "profile_root": None}

    def cleanup():
        link, root = state["link"], state["profile_root"]
        if link is not None and os.path.lexists(link):
            assert root is not None and link.parent == root
            # RemoveDirectoryW removes the junction itself, without recursion.
            api.checked(api.kernel.RemoveDirectoryW(str(link)))
        pilot.native.delete_profile(pilot.candidate.PROFILE_NAME)

    request.addfinalizer(cleanup)  # before OS profile and owned canary creation
    outside = tmp_path / "outside-owned-canary"
    outside.mkdir()
    nested = outside / "nested"
    nested.mkdir()
    sentinel = outside / "keep.bin"
    descendant = nested / "also-keep.bin"
    sentinel.write_bytes(b"outside owned sentinel must survive profile deletion")
    descendant.write_bytes(b"nested owned sentinel must survive profile deletion")
    before = {path.relative_to(outside).as_posix(): hashlib.sha256(path.read_bytes()).hexdigest()
              for path in (sentinel, descendant)}
    with api.profile() as sid:
        directory = profile_directory(api, sid)
    # Windows returns the profile's AC child, not its package directory.
    assert directory.is_absolute() and directory.name == "AC"
    assert directory.parent.name.casefold() == pilot.candidate.PROFILE_NAME.casefold()
    assert directory.is_dir() and not directory.is_junction() and not directory.parent.is_junction()
    state["profile_root"] = directory
    link = directory / "owned-reparse-canary"
    state["link"] = link
    create_junction(api, link, outside)
    assert (link / sentinel.name).read_bytes() == sentinel.read_bytes(), "junction positive control failed"
    code = pilot.native.userenv.DeleteAppContainerProfile(pilot.candidate.PROFILE_NAME) & 0xffffffff
    after = {path.relative_to(outside).as_posix(): hashlib.sha256(path.read_bytes()).hexdigest()
             for path in (sentinel, descendant) if path.is_file()}
    EVIDENCE.mkdir(parents=True, exist_ok=True)
    (EVIDENCE / "hostile-reparse-delete.json").write_text(json.dumps({
        "delete_hresult": code, "before": before, "after": after,
        "outside_directory_exists": outside.is_dir(), "profile_directory_exists": directory.exists(),
        "link_exists": os.path.lexists(link), "production_recommendation": False,
    }, indent=2), encoding="utf8")
    assert code == 0
    assert outside.is_dir() and nested.is_dir() and after == before, "profile deletion traversed the hostile junction"


def test_durable_intent_precedes_native_profile_and_owner_release_removes_both(
        profile_case, media, monkeypatch):
    case, events, intents = profile_case, [], []
    module = case.candidate
    original = module.os.fsync

    def fsync(descriptor):
        original(descriptor)
        events.append("fsync-complete")

    def before_create(_api, name, _args):
        records = case.records()
        assert len(records) == 1 and events
        value = json.loads(records[0].read_text())
        assert records[0].name == name.rsplit(".", 1)[-1] + ".json"
        assert value == {"version": 1, "signature": "MDA_NATIVE_PROFILE_V1", "profile": name,
                         "pid": os.getpid(), "born": psutil.Process().create_time()}
        intents.append(value)

    monkeypatch.setattr(module.os, "fsync", fsync)
    case.on_create = before_create
    child = case.probe(media)
    assert len(intents) == 1
    record = case.records()[0]
    updated = json.loads(record.read_text())
    assert updated["child_pid"] == child.pid and updated["child_started"] > 0
    directory = case.profile_directories[intents[0]["profile"]]
    assert directory.is_dir(), "finished child still has an unreleased owner lease"
    case.api.release_owned(child)
    assert not case.records() and not directory.exists()


@pytest.mark.parametrize("failure", ["initial_fsync", "create_profile", "bind_update", "attributes"])
def test_launch_setup_failures_retire_profile_journal_and_allow_next_policy_probe(
        profile_case, media, monkeypatch, failure):
    case, observed = profile_case, []
    module = case.candidate

    def native_created(api, info):
        duplicate = api.duplicate(int(info.process), 0x00101000, inherit=False)
        case.host_events.append(duplicate)
        observed.append((api, duplicate))

    case.on_process = native_created
    with monkeypatch.context() as fault:
        def unavailable(*_args, **_kwargs):
            raise OSError(28, "controlled owned native launch failure")
        if failure == "initial_fsync":
            fault.setattr(module.os, "fsync", unavailable)
        elif failure == "create_profile":
            case.on_create = lambda *_args: 0x80070005
        elif failure == "bind_update":
            fault.setattr(module.state_file, "replace", unavailable)
        else:
            @contextmanager
            def refused_attributes(*_args, **_kwargs):
                unavailable()
                yield
            fault.setattr(module._Windows().__class__, "attributes", refused_attributes)
        with pytest.raises(OSError):
            case.probe(media)
    case.on_create = None
    assert len(observed) == int(failure == "bind_update")
    for api, handle in observed:
        assert api.kernel.WaitForSingleObject(handle, 0) == 0, "failed constructor left its real child alive"
    assert not case.records()
    assert all(not path.exists() for path in case.profile_directories.values())
    assert not case.api._OWNED
    healthy = case.probe(media)
    case.api.release_owned(healthy)
    assert not case.records()


def dead_identity():
    result = processes.run_owned([sys.executable, "-c",
        "import os,json,psutil; print(json.dumps({'pid':os.getpid(),'born':psutil.Process().create_time()}))"],
        timeout=15, **processes.quiet_kwargs())
    assert result.returncode == 0, result.stderr
    value = json.loads(result.stdout)
    assert not psutil.pid_exists(value["pid"])
    return value


def register_owned_profile(case, key):
    api = case.candidate._Windows()
    name = case.candidate.PROFILE_NAME[:30] + "." + key
    sid = wintypes.LPVOID()
    api.status(api.userenv.CreateAppContainerProfile(name, "MDA native test", "Owned recovery test",
                                                    None, 0, ctypes.byref(sid)))
    api.security.FreeSid(sid)
    return name


def signed_record(case, key, identity):
    return {"signature": "MDA_NATIVE_PROFILE_V1", "version": 1,
            "profile": case.candidate.PROFILE_NAME[:30] + "." + key, **identity}


def test_delete_failure_keeps_profile_intent_then_dead_owner_recovery_finishes(profile_case, media):
    case = profile_case
    child = case.probe(media)
    record = case.records()[0]
    value = json.loads(record.read_text())
    directory = case.profile_directories[value["profile"]]
    case.on_delete = lambda *_args: 0x80070005
    case.api.release_owned(child)
    case.on_delete = None
    assert record.is_file() and directory.is_dir()
    assert case.candidate.recover_profiles() is False, "a live record owner must veto recovery"
    assert record.is_file() and directory.is_dir()
    value.update(dead_identity())
    record.write_text(json.dumps(value), encoding="utf8")
    assert case.candidate.recover_profiles() is True
    assert not record.exists() and not directory.exists()


@pytest.mark.parametrize("suffix", ["json", "tmp"])
def test_actual_dead_owner_record_recovers_only_its_registered_profile(profile_case, suffix):
    case, key = profile_case, uuid.uuid4().hex
    root = case.candidate.profile_records_root()
    root.mkdir(parents=True)
    name = register_owned_profile(case, key)
    value = signed_record(case, key, dead_identity())
    record = root / f"{key}.{suffix}"
    record.write_text(json.dumps(value), encoding="utf8")
    directory = case.profile_directories[name]
    assert directory.is_dir()
    assert case.candidate.recover_profiles() is True
    assert not record.exists() and not directory.exists()


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("neighbor", ["live_child", "malformed"])
def test_interrupted_update_neighbor_vetoes_profile_deletion_in_either_iteration_order(
        profile_case, media, monkeypatch, reverse, neighbor):
    case = profile_case
    child = case.spawn(case.pilot.directory / "ffprobe.exe", ["-v", "error", "-show_packets",
                       "-of", "json", "-fd", "0", "fd:"], media)
    # Real FFprobe fills its captured output and stays live without a fake
    # sleeper or simulated PID. Do not consume the rest before recovery.
    first = []
    reader = threading.Thread(target=lambda: first.append(child.stdout.read(1)), daemon=True)
    case.readers.append(reader)
    reader.start()
    reader.join(5)
    assert not reader.is_alive() and first == [b"{"] and child.poll() is None
    record = case.records()[0]
    live = json.loads(record.read_text())
    stale = {key: value for key, value in live.items() if key not in {"child_pid", "child_started"}}
    stale.update(dead_identity())
    record.write_text(json.dumps(stale), encoding="utf8")
    temporary = record.with_suffix(".tmp")
    temporary.write_text(json.dumps({**stale, "child_pid": child.pid,
        "child_started": psutil.Process(child.pid).create_time()}) if neighbor == "live_child" else "{broken",
        encoding="utf8")
    before = record.read_bytes(), temporary.read_bytes()
    entries = case.candidate._profile_entries
    monkeypatch.setattr(case.candidate, "_profile_entries",
        lambda **options: sorted(entries(**options), key=lambda path: path.suffix, reverse=reverse))
    deleted_before = len(case.deleted)
    assert case.candidate.recover_profiles() is False
    assert len(case.deleted) == deleted_before
    assert (record.read_bytes(), temporary.read_bytes()) == before
    assert child.poll() is None and case.profile_directories[live["profile"]].is_dir()
    # Restore the actual owner's record and remove only this test's neighbor.
    record.write_text(json.dumps(live), encoding="utf8")
    temporary.unlink()


def test_uuid_record_collision_preserves_foreign_intent_and_never_allocates_os_profile(
        profile_case, media, monkeypatch):
    case, key = profile_case, uuid.uuid4().hex
    root = case.candidate.profile_records_root()
    root.mkdir(parents=True)
    foreign = root / f"{key}.json"
    original = json.dumps(signed_record(case, key, {"pid": os.getpid(), "born": psutil.Process().create_time()}))
    foreign.write_text(original, encoding="utf8")
    monkeypatch.setattr(case.candidate.uuid, "uuid4", lambda: uuid.UUID(hex=key))
    with pytest.raises(OSError):
        case.probe(media)
    assert not case.created and foreign.read_text() == original
    assert not case.api._OWNED


def test_real_native_hresult_rejection_is_reported_as_oserror(pilot):
    api = pilot.candidate._Windows()
    # The API rejects a name exceeding its documented 64-character maximum.
    # This cannot identify an existing profile and allocates no native object.
    code = api.userenv.DeleteAppContainerProfile("MDA.Test.Invalid." + "x" * 80)
    assert code != 0, "native HRESULT refusal positive control was not reached"
    with pytest.raises(OSError):
        api.status(code)


@pytest.mark.parametrize("kind", ["active", "foreign", "future_version", "oversized", "nonfinite", "reparse_record",
                                  "retained_false", "retained_integer"])
def test_recovery_preserves_untrusted_or_active_record_and_its_real_profile(profile_case, tmp_path, kind):
    case, key = profile_case, uuid.uuid4().hex
    root = case.candidate.profile_records_root()
    root.mkdir(parents=True)
    name = register_owned_profile(case, key)
    identity = {"pid": os.getpid(), "born": psutil.Process().create_time()} if kind == "active" else dead_identity()
    value = signed_record(case, key, identity)
    if kind == "foreign":
        value["profile"] = "MDA.Foreign." + key
    elif kind == "future_version":
        value["version"] = 2
    elif kind == "nonfinite":
        value["born"] = float("nan")
    elif kind == "retained_false":
        # Only the exact JSON true is a retention marker; anything else is
        # an invalid record, never permission to delete or to drop it.
        value["retained"] = False
    elif kind == "retained_integer":
        value["retained"] = 1  # equals True in Python, but is not JSON true
    record = root / f"{key}.json"
    canary = tmp_path / "outside-record-target"
    canary.mkdir()
    sentinel = canary / "keep.bin"
    sentinel.write_bytes(b"outside record canary")
    if kind == "reparse_record":
        api = case.candidate._Windows()
        api._bind(api.kernel, "RemoveDirectoryW", [wintypes.LPCWSTR], wintypes.BOOL)
        case.stack.callback(lambda: api.checked(api.kernel.RemoveDirectoryW(str(record))))
        create_junction(api, record, canary)
    else:
        raw = json.dumps(value)
        if kind == "oversized":
            raw += " " * (4097 - len(raw.encode("utf8")))
        record.write_text(raw, encoding="utf8")
    before = None if kind == "reparse_record" else record.read_bytes()
    deleted = len(case.deleted)
    assert case.candidate.recover_profiles() is False
    assert len(case.deleted) == deleted and case.profile_directories[name].is_dir()
    if before is not None:
        assert record.read_bytes() == before
    else:
        assert record.is_junction()
    assert sentinel.read_bytes() == b"outside record canary"


def output_identity(api, path):
    """Independent FILE_ID_INFO of one test-owned staging file."""
    handle = api.kernel.CreateFileW(str(path), 0x80, 7, None, 3, 0x00200000, None)
    api.checked(handle not in (None, ctypes.c_void_p(-1).value))
    try:
        storage = ctypes.create_string_buffer(24)
        api.checked(api.kernel.GetFileInformationByHandleEx(handle, 18, storage, len(storage)))
        return {"path": str(path), "volume": int.from_bytes(storage.raw[:8], "little"), "file": storage.raw[8:24].hex()}
    finally:
        api.kernel.CloseHandle(handle)


@pytest.mark.parametrize("marked", ["json", "tmp"])
def test_retained_dead_owner_record_retires_receipt_and_output_grant_without_profile_deletion(
        profile_case, tmp_path, monkeypatch, request, marked):
    """A durable retention marker in either record version vetoes OS deletion."""
    from mediadl.utils import paths
    case, key = profile_case, uuid.uuid4().hex
    monkeypatch.setattr(paths, "temp_root", lambda: tmp_path)
    root = case.candidate.profile_records_root()
    root.mkdir(parents=True)
    name = register_owned_profile(case, key)
    directory = case.profile_directories[name]
    api, sid = case.candidate._Windows(), wintypes.LPVOID()
    output = tmp_path / "retained-owned-output.mp4"
    output.write_bytes(b"retained output sentinel")
    api.status(api.userenv.DeriveAppContainerSidFromAppContainerName(name, ctypes.byref(sid)))
    try:
        package = api.sid_text(sid)
        # Actual package RW ACE on the exact pinned test file; restored at teardown.
        case.stack.enter_context(file_grant(api, output, sid, 0x0012019F))
    finally:
        api.security.FreeSid(sid)
    value = {**signed_record(case, key, dead_identity()), "output": output_identity(api, output)}
    # An interrupted update can leave the marker only in the new .tmp version.
    versions = {"json": {**value, "retained": True}} if marked == "json" else {
        "json": value, "tmp": {**value, "retained": True}}
    for suffix, content in versions.items():
        (root / f"{key}.{suffix}").write_text(json.dumps(content), encoding="utf8")
    before = output_security_text(case, api, output)
    deleted = len(case.deleted)
    recovered = case.candidate.recover_profiles()
    after = output_security_text(case, api, output)
    facts = {"marked": marked, "recovered": recovered, "production_delete_calls": case.deleted[deleted:],
             "receipts_after": [record.name for record in case.records()],
             "output_grant_before": package in before, "output_grant_after": package in after,
             "output_preserved": output.read_bytes() == b"retained output sentinel",
             "profile_directory_after": directory.is_dir(), "registered": None}
    if facts["profile_directory_after"]:
        # Actual OS registration remains: a fresh creation is refused.
        sid = wintypes.LPVOID()
        code = api.userenv.CreateAppContainerProfile(name, "MDA retained check", "Existing own profile",
                                                     None, 0, ctypes.byref(sid)) & 0xFFFFFFFF
        if sid:
            api.security.FreeSid(sid)
        facts["registered"] = hex(code)
    label = "baseline" if request.config.getoption("--security-baseline-revision", default="") else "current"
    RETENTION_EVIDENCE.mkdir(parents=True, exist_ok=True)
    (RETENTION_EVIDENCE / f"retained-record-{marked}-{label}.json").write_text(json.dumps(facts, indent=2),
                                                                                encoding="utf8")
    assert facts["production_delete_calls"] == [], ("recovery deleted a retained profile", facts)
    assert recovered is True and facts["receipts_after"] == [], facts
    assert facts["output_grant_before"] and not facts["output_grant_after"] and facts["output_preserved"], facts
    assert facts["profile_directory_after"] and facts["registered"] == hex(0x800700B7), facts
    # Own cleanup after assertions: this test profile has no registry link.
    case.pilot.native.delete_profile(name)
    assert not directory.exists()


def test_reparse_journal_root_and_entry_limit_fail_before_profile_allocation(
        profile_case, media, tmp_path):
    case = profile_case
    root = case.candidate.profile_records_root()
    root.parent.mkdir(parents=True)
    outside = tmp_path / "outside-journal-target"
    outside.mkdir()
    sentinel = outside / "keep.bin"
    sentinel.write_bytes(b"outside journal sentinel")
    api = case.candidate._Windows()
    api._bind(api.kernel, "RemoveDirectoryW", [wintypes.LPCWSTR], wintypes.BOOL)
    case.stack.callback(lambda: api.checked(api.kernel.RemoveDirectoryW(str(root))) if root.is_junction() else None)
    create_junction(api, root, outside)
    try:
        assert case.candidate.recover_profiles() is False
        with pytest.raises(OSError):
            case.probe(media)
        assert not case.created and sentinel.read_bytes() == b"outside journal sentinel"
    finally:
        api.checked(api.kernel.RemoveDirectoryW(str(root)))
    root.mkdir()
    for index in range(129):
        (root / f"unknown-{index}").write_bytes(b"owned bounded scan sentinel")
    assert case.candidate.recover_profiles() is False
    with pytest.raises(OSError):
        case.probe(media)
    assert not case.created and len(list(root.iterdir())) == 129


PROFILE_CREATOR = r'''import ctypes,json,os,subprocess,sys
from pathlib import Path
sys.path.insert(0,sys.argv[1])
from mediadl.utils import paths,processes,windows_media_sandbox as sandbox
data,binary,media,profile=sys.argv[2:]
paths.app_data_dir=lambda:Path(data)
sandbox.PROFILE_NAME=profile
original=sandbox._Windows
def windows():
    api=original();create=api.userenv.CreateAppContainerProfile
    def allocate(name,*args):
        result=create(name,*args)
        assert result==0,result
        print(json.dumps({'profile':name}),flush=True)
        os._exit(73)
    api.userenv.CreateAppContainerProfile=allocate
    return api
sandbox._Windows=windows
policy=processes.media_probe_policy(Path(binary))
with open(media,'rb') as stream:
    processes.popen_owned([binary,'-v','error','-show_format','-of','json','-fd','0','fd:'],
        stdin=stream,stdout=subprocess.PIPE,stderr=subprocess.PIPE,close_fds=True,
        popen_factory=policy.popen_factory,resource_limits=policy.resource_limits,
        atomic_job=policy.atomic_job,**processes.quiet_kwargs())
raise AssertionError('native profile crash checkpoint was not reached')
'''


def test_abrupt_creator_after_actual_profile_allocation_recovers_its_durable_intent(
        profile_case, media, tmp_path):
    from mediadl.utils import paths
    case = profile_case
    helper = tmp_path / "profile_creator.py"
    helper.write_text(PROFILE_CREATOR, encoding="utf8")
    result = processes.run_owned([sys.executable, str(helper), str(ROOT / "src"), str(paths.app_data_dir()),
        str(case.pilot.directory / "ffprobe.exe"), str(media), case.candidate.PROFILE_NAME],
        timeout=20, **processes.quiet_kwargs())
    assert result.returncode == 73, result.stderr
    name = json.loads(result.stdout)["profile"]
    assert name.startswith(case.candidate.PROFILE_NAME[:30] + ".")
    case.created.append(name)  # observed successful native allocation in our crashed child
    api, sid = case.candidate._Windows(), wintypes.LPVOID()
    api.status(api.userenv.DeriveAppContainerSidFromAppContainerName(name, ctypes.byref(sid)))
    try:
        directory = profile_directory(api, sid).parent
    finally:
        api.security.FreeSid(sid)
    case.profile_directories[name] = directory
    records = case.records()
    assert len(records) == 1 and directory.is_dir()
    value = json.loads(records[0].read_text())
    assert value["profile"] == name and not psutil.pid_exists(value["pid"])
    assert "child_pid" not in value
    assert case.candidate.recover_profiles() is True
    assert not directory.exists() and not case.records()


def test_foreign_temporary_collision_is_not_removed_after_failed_child_binding(profile_case, media):
    case, occupied, observed = profile_case, [], []

    def native_created(api, info):
        duplicate = api.duplicate(int(info.process), 0x00101000, inherit=False)
        case.host_events.append(duplicate)
        observed.append((api, duplicate))
        temporary = case.records()[0].with_suffix(".tmp")
        temporary.write_bytes(b"foreign interrupted update sentinel")
        occupied.append(temporary)

    case.on_process = native_created
    with pytest.raises(OSError):
        case.probe(media)
    case.on_process = None
    assert len(observed) == 1 and observed[0][0].kernel.WaitForSingleObject(observed[0][1], 0) == 0
    assert len(occupied) == 1 and occupied[0].read_bytes() == b"foreign interrupted update sentinel"
    assert all(not directory.exists() for directory in case.profile_directories.values())
    assert case.candidate.recover_profiles() is False
    assert occupied[0].read_bytes() == b"foreign interrupted update sentinel"
    healthy = case.probe(media)
    case.api.release_owned(healthy)
    assert case.records() == occupied


def test_owner_release_preserves_atomically_replaced_foreign_record(profile_case, media):
    case = profile_case
    child = case.probe(media)
    record = case.records()[0]
    value = json.loads(record.read_text())
    original = record.stat()
    foreign = record.parent.parent / "owned-foreign-replacement"
    sentinel = b'{"foreign":"unrelated replacement sentinel"}'
    foreign.write_bytes(sentinel)
    foreign.replace(record)
    assert (record.stat().st_dev, record.stat().st_ino) != (original.st_dev, original.st_ino)
    case.api.release_owned(child)
    assert not case.profile_directories[value["profile"]].exists()
    assert record.read_bytes() == sentinel
    assert case.candidate.recover_profiles() is False
    assert record.read_bytes() == sentinel


def unimpersonated(api):
    api._bind(api.security, "OpenThreadToken", [wintypes.HANDLE, wintypes.DWORD,
              wintypes.BOOL, ctypes.POINTER(wintypes.HANDLE)], wintypes.BOOL)
    api._bind(api.kernel, "GetCurrentThread", [], wintypes.HANDLE)
    token = wintypes.HANDLE()
    opened = api.security.OpenThreadToken(api.kernel.GetCurrentThread(), 8, True, ctypes.byref(token))
    if opened:
        api.kernel.CloseHandle(token)
    assert not opened and ctypes.get_last_error() == 1008, "creator thread retained an impersonation token"


def security_text(api, descriptor, information=7):
    pointer, text = wintypes.LPVOID, wintypes.LPWSTR()
    api._bind(api.security, "ConvertSecurityDescriptorToStringSecurityDescriptorW",
              [pointer, wintypes.DWORD, wintypes.DWORD, ctypes.POINTER(wintypes.LPWSTR), pointer], wintypes.BOOL)
    try:
        api.checked(api.security.ConvertSecurityDescriptorToStringSecurityDescriptorW(
            descriptor, 1, information, ctypes.byref(text), None))
        return text.value
    finally:
        if text:
            api.kernel.LocalFree(ctypes.cast(text, pointer))


def output_security_text(case, api, path):
    required = wintypes.DWORD()
    case.pilot.native.security.GetFileSecurityW(str(path), 4, None, 0, ctypes.byref(required))
    assert required.value
    storage = ctypes.create_string_buffer(required.value)
    case.pilot.native.check(case.pilot.native.security.GetFileSecurityW(
        str(path), 4, storage, len(storage), ctypes.byref(required)))
    return security_text(api, storage, 4)


def registry_snapshot(api, child):
    """Read only two API-mapped roots of this exact owned live peer token."""
    pointer = wintypes.LPVOID
    api._bind(api.userenv, "GetAppContainerRegistryLocation",
              [wintypes.DWORD, ctypes.POINTER(wintypes.HANDLE)], ctypes.c_long)
    api._bind(api.security, "ImpersonateLoggedOnUser", [wintypes.HANDLE], wintypes.BOOL)
    api._bind(api.security, "RevertToSelf", [], wintypes.BOOL)
    api._bind(api.security, "RegCloseKey", [wintypes.HANDLE], ctypes.c_long)
    api._bind(api.security, "RegQueryInfoKeyW", [wintypes.HANDLE, wintypes.LPWSTR,
              ctypes.POINTER(wintypes.DWORD), pointer, *([ctypes.POINTER(wintypes.DWORD)] * 7),
              ctypes.POINTER(wintypes.FILETIME)], ctypes.c_long)
    token, roots = wintypes.HANDLE(), []
    api.checked(api.security.OpenProcessToken(int(child._handle), 0xA, ctypes.byref(token)))
    try:
        api.checked(api.security.ImpersonateLoggedOnUser(token))
        try:
            for view in (0x100, 0x200):
                key = wintypes.HANDLE()
                api.status(api.userenv.GetAppContainerRegistryLocation(0x20019 | view, ctypes.byref(key)))
                assert key.value
                roots.append((view, int(key.value)))
        finally:
            api.checked(api.security.RevertToSelf())
        result = []
        for view, key in roots:
            descriptor = pointer()
            api.status(api.security.GetSecurityInfo(key, 4, 7, None, None, None, None, ctypes.byref(descriptor)))
            try:
                counts, modified = [wintypes.DWORD() for _ in range(7)], wintypes.FILETIME()
                api.status(api.security.RegQueryInfoKeyW(key, None, None, None,
                    *(ctypes.byref(value) for value in counts), ctypes.byref(modified)))
                result.append({"view": view, "sddl": security_text(api, descriptor), "metadata": [value.value for value in counts],
                               "modified": (modified.dwHighDateTime << 32) | modified.dwLowDateTime})
            finally:
                api.kernel.LocalFree(descriptor)
        return result
    finally:
        for _view, key in roots:
            api.status(api.security.RegCloseKey(key))
        api.kernel.CloseHandle(token)
        unimpersonated(api)


def suspended_observer(case):
    observed = []

    def created(api, info):
        duplicate = api.duplicate(int(info.process), 0x00101001, inherit=False)
        case.host_events.append(duplicate)

        def retire():
            if api.kernel.WaitForSingleObject(duplicate, 0) == 258:
                api.checked(api.kernel.TerminateProcess(duplicate, 99))
            assert api.kernel.WaitForSingleObject(duplicate, 5000) == 0

        case.stack.callback(retire)  # exact-handle safety cleanup, after assertions
        observed.append((api, duplicate, int(info.pid)))

    case.on_process = created
    return observed


@pytest.mark.parametrize("identity", ["primary", "thread"])
def test_registry_identity_refusal_never_opens_foreign_roots_or_resumes_child(
        profile_case, media, monkeypatch, identity):
    case = profile_case
    # Actual peer remains alive on a full FFprobe pipe, with a distinct profile.
    peer = case.spawn(case.pilot.directory / "ffprobe.exe",
                      ["-v", "error", "-show_packets", "-of", "json", "-fd", "0", "fd:"], media)
    first = []
    reader = threading.Thread(target=lambda: first.append(peer.stdout.read(1)), daemon=True)
    case.readers.append(reader)
    reader.start()
    reader.join(5)
    assert not reader.is_alive() and first == [b"{"] and peer.poll() is None
    foreign_sid = package_sid(case.pilot.native, peer)
    real_windows = case.candidate._Windows
    before = registry_snapshot(real_windows(), peer)
    observed, identities, opened, changed, resumed = suspended_observer(case), [], [], [], []
    real_resume = case.api._WindowsJob.assign_and_resume

    def windows():
        api = real_windows()
        token_sid = getattr(api, "_token_sid", None)
        locate, set_security = api.userenv.GetAppContainerRegistryLocation, api.security.SetSecurityInfo

        def selected(token, kind):
            if kind == 31:
                identities.append(kind)
                if len(identities) == (1 if identity == "primary" else 2):
                    return foreign_sid
            assert token_sid is not None
            return token_sid(token, kind)

        def locate_tracked(*args):
            opened.append(True)
            return locate(*args)

        def set_tracked(handle, kind, *args):
            if kind == 4:
                changed.append(int(handle))
            return set_security(handle, kind, *args)

        api._token_sid = selected  # Old baseline has no hook: real successful launch is RED.
        api.userenv.GetAppContainerRegistryLocation = locate_tracked
        api.security.SetSecurityInfo = set_tracked
        return api

    def resume(job, child, **options):
        resumed.append(child.pid)
        return real_resume(job, child, **options)

    try:
        with monkeypatch.context() as fault:
            fault.setattr(case.candidate, "_Windows", windows)
            fault.setattr(case.api._WindowsJob, "assign_and_resume", resume)
            with pytest.raises(OSError, match="identity does not match"):
                case.probe(media)
        assert len(observed) == 1 and len(identities) == (1 if identity == "primary" else 2)
        assert not opened and not changed and not resumed
        for api, handle, _pid in observed:
            assert api.kernel.WaitForSingleObject(handle, 0) == 0, "rejected real suspended child survived"
            unimpersonated(api)
        after = registry_snapshot(real_windows(), peer)
        assert peer.poll() is None and after == before
        assert len(case.records()) == 1, "only the active peer's journal should remain"
        REGISTRY_EVIDENCE.mkdir(parents=True, exist_ok=True)
        (REGISTRY_EVIDENCE / f"wrong-{identity}-identity.json").write_text(json.dumps({
            "created_pid": observed[0][2], "wait_before_cleanup": 0, "resume_calls": resumed,
            "registry_open_calls": opened, "registry_dacl_calls": changed,
            "identity_checks": len(identities), "foreign_peer_alive": True,
            "foreign_before": before, "foreign_after": after, "thread_restored": True,
        }, indent=2), encoding="utf8")
    finally:
        case.on_process = None
        case.api.stop_tree(peer)
        peer.wait(timeout=5)
        case.api.release_owned(peer)
    assert not case.records()
    healthy = case.probe(media)
    case.api.release_owned(healthy)
    assert not case.records()


def test_second_registry_view_refusal_reverts_closes_first_hkey_and_next_probe_works(
        profile_case, media, monkeypatch):
    case = profile_case
    real_windows = case.candidate._Windows
    observed, opened, closed, reverts, resumed = suspended_observer(case), [], [], [], []
    real_resume = case.api._WindowsJob.assign_and_resume

    def windows():
        api = real_windows()
        locate, close, revert = (api.userenv.GetAppContainerRegistryLocation,
                                api.security.RegCloseKey, api.security.RevertToSelf)

        def location(access, result):
            if opened:
                return ctypes.c_long(0x80070005).value
            status = locate(access, result)
            if status == 0:
                opened.append(int(ctypes.cast(result, ctypes.POINTER(wintypes.HANDLE))[0]))
            return status

        def closing(key):
            result = close(key)
            closed.append((int(key), result))
            return result

        def reverting():
            result = revert()
            reverts.append(bool(result))
            return result

        api.userenv.GetAppContainerRegistryLocation = location
        api.security.RegCloseKey = closing
        api.security.RevertToSelf = reverting
        return api

    def resume(job, child, **options):
        resumed.append(child.pid)
        return real_resume(job, child, **options)

    with monkeypatch.context() as fault:
        fault.setattr(case.candidate, "_Windows", windows)
        fault.setattr(case.api._WindowsJob, "assign_and_resume", resume)
        with pytest.raises(OSError):
            case.probe(media)
    assert len(opened) == 1 and closed == [(opened[0], 0)] and reverts == [True]
    assert not resumed and len(observed) == 1
    api, handle, _pid = observed[0]
    assert api.kernel.WaitForSingleObject(handle, 0) == 0
    unimpersonated(api)
    assert not case.records() and all(not path.exists() for path in case.profile_directories.values())
    assert not case.api._OWNED
    REGISTRY_EVIDENCE.mkdir(parents=True, exist_ok=True)
    (REGISTRY_EVIDENCE / "second-view-refusal.json").write_text(json.dumps({
        "created_pid": observed[0][2], "wait_before_cleanup": 0, "resume_calls": resumed,
        "opened": opened, "closed": closed, "reverts": reverts, "thread_restored": True,
        "receipts_removed": True, "profile_directories_removed": True,
    }, indent=2), encoding="utf8")
    case.on_process = None
    healthy = case.probe(media)
    case.api.release_owned(healthy)
    assert not case.records()


def registry_fatal_creator():
    """Reuse the actual atomic creator/observer; move its checkpoint to revert."""
    source = CREATOR.replace("import ctypes,", "import logging,ctypes,", 1)
    source = source.replace("binary,media,profile,observer,data=sys.argv[4:]",
                            "binary,media,profile,observer,data,output=sys.argv[4:]")
    source = source.replace("paths.app_data_dir=lambda:Path(data)",
                            "paths.app_data_dir=lambda:Path(data)\npaths.temp_root=lambda:Path(output).parent")
    source = source.replace("'atomic_requested':bool(job)}",
        "'atomic_requested':bool(job),'profile':json.loads(next(sandbox.profile_records_root().glob('*.json')).read_text())['profile']}")
    source = source.replace("  os._exit(73)\n", "  return result\n")
    source = source.replace(" actual.kernel.CreateProcessW=create\n",
        " actual.kernel.CreateProcessW=create\n actual.security.RevertToSelf=lambda:False\n")
    source = source.replace("sandbox._Windows=windows\n", """sandbox._Windows=windows
class Throwing(logging.Handler):
 def emit(self,record):
  print('THROWING_CRITICAL_HANDLER',flush=True)
  raise RuntimeError('controlled critical handler failure')
sandbox.log.addHandler(Throwing());sandbox.log.setLevel(logging.CRITICAL)
""")
    source = source.replace("sandbox.popen_factory(Path(binary))",
                            "sandbox.popen_factory(Path(binary),output_path=Path(output))")
    assert source != CREATOR and "os._exit(73)" not in source
    return source


def test_actual_registry_revert_failure_is_fatal_even_when_critical_handler_throws(
        profile_case, selected_sources, media, tmp_path, monkeypatch, request):
    """Fatal revert happens inside the seal: the receipt is still retained.

    Since the pessimistic marker (bound with the child, withdrawn only by a
    verified seal), recovery retires receipt and output grant but never
    deletes this profile; the test removes its own unseeded profile itself.
    """
    from mediadl.utils import paths

    case, oracle = profile_case, KernelOracle()
    _api, owner_source, sandbox_source = selected_sources
    monkeypatch.setattr(paths, "temp_root", lambda: tmp_path)
    # Existing case owns the creator, duplicated observer and exact recovery.
    case.stack.callback(case.candidate.recover_profiles)
    helper = tmp_path / "registry_fatal_creator.py"
    helper.write_text(registry_fatal_creator(), encoding="utf8")
    output = tmp_path / "owned-output.mp4"
    creator = case.api.popen_owned([sys.executable, str(helper), str(ROOT / "src"),
        str(owner_source), str(sandbox_source), str(case.pilot.directory / "ffprobe.exe"), str(media),
        case.candidate.PROFILE_NAME, str(os.getpid()), str(paths.app_data_dir()), str(output)],
        stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        **case.api.quiet_kwargs())
    case.children.append(creator)
    stdout, stderr = creator.communicate(timeout=20)
    lines = stdout.decode("utf8").splitlines()
    observed = json.loads(next(line for line in lines if line.startswith("{")))
    handle, name = observed["handle"], observed["profile"]
    case.host_events.append(handle)
    case.created.append(name)
    observed.update(creator_exit=creator.returncode, throwing_handler="THROWING_CRITICAL_HANDLER" in lines,
                    wait_before_cleanup=oracle.kernel.WaitForSingleObject(handle, 3000),
                    cleanup_executed=False)
    # Receipts of this contract live with the retention package; the 05.11
    # receipts in REGISTRY_EVIDENCE stay as historical evidence.
    RETENTION_EVIDENCE.mkdir(parents=True, exist_ok=True)
    label = "baseline" if request.config.getoption("--security-baseline-revision", default="") else "current"
    receipt_path = RETENTION_EVIDENCE / f"fatal-revert-{label}.json"
    receipt_path.write_text(json.dumps(observed, indent=2), encoding="utf8")
    (RETENTION_EVIDENCE / f"fatal-revert-{label}.stderr").write_bytes(stderr)
    assert creator.returncode == 126, stderr.decode("utf8", "replace")
    api, sid = case.candidate._Windows(), wintypes.LPVOID()
    api.status(api.userenv.DeriveAppContainerSidFromAppContainerName(name, ctypes.byref(sid)))
    try:
        package = api.sid_text(sid)
        directory = profile_directory(api, sid).parent
    finally:
        api.security.FreeSid(sid)
    case.profile_directories[name] = directory
    assert observed["throwing_handler"] and observed["member_before_factory_return"]
    assert oracle.kernel.GetProcessId(handle) == observed["pid"]
    assert oracle.created(handle) == observed["created"]
    assert observed["wait_before_cleanup"] == 0, "creator exit left its actual suspended child alive"
    records = case.records()
    assert len(records) == 1 and directory.is_dir() and output.is_file()
    receipt = json.loads(records[0].read_text())
    assert receipt["profile"] == name and receipt["child_pid"] == observed["pid"]
    before_security = output_security_text(case, api, output)
    assert receipt["output"]["path"] == str(output) and package in before_security
    deleted = len(case.deleted)
    recovered = case.candidate.recover_profiles()
    after_security = output_security_text(case, api, output)
    observed.update(receipt=receipt, recovered=recovered, recovery_delete_calls=case.deleted[deleted:],
                    receipts_after=[record.name for record in case.records()],
                    profile_directory_after=directory.is_dir(), output_grant_before=before_security,
                    output_grant_after=after_security, output_empty=output.read_bytes() == b"")
    receipt_path.write_text(json.dumps(observed, indent=2), encoding="utf8")
    # Baseline 342c68d1 RED: no durable marker, recovery deletes the profile.
    assert receipt.get("retained") is True, "fatal revert inside the seal left a deletable receipt"
    assert observed["recovery_delete_calls"] == [], "recovery deleted a profile whose seal never completed"
    assert recovered is True and not case.records() and package not in after_security
    assert observed["profile_directory_after"], "unverified profile was not retained"
    assert observed["output_empty"], "suspended child unexpectedly executed before fatal setup refusal"
    # Own cleanup after every assertion: this fresh profile was never seeded,
    # so it holds no link that the OS deletion could follow.
    case.pilot.native.delete_profile(name)
    assert not directory.exists()
    healthy = case.probe(media)
    case.api.release_owned(healthy)
    assert not case.records()
