"""Room protocol boundaries share state, timers and the real Qt event loop.

These are module scenarios: malformed snapshots must not partially change a
running/scheduled session; a silent but TCP-connected server must not retain
that session indefinitely. No media process or user profile is started.
"""

from __future__ import annotations

from copy import deepcopy
from dataclasses import asdict

import pytest
from PySide6.QtCore import QObject, QTimer
from PySide6.QtNetwork import QAbstractSocket, QHostAddress
from PySide6.QtWebSockets import QWebSocketServer

from mediadl.watch import protocol, room_client, server_load
from mediadl.watch.room_client import RoomClient, _MembershipPhase
from mediadl.watch.session import WatchSession
from tests.unit.room_client_state import awaiting_room, transport_ready
from tests.unit.test_watch_session import FakePlayer


def playback(revision=1, *, scheduled=False, paused=False):
    return {
        "position": 12.0, "paused": paused, "at_ms": 100_000,
        "at_mono_ms": 100_000, "start_at_mono_ms": 110_000 if scheduled else 0,
        "revision": revision, "intent": revision,
        "pending": False, "auto_resume": False,
    }


def source(revision=1, *, empty=False, scheduled=False):
    return protocol.message(
        protocol.SOURCE, kind="" if empty else protocol.SOURCE_URL,
        url="" if empty else f"https://media.example.invalid/{revision}.mp4",
        title="" if empty else f"Clip {revision}", revision=revision,
        owner="" if empty else "host", playback=playback(
            revision, scheduled=scheduled, paused=empty,
        ),
    )


def room(revision=1):
    clip = source(revision)
    return protocol.message(
        protocol.ROOM, code="ACD-34F", private=False, host="host",
        members=[{"id": "host", "name": "Host", "host": True}],
        queue=[], queue_revision=revision,
        source={key: value for key, value in clip.items() if key not in {"t", "playback"}},
        playback=clip["playback"],
    )


@pytest.fixture
def joined(qapp, monkeypatch):
    client = RoomClient()
    transport_ready(client)
    awaiting_room(client)
    client._peer_id = "host"
    monkeypatch.setattr(client, "server_now_ms", lambda: 100_000.0)
    player = FakePlayer()
    session = WatchSession(client, player)
    client._on_message(protocol.encode(room()))
    try:
        yield client, player, session
    finally:
        session.stop()
        client.close()


def observed(client, session):
    return (
        client.room_code, client.source_owner_id, client.members, client.queue,
        client._source_revision, client._playback_revision,
        session.source_url, asdict(session.anchor), session._start_timer.isActive(),
    )


@pytest.mark.parametrize("kind,field,value", [
    (protocol.SOURCE, "playback", [1]),
    (protocol.SOURCE, "playback", "not an object"),
    (protocol.ROOM, "source", [1]),
    (protocol.ROOM, "source", "not an object"),
    (protocol.ROOM, "playback", [1]),
    (protocol.ROOM, "playback", "not an object"),
])
def test_invalid_nested_snapshot_is_atomic_and_next_valid_revision_still_works(
    joined, kind, field, value,
):
    client, _player, session = joined
    before = deepcopy(observed(client, session))
    frame = room(99) if kind == protocol.ROOM else source(99)
    frame[field] = value
    client._on_message(protocol.encode(frame))

    assert observed(client, session) == before, "damaged frame changed session state"
    client._on_message(protocol.encode(source(2)))
    assert session.source_url.endswith("/2.mp4"), "invalid revision poisoned ordering"


@pytest.mark.parametrize("scheduled", [False, True])
def test_empty_source_clears_playback_and_pending_start_before_debug_can_resume(
    joined, scheduled,
):
    client, player, session = joined
    client._on_message(protocol.encode(source(2, scheduled=scheduled)))
    assert session.room_running
    if scheduled:
        assert session._start_timer.isActive()
    notifications = []
    session.anchorChanged.connect(lambda: notifications.append(session.room_running))

    # A buffered command for a future source exists when the host clears it.
    client._on_message(protocol.encode(protocol.message(
        protocol.PLAYBACK, action=protocol.PLAY, source_revision=3,
        by="host", **playback(3, scheduled=True),
    )))
    client._on_message(protocol.encode(source(4, empty=True)))

    assert not session.room_running, "empty room still holds DEBUG as active playback"
    assert session.anchor.paused
    assert not session.anchor.pending and not session.anchor.auto_resume
    assert session.anchor.start_at_mono_ms == 0
    assert not session._start_timer.isActive()
    assert notifications and notifications[-1] is False
    assert client._pending_playback is None
    pauses = list(player.pauses)
    session._start_timer.timeout.emit()
    assert player.pauses == pauses, "obsolete scheduled start affected empty room"


def test_counts_from_network_fit_qint64_before_storage_or_rebroadcast():
    enormous = int("9" * 3000)
    bounded = protocol.clean_count(enormous)
    assert 0 <= bounded <= (1 << 63) - 1, "network count has no finite domain"
    assert protocol.clean_count(-1) == 0
    assert protocol.clean_count(float("inf")) == 0
    assert protocol.clean_count(12345) == 12345


@pytest.mark.parametrize("field", ["space_free_bytes", "space_total_bytes", "room_share_bytes"])
def test_health_bytes_reach_real_qint64_signal_without_overflow(qtbot, field, monkeypatch):
    load = server_load.ServerLoad()
    replies = []
    load.spaceKnown.connect(lambda *args: replies.append(args))
    health = {"version": protocol.PROTOCOL_VERSION, "peers": 1, "rooms": 1, field: 1 << 100}
    monkeypatch.setattr(server_load.pinned_http, "read_json", lambda *_args, **_kwargs: health)
    with qtbot.captureExceptions() as errors:
        load.check("server-test", "ws://127.0.0.1:1/ws", "", room_code="ACD-34F")
        qtbot.waitUntil(lambda: bool(replies), timeout=2000)
    load.shutdown()
    assert load._pool.waitForDone(1000)
    assert not errors, "health values overflowed Qt's typed signal"
    assert len(replies) == 1
    assert all(0 <= count <= (1 << 63) - 1 for count in replies[0][2:6])


def test_health_people_reach_real_int_signal_without_overflow(qtbot, monkeypatch):
    load = server_load.ServerLoad()
    replies = []
    load.updated.connect(lambda *args: replies.append(args))
    health = {"version": protocol.PROTOCOL_VERSION, "peers": 1 << 100, "rooms": 1 << 100}
    monkeypatch.setattr(server_load.pinned_http, "read_json", lambda *_args, **_kwargs: health)
    with qtbot.captureExceptions() as errors:
        load.check("server-test", "ws://127.0.0.1:1/ws", "")
        qtbot.waitUntil(lambda: bool(replies), timeout=2000)
    load.shutdown()
    assert load._pool.waitForDone(1000)
    assert not errors, "health counts overflowed Qt's typed signal"
    assert len(replies) == 1
    assert all(0 <= count <= (1 << 31) - 1 for count in replies[0][1:])


class SilentServer(QObject):
    """Real TCP/WebSocket, selectively silent at the application layer."""

    def __init__(self, *, greet):
        super().__init__()
        self.greet = greet
        self.server = QWebSocketServer("silent-room", QWebSocketServer.NonSecureMode)
        assert self.server.listen(QHostAddress.LocalHost, 0)
        self.server.newConnection.connect(self.accept)
        self.sockets = []
        self.received = []

    @property
    def url(self):
        return f"ws://127.0.0.1:{self.server.serverPort()}/ws"

    def accept(self):
        socket = self.server.nextPendingConnection()
        self.sockets.append(socket)
        socket.textMessageReceived.connect(lambda raw: self.receive(socket, raw))

    def receive(self, socket, raw):
        frame = protocol.decode(raw)
        self.received.append(frame)
        if frame["t"] == protocol.HELLO and self.greet:
            socket.sendTextMessage(protocol.encode(protocol.message(
                protocol.WELCOME, peer_id="host", upload_token="upload-test",
                resume_token="resume-test", server_epoch="epoch-test",
            )))

    def close(self):
        for socket in self.sockets:
            socket.abort()
            socket.deleteLater()
        self.server.close()
        self.server.deleteLater()


def deliver_health_timers(client):
    # Timers are implementation-independent event sources. Do not invoke the
    # reconnect timer here: backoff is the result this scenario observes.
    for timer in client.findChildren(QTimer):
        if timer.isActive() and timer is not client._reconnect_timer:
            timer.timeout.emit()


@pytest.mark.parametrize("greet", [False, True], ids=["missing-welcome", "missing-pong"])
def test_silent_real_websocket_expires_and_preserves_reconnect_intent(qtbot, monkeypatch, greet):
    now = [100_000]
    monkeypatch.setattr(room_client, "monotonic_ms", lambda: now[0])
    server = SilentServer(greet=greet)
    client = RoomClient()
    client._jitter = lambda _minimum, maximum: maximum
    try:
        client.open(server.url, "Host")
        client.join_room("ACD-34F")
        qtbot.waitUntil(lambda: any(frame["t"] == protocol.HELLO for frame in server.received))
        if greet:
            qtbot.waitUntil(lambda: bool(client._pending_ping))
            client._on_message(protocol.encode(room()))
            assert client.in_room
        assert client.transport_connected
        now[0] += 120_000
        deliver_health_timers(client)
        qtbot.waitUntil(lambda: not client.transport_connected, timeout=1000)
        assert not client.connected and not client.in_room
        assert client.room_reserved, "liveness failure discarded pending/recoverable room"
        assert client._reconnect_timer.isActive(), "silent server bypassed reconnect backoff"
        assert not client._report_timer.isActive()
    finally:
        client.close()
        server.close()


def test_one_high_rtt_does_not_expire_a_live_connection(qtbot, monkeypatch):
    now = [100_000]
    monkeypatch.setattr(room_client, "monotonic_ms", lambda: now[0])
    server = SilentServer(greet=True)
    client = RoomClient()
    try:
        client.open(server.url, "Host")
        qtbot.waitUntil(lambda: client._pending_ping is not None)
        seq, sent = client._pending_ping
        now[0] += 3_000
        deliver_health_timers(client)
        server.sockets[0].sendTextMessage(protocol.encode(protocol.message(
            protocol.PONG, seq=seq, t1=sent, t2=sent + 1500, t3=sent + 1500,
        )))
        qtbot.waitUntil(lambda: client._pending_ping is None, timeout=1000)
        assert len(client.clock.samples) == 1, "high RTT reply never reached clock estimator"
        assert client.clock.samples[-1].round_trip_ms == 3_000
        assert client.connected
        assert not client._reconnect_timer.isActive()
    finally:
        client.close()
        server.close()


class FullWriteBuffer(QObject):
    def __init__(self, client):
        super().__init__()
        self.client = client
        self.current = QAbstractSocket.ConnectedState
        self.sent = []
        self.aborted = 0

    def state(self):
        return self.current

    def bytesToWrite(self):
        return 1 << 30

    def sendTextMessage(self, text):
        self.sent.append(text)
        return len(text.encode("utf-8"))

    def abort(self):
        self.aborted += 1
        self.current = QAbstractSocket.UnconnectedState
        self.client._on_disconnected()

    def close(self):
        self.current = QAbstractSocket.UnconnectedState

    def flush(self):
        return True


def test_outgoing_qt_backlog_aborts_instead_of_adding_reports(qapp):
    client = RoomClient()
    socket = FullWriteBuffer(client)
    original = client._socket
    client._socket = socket
    client._want_connection = client._greeted = True
    client._membership.phase = _MembershipPhase.JOINED
    client._room_code = "ACD-34F"
    client._resume_token = "resume-test"
    try:
        assert client._send(protocol.message(protocol.REPORT_STATE, position=1)) is False
        assert socket.sent == []
        assert socket.aborted == 1
        assert client.room_reserved and client._reconnect_timer.isActive()
        assert not client.connected
    finally:
        client.close()
        original.abort()
        original.deleteLater()
