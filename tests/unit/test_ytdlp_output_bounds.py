"""A verbose yt-dlp child must not retain its entire output during a download."""

from __future__ import annotations

import threading
import time
import tracemalloc
from pathlib import Path

from mediadl.downloader import ytdlp_cli
from tests.unit.controlled_text import IteratedText


class _Process:
    def __init__(self, stdout, stderr, *, returncode: int = 0) -> None:
        self.stdout = IteratedText(stdout)
        self.stderr = IteratedText(stderr)
        self.returncode = returncode

    def wait(self, timeout=None) -> int:
        return self.returncode

    def poll(self) -> int:
        return self.returncode


def _install(monkeypatch, process: _Process) -> None:
    monkeypatch.setattr(ytdlp_cli, "binary", lambda: Path("yt-dlp.exe"))
    monkeypatch.setattr(ytdlp_cli.processes, "popen_owned", lambda *_a, **_k: process)


def _progress() -> str:
    return f"{ytdlp_cli.PROGRESS_MARK} downloading 1 10 10 1 1 0 0\n"


def test_verbose_child_keeps_recent_bounded_lines_and_progress(monkeypatch, tmp_path):
    def stdout():
        yield "old stdout\n"
        yield _progress()
        for number in range(650):
            yield "x" * 5000 + f" stdout-{number:04d}\n"
        (tmp_path / ytdlp_cli.REPORT_FILE).write_text(
            f"{media}\nCompleted title\n", encoding="utf-8"
        )
        yield f"{ytdlp_cli.STAGE_MARK} FFmpegMerger started\n"

    def stderr():
        yield "old stderr\n"
        for number in range(650):
            yield "y" * 5000 + f" stderr-{number:04d}\n"

    process = _Process(stdout(), stderr())
    _install(monkeypatch, process)
    progress = []
    stages = []
    media = tmp_path / "completed.mp4"
    media.write_bytes(b"video")
    ytdlp_cli.fresh_report(tmp_path)

    done = ytdlp_cli.run_download(
        ["https://example.test/video"], on_progress=progress.append, on_stage=stages.append
    )

    assert done.returncode == 0
    assert [step.downloaded for step in progress] == [1]
    assert stages == ["FFmpegMerger"]
    assert "old stdout" not in done.stdout
    assert "old stderr" not in done.stderr
    assert "stdout-0649" in done.stdout
    assert "stderr-0649" in done.stderr
    assert len(done.stdout.splitlines()) <= 400
    assert len(done.stderr.splitlines()) <= 400
    assert all(len(line) <= 4096 for line in done.stdout.splitlines())
    assert all(len(line) <= 4096 for line in done.stderr.splitlines())
    assert str(media) not in done.stdout
    assert ytdlp_cli.reported_file(tmp_path) == (media, "Completed title")


def test_evicted_error_remains_the_explanation(monkeypatch):
    cause = "ERROR: Video unavailable after authorization failed"

    def stderr():
        yield "ERROR: earlier failure\n"
        yield cause + "\n"
        for number in range(650):
            yield f"later diagnostic {number}\n"

    process = _Process(iter([_progress()]), stderr(), returncode=1)
    _install(monkeypatch, process)

    done = ytdlp_cli.run_download(["https://example.test/video"])

    assert done.returncode == 1
    assert len(done.stderr.splitlines()) <= 401  # tail plus a preserved refusal
    assert "later diagnostic 649" in done.stderr
    assert ytdlp_cli.explain(done) == cause


class _RunningProcess(_Process):
    def __init__(self, stdout, stderr) -> None:
        super().__init__(stdout, stderr)
        self.gate = threading.Event()
        self.returncode = None

    def terminate(self) -> None:
        self.returncode = -1
        self.gate.set()

    def wait(self, timeout=None) -> int:
        self.gate.wait(timeout)
        return self.returncode or 0


def test_long_running_child_has_bounded_live_memory_and_can_be_cancelled(monkeypatch):
    stdout_ready = threading.Event()
    stderr_ready = threading.Event()
    cancelled = threading.Event()

    def stdout():
        yield _progress()
        for number in range(1200):
            yield f"stdout-{number:04d} " + "x" * 4000 + "\n"
        stdout_ready.set()
        process.gate.wait()

    def stderr():
        for number in range(1200):
            yield f"diagnostic-{number:04d}\n"
        stderr_ready.set()
        process.gate.wait()

    process = _RunningProcess(stdout(), stderr())
    _install(monkeypatch, process)
    monkeypatch.setattr(ytdlp_cli.processes, "stop_tree", lambda child: child.terminate())
    monkeypatch.setattr(ytdlp_cli, "CANCEL_POLL_SECONDS", 0.02)
    result = {}
    finished = threading.Event()

    def run() -> None:
        try:
            result["done"] = ytdlp_cli.run_download(
                ["https://example.test/long"], cancelled=cancelled.is_set
            )
        except Exception as error:
            result["error"] = error
        finally:
            finished.set()

    was_tracing = tracemalloc.is_tracing()
    if not was_tracing:
        tracemalloc.start()
    before = tracemalloc.get_traced_memory()[0]
    worker = threading.Thread(target=run, daemon=True)
    worker.start()
    finished_on_cancel = False
    try:
        assert stdout_ready.wait(5), "stdout did not reach the long-running state"
        assert stderr_ready.wait(5), "stderr did not reach the long-running state"
        assert not finished.is_set(), "the child should still be downloading"
        retained = tracemalloc.get_traced_memory()[0] - before
        assert retained < 3_000_000, f"verbose child retained {retained} bytes while running"
    finally:
        cancelled.set()
        finished_on_cancel = finished.wait(3)
        if not finished_on_cancel:
            process.terminate()
        worker.join(timeout=5)
        if not was_tracing:
            tracemalloc.stop()

    assert finished_on_cancel, "cancellation did not stop the long-running child"
    assert finished.is_set(), "cancel left the download worker running"
    assert "error" not in result, result
    assert result["done"].returncode == -1
    assert "stdout-1199" in result["done"].stdout
    assert len(result["done"].stdout.splitlines()) <= 400


def test_stderr_is_logged_as_it_arrives_without_secrets(monkeypatch, caplog):
    stderr_written = threading.Event()
    secret = "private-value-123"

    def stdout():
        yield _progress()
        process.gate.wait()

    def stderr():
        yield f"WARNING: https://example.test/private?token={secret}\n"
        stderr_written.set()
        process.gate.wait()

    process = _RunningProcess(stdout(), stderr())
    _install(monkeypatch, process)
    result = {}
    worker = threading.Thread(
        target=lambda: result.setdefault(
            "done", ytdlp_cli.run_download(["https://example.test/video"], task_id="bounded-output")
        ),
        daemon=True,
    )
    with caplog.at_level("DEBUG", logger=ytdlp_cli.__name__):
        worker.start()
        try:
            assert stderr_written.wait(3)
            deadline = time.monotonic() + 1
            while time.monotonic() < deadline and not any(
                "WARNING:" in record.getMessage() for record in caplog.records
            ):
                threading.Event().wait(0.01)
            assert worker.is_alive(), "the child ended before live stderr was checked"
            live_warnings = [
                record for record in caplog.records if "WARNING:" in record.getMessage()
            ]
            assert len(live_warnings) == 1, "stderr was not logged while yt-dlp was running"
            assert live_warnings[0].task == "bounded-output"
            assert live_warnings[0].stage == "ytdlp"
            assert secret not in live_warnings[0].getMessage()
        finally:
            process.terminate()
            worker.join(timeout=5)

    assert not worker.is_alive()
    assert secret not in caplog.text
    assert len([record for record in caplog.records if "WARNING:" in record.getMessage()]) == 1
