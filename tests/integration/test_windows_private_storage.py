"""Owned native private storage: actual codec, hostile inventory and recovery.

The existing ProfileCase owns every native profile/process and its cleanup.
Seeding happens after the real fresh profile allocation, before production
sealing; no user profile or registry ACL is modified by this module.
"""
from __future__ import annotations

import ctypes
import hashlib
import json
import os
import subprocess
import sys
from contextlib import contextmanager
from ctypes import wintypes
from pathlib import Path

import psutil
import pytest

from mediadl.utils import paths, processes
from tests.integration.test_windows_atomic_job import selected_sources as selected_sources
from tests.integration.test_windows_media_identity import file_grant, parse_access
from tests.integration.test_windows_media_sandbox import media as media
from tests.integration.test_windows_media_sandbox import pilot as pilot
from tests.integration.test_windows_profile_lifecycle import (
    create_junction,
    profile_directory,
)
from tests.integration.test_windows_profile_lifecycle import profile_case as profile_case
from tests.integration.test_windows_remux_sandbox import copy_arguments, spawn_remux, vendor_ffmpeg

ROOT = Path(__file__).resolve().parents[2]
EVIDENCE = ROOT / "Windows/work/windows-resource-boundary-20261104/production"
pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="native Windows private storage")


@pytest.fixture
def private_case(profile_case, monkeypatch, request):
    case = profile_case
    # Different prefix from the concurrently tested remux/LPAC resources.
    monkeypatch.setattr(case.candidate, "PROFILE_NAME", "MDA.Test.PrivateFS.v1")
    case.storage_roots, case.seeds, case.spawned = [], None, []
    case.on_process = lambda _api, info: case.spawned.append(int(info.pid))
    original_windows = case.candidate._Windows

    def cleanup_evidence():
        # Existing ProfileCase closes all children before draining its stack;
        # this callback observes cleanup before its fallback safety deletions.
        remaining = [str(path) for path in case.records()]
        folders = [str(path.parent) for path in case.storage_roots if path.parent.exists()]
        alive = [child.pid for child in case.children if child.poll() is None]
        label = "baseline" if request.config.getoption("--security-baseline-revision", default="") else "current"
        directory = EVIDENCE / "cleanup" / label
        directory.mkdir(parents=True, exist_ok=True)
        (directory / (request.node.name + ".json")).write_text(json.dumps({
            "profiles": case.created, "remaining_receipts": remaining,
            "remaining_owned_folders": folders, "live_owned_children": alive,
        }, indent=2), encoding="utf8")
        assert not remaining and not folders and not alive

    case.stack.callback(cleanup_evidence)  # before any native allocation

    def windows():
        actual = original_windows()
        create = actual.userenv.CreateAppContainerProfile

        def allocate(name, *args):
            result = create(name, *args)
            if result == 0:
                sid = ctypes.cast(args[-1], ctypes.POINTER(wintypes.LPVOID))[0]
                root = profile_directory(actual, sid)
                case.storage_roots.append(root)
                if case.seeds is not None:
                    case.seeds(actual, root)
            return result

        actual.userenv.CreateAppContainerProfile = allocate
        return actual

    monkeypatch.setattr(case.candidate, "_Windows", windows)
    return case


def seed_healthy(_api, root):
    (root / "seed.bin").write_bytes(b"private healthy seed")
    nested = root / "owned-nested"
    nested.mkdir()
    (nested / "seed.bin").write_bytes(b"private healthy seed")


def assert_retired(case):
    assert not case.records(), "owned durable profile intent was not retired"
    assert all(not root.parent.exists() for root in case.storage_roots)
    assert not case.api._OWNED


def test_sealed_private_storage_keeps_real_vendor_probe_and_copy_remux_healthy(
        private_case, media, tmp_path, monkeypatch):
    case = private_case
    case.seeds = seed_healthy
    child = case.probe(media)
    assert case.pilot.native.token(child) == {"appcontainer": 1, "capabilities": 0}
    assert (case.storage_roots[-1] / "owned-nested/seed.bin").read_bytes() == b"private healthy seed"
    # The actual parent TokenUser retains control after sealing.
    (case.storage_roots[-1] / "parent-control.bin").write_bytes(b"parent healthy control")
    case.api.release_owned(child)
    assert_retired(case)
    monkeypatch.setattr(paths, "temp_root", lambda: tmp_path)
    output = tmp_path / "sealed-copy.mp4"
    binary, checksum = vendor_ffmpeg()
    arguments = ["-hide_banner", "-nostdin", "-loglevel", "error", "-y", *copy_arguments(media, output)]
    source_index = arguments.index("-i")
    arguments[source_index:source_index + 2] = ["-fd", "0", "-i", "fd:"]
    arguments[-1:-1] = ["-progress", "pipe:1"]
    child = spawn_remux(case, binary, arguments, media, output)
    out, error = child.communicate(timeout=20)
    assert child.returncode == 0, error
    assert case.pilot.native.token(child) == {"appcontainer": 1, "capabilities": 0}
    case.api.release_owned(child)
    assert output.stat().st_size > 0 and b"progress=end" in out
    verified = case.probe(output)
    case.api.release_owned(verified)
    assert_retired(case)
    EVIDENCE.mkdir(parents=True, exist_ok=True)
    (EVIDENCE / "vendor-private-storage.json").write_text(json.dumps({
        "ffmpeg_sha256": checksum, "output_bytes": output.stat().st_size,
        "actual_codec_children": len(case.spawned), "owned_profiles": len(case.created),
        "all_owned_profiles_retired": True,
    }, indent=2), encoding="utf8")


@pytest.mark.parametrize("environment", ["runner", "owned_os"])
def test_actual_native_private_storage_is_readable_but_cannot_write_or_change_security(
        private_case, media, tmp_path, monkeypatch, request, environment):
    from tests.integration.windows_native_oracle import compile_native_oracle
    case = private_case
    case.seeds = seed_healthy
    binary = compile_native_oracle(tmp_path)
    windows_class = case.candidate._Windows().__class__
    original_attributes = windows_class.attributes

    @contextmanager
    def granted_attributes(api, sid, handles, job=None):
        # A single disposable test image; no runtime/directory/capability grant.
        case.stack.enter_context(file_grant(api, binary, sid, 0x001200A9))
        with original_attributes(api, sid, handles, job) as attributes:
            yield attributes

    monkeypatch.setattr(windows_class, "attributes", granted_attributes)
    original_windows = case.candidate._Windows

    def windows():
        api = original_windows()
        create = api.kernel.CreateProcessW

        def process(*args):
            # Production formats argv before the fresh private root exists.
            # Substitute only this test sentinel before the actual API call.
            command = ctypes.wstring_at(args[1])
            if "__PRIVATE_ROOT__" in command:
                command = command.replace("__PRIVATE_ROOT__", subprocess.list2cmdline([str(case.storage_roots[-1])]))
                args = (args[0], ctypes.create_unicode_buffer(command), *args[2:])
                if environment == "owned_os":
                    # The canonical runner redirects parent known folders.
                    # Use the real OS base for this newly owned profile only;
                    # the native oracle still guards all writes to its exact
                    # package. This grants no directory/capability rights.
                    values = {"SystemRoot": os.environ["SYSTEMROOT"], "WINDIR": os.environ["SYSTEMROOT"],
                              "LOCALAPPDATA": str(case.storage_roots[-1].parents[2])}
                    block = "\0".join(f"{key}={value}" for key, value in values.items()) + "\0\0"
                    args = (*args[:6], ctypes.create_unicode_buffer(block), *args[7:])
            return create(*args)

        api.kernel.CreateProcessW = process
        return api

    monkeypatch.setattr(case.candidate, "_Windows", windows)
    child = case.spawn(binary, ["private-fs", "__PRIVATE_ROOT__"], media)
    token = case.pilot.native.token(child)
    output, error = child.communicate(timeout=15)
    assert child.returncode == 0, (child.returncode, output, error)
    lines = output.decode("utf8").splitlines()
    mapped_paths = dict(line.split("=", 1) for line in lines if line.startswith("path."))
    access = parse_access(("\n".join(line for line in lines if not line.startswith("path."))).encode("ascii"))
    revision = request.config.getoption("--security-baseline-revision", default="")
    EVIDENCE.mkdir(parents=True, exist_ok=True)
    label = "baseline" if revision else "current"
    (EVIDENCE / f"private-rights-{label}-{environment}.json").write_text(
        json.dumps({"revision": revision, "environment": environment, "token": token, "access": access,
                    "oracle_sha256": hashlib.sha256(binary.read_bytes()).hexdigest(),
                    "launcher_sha256": hashlib.sha256(Path(case.candidate.__file__).read_bytes()).hexdigest(),
                    "mapped_paths": mapped_paths, "stderr": error.decode("utf8", "replace")}, indent=2), encoding="utf8")
    assert token == {"appcontainer": 1, "capabilities": 0}
    assert access["read"] == {"opened": True, "error": 0}
    denied = {key: value for key, value in access.items()
              if key != "read" and not key.startswith(("map.", "outside."))}
    assert len(denied) >= 11 and all(value == {"opened": False, "error": 5} for value in denied.values()), denied
    mappings = {key: value for key, value in access.items() if key.startswith("map.")}
    assert len(mappings) == 5 and all(not value["opened"] for value in mappings.values()), mappings
    if environment == "owned_os":
        assert all(value["error"] == 5 for value in mappings.values()), mappings
    assert (case.storage_roots[-1] / "seed.bin").read_bytes() == b"private healthy seed"
    assert (case.storage_roots[-1] / "owned-nested/seed.bin").read_bytes() == b"private healthy seed"
    case.api.release_owned(child)
    assert_retired(case)


@pytest.mark.parametrize("kind", ["junction", "hardlink", "wide", "deep"])
def test_unsafe_private_inventory_fails_before_child_and_preserves_outside_canary(
        private_case, media, tmp_path, kind):
    case = private_case
    outside = tmp_path / "outside-owned-canary"
    outside.mkdir()
    sentinel = outside / "keep.bin"
    sentinel.write_bytes(b"outside private-storage inventory sentinel")
    before = case.pilot.native.dacl(sentinel), case.pilot.native.dacl(outside)

    def seed(api, root):
        seed_healthy(api, root)
        if kind == "junction":
            link = root / "owned-redirection"
            api._bind(api.kernel, "RemoveDirectoryW", [wintypes.LPCWSTR], wintypes.BOOL)
            # Register before allocation; remove just our junction, never recurse.
            case.stack.callback(lambda: api.checked(api.kernel.RemoveDirectoryW(str(link)))
                                if os.path.lexists(link) else None)
            create_junction(api, link, outside)
            assert (link / "keep.bin").read_bytes() == sentinel.read_bytes()
        elif kind == "hardlink":
            os.link(sentinel, root / "owned-hardlink.bin")
            assert sentinel.stat().st_nlink == 2
        elif kind == "wide":
            for index in range(129):
                (root / f"owned-entry-{index}.bin").write_bytes(b"owned inventory item")
        else:
            current = root
            for _ in range(9):
                current = current / "owned-depth"
                current.mkdir()
            (current / "leaf.bin").write_bytes(b"owned deep item")

    case.seeds = seed
    with pytest.raises(OSError):
        case.probe(media)
    assert case.created and not case.spawned, "an unsafe private tree reached CreateProcessW"
    assert sentinel.read_bytes() == b"outside private-storage inventory sentinel"
    assert before == (case.pilot.native.dacl(sentinel), case.pilot.native.dacl(outside))
    assert outside.is_dir() and sentinel.stat().st_nlink == 1
    assert_retired(case)
    case.seeds = seed_healthy
    child = case.probe(media)
    case.api.release_owned(child)
    assert_retired(case)


@pytest.mark.parametrize("failure", ["parent_token", "folder_api", "second_dacl"])
def test_private_storage_setup_failure_retires_existing_lease_and_allows_next_probe(
        private_case, media, monkeypatch, failure):
    case = private_case
    case.seeds = seed_healthy
    windows_class = case.candidate._Windows().__class__
    original_dacl = windows_class.set_file_dacl
    changed = []

    def unavailable(*_args, **_kwargs):
        raise OSError(5, "controlled private storage setup refusal")

    def dacl(api, handle, descriptor):
        if changed:
            unavailable()
        original_dacl(api, handle, descriptor)
        changed.append(handle)

    with monkeypatch.context() as fault:
        if failure == "parent_token":
            fault.setattr(windows_class, "parent_user", unavailable)
        elif failure == "folder_api":
            original_windows = case.candidate._Windows

            def windows():
                api = original_windows()
                # Seed hook needs the real API; fault only the production seal.
                original_seal = api.seal_private_storage

                def seal(sid):
                    api.userenv.GetAppContainerFolderPath = lambda *_args: 0x80070005
                    original_seal(sid)

                api.seal_private_storage = seal
                return api

            fault.setattr(case.candidate, "_Windows", windows)
        else:
            fault.setattr(windows_class, "set_file_dacl", dacl)
        with pytest.raises(OSError):
            case.probe(media)
    assert case.created and not case.spawned
    assert bool(changed) == (failure == "second_dacl")
    assert_retired(case)
    child = case.probe(media)
    case.api.release_owned(child)
    assert_retired(case)


def test_private_inventory_pins_deny_replacement_until_sealing_finishes(
        private_case, media, monkeypatch):
    case = private_case
    case.seeds = seed_healthy
    windows_class = case.candidate._Windows().__class__
    original = windows_class.set_file_dacl
    attempts = []

    def dacl(api, handle, descriptor):
        if not attempts:
            target = case.storage_roots[-1] / "seed.bin"
            with pytest.raises(OSError) as failure:
                target.rename(target.with_name("owned-replaced.bin"))
            assert failure.value.winerror == 32, failure.value
            attempts.append(failure.value.winerror)
        original(api, handle, descriptor)

    monkeypatch.setattr(windows_class, "set_file_dacl", dacl)
    child = case.probe(media)
    assert attempts == [32]
    assert (case.storage_roots[-1] / "seed.bin").read_bytes() == b"private healthy seed"
    case.api.release_owned(child)
    assert_retired(case)


SEALED_CREATOR = r'''import json,os,subprocess,sys
from pathlib import Path
sys.path.insert(0,sys.argv[1])
from mediadl.utils import paths,processes,windows_media_sandbox as sandbox
data,binary,media,profile=sys.argv[2:]
paths.app_data_dir=lambda:Path(data)
sandbox.PROFILE_NAME=profile
original=sandbox._Windows.seal_private_storage
def sealed(api,sid):
    original(api,sid)
    record=next(path for path in sandbox.profile_records_root().glob('*.json')
                if json.loads(path.read_text())['pid']==os.getpid())
    print(record.read_text(),flush=True)
    os._exit(73)
sandbox._Windows.seal_private_storage=sealed
policy=processes.media_probe_policy(Path(binary))
with open(media,'rb') as stream:
    processes.popen_owned([binary,'-v','error','-show_format','-of','json','-fd','0','fd:'],
        stdin=stream,stdout=subprocess.PIPE,stderr=subprocess.PIPE,close_fds=True,
        popen_factory=policy.popen_factory,resource_limits=policy.resource_limits,
        atomic_job=policy.atomic_job,**processes.quiet_kwargs())
raise AssertionError('sealed private profile crash checkpoint was not reached')
'''


def test_crash_after_private_seal_recovers_intent_and_preserves_live_neighbor(
        private_case, media, tmp_path):
    case = private_case
    healthy = case.probe(media)
    live_record = case.records()[0]
    live_bytes = live_record.read_bytes()
    live_root = case.storage_roots[0]
    helper = tmp_path / "sealed_creator.py"
    helper.write_text(SEALED_CREATOR, encoding="utf8")
    result = processes.run_owned([sys.executable, str(helper), str(ROOT / "src"), str(paths.app_data_dir()),
        str(case.pilot.directory / "ffprobe.exe"), str(media), case.candidate.PROFILE_NAME],
        timeout=20, **processes.quiet_kwargs())
    assert result.returncode == 73, result.stderr
    value = json.loads(result.stdout)
    name = value["profile"]
    assert name.startswith(case.candidate.PROFILE_NAME[:30] + ".")
    case.created.append(name)
    assert not psutil.pid_exists(value["pid"]) and "child_pid" not in value
    api, sid = case.candidate._Windows(), wintypes.LPVOID()
    api.status(api.userenv.DeriveAppContainerSidFromAppContainerName(name, ctypes.byref(sid)))
    try:
        directory = profile_directory(api, sid)
    finally:
        api.security.FreeSid(sid)
    case.storage_roots.append(directory)
    case.profile_directories[name] = directory.parent
    assert directory.is_dir() and len(case.records()) == 2
    # False means a live neighbor was deliberately retained; our dead profile
    # must still be removed during that same bounded recovery pass.
    assert case.candidate.recover_profiles() is False
    assert not directory.parent.exists()
    assert live_root.is_dir() and live_record.read_bytes() == live_bytes
    case.api.release_owned(healthy)
    assert_retired(case)
