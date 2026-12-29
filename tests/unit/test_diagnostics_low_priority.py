"""Diagnostic snapshots yield network bandwidth to downloads and playback."""

from __future__ import annotations

import os
import threading
from types import SimpleNamespace

from mediadl.services import diagnostics
from tests.unit.diagnostic_helpers import collection_finished


def _destination(*, debug: bool = True) -> diagnostics.Destination:
    return diagnostics.Destination(
        server_id="server-a", url="wss://a.example/watch/ws", fingerprint="pin-a",
        token="live-token", consent=True, connected=True, debug_logs=debug,
    )


def _run_threads_inline(monkeypatch) -> None:
    # Thread.start must return without executing target under the owner's lock.
    # Keep real native threads and wait only after flush_soon released its lock.
    native_init = diagnostics.DiagnosticReporter.__init__
    native_flush = diagnostics.DiagnosticReporter.flush_soon

    def initialize(owner, *args, **kwargs):
        native_init(owner, *args, **kwargs)

        def pause(seconds):
            diagnostics.time.sleep(seconds)
            return owner._stopping.is_set()

        monkeypatch.setattr(owner._stopping, "wait", pause)

    def flush(owner):
        native_flush(owner)
        for worker in list(owner._threads):
            if worker.name == "mda-diagnostics" and worker is not threading.current_thread():
                worker.join(timeout=1)
                assert not worker.is_alive()

    monkeypatch.setattr(diagnostics.DiagnosticReporter, "__init__", initialize)
    monkeypatch.setattr(diagnostics.DiagnosticReporter, "flush_soon", flush)


def test_busy_app_keeps_debug_snapshots_locally_until_idle(tmp_path, monkeypatch):
    _run_threads_inline(monkeypatch)
    destination = _destination()
    outbox = diagnostics.DiagnosticOutbox(tmp_path / "pending")
    sent = []
    sender = diagnostics.DiagnosticSender(
        outbox,
        post=lambda _url, _pin, _token, payload, _stopped=None: sent.append(payload["id"])
        or payload["id"],
    )
    reporter = diagnostics.DiagnosticReporter(lambda: destination, outbox, sender)
    busy = [True]
    try:
        reporter.set_send_allowed(lambda: not busy[0])
        reporter.update(destination)
        collection_finished(reporter)
        assert len(outbox.pending(destination)) == 1
        assert reporter.capture("unexpected failure")
        collection_finished(reporter)
        assert len(outbox.pending(destination)) == 2
        reporter.pulse()
        assert sent == []

        busy[0] = False
        reporter.pulse()
        assert len(sent) == 2
        assert not outbox.pending(destination)
    finally:
        reporter.close()


def test_new_activity_stops_flush_between_packets(tmp_path, monkeypatch):
    _run_threads_inline(monkeypatch)
    destination = _destination(debug=False)
    outbox = diagnostics.DiagnosticOutbox(tmp_path / "pending")
    identifiers = [outbox.enqueue(destination, str(i)) for i in range(3)]
    assert all(identifiers)
    busy = [True]
    sent = []
    delivered = []

    def post(_url, _pin, _token, payload, _stopped=None):
        sent.append(payload["id"])
        busy[0] = True
        return payload["id"]

    reporter = diagnostics.DiagnosticReporter(
        lambda: destination, outbox,
        diagnostics.DiagnosticSender(outbox, post=post),
    )
    reporter.set_delivery_callback(delivered.append)
    try:
        reporter.set_send_allowed(lambda: not busy[0])
        reporter.update(destination)
        assert sent == []
        busy[0] = False
        reporter.pulse()
        assert sent == identifiers[:1]
        assert [payload["id"] for _path, payload in outbox.pending(destination)] == (
            identifiers[1:]
        )
        assert delivered == identifiers[:1]

        busy[0] = False
        reporter.pulse()
        assert sent == identifiers[:2]
        assert delivered == identifiers[:2]
        assert [payload["id"] for _path, payload in outbox.pending(destination)] == identifiers[2:]
    finally:
        reporter.close()


def test_backlog_drains_without_external_pulse_in_spaced_batches(tmp_path, monkeypatch):
    _run_threads_inline(monkeypatch)
    destination = _destination(debug=False)
    outbox = diagnostics.DiagnosticOutbox(tmp_path / "pending")
    identifiers = [outbox.enqueue(destination, str(i)) for i in range(9)]
    pauses = []
    monkeypatch.setattr(diagnostics.time, "sleep", pauses.append)
    sent = []
    sender = diagnostics.DiagnosticSender(
        outbox,
        post=lambda _url, _pin, _token, payload, _stopped=None: sent.append(payload["id"])
        or payload["id"],
    )
    reporter = diagnostics.DiagnosticReporter(lambda: destination, outbox, sender)
    try:
        reporter.update(destination)
        assert sent == identifiers
        assert pauses == [10.0, 10.0]
        assert not outbox.pending(destination)
    finally:
        reporter.close()


def test_backlog_wait_yields_to_new_activity_before_next_batch(tmp_path, monkeypatch):
    _run_threads_inline(monkeypatch)
    destination = _destination(debug=False)
    outbox = diagnostics.DiagnosticOutbox(tmp_path / "pending")
    identifiers = [outbox.enqueue(destination, str(i)) for i in range(9)]
    busy = [False]
    pauses = []

    def sleep(seconds):
        pauses.append(seconds)
        if len(pauses) == 1:
            busy[0] = True

    monkeypatch.setattr(diagnostics.time, "sleep", sleep)
    sent = []
    sender = diagnostics.DiagnosticSender(
        outbox,
        post=lambda _url, _pin, _token, payload, _stopped=None: sent.append(payload["id"])
        or payload["id"],
    )
    reporter = diagnostics.DiagnosticReporter(lambda: destination, outbox, sender)
    try:
        reporter.set_send_allowed(lambda: not busy[0])
        reporter.update(destination)
        assert sent == identifiers[:4]
        assert pauses == [10.0]
        assert [payload["id"] for _path, payload in outbox.pending(destination)] == (
            identifiers[4:]
        )

        busy[0] = False
        reporter.flush_soon()
        assert sent == identifiers
        assert pauses == [10.0, 10.0]
        assert not outbox.pending(destination)
    finally:
        reporter.close()


def test_backlog_transport_failure_waits_for_next_trigger(tmp_path, monkeypatch):
    _run_threads_inline(monkeypatch)
    destination = _destination(debug=False)
    outbox = diagnostics.DiagnosticOutbox(tmp_path / "pending")
    identifiers = [outbox.enqueue(destination, str(i)) for i in range(9)]
    expected_order = [*identifiers[:6], *reversed(identifiers[6:])]
    for rank, report_id in enumerate(expected_order):
        stamp = 1_700_000_000 + rank
        os.utime(outbox.root / f"{report_id}.json", (stamp, stamp))
    pauses = []
    clock = [1_000.0]
    monkeypatch.setattr(
        diagnostics, "time",
        SimpleNamespace(monotonic=lambda: clock[0], sleep=pauses.append),
    )
    sent = []
    failed = [False]

    def post(_url, _pin, _token, payload, _stopped=None):
        if payload["id"] == identifiers[4] and not failed[0]:
            failed[0] = True
            raise OSError("offline")
        sent.append(payload["id"])
        return payload["id"]

    reporter = diagnostics.DiagnosticReporter(
        lambda: destination, outbox,
        diagnostics.DiagnosticSender(outbox, post=post),
    )
    try:
        reporter.update(destination)
        assert sent == identifiers[:4]
        assert pauses == [10.0]
        assert len(outbox.pending(destination)) == 5

        reporter.pulse()
        assert sent == identifiers[:4]
        assert len(outbox.pending(destination)) == 5
        clock[0] += diagnostics.NETWORK_RETRY_SECONDS
        reporter.pulse()
        assert sent == expected_order
        assert pauses == [10.0, 10.0]
    finally:
        reporter.close()
