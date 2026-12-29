"""Round 1 critic checks for Windows co-watching local copies."""

from __future__ import annotations

import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from mediadl.downloader import ytdlp_cli
from mediadl.watch import local_copy
from tests.unit.native_tool_interception import redirect_native_tool


@pytest.fixture
def owned_children(monkeypatch):
    children = []
    yield children
    for child in children:
        if child.poll() is None:
            ytdlp_cli.processes.stop_tree(child)
        child.wait(timeout=3)
        ytdlp_cli.processes.release_owned(child)


def test_external_copy_times_out_only_before_its_first_progress(
    tmp_path, settings, monkeypatch, qapp, owned_children,
):
    """Key requirement: a silent yt-dlp must not leave the room waiting forever.

    An inaccessible video service can accept a process and produce neither a byte
    nor an error.  ``local_copy.py:696-717`` waits in ``run_download`` without a
    first-progress deadline.  The user therefore sees an endless preparation
    state and gets no hint that the service may require a VPN.  The deadline must
    end after the first real progress report: a legitimately slow movie download
    must then be allowed to run for as long as it needs.
    """
    application = qapp

    # The eventual implementation needs a deliberately short test seam.  Put it
    # at both sensible ownership boundaries so the check accepts one-place-only
    # implementations in either LocalCopy or the yt-dlp process adapter.
    monkeypatch.setattr(local_copy, "_FIRST_PROGRESS_TIMEOUT_SEC", 0.2, raising=False)
    monkeypatch.setattr(ytdlp_cli, "_FIRST_PROGRESS_TIMEOUT_SEC", 0.2, raising=False)
    monkeypatch.setattr(ytdlp_cli, "binary", lambda: Path(sys.executable))

    children: list[subprocess.Popen[str]] = owned_children

    def translate(command):
        if "--newline" not in command:
            return None
        url = str(command[-1])
        if url.endswith("/with-progress"):
            program = (
                "import time; "
                f"print({(ytdlp_cli.PROGRESS_MARK + ' downloading 1 100 NA 1 99 0 0')!r}, flush=True); "
                "time.sleep(0.7)"
            )
        else:
            program = "import time; time.sleep(60)"
        return [sys.executable, "-u", "-c", program]

    # Translate argv before the current atomic factory as well as legacy
    # Popen; actual native ownership, pipes and execution remain unchanged.
    redirect_native_tool(monkeypatch, ytdlp_cli.processes, translate,
        lambda _command, child: children.append(child))

    silent_signals = local_copy._FetchSignals()
    complaints: list[str] = []
    silent_signals.failed.connect(complaints.append)
    silent_task = local_copy._FetchTask(
        "https://example.invalid/stuck-before-first-byte",
        tmp_path / "silent-copy",
        settings,
        None,
        silent_signals,
        threading.Event(),
    )
    silent_done = threading.Event()

    def fetch_silent() -> None:
        try:
            silent_task._attempt("best", 1, 1)
        finally:
            silent_done.set()

    silent_thread = threading.Thread(target=fetch_silent, daemon=True)
    silent_thread.start()
    deadline = time.monotonic() + 1.5
    while not children and time.monotonic() < deadline:
        time.sleep(0.01)
    assert children, "test yt-dlp process did not start"

    stopped_without_user_help = silent_done.wait(1.2)
    if not stopped_without_user_help:
        # Test cleanup only: the current defect otherwise leaves this real local
        # child and its worker thread alive for a minute.
        ytdlp_cli.processes.stop_tree(children[0])
    silent_thread.join(timeout=5)

    # ``failed`` crosses from the worker into the UI thread.  Joining the worker
    # only guarantees that it emitted the signal; Qt still has to deliver the
    # queued call before the message can be asserted below.
    delivery_deadline = time.monotonic() + 1.0
    while not complaints and time.monotonic() < delivery_deadline:
        application.processEvents()
        time.sleep(0.01)

    # A progress line disarms the startup watchdog.  This process intentionally
    # takes over three startup deadlines after reporting its first byte.
    slow_target = tmp_path / "slow-copy"
    slow_file = slow_target / "movie.mp4"
    slow_signals = local_copy._FetchSignals()
    ready: list[str] = []
    slow_signals.ready.connect(lambda path, _title: ready.append(path))
    slow_task = local_copy._FetchTask(
        "https://example.invalid/with-progress",
        slow_target,
        settings,
        None,
        slow_signals,
        threading.Event(),
    )

    def finished_file():
        slow_file.write_bytes(b"complete video")
        return slow_file, "Movie"

    monkeypatch.setattr(slow_task, "_finished_file", finished_file)
    slow_succeeded = slow_task._attempt("best", 1, 1)

    assert complaints, "the watchdog stopped preparation without explaining it"
    assert stopped_without_user_help, (
        "yt-dlp produced no first byte or progress, but LocalCopy left it "
        "running instead of applying a finite startup watchdog"
    )
    explanation = complaints[-1].lower()
    assert "сервис" in explanation and "vpn" in explanation, complaints[-1]
    assert slow_succeeded and ready == [str(slow_file)], (
        "the first-progress watchdog remained armed during an ordinary long download"
    )
