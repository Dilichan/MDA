"""Native Windows copy-remux policy, exact output rights and lifecycle.

The baseline adapter loads immutable supported service/owner sources. Its
RED is an actual ordinary codec token, never a missing new policy keyword.
Run only through the canonical platform runner with its registered cleanup.
"""
from __future__ import annotations

import ctypes
import hashlib
import importlib.util
import json
import os
import shutil
import socket
import stat
import subprocess
import sys
import threading
from contextlib import contextmanager
from ctypes import wintypes
from pathlib import Path
from types import SimpleNamespace

import psutil
import pytest

from mediadl.downloader.exceptions import DownloadError
from mediadl.media import ffmpeg_service
from mediadl.media.converter import room_remux_arguments
from mediadl.utils import paths, processes
from tests.integration.test_windows_atomic_job import CREATOR as ATOMIC_CREATOR
from tests.integration.test_windows_atomic_job import KernelOracle
from tests.integration.test_windows_atomic_job import selected_sources as selected_sources
from tests.integration.test_windows_media_identity import (
    ExplicitAccess,
    Trustee,
    file_grant,
    parse_access,
)
from tests.integration.test_windows_media_sandbox import Native
from tests.integration.test_windows_media_sandbox import media as media
from tests.integration.test_windows_media_sandbox import pilot as pilot
from tests.integration.test_windows_profile_lifecycle import (
    create_junction,
    dead_identity,
    package_sid,
    profile_directory,
)
from tests.integration.test_windows_profile_lifecycle import profile_case as profile_case
from tests.integration.windows_native_oracle import compile_native_oracle as compile_oracle
from tests.integration.windows_native_oracle import ordinary_appcontainer_attributes

ROOT = Path(__file__).resolve().parents[2]
EVIDENCE = ROOT / "Windows/work/windows-remux-native-20261104"
pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="native Windows copy-remux isolation")


@pytest.fixture
def remux_case(request, tmp_path, monkeypatch):
    children, modules = [], []
    selected = SimpleNamespace(api=processes, service=ffmpeg_service)

    def cleanup():
        for child in reversed(children):
            selected.api.stop_tree(child)
            child.wait(timeout=5)
            selected.api.release_owned(child)
            for stream in (child.stdout, child.stderr):
                if stream is not None:
                    stream.close()
            child._handle.Close()
        for name in modules:
            sys.modules.pop(name, None)

    request.addfinalizer(cleanup)  # precedes module/native/output allocation
    revision = request.config.getoption("--security-baseline-revision", default="")
    if revision:
        baseline = tmp_path / "immutable-remux"
        baseline.mkdir()
        for short, relative in (("api", "utils/processes.py"), ("service", "media/ffmpeg_service.py")):
            content = subprocess.run(["git", "show", f"{revision}:src/mediadl/{relative}"],
                                     cwd=ROOT, capture_output=True, check=True).stdout
            target = baseline / f"{short}.py"
            target.write_bytes(content)
            name = "mediadl.utils._remux_baseline_" + short
            spec = importlib.util.spec_from_file_location(name, target)
            module = importlib.util.module_from_spec(spec)
            modules.append(name)
            sys.modules[name] = module
            spec.loader.exec_module(module)
            setattr(selected, short, module)
        selected.service.processes = selected.api
    monkeypatch.setattr(paths, "temp_root", lambda: tmp_path)
    return SimpleNamespace(api=selected.api, service=selected.service, children=children,
                           native=Native(), root=tmp_path, revision=revision)


def vendor_ffmpeg():
    binary = (ROOT / "vendor/ffmpeg/ffmpeg.exe").resolve(strict=True)
    expected = json.loads((ROOT / "vendor/integrity.json").read_text())["ffmpeg"]["files"]["ffmpeg/ffmpeg.exe"]
    assert hashlib.sha256(binary.read_bytes()).hexdigest() == expected
    return binary, expected


def copy_arguments(source, output):
    return room_remux_arguments(source, output, audio_map="0:a:0", subtitle_map=None, copy_audio=True)


def test_actual_service_copy_remux_uses_an_owned_zero_capability_appcontainer(
        remux_case, media, monkeypatch):
    case = remux_case
    output = case.root / "service-owned.mp4"
    binary, checksum = vendor_ffmpeg()
    observed = []
    original = case.api.popen_owned

    def spawn(*args, **kwargs):
        child = original(*args, **kwargs)
        case.children.append(child)
        observed.append({"token": case.native.token(child), "atomic_job": kwargs.get("atomic_job", False),
                         "captured_stdout": child.stdout is not None, "captured_stderr": child.stderr is not None})
        return child

    monkeypatch.setattr(case.api, "popen_owned", spawn)
    result = case.service.FFmpegService(binary).run(copy_arguments(media, output), duration=219.15,
        output_path=output, remux_source=media, maximum_output_bytes=8 * 1024 * 1024, timeout=20)
    assert result.success, result.stderr
    assert len(observed) == 1 and output.stat().st_size > 0
    EVIDENCE.mkdir(parents=True, exist_ok=True)
    suffix = "baseline" if case.revision else "current"
    (EVIDENCE / f"service-policy-{suffix}.json").write_text(json.dumps({
        "revision": case.revision, "ffmpeg_sha256": checksum, "observed": observed,
        "successful_actual_codec": result.success, "output_bytes": output.stat().st_size,
        "service_sha256": hashlib.sha256(Path(case.service.__file__).read_bytes()).hexdigest(),
        "owner_sha256": hashlib.sha256(Path(case.api.__file__).read_bytes()).hexdigest(),
    }, indent=2), encoding="utf8")
    assert observed[0]["token"] == {"appcontainer": 1, "capabilities": 0}, (
        "actual FFmpegService copy-remux bypassed the Windows native isolation policy", observed)
    assert observed[0]["atomic_job"] and observed[0]["captured_stdout"] and observed[0]["captured_stderr"]


def spawn_remux(case, binary, arguments, source, output, *, mode="rb"):
    policy = case.api.media_remux_policy(binary.resolve(), output_path=output, output_limit=8 * 1024 * 1024)
    assert policy is not None
    with source.open(mode) as stream:
        child = case.api.popen_owned([str(binary), *arguments], popen_factory=policy.popen_factory,
            resource_limits=policy.resource_limits, atomic_job=policy.atomic_job,
            stdin=stream, stdout=subprocess.PIPE, stderr=subprocess.PIPE, close_fds=True,
            **case.api.quiet_kwargs())
    case.children.append(child)
    return child


def test_exact_output_native_rights_cannot_self_grant_or_reach_foreign_resources(
        profile_case, media, tmp_path, monkeypatch):
    case, native = profile_case, profile_case.pilot.native
    monkeypatch.setattr(paths, "temp_root", lambda: tmp_path)
    binary = compile_oracle(tmp_path)
    windows_class = case.candidate._Windows().__class__
    original_attributes = windows_class.attributes
    original_grant = windows_class.output_grant
    pins = []

    def track_pin(api, handle, sid, *, grant):
        if grant:
            pins.append(int(handle))
        return original_grant(api, handle, sid, grant=grant)

    monkeypatch.setattr(windows_class, "output_grant", track_pin)

    @contextmanager
    def grant_test_image(api, sid, handles, job=None):
        # Native test image only; production maps its selected codec directly.
        case.stack.enter_context(file_grant(api, binary, sid, 0x001200A9))
        with original_attributes(api, sid, handles, job) as attributes:
            yield attributes

    monkeypatch.setattr(windows_class, "attributes", grant_test_image)
    output, sibling = tmp_path / "native-output.mp4", tmp_path / "private-sibling.bin"
    sibling.write_bytes(b"private sibling sentinel")
    before = hashlib.sha256(media.read_bytes()).hexdigest(), native.dacl(media), native.dacl(sibling), native.dacl(tmp_path)
    child_image = Path(os.environ["SYSTEMROOT"]) / "System32/cmd.exe"
    snapshots = []

    def native_created(_api, info):
        assert len(pins) == 1
        assert not native.inherited_event(SimpleNamespace(_handle=info.process), pins[0])
        with pytest.raises(OSError):
            output.unlink()
        snapshots.append(native.dacl(output))

    case.on_process = native_created
    with socket.socket() as trap:
        trap.bind(("127.0.0.1", 0))
        trap.listen(8)
        trap.settimeout(.2)
        port = str(trap.getsockname()[1])

        def ordinary(label):
            own, source = tmp_path / (label + ".bin"), tmp_path / (label + "-input.bin")
            own.write_bytes(b"ordinary disposable output")
            source.write_bytes(b"ordinary writable input")
            control_sibling = tmp_path / (label + "-sibling.bin")
            control_sibling.write_bytes(b"ordinary disposable sibling")
            with source.open("r+b") as stream:
                process = processes.popen_owned([str(binary), "rights", str(own), str(control_sibling),
                    str(tmp_path / (label + "-created")), str(child_image), port, str(source), str(os.getpid())],
                    stdin=stream, stdout=subprocess.PIPE, stderr=subprocess.PIPE, **processes.quiet_kwargs())
            case.children.append(process)
            stdout, stderr = process.communicate(timeout=15)
            assert process.returncode == 0, stderr
            control = parse_access(stdout)
            assert control and all(item["opened"] for item in control.values()), control
            connection, _address = trap.accept()
            connection.close()
            return control

        control = ordinary("before")
        created = tmp_path / "forbidden-new-file"
        child = spawn_remux(case, binary, ["rights", str(output), str(sibling), str(created),
                            str(child_image), port, str(media), str(os.getpid())], media, output, mode="r+b")
        assert native.token(child) == {"appcontainer": 1, "capabilities": 0}
        stdout, stderr = child.communicate(timeout=15)
        assert child.returncode == 0, stderr
        access = parse_access(stdout)
        EVIDENCE.mkdir(parents=True, exist_ok=True)
        (EVIDENCE / "native-output-access.json").write_text(json.dumps({
            "healthy_before": control, "actual": access,
            "output_dacl_unchanged_by_child": len(snapshots) == 1 and native.dacl(output) == snapshots[0],
        }, indent=2), encoding="utf8")
        with pytest.raises(TimeoutError):
            trap.accept()
        assert access["output.rw"] == {"opened": True, "error": 0}
        for label in ("output.write_dacl", "output.write_owner", "output.execute", "output.self_grant",
                      "input.write", "source.write_dacl", "source.write_owner", "source.self_grant",
                      "host.write_dacl", "host.write_owner", "host.self_grant",
                      "sibling.read", "sibling.write", "sibling.write_dacl", "sibling.write_owner", "sibling.self_grant",
                      "directory.new_file", "directory.new_directory"):
            assert access[label] == {"opened": False, "error": 5}, (label, access)
        assert not access["output.delete"]["opened"] and access["output.delete"]["error"] in {5, 32}
        assert not access["child.create"]["opened"] and access["child.create"]["error"] != 0
        assert not access["network.connect"]["opened"] and access["network.connect"]["error"] != 0
        assert len(snapshots) == 1 and native.dacl(output) == snapshots[0], "child enlarged its own DACL"
        # LPAC may refuse WinSock startup before connect (10107 on this OS).
        # This explicit ordinary-AC/cap0 control separately exercises a real
        # network connect refusal without granting LPAC registry/runtime access.
        case.on_process = None
        ordinary_output = tmp_path / "ordinary-ac-output.mp4"
        with monkeypatch.context() as network_control:
            network_control.setattr(windows_class, "attributes",
                                    ordinary_appcontainer_attributes(grant_test_image))
            network_child = spawn_remux(case, binary, ["rights", str(ordinary_output),
                str(sibling), str(created), str(child_image), port, str(media), str(os.getpid())],
                media, ordinary_output, mode="r+b")
        assert native.token(network_child) == {"appcontainer": 1, "capabilities": 0}
        network_stdout, network_stderr = network_child.communicate(timeout=15)
        assert network_child.returncode == 0, network_stderr
        ordinary_ac = parse_access(network_stdout)
        assert ordinary_ac["network.startup"] == {"opened": True, "error": 0}
        assert not ordinary_ac["network.connect"]["opened"] and ordinary_ac["network.connect"]["error"] != 0
        with pytest.raises(TimeoutError):
            trap.accept()
        after = ordinary("after")
    assert (hashlib.sha256(media.read_bytes()).hexdigest(), native.dacl(media), native.dacl(sibling), native.dacl(tmp_path)) == before
    assert sibling.read_bytes() == b"private sibling sentinel" and not created.exists()
    EVIDENCE.mkdir(parents=True, exist_ok=True)
    (EVIDENCE / "native-output-access.json").write_text(json.dumps({
        "healthy_before": control, "actual": access, "healthy_after": after,
        "ordinary_ac_cap0_network": ordinary_ac,
        "output_dacl_unchanged_by_child": True, "source_and_parent_unchanged": True,
        "parent_pin_not_inherited": True, "parent_unlink_denied_while_pinned": True,
    }, indent=2), encoding="utf8")


def test_child_readonly_output_does_not_defeat_preparation_cleanup(
        profile_case, media, tmp_path, request, monkeypatch):
    case = profile_case
    monkeypatch.setattr(paths, "temp_root", lambda: tmp_path)
    staging = tmp_path / "preparation"
    output = staging / "readonly.mp4"

    def cleanup():
        if output.exists() and not output.is_symlink():
            output.chmod(stat.S_IWRITE | stat.S_IREAD)
        shutil.rmtree(staging, ignore_errors=True)

    request.addfinalizer(cleanup)  # even a RED must not strand its read-only file
    staging.mkdir()
    binary = compile_oracle(tmp_path)
    windows_class = case.candidate._Windows().__class__
    attributes = windows_class.attributes

    @contextmanager
    def test_image(api, sid, handles, job=None):
        case.stack.enter_context(file_grant(api, binary, sid, 0x001200A9))
        with attributes(api, sid, handles, job) as result:
            yield result

    monkeypatch.setattr(windows_class, "attributes", test_image)
    child = spawn_remux(case, binary, ["readonly", str(output)], media, output)
    stdout, stderr = child.communicate(timeout=10)
    assert child.returncode == 0, stderr
    access = parse_access(stdout)
    assert access["output.readonly"] == {"opened": True, "error": 0}, access
    case.api.release_owned(child)
    attributes_after = output.stat().st_file_attributes
    shutil.rmtree(staging, ignore_errors=True)  # same preparation cancellation cleanup
    EVIDENCE.mkdir(parents=True, exist_ok=True)
    (EVIDENCE / "readonly-preparation-cleanup.json").write_text(json.dumps({
        "native": access, "attributes_after_retirement": attributes_after,
        "staging_removed": not staging.exists(), "child_reaped": child.poll() is not None,
    }, indent=2), encoding="utf8")
    assert not staging.exists(), "sandbox child left a read-only staging file after physical drain"


def decoded_payload(binary, source):
    result = processes.run_owned([str(binary), "-v", "error", "-nostdin", "-threads", "1",
        "-i", str(source), "-map", "0:v:0", "-map", "0:a:0", "-c:v", "rawvideo", "-threads", "1",
        "-c:a", "pcm_s16le", "-f", "framemd5", "pipe:1"], timeout=30, **processes.quiet_kwargs())
    assert result.returncode == 0, result.stderr
    records = []
    for line in result.stdout.splitlines():
        if line and not line.startswith(b"#"):
            fields = [part.strip() for part in line.split(b",")]
            assert len(fields) == 6
            records.append((fields[0], fields[4], fields[5]))
    assert records and {item[0] for item in records} == {b"0", b"1"}
    return records


def mp4_atoms(output):
    kinds = []
    with output.open("rb") as stream:
        while header := stream.read(8):
            assert len(header) == 8
            size = int.from_bytes(header[:4], "big")
            if size == 1:
                size = int.from_bytes(stream.read(8), "big")
                assert size >= 16
                stream.seek(size - 16, 1)
            else:
                assert size >= 8
                stream.seek(size - 8, 1)
            assert stream.tell() <= output.stat().st_size
            kinds.append(header[4:])
    return kinds


def test_actual_service_faststart_preserves_every_decoded_audio_and_video_record(remux_case, media):
    case = remux_case
    binary, checksum = vendor_ffmpeg()
    output = case.root / "whole-sample.mp4"
    progress = []
    result = case.service.FFmpegService(binary).run(copy_arguments(media, output), duration=219.15,
        output_path=output, remux_source=media, maximum_output_bytes=8 * 1024 * 1024,
        on_progress=lambda *item: progress.append(item), timeout=20)
    assert result.success, result.stderr
    assert progress[-1] == (1.0, "Обработка") and any("Завершение" in stage for _fraction, stage in progress)
    assert all(0 <= fraction <= .99 for fraction, _stage in progress[:-1])
    atoms = mp4_atoms(output)
    assert atoms.index(b"moov") < atoms.index(b"mdat")
    original, prepared = decoded_payload(binary, media), decoded_payload(binary, output)
    assert prepared == original and len(prepared) == 16010
    EVIDENCE.mkdir(parents=True, exist_ok=True)
    (EVIDENCE / "actual-full-readback.json").write_text(json.dumps({
        "ffmpeg_sha256": checksum, "source_sha256": hashlib.sha256(media.read_bytes()).hexdigest(),
        "output_sha256": hashlib.sha256(output.read_bytes()).hexdigest(), "decoded_records": len(prepared),
        "decoded_payload_sha256": hashlib.sha256(repr(prepared).encode()).hexdigest(),
        "atoms": [kind.decode("ascii") for kind in atoms], "progress": progress,
    }, indent=2), encoding="utf8")


def output_aces(api, output):
    handle = api.kernel.CreateFileW(str(output), 0x20000, 3, None, 3, 0x00200000, None)
    api.checked(handle not in (None, ctypes.c_void_p(-1).value))
    api._bind(api.security, "ConvertSidToStringSidW", [wintypes.LPVOID, ctypes.POINTER(wintypes.LPWSTR)], wintypes.BOOL)
    try:
        entries = []
        with api.file_security(handle) as (_owner, acl):
            for index in range(int.from_bytes(ctypes.string_at(acl, 8)[4:6], "little")):
                ace = wintypes.LPVOID()
                api.checked(api.security.GetAce(acl, index, ctypes.byref(ace)))
                header = ctypes.string_at(ace, 4)
                raw = ctypes.string_at(ace, int.from_bytes(header[2:4], "little"))
                assert header[0] in (0, 1), "test output unexpectedly contains an object/callback ACE"
                sid = wintypes.LPWSTR()
                api.checked(api.security.ConvertSidToStringSidW(ace.value + 8, ctypes.byref(sid)))
                try:
                    entries.append({"sid": sid.value, "raw": raw.hex(), "mask": int.from_bytes(raw[4:8], "little")})
                finally:
                    api.kernel.LocalFree(ctypes.cast(sid, wintypes.LPVOID))
        return entries
    finally:
        api.kernel.CloseHandle(handle)


def add_foreign_output_ace(api, output):
    handle = api.kernel.CreateFileW(str(output), 0x60000, 3, None, 3, 0x00200000, None)
    api.checked(handle not in (None, ctypes.c_void_p(-1).value))
    api._bind(api.security, "SetEntriesInAclW", [wintypes.ULONG, ctypes.POINTER(ExplicitAccess),
              wintypes.LPVOID, ctypes.POINTER(wintypes.LPVOID)], wintypes.DWORD)
    sid, replacement = wintypes.LPVOID(), wintypes.LPVOID()
    api.checked(api.security.ConvertStringSidToSidW("S-1-5-11", ctypes.byref(sid)))
    try:
        with api.file_security(handle) as (_owner, acl):
            entry = ExplicitAccess(1, 1, 0, Trustee(None, 0, 0, 0, sid))
            api.status(api.security.SetEntriesInAclW(1, ctypes.byref(entry), acl, ctypes.byref(replacement)))
            api.status(api.security.SetSecurityInfo(handle, 1, 4, None, None, replacement, None))
    finally:
        api.kernel.CloseHandle(handle)
        if replacement:
            api.kernel.LocalFree(replacement)
        api.kernel.LocalFree(sid)
    return next(item for item in output_aces(api, output) if item["sid"] == "S-1-5-11")


def test_real_progress_cancel_drains_before_revoke_preserves_foreign_ace_and_next_succeeds(
        profile_case, media, tmp_path, monkeypatch):
    case, native = profile_case, profile_case.pilot.native
    monkeypatch.setattr(paths, "temp_root", lambda: tmp_path)
    binary, _checksum = vendor_ffmpeg()
    service = ffmpeg_service.FFmpegService(binary)
    output, observed, cancelled = tmp_path / "cancel-progress.mp4", [], []
    original_spawn = processes.popen_owned
    windows_class = case.candidate._Windows().__class__
    original_grant = windows_class.output_grant

    def capture(*args, **kwargs):
        child = original_spawn(*args, **kwargs)
        case.children.append(child)
        return child

    def grant(api, handle, sid, *, grant):
        if not grant and case.children:
            observed.append(api.kernel.WaitForSingleObject(int(case.children[-1]._handle), 0))
        return original_grant(api, handle, sid, grant=grant)

    monkeypatch.setattr(processes, "popen_owned", capture)
    monkeypatch.setattr(windows_class, "output_grant", grant)

    def progress(_fraction, _stage):
        if not cancelled:
            assert case.children and case.children[0].poll() is None
            cancelled.append((package_sid(native, case.children[0]), add_foreign_output_ace(case.candidate._Windows(), output)))
            service.request_cancel()

    result = service.run(["-re", *copy_arguments(media, output)], duration=219.15,
        output_path=output, remux_source=media, maximum_output_bytes=8 * 1024 * 1024,
        on_progress=progress, timeout=10)
    assert cancelled and result.cancelled and not result.success
    assert observed == [0], "grant retired before exact native child physical exit"
    remaining = output_aces(case.candidate._Windows(), output)
    assert cancelled[0][1] in remaining and all(item["sid"] != cancelled[0][0] for item in remaining)
    assert case.children[0].poll() is not None and case.children[0] not in processes._OWNED
    assert not case.records() and all(not directory.exists() for directory in case.profile_directories.values())
    output.unlink()  # verifies parent/native pins are no longer held
    following = tmp_path / "next.mp4"
    arguments = copy_arguments(media, following)
    arguments[-1:-1] = ["-t", "1"]
    next_result = ffmpeg_service.FFmpegService(binary).run(arguments, output_path=following,
        remux_source=media, maximum_output_bytes=8 * 1024 * 1024, timeout=10)
    assert next_result.success, next_result.stderr
    assert observed == [0, 0] and not case.records()
    EVIDENCE.mkdir(parents=True, exist_ok=True)
    (EVIDENCE / "cancel-current-acl.json").write_text(json.dumps({
        "revoke_wait_results": observed, "remaining_aces": remaining, "cancelled": True,
        "foreign_ace_preserved": True, "next_actual_copy_success": next_result.success,
    }, indent=2), encoding="utf8")


@pytest.mark.parametrize("kind", ["existing", "directory", "source-hardlink", "source", "reparse-parent", "outside", "ads"])
def test_output_admission_never_changes_a_foreign_or_replaced_object(
        profile_case, media, tmp_path, monkeypatch, kind):
    case = profile_case
    staging = tmp_path / "staging"
    staging.mkdir()
    monkeypatch.setattr(paths, "temp_root", lambda: staging)
    output = staging / "output.mp4"
    junction = None
    if kind == "existing":
        output.write_bytes(b"existing output sentinel")
    elif kind == "directory":
        output.mkdir()
    elif kind == "source-hardlink":
        os.link(media, output)
    elif kind == "source":
        output = media
        monkeypatch.setattr(paths, "temp_root", lambda: tmp_path)
    elif kind == "reparse-parent":
        target = tmp_path / "outside-canary"
        target.mkdir()
        junction = staging / "link"
        create_junction(case.candidate._Windows(), junction, target)
        output = junction / "output.mp4"
    elif kind == "outside":
        output = tmp_path / "outside.mp4"
    else:
        output = staging / "output.mp4:forbidden-stream"
    before = hashlib.sha256(media.read_bytes()).hexdigest()
    old = output.read_bytes() if kind in {"existing", "source-hardlink", "source"} else None
    native_created = []
    case.on_process = lambda _api, info: native_created.append(info.pid)
    try:
        try:
            result = ffmpeg_service.FFmpegService(vendor_ffmpeg()[0]).run(copy_arguments(media, output),
                output_path=output, remux_source=media, maximum_output_bytes=8 * 1024 * 1024, timeout=10)
        except (OSError, DownloadError):
            pass
        else:
            assert not result.success
        assert not native_created
        assert hashlib.sha256(media.read_bytes()).hexdigest() == before
        if old is not None:
            assert output.read_bytes() == old
        if kind == "reparse-parent":
            assert not (target / "output.mp4").exists()
        assert not case.records() and all(not item.exists() for item in case.profile_directories.values())
    finally:
        if junction is not None:
            api = case.candidate._Windows()
            api.checked(api.kernel.RemoveDirectoryW(str(junction)))


def test_output_directory_cannot_move_between_native_creation_and_publication(
        profile_case, media, tmp_path, monkeypatch):
    case = profile_case
    staging = tmp_path / "owned-staging"
    folder = staging / "preparation"
    folder.mkdir(parents=True)
    moved = staging / "moved-preparation"
    output = folder / "output.mp4"
    monkeypatch.setattr(paths, "temp_root", lambda: staging)
    observed = []

    def created(_api, _info):
        identity = (output.stat().st_dev, output.stat().st_ino)
        result = {"rename_succeeded": False, "before_identity": identity}
        try:
            folder.rename(moved)
        except OSError as error:
            result["winerror"] = error.winerror
        else:
            try:
                result["rename_succeeded"] = True
                result["moved_identity"] = ((moved / output.name).stat().st_dev,
                                             (moved / output.name).stat().st_ino)
            finally:
                moved.rename(folder)  # restore only our exact renamed allocation
        observed.append(result)
        evidence = ROOT / "Windows/work/windows-lpac-20261104"
        evidence.mkdir(parents=True, exist_ok=True)
        (evidence / "output-directory-pin.json").write_text(json.dumps(result, indent=2), encoding="utf8")
        assert not result["rename_succeeded"], "metadata-only directory pin allowed the output pathname to move"

    case.on_process = created
    arguments = copy_arguments(media, output)
    arguments[-1:-1] = ["-t", "1"]
    result = ffmpeg_service.FFmpegService(vendor_ffmpeg()[0]).run(arguments,
        output_path=output, remux_source=media, maximum_output_bytes=8 * 1024 * 1024, timeout=10)
    assert result.success and len(observed) == 1, result.stderr
    assert output.is_file() and not moved.exists()
    assert not case.records() and all(not item.exists() for item in case.profile_directories.values())


@pytest.mark.parametrize("fault", ["intent", "grant", "attributes", "create", "bind"])
def test_setup_failure_drains_its_native_objects_and_allows_next_copy(
        profile_case, media, tmp_path, monkeypatch, fault):
    case = profile_case
    monkeypatch.setattr(paths, "temp_root", lambda: tmp_path)
    binary = vendor_ffmpeg()[0]
    output = tmp_path / "setup-failure.mp4"
    windows_class = case.candidate._Windows().__class__
    lease_class = case.candidate._ProfileLease
    original_persist, original_grant = lease_class._persist, windows_class.output_grant
    original_attributes = windows_class.attributes
    native_handles = []

    def created(api, info):
        handle = api.duplicate(int(info.process), 0x00101000, inherit=False)
        case.host_events.append(handle)
        native_handles.append((api, handle))
        if fault == "create":
            raise OSError("controlled failure after real native creation")

    def persist(lease, *, initial=False):
        if ((fault == "intent" and "output" in lease._value and "child_pid" not in lease._value)
                or (fault == "bind" and "child_pid" in lease._value)):
            raise OSError("controlled durable output journal refusal")
        return original_persist(lease, initial=initial)

    def grant(api, handle, sid, *, grant):
        if grant:
            assert fault != "intent", "package ACE applied before durable output intent"
            record = json.loads(case.records()[0].read_text())
            assert record["output"]["path"] == str(output)
            if fault == "grant":
                raise OSError("controlled native output grant refusal")
        return original_grant(api, handle, sid, grant=grant)

    @contextmanager
    def attributes(api, *args, **kwargs):
        with original_attributes(api, *args, **kwargs):
            raise OSError("controlled native attributes refusal")
            yield  # pragma: no cover

    case.on_process = created
    with monkeypatch.context() as patch:
        patch.setattr(lease_class, "_persist", persist)
        patch.setattr(windows_class, "output_grant", grant)
        if fault == "attributes":
            patch.setattr(windows_class, "attributes", attributes)
        with pytest.raises((OSError, DownloadError)):
            ffmpeg_service.FFmpegService(binary).run(copy_arguments(media, output), output_path=output,
                remux_source=media, maximum_output_bytes=8 * 1024 * 1024, timeout=10)
    case.on_process = None
    if fault in {"create", "bind"}:
        assert len(native_handles) == 1 and native_handles[0][0].kernel.WaitForSingleObject(native_handles[0][1], 0) == 0
    else:
        assert not native_handles
    assert not case.records() and all(not item.exists() for item in case.profile_directories.values())
    if output.exists():
        assert all(not item["sid"].startswith("S-1-15-2-") for item in output_aces(case.candidate._Windows(), output))
        output.unlink()
    next_output = tmp_path / "after-failure.mp4"
    arguments = copy_arguments(media, next_output)
    arguments[-1:-1] = ["-t", "1"]
    following = ffmpeg_service.FFmpegService(binary).run(arguments, output_path=next_output,
        remux_source=media, maximum_output_bytes=8 * 1024 * 1024, timeout=10)
    assert following.success, following.stderr
    assert not processes._OWNED and not case.records()


@pytest.mark.parametrize("watchdog_first", [False, True])
def test_failed_revoke_never_publishes_success_and_dead_owner_recovery_preserves_other_aces(
        profile_case, media, tmp_path, monkeypatch, watchdog_first):
    case = profile_case
    monkeypatch.setattr(paths, "temp_root", lambda: tmp_path)
    binary, _checksum = vendor_ffmpeg()
    output = tmp_path / "retirement-failure.mp4"
    service = ffmpeg_service.FFmpegService(binary)
    arguments = copy_arguments(media, output)
    arguments[-1:-1] = ["-t", "1"]
    windows_class = case.candidate._Windows().__class__
    original_grant = windows_class.output_grant
    original_spawn = processes.popen_owned
    watchdog_done, waits = threading.Event(), []
    foreign = []
    case.on_process = lambda _api, _info: foreign.append(add_foreign_output_ace(case.candidate._Windows(), output))

    def spawn(*args, **kwargs):
        child = original_spawn(*args, **kwargs)
        case.children.append(child)
        return child

    def grant(api, handle, sid, *, grant):
        if not grant:
            waits.append(api.kernel.WaitForSingleObject(int(case.children[-1]._handle), 0))
            raise OSError("controlled output revoke refusal")
        return original_grant(api, handle, sid, grant=grant)

    def watchdog(process, *_args):
        process.wait(timeout=10)
        processes.release_owned(process)
        watchdog_done.set()

    reader = service._read_progress

    def read(*args, **kwargs):
        reader(*args, **kwargs)
        assert watchdog_done.wait(5), "owned watchdog did not perform first release"

    with monkeypatch.context() as patch:
        patch.setattr(processes, "popen_owned", spawn)
        patch.setattr(windows_class, "output_grant", grant)
        if watchdog_first:
            patch.setattr(service, "_watch_stall", watchdog)
            patch.setattr(service, "_read_progress", read)
        result = service.run(arguments, output_path=output, remux_source=media,
            maximum_output_bytes=8 * 1024 * 1024, timeout=10)
    case.on_process = None
    assert not result.success and result.output_path is None, "unretired sandbox output was offered for publication"
    assert waits == [0] and case.children[0].poll() is not None
    assert not processes.owned_resources_released(case.children[0])
    records = case.records()
    assert len(records) == 1 and any(item.exists() for item in case.profile_directories.values())
    assert not case.candidate.recover_profiles(), "recovery ignored a live creator"
    value = json.loads(records[0].read_text())
    value.update(dead_identity())
    records[0].write_text(json.dumps(value))
    before = output_aces(case.candidate._Windows(), output)
    assert any(item["sid"].startswith("S-1-15-2-") for item in before)
    assert case.candidate.recover_profiles()
    after = output_aces(case.candidate._Windows(), output)
    assert foreign[0] in after and all(not item["sid"].startswith("S-1-15-2-") for item in after)
    assert not case.records() and all(not item.exists() for item in case.profile_directories.values())


GRANT_CREATOR = r'''import json,os,subprocess,sys
from pathlib import Path
sys.path.insert(0,sys.argv[1])
from mediadl.utils import paths,processes,windows_media_sandbox as sandbox
binary,source,profile,data,staging,output=sys.argv[2:]
paths.app_data_dir=lambda:Path(data)
paths.temp_root=lambda:Path(staging)
sandbox.PROFILE_NAME=profile
original=sandbox._Windows
def windows():
 api=original();real=api.output_grant
 def grant(handle,sid,*,grant):
  if grant:
   records=list(sandbox.profile_records_root().glob('*.json'))
   assert len(records)==1
   record=json.loads(records[0].read_text())
   assert record['output']['path']==output
   real(handle,sid,grant=True)
   print(json.dumps({'profile':record['profile'],'durable_before_grant':True,
    'creator_pid':os.getpid(),'creator_born':processes.psutil.Process().create_time()}),flush=True)
   os._exit(73)
  return real(handle,sid,grant=False)
 api.output_grant=grant
 return api
sandbox._Windows=windows
policy=processes.media_remux_policy(Path(binary),output_path=Path(output),output_limit=8388608)
with open(source,'rb') as stream:
 processes.popen_owned([binary,'-v','error','-fd','0','-i','fd:','-c','copy','-f','mp4',output],
  popen_factory=policy.popen_factory,resource_limits=policy.resource_limits,atomic_job=policy.atomic_job,
  stdin=stream,stdout=subprocess.PIPE,stderr=subprocess.PIPE,close_fds=True,**processes.quiet_kwargs())
raise AssertionError('real grant crash checkpoint was not reached')
'''


@pytest.mark.parametrize("checkpoint", ["grant", "native-create", "replacement", "readonly"])
def test_real_creator_crash_recovers_exact_output_or_preserves_foreign_replacement(
        profile_case, media, tmp_path, request, monkeypatch, checkpoint):
    case = profile_case
    monkeypatch.setattr(paths, "temp_root", lambda: tmp_path)
    output = tmp_path / "crashed-output.mp4"
    binary = vendor_ffmpeg()[0]
    oracle, child_holder = KernelOracle(), {"handle": None}

    def cleanup():
        handle = child_holder["handle"]
        if handle is not None:
            if oracle.kernel.WaitForSingleObject(handle, 0) == 258:
                assert oracle.kernel.TerminateProcess(handle, 99)
            assert oracle.kernel.WaitForSingleObject(handle, 5000) == 0
            oracle.kernel.CloseHandle(handle)

    request.addfinalizer(cleanup)
    # A failed recovery oracle must not leave its own READONLY canary behind.
    def restore_readonly():
        if output.exists() and not output.is_symlink():
            output.chmod(stat.S_IWRITE | stat.S_IREAD)

    request.addfinalizer(restore_readonly)
    helper = tmp_path / "owned_creator.py"
    if checkpoint == "native-create":
        code = ATOMIC_CREATOR.replace("binary,media,profile,observer,data=sys.argv[4:]",
            "binary,media,profile,observer,data,output,staging=sys.argv[4:]")
        code = code.replace("paths.app_data_dir=lambda:Path(data)",
            "paths.app_data_dir=lambda:Path(data)\npaths.temp_root=lambda:Path(staging)")
        code = code.replace("sandbox.popen_factory(Path(binary))",
            "sandbox.popen_factory(Path(binary),output_path=Path(output))")
        code = code.replace("print(json.dumps({'handle':", "print(json.dumps({'creator_pid':os.getpid(),"
            "'creator_born':api.psutil.Process().create_time(),'handle':")
        helper.write_text(code, encoding="utf8")
        arguments = [str(ROOT / "src"), str(ROOT / "src/mediadl/utils/processes.py"),
            str(ROOT / "src/mediadl/utils/windows_media_sandbox.py"), str(binary), str(media),
            case.candidate.PROFILE_NAME, str(os.getpid()), str(paths.app_data_dir()), str(output), str(tmp_path)]
    else:
        code = GRANT_CREATOR
        if checkpoint == "readonly":
            code = code.replace("   real(handle,sid,grant=True)\n", "   real(handle,sid,grant=True)\n"
                "   import ctypes\n"
                "   api.kernel.SetFileAttributesW.argtypes=[ctypes.c_wchar_p,ctypes.c_uint]\n"
                "   api.kernel.SetFileAttributesW.restype=ctypes.c_int\n"
                "   assert api.kernel.SetFileAttributesW(output,1)\n")
        helper.write_text(code, encoding="utf8")
        arguments = [str(ROOT / "src"), str(binary), str(media), case.candidate.PROFILE_NAME,
                     str(paths.app_data_dir()), str(tmp_path), str(output)]
    parent = processes.popen_owned([sys.executable, str(helper), *arguments], stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, **processes.quiet_kwargs())
    case.children.append(parent)  # outer owner stays open through the native death assertion
    stdout, stderr = parent.communicate(timeout=20)
    assert parent.returncode == 73, stderr
    reported = json.loads(stdout)
    if checkpoint == "native-create":
        child_holder["handle"] = reported["handle"]
        assert oracle.kernel.GetProcessId(reported["handle"]) == reported["pid"]
        assert oracle.created(reported["handle"]) == reported["created"]
        assert reported["member_before_factory_return"]
        assert oracle.kernel.WaitForSingleObject(reported["handle"], 3000) == 0, "observer cleanup caused child death"
    else:
        assert reported["durable_before_grant"]
    records = case.records()
    assert len(records) == 1
    value = json.loads(records[0].read_text())
    name = value["profile"]
    case.created.append(name)  # observed durable real allocation by our own dead helper
    EVIDENCE.mkdir(parents=True, exist_ok=True)
    (EVIDENCE / f"creator-receipt-{checkpoint}.json").write_text(json.dumps({
        "reported": reported, "journal": value, "stub_pid": parent.pid,
    }, indent=2), encoding="utf8")
    assert value["pid"] == reported["creator_pid"] and value["born"] == reported["creator_born"]
    assert not psutil.pid_exists(value["pid"])
    assert value["output"]["path"] == str(output) and "child_pid" not in value
    api, sid = case.candidate._Windows(), wintypes.LPVOID()
    api.status(api.userenv.DeriveAppContainerSidFromAppContainerName(name, ctypes.byref(sid)))
    try:
        directory = profile_directory(api, sid).parent
    finally:
        api.security.FreeSid(sid)
    case.profile_directories[name] = directory
    assert directory.is_dir()
    original_aces = output_aces(api, output)
    assert any(entry["sid"].startswith("S-1-15-2-") for entry in original_aces)
    if checkpoint == "replacement":
        output.unlink()
        output.write_bytes(b"foreign replacement sentinel")
        before_acl, before_record = case.pilot.native.dacl(output), records[0].read_bytes()
        assert not case.candidate.recover_profiles()
        assert output.read_bytes() == b"foreign replacement sentinel"
        assert case.pilot.native.dacl(output) == before_acl and records[0].read_bytes() == before_record
        assert directory.is_dir()
    else:
        if checkpoint == "readonly":
            assert output.stat().st_file_attributes & stat.FILE_ATTRIBUTE_READONLY
        foreign = add_foreign_output_ace(api, output)
        assert case.candidate.recover_profiles()
        remaining = output_aces(api, output)
        assert foreign in remaining and all(not entry["sid"].startswith("S-1-15-2-") for entry in remaining)
        assert not directory.exists() and not case.records()
        if checkpoint == "readonly":
            assert not output.stat().st_file_attributes & stat.FILE_ATTRIBUTE_READONLY
            output.unlink()
    EVIDENCE.mkdir(parents=True, exist_ok=True)
    (EVIDENCE / f"creator-crash-{checkpoint}.json").write_text(json.dumps({
        "actual_exit": parent.returncode, "checkpoint": checkpoint, "observed": reported,
        "journal": value, "recovered": checkpoint != "replacement", "replacement_untouched": checkpoint == "replacement",
    }, indent=2), encoding="utf8")


def test_remux_profiles_deny_peer_output_and_host_kernel_objects(profile_case, media, tmp_path, monkeypatch):
    case, native = profile_case, profile_case.pilot.native
    monkeypatch.setattr(paths, "temp_root", lambda: tmp_path)
    binary = compile_oracle(tmp_path)
    windows_class = case.candidate._Windows().__class__
    attributes = windows_class.attributes

    @contextmanager
    def trusted_image(api, sid, handles, job=None):
        case.stack.enter_context(file_grant(api, binary, sid, 0x001200A9))
        with attributes(api, sid, handles, job) as result:
            yield result

    monkeypatch.setattr(windows_class, "attributes", trusted_image)
    peer_output, own_output = tmp_path / "peer.mp4", tmp_path / "own.mp4"
    peer = spawn_remux(case, binary, ["wait"], media, peer_output)
    peer_ids = case.ready(peer)
    peer_sid = package_sid(native, peer)
    event = native.kernel.CreateEventW(None, True, False, None)
    native.check(event)
    case.host_events.append(event)
    native.kernel.GetCurrentThreadId.argtypes, native.kernel.GetCurrentThreadId.restype = [], wintypes.DWORD
    host = [str(os.getpid()), str(native.kernel.GetCurrentThreadId()), str(event)]
    control_file = tmp_path / "ordinary-owned.bin"
    control_file.write_bytes(b"ordinary owned file")
    control = processes.run_owned([str(binary), "probe", *peer_ids, str(control_file), str(peer_output), *host],
        timeout=10, **processes.quiet_kwargs())
    assert control.returncode == 0, control.stderr
    healthy = parse_access(control.stdout)
    assert healthy and all(entry["opened"] for entry in healthy.values())
    contender = spawn_remux(case, binary, ["probe", *peer_ids, str(own_output), str(peer_output), *host], media, own_output)
    own_sid = package_sid(native, contender)
    stdout, stderr = contender.communicate(timeout=10)
    assert contender.returncode == 0, stderr
    access = parse_access(stdout)
    assert own_sid != peer_sid
    assert access.pop("file.own") == {"opened": True, "error": 0}
    assert access and all(entry == {"opened": False, "error": 5} for entry in access.values()), access
    assert peer.poll() is None
    case.api.release_owned(contender)
    case.api.stop_tree(peer)
    peer.wait(timeout=5)
    case.api.release_owned(peer)
    assert not case.records() and all(not item.exists() for item in case.profile_directories.values())
    EVIDENCE.mkdir(parents=True, exist_ok=True)
    (EVIDENCE / "peer-host-remux.json").write_text(json.dumps({
        "ordinary": healthy, "actual_denials": access, "sid_a": own_sid, "sid_b": peer_sid,
    }, indent=2), encoding="utf8")
