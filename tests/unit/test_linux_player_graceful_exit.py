"""Player-host exit paths must end the XWayland Qt event loop directly."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

from PySide6.QtCore import QTimer

from mediadl.utils import processes
from mediadl.watch import player_host
from mediadl.watch import player_ipc as ipc
from mediadl.watch.player import MpvError
from tests.unit.player_fakes import close_application_end, detached_host

SRC = Path(__file__).resolve().parents[2] / "src"


def _exit_probe(monkeypatch):
    events: list[tuple[str, int | None]] = []

    class Application:
        @staticmethod
        def instance():
            return None

        @staticmethod
        def exit(code: int = 0):
            events.append(("exit", code))

        @staticmethod
        def quit():
            events.append(("quit", None))

    monkeypatch.setattr(player_host, "QCoreApplication", Application)
    return events


def test_quit_command_exits_the_event_loop_before_parent_waits(monkeypatch):
    events = _exit_probe(monkeypatch)
    host = SimpleNamespace(_applied=0, _player=object())

    player_host.PlayerHost._handle(host, {"t": ipc.QUIT, ipc.COMMAND_NUMBER: 9})

    assert host._applied == 9
    assert events == [("exit", 0)]


def test_unreachable_parent_exits_the_event_loop(monkeypatch, qtbot):
    """Former TCP connect timeout: the private channel is connected before the
    host exists, so an unreachable parent is its closed application end."""
    events = _exit_probe(monkeypatch)
    host = detached_host("test-token", player_host.PlayerHost)

    close_application_end(host)

    qtbot.waitUntil(lambda: bool(events), timeout=3000)
    assert events == [("exit", 0)]


def test_missing_channel_refuses_start_before_any_qt_application(tmp_path):
    """No channel on stdin (null device, a regular file) or the former port
    argv: exit 2 before any event loop (QGuiApplication would raise here)."""
    code = ("import sys; sys.path.insert(0, sys.argv[1]); from mediadl.watch import player_host; "
            "player_host.QGuiApplication = None; raise SystemExit(player_host.main(sys.argv[2:]))")
    regular = tmp_path / "not-a-channel.bin"
    regular.write_bytes(b'{"t":"hello"}\n')
    for arguments, stdin_kind in ((["stdio", "test-token"], "null"), (["stdio", "test-token"], "file"),
                                  (["12345", "test-token"], "null")):
        with regular.open("rb") as file:
            stdin = subprocess.DEVNULL if stdin_kind == "null" else file
            completed = subprocess.run([sys.executable, "-c", code, str(SRC), *arguments],
                                       stdin=stdin, capture_output=True, timeout=60,
                                       **processes.quiet_kwargs())
        assert completed.returncode == 2, (arguments, stdin_kind, completed.stderr[-2000:])


def test_player_start_failure_exits_after_reporting_failure(monkeypatch):
    events = _exit_probe(monkeypatch)
    sent: list[tuple[str, dict]] = []

    def fail_player(*_args, **_kwargs):
        raise MpvError("controlled startup failure")

    monkeypatch.setattr(player_host, "MpvPlayer", fail_player)
    host = SimpleNamespace(
        _connect_timer=SimpleNamespace(stop=lambda: None),
        _send=lambda kind, **fields: sent.append((kind, fields)),
        _token="test-token",
        _linux_window=None,
        _player=None,
        _media_client=None,
        _library_path=None,
        _window=0,
    )

    player_host.PlayerHost._on_connected(host)

    assert sent[0][0] == ipc.HELLO
    assert sent[-1][0] == ipc.FAILED
    assert events == [("exit", 0)]


def test_render_failure_reports_and_exits(monkeypatch):
    events = _exit_probe(monkeypatch)
    sent: list[tuple[str, dict]] = []
    host = SimpleNamespace(
        _load_number=7,
        _send=lambda kind, **fields: sent.append((kind, fields)),
    )

    player_host.PlayerHost._on_render_failed(host, "controlled render failure")

    assert sent == [(ipc.FAILED, {
        "message": "controlled render failure", ipc.LOAD_NUMBER: 7,
    })]
    assert events == [("exit", 0)]


def test_lost_ipc_still_exits_the_event_loop(monkeypatch, qapp):
    events = _exit_probe(monkeypatch)

    continuation = QTimer(qapp)
    try:
        continuation.start(60_000)
        player_host.PlayerHost._on_disconnected(SimpleNamespace(_read_timer=continuation))
        assert not continuation.isActive(), "lost IPC retained its queued read continuation"
        assert events == [("exit", 0)]
    finally:
        continuation.stop()
        continuation.deleteLater()
