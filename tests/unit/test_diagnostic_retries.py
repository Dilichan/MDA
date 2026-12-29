"""Diagnostic failures defer retries without dropping or duplicating queued reports."""

from __future__ import annotations

import json
import os
import threading
import urllib.request
from dataclasses import replace
from types import SimpleNamespace

import pytest

from mediadl.services import diagnostics
from mediadl.watch import pinned_http
from tests.unit.diagnostic_helpers import DiagnosticResponse


def _destination(token: str = "first-token") -> diagnostics.Destination:
    return diagnostics.Destination(
        server_id="server-a",
        url="wss://example.invalid/watch/ws",
        fingerprint="pin-a",
        token=token,
        consent=True,
        connected=True,
    )


def _transport(monkeypatch, outcomes: list[int | str]):
    attempts: list[tuple[str, str]] = []
    responses: list[DiagnosticResponse] = []
    remaining = iter(outcomes)

    def open_response(_opener, request, *, timeout):
        assert timeout > 0
        assert request.get_method() == "POST"
        assert request.full_url == "https://example.invalid/watch/diagnostics"
        report_id = json.loads(request.data)["id"]
        attempts.append((report_id, request.get_header("Authorization")))
        outcome = next(remaining)
        if outcome == "disconnect":
            raise OSError("socket lost")
        response = DiagnosticResponse(
            outcome,
            json.dumps({"id": report_id, "detail": "private-response-body"}).encode(),
        )
        responses.append(response)
        return response

    monkeypatch.setattr(urllib.request.OpenerDirector, "open", open_response)
    return attempts, responses


def _threads_and_clock(monkeypatch):
    clock = [100_000.0]
    workers = []

    class ObservedThread(threading.Thread):
        def __init__(self, **kwargs):
            super().__init__(**kwargs)
            self.finished = threading.Event()
            workers.append(self)

        def run(self):
            try:
                super().run()
            finally:
                self.finished.set()

    monkeypatch.setattr(
        diagnostics,
        "threading",
        SimpleNamespace(Lock=threading.Lock, RLock=threading.RLock,
                        Event=threading.Event, current_thread=threading.current_thread,
                        Thread=ObservedThread),
    )
    monkeypatch.setattr(
        diagnostics, "time",
        SimpleNamespace(monotonic=lambda: clock[0], sleep=lambda _seconds: None),
    )
    def settle():
        for worker in tuple(workers):
            assert worker.finished.wait(2), "diagnostic worker did not acknowledge completion"
            worker.join(timeout=2)
            assert not worker.is_alive(), "diagnostic worker remained physically live"

    return clock, settle


def _queued(outbox, destination, count: int) -> list[str]:
    identifiers = [outbox.enqueue(destination, f"failure-{index}") for index in range(count)]
    for index, report_id in enumerate(identifiers):
        path = outbox.root / f"{report_id}.json"
        os.utime(path, (1_700_000_000 + index, 1_700_000_000 + index))
    return identifiers


def _pending_ids(outbox, destination) -> list[str]:
    return [payload["id"] for _, payload in outbox.pending(destination)]


@pytest.mark.parametrize("status", [401, 507])
def test_http_refusal_keeps_status_without_response_secrets(monkeypatch, status):
    attempts, connections = _transport(monkeypatch, [status])
    with pytest.raises(pinned_http.DiagnosticHTTPError) as caught:
        pinned_http.post_diagnostics(
            "wss://example.invalid/watch/ws", "pin-a", "private-token",
            {"id": "report-1"},
        )
    assert caught.value.status == status
    assert "private-response-body" not in str(caught.value)
    assert "private-token" not in str(caught.value)
    assert "example.invalid" not in str(caught.value)
    assert attempts == [("report-1", "Bearer private-token")]
    assert len(connections) == 1 and connections[0].closed


def test_507_backoff_grows_to_four_hours_and_preserves_order(tmp_path, monkeypatch):
    clock, settle = _threads_and_clock(monkeypatch)
    destination = _destination()
    outbox = diagnostics.DiagnosticOutbox(tmp_path / "pending")
    identifiers = _queued(outbox, destination, 2)
    intervals = [1800, 3600, 7200, 14_400, 14_400]
    attempts, connections = _transport(monkeypatch, [507] * len(intervals) + [201, 201])
    reporter = diagnostics.DiagnosticReporter(
        lambda: destination, outbox,
        diagnostics.DiagnosticSender(outbox, post=pinned_http.post_diagnostics),
    )
    try:
        reporter.update(destination)
        settle()
        assert attempts == [(identifiers[0], "Bearer first-token")]
        for index, interval in enumerate(intervals):
            for _ in range(10):
                reporter.pulse()
                settle()
            clock[0] += interval - 1
            reporter.pulse()
            settle()
            assert len(attempts) == index + 1
            assert _pending_ids(outbox, destination) == identifiers
            clock[0] += 1
            reporter.pulse()
            settle()
            expected_attempts = index + 2
            if index == len(intervals) - 1:
                expected_attempts += 1  # Both queued reports succeed on recovery.
            assert len(attempts) == expected_attempts
        assert [report_id for report_id, _ in attempts] == [
            identifiers[0], identifiers[0], identifiers[0], identifiers[0],
            identifiers[0], identifiers[0], identifiers[1],
        ]
        assert _pending_ids(outbox, destination) == []
        assert all(connection.closed for connection in connections)
        reporter.pulse()
        settle()
        assert len(attempts) == len(intervals) + len(identifiers)
    finally:
        reporter.close()
        settle()


def test_401_waits_fifteen_minutes_but_new_token_retries_immediately(tmp_path, monkeypatch):
    clock, settle = _threads_and_clock(monkeypatch)
    destination = _destination()
    outbox = diagnostics.DiagnosticOutbox(tmp_path / "pending")
    identifiers = _queued(outbox, destination, 2)
    attempts, _connections = _transport(monkeypatch, [401, 401, 201, 201])
    reporter = diagnostics.DiagnosticReporter(
        lambda: destination, outbox,
        diagnostics.DiagnosticSender(outbox, post=pinned_http.post_diagnostics),
    )
    try:
        reporter.update(destination)
        settle()
        clock[0] += 899
        reporter.pulse()
        settle()
        reporter.update(destination)
        settle()
        assert attempts == [(identifiers[0], "Bearer first-token")]
        assert _pending_ids(outbox, destination) == identifiers

        clock[0] += 1
        reporter.pulse()
        settle()
        assert attempts == [(identifiers[0], "Bearer first-token")] * 2
        assert _pending_ids(outbox, destination) == identifiers

        clock[0] += 1
        renewed = replace(destination, token="renewed-token")
        reporter.update(renewed)
        settle()
        assert attempts == [
            (identifiers[0], "Bearer first-token"),
            (identifiers[0], "Bearer first-token"),
            (identifiers[0], "Bearer renewed-token"),
            (identifiers[1], "Bearer renewed-token"),
        ]
        assert _pending_ids(outbox, renewed) == []
        reporter.pulse()
        settle()
        assert len(attempts) == 4
    finally:
        reporter.close()
        settle()


def test_disconnect_backoff_caps_at_fifteen_minutes_and_resets_after_success(
    tmp_path, monkeypatch,
):
    clock, settle = _threads_and_clock(monkeypatch)
    destination = _destination()
    outbox = diagnostics.DiagnosticOutbox(tmp_path / "pending")
    first_id = _queued(outbox, destination, 1)[0]
    intervals = [60, 120, 240, 480, 900, 900]
    attempts, _connections = _transport(
        monkeypatch, ["disconnect"] * len(intervals) + [201, "disconnect", 201],
    )
    reporter = diagnostics.DiagnosticReporter(
        lambda: destination, outbox,
        diagnostics.DiagnosticSender(outbox, post=pinned_http.post_diagnostics),
    )
    try:
        reporter.update(destination)
        settle()
        for index, interval in enumerate(intervals):
            clock[0] += interval - 1
            reporter.pulse()
            settle()
            assert len(attempts) == index + 1
            assert _pending_ids(outbox, destination) == [first_id]
            clock[0] += 1
            reporter.pulse()
            settle()
        assert len(attempts) == len(intervals) + 1
        assert _pending_ids(outbox, destination) == []

        second_id = _queued(outbox, destination, 1)[0]
        reporter.pulse()
        settle()
        assert attempts[-1][0] == second_id
        clock[0] += 59
        reporter.pulse()
        settle()
        assert len(attempts) == len(intervals) + 2
        assert _pending_ids(outbox, destination) == [second_id]
        clock[0] += 1
        reporter.pulse()
        settle()
        assert attempts[-1][0] == second_id
        assert len(attempts) == len(intervals) + 3
        assert _pending_ids(outbox, destination) == []
        reporter.pulse()
        settle()
        assert len(attempts) == len(intervals) + 3
    finally:
        reporter.close()
        settle()


def test_delivery_callback_can_queue_and_pulse_without_duplicate_or_deadlock(
    tmp_path, monkeypatch,
):
    finished = threading.Event()

    workers = []

    class ObservedThread(threading.Thread):
        def __init__(self, **kwargs):
            super().__init__(**kwargs)
            workers.append(self)

        def run(self):
            try:
                super().run()
            finally:
                finished.set()

    monkeypatch.setattr(
        diagnostics,
        "threading",
        SimpleNamespace(Lock=threading.Lock, RLock=threading.RLock,
                        Event=threading.Event, current_thread=threading.current_thread,
                        Thread=ObservedThread),
    )
    destination = _destination()
    outbox = diagnostics.DiagnosticOutbox(tmp_path / "pending")
    first_id = _queued(outbox, destination, 1)[0]
    sent: list[str] = []
    delivered: list[str] = []
    second_id: list[str] = []

    def post(_url, _pin, _token, payload, _stopped=None):
        sent.append(payload["id"])
        return payload["id"]

    reporter = diagnostics.DiagnosticReporter(
        lambda: destination, outbox,
        diagnostics.DiagnosticSender(outbox, post=post),
    )

    def on_delivered(report_id: str) -> None:
        delivered.append(report_id)
        if report_id == first_id:
            second_id.append(outbox.enqueue(destination, "queued-from-callback"))
            reporter.pulse()

    reporter.set_delivery_callback(on_delivered)
    try:
        reporter.update(destination)
        assert finished.wait(2), "callback pulse left the sender worker blocked"
        assert second_id and sent == delivered == [first_id, second_id[0]]
        assert _pending_ids(outbox, destination) == []
        reporter.pulse()
        assert sent == [first_id, second_id[0]]
    finally:
        reporter.close()
        for worker in workers:
            worker.join(timeout=2)
            assert not worker.is_alive(), "callback diagnostic worker remained live"
