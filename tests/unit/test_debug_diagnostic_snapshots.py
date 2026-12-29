"""DEBUG snapshots require current consent and survive transport interruptions."""

from __future__ import annotations

import json
import logging
from dataclasses import replace
from types import SimpleNamespace

from mediadl.services import diagnostics
from tests.unit.diagnostic_helpers import collection_finished


def destination(server_id="A", *, debug=True, consent=True, online=True):
    return diagnostics.Destination(
        server_id=server_id,
        url=f"wss://{server_id.lower()}.example/watch/ws",
        fingerprint="sha256:" + server_id * 64,
        token=f"token-{server_id}",
        consent=consent, connected=online,
        debug_logs=debug,
    )


def reporter_with_queue(tmp_path, monkeypatch, initial):
    clock = [1_000.0]
    monkeypatch.setattr(diagnostics, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    bound = [initial]
    outbox = diagnostics.DiagnosticOutbox(tmp_path / "pending")
    reporter = diagnostics.DiagnosticReporter(lambda: bound[0], outbox)
    monkeypatch.setattr(reporter, "flush_soon", lambda: None)
    reporter.update(initial)
    collection_finished(reporter)
    return reporter, outbox, bound, clock


def test_snapshot_needs_debug_and_separate_server_consent_without_join(tmp_path, monkeypatch):
    initial = destination(debug=False)
    reporter, outbox, bound, clock = reporter_with_queue(tmp_path, monkeypatch, initial)
    try:
        for blocked in (
            initial,
            destination(consent=False),
        ):
            bound[0] = blocked
            reporter.update(blocked)
            assert reporter.snapshot_if_due(now=1_000) == ""
        assert not outbox.root.exists()

        offline = destination(online=False)
        bound[0] = offline
        reporter.update(offline)
        collection_finished(reporter)
        assert not offline.ready
        assert len(outbox.pending(offline)) == 1

        allowed = destination()
        bound[0] = allowed
        reporter.update(allowed)
        assert not allowed.in_room
        assert allowed.ready
        assert reporter.snapshot_if_due(now=clock[0]) == ""
        assert len(outbox.pending(allowed)) == 1
    finally:
        reporter.close()


def test_snapshots_are_masked_small_and_rate_limited(tmp_path, monkeypatch):
    logs = tmp_path / "logs"
    logs.mkdir()
    (logs / "mda.log").write_text(
        ("https://example.invalid/private?token=secret-url password=rainbow\n" * 4_000),
        encoding="utf-8",
    )
    monkeypatch.setattr(diagnostics.paths, "logs_dir", lambda: logs)
    allowed = destination()
    reporter, outbox, _bound, clock = reporter_with_queue(tmp_path, monkeypatch, allowed)
    try:
        packet_path, payload = outbox.pending(allowed)[0]
        first = payload["id"]
        assert payload["error"] == diagnostics.DEBUG_SNAPSHOT_MARKER
        assert payload["traceback"] == ""
        assert payload["log_tail"]
        encoded = json.dumps(payload, ensure_ascii=False)
        assert "secret-url" not in encoded
        assert "rainbow" not in encoded
        assert "/private" not in encoded
        assert packet_path.stat().st_size <= diagnostics.MAX_PACKET_BYTES

        interval = diagnostics.DEBUG_SNAPSHOT_INTERVAL_SECONDS
        assert interval > 0
        assert reporter.snapshot_if_due(now=clock[0] + interval - 1) == ""
        second = reporter.snapshot_if_due(now=clock[0] + interval)
        collection_finished(reporter)
        assert second and second != first
        assert len(outbox.pending(allowed)) == 2
    finally:
        reporter.close()


def test_error_in_debug_creates_one_urgent_snapshot_without_error_packet(
    tmp_path, monkeypatch,
):
    allowed = destination()
    reporter, outbox, _bound, _clock = reporter_with_queue(tmp_path, monkeypatch, allowed)
    try:
        assert len(outbox.pending(allowed)) == 1
        logging.getLogger("test.debug.snapshot").error("failed password=secret")
        collection_finished(reporter)
        packets = [payload for _path, payload in outbox.pending(allowed)]
        assert len(packets) == 2
        assert all(payload["error"] == diagnostics.DEBUG_SNAPSHOT_MARKER
                   and payload["traceback"] == ""
                   for payload in packets)
        logging.getLogger("test.debug.snapshot").error("second failure")
        collection_finished(reporter)
        assert len(outbox.pending(allowed)) == 2
    finally:
        reporter.close()


def test_info_stops_new_snapshots_but_preserves_pending_for_retry(tmp_path, monkeypatch):
    allowed = destination()
    reporter, outbox, bound, clock = reporter_with_queue(tmp_path, monkeypatch, allowed)
    try:
        assert len(outbox.pending(allowed)) == 1
        bound[0] = replace(allowed, debug_logs=False)
        reporter.update(bound[0])
        assert reporter.snapshot_if_due(now=10_000_000) == ""
        assert len(outbox.pending(allowed)) == 1
        logging.getLogger("test.info.error").error("ordinary failure")
        collection_finished(reporter)
        pending = [payload for _path, payload in outbox.pending(allowed)]
        assert len(pending) == 2
        assert sorted(payload["error"] for payload in pending) == [
            diagnostics.DEBUG_SNAPSHOT_MARKER, "ordinary failure",
        ]
    finally:
        reporter.close()

    calls = []
    attempts = [0]

    def post(url, _fingerprint, _token, payload, _stopped=None):
        calls.append(url)
        attempts[0] += 1
        if attempts[0] == 1:
            raise OSError("offline")
        return payload["id"]

    sender = diagnostics.DiagnosticSender(outbox, post=post)
    assert sender.flush(bound[0]) == 0
    assert len(outbox.pending(allowed)) == 2
    assert sender.flush(bound[0]) == 0
    clock[0] += diagnostics.NETWORK_RETRY_SECONDS
    assert sender.flush(bound[0]) == 2
    assert calls == [allowed.url] * 3
    assert not outbox.pending(allowed)


def test_sleep_keeps_pending_snapshot_and_resume_can_send_it(tmp_path, monkeypatch):
    allowed = destination()
    reporter, outbox, bound, clock = reporter_with_queue(tmp_path, monkeypatch, allowed)
    try:
        report_id = outbox.pending(allowed)[0][1]["id"]
        bound[0] = destination(online=False)
        reporter.update(bound[0])
        clock[0] += diagnostics.DEBUG_SNAPSHOT_INTERVAL_SECONDS
        second_id = reporter.snapshot_if_due(now=clock[0])
        collection_finished(reporter)
        assert second_id and second_id != report_id
        assert len(outbox.pending(allowed)) == 2

        bound[0] = allowed
        reporter.update(allowed)
        posted = []
        sender = diagnostics.DiagnosticSender(
            outbox, post=lambda url, _pin, _token, payload, _stopped=None:
            posted.append((url, payload["id"])) or payload["id"],
        )
        assert sender.flush(allowed) == 2
        assert posted == [(allowed.url, report_id), (allowed.url, second_id)]
    finally:
        reporter.close()


def test_server_switch_and_revocation_never_send_a_snapshot_to_b(tmp_path, monkeypatch):
    a = destination("A")
    b = destination("B")
    reporter, outbox, bound, clock = reporter_with_queue(tmp_path, monkeypatch, a)
    sent = []
    sender = diagnostics.DiagnosticSender(
        outbox, post=lambda url, _pin, _token, payload, _stopped=None:
        sent.append((url, payload["id"])) or payload["id"],
    )
    try:
        a_id = outbox.pending(a)[0][1]["id"]
        clock[0] += 1
        bound[0] = b
        reporter.update(b)
        collection_finished(reporter)
        b_id = outbox.pending(b)[0][1]["id"]
        assert b_id and b_id != a_id
        assert sender.flush(b) == 1
        assert sent == [(b.url, b_id)]
        assert len(outbox.pending(a)) == 1

        reporter.revoke("A")
        collection_finished(reporter)
        assert not outbox.pending(a)
        bound[0] = replace(a, consent=False)
        reporter.update(bound[0])
        assert reporter.snapshot_if_due(now=10_000_000) == ""
    finally:
        reporter.close()


def test_saved_snapshots_survive_restart_and_flush_in_bounded_batches(
    tmp_path, monkeypatch,
):
    offline = destination(online=False)
    reporter, outbox, _bound, clock = reporter_with_queue(tmp_path, monkeypatch, offline)
    try:
        for _ in range(diagnostics.MAX_FLUSH_REPORTS + 1):
            clock[0] += diagnostics.DEBUG_SNAPSHOT_INTERVAL_SECONDS
            assert reporter.snapshot_if_due(now=clock[0])
            collection_finished(reporter)
        identifiers = [payload["id"] for _path, payload in outbox.pending(offline)]
        assert len(identifiers) == diagnostics.MAX_FLUSH_REPORTS + 2
    finally:
        reporter.close()

    # Новый процесс увидит файлы с диска, даже если уровень уже INFO.
    reopened = diagnostics.DiagnosticOutbox(outbox.root)
    online_info = destination(debug=False)
    assert [payload["id"] for _path, payload in reopened.pending(online_info)] == identifiers
    posted = []
    sender = diagnostics.DiagnosticSender(
        reopened,
        post=lambda _url, _pin, _token, payload, _stopped=None: posted.append(payload["id"])
        or payload["id"],
    )
    assert sender.flush(online_info) == diagnostics.MAX_FLUSH_REPORTS
    assert posted == identifiers[:diagnostics.MAX_FLUSH_REPORTS]
    assert [payload["id"] for _path, payload in reopened.pending(online_info)] == (
        identifiers[diagnostics.MAX_FLUSH_REPORTS:]
    )
    assert sender.flush(online_info) == 2
    assert not reopened.pending(online_info)
