"""run_download не виснет на молчащем yt-dlp и вычитывает stderr.

Пока главный поток ждал строку stdout, канал stderr никто не читал: при
подробном журнале yt-dlp заполняла трубу, упиралась в неё и замирала —
вместе с задачей. «Отмена» ничего не меняла: она проверялась только на
приходе очередной строки, а строк больше не было.
"""

from __future__ import annotations

import threading
from pathlib import Path

from mediadl.downloader import ytdlp_cli
from tests.unit.controlled_text import IteratedText


class Pipe:
    """Труба процесса: отдаёт строки, а потом ждёт, как настоящая без данных."""

    def __init__(self, lines, gate: threading.Event | None = None) -> None:
        self._lines = list(lines)
        self._gate = gate
        self.consumed = False
        self._text = IteratedText(self)

    def readline(self, size=-1):
        return self._text.readline(size)

    def __iter__(self):
        self.consumed = True
        yield from self._lines
        if self._gate is not None:
            self._gate.wait()


class SilentProcess:
    """yt-dlp, у которой замерла сеть: stdout молчит, пока процесс не снимут."""

    def __init__(self) -> None:
        self.gate = threading.Event()
        self.stdout = Pipe(["@@progress@@ downloading 1 10 10 1 1 0 0\n"], self.gate)
        self.stderr = Pipe(["WARNING: строка\n"] * 3)
        self.returncode: int | None = None
        self.terminated = False

    def terminate(self) -> None:
        self.terminated = True
        self.returncode = -1
        self.gate.set()

    def wait(self, timeout=None) -> int:
        self.gate.set()
        if self.returncode is None:
            self.returncode = 0
        return self.returncode

    def poll(self):
        return self.returncode


def start(monkeypatch, process: SilentProcess, cancel: threading.Event):
    monkeypatch.setattr(ytdlp_cli, "binary", lambda: Path("yt-dlp.exe"))
    monkeypatch.setattr(ytdlp_cli, "CANCEL_POLL_SECONDS", 0.05, raising=False)
    monkeypatch.setattr(ytdlp_cli.processes, "popen_owned", lambda *_a, **_k: process)
    # Снятие дерева зовёт taskkill по номеру процесса: у подделки номера нет,
    # а выдуманный снял бы чужой процесс. Дерево проверяется на настоящем
    # yt-dlp (`test_critic1_downloads.TestCancelStopsYtdlp`).
    monkeypatch.setattr(ytdlp_cli.processes, "stop_tree", lambda child: child.terminate())
    done = threading.Event()
    box: dict = {}

    def go() -> None:
        box["result"] = ytdlp_cli.run_download(["-f", "best", "https://x"], cancelled=cancel.is_set)
        done.set()

    threading.Thread(target=go, daemon=True).start()
    return done, box


def test_cancel_is_honoured_while_stdout_is_silent(monkeypatch):
    """Ключевое требование: «Отмена» действует, даже если строк больше нет."""
    process, cancel = SilentProcess(), threading.Event()
    done, box = start(monkeypatch, process, cancel)
    assert not done.wait(0.3), "закончилось, хотя никто не отменял"

    cancel.set()

    assert done.wait(3.0), "отмена не дошла: run_download ждёт строку stdout"
    assert process.terminated
    assert box["result"].returncode == -1


def test_stderr_is_read_while_stdout_is_still_open(monkeypatch):
    """stderr читается параллельно, а не после процесса, — иначе труба полна."""
    process, cancel = SilentProcess(), threading.Event()
    done, box = start(monkeypatch, process, cancel)
    threading.Event().wait(0.3)
    read_early = process.stderr.consumed

    cancel.set()
    done.wait(3.0)

    assert read_early, "stderr никто не читал, пока stdout молчал"
    assert box["result"].stderr.count("WARNING") == 3
