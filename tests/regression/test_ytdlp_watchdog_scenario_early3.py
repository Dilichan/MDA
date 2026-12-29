"""Round 3 critic checks for the first-byte yt-dlp watchdog."""

from __future__ import annotations

import threading
from pathlib import Path

from mediadl.downloader import ytdlp_cli
from mediadl.downloader.exceptions import DownloadError, ErrorCode
from tests.unit.controlled_text import IteratedText


class _Pipe:
    def __init__(self, lines: list[str], gate: threading.Event | None = None) -> None:
        self._lines = lines
        self._gate = gate
        self._text = IteratedText(self)

    def readline(self, size=-1):
        return self._text.readline(size)

    def __iter__(self):
        yield from self._lines
        if self._gate is not None:
            self._gate.wait()


class _ZeroByteProcess:
    """A service which announces downloading but never supplies a byte."""

    def __init__(self) -> None:
        self.gate = threading.Event()
        self.stdout = _Pipe(
            [f"{ytdlp_cli.PROGRESS_MARK} downloading 0 NA NA 0 NA 0 0\n"],
            self.gate,
        )
        self.stderr = _Pipe([])
        self.returncode: int | None = None

    def terminate(self) -> None:
        self.returncode = -1
        self.gate.set()

    def wait(self, timeout=None) -> int:
        self.gate.wait(timeout)
        return self.returncode or 0

    def poll(self):
        return self.returncode


def test_zero_byte_progress_does_not_disarm_the_first_byte_deadline(monkeypatch):
    """A zero-byte status line is not evidence that the service is usable.

    yt-dlp can print an initial ``downloading`` report before its first network
    byte.  The watchdog currently treats any parsed line as real progress and
    switches itself off.  If a blocked service then stalls, the user is back to
    the endless loading state which the first-progress timeout was introduced
    to prevent.
    """
    process = _ZeroByteProcess()
    monkeypatch.setattr(ytdlp_cli, "binary", lambda: Path("yt-dlp.exe"))
    monkeypatch.setattr(ytdlp_cli.processes, "popen_owned", lambda *_args, **_kwargs: process)
    monkeypatch.setattr(
        ytdlp_cli.processes,
        "stop_tree",
        lambda child: child.terminate(),
    )

    done = threading.Event()
    result: dict[str, object] = {}

    def run() -> None:
        try:
            result["value"] = ytdlp_cli.run_download(
                ["https://example.invalid/blocked"],
                first_progress_timeout=0.1,
            )
        except Exception as error:
            result["error"] = error
        finally:
            done.set()

    worker = threading.Thread(target=run, daemon=True)
    worker.start()
    timed_out_by_itself = done.wait(0.8)
    if not timed_out_by_itself:
        # Test cleanup: never leave the fake process and its reader thread alive.
        process.terminate()
    worker.join(timeout=3)

    assert timed_out_by_itself, (
        "a zero-byte progress line disabled the watchdog and left yt-dlp hanging"
    )
    error = result.get("error")
    assert isinstance(error, DownloadError), result
    assert error.code is ErrorCode.TIMEOUT
