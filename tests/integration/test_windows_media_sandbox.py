"""Native AppContainer: ordinary controls versus kernel enforced denial.

Run with scripts/test.ps1 -OnlyPytest; all data/executable copies are private.
Direct factory checks use the real Windows Job; integration checks use the
production owned-process hook and FFprobeService. This is not a Linux/LPAC gate.
"""
from __future__ import annotations

import ctypes
import gc
import hashlib
import importlib
import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import uuid
from contextlib import suppress
from ctypes import wintypes
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import psutil
import pytest

from mediadl.utils import processes
from tests.integration.windows_native_oracle import ordinary_appcontainer_attributes

ROOT = Path(__file__).resolve().parents[2]
EVIDENCE = ROOT / "Windows/work/windows-sandbox-20261102"
pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="real Windows AppContainer enforcement")
SUSPENDED = 4


class Native:
    def __init__(self):
        self.kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        self.security = ctypes.WinDLL("advapi32", use_last_error=True)
        self.base = ctypes.WinDLL("kernelbase", use_last_error=True)
        self.userenv = ctypes.WinDLL("userenv", use_last_error=True)
        bindings = (
            (self.kernel, "CloseHandle", [wintypes.HANDLE], wintypes.BOOL),
            (self.kernel, "GetCurrentProcess", [], wintypes.HANDLE),
            (self.kernel, "GetProcessHandleCount", [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)], wintypes.BOOL),
            (self.kernel, "GetProcessMitigationPolicy", [wintypes.HANDLE, ctypes.c_int,
                                                         wintypes.LPVOID, ctypes.c_size_t], wintypes.BOOL),
            (self.kernel, "CreateEventW", [wintypes.LPVOID, wintypes.BOOL, wintypes.BOOL, wintypes.LPCWSTR], wintypes.HANDLE),
            (self.kernel, "DuplicateHandle", [wintypes.HANDLE, wintypes.HANDLE, wintypes.HANDLE,
                                              ctypes.POINTER(wintypes.HANDLE), wintypes.DWORD, wintypes.BOOL, wintypes.DWORD], wintypes.BOOL),
            (self.base, "CompareObjectHandles", [wintypes.HANDLE, wintypes.HANDLE], wintypes.BOOL),
            (self.security, "OpenProcessToken", [wintypes.HANDLE, wintypes.DWORD, ctypes.POINTER(wintypes.HANDLE)], wintypes.BOOL),
            (self.security, "GetTokenInformation", [wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID,
                                                    wintypes.DWORD, ctypes.POINTER(wintypes.DWORD)], wintypes.BOOL),
            (self.security, "GetFileSecurityW", [wintypes.LPCWSTR, wintypes.DWORD, wintypes.LPVOID,
                                                wintypes.DWORD, ctypes.POINTER(wintypes.DWORD)], wintypes.BOOL),
            (self.security, "DuplicateToken", [wintypes.HANDLE, ctypes.c_int,
                                               ctypes.POINTER(wintypes.HANDLE)], wintypes.BOOL),
            (self.security, "ConvertStringSecurityDescriptorToSecurityDescriptorW",
             [wintypes.LPCWSTR, wintypes.DWORD, ctypes.POINTER(wintypes.LPVOID), wintypes.LPVOID], wintypes.BOOL),
            (self.security, "AccessCheck", [wintypes.LPVOID, wintypes.HANDLE, wintypes.DWORD,
                                             wintypes.LPVOID, wintypes.LPVOID, ctypes.POINTER(wintypes.DWORD),
                                             ctypes.POINTER(wintypes.DWORD), ctypes.POINTER(wintypes.BOOL)], wintypes.BOOL),
            (self.kernel, "LocalFree", [wintypes.LPVOID], wintypes.LPVOID),
            (self.userenv, "DeleteAppContainerProfile", [wintypes.LPCWSTR], ctypes.c_long),
        )
        for library, name, arguments, result in bindings:
            function = getattr(library, name)
            function.argtypes, function.restype = arguments, result

    @staticmethod
    def check(result):
        if not result:
            raise ctypes.WinError(ctypes.get_last_error())

    @staticmethod
    def stderr_has_error(stderr, code):
        """Detached native CLI may use UTF-8 when LPAC denies locale setup."""
        message = ctypes.FormatError(code).strip()
        return any(message.encode(encoding) in stderr for encoding in ("utf8", "mbcs", "oem"))

    def token(self, process):
        handle = wintypes.HANDLE()
        self.check(self.security.OpenProcessToken(int(process._handle), 8, ctypes.byref(handle)))
        try:
            result = {}
            # Values follow the official winnt.h TOKEN_INFORMATION_CLASS enum.
            for name, information in (("appcontainer", 29), ("capabilities", 30)):
                required = wintypes.DWORD()
                sized = self.security.GetTokenInformation(handle, information, None, 0, ctypes.byref(required))
                error = ctypes.get_last_error()
                assert not sized and error == 122 and required.value >= ctypes.sizeof(wintypes.DWORD), (
                    name, information, error, required.value)
                storage = ctypes.create_string_buffer(required.value)
                self.check(self.security.GetTokenInformation(handle, information, storage, len(storage), ctypes.byref(required)))
                result[name] = ctypes.cast(storage, ctypes.POINTER(wintypes.DWORD))[0]
            return result
        finally:
            self.kernel.CloseHandle(handle)

    def dacl(self, path):
        required = wintypes.DWORD()
        self.security.GetFileSecurityW(str(path), 4, None, 0, ctypes.byref(required))
        assert required.value
        storage = ctypes.create_string_buffer(required.value)
        self.check(self.security.GetFileSecurityW(str(path), 4, storage, len(storage), ctypes.byref(required)))
        return hashlib.sha256(storage.raw[:required.value]).hexdigest()

    def package_access(self, process):
        """Measure actual AAPP/AR access; failed APIs never mean denied access."""
        primary, token = wintypes.HANDLE(), wintypes.HANDLE()
        self.check(self.security.OpenProcessToken(int(process._handle), 0xA, ctypes.byref(primary)))
        try:
            self.check(self.security.DuplicateToken(primary, 2, ctypes.byref(token)))
            result = {}
            for name, sid in (("all_packages", "S-1-15-2-1"), ("restricted_packages", "S-1-15-2-2")):
                descriptor = wintypes.LPVOID()
                self.check(self.security.ConvertStringSecurityDescriptorToSecurityDescriptorW(
                    f"O:SYG:SYD:(A;;0x1;;;WD)(A;;0x1;;;{sid})", 1, ctypes.byref(descriptor), None))
                try:
                    mapping = (wintypes.DWORD * 4)(1, 2, 4, 7)
                    privileges = ctypes.create_string_buffer(1024)
                    length, granted, status = wintypes.DWORD(len(privileges)), wintypes.DWORD(), wintypes.BOOL()
                    self.check(self.security.AccessCheck(descriptor, token, 1, mapping, privileges,
                                                        ctypes.byref(length), ctypes.byref(granted), ctypes.byref(status)))
                    result[name] = bool(status.value)
                    assert granted.value == int(bool(status.value))
                finally:
                    self.kernel.LocalFree(descriptor)
            return result
        finally:
            if token:
                self.kernel.CloseHandle(token)
            self.kernel.CloseHandle(primary)

    def inherited_event(self, process, original):
        duplicate = wintypes.HANDLE()
        if not self.kernel.DuplicateHandle(int(process._handle), original, self.kernel.GetCurrentProcess(),
                                           ctypes.byref(duplicate), 0, False, 2):
            assert ctypes.get_last_error() == 6  # ERROR_INVALID_HANDLE
            return False
        try:
            return bool(self.base.CompareObjectHandles(original, duplicate))
        finally:
            self.kernel.CloseHandle(duplicate)

    def child_policy(self, process):
        flags = wintypes.DWORD()
        self.check(self.kernel.GetProcessMitigationPolicy(int(process._handle), 13,
                                                         ctypes.byref(flags), ctypes.sizeof(flags)))
        return flags.value

    def handle_count(self):
        count = wintypes.DWORD()
        self.check(self.kernel.GetProcessHandleCount(self.kernel.GetCurrentProcess(), ctypes.byref(count)))
        return count.value

    def delete_profile(self, name):
        code = self.userenv.DeleteAppContainerProfile(name) & 0xFFFFFFFF
        assert code in {0, 0x80070002, 0x80070490}, f"test profile cleanup failed: {code:#x}"


class Launch:
    def __init__(self, job, stream):
        self.job, self.stream, self.process, self.closed = job, stream, None, False

    def resume(self):
        self.job.assign_and_resume(self.process)

    def close(self):
        if self.closed:
            return
        try:
            if self.job is not None:
                self.job.stop()
            elif self.process is not None:
                processes.stop_tree(self.process)
        finally:
            try:
                if self.job is not None:
                    self.job.close()
                elif self.process is not None:
                    processes.release_owned(self.process)
                if self.process is not None:
                    if self.process.poll() is None:
                        self.process.kill()  # also covers an exception before Job assignment
                    self.process.communicate(timeout=5)
                    self.process.wait(timeout=5)
            finally:
                if self.process is not None:
                    for stream in (self.process.stdout, self.process.stderr):
                        if stream:
                            stream.close()
                    self.process._handle.Close()
                self.stream.close()
                self.closed = True


class Pilot:
    def __init__(self, candidate, native, directory):
        self.candidate, self.native, self.directory = candidate, native, directory
        self.launches = []

    def spawn(self, binary, arguments, media, *, sandbox=True, resume=True, close_fds=True, mode="rb", creationflags=None, owned=False, resource_limits=None):
        assert not owned or resume
        launch = Launch(None if owned else processes._WindowsJob(), media.open(mode))
        self.launches.append(launch)  # cleanup ownership precedes process creation
        try:
            factory = self.candidate.popen_factory(binary) if sandbox else subprocess.Popen
            options = {"stdin": launch.stream, "stdout": subprocess.PIPE, "stderr": subprocess.PIPE,
                       "close_fds": close_fds, "creationflags": (subprocess.CREATE_NO_WINDOW | SUSPENDED)
                       if creationflags is None else creationflags}
            if owned:
                native = {"popen_factory": factory, "atomic_job": True} if sandbox else {}
                launch.process = processes.popen_owned([str(binary), *arguments],
                                                       resource_limits=resource_limits, **native, **options)
            else:
                launch.process = factory([str(binary), *arguments], **options)
            if resume and not owned:
                launch.resume()
            return launch
        except BaseException:
            launch.close()
            raise

    def run(self, binary, arguments, media, *, sandbox=True, mode="rb", owned=False, resource_limits=None):
        launch = self.spawn(binary, arguments, media, sandbox=sandbox, mode=mode, owned=owned,
                            resource_limits=resource_limits)
        try:
            output, error = launch.process.communicate(timeout=15)
            return subprocess.CompletedProcess(arguments, launch.process.returncode, output, error)
        finally:
            launch.close()
            self.launches.remove(launch)  # completed Popen reader threads need no cleanup lease

    def close(self):
        for launch in reversed(self.launches):
            launch.close()


@pytest.fixture(scope="module")
def pilot(request, tmp_path_factory):
    native = Native()
    leases = EVIDENCE / "profile-leases"
    leases.mkdir(parents=True, exist_ok=True)
    for record in leases.glob("*.json"):
        value = json.loads(record.read_text())
        assert value["signature"] == "MDA_SANDBOX_TEST_PROFILE_V1"
        assert value["name"] == "MDA.Test." + record.stem and re.fullmatch("[0-9a-f]{32}", record.stem)
        try:
            alive = psutil.Process(value["pid"]).create_time() == value["started"]
        except psutil.NoSuchProcess:
            alive = False
        if not alive:
            native.delete_profile(value["name"])
            record.unlink()
    unique = uuid.uuid4().hex
    name = "MDA.Test." + unique
    record = leases / (unique + ".json")
    candidate = None
    holder = None
    original_profile = None
    production_module = False
    def cleanup():
        if holder is not None:
            holder.close()
        native.delete_profile(name)
        record.unlink(missing_ok=True)
        if candidate is not None:
            if production_module:
                candidate.PROFILE_NAME = original_profile
            else:
                sys.modules.pop(candidate.__name__, None)
    request.addfinalizer(cleanup)
    record.write_text(json.dumps({"signature": "MDA_SANDBOX_TEST_PROFILE_V1", "name": name,
                                  "pid": os.getpid(), "started": psutil.Process().create_time()}))
    selected = request.config.getoption("--windows-media-sandbox-source", default="")
    source = Path(selected).resolve() if selected else ROOT / "src/mediadl/utils/windows_media_sandbox.py"
    assert source.is_file(), "Windows sandbox launcher is absent on the baseline"
    production_module = source == ROOT / "src/mediadl/utils/windows_media_sandbox.py"
    if production_module:
        candidate = importlib.import_module("mediadl.utils.windows_media_sandbox")
        original_profile = candidate.PROFILE_NAME
    else:
        spec = importlib.util.spec_from_file_location("sandbox_candidate_" + unique, source)
        candidate = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = candidate
        spec.loader.exec_module(candidate)
    candidate.PROFILE_NAME = name
    directory = tmp_path_factory.mktemp("appcontainer-runtime")
    binary = ROOT / "vendor/ffmpeg/ffprobe.exe"
    trusted = json.loads((ROOT / "vendor/integrity.json").read_text())["ffmpeg"]["files"]["ffmpeg/ffprobe.exe"]
    assert hashlib.sha256(binary.read_bytes()).hexdigest() == trusted
    shutil.copyfile(binary, directory / "ffprobe.exe")
    shutil.copyfile(Path(os.environ["SYSTEMROOT"]) / "System32/cmd.exe", directory / "cmd.exe")
    assert hashlib.sha256((directory / "ffprobe.exe").read_bytes()).hexdigest() == trusted
    holder = Pilot(candidate, native, directory)
    (EVIDENCE / "mechanism-source.json").write_text(json.dumps({
        "launcher_sha256": hashlib.sha256(source.read_bytes()).hexdigest(), "ffprobe_sha256": trusted,
        "python": sys.version, "windows": list(sys.getwindowsversion()), "source": str(source),
        "mode": "production AppContainer with existing Windows Job"}, indent=2))
    return holder


@pytest.fixture
def media(tmp_path):
    path = tmp_path / "selected.mp4"
    shutil.copyfile(ROOT / "tests/media/mda_room_sample.mp4", path)
    return path


def probe_args(source):
    return ["-v", "error", "-show_entries", "format=duration:stream=codec_name,codec_type", "-of", "json", *source]


def test_lpac_ignores_all_application_packages_and_retains_restricted_packages(pilot, media):
    binary = pilot.directory / "ffprobe.exe"
    ordinary = pilot.spawn(binary, probe_args(["-fd", "0", "fd:"]), media, sandbox=False, resume=False)
    sandboxed = None
    try:
        assert pilot.native.package_access(ordinary.process) == {"all_packages": True, "restricted_packages": True}
        sandboxed = pilot.spawn(binary, probe_args(["-fd", "0", "fd:"]), media, resume=False)
        actual = pilot.native.package_access(sandboxed.process)
        assert actual == {"all_packages": False, "restricted_packages": True}
        (EVIDENCE / "native-appcontainer-access.json").write_text(json.dumps(actual, indent=2))
    finally:
        if sandboxed is not None:
            sandboxed.close()
        ordinary.close()


def test_lpac_denies_aapp_only_media_after_an_ordinary_appcontainer_reads_it(pilot, media, tmp_path, monkeypatch):
    from tests.integration.test_windows_media_identity import file_grant

    canary = tmp_path / "aapp-only.mp4"
    shutil.copyfile(media, canary)
    before = pilot.native.dacl(media), pilot.native.dacl(media.parent)
    api, sid = pilot.candidate._Windows(), wintypes.LPVOID()
    api.checked(api.security.ConvertStringSidToSidW("S-1-15-2-1", ctypes.byref(sid)))
    windows_class = api.__class__
    original_attributes = windows_class.attributes

    try:
        with file_grant(api, canary, sid, 0x00120089):
            binary = pilot.directory / "ffprobe.exe"
            with monkeypatch.context() as control:
                # A deliberate ordinary-AC positive control, never a fallback.
                control.setattr(windows_class, "attributes", ordinary_appcontainer_attributes(original_attributes))
                healthy = pilot.run(binary, probe_args([str(canary)]), media)
            assert healthy.returncode == 0 and json.loads(healthy.stdout)["streams"], healthy.stderr
            denied = pilot.run(binary, probe_args([str(canary)]), media)
            assert denied.returncode != 0 and b"Permission denied" in denied.stderr, denied.stderr
            assert not json.loads(denied.stdout).get("streams")
            assert canary.read_bytes() == media.read_bytes()
    finally:
        api.security.FreeSid(sid)
    assert (pilot.native.dacl(media), pilot.native.dacl(media.parent)) == before


def test_real_bundled_ffprobe_reads_brokered_regular_file_and_has_appcontainer_token(pilot, media):
    binary = pilot.directory / "ffprobe.exe"
    acl = pilot.native.dacl(media), pilot.native.dacl(media.parent)
    ordinary = pilot.run(binary, probe_args(["-fd", "0", "fd:"]), media, sandbox=False)
    assert ordinary.returncode == 0, ordinary.stderr
    launch = pilot.spawn(binary, probe_args(["-fd", "0", "fd:"]), media, resume=False)
    try:
        token = pilot.native.token(launch.process)
        assert token == {"appcontainer": 1, "capabilities": 0}
        launch.resume()
        output, error = launch.process.communicate(timeout=15)
        assert launch.process.returncode == 0, error
        actual, expected = json.loads(output), json.loads(ordinary.stdout)
        assert actual["streams"] == expected["streams"] and actual["streams"]
        assert float(actual["format"]["duration"]) == float(expected["format"]["duration"]) > 0
        (EVIDENCE / "native-token.json").write_text(json.dumps(token, indent=2))
    finally:
        launch.close()
    assert (pilot.native.dacl(media), pilot.native.dacl(media.parent)) == acl


def test_real_bundled_ffprobe_seeks_moov_at_end_through_brokered_file(pilot, media, tmp_path):
    ffmpeg = ROOT / "vendor/ffmpeg/ffmpeg.exe"
    manifest = json.loads((ROOT / "vendor/integrity.json").read_text())
    assert hashlib.sha256(ffmpeg.read_bytes()).hexdigest() == manifest["ffmpeg"]["files"]["ffmpeg/ffmpeg.exe"]
    output = tmp_path / "moov-at-end.mp4"
    remux = processes.run_owned([str(ffmpeg), "-hide_banner", "-loglevel", "error", "-nostdin",
                                 "-i", str(media), "-map", "0", "-c", "copy", str(output)],
                                timeout=20, creationflags=subprocess.CREATE_NO_WINDOW)
    assert remux.returncode == 0, remux.stderr
    atoms = []
    with output.open("rb") as stream:
        while header := stream.read(8):
            assert len(header) == 8
            length, kind = int.from_bytes(header[:4], "big"), header[4:]
            if length == 1:
                length = int.from_bytes(stream.read(8), "big")
                assert length >= 16
                stream.seek(length - 16, os.SEEK_CUR)
            else:
                assert length >= 8
                stream.seek(length - 8, os.SEEK_CUR)
            atoms.append(kind)
    assert atoms.index(b"mdat") < atoms.index(b"moov")
    binary = pilot.directory / "ffprobe.exe"
    arguments = ["-v", "error", "-read_intervals", "1%+0.2", "-show_packets", "-show_entries",
                 "packet=stream_index,pts_time,size", "-of", "json", "-fd", "0", "fd:"]
    ordinary = pilot.run(binary, arguments, output, sandbox=False)
    assert ordinary.returncode == 0 and json.loads(ordinary.stdout)["packets"], ordinary.stderr
    actual = pilot.run(binary, arguments, output)
    assert actual.returncode == 0, actual.stderr
    assert json.loads(actual.stdout)["packets"] == json.loads(ordinary.stdout)["packets"]


def test_direct_foreign_file_input_is_denied_by_os_without_protocol_guards(pilot, media, tmp_path):
    foreign = tmp_path / "outside-grant.mp4"
    shutil.copyfile(media, foreign)
    acl = pilot.native.dacl(foreign), pilot.native.dacl(foreign.parent)
    binary = pilot.directory / "ffprobe.exe"
    control = pilot.run(binary, probe_args([str(foreign)]), media, sandbox=False)
    assert control.returncode == 0 and json.loads(control.stdout)["streams"], control.stderr
    denied = pilot.run(binary, probe_args([str(foreign)]), media)
    assert denied.returncode != 0
    assert b"Permission denied" in denied.stderr, denied.stderr
    assert not json.loads(denied.stdout).get("streams")
    assert (pilot.native.dacl(foreign), pilot.native.dacl(foreign.parent)) == acl


def test_real_ffprobe_http_is_denied_by_os_while_ordinary_control_reaches_trap(pilot, media, request):
    payload = media.read_bytes()
    hits = []

    class Trap(BaseHTTPRequestHandler):
        def do_GET(self):
            hits.append(self.path)
            self.send_response(200)
            self.send_header("Content-Type", "video/mp4")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            # A healthy FFprobe control can stop after reading metadata.
            with suppress(BrokenPipeError, ConnectionAbortedError, ConnectionResetError):
                self.wfile.write(payload)

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Trap)
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)

    def cleanup():
        if thread.is_alive():
            server.shutdown()
            thread.join(5)
        server.server_close()
        assert not thread.is_alive()

    request.addfinalizer(cleanup)
    thread.start()
    binary = pilot.directory / "ffprobe.exe"
    url = f"http://127.0.0.1:{server.server_port}/controlled.mp4"
    arguments = probe_args(["-rw_timeout", "1500000", url])
    control = pilot.run(binary, arguments, media, sandbox=False)
    assert control.returncode == 0 and json.loads(control.stdout)["streams"], control.stderr
    assert hits and set(hits) == {"/controlled.mp4"}
    before = len(hits)
    denied = pilot.run(binary, arguments, media)
    assert denied.returncode != 0
    # Ordinary AC may reach WFP's silent SYN drop (MinGW errno138). LPAC can
    # fail WinSock initialization earlier (native actor records startup10107).
    # Preserve that exact stage rather than claiming this proves a WFP hit.
    assert (b"Permission denied" in denied.stderr or b"Error number -138 occurred" in denied.stderr
            or (b"Error in auto_init()" in denied.stderr and b"I/O error" in denied.stderr)), denied.stderr
    assert len(hits) == before, "sandbox reached the same live HTTP server"
    assert not json.loads(denied.stdout).get("streams")
    after = pilot.run(binary, arguments, media, sandbox=False)
    assert after.returncode == 0 and json.loads(after.stdout)["streams"], after.stderr
    assert len(hits) > before


def test_readonly_stdin_is_enforced_even_for_writable_parent_handle(pilot, media, tmp_path):
    binary = pilot.directory / "cmd.exe"
    control = tmp_path / "write-control.txt"
    control.write_bytes(b"original selected bytes")
    arguments = ["/d", "/q", "/c", "echo changed >&0"]
    ordinary = pilot.run(binary, arguments, control, sandbox=False, mode="r+b")
    assert ordinary.returncode == 0 and control.read_bytes().startswith(b"changed"), ordinary.stderr
    selected = tmp_path / "read-only-input.txt"
    original = b"original selected bytes"
    selected.write_bytes(original)
    acl = pilot.native.dacl(selected), pilot.native.dacl(selected.parent)
    denied = pilot.run(binary, arguments, selected, mode="r+b")
    # CMD's ECHO reports WriteFile access denied without changing ERRORLEVEL.
    assert denied.returncode == 0
    assert pilot.native.stderr_has_error(denied.stderr, 5)
    assert selected.read_bytes() == original
    assert (pilot.native.dacl(selected), pilot.native.dacl(selected.parent)) == acl


def test_cmd_cannot_spawn_child_from_explicit_trusted_path(pilot, media):
    binary = pilot.directory / "cmd.exe"
    child = Path(os.environ["SYSTEMROOT"]) / "System32/cmd.exe"
    arguments = ["/d", "/q", "/c", str(child), "/d", "/q", "/c", "echo child-created"]
    control = pilot.run(binary, arguments, media, sandbox=False)
    assert control.returncode == 0 and b"child-created" in control.stdout, control.stderr
    launch = pilot.spawn(binary, arguments, media, resume=False)
    try:
        assert pilot.native.child_policy(launch.process) == 1
        launch.resume()
        output, error = launch.process.communicate(timeout=10)
        assert launch.process.returncode != 0 and b"child-created" not in output
        assert error, "child creation must reach a real OS refusal"
    finally:
        launch.close()


def test_cmd_environment_has_no_parent_secret_or_path_override(pilot, media, monkeypatch):
    binary = pilot.directory / "cmd.exe"
    secret = "owned-test-canary-" + uuid.uuid4().hex
    monkeypatch.setenv("MDA_SANDBOX_PARENT_SECRET", secret)
    monkeypatch.setenv("FFREPORT", secret)
    monkeypatch.setenv("HTTP_PROXY", secret)
    monkeypatch.setenv("USERPROFILE", secret)
    control = pilot.run(binary, ["/d", "/q", "/c", "set"], media, sandbox=False)
    assert control.returncode == 0 and secret.encode() in control.stdout, control.stderr
    actual = pilot.run(binary, ["/d", "/q", "/c", "set"], media)
    assert actual.returncode == 0, actual.stderr
    assert secret.encode() not in actual.stdout
    values = dict(line.split(b"=", 1) for line in actual.stdout.splitlines() if b"=" in line and not line.startswith(b"="))
    assert {b"systemroot", b"windir"} <= {key.lower() for key in values}
    assert not {b"mda_sandbox_parent_secret", b"ffreport", b"http_proxy", b"userprofile", b"path"} & {
        key.lower() for key in values}


def test_extra_inheritable_handle_is_not_in_child_handle_table(pilot, media):
    event = pilot.native.kernel.CreateEventW(None, True, False, None)
    pilot.native.check(event)
    os.set_handle_inheritable(event, True)
    binary = pilot.directory / "cmd.exe"
    try:
        ordinary = pilot.spawn(binary, ["/d", "/q", "/c", "echo ready"], media,
                               sandbox=False, resume=False, close_fds=False)
        try:
            assert pilot.native.inherited_event(ordinary.process, event), "ordinary control did not inherit the canary"
        finally:
            ordinary.close()
        sandboxed = pilot.spawn(binary, ["/d", "/q", "/c", "echo ready"], media, resume=False)
        try:
            assert not pilot.native.inherited_event(sandboxed.process, event)
            sandboxed.resume()
            output, error = sandboxed.process.communicate(timeout=10)
            assert sandboxed.process.returncode == 0 and b"ready" in output, error
        finally:
            sandboxed.close()
    finally:
        pilot.native.kernel.CloseHandle(event)


def test_existing_owned_job_cancels_real_running_sandbox_and_releases(pilot, media):
    arguments = ["/d", "/q", "/c", "echo owned-ready & for /l %i in (1,1,2147483647) do @rem"]
    launch = pilot.spawn(pilot.directory / "cmd.exe", arguments, media, owned=True)
    reader = None
    try:
        assert pilot.native.token(launch.process) == {"appcontainer": 1, "capabilities": 0}
        assert pilot.native.child_policy(launch.process) == 1
        lines = []
        reader = threading.Thread(target=lambda: lines.append(launch.process.stdout.readline()), daemon=True)
        reader.start()
        reader.join(5)
        assert not reader.is_alive(), "sandbox did not report ready"
        assert b"owned-ready" in lines[0]
        assert launch.process.poll() is None
        assert launch.process in processes._OWNED
        processes.stop_tree(launch.process)
        assert launch.process.wait(timeout=5) != 0
        processes.release_owned(launch.process)
        processes.release_owned(launch.process)
        assert launch.process not in processes._OWNED
    finally:
        launch.close()
        if reader is not None:
            reader.join(5)
            assert not reader.is_alive()


def test_assignment_failure_kills_and_reaps_real_suspended_sandbox(pilot, media, monkeypatch):
    created = []
    factory = pilot.candidate.popen_factory(pilot.directory / "ffprobe.exe")

    def capture(*args, **kwargs):
        process = factory(*args, **kwargs)
        created.append(process)
        return process

    def unavailable_assignment(job, process, *, atomic_job=False):
        assert atomic_job, "the native factory did not request creation in its owned Job"
        assert pilot.native.token(process) == {"appcontainer": 1, "capabilities": 0}
        raise OSError(50, "controlled Job assignment failure after native suspended creation")

    monkeypatch.setattr(processes._WindowsJob, "assign_and_resume", unavailable_assignment)
    try:
        with media.open("rb") as stream, pytest.raises(OSError, match="controlled Job assignment failure"):
            processes.popen_owned([str(pilot.directory / "ffprobe.exe"), *probe_args(["-fd", "0", "fd:"])],
                                  popen_factory=capture, atomic_job=True, stdin=stream, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                  close_fds=True, creationflags=subprocess.CREATE_NO_WINDOW)
        assert len(created) == 1
        assert created[0].wait(timeout=5) != 0
        assert created[0] not in processes._OWNED
        assert created[0].stdout.closed and created[0].stderr.closed
    finally:
        for process in created:
            if process.poll() is None:
                process.kill()
            process.communicate(timeout=5)
            process.stdout.close()
            process.stderr.close()
            process._handle.Close()


def test_unavailable_os_setup_fails_closed_without_popen_fallback(pilot, media, monkeypatch):
    factory = pilot.candidate.popen_factory(pilot.directory / "ffprobe.exe")

    def unsupported():
        raise OSError(50, "controlled unsupported AppContainer setup")

    def insecure_fallback(*args, **kwargs):
        raise AssertionError("ordinary Popen fallback attempted")

    monkeypatch.setattr(pilot.candidate, "_Windows", unsupported)
    monkeypatch.setattr(subprocess, "Popen", insecure_fallback)
    with media.open("rb") as stream:
        before = pilot.native.handle_count()
        for _ in range(8):
            with pytest.raises(OSError, match="controlled unsupported AppContainer"):
                processes.popen_owned([str(pilot.directory / "ffprobe.exe"), *probe_args(["-fd", "0", "fd:"])],
                                      popen_factory=factory, atomic_job=True, stdin=stream, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                      close_fds=True, creationflags=subprocess.CREATE_NO_WINDOW)
        assert pilot.native.handle_count() <= before + 1


def test_repeated_real_owned_codec_launches_do_not_leak_native_handles(pilot, media):
    binary = pilot.directory / "ffprobe.exe"
    warmup = pilot.run(binary, probe_args(["-fd", "0", "fd:"]), media, owned=True)
    assert warmup.returncode == 0
    gc.collect()
    before = pilot.native.handle_count()
    for _ in range(10):
        result = pilot.run(binary, probe_args(["-fd", "0", "fd:"]), media, owned=True)
        assert result.returncode == 0 and json.loads(result.stdout)["streams"], result.stderr
    gc.collect()
    assert pilot.native.handle_count() <= before + 1


def test_actual_ffprobe_service_flat_policy_reads_and_samples_with_no_acl_changes(pilot, media):
    from mediadl.media.ffprobe_service import FFprobeService

    binary = pilot.directory / "ffprobe.exe"
    acl = tuple(pilot.native.dacl(path) for path in (binary, binary.parent, media, media.parent))
    service = FFprobeService(binary, flat_media=True)
    result = service.probe(media, timeout=15)
    assert result is not None and result.video is not None and result.audio is not None
    assert result.duration > 0
    assert result.video.codec == "h264" and result.audio.codec == "aac"
    sampled = service.sample_bitrates(media, seconds=1, timeout=15)
    assert sampled and all(rate > 0 for rate in sampled.values())
    assert tuple(pilot.native.dacl(path) for path in (binary, binary.parent, media, media.parent)) == acl
    assert not processes._OWNED


def test_foreign_file_write_is_denied_by_os_with_positive_control(pilot, media, tmp_path):
    target = tmp_path / "outside-selected-input.txt"
    original = b"owned foreign sentinel"
    target.write_bytes(original)
    binary = pilot.directory / "cmd.exe"
    arguments = ["/d", "/q", "/c", "echo", "changed", ">", str(target)]
    ordinary = pilot.run(binary, arguments, media, sandbox=False)
    assert ordinary.returncode == 0 and target.read_bytes().startswith(b"changed"), ordinary.stderr
    target.write_bytes(original)
    acl = pilot.native.dacl(target), pilot.native.dacl(target.parent)
    denied = pilot.run(binary, arguments, media)
    assert denied.returncode in {0, 1}
    assert pilot.native.stderr_has_error(denied.stderr, 5)
    assert target.read_bytes() == original
    assert (pilot.native.dacl(target), pilot.native.dacl(target.parent)) == acl


def test_parent_exit_closes_existing_owned_job_and_kills_real_sandbox(pilot, media, tmp_path, request):
    from mediadl.utils import paths

    # The exited parent's per-launch profile receipt lands in this test's own
    # data root, so cleanup recovers that exact OS profile instead of leaking it.
    data = paths.app_data_dir()
    helper = tmp_path / "owned_parent.py"
    helper.write_text('''import json, os, subprocess, sys
from pathlib import Path
import psutil
sys.path.insert(0, sys.argv[1])
from mediadl.utils import paths, processes, windows_media_sandbox
binary, media, profile, data = sys.argv[2:]
paths.app_data_dir = lambda: Path(data)
windows_media_sandbox.PROFILE_NAME = profile
with open(media, "rb") as stream:
    process = processes.popen_owned([binary, "/d", "/q", "/c", "echo parent-ready & for /l %i in (1,1,2147483647) do @rem"], popen_factory=windows_media_sandbox.popen_factory(Path(binary)), atomic_job=True, stdin=stream, stdout=subprocess.PIPE, stderr=subprocess.PIPE, close_fds=True, creationflags=subprocess.CREATE_NO_WINDOW)
    ready = process.stdout.readline()
    print(json.dumps({"pid": process.pid, "created": psutil.Process(process.pid).create_time(), "ready": ready.decode("ascii").strip()}), flush=True)
    os._exit(0)  # bypass finalizers: the kernel must close the Job handle
''', encoding="utf8")
    holder = {"process": None}

    def cleanup():
        parent = holder["process"]
        if parent is not None:
            processes.stop_tree(parent)
            parent.communicate(timeout=5)
            processes.release_owned(parent)
            parent.stdout.close()
            parent.stderr.close()
            parent._handle.Close()
            recover = getattr(pilot.candidate, "recover_profiles", None)
            if recover is not None:
                # Only this test's exact data root, never the person's data.
                with pytest.MonkeyPatch.context() as scope:
                    scope.setattr(paths, "app_data_dir", lambda: data)
                    assert recover(), "the exited parent's owned native profile was not recovered"
                    root = pilot.candidate.profile_records_root()
                    assert not root.exists() or not any(root.iterdir())

    request.addfinalizer(cleanup)
    parent = processes.popen_owned([sys.executable, str(helper), str(ROOT / "src"),
                                    str(pilot.directory / "cmd.exe"), str(media), pilot.candidate.PROFILE_NAME,
                                    str(data)],
                                   stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                   creationflags=subprocess.CREATE_NO_WINDOW)
    holder["process"] = parent
    output, error = parent.communicate(timeout=15)
    assert parent.returncode == 0, error
    child = json.loads(output)
    assert child["ready"] == "parent-ready"
    # The outer Job is deliberately still open here. Its cleanup must not be
    # what kills the sandbox: the exited parent's own Job must do that first.
    try:
        descendant = psutil.Process(child["pid"])
    except psutil.NoSuchProcess:
        return
    if descendant.create_time() == child["created"]:
        descendant.wait(timeout=5)


def test_actual_probe_cancellation_reaps_old_process_before_next_selection(pilot, media, tmp_path, monkeypatch):
    from mediadl.media.ffprobe_service import FFprobeService

    stop = threading.Event()
    created = []
    selector = processes.media_probe_policy

    def recording_selector(path):
        actual = selector(path)

        def spawn(*args, **kwargs):
            process = actual.popen_factory(*args, **kwargs)
            created.append(process)
            stop.set()  # a real suspended process exists before old selection is cancelled
            return process

        return replace(actual, popen_factory=spawn)

    service = FFprobeService(pilot.directory / "ffprobe.exe", flat_media=True)
    try:
        with monkeypatch.context() as boundary:
            boundary.setattr(processes, "media_probe_policy", recording_selector)
            assert service.probe(media, timeout=15, stop=stop) is None
        assert len(created) == 1 and created[0].poll() is not None
        assert created[0] not in processes._OWNED
        media.unlink()  # the cancelled native process and parent broker released input
        selected = tmp_path / "new-selection.mp4"
        shutil.copyfile(ROOT / "tests/media/mda_room_sample.mp4", selected)
        result = service.probe(selected, timeout=15)
        assert result is not None and result.path == selected and result.duration > 0
        assert not processes._OWNED
    finally:
        for process in created:
            if process.poll() is None:
                processes.stop_tree(process)
            # FFprobeService's sole bounded reader already closed these pipes.
            # Cleanup must reap, never start another reader on closed streams.
            process.wait(timeout=5)
            processes.release_owned(process)
            process.stdout.close()
            process.stderr.close()
            process._handle.Close()


def test_windows_exact_output_file_acl_faststart_feasibility(pilot, media, tmp_path, request, monkeypatch):
    """Exploration only: unchanged launcher, one file ACE, no directory grant.

    This proves a proposed output mechanism, not a production FFmpeg policy
    or a filesystem quota. The input remains the launcher's RO inherited fd.
    """
    evidence = ROOT / "Windows/work/windows-remux-exact-file-20261104"
    evidence.mkdir(parents=True, exist_ok=True)
    api = pilot.candidate._Windows()
    pointer = wintypes.LPVOID

    class Trustee(ctypes.Structure):
        _fields_ = [("multiple", pointer), ("operation", ctypes.c_int),
                    ("form", ctypes.c_int), ("kind", ctypes.c_int), ("name", pointer)]

    class ExplicitAccess(ctypes.Structure):
        _fields_ = [("permissions", wintypes.DWORD), ("mode", ctypes.c_int),
                    ("inheritance", wintypes.DWORD), ("trustee", Trustee)]

    api._bind(api.security, "GetSecurityInfo", [wintypes.HANDLE, ctypes.c_int, wintypes.DWORD,
              pointer, pointer, ctypes.POINTER(pointer), pointer, ctypes.POINTER(pointer)], wintypes.DWORD)
    api._bind(api.security, "SetEntriesInAclW", [wintypes.ULONG, ctypes.POINTER(ExplicitAccess),
              pointer, ctypes.POINTER(pointer)], wintypes.DWORD)
    api._bind(api.security, "SetSecurityInfo", [wintypes.HANDLE, ctypes.c_int, wintypes.DWORD,
              pointer, pointer, pointer, pointer], wintypes.DWORD)
    api._bind(api.security, "ConvertSecurityDescriptorToStringSecurityDescriptorW",
              [pointer, wintypes.DWORD, wintypes.DWORD, ctypes.POINTER(wintypes.LPWSTR), pointer], wintypes.BOOL)
    api._bind(api.kernel, "LocalFree", [pointer], pointer)
    handles = []
    allocations = []
    original_dacl = pointer()
    changed = False

    def security_snapshot(path):
        required = wintypes.DWORD()
        pilot.native.security.GetFileSecurityW(str(path), 4, None, 0, ctypes.byref(required))
        storage = ctypes.create_string_buffer(required.value)
        api.checked(pilot.native.security.GetFileSecurityW(str(path), 4, storage, len(storage), ctypes.byref(required)))
        sddl = wintypes.LPWSTR()
        api.checked(api.security.ConvertSecurityDescriptorToStringSecurityDescriptorW(
            storage, 1, 4, ctypes.byref(sddl), None))
        try:
            return {"sddl": sddl.value, "control": int.from_bytes(storage.raw[2:4], "little"),
                    "sha256": hashlib.sha256(storage.raw[:required.value]).hexdigest()}
        finally:
            api.kernel.LocalFree(ctypes.cast(sddl, pointer))

    def cleanup():
        try:
            pilot.close()  # physical process drain precedes ACL/file lease removal
            if changed and handles:
                api.status(api.security.SetSecurityInfo(handles[0], 1, 0x80000004, None, None, original_dacl, None))
        finally:
            for handle in reversed(handles):
                api.kernel.CloseHandle(handle)
            handles.clear()
            for allocation in reversed(allocations):
                api.kernel.LocalFree(allocation)
            allocations.clear()

    request.addfinalizer(cleanup)  # registered before output/profile/file creation
    output = tmp_path / "exact-allowed-output.mp4"
    handle = api.kernel.CreateFileW(str(output), 0xC0060000, 3, None, 1, 0x00200080, None)
    assert handle not in (None, pilot.candidate._INVALID_HANDLE), ctypes.WinError(ctypes.get_last_error())
    handles.append(handle)  # READ|WRITE share, deliberately no DELETE share
    parent_acl = pilot.native.dacl(tmp_path)
    source_acl = pilot.native.dacl(media)
    source_hash = hashlib.sha256(media.read_bytes()).hexdigest()
    descriptor = pointer()
    api.status(api.security.GetSecurityInfo(handle, 1, 4, None, None,
                                           ctypes.byref(original_dacl), None, ctypes.byref(descriptor)))
    allocations.append(descriptor)
    # This is our newly created empty file, not a pre-existing user object.
    # Protect its initial DACL against inheritance before granting any SID.
    # SetSecurityInfo otherwise recomputes inherited ACEs during restoration.
    api.status(api.security.SetSecurityInfo(handle, 1, 0x80000004, None, None, original_dacl, None))
    before_output = pilot.native.dacl(output)
    before_security = security_snapshot(output)
    ffmpeg = ROOT / "vendor/ffmpeg/ffmpeg.exe"
    trusted = json.loads((ROOT / "vendor/integrity.json").read_text())["ffmpeg"]["files"]["ffmpeg/ffmpeg.exe"]
    assert hashlib.sha256(ffmpeg.read_bytes()).hexdigest() == trusted
    limits = processes.ProcessLimits(memory_bytes=512 * 1024 * 1024, cpu_seconds=60)

    def remux(destination):
        return ["-hide_banner", "-nostdin", "-loglevel", "error", "-y", "-threads", "1",
                "-fd", "0", "-i", "fd:", "-map", "0:v:0", "-map", "0:a:0?", "-c", "copy",
                "-movflags", "+faststart", "-f", "mp4", str(destination), "-progress", "pipe:1", "-nostats"]

    ordinary = pilot.run(ffmpeg, remux(tmp_path / "ordinary-control.mp4"), media,
                         sandbox=False, owned=True, resource_limits=limits)
    assert ordinary.returncode == 0, ordinary.stderr
    denied = pilot.run(ffmpeg, remux(output), media, owned=True, resource_limits=limits)
    assert denied.returncode != 0 and b"Permission denied" in denied.stderr, denied.stderr
    assert output.stat().st_size == 0
    original_enter = pilot.candidate._ProfileLease.__enter__
    granted_profiles = []

    def grant_to_created_profile(lease):
        nonlocal changed
        entered = original_enter(lease)
        try:
            # Atomic native creation owns a fresh profile for this launch.
            # Grant only that exact SID on our newly created output file.
            entry = ExplicitAccess(0x0012019F, 1, 0, Trustee(None, 0, 0, 0, entered.sid))
            granted_dacl = pointer()
            api.status(api.security.SetEntriesInAclW(1, ctypes.byref(entry), original_dacl,
                                                   ctypes.byref(granted_dacl)))
            allocations.append(granted_dacl)
            api.status(api.security.SetSecurityInfo(handle, 1, 0x80000004, None, None, granted_dacl, None))
            changed = True
            granted_profiles.append(api.sid_text(entered.sid))
            assert pilot.native.dacl(tmp_path) == parent_acl, "directory ACL must never change"
            return entered
        except BaseException:
            entered.close()
            raise

    with monkeypatch.context() as grant:
        grant.setattr(pilot.candidate._ProfileLease, "__enter__", grant_to_created_profile)
        granted = pilot.run(ffmpeg, remux(output), media, owned=True, resource_limits=limits)
    assert len(granted_profiles) == 1
    (evidence / "grant-attempt.json").write_text(json.dumps({
        "ffmpeg_sha256": trusted, "returncode": granted.returncode,
        "stderr": granted.stderr.decode("utf8", "replace"),
        "progress": granted.stdout.decode("utf8", "replace"), "output_bytes": output.stat().st_size,
        "changed_only_file_dacl": True, "changed_mandatory_label": False,
        "job_memory_bytes": limits.memory_bytes, "job_cpu_seconds": limits.cpu_seconds,
        "granted_fresh_package_sid": granted_profiles[0],
    }, indent=2), encoding="utf8")
    assert granted.returncode == 0, granted.stderr
    assert b"progress=end" in granted.stdout and output.stat().st_size > 0
    atoms = []
    with output.open("rb") as stream:
        while header := stream.read(8):
            assert len(header) == 8
            length, kind = int.from_bytes(header[:4], "big"), header[4:]
            if length == 1:
                length = int.from_bytes(stream.read(8), "big")
                assert length >= 16
                stream.seek(length - 16, os.SEEK_CUR)
            else:
                assert length >= 8
                stream.seek(length - 8, os.SEEK_CUR)
            assert stream.tell() <= output.stat().st_size
            atoms.append(kind)
    assert atoms.index(b"moov") < atoms.index(b"mdat"), "faststart must precede media payload"

    def decoded(path):
        arguments = ["-hide_banner", "-nostdin", "-loglevel", "error", "-threads", "1",
                     "-fd", "0", "-i", "fd:", "-map", "0:v:0", "-map", "0:a:0?",
                     "-c:v", "rawvideo", "-threads", "1", "-c:a", "pcm_s16le", "-f", "framemd5", "pipe:1"]
        result = pilot.run(ffmpeg, arguments, path, sandbox=False, owned=True, resource_limits=limits)
        assert result.returncode == 0, result.stderr
        frames = []
        for line in result.stdout.splitlines():
            if line and not line.startswith(b"#"):
                fields = [field.strip() for field in line.split(b",")]
                assert len(fields) == 6
                frames.append((fields[0], fields[4], fields[5]))
        assert frames and {frame[0] for frame in frames} == {b"0", b"1"}
        return frames

    original_frames, output_frames = decoded(media), decoded(output)
    assert output_frames == original_frames, "full decoded video/audio payload changed"
    sibling = tmp_path / "ungranted-sibling.mp4"
    sibling.write_bytes(b"owned sibling sentinel")
    sibling_acl = pilot.native.dacl(sibling)
    denied_sibling = pilot.run(ffmpeg, remux(sibling), media, owned=True, resource_limits=limits)
    assert denied_sibling.returncode != 0 and b"Permission denied" in denied_sibling.stderr, denied_sibling.stderr
    assert sibling.read_bytes() == b"owned sibling sentinel"
    assert pilot.native.dacl(sibling) == sibling_acl
    assert pilot.native.dacl(tmp_path) == parent_acl and pilot.native.dacl(media) == source_acl
    assert hashlib.sha256(media.read_bytes()).hexdigest() == source_hash
    api.status(api.security.SetSecurityInfo(handle, 1, 0x80000004, None, None, original_dacl, None))
    changed = False
    after_security = security_snapshot(output)
    (evidence / "restored-security.json").write_text(json.dumps({
        "before": before_security, "after": after_security,
    }, indent=2), encoding="utf8")
    assert pilot.native.dacl(output) == before_output, (before_security, after_security)
    assert not processes._OWNED
    (evidence / "readback.json").write_text(json.dumps({
        "source_sha256": source_hash, "output_sha256": hashlib.sha256(output.read_bytes()).hexdigest(),
        "top_level_atoms": [atom.decode("ascii") for atom in atoms],
        "decoded_frames": len(output_frames),
        "decoded_payload_sha256": hashlib.sha256(repr(output_frames).encode("ascii")).hexdigest(),
        "ordinary_success": True, "denied_before_grant": True, "denied_sibling": True,
        "file_dacl_restored": True, "unchanged_parent_source_sibling_dacl": True,
        "changed_mandatory_label": False, "remaining_owned_processes": len(processes._OWNED),
    }, indent=2), encoding="utf8")
