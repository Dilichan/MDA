"""Independent native Linux media policy and production service integration."""
from __future__ import annotations

import errno
import hashlib
import importlib.util
import json
import os
import select
import shutil
import signal
import socket
import subprocess
import sys
import threading
from contextlib import ExitStack
from dataclasses import replace
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from mediadl.media.input_policy import flat_file_input_options
from mediadl.utils import processes

ROOT = Path(__file__).resolve().parents[2]
SOURCE = ROOT / "linux/media_probe_sandbox.c"
PARENT_PID = True
REMUX_BASELINE = None
pytestmark = pytest.mark.skipif(sys.platform != "linux" or Path("/mda") != ROOT,
                                reason="native pilot requires the disposable canonical Linux runner")


class LinuxPilot:
    def __init__(self, helper):
        self.helper = helper
        self.probe = helper.parent / "boundary-probe"
        self.children = []
        self.orphan_pidfds = []

    def spawn(self, executable, arguments, media, *, sandbox=True, output=None, **kwargs):
        with media.open("rb") as stream, ExitStack() as handles:
            target = handles.enter_context(output.open("w+b")) if output is not None else subprocess.PIPE
            command = [str(executable), *arguments]
            if sandbox:
                command = [str(self.helper), *([str(os.getpid())] if PARENT_PID else []), *command]
            process = processes.popen_owned(command, stdin=stream, stdout=target,
                                            stderr=subprocess.PIPE, close_fds=True, **kwargs)
        self.children.append(process)
        return process

    @staticmethod
    def dispose(process):
        try:
            processes.stop_tree(process)
            process.wait(timeout=5)
        finally:
            processes.release_owned(process)
            for stream in (process.stdin, process.stdout, process.stderr):
                if stream is not None:
                    stream.close()

    def run(self, executable, arguments, media, *, sandbox=True, **kwargs):
        process = self.spawn(executable, arguments, media, sandbox=sandbox, **kwargs)
        try:
            output, error = process.communicate(timeout=20)
            return subprocess.CompletedProcess(arguments, process.returncode, output, error)
        finally:
            self.dispose(process)
            self.children.remove(process)

    def close(self):
        for descriptor in self.orphan_pidfds:
            try:
                signal.pidfd_send_signal(descriptor, signal.SIGKILL)
            except ProcessLookupError:
                pass
            finally:
                os.close(descriptor)
        self.orphan_pidfds.clear()
        for child in reversed(self.children):
            self.dispose(child)
        self.children.clear()


@pytest.fixture(scope="module")
def pilot(request, tmp_path_factory):
    compiler = shutil.which("cc")
    if compiler is None:
        pytest.skip("Linux pilot requires a C compiler in the disposable image")
    root = tmp_path_factory.mktemp("linux-native-sandbox")
    assert root.is_relative_to("/tmp/mda-test")
    holder = LinuxPilot(root / "media-probe-sandbox")
    request.addfinalizer(holder.close)
    compiled = processes.run_owned([sys.executable, str(ROOT / "linux/build_media_probe.py"),
                                    "--source", str(SOURCE), "--output", str(holder.helper)], timeout=60)
    assert compiled.returncode == 0, compiled.stderr
    compiled_probe = processes.run_owned([compiler, "-O2", "-Wall", "-Wextra", "-Werror", "-std=c11",
        "-pthread", str(ROOT / "tests/fixtures/linux_media_sandbox_probe.c"), "-o", str(holder.probe)], timeout=30)
    assert compiled_probe.returncode == 0, compiled_probe.stderr
    print("LINUX_MEDIA_PILOT_SOURCE=" + json.dumps({"sha256": hashlib.sha256(SOURCE.read_bytes()).hexdigest(),
          "kernel": os.uname().release, "uid": os.getuid(), "compiler": compiler, "source": str(SOURCE)}))
    return holder


@pytest.fixture(autouse=True)
def cleanup_native_case(pilot):
    # Module compilation is shared; each scenario must release its own leases
    # before the next scenario asserts the production owner's empty state.
    yield
    pilot.close()


@pytest.fixture
def media(tmp_path):
    selected = tmp_path / "selected.mp4"
    shutil.copyfile(ROOT / "tests/media/mda_room_sample.mp4", selected)
    return selected


def probe_arguments():
    return ["-v", "error", "-threads", "1", *flat_file_input_options(),
            "-show_entries", "format=duration:stream=codec_name,codec_type", "-of", "json", "/proc/self/fd/0"]


def test_real_system_ffprobe_reads_selected_regular_file_under_os_policy(pilot, media):
    located = shutil.which("ffprobe")
    assert located is not None, "real FFprobe is required for this pilot gate"
    binary = Path(located).resolve()
    control = pilot.run(binary, probe_arguments(), media, sandbox=False)
    assert control.returncode == 0 and json.loads(control.stdout)["streams"], control.stderr
    actual = pilot.run(binary, probe_arguments(), media)
    assert actual.returncode == 0, actual.stderr
    expected, observed = json.loads(control.stdout), json.loads(actual.stdout)
    assert observed["streams"] == expected["streams"]
    assert float(observed["format"]["duration"]) == float(expected["format"]["duration"]) > 0


def test_probe_policy_rejects_shipped_ffmpeg_threaded_copy_scheduler(pilot, media):
    """Probe remains threadless; codec thread switches do not disable its scheduler."""
    binary = (ROOT / "vendor-linux/ffmpeg/ffmpeg").resolve(strict=True)
    policy = processes.media_probe_policy(binary)
    arguments = ["-hide_banner", "-loglevel", "debug", "-nostdin", "-threads", "1",
                 "-filter_threads", "1", "-filter_complex_threads", "1", "-i", "/proc/self/fd/0",
                 "-map", "0:v:0", "-map", "0:a:0", "-c", "copy", "-threads", "1",
                 "-t", "1", "-f", "null", "pipe:1"]
    environment = {"LANG": "C", "LC_ALL": "C", "HOME": "/nonexistent", "TMPDIR": "/nonexistent"}
    control = pilot.run(binary, arguments, media, sandbox=False, env=environment)
    print("FFMPEG_COPY_ORDINARY=" + json.dumps({"returncode": control.returncode,
          "stderr": control.stderr.decode(errors="replace")}))
    assert control.returncode == 0, control.stderr
    actual = pilot.run(binary, arguments, media, sandbox=False, popen_factory=policy.popen_factory)
    print("FFMPEG_COPY_CURRENT_POLICY=" + json.dumps({"returncode": actual.returncode,
          "binary_sha256": hashlib.sha256(binary.read_bytes()).hexdigest(),
          "strace": shutil.which("strace"), "stderr": actual.stderr.decode(errors="replace")}))
    assert actual.returncode != 0
    assert b"pthread_create() failed: Operation not permitted" in actual.stderr


def native(pilot, media, mode, *arguments, sandbox=True, **kwargs):
    result = pilot.run(pilot.probe, [mode, *map(str, arguments)], media, sandbox=sandbox, **kwargs)
    assert result.returncode == 0, (result.returncode, result.stdout, result.stderr)
    return json.loads(result.stdout)


def remux_native(pilot, media, output, mode, *arguments, sandbox=True, limit=1024 * 1024):
    policy = processes.media_remux_policy(pilot.probe, output_limit=limit) if sandbox else None
    options = {"popen_factory": policy.popen_factory} if policy is not None else {}
    observed = pilot.run(pilot.probe, ["--stderr-report", mode, *map(str, arguments)], media,
                         sandbox=False, output=output, **options)
    assert observed.returncode == 0, (observed.returncode, observed.stderr)
    return json.loads(observed.stderr)


def test_remux_exact_output_reopen_is_writable_but_other_files_stay_private(pilot, media, tmp_path):
    output, foreign = tmp_path / "exact-output", tmp_path / "ungranted-sibling"
    original = b"owned-private-canary"
    foreign.write_bytes(original)
    assert remux_native(pilot, media, output, "output-reopen", sandbox=False)["result"] == 9
    assert remux_native(pilot, media, output, "output-reopen")["result"] == 9
    assert output.read_bytes() == b"OUTPUT_OK"
    for operation in ("read", "write"):
        assert remux_native(pilot, media, output, operation, foreign, sandbox=False)["result"] == 1
        foreign.write_bytes(original)
        assert remux_native(pilot, media, output, operation, foreign) == {
            "result": -1, "errno": errno.EACCES}
        assert foreign.read_bytes() == original
    before = media.read_bytes()
    assert remux_native(pilot, media, output, "inputwrite", sandbox=False)["result"] == 1
    media.write_bytes(before)
    assert remux_native(pilot, media, output, "inputwrite") == {"result": -1, "errno": errno.EACCES}
    assert media.read_bytes() == before


@pytest.mark.parametrize("operation", ["fork", "ipc", "ptrace", "signal-zero"])
def test_remux_threads_do_not_authorize_process_ipc_ptrace_or_signals(pilot, media, tmp_path, operation):
    output = tmp_path / "native-output"
    assert remux_native(pilot, media, output, operation, sandbox=False)["result"] >= 0
    assert remux_native(pilot, media, output, operation) == {"result": -1, "errno": errno.EPERM}


def test_remux_native_pthread_is_allowed_while_probe_stays_threadless(pilot, media, tmp_path):
    output = tmp_path / "native-output"
    assert remux_native(pilot, media, output, "thread", sandbox=False)["result"] == 0
    assert remux_native(pilot, media, output, "thread")["result"] == 0
    assert native(pilot, media, "thread") == {"result": -1, "errno": errno.EPERM}


def test_remux_network_denied_between_healthy_loopback_controls(pilot, media, tmp_path):
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        listener.settimeout(2)
        port = listener.getsockname()[1]
        output = tmp_path / "native-output"
        for sandbox in (False, True, False):
            observed = remux_native(pilot, media, output, "network", port, sandbox=sandbox)
            if sandbox:
                assert observed == {"result": -1, "errno": errno.EPERM}
                listener.settimeout(0.1)
                with pytest.raises(TimeoutError):
                    listener.accept()
                listener.settimeout(2)
            else:
                assert observed["result"] == 0
                with listener.accept()[0] as connection:
                    assert connection.recv(1) == b"X"


def test_remux_kernel_file_size_ceiling_with_native_healthy_control(pilot, media, tmp_path):
    output = tmp_path / "bounded-output"
    assert remux_native(pilot, media, output, "output-limit", sandbox=False)["result"] == 65536
    assert output.stat().st_size == 65536
    assert remux_native(pilot, media, output, "output-limit", limit=4096) == {
        "result": 4096, "errno": errno.EFBIG}
    assert output.stat().st_size == 4096


def test_remux_closes_preopened_ungranted_descriptor(pilot, media, tmp_path):
    foreign, output = tmp_path / "ungranted-preopen", tmp_path / "native-output"
    foreign.write_bytes(b"X")
    with foreign.open("rb") as stream:
        descriptor = stream.fileno()
        command = [str(os.getpid()), "--remux", "4096", str(pilot.probe), "--stderr-report", "fd", str(descriptor)]
        observed = pilot.run(pilot.helper, command, media, sandbox=False, output=output, pass_fds=(descriptor,))
        assert observed.returncode == 0, observed.stderr
        assert json.loads(observed.stderr) == {"result": -1, "errno": errno.EBADF}
        assert stream.read() == b"X"


@pytest.mark.parametrize("kind", ["pipe", "readonly", "writeonly", "same-inode"])
def test_remux_invalid_output_fails_before_native_oracle(pilot, media, tmp_path, kind):
    output = tmp_path / "bad-output"
    output.write_bytes(b"unchanged")
    policy = processes.media_remux_policy(pilot.probe, output_limit=4096)
    with media.open("rb") as selected, ExitStack() as handles:
        target = subprocess.PIPE if kind == "pipe" else handles.enter_context(
            (media if kind == "same-inode" else output).open("r+b" if kind == "same-inode" else
                                                          "rb" if kind == "readonly" else "ab"))
        if kind == "pipe":
            with pytest.raises(ValueError, match="preopened regular output"):
                processes.popen_owned([str(pilot.probe), "--stderr-report", "output-reopen"], stdin=selected,
                    stdout=target, stderr=subprocess.PIPE, popen_factory=policy.popen_factory)
        else:
            child = processes.popen_owned([str(pilot.probe), "--stderr-report", "output-reopen"], stdin=selected,
                stdout=target, stderr=subprocess.PIPE, popen_factory=policy.popen_factory)
            pilot.children.append(child)
            _, error = child.communicate(timeout=5)
            assert child.returncode == 126 and b"separate readwrite output" in error
    assert output.read_bytes() == b"unchanged"


def test_remux_regular_stderr_is_rejected_before_oracle(pilot, media, tmp_path):
    output, diagnostics = tmp_path / "output", tmp_path / "not-a-pipe"
    policy = processes.media_remux_policy(pilot.probe, output_limit=4096)
    with media.open("rb") as source, output.open("w+b") as target, diagnostics.open("w+b") as error:
        with pytest.raises(ValueError, match="captured pipes"):
            processes.popen_owned([str(pilot.probe), "--stderr-report", "output-reopen"], stdin=source,
                stdout=target, stderr=error, popen_factory=policy.popen_factory)
        # Also bypass the Python contract, so the C guard itself must refuse.
        child = processes.popen_owned([str(pilot.helper), str(os.getpid()), "--remux", "4096",
            str(pilot.probe), "--stderr-report", "output-reopen"], stdin=source, stdout=target, stderr=error)
        pilot.children.append(child)
        assert child.wait(timeout=5) == 126
    assert output.stat().st_size == 0 and b"captured diagnostic pipes" in diagnostics.read_bytes()


def test_remux_cancel_uses_existing_owner_and_releases_output(pilot, media, tmp_path):
    output = tmp_path / "cancel-output"
    policy = processes.media_remux_policy(pilot.probe, output_limit=4096)
    child = pilot.spawn(pilot.probe, ["--stderr-report", "hold"], media, sandbox=False,
                        output=output, popen_factory=policy.popen_factory)
    assert select.select([child.stderr], [], [], 5)[0]
    assert json.loads(child.stderr.readline(256))["ready"] == child.pid
    pilot.dispose(child)
    pilot.children.remove(child)
    assert child not in processes._OWNED and not Path(f"/proc/{child.pid}").exists()
    output.unlink()
    assert remux_native(pilot, media, output, "output-reopen")["result"] == 9


def test_real_shipped_ffmpeg_remux_faststart_full_decode_matches_source(pilot, media, tmp_path):
    binary = (ROOT / "vendor-linux/ffmpeg/ffmpeg").resolve(strict=True)
    output = tmp_path / "faststart-output.mp4"
    policy = processes.media_remux_policy(binary, output_limit=8 * 1024 * 1024)
    arguments = ["-v", "error", "-y", "-nostdin", "-filter_threads", "1", "-filter_complex_threads", "1",
                 *policy.input_arguments[:-1], "-i", policy.input_arguments[-1],
                 "-map", "0:v:0", "-map", "0:a:0", "-c", "copy", "-threads", "1",
                 "-movflags", "+faststart", *policy.output_arguments]
    control = pilot.run(binary, arguments, media, sandbox=False, output=tmp_path / "ordinary-output.mp4")
    assert control.returncode == 0, control.stderr
    actual = pilot.run(binary, arguments, media, sandbox=False, output=output, popen_factory=policy.popen_factory)
    print("LINUX_REMUX_NATIVE=" + json.dumps({"returncode": actual.returncode,
          "size": output.stat().st_size, "stderr": actual.stderr.decode(errors="replace")}))
    assert actual.returncode == 0, actual.stderr
    assert output.stat().st_size > 1024 * 1024
    data, offset, atoms = output.read_bytes(), 0, []
    while offset + 8 <= len(data):
        length = int.from_bytes(data[offset:offset + 4], "big")
        assert 8 <= length <= len(data) - offset
        atoms.append(data[offset + 4:offset + 8])
        offset += length
    assert offset == len(data) and atoms.index(b"moov") < atoms.index(b"mdat")
    checksums = []
    for path in (media, output):
        decoded = pilot.run(binary, ["-v", "error", "-nostdin", "-threads", "1", "-filter_threads", "1",
            "-filter_complex_threads", "1", "-i", str(path), "-map", "0:v:0", "-map", "0:a:0",
            "-threads", "1", "-f", "framemd5", "pipe:1"], media, sandbox=False)
        assert decoded.returncode == 0, decoded.stderr
        checksums.append((len(decoded.stdout), hashlib.sha256(decoded.stdout).hexdigest()))
    print("LINUX_REMUX_FULL_DECODE=" + json.dumps({"size": output.stat().st_size, "checksums": checksums}))
    assert checksums[0] == checksums[1] and checksums[0][0] > 100_000


def test_integrated_remux_service_faststart_progress_and_full_decode(pilot, media, tmp_path):
    from mediadl.media.converter import room_remux_arguments
    from mediadl.media.ffmpeg_service import FFmpegService

    binary = (ROOT / "vendor-linux/ffmpeg/ffmpeg").resolve(strict=True)
    output = tmp_path / "service-faststart.mp4"
    updates = []
    arguments = room_remux_arguments(media, output, audio_map="0:a:0", subtitle_map=None, copy_audio=True)
    result = FFmpegService(binary).run(arguments, duration=219.15, on_progress=lambda *value: updates.append(value),
        output_path=output, remux_source=media, maximum_output_bytes=8 * 1024 * 1024, timeout=20)
    assert result.success, result.stderr
    assert updates and any("Завершение" in stage for _, stage in updates)
    assert updates[-1] == (1.0, "Обработка")
    assert all(0 <= fraction <= 0.99 for fraction, _ in updates[:-1])
    checksums = []
    for path in (media, output):
        decoded = pilot.run(binary, ["-v", "error", "-nostdin", "-threads", "1", "-filter_threads", "1",
            "-filter_complex_threads", "1", "-i", str(path), "-map", "0:v:0", "-map", "0:a:0",
            "-threads", "1", "-f", "framemd5", "pipe:1"], media, sandbox=False)
        assert decoded.returncode == 0, decoded.stderr
        checksums.append((len(decoded.stdout), hashlib.sha256(decoded.stdout).hexdigest()))
    assert checksums[0] == checksums[1] and checksums[0][0] > 100_000
    print("LINUX_REMUX_SERVICE_DECODE=" + json.dumps({"size": output.stat().st_size,
          "checksums": checksums, "updates": updates}))
    assert not processes._OWNED


@pytest.mark.parametrize("kind", ["existing", "symlink", "source-hardlink"])
def test_integrated_remux_never_truncates_existing_output(pilot, media, tmp_path, kind, monkeypatch):
    from mediadl.downloader.exceptions import DownloadError
    from mediadl.media.converter import room_remux_arguments
    from mediadl.media.ffmpeg_service import FFmpegService

    output, foreign = tmp_path / "occupied-output", tmp_path / "owned-foreign"
    foreign.write_bytes(b"must-not-change")
    if kind == "existing":
        output.write_bytes(b"existing-output")
    elif kind == "symlink":
        output.symlink_to(foreign)
    else:
        output.hardlink_to(media)
    before = output.read_bytes(), foreign.read_bytes(), media.read_bytes()
    calls = []
    spawn = processes.popen_owned

    def recording(*args, **kwargs):
        calls.append(args)
        return spawn(*args, **kwargs)

    monkeypatch.setattr(processes, "popen_owned", recording)
    args = room_remux_arguments(media, output, audio_map="0:a:0", subtitle_map=None, copy_audio=True)
    with pytest.raises(DownloadError):
        FFmpegService((ROOT / "vendor-linux/ffmpeg/ffmpeg").resolve()).run(args,
            output_path=output, remux_source=media, maximum_output_bytes=8 * 1024 * 1024, timeout=10)
    assert not calls and before == (output.read_bytes(), foreign.read_bytes(), media.read_bytes())
    assert output.is_symlink() is (kind == "symlink")


def test_integrated_remux_unavailable_helper_never_retries_without_guard(pilot, media, tmp_path, monkeypatch):
    from mediadl.media.converter import room_remux_arguments
    from mediadl.media.ffmpeg_service import FFmpegService
    from mediadl.utils import linux_media_sandbox

    output = tmp_path / "must-not-be-created"
    monkeypatch.setattr(linux_media_sandbox, "_helper_path", lambda: tmp_path / "missing-helper")

    def forbidden(*args, **kwargs):
        raise AssertionError("a missing isolation helper reached process creation")

    monkeypatch.setattr(processes, "popen_owned", forbidden)
    result = FFmpegService((ROOT / "vendor-linux/ffmpeg/ffmpeg").resolve()).run(
        room_remux_arguments(media, output, audio_map="0:a:0", subtitle_map=None, copy_audio=True),
        output_path=output, remux_source=media, maximum_output_bytes=8 * 1024 * 1024, timeout=10)
    assert not result.success and not output.exists()


def test_integrated_remux_blocks_native_private_read_after_ordinary_control(pilot, media, tmp_path):
    from mediadl.media import ffmpeg_service
    from mediadl.media.converter import room_remux_arguments

    implementation = ffmpeg_service
    if REMUX_BASELINE is not None:
        spec = importlib.util.spec_from_file_location("mediadl.media._remux_service_baseline", REMUX_BASELINE)
        implementation = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = implementation
        spec.loader.exec_module(implementation)
    foreign = tmp_path / "ungranted-private-canary"
    foreign.write_bytes(b"owned-private-data")
    for protected in (False, True):
        output = tmp_path / ("protected-native-output" if protected else "ordinary-native-output")
        arguments = room_remux_arguments(media, output, audio_map="0:a:0", subtitle_map=None, copy_audio=True)
        arguments[-1:-1] = ["-metadata", f"mda_test_read={foreign}"]
        options = {"remux_source": media, "maximum_output_bytes": 1024 * 1024} if protected and REMUX_BASELINE is None else {}
        result = implementation.FFmpegService(pilot.probe).run(arguments, output_path=output, timeout=10, **options)
        assert result.success, result.stderr
        line = next(line for line in result.stderr.splitlines() if line.startswith("MDA_NATIVE_READ="))
        observed = json.loads(line.partition("=")[2])
        print("LINUX_REMUX_NATIVE_PRIVATE_READ=" + json.dumps({"protected": protected,
              "baseline": REMUX_BASELINE is not None, "observed": observed}))
        if protected:
            assert observed == {"result": -1, "errno": errno.EACCES}
        else:
            assert observed["result"] == 1
    assert foreign.read_bytes() == b"owned-private-data" and not processes._OWNED


@pytest.mark.parametrize("mode", ["bounded", "enospc", "empty"])
def test_integrated_remux_combined_native_stderr_progress_and_failure(pilot, media, tmp_path, mode):
    from mediadl.media.converter import room_remux_arguments
    from mediadl.media.ffmpeg_service import FFmpegService

    output = tmp_path / "native-emitter-output"
    arguments = room_remux_arguments(media, output, audio_map="0:a:0", subtitle_map=None, copy_audio=True)
    arguments[-1:-1] = ["-mda-test-emitter", mode]
    updates = []
    result = FFmpegService(pilot.probe).run(arguments, duration=1, on_progress=lambda *value: updates.append(value),
        output_path=output, remux_source=media, maximum_output_bytes=1024 * 1024, timeout=10)
    assert len(result.stderr) <= 4000 and not processes._OWNED
    if mode == "bounded":
        assert result.success and output.read_bytes() == b"owned"
        assert "owned diagnostic after truncated line" in result.stderr
        assert "future_diagnostic=KEEP_UNKNOWN" in result.stderr
        assert "stream_x_y_q=KEEP_INVALID_STREAM_KEY" in result.stderr
        assert "out_time_us_extra=KEEP_UNKNOWN_SUFFIX" in result.stderr
        assert sum("Завершение" in stage for _, stage in updates) == 1
        assert updates[-1] == (1.0, "Обработка")
        assert all(0 <= fraction <= 0.5 for fraction, _ in updates[:-1])
    elif mode == "enospc":
        assert not result.success and result.no_space and result.returncode == 1
        assert any("Завершение" in stage for _, stage in updates)
    else:
        assert not result.success and result.returncode == 0 and output.stat().st_size == 0
        assert result.stderr and not updates


def test_integrated_remux_cancel_during_real_progress_then_next_launch(pilot, media, tmp_path, monkeypatch):
    from mediadl.media.converter import room_remux_arguments
    from mediadl.media.ffmpeg_service import FFmpegService
    from mediadl.media.ffprobe_service import FFprobeService

    binary = (ROOT / "vendor-linux/ffmpeg/ffmpeg").resolve(strict=True)
    service, children, cancelled = FFmpegService(binary), [], []
    selector = processes.media_remux_policy

    def recording_selector(*args, **kwargs):
        policy = selector(*args, **kwargs)

        def spawn(*values, **options):
            process = policy.popen_factory(*values, **options)
            children.append(process)
            return process

        return replace(policy, popen_factory=spawn)

    def progress(_fraction, _stage):
        if not cancelled:
            assert children and children[0].poll() is None
            cancelled.append(children[0].pid)
            service.request_cancel()

    monkeypatch.setattr(processes, "media_remux_policy", recording_selector)
    output = tmp_path / "cancelled.mp4"
    result = service.run(["-re", *room_remux_arguments(media, output, audio_map="0:a:0", subtitle_map=None,
        copy_audio=True)], duration=219.15, on_progress=progress, output_path=output,
        remux_source=media, maximum_output_bytes=8 * 1024 * 1024, timeout=10)
    assert cancelled and result.cancelled and not result.success
    assert children[0].poll() is not None and children[0] not in processes._OWNED
    output.unlink()
    output = tmp_path / "next.mp4"
    arguments = room_remux_arguments(media, output, audio_map="0:a:0", subtitle_map=None, copy_audio=True)
    arguments[-1:-1] = ["-t", "1"]
    following = FFmpegService(binary).run(arguments, output_path=output, remux_source=media,
        maximum_output_bytes=8 * 1024 * 1024, timeout=10)
    assert following.success, following.stderr
    actual = FFprobeService(selected_probe("shipped"), flat_media=True).probe(output, timeout=10)
    assert actual is not None and actual.has_video and actual.has_audio and 0.8 <= actual.duration <= 1.2
    assert not processes._OWNED


def selected_probe(kind):
    if kind == "shipped":
        binary = ROOT / "vendor-linux/ffmpeg/ffprobe"
        assert binary.is_file(), "the shipped Linux FFprobe is required for this targeted gate"
        return binary.resolve()
    return Path(shutil.which("ffprobe")).resolve()


@pytest.mark.parametrize("binary_kind", ["system", "shipped"])
def test_real_ffprobe_seeks_trailing_moov_file(pilot, media, tmp_path, binary_kind):
    late = tmp_path / "late-moov.mp4"
    remux = processes.run_owned([shutil.which("ffmpeg"), "-v", "error", "-y", "-i", str(media),
        "-t", "3", "-c", "copy", str(late)], timeout=30)
    assert remux.returncode == 0, remux.stderr
    data, offset, atoms = late.read_bytes(), 0, []
    while offset + 8 <= len(data):
        length = int.from_bytes(data[offset:offset + 4], "big")
        assert length >= 8
        atoms.append(data[offset + 4:offset + 8])
        offset += length
    assert atoms.index(b"mdat") < atoms.index(b"moov")
    args = ["-v", "error", "-threads", "1", *flat_file_input_options(), "-read_intervals", "1%+0.2",
            "-show_entries", "packet=stream_index,pts_time,size", "-of", "json", "/proc/self/fd/0"]
    binary = selected_probe(binary_kind)
    policy = processes.media_probe_policy(binary)
    ordinary = pilot.run(binary, args, late, sandbox=False)
    candidate = pilot.run(binary, ["-v", "error", "-read_intervals", "1%+0.2", "-show_entries",
        "packet=stream_index,pts_time,size", "-of", "json",
        *flat_file_input_options(descriptor=policy.descriptor_protocol), *policy.input_arguments],
        late, sandbox=False, popen_factory=policy.popen_factory)
    assert ordinary.returncode == candidate.returncode == 0, (ordinary.stderr, candidate.stderr)
    assert json.loads(candidate.stdout) == json.loads(ordinary.stdout)
    assert json.loads(candidate.stdout)["packets"]


@pytest.mark.parametrize("operation", ["read", "write"])
def test_owned_foreign_file_content_is_denied(pilot, media, tmp_path, operation):
    foreign = tmp_path / "outside-selected-file"
    foreign.write_bytes(b"owned-canary")
    assert native(pilot, media, operation, foreign, sandbox=False)["result"] == 1
    foreign.write_bytes(b"owned-canary")
    observed = native(pilot, media, operation, foreign)
    assert observed == {"result": -1, "errno": errno.EACCES}
    assert foreign.read_bytes() == b"owned-canary"


def test_selected_input_inode_cannot_be_reopened_for_write(pilot, media):
    before = media.read_bytes()
    assert native(pilot, media, "inputwrite", sandbox=False)["result"] == 1
    media.write_bytes(before)
    assert native(pilot, media, "inputwrite") == {"result": -1, "errno": errno.EACCES}
    assert media.read_bytes() == before


def test_loopback_socket_denied_between_healthy_ordinary_controls(pilot, media):
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        listener.settimeout(2)
        port = listener.getsockname()[1]
        assert native(pilot, media, "network", port, sandbox=False)["result"] == 0
        with listener.accept()[0] as connection:
            assert connection.recv(1) == b"X"
        assert native(pilot, media, "network", port) == {"result": -1, "errno": errno.EPERM}
        listener.settimeout(0.1)
        with pytest.raises(TimeoutError):
            listener.accept()
        listener.settimeout(2)
        assert native(pilot, media, "network", port, sandbox=False)["result"] == 0
        with listener.accept()[0] as connection:
            assert connection.recv(1) == b"X"


def test_real_ffprobe_http_is_os_denied_without_protocol_argv_guards(pilot, media):
    hits = []

    class Handler(SimpleHTTPRequestHandler):
        def do_GET(self):
            hits.append(self.path)
            super().do_GET()

        def log_message(self, *_args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), partial(Handler, directory=str(media.parent)))
    server.daemon_threads = True
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    try:
        thread.start()
        args = ["-v", "error", "-threads", "1", "-show_entries", "format=duration", "-of", "json",
                f"http://127.0.0.1:{server.server_port}/{media.name}"]
        binary = Path(shutil.which("ffprobe")).resolve()
        before = pilot.run(binary, args, media, sandbox=False)
        assert before.returncode == 0 and json.loads(before.stdout)["format"]["duration"]
        assert len(hits) > 0
        hits.clear()
        actual = pilot.run(binary, args, media)
        assert actual.returncode != 0 and b"Operation not permitted" in actual.stderr
        assert not hits
        after = pilot.run(binary, args, media, sandbox=False)
        assert after.returncode == 0 and json.loads(after.stdout) == json.loads(before.stdout)
        assert hits
    finally:
        server.shutdown()
        thread.join(timeout=5)
        server.server_close()
        assert not thread.is_alive()


@pytest.mark.parametrize("operation", ["fork", "thread", "ipc", "ptrace"])
def test_process_thread_ipc_and_ptrace_denied_after_native_positive_control(pilot, media, operation):
    control = native(pilot, media, operation, sandbox=False)
    assert control["result"] >= 0, ("ordinary OS control failed", operation, control)
    assert native(pilot, media, operation) == {"result": -1, "errno": errno.EPERM}


def test_only_minimal_environment_reaches_codec(pilot, media):
    environment = dict(os.environ, MDA_NATIVE_CANARY="owned-test-only", HTTP_PROXY="http://127.0.0.1:9",
                       LD_LIBRARY_PATH=str(media.parent))
    control = native(pilot, media, "environment", sandbox=False, env=environment)
    assert control["secret"] == control["proxy"] == control["loader"] == 1
    actual = native(pilot, media, "environment", env=environment)
    assert actual == {"count": 5, "secret": 0, "proxy": 0, "loader": 0, "lang": 1, "home": 1, "owner": 1}


def test_explicitly_passed_preopened_foreign_fd_is_closed(pilot, media, tmp_path):
    foreign = tmp_path / "preopened-canary"
    foreign.write_bytes(b"X")
    with foreign.open("rb") as stream:
        descriptor = stream.fileno()
        # Exercise a preopened authority which Landlock itself cannot revoke.
        assert native(pilot, media, "fd", descriptor, sandbox=False,
                      pass_fds=(descriptor,))["result"] == 1
        stream.seek(0)
        assert native(pilot, media, "fd", descriptor, pass_fds=(descriptor,)) == {
            "result": -1, "errno": errno.EBADF}


def test_fcntl_signal_ownership_is_denied_after_positive_native_control(pilot, media):
    assert native(pilot, media, "fcntl-owner", sandbox=False)["result"] == 0
    assert native(pilot, media, "fcntl-owner") == {"result": -1, "errno": errno.EPERM}


def test_fcntl_readonly_descriptor_query_remains_available(pilot, media):
    control = native(pilot, media, "fcntl-query", sandbox=False)
    assert control["result"] >= 0
    assert native(pilot, media, "fcntl-query")["result"] == control["result"]


def test_hard_resource_limits_are_installed_and_enforced(pilot, media):
    assert native(pilot, media, "limits")["limits"] == [
        [512 * 1024 * 1024] * 2, [60] * 2, [32] * 2, [0] * 2, [0] * 2]
    assert native(pilot, media, "memory", sandbox=False)["result"] == 0
    assert native(pilot, media, "memory") == {"result": -1, "errno": errno.ENOMEM}
    assert native(pilot, media, "descriptors", sandbox=False)["result"] == 40
    assert native(pilot, media, "descriptors") == {"result": 29, "errno": errno.EMFILE}


def ready(process):
    assert select.select([process.stdout], [], [], 5)[0], "native child did not signal readiness"
    line = process.stdout.readline()
    assert line, process.stderr.read()
    return json.loads(line)


def test_existing_owner_cancel_reaps_real_restricted_process(pilot, media):
    child = pilot.spawn(pilot.probe, ["hold"], media)
    assert ready(child)["ready"] == child.pid
    status = Path(f"/proc/{child.pid}/status").read_text()
    for field in ["CapInh", "CapPrm", "CapEff", "CapAmb"]:
        assert int(next(line.split(":", 1)[1] for line in status.splitlines()
                        if line.startswith(field + ":")), 16) == 0
    assert "NoNewPrivs:\t1" in status and "Seccomp:\t2" in status
    processes.stop_tree(child)
    assert child.wait(timeout=5) < 0
    processes.release_owned(child)
    processes.release_owned(child)
    assert not Path(f"/proc/{child.pid}").exists()


@pytest.mark.parametrize("output_mode", ["probe", "remux"])
def test_abrupt_parent_exit_kills_sandbox_child_before_fixture_cleanup(pilot, media, tmp_path, output_mode):
    wrapper = tmp_path / "abrupt-parent.py"
    wrapper.write_text('''import contextlib, json, os, sys, subprocess
from mediadl.utils import processes
remux = sys.argv[5] != '-'
command = [sys.argv[2], *(['--stderr-report'] if remux else []), 'hold']
if sys.argv[1] != '-':
    command = [sys.argv[1], *([str(os.getpid())] if sys.argv[4] == '1' else []),
               *(['--remux', '4096'] if remux else []), *command]
with open(sys.argv[3], 'rb') as selected, contextlib.ExitStack() as handles:
    output = handles.enter_context(open(sys.argv[5], 'w+b')) if remux else subprocess.PIPE
    child = processes.popen_owned(command, stdin=selected, stdout=output, stderr=subprocess.PIPE,
                                  close_fds=True)
    ready = (child.stderr if remux else child.stdout).readline(256)
    if not ready:
        raise RuntimeError(child.stderr.read().decode())
    print(json.dumps({'pid': child.pid, 'native': json.loads(ready)}), flush=True)
    sys.stdin.buffer.read(1)
    os._exit(0)
''', encoding="utf-8")
    for sandbox in [False, True]:
        outer = processes.popen_owned([sys.executable, str(wrapper), str(pilot.helper) if sandbox else "-",
            str(pilot.probe), str(media), "1" if PARENT_PID else "0",
            str(tmp_path / "parent-death-output") if output_mode == "remux" else "-"], stdin=subprocess.PIPE,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, close_fds=True)
        pilot.children.append(outer)
        record = ready(outer)
        assert record["pid"] == record["native"]["ready"]
        descriptor = os.pidfd_open(record["pid"])
        pilot.orphan_pidfds.append(descriptor)
        outer.stdin.write(b"X")
        outer.stdin.flush()
        assert outer.wait(timeout=5) == 0
        observed_death = bool(select.select([descriptor], [], [], 3 if sandbox else 0.1)[0])
        assert observed_death is sandbox, ("parent death policy", sandbox, record)
        if not observed_death:
            signal.pidfd_send_signal(descriptor, signal.SIGKILL)
            assert select.select([descriptor], [], [], 5)[0]
        os.close(descriptor)
        pilot.orphan_pidfds.remove(descriptor)


@pytest.mark.parametrize("identity", ["0", "-1", "2147483648", "x", "1"])
def test_wrong_or_malformed_parent_identity_fails_before_codec(pilot, media, identity):
    # PID1 is valid only when it really is the launcher parent, not as a bypass.
    assert os.getpid() != 1
    result = pilot.run(pilot.helper, [identity, str(pilot.probe), "environment"], media, sandbox=False)
    assert result.returncode == 126 and not result.stdout
    assert b"parent identity" in result.stderr


def test_unavailable_landlock_api_fails_closed_before_codec(pilot, media):
    result = pilot.run(pilot.probe, ["deny-landlock", str(pilot.helper), str(os.getpid()),
        str(pilot.probe), "environment"], media, sandbox=False)
    assert result.returncode == 126 and not result.stdout
    assert b"Landlock ABI 3 (38)" in result.stderr


@pytest.mark.parametrize("kind", ["pipe", "writable"])
def test_non_readonly_regular_stdin_is_rejected_before_codec(pilot, media, kind):
    with media.open("r+b") as writable:
        child = processes.popen_owned([str(pilot.helper), str(os.getpid()), str(pilot.probe), "environment"],
            stdin=subprocess.PIPE if kind == "pipe" else writable,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, close_fds=True)
    pilot.children.append(child)
    output, error = child.communicate(b"" if kind == "pipe" else None, timeout=5)
    assert child.returncode == 126 and not output
    assert b"readonly input" in error


@pytest.mark.parametrize("binary_kind", ["system", "shipped"])
def test_integrated_service_reads_and_samples_through_installed_native_helper(pilot, media, binary_kind):
    from mediadl.media.ffprobe_service import FFprobeService
    from mediadl.utils import linux_media_sandbox

    helper = linux_media_sandbox._helper_path()
    assert helper == Path("/usr/local/libexec/mda-media-probe") and os.access(helper, os.X_OK)
    binary = selected_probe(binary_kind)
    policy = processes.media_probe_policy(binary)
    assert policy.input_arguments == ("-threads", "1", "/proc/self/fd/0")
    assert policy.descriptor_protocol is False
    service = FFprobeService(binary, flat_media=True)
    ordinary = FFprobeService(binary)
    actual, expected = service.probe(media, timeout=10), ordinary.probe(media, timeout=10)
    assert actual is not None and expected is not None
    assert actual.duration == expected.duration > 0 and actual.path == media
    assert [(item.kind, item.codec) for item in actual.streams] == [(item.kind, item.codec) for item in expected.streams]
    assert actual.has_video and actual.has_audio
    assert service.sample_bitrates(media, seconds=2, timeout=10) == ordinary.sample_bitrates(media, seconds=2, timeout=10)
    assert service.sample_bitrates(media, seconds=2, timeout=10)
    assert not processes._OWNED


def test_integrated_factory_scrubs_loader_environment_before_helper_main(pilot, media, tmp_path):
    from mediadl.utils import linux_media_sandbox

    # The constructor is a harmless owned marker: ordinarily it runs before main.
    source, library, marker = tmp_path / "preload.c", tmp_path / "preload.so", tmp_path / "loaded"
    source.write_text('''#include <fcntl.h>
#include <stdlib.h>
#include <unistd.h>
__attribute__((constructor)) static void canary(void) {
    const char *path = getenv("MDA_NATIVE_PRELOAD_MARKER");
    if (path) { int fd = open(path, O_WRONLY | O_CREAT | O_TRUNC, 0600);
        if (fd >= 0) { (void)write(fd, "owned", 5); close(fd); } }
}
''', encoding="utf-8")
    compiled = processes.run_owned([shutil.which("cc"), "-shared", "-fPIC", "-O2", "-Wall", "-Wextra", "-Werror",
                                   str(source), "-o", str(library)], timeout=30)
    assert compiled.returncode == 0, compiled.stderr
    environment = dict(os.environ, LD_PRELOAD=str(library), LD_AUDIT=str(library),
                       LD_LIBRARY_PATH=str(tmp_path), MDA_NATIVE_PRELOAD_MARKER=str(marker),
                       MDA_NATIVE_CANARY="owned-test", HTTP_PROXY="http://127.0.0.1:9")
    # Use the exact helper in an ordinary control, not merely another executable.
    helper = linux_media_sandbox._helper_path()
    control = pilot.run(helper, [str(os.getpid()), str(pilot.probe), "environment"], media,
                        sandbox=False, env=environment)
    assert control.returncode == 0 and marker.read_bytes() == b"owned", control.stderr
    marker.unlink()
    factory = linux_media_sandbox.popen_factory(pilot.probe.resolve())
    actual = native(pilot, media, "environment", sandbox=False, env=environment, popen_factory=factory)
    assert actual == {"count": 5, "secret": 0, "proxy": 0, "loader": 0, "lang": 1, "home": 1, "owner": 1}
    assert not marker.exists(), "the helper's own loader executed inherited code before C main"


@pytest.mark.parametrize("violation", ["shell", "executable", "preexec_fn", "pass_fds", "close_fds", "cwd", "stdout", "stderr", "binary"])
def test_integrated_factory_rejects_open_launch_contract(pilot, media, violation):
    from mediadl.utils import linux_media_sandbox

    factory = linux_media_sandbox.popen_factory(pilot.probe.resolve())
    with media.open("rb") as selected:
        options = {"stdin": selected, "stdout": subprocess.PIPE, "stderr": subprocess.PIPE,
                   "close_fds": True, "popen_factory": factory}
        invalid = {"shell": True, "executable": str(pilot.probe), "preexec_fn": lambda: None,
                   "pass_fds": (selected.fileno(),), "close_fds": False, "cwd": str(media.parent),
                   "stdout": subprocess.DEVNULL, "stderr": subprocess.DEVNULL}
        command = [str(pilot.probe), "environment"]
        if violation == "binary":
            command[0] = str(Path(sys.executable).resolve())
        else:
            options[violation] = invalid[violation]
        with pytest.raises(ValueError):
            # If a guard regresses, register any actual child before assertion failure.
            child = processes.popen_owned(command, **options)
            pilot.children.append(child)


def test_integrated_missing_helper_and_unowned_factory_fail_without_fallback(pilot, media, tmp_path, monkeypatch):
    from mediadl.media.ffprobe_service import FFprobeService
    from mediadl.utils import linux_media_sandbox

    binary = Path(shutil.which("ffprobe")).resolve()
    factory = linux_media_sandbox.popen_factory(binary)
    for invalid_environment in [None, {}]:
        with media.open("rb") as selected, pytest.raises(OSError, match="owned-process"):
            factory([str(binary), "-version"], stdin=selected, stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE, close_fds=True, env=invalid_environment)
    with monkeypatch.context() as boundary:
        boundary.setattr(linux_media_sandbox, "_helper_path", lambda: tmp_path / "missing-helper")
        assert FFprobeService(binary, flat_media=True).probe(media, timeout=10) is None
        assert FFprobeService(binary, flat_media=True).sample_bitrates(media, seconds=1, timeout=10) == {}
        assert not processes._OWNED
    assert FFprobeService(binary, flat_media=True).probe(media, timeout=10) is not None


def test_integrated_service_cancel_releases_old_selection_before_next_probe(pilot, media, tmp_path, monkeypatch):
    from mediadl.media.ffprobe_service import FFprobeService

    selector = processes.media_probe_policy
    stop, created = threading.Event(), []

    def recording_selector(binary):
        policy = selector(binary)

        def launch(*args, **kwargs):
            child = policy.popen_factory(*args, **kwargs)
            created.append(child)
            pilot.children.append(child)
            assert child.poll() is None
            stop.set()
            return child

        return replace(policy, popen_factory=launch)

    service = FFprobeService(Path(shutil.which("ffprobe")).resolve(), flat_media=True)
    with monkeypatch.context() as boundary:
        boundary.setattr(processes, "media_probe_policy", recording_selector)
        assert service.probe(media, timeout=10, stop=stop) is None
    assert len(created) == 1 and created[0].poll() is not None
    assert not Path(f"/proc/{created[0].pid}").exists()
    assert created[0].stdout.closed and created[0].stderr.closed and not processes._OWNED
    pilot.children.remove(created[0])  # the service already drained/reaped/closed its sole reader
    media.unlink()
    replacement = tmp_path / "replacement.mp4"
    shutil.copyfile(ROOT / "tests/media/mda_room_sample.mp4", replacement)
    result = service.probe(replacement, timeout=10)
    assert result is not None and result.path == replacement and result.duration > 0
    assert not processes._OWNED


def test_integrated_pyinstaller_places_helper_at_factory_frozen_path(pilot, media, tmp_path, monkeypatch):
    """Small actual onedir artifact; this does not claim a full AppImage build."""
    from mediadl.utils import linux_media_sandbox

    script = tmp_path / "native-policy-smoke.py"
    script.write_text('''import json, pathlib, subprocess, sys
from mediadl.utils import processes, linux_media_sandbox
from mediadl.media.input_policy import flat_file_input_options
binary = pathlib.Path(sys.argv[1]).resolve()
policy = processes.media_probe_policy(binary)
child = None
try:
    with open(sys.argv[2], 'rb') as selected:
        child = processes.popen_owned([str(binary), '-v', 'error', '-show_entries', 'format=duration',
            '-of', 'json', *flat_file_input_options(descriptor=policy.descriptor_protocol),
            *policy.input_arguments], popen_factory=policy.popen_factory, stdin=selected,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    output, error = processes.capture_bounded(child, stdout_limit=4096, stderr_limit=4096, timeout=10)
    assert child.returncode == 0, error
    print(json.dumps({'helper': str(linux_media_sandbox._helper_path()), 'frozen': sys.frozen,
                      'result': json.loads(output)}))
finally:
    if child is not None:
        processes.stop_tree(child)
        child.wait(timeout=5)
        processes.release_owned(child)
        child.stdout.close()
        child.stderr.close()
''', encoding="utf-8")
    built = processes.run_owned([sys.executable, "-m", "PyInstaller", "--noconfirm", "--clean", "--onedir",
        "--name", "NativePolicySmoke", "--distpath", str(tmp_path / "dist"), "--workpath", str(tmp_path / "work"),
        "--specpath", str(tmp_path), "--paths", str(ROOT / "src"), "--exclude-module", "PySide6",
        "--exclude-module", "shiboken6", "--log-level", "WARN", "--add-binary",
        f"{linux_media_sandbox._helper_path()}:.", str(script)], timeout=120)
    assert built.returncode == 0, built.stderr[-8000:]
    directory = tmp_path / "dist/NativePolicySmoke"
    helper = directory / "_internal/mda-media-probe"
    assert helper.is_file() and os.access(helper, os.X_OK)
    actual = pilot.run(directory / "NativePolicySmoke", [str(Path(shutil.which("ffprobe")).resolve()), str(media)],
                       media, sandbox=False)
    assert actual.returncode == 0, actual.stderr
    result = json.loads(actual.stdout)
    assert result["frozen"] is True and Path(result["helper"]) == helper
    assert float(result["result"]["format"]["duration"]) > 0
    # The actual product spec must select the same helper and destination.
    import ast
    spec = ast.parse((ROOT / "linux/build/mda_linux.spec").read_text(encoding="utf-8"))
    selection = [node for node in spec.body if
        (isinstance(node, ast.Assign) and any(isinstance(target, ast.Name) and target.id == "MEDIA_PROBE" for target in node.targets))
        or (isinstance(node, ast.If) and "MEDIA_PROBE" in ast.unparse(node.test))
        or (isinstance(node, ast.Expr) and isinstance(node.value, ast.Call) and any(
            isinstance(item, ast.Name) and item.id == "MEDIA_PROBE" for item in ast.walk(node)))]
    assert len(selection) == 3
    with monkeypatch.context() as boundary:
        boundary.setenv("MDA_MEDIA_PROBE", str(linux_media_sandbox._helper_path()))
        scope = {"Path": Path, "os": os, "binaries": []}
        exec(compile(ast.Module(body=selection, type_ignores=[]), "product-spec-selection", "exec"), scope)
        assert scope["binaries"] == [(str(linux_media_sandbox._helper_path()), ".")]
