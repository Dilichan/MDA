"""Real tool pipes must be bounded before a physical line is allocated."""
from __future__ import annotations

import importlib.util
import io
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from mediadl.downloader import ytdlp_cli
from mediadl.media import ffmpeg_service
from mediadl.utils import processes

BASELINE = None
PAYLOAD_CHARS = 2 * 1024 * 1024


class ObservedText:
    """Transparent real TextIO contract, including old iteration/readline()."""
    def __init__(self, stream):
        self.stream = stream
        self.calls = []

    def readline(self, size=-1):
        value = self.stream.readline(size)
        self.calls.append((size, len(value)))
        return value

    def read(self, size=-1):
        value = self.stream.read(size)
        self.calls.append((size, len(value)))
        return value

    def __iter__(self):
        return self

    def __next__(self):
        value = self.readline()
        if not value:
            raise StopIteration
        return value

    def __getattr__(self, name):
        return getattr(self.stream, name)


def load_owner(path, name):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def owners():
    if BASELINE is None:
        return SimpleNamespace(ffmpeg=ffmpeg_service, ytdlp=ytdlp_cli)
    return SimpleNamespace(
        ffmpeg=load_owner(BASELINE / "ffmpeg_service.py", "mediadl.media._bounded_line_baseline"),
        ytdlp=load_owner(BASELINE / "ytdlp_cli.py", "mediadl.downloader._bounded_line_baseline"),
    )


@pytest.fixture
def launch(request, monkeypatch, owners):
    children, workers, services = [], [], []
    cancellation = threading.Event()
    original_spawn = processes.popen_owned
    state = SimpleNamespace(children=children, workers=workers, cancellation=cancellation,
                            services=services, code="")

    def cleanup():
        cancellation.set()
        for service in services:
            service.request_cancel()
        for child in children:
            processes.stop_tree(child)
        for worker in workers:
            worker.join(timeout=5)
            assert not worker.is_alive(), "tool reader worker survived cleanup"
        for child in children:
            child.wait(timeout=5)
            processes.release_owned(child)
            for stream in (child.stdin, child.stdout, child.stderr):
                if stream is not None:
                    stream.close()
            if sys.platform == "win32":
                child._handle.Close()
            assert child not in processes._OWNED
    request.addfinalizer(cleanup)

    def controlled_spawn(_arguments, **options):
        child = original_spawn([sys.executable, "-u", "-c", state.code], **options)
        children.append(child)
        child.stdout, child.stderr = ObservedText(child.stdout), ObservedText(child.stderr)
        return child

    monkeypatch.setattr(processes, "popen_owned", controlled_spawn)
    monkeypatch.setattr(owners.ytdlp, "binary", lambda: Path(sys.executable))
    monkeypatch.setattr(owners.ytdlp, "CANCEL_POLL_SECONDS", 0.02)

    def run(owner, *, progress=None, stages=None):
        if owner == "ffmpeg":
            service = owners.ffmpeg.FFmpegService(Path(sys.executable))
            services.append(service)
            return service.run([], duration=100, stage="normal", on_progress=progress, timeout=10)
        return owners.ytdlp.run_download(["https://owned.invalid/unused"], on_progress=progress,
            on_stage=stages, cancelled=cancellation.is_set, first_progress_timeout=0)
    state.run = run
    return state


def assert_bounded(stream, limit):
    assert stream.calls, "real TextIO was never read"
    assert all(0 < requested <= min(limit, 64 * 1024) for requested, _ in stream.calls), stream.calls[:3]
    assert max(returned for _, returned in stream.calls) <= min(limit, 64 * 1024)


@pytest.mark.parametrize("owner", ["ffmpeg", "ytdlp"])
@pytest.mark.parametrize("channel", ["stdout", "stderr"])
def test_real_child_unterminated_line_uses_bounded_actual_text_reads(owners, launch, owner, channel):
    launch.code = f"import sys; sys.{channel}.write('x'*{PAYLOAD_CHARS}+'owned-tail'); sys.{channel}.flush()"
    result = launch.run(owner)
    assert result.returncode == 0
    child = launch.children[0]
    limit = 16000 if owner == "ffmpeg" and channel == "stderr" else 4096
    observed = getattr(child, channel)
    assert_bounded(observed, limit)
    if channel == "stderr":
        assert "owned-tail" in result.stderr
        assert len(result.stderr) <= (4000 if owner == "ffmpeg" else 4096)
    elif owner == "ytdlp":
        assert result.stdout.endswith("owned-tail") and len(result.stdout) <= 4096
    assert child.poll() is not None and child not in processes._OWNED


@pytest.mark.parametrize("owner,record", [
    ("ffmpeg", "out_time_us=90000000"),
    ("ytdlp", "@@progress@@ downloading 9 10 10 1 1 0 0"),
    ("ytdlp", "@@stage@@ FORGED started"),
])
def test_truncated_physical_line_tail_never_becomes_a_protocol_record(launch, owner, record):
    suffix = record + " " * (4095 - len(record)) + "\n"
    normal = "out_time_us=1000000\n" if owner == "ffmpeg" else "@@progress@@ downloading 1 10 10 1 1 0 0\n"
    following = "out_time_us=2000000\n" if owner == "ffmpeg" else "@@stage@@ Genuine started\n"
    launch.code = ("import sys,time; "
        f"sys.stdout.write({normal!r}); sys.stdout.flush(); time.sleep(.2); "
        f"sys.stdout.write('X'*{PAYLOAD_CHARS}+{suffix!r}); sys.stdout.flush(); time.sleep(.2); "
        f"sys.stdout.write({following!r}); sys.stdout.flush()")
    progress, stages = [], []
    result = launch.run(owner, progress=(lambda *values: progress.append(values)), stages=stages.append)
    assert result.returncode == 0
    if owner == "ffmpeg":
        assert any(0 < values[0] < .1 for values in progress)
        assert not any(.5 < values[0] < 1 for values in progress), progress
        assert progress[-1] == (1.0, "normal")
    else:
        assert [values[0].downloaded for values in progress] == [1]
        assert stages == ["Genuine"]


@pytest.mark.parametrize("owner", ["ffmpeg", "ytdlp"])
def test_real_no_newline_child_on_both_channels_cancels_and_reaps(launch, owner, tmp_path):
    marker = tmp_path / "written"
    launch.code = ("import pathlib,sys,time; "
        f"sys.stdout.write('x'*{PAYLOAD_CHARS}); sys.stdout.flush(); "
        f"sys.stderr.write('y'*{PAYLOAD_CHARS}); sys.stderr.flush(); "
        f"pathlib.Path({str(marker)!r}).write_text('ready'); time.sleep(60)")
    answers, errors = [], []

    def run():
        try:
            answers.append(launch.run(owner))
        except BaseException as error:
            errors.append(error)
    worker = threading.Thread(target=run, name="owned-tool-line-test", daemon=True)
    launch.workers.append(worker)
    worker.start()
    deadline = time.monotonic() + 5
    while not marker.exists() and time.monotonic() < deadline:
        assert worker.is_alive(), errors
        time.sleep(.01)
    assert marker.exists(), "both genuine pipes were not drained while the line was incomplete"
    assert worker.is_alive()
    child = launch.children[0]
    # Observation is the actual request before allocation, not a post-hoc slice.
    launch.cancellation.set()
    if owner == "ffmpeg":
        launch.services[0].request_cancel()
    worker.join(timeout=5)
    assert not worker.is_alive() and not errors, errors
    assert len(answers) == 1 and child.poll() is not None and child not in processes._OWNED
    assert_bounded(child.stdout, 4096)
    assert_bounded(child.stderr, 16000 if owner == "ffmpeg" else 4096)
    if owner == "ffmpeg":
        assert answers[0].cancelled
    else:
        assert answers[0].returncode != 0


def test_real_ffmpeg_diagnostic_tail_preserves_enospc_classification(launch):
    launch.code = ("import sys; sys.stderr.write('x'*2097152+'No space left on device'); "
                   "sys.stderr.flush(); sys.exit(1)")
    result = launch.run("ffmpeg")
    assert not result.success and result.no_space
    assert "No space left on device" in result.stderr and len(result.stderr) <= 4100
    assert_bounded(launch.children[0].stderr, 16000)


@pytest.mark.parametrize("owner,value", [
    ("ffmpeg", "9" * 3000), ("ffmpeg", "9223372036854775808"),
    ("ytdlp", "inf"), ("ytdlp", "nan"), ("ytdlp", "1e100"),
], ids=["ffmpeg-huge-int", "ffmpeg-qint64-overflow", "ytdlp-inf", "ytdlp-nan", "ytdlp-qint64-overflow"])
def test_complete_invalid_numeric_progress_cannot_abort_owner_and_next_launch(launch, owner, value):
    invalid = f"out_time_us={value}\n" if owner == "ffmpeg" else f"@@progress@@ downloading {value} 10 10 1 1 0 0\n"
    normal = "out_time_us=1000000\n" if owner == "ffmpeg" else "@@progress@@ downloading 1 10 10 1 1 0 0\n"
    launch.code = f"import sys,time; sys.stdout.write({invalid!r}); sys.stdout.flush(); time.sleep(.2); sys.stdout.write({normal!r})"
    updates = []
    result = launch.run(owner, progress=lambda *values: updates.append(values))
    assert result.returncode == 0
    if owner == "ffmpeg":
        assert not any(.5 < values[0] < 1 for values in updates), updates
        assert any(0 < values[0] < .1 for values in updates)
    else:
        assert [values[0].downloaded for values in updates][-1] == 1
        assert all(0 <= values[0].downloaded <= 1 for values in updates)
    child = launch.children[-1]
    assert child.poll() is not None and child not in processes._OWNED
    launch.code = f"import sys; sys.stdout.write({normal!r})"
    assert launch.run(owner).returncode == 0
    assert not processes._OWNED


@pytest.mark.parametrize("text,limit,expected", [
    ("", 4, []), ("abc\nxy", 4, [("abc\n", False), ("xy", False)]),
    ("abcd\nxy\n", 4, [("bcd\n", True), ("xy\n", False)]),
    ("🙂" * 15 + "end", 4, [("🙂end", True)]),
    ("ab\r\ncd\n", 4, [("ab\r\n", False), ("cd\n", False)]),
])
def test_reader_physical_line_boundaries_and_truthful_tail(text, limit, expected):
    stream = ObservedText(io.StringIO(text))
    assert list(processes.iter_bounded_lines(stream, max_chars=limit)) == expected
    assert_bounded(stream, limit)


@pytest.mark.parametrize("limit", [0, -1, True, 1.5])
def test_invalid_line_limit_is_rejected_before_reading(limit):
    stream = ObservedText(io.StringIO("owned"))
    with pytest.raises(ValueError):
        list(processes.iter_bounded_lines(stream, max_chars=limit))
    assert not stream.calls
