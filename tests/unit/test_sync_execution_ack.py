"""Playback execution is confirmed by the player, then reported with normal state."""

from __future__ import annotations

import time

from PySide6.QtCore import QCoreApplication
from PySide6.QtNetwork import QLocalSocket

from mediadl.watch import player_ipc as ipc
from mediadl.watch import protocol
from mediadl.watch.browser_player import BrowserPlayer
from mediadl.watch.player_proxy import PlayerProcess
from mediadl.watch.room_client import RoomClient
from tests.unit.room_client_state import joined_room


class ConnectedSocket(QLocalSocket):
    def __init__(self) -> None:
        super().__init__()
        self.written = []

    def state(self):
        return QLocalSocket.LocalSocketState.ConnectedState

    def write(self, data):
        self.written.append(data)
        return len(data)


def test_player_ipc_ack_waits_for_applied_play_and_actual_moving_sample():
    QCoreApplication.instance() or QCoreApplication([])
    player = PlayerProcess()
    player._socket = ConnectedSocket()
    player._authorised = True
    player.set_paused(False)
    requested = player._play_requested_mono_ms
    command = player._last_play_command
    assert command > 0
    assert player.play_confirmed_at_mono_ms == 0

    def state(applied, *, paused=False, buffering=False, seeking=False, sample=None):
        player._handle({
            "t": ipc.STATE, ipc.APPLIED_NUMBER: applied,
            "ready": True, "paused": paused, "buffering": buffering,
            "seeking": seeking, "sample_mono_ms": requested if sample is None else sample,
        })

    state(command - 1)
    state(command, paused=True)
    state(command, buffering=True)
    state(command, seeking=True)
    state(command, sample=requested - 1)
    assert player.play_confirmed_at_mono_ms == 0

    valid_sample = time.monotonic_ns() // 1_000_000
    state(command, sample=valid_sample)
    assert player.play_confirmed_at_mono_ms == valid_sample
    state(command, sample=valid_sample)
    assert player.play_confirmed_at_mono_ms == valid_sample


def test_browser_ack_needs_current_command_and_unpaused_ready_report():
    QCoreApplication.instance() or QCoreApplication([])
    player = BrowserPlayer()
    initial = player.web_state()
    player.accept_report({
        "sourceRevision": initial["sourceRevision"], "command": initial["command"],
        "position": 0, "paused": True, "ready": True,
    })
    player.set_paused(False)
    current = player.web_state()
    assert current["command"] > initial["command"]

    def report(command, **state):
        player.accept_report({
            "sourceRevision": current["sourceRevision"], "command": command,
            "position": 0, "paused": False, "ready": True, **state,
        })

    report(initial["command"])
    report(current["command"], paused=True)
    report(current["command"], buffering=True)
    report(current["command"], seeking=True)
    assert player.play_confirmed_at_mono_ms == 0

    before = time.monotonic_ns() // 1_000_000
    report(current["command"])
    after = time.monotonic_ns() // 1_000_000
    assert before <= player.play_confirmed_at_mono_ms <= after


def test_execution_metrics_piggyback_without_extra_network_message():
    QCoreApplication.instance() or QCoreApplication([])
    room = RoomClient()
    joined_room(room, "ABC-123")
    sent = []
    room._send = lambda frame: sent.append(frame)

    room.update_sync_execution(123_456, 90, 180)
    assert sent == []
    room.update_local_state(42.0, False)
    room._send_report()

    assert len(sent) == 1
    assert sent[0]["t"] == protocol.REPORT_STATE
    assert sent[0]["position"] == 42.0
    assert sent[0]["start_at_mono_ms"] == 123_456
    assert sent[0]["start_lateness_ms"] == 90
    assert sent[0]["command_latency_ms"] == 180
