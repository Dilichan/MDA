"""Independent optional analytics Qt transport limits and ownership checks."""

from __future__ import annotations

import json

import pytest
from PySide6.QtCore import QCoreApplication, QEvent, QIODevice, QUrl
from PySide6.QtNetwork import QNetworkReply, QNetworkRequest

from mediadl.watch import room_analytics as transport


class Reply(QNetworkReply):
    """Real Qt signals, including the synchronous abort -> finished boundary."""
    def __init__(self, parent):
        super().__init__(parent)
        self.buffer = bytearray()
        self.aborts = 0
        self.setUrl(QUrl("http://127.0.0.1/analytics/v1"))
        self.setOpenMode(QIODevice.OpenModeFlag.ReadOnly | QIODevice.OpenModeFlag.Unbuffered)

    def bytesAvailable(self):
        return len(self.buffer)

    def readData(self, maximum):
        result = bytes(self.buffer[:maximum])
        del self.buffer[:maximum]
        return result

    def abort(self):
        self.aborts += 1
        self.setError(QNetworkReply.NetworkError.OperationCanceledError, "test abort")
        self.finished.emit()

    def complete(self, value=None, *, raw=None, status=200, network_error=False, ready=True):
        self.buffer.extend(raw if raw is not None else json.dumps(value).encode())
        if status is not None:
            self.setAttribute(QNetworkRequest.Attribute.HttpStatusCodeAttribute, status)
        if network_error:
            self.setError(QNetworkReply.NetworkError.RemoteHostClosedError, "test lost ACK")
        if ready:
            self.readyRead.emit()
        self.finished.emit()


class Manager:
    def __init__(self, owner):
        self.owner, self.requests = owner, []

    def clearAccessCache(self):
        pass

    def get(self, request):
        return self.send(request, b"")

    def post(self, request, body):
        return self.send(request, bytes(body.data()))

    def send(self, request, raw):
        reply = Reply(self.owner)
        self.requests.append((request, raw, reply))
        return reply

    @property
    def last(self):
        return self.requests[-1][2]


@pytest.fixture
def analytics(qapp):
    owner = transport.RoomAnalytics()
    manager = Manager(owner)
    owner._manager = manager
    yield owner, manager
    owner.reset()
    owner.deleteLater()
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)


def operation_capability():
    return {"schema": 1, "capability": "analytics/v1", "operation_schema": "sequenced/v1",
            "delivery": "lease_at_most_once", "operation_scope": "a" * 32, "receipt_cache": 128}


def operation_ack(owner, identity=None, *, outcome="accepted", **changes):
    payload = owner._current.payload
    sequence = payload.get("sequence", 1)
    return {"schema": 1, "id": identity or payload["id"], "outcome": outcome,
            "sequence": sequence, "next_sequence": sequence + 1,
            "delivery": "lease_at_most_once", "audit": "queued", **changes}


def available(owner, manager, *, consent=False):
    owner.configure("ws://127.0.0.1/watch/ws", "test-bearer", "")
    manager.last.complete(operation_capability())
    assert owner.available
    manager.last.complete({"schema": 1, "enabled": False, "generation": owner._consent_sequence})
    if consent:
        owner.set_consent(True, "opt-in")
        manager.last.complete({"schema": 1, "enabled": True, "generation": owner._consent_sequence})
        # Hold the resulting real /summary request, or finish it explicitly.


def test_real_qt_capability_old_server_unavailable_default_consent_false_and_bearer(analytics):
    owner, manager = analytics
    owner.configure("ws://127.0.0.1/watch/ws", "test-bearer", "")
    request, raw, reply = manager.requests[-1]
    assert request.url().toString() == "http://127.0.0.1/watch/analytics/v1"
    assert bytes(request.rawHeader("Authorization").data()) == b"Bearer test-bearer"
    assert raw == b"" and owner.snapshot["consent"] is False
    reply.complete(raw=b"not found", status=404)
    assert owner.available is False and owner.snapshot["reason"] == "server_upgrade_required"
    assert owner.operation({"t": "CONTROL", "action": "pause"}, 1) is False
    assert owner.interval({}) is False
    assert len(manager.requests) == 1


def test_frozen_bytes_fifo_and_byte_cap_includes_active_request(analytics):
    owner, manager = analytics
    available(owner, manager)
    command = {"t": "CONTROL", "action": "pause", "position": 1, "padding": "a" * 30_000}
    assert owner.operation(command, 1)
    active_raw = manager.requests[-1][1]
    command["position"] = 999
    assert json.loads(active_raw)["command"]["position"] == 1
    accepted = 1
    while owner.operation(command, 1):
        accepted += 1
    assert accepted == 8
    assert len(owner._queue) == 7
    assert len(owner._current.raw) + sum(len(item.raw) for item in owner._queue) <= 256 * 1024
    assert owner.snapshot["queue_dropped"] == 1
    expected = [owner._current.payload["id"], *(item.payload["id"] for item in owner._queue)]
    actual = []
    owner.operationFinished.connect(lambda value: actual.append(value["id"]))
    while owner._current:
        identity = owner._current.payload["id"]
        manager.last.complete(operation_ack(owner, identity))
    assert actual == expected


@pytest.mark.parametrize("retry_status", [None, 429, 503])
def test_lost_ack_retains_exact_id_bytes_and_total_deadline_max_two_retries(analytics, monkeypatch, retry_status):
    owner, manager = analytics
    available(owner, manager)
    finished = []
    owner.operationFinished.connect(finished.append)
    assert owner.operation({"t": "CONTROL", "action": "pause"}, 1)
    initial = owner._current
    raw, deadline = initial.raw, initial.deadline
    for attempt in range(3):
        assert owner._current.raw == raw and owner._current.deadline == deadline
        assert owner._current.attempt == attempt
        manager.last.complete(raw=b"", status=retry_status, network_error=True)
    assert owner._current is None and len(finished) == 1
    assert finished[0]["id"] == initial.payload["id"]
    assert finished[0]["outcome"] == "indeterminate" and finished[0]["reconnect_required"] is True
    assert owner.operation({"t": "CONTROL", "action": "play"}, 1) is False
    # An explicit new authenticated capability starts a fresh stream.
    available(owner, manager)
    assert owner.operation({"t": "CONTROL", "action": "play"}, 1)
    deadline = owner._current.deadline
    monkeypatch.setattr(transport.time, "monotonic", lambda: deadline + .001)
    before = len(manager.requests)
    manager.last.complete(raw=b"", status=None, network_error=True)
    assert len(manager.requests) == before and len(finished) == 2


def test_certificate_mismatch_aborts_without_retry_and_never_acks_command(analytics, monkeypatch):
    owner, manager = analytics
    available(owner, manager)
    owner._fingerprint = "expected-fingerprint"
    monkeypatch.setattr(transport.qt_pinning, "peer_trusted", lambda *_args: False)
    completed = []
    owner.operationFinished.connect(completed.append)
    owner.operation({"t": "CONTROL", "action": "pause"}, 1)
    before = len(manager.requests)
    reply = manager.last
    owner._encrypted(reply, owner._generation)
    assert reply.aborts == 1 and len(manager.requests) == before
    assert len(completed) == 1 and completed[0]["outcome"] == "indeterminate"
    assert owner._reply is None and owner._current is None


def test_abort_finished_reentrancy_oversized_reply_seals_stream_once(analytics):
    owner, manager = analytics
    available(owner, manager)
    completed = []
    owner.operationFinished.connect(completed.append)
    assert owner.operation({"t": "CONTROL", "action": "pause"}, 1)
    first = owner._current.payload["id"]
    assert owner.operation({"t": "CONTROL", "action": "play"}, 1)
    second = owner._queue[0].payload["id"]
    reply = manager.last
    # finished reads an oversized buffered reply. Its abort synchronously emits
    # finished again while the first completion still owns the request.
    reply.complete(raw=b"x" * (transport.MAX_REPLY + 1), ready=False)
    assert reply.aborts == 1
    assert len(completed) == 1 and completed[0]["id"] == first
    assert completed[0]["reconnect_required"] is True
    assert owner._current is None and not owner._queue
    assert second not in [item["id"] for item in completed]


def test_reset_and_reconfigure_ignore_old_finished_and_signal_reentrancy(analytics):
    owner, manager = analytics
    available(owner, manager)
    assert owner.operation({"t": "CONTROL", "action": "pause"}, 1)
    stale, generation = manager.last, owner._generation
    owner.configure("ws://127.0.0.1/new/ws", "new-bearer", "")
    assert owner._generation > generation and stale.aborts == 1
    stale.complete({"schema": 1, "id": "stale", "outcome": "accepted"})
    assert owner.snapshot["state"] == "unavailable" and owner.snapshot["reason"] == "probing"
    assert owner._token == "new-bearer"
    manager.last.complete(operation_capability())
    manager.last.complete({"schema": 1, "enabled": False, "generation": owner._consent_sequence})
    owner.operationFinished.connect(lambda _value: owner.reset("callback-reset"))
    assert owner.operation({"t": "CONTROL", "action": "pause"}, 1)
    identity = owner._current.payload["id"]
    manager.last.complete(operation_ack(owner, identity))
    assert owner.snapshot["reason"] == "callback-reset" and "last_operation" not in owner.snapshot
    assert owner._reply is None and owner._current is None


def test_consent_revoke_aborts_active_summary_and_drops_intervals_but_keeps_commands(analytics):
    owner, manager = analytics
    available(owner, manager, consent=True)
    old = manager.last
    assert owner._current.endpoint == "/summary"
    assert owner.interval({"start_ms": 1, "end_ms": 2})
    owner.set_consent(False)
    assert old.aborts == 1 and owner._consented is False
    assert owner._current.endpoint == "/consent"
    # Commands can be queued while the opt-out ACK is in flight. The
    # previous interval is removed and cannot resurrect after that ACK.
    assert owner.operation({"t": "CONTROL", "action": "pause"}, 1)
    assert [item.endpoint for item in owner._queue] == ["/operation"]
    old.complete({"schema": 1, "active_ms": 999})
    assert "active_ms" not in owner.snapshot and owner.snapshot["consent"] is False
    manager.last.complete({"schema": 1, "enabled": False, "generation": owner._consent_sequence})
    assert owner._current.endpoint == "/operation"


def test_expired_fifo_commands_emit_terminal_rejected_before_next_request(analytics, monkeypatch):
    owner, manager = analytics
    available(owner, manager)
    completed = []
    owner.operationFinished.connect(completed.append)
    owner.operation({"t": "CONTROL", "action": "pause"}, 1)
    owner.operation({"t": "CONTROL", "action": "play"}, 1)
    waiting = owner._queue[0]
    monkeypatch.setattr(transport.time, "monotonic", lambda: waiting.deadline + .001)
    current = owner._current.payload["id"]
    manager.last.complete(operation_ack(owner, current))
    assert len(completed) == 2
    assert completed[1] == {"schema": 1, "id": waiting.payload["id"], "outcome": "rejected", "reason": "deadline"}
    assert owner._reply is None and not owner._queue


def test_room_client_real_qt_owner_optional_commands_and_reset(analytics):
    from mediadl.watch import protocol
    from mediadl.watch.room_client import RoomClient
    room = RoomClient()
    try:
        owner = room._room_analytics
        manager = Manager(owner)
        owner._manager = manager
        available(owner, manager)
        room._room_code = "ABCDEF"
        room._peer_id = room._host_id = "host"
        room._source_revision = 7
        assert room._room_analytics.available
        # Exercise the same public action the player uses, through RoomClient.
        room.send_control(protocol.PAUSE, 12)
        assert owner._current.endpoint == "/operation"
        assert owner._current.payload["source_revision"] == 7
        assert owner._current.payload["command"]["position"] == 12
        room.close()
        assert not owner.available and owner._reply is None
    finally:
        room.close()
        room.deleteLater()
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)


def test_room_client_actual_qt_http_lost_ack_uses_frozen_id(qtbot):
    import socket
    import threading
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    from mediadl.watch import protocol
    from mediadl.watch.room_client import RoomClient
    operations, authorizations = [], []
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            pass
        def respond(self, value):
            body = json.dumps(value).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        def do_GET(self):
            self.respond(operation_capability())
        def do_POST(self):
            raw = self.rfile.read(int(self.headers["Content-Length"]))
            value = json.loads(raw)
            authorizations.append(self.headers.get("Authorization"))
            if self.path.endswith("/consent"):
                self.respond({"schema": 1, "enabled": False, "generation": value["generation"]})
            else:
                operations.append(raw)
                if len(operations) == 1:
                    self.connection.shutdown(socket.SHUT_RDWR)
                    self.connection.close()
                else:
                    self.respond({"schema": 1, "id": value["id"], "outcome": "accepted",
                                  "sequence": value["sequence"], "next_sequence": value["sequence"] + 1})
    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.daemon_threads = True
    worker = threading.Thread(target=server.serve_forever, daemon=True)
    room = RoomClient()
    completed = []
    room._room_analytics.operationFinished.connect(completed.append)
    try:
        worker.start()
        room._room_analytics.configure(f"ws://127.0.0.1:{server.server_port}/watch/ws", "local-test-token", "")
        qtbot.waitUntil(lambda: room._room_analytics.available and room._room_analytics._reply is None, timeout=5000)
        room._source_revision = 7
        assert room.send_control(protocol.PAUSE, 12)
        qtbot.waitUntil(lambda: bool(completed), timeout=5000)
        assert completed[0]["outcome"] == "accepted"
        assert len(operations) == 2 and operations[0] == operations[1]
        assert json.loads(operations[0])["source_revision"] == 7
        assert authorizations and all(value == "Bearer local-test-token" for value in authorizations)
    finally:
        room.close()
        room.deleteLater()
        server.shutdown()
        server.server_close()
        worker.join(timeout=3)
        assert not worker.is_alive()
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
