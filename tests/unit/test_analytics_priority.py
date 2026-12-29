"""Commands interrupt background HTTP while preserving FIFO and frozen retries."""

from __future__ import annotations

import contextlib
import importlib.util
import json
import os
import re
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
from PySide6.QtCore import QCoreApplication, QEvent

from mediadl.watch import room_analytics
from tests.unit.test_analytics_transport import (
    Manager,
    available,
    operation_ack,
    operation_capability,
)


@pytest.fixture
def priority_owner(qapp, tmp_path):
    module = room_analytics
    revision = os.environ.get("MDA_TEST_ROOM_TRANSPORT_REVISION", "")
    if revision:
        assert re.fullmatch(r"[0-9a-f]{7,40}", revision)
        content = subprocess.run(["git", "show", f"{revision}:src/mediadl/watch/room_analytics.py"],
            cwd=Path(__file__).resolve().parents[2], check=True, capture_output=True).stdout
        target = tmp_path / "room_analytics_baseline.py"
        target.write_bytes(content)
        name = "mediadl.watch._priority_baseline"
        spec = importlib.util.spec_from_file_location(name, target)
        module = importlib.util.module_from_spec(spec)
        sys.modules[name] = module
        spec.loader.exec_module(module)
    owner = module.RoomAnalytics()
    manager = Manager(owner)
    owner._manager = manager
    try:
        yield owner, manager
    finally:
        owner.reset()
        owner.deleteLater()
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        sys.modules.pop("mediadl.watch._priority_baseline", None)


@pytest.mark.parametrize("endpoint", ["/summary", "/intervals"])
def test_command_preempts_active_telemetry_and_preserves_frozen_interval_retry(priority_owner, endpoint):
    owner, manager = priority_owner
    available(owner, manager, consent=True)
    if endpoint == "/intervals":
        # An explicit response completes the summary, however valid its DTO;
        # telemetry preemption must not depend on summary projection content.
        manager.last.complete({"schema": 1}, status=400)
        value = {"id": "stable-observed-motion", "start_ms": 1000, "end_ms": 2000,
                 "source_revision": 7, "playback_revision": 8}
        assert owner.interval(value)
        value["start_ms"] = 999999
    assert owner._current.endpoint == endpoint
    telemetry, raw = manager.last, owner._current.raw
    deadline = owner._current.deadline
    assert owner.operation({"t": "CONTROL", "action": "pause", "position": 10}, 7)
    assert telemetry.aborts == 1, "active telemetry kept CONTROL behind its network deadline"
    assert owner._current.endpoint == "/operation"
    identity = owner._current.payload["id"]
    # A late completion of the aborted reply cannot steal the current command.
    telemetry.complete({"schema": 1, "active_ms": 99999})
    assert owner._current.payload["id"] == identity
    manager.last.complete(operation_ack(owner, identity))
    if endpoint == "/intervals":
        assert owner._current.endpoint == "/intervals"
        assert owner._current.raw == raw and owner._current.deadline == deadline
        assert json.loads(raw)["intervals"][0]["start_ms"] == 1000
        before = manager.requests[-1][1]
        manager.last.complete(raw=b"", status=None, network_error=True)
        assert manager.requests[-1][1] == before


def test_queued_telemetry_cannot_overtake_fifo_commands_or_receive_command_ack(priority_owner):
    owner, manager = priority_owner
    available(owner, manager)
    owner._consented = True
    finished = []
    owner.operationFinished.connect(finished.append)
    assert owner.operation({"t": "CONTROL", "action": "pause"}, 1)
    first = owner._current.payload["id"]
    assert owner.interval({"id": "observed-between-commands", "start_ms": 1000, "end_ms": 2000})
    assert owner.operation({"t": "CONTROL", "action": "play"}, 1)
    assert owner.operation({"t": "CONTROL", "action": "seek", "position": 20}, 1)
    expected = [first] + [item.payload["id"] for item in owner._queue if item.endpoint == "/operation"]
    command_reply = manager.last
    assert command_reply.aborts == 0
    for identity in expected:
        assert owner._current.endpoint == "/operation", "telemetry overtook an already queued command"
        assert owner._current.payload["id"] == identity
        manager.last.complete(operation_ack(owner, identity))
    assert [result["id"] for result in finished] == expected
    assert owner._current.endpoint == "/intervals"


def test_preemption_has_three_physical_attempts_and_explicit_observation_gap(priority_owner):
    owner, manager = priority_owner
    available(owner, manager)
    owner._consented = True
    assert owner.interval({"id": "repeated-local-preempt", "start_ms": 1000, "end_ms": 2000})
    raw = owner._current.raw
    deadline = owner._current.deadline
    for position in range(3):
        background = manager.last
        assert owner.operation({"t": "CONTROL", "action": "seek", "position": position}, 1)
        assert background.aborts == 1
        assert owner._current.endpoint == "/operation"
        if position == 2:
            assert owner.snapshot["queue_dropped"] == 1
            assert owner.snapshot["last_error"] == "observation_preempted"
        identity = owner._current.payload["id"]
        manager.last.complete(operation_ack(owner, identity))
        while owner._current is not None and owner._current.endpoint == "/summary":
            manager.last.complete({}, status=400)
        if position < 2:
            assert owner._current.endpoint == "/intervals"
            assert owner._current.raw == raw and owner._current.deadline == deadline
    assert owner._current is None
    observations = [body for request, body, _reply in manager.requests
                    if request.url().path().endswith("/intervals")]
    assert observations == [raw, raw, raw]


def test_opt_out_request_survives_command_burst_and_delivers_before_future_observations(priority_owner):
    owner, manager = priority_owner
    available(owner, manager, consent=True)
    owner.set_consent(False)
    assert owner._current.endpoint == "/consent"
    withdrawal = manager.last
    generation = owner._current.payload["generation"]
    for position in range(4):
        assert owner.operation({"t": "CONTROL", "action": "seek", "position": position}, 7)
    assert withdrawal.aborts == 0, "administrative opt-out was treated as disposable background telemetry"
    assert owner._current.endpoint == "/consent"
    expected = [item.payload["id"] for item in owner._queue if item.endpoint == "/operation"]
    manager.last.complete({"schema": 1, "enabled": False, "generation": generation})
    for identity in expected:
        assert owner._current.endpoint == "/operation"
        assert owner._current.payload["id"] == identity
        manager.last.complete(operation_ack(owner, identity))
    assert owner._consented is False and not owner._queue and owner._reply is None


@pytest.mark.parametrize("failure", ["id", "sequence", "next_sequence", "outcome", "conflict", "indeterminate", "http409"])
def test_unknown_operation_outcome_seals_stream_and_never_sends_queued_commands(priority_owner, failure):
    owner, manager = priority_owner
    available(owner, manager)
    completed = []
    owner.operationFinished.connect(completed.append)
    assert owner.operation({"t": "NEXT"}, 1)
    assert owner.operation({"t": "CONTROL", "action": "play"}, 1)
    before = len(manager.requests)
    response = operation_ack(owner)
    if failure == "id":
        response["id"] = "unexpected-other-command"
    elif failure == "sequence":
        response["sequence"] += 1
    elif failure == "next_sequence":
        response["next_sequence"] += 1
    elif failure in {"conflict", "indeterminate"}:
        response["outcome"] = failure
    elif failure == "outcome":
        response["outcome"] = "apparently_ok"
    manager.last.complete(response, status=409 if failure == "http409" else 200)
    assert len(manager.requests) == before
    assert len(completed) == 1 and completed[0]["outcome"] == "indeterminate"
    assert completed[0]["reconnect_required"] is True
    assert owner._current is None and not any(item.endpoint == "/operation" for item in owner._queue)
    assert owner.operation({"t": "NEXT"}, 1) is False


def test_unsent_expired_operation_does_not_consume_the_next_sequence(priority_owner):
    owner, manager = priority_owner
    available(owner, manager)
    assert owner.operation({"t": "CONTROL", "action": "pause"}, 1)
    assert owner.operation({"t": "CONTROL", "action": "play"}, 1)
    expired = owner._queue[0]
    expired.deadline = 0
    manager.last.complete(operation_ack(owner))
    assert owner._current is None
    assert owner.operation({"t": "CONTROL", "action": "seek", "position": 10}, 1)
    assert owner._current.payload["sequence"] == 2


@pytest.mark.parametrize("old_capability", [False, True])
def test_room_client_uses_core23_before_or_without_sequenced_capability(qapp, old_capability):
    from mediadl.watch import protocol
    from mediadl.watch.room_client import RoomClient
    room = RoomClient()
    sent = []
    room._send = lambda command: sent.append(command) or True
    try:
        if old_capability:
            owner = room._room_analytics
            manager = Manager(owner)
            owner._manager = manager
            owner.configure("ws://127.0.0.1/watch/ws", "test-bearer", "")
            manager.last.complete({"schema": 1, "capability": "analytics/v1", "delivery": "durable_at_most_once"})
            manager.last.complete({"schema": 1, "enabled": False, "generation": owner._consent_sequence})
            assert owner.available and not owner.operations_supported
        assert room.send_control(protocol.PAUSE, 12)
        assert sent == [{"t": protocol.CONTROL, "action": protocol.PAUSE, "position": 12.0}]
    finally:
        room.close()
        room.deleteLater()
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)


def test_room_client_unknown_http_outcome_requests_resume_without_core_replay(qapp):
    from mediadl.watch import protocol
    from mediadl.watch.room_client import RoomClient
    room = RoomClient()
    sent, reconnects = [], []
    room._send = lambda command: sent.append(command) or True
    room._abort_transport = reconnects.append
    try:
        owner = room._room_analytics
        manager = Manager(owner)
        owner._manager = manager
        available(owner, manager)
        assert room.send_control(protocol.PAUSE, 12)
        manager.last.complete(operation_ack(owner, outcome="indeterminate"))
        assert len(reconnects) == 1 and sent == []
        assert room.send_control(protocol.PLAY, 12) is False
        assert sent == []
    finally:
        room.close()
        room.deleteLater()
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)


@pytest.mark.parametrize("endpoint", ["/summary", "/intervals"])
def test_actual_qt_http_control_reaches_server_while_telemetry_response_is_held(priority_owner, qtbot, endpoint):
    template, _manager = priority_owner
    owner = type(template)()
    telemetry_entered, release, operation_entered = threading.Event(), threading.Event(), threading.Event()
    operations = []
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            pass
        def respond(self, value, status=200):
            body = json.dumps(value).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            with contextlib.suppress(OSError):
                self.wfile.write(body)
        def do_GET(self):
            if self.path.endswith("/summary"):
                if endpoint == "/summary":
                    telemetry_entered.set()
                    assert release.wait(5)
                self.respond({}, 400)
            else:
                self.respond(operation_capability())
        def do_POST(self):
            value = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            if self.path.endswith("/consent"):
                self.respond({"schema": 1, "enabled": value["enabled"], "generation": value["generation"]})
            elif self.path.endswith("/intervals"):
                telemetry_entered.set()
                assert release.wait(5)
                self.respond({}, 400)
            else:
                operations.append(value)
                operation_entered.set()
                sequence = value.get("sequence", 1)
                self.respond({"schema": 1, "id": value["id"], "outcome": "accepted",
                              "sequence": sequence, "next_sequence": sequence + 1})
    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.daemon_threads = True
    worker = threading.Thread(target=server.serve_forever, daemon=True)
    try:
        worker.start()
        owner.set_consent(True)
        owner.configure(f"ws://127.0.0.1:{server.server_port}/watch/ws", "local-test-token", "")
        if endpoint == "/intervals":
            qtbot.waitUntil(lambda: owner._consented and owner._reply is None, timeout=3000)
            assert owner.interval({"id": "observed-over-real-http", "start_ms": 1000, "end_ms": 2000})
        qtbot.waitUntil(telemetry_entered.is_set, timeout=3000)
        assert owner.operation({"t": "CONTROL", "action": "pause", "position": 12}, 7)
        qtbot.waitUntil(operation_entered.is_set, timeout=1000)
        assert not release.is_set()
        assert operations[0]["command"]["position"] == 12
        assert operations[0]["source_revision"] == 7
    finally:
        release.set()
        owner.reset()
        owner.deleteLater()
        server.shutdown()
        server.server_close()
        worker.join(timeout=3)
        assert not worker.is_alive()
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
