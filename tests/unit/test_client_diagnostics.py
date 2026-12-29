"""Client diagnostics keep consent, packets, and transport tied to one server."""

from __future__ import annotations

import json
import logging
import urllib.request
from dataclasses import replace

import pytest

from mediadl.config.settings import ServerEntry
from mediadl.downloader.exceptions import DownloadError
from mediadl.services import diagnostics
from mediadl.watch import pinned_http, protocol
from tests.unit.diagnostic_helpers import DiagnosticResponse, collection_finished
from tests.unit.test_diagnostic_post_transport import _Peer
from tests.unit.test_pinned_http import certificate  # noqa: F401


def _destination(server_id="A", *, consent=True, ready=True):
    return diagnostics.Destination(
        server_id=server_id,
        url=f"wss://{server_id.lower()}.example/watch/ws",
        fingerprint="sha256:" + server_id * 64,
        token=f"token-{server_id}",
        consent=consent,
        connected=ready,
        in_room=ready,
    )


def _payload(outbox, destination):
    pending = outbox.pending(destination)
    assert len(pending) == 1
    return pending[0][1]


def test_consent_is_off_by_default_and_absence_never_creates_packet(tmp_path):
    assert not ServerEntry().diagnostics_consent
    destination = _destination(consent=False)
    assert not destination.ready
    outbox = diagnostics.DiagnosticOutbox(tmp_path / "pending")
    assert outbox.enqueue(destination, "error") == ""
    assert not outbox.root.exists()


def test_a_packet_stays_with_its_server_and_revocation_erases_only_a(tmp_path):
    outbox = diagnostics.DiagnosticOutbox(tmp_path / "pending")
    a = _destination("A")
    b = _destination("B")
    a_id = outbox.enqueue(a, "A broke")
    b_id = outbox.enqueue(b, "B broke")
    sent = []
    sender = diagnostics.DiagnosticSender(outbox, post=lambda *args: sent.append(args) or args[3]["id"])
    reporter = diagnostics.DiagnosticReporter(lambda: a, outbox, sender)
    try:
        reporter.revoke("A")
        collection_finished(reporter)
        assert not outbox.pending(a)
        assert not list(outbox.root.glob(f"{a_id}.json"))
        assert _payload(outbox, b)["id"] == b_id
        assert sender.flush(b) == 1
        assert [call[0] for call in sent] == [b.url]
        assert b_id not in [path.stem for path in outbox.root.glob("*.json")]
    finally:
        reporter.close()


def test_action_ids_are_allowlisted_and_packet_secrets_are_sanitized(tmp_path, monkeypatch):
    logs = tmp_path / "logs"
    logs.mkdir()
    (logs / "mda.log").write_text(
        "password=rainbow https://example.invalid/private?token=sensitive-url-token\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(diagnostics.paths, "logs_dir", lambda: logs)
    with diagnostics._actions_lock:
        diagnostics._actions.clear()
    diagnostics.record_action("watch.play")
    diagnostics.record_action("watch.play https://example.invalid/private")
    diagnostics.record_action("password=rainbow")
    destination = _destination()
    outbox = diagnostics.DiagnosticOutbox(tmp_path / "pending")
    outbox.enqueue(
        destination,
        "Failed at https://example.invalid/private?token=sensitive-url-token password=rainbow",
        "Traceback: Authorization: Bearer private-token-value password=rainbow",
    )
    payload = _payload(outbox, destination)
    text = json.dumps(payload, ensure_ascii=False)
    assert payload["actions"] == ["watch.play"]
    assert payload["protocol"] == protocol.PROTOCOL_VERSION
    assert payload["error"] and payload["traceback"] and payload["log_tail"]
    for secret in ("rainbow", "sensitive-url-token", "private-token-value", "/private"):
        assert secret not in text


def test_reporter_captures_error_and_traceback_only_while_consented(tmp_path):
    outbox = diagnostics.DiagnosticOutbox(tmp_path / "pending")
    binding = [_destination(consent=False, ready=False)]
    reporter = diagnostics.DiagnosticReporter(lambda: binding[0], outbox)
    logger = logging.getLogger("test.diagnostics.capture")
    try:
        logger.error("first-error")
        assert not outbox.root.exists()
        binding[0] = _destination(ready=False)
        try:
            raise RuntimeError("password=trace-secret")
        except RuntimeError:
            logger.exception("second-error")
        collection_finished(reporter)
        payload = _payload(outbox, binding[0])
        assert payload["error"] == "second-error"
        assert "RuntimeError" in payload["traceback"]
        assert "trace-secret" not in json.dumps(payload)
    finally:
        reporter.close()
    logger.error("after-close")
    assert len(list(outbox.root.glob("*.json"))) == 1


def test_queue_limits_and_failed_write_preserves_previous_packets(tmp_path, monkeypatch):
    outbox = diagnostics.DiagnosticOutbox(tmp_path / "pending")
    destination = _destination()
    monkeypatch.setattr(diagnostics, "MAX_PENDING_REPORTS", 2)
    ids = [outbox.enqueue(destination, f"error-{index}") for index in range(3)]
    assert len(outbox.pending(destination)) == 2
    assert ids[0] not in [path.stem for path in outbox.root.glob("*.json")]
    before = {path.name: path.read_bytes() for path in outbox.root.glob("*.json")}

    def fail_fsync(_fd):
        raise OSError("disk failed")

    monkeypatch.setattr(diagnostics.os, "fsync", fail_fsync)
    with pytest.raises(OSError):
        outbox.enqueue(destination, "new-error")
    after = {path.name: path.read_bytes() for path in outbox.root.glob("*.json")}
    assert after == before, "failed enqueue discarded older reports before committing a replacement"
    assert not list(outbox.root.glob("*.part"))


def test_queue_byte_limit_evicts_oldest_only_after_successful_replacement(tmp_path, monkeypatch):
    outbox = diagnostics.DiagnosticOutbox(tmp_path / "pending")
    destination = _destination()
    first = outbox.enqueue(destination, "first")
    size = (outbox.root / f"{first}.json").stat().st_size
    monkeypatch.setattr(diagnostics, "MAX_PENDING_BYTES", size + 10)
    second = outbox.enqueue(destination, "second")
    assert len(outbox.pending(destination)) == 1
    assert (outbox.root / f"{second}.json").exists()
    assert not (outbox.root / f"{first}.json").exists()
    assert sum(path.stat().st_size for path in outbox.root.glob("*.json")) <= size + 10


@pytest.mark.parametrize("ack", ["wrong-id", "", None])
def test_sender_keeps_packet_until_exact_ack(tmp_path, ack):
    outbox = diagnostics.DiagnosticOutbox(tmp_path / "pending")
    destination = _destination()
    report_id = outbox.enqueue(destination, "error")
    sender = diagnostics.DiagnosticSender(outbox, post=lambda *_args: ack)
    assert sender.flush(destination) == 0
    assert _payload(outbox, destination)["id"] == report_id


def test_sender_keeps_packet_on_transport_error_or_revoked_permission(tmp_path):
    outbox = diagnostics.DiagnosticOutbox(tmp_path / "pending")
    destination = _destination()
    outbox.enqueue(destination, "error")
    sent = []

    def post(*args):
        sent.append(args)
        raise OSError("connection interrupted")

    sender = diagnostics.DiagnosticSender(outbox, post=post)
    assert sender.flush(destination, allowed=lambda: False) == 0
    assert sent == []
    assert sender.flush(destination) == 0
    assert len(sent) == 1
    assert len(outbox.pending(destination)) == 1


def test_manual_debug_snapshot_waits_in_old_queue_and_survives_restart(tmp_path, monkeypatch):
    logs = tmp_path / "logs"
    logs.mkdir()
    (logs / "mda.log").write_text("upload_patch_end offset=0 size=1024\n", encoding="utf-8")
    monkeypatch.setattr(diagnostics.paths, "logs_dir", lambda: logs)
    offline = replace(_destination(), token="", connected=False, in_room=False,
                      debug_logs=True)
    outbox = diagnostics.DiagnosticOutbox(tmp_path / "pending")
    reporter = diagnostics.DiagnosticReporter(lambda: offline, outbox)
    reporter.set_send_allowed(lambda: False)
    try:
        reporter.update(offline)
        collection_finished(reporter)
        periodic = [payload["id"] for _, payload in outbox.pending(offline)]
        assert len(periodic) == 1
        manual_id = reporter.snapshot_now()
        collection_finished(reporter)
        assert manual_id and manual_id not in periodic
        # A completed manual request starts a fresh packet; concurrent manual
        # requests may coalesce, as exercised by the native resilience scenario.
        assert reporter.snapshot_now() not in ("", manual_id)
        collection_finished(reporter)
        assert all(payload["error"] == diagnostics.DEBUG_SNAPSHOT_MARKER
                   for _, payload in outbox.pending(offline))
    finally:
        reporter.close()

    # The next process can deliver without joining a room. A wrong ack keeps
    # the packet, and only matching IDs remove it from the persisted outbox.
    restarted = diagnostics.DiagnosticOutbox(tmp_path / "pending")
    online = replace(offline, token="new-token", connected=True)
    assert online.ready and not online.in_room
    assert any(payload["id"] == manual_id for _, payload in restarted.pending(online))
    sender = diagnostics.DiagnosticSender(restarted, post=lambda *_args: "wrong-id")
    assert sender.flush(online) == 0
    assert any(payload["id"] == manual_id for _, payload in restarted.pending(online))
    delivered = []
    sender.post = lambda *_args: _args[3]["id"]
    assert sender.flush(online, on_delivered=delivered.append) == 3
    assert manual_id in delivered
    assert restarted.pending(online) == []


@pytest.fixture
def diagnostic_peer(certificate):  # noqa: F811
    peer = _Peer(certificate)
    try:
        yield peer
    finally:
        peer.close()


@pytest.mark.parametrize("scheme", ["ws", "http", "https"])
def test_diagnostic_post_requires_wss_server_url_before_connect(monkeypatch, scheme):
    calls = []
    monkeypatch.setattr(urllib.request.OpenerDirector, "open", lambda *args, **_kwargs: calls.append(args))
    with pytest.raises(DownloadError):
        pinned_http.post_diagnostics(
            f"{scheme}://example.invalid/watch/ws", "fingerprint", "token",
            {"id": "report-1"},
        )
    assert not calls


def test_diagnostic_post_pins_before_request_and_uses_same_origin(monkeypatch, diagnostic_peer):
    peer = diagnostic_peer
    events = []
    native_trusted = pinned_http.servers.certificate_trusted

    def trusted(der, fingerprint):
        assert not peer.lines and not peer.requests, "HTTP bytes preceded the TLS pin check"
        assert fingerprint == peer.fingerprint
        assert native_trusted(der, fingerprint)
        events.append("pinned")
        return True

    monkeypatch.setattr(pinned_http.servers, "certificate_trusted", trusted)
    answer = pinned_http.post_diagnostics(
        peer.address, peer.fingerprint, "token",
        {"id": "report-1", "error": "test"},
    )
    assert answer == "report-1"
    assert events == ["pinned"]
    assert peer.finished.wait(1), "HTTP connection remained live after its response"
    assert len(peer.requests) == 1
    request = peer.requests[0]
    assert request["method"] == "POST" and request["path"] == "/watch/diagnostics"
    assert request["payload"] == {"id": "report-1", "error": "test"}
    assert request["authorization"] == "Bearer token"


def test_wrong_certificate_is_rejected_before_http_post(diagnostic_peer):
    peer = diagnostic_peer
    with pytest.raises(DownloadError):
        pinned_http.post_diagnostics(
            peer.address, "sha256:" + "ab" * 32, "token",
            {"id": "report-1"},
        )
    assert peer.finished.wait(1), "rejected TLS connection remained live"
    assert not peer.lines and not peer.requests


@pytest.mark.parametrize("status,body", [
    (302, b'{"id":"report-1"}'),
    (200, b'{"id":"report-1"}'),
    (201, b'{"id":"another"}'),
    (201, b"invalid-json"),
])
def test_redirect_or_wrong_ack_cannot_confirm_report(monkeypatch, status, body):
    requests = []
    response = DiagnosticResponse(status, body)

    def open_response(_opener, request, *, timeout):
        assert timeout > 0
        requests.append(request)
        return response

    monkeypatch.setattr(urllib.request.OpenerDirector, "open", open_response)
    with pytest.raises(DownloadError):
        pinned_http.post_diagnostics(
            "wss://example.invalid/watch/ws", "fingerprint", "token",
            {"id": "report-1"},
        )
    assert len(requests) == 1, "redirect must not issue a second request"
    assert response.closed
