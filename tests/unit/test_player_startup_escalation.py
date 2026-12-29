"""A player that ignores terminate must not block startup recovery forever."""

from __future__ import annotations

import subprocess

import pytest
from PySide6.QtCore import QTimer
from PySide6.QtNetwork import QLocalSocket

from mediadl.watch import player_ipc as ipc
from mediadl.watch import player_proxy as proxy
from tests.unit.player_fakes import CapturedPlayerPipe, OwnedProcesses


class DefiantChild(CapturedPlayerPipe):
    """Popen-like child that exits only after kill, as a stuck mpv may do."""

    def __init__(self) -> None:
        self.returncode = None
        self.terminates = 0
        self.kills = 0
        self.waits = []

    def poll(self):
        return self.returncode

    def terminate(self) -> None:
        self.terminates += 1

    def kill(self) -> None:
        self.kills += 1
        self.returncode = -9

    def wait(self, timeout=None):
        self.waits.append(timeout)
        if self.returncode is None:
            raise subprocess.TimeoutExpired("player", timeout)
        return self.returncode


@pytest.fixture
def player_children(monkeypatch, qtbot):
    monkeypatch.setattr(proxy, "TERMINATE_GRACE_MS", 20, raising=False)
    children = []

    def popen(*_args, **_kwargs):
        child = DefiantChild()
        children.append(child)
        return child

    monkeypatch.setattr(proxy.subprocess, "Popen", popen)
    owner = OwnedProcesses(popen).install(monkeypatch, proxy)
    player = proxy.PlayerProcess()
    yield player, children
    player.stop()
    qtbot.waitUntil(lambda: player.drained, timeout=3000)
    assert owner.qt_thread_calls() == []


def _expect_forced_exit(child, qtbot):
    qtbot.waitUntil(lambda: child.kills == 1, timeout=1000)
    assert child.terminates == 1
    assert child.poll() is not None


def test_startup_timeout_forces_stubborn_child_out_and_exhausts_restart_budget(
    player_children, qtbot
):
    player, children = player_children
    crashed = []
    failures = []
    player.crashed.connect(crashed.append)
    player.failed.connect(failures.append)
    player._url = "C:/videos/stuck-at-start.mp4"
    player._watchdog.setInterval(10)
    assert player.start()

    for attempt in range(proxy.MAX_RESTARTS + 1):
        child = children[-1]
        player._startup_timer.stop()
        player._startup_timer.timeout.emit()
        assert failures[-1] == "Проигрыватель не ответил вовремя"
        _expect_forced_exit(child, qtbot)
        qtbot.waitUntil(lambda expected=attempt + 1: len(crashed) == expected, timeout=1000)
        # The exact PID is released by the owner's tree-exit ACK, not by poll.
        qtbot.waitUntil(lambda: player._process is None, timeout=1000)
        assert crashed[-1] is (attempt < proxy.MAX_RESTARTS)
        if attempt < proxy.MAX_RESTARTS:
            assert player._restart_timer.isActive()
            player._restart_timer.stop()
            player._restart_timer.timeout.emit()
            assert len(children) == attempt + 2

    assert crashed == [True] * proxy.MAX_RESTARTS + [False]
    assert len(children) == proxy.MAX_RESTARTS + 1
    assert all(child.kills == 1 for child in children)
    assert not player._restart_timer.isActive()
    assert not player.has_source


def test_lost_ipc_forces_a_live_stubborn_child_out_for_restart(player_children, qtbot):
    player, children = player_children
    crashed = []
    player.crashed.connect(crashed.append)
    player._url = "C:/videos/ipc-lost.mp4"
    player._watchdog.setInterval(10)
    assert player.start()
    child = children[0]
    player._socket = QLocalSocket(player)
    player._handle({"t": ipc.HELLO, "token": player._token})
    player._handle({"t": ipc.READY, "window": 0})
    assert player._process_ready

    player._on_socket_closed()

    assert not player._process_ready
    _expect_forced_exit(child, qtbot)
    qtbot.waitUntil(lambda: crashed == [True], timeout=1000)
    qtbot.waitUntil(lambda: player._process is None, timeout=1000)
    assert crashed == [True]
    assert player._restart_timer.isActive()


def test_slow_but_successful_start_is_not_terminated(player_children, qtbot, monkeypatch):
    player, children = player_children
    monkeypatch.setattr(proxy, "STARTUP_TIMEOUT_MS", 200)
    player._startup_timer.setInterval(200)
    ready = []
    player.ready.connect(lambda: ready.append(True))
    assert player.start()
    child = children[0]

    qtbot.wait(30)
    player._handle({"t": ipc.HELLO, "token": player._token})
    player._handle({"t": ipc.READY, "window": 0})
    qtbot.wait(220)

    assert ready == [True]
    assert not player._startup_timer.isActive()
    assert child.terminates == 0
    assert child.kills == 0
    assert player._process is child


def test_stop_cancels_pending_forced_kill_and_cannot_hit_next_child(
    player_children, qtbot
):
    player, children = player_children
    assert player.start()
    old = children[0]
    player._startup_timer.stop()
    player._startup_timer.timeout.emit()
    assert old.terminates == 1

    player.stop()
    # The common owner terminates and reaps the old tree in its worker; the
    # proxy keeps the PID until that ACK.
    qtbot.waitUntil(lambda: player._process is None, timeout=3000)
    assert old.kills == 1
    assert all(not timer.isActive() for timer in player.findChildren(QTimer))

    assert player.start()
    replacement = children[1]
    qtbot.wait(100)  # past the short forced-kill deadline
    assert old.kills == 1
    assert replacement.poll() is None
    assert replacement.kills == 0
    assert player._process is replacement
