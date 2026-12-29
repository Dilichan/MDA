"""Actual Qt publisher recovers an ambiguous final ACK through bounded status.

Only HTTP transport is controlled. QFile, reply ownership, signals, timers,
publication worker and shutdown continue through production implementations.
"""

from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest
from PySide6.QtCore import QCoreApplication, QTimer
from PySide6.QtNetwork import QNetworkAccessManager, QNetworkReply

from mediadl.watch import personal_video
from tests.qt_http_reply import BufferedReply


@pytest.fixture
def publisher_type(tmp_path, monkeypatch):
    revision = os.environ.get("MDA_TEST_UPLOAD_REVISION", "")
    if not revision:
        return personal_video.PersonalVideoPublisher
    root = Path(__file__).resolve().parents[2]
    raw = subprocess.run(
        ["git", "show", f"{revision}:src/mediadl/watch/personal_video.py"],
        cwd=root, capture_output=True, check=True,
    ).stdout
    path = tmp_path / "immutable_personal_video.py"
    path.write_bytes(raw)
    spec = importlib.util.spec_from_file_location("mediadl.watch._upload_finalization_baseline", path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, module)
    spec.loader.exec_module(module)
    return module.PersonalVideoPublisher


class Transport(QNetworkAccessManager):
    def __init__(self, parent):
        super().__init__(parent)
        self.requests = []

    def response(self, verb, request, device=None):
        reply = BufferedReply(None)
        reply.setParent(self)
        self.requests.append((verb, request, device, reply))
        return reply

    def get(self, request):
        return self.response("GET", request)

    def post(self, request, device):
        return self.response("POST", request, device)

    def sendCustomRequest(self, request, verb, device=None):
        return self.response(bytes(verb).decode(), request, device)


def complete(reply, status=200, payload=None, error=None):
    from PySide6.QtNetwork import QNetworkRequest

    reply._payload = bytearray(json.dumps(payload or {}).encode())
    reply.setAttribute(QNetworkRequest.Attribute.HttpStatusCodeAttribute, status)
    if error is not None:
        reply.setError(error, "controlled final reply timeout")
    reply.setRawHeader(b"Content-Length", str(len(reply._payload)).encode())
    reply.setFinished(True)
    reply.finished.emit()


@pytest.fixture
def transfer(publisher_type, qtbot, tmp_path):
    folder = tmp_path / "prepared"
    folder.mkdir()
    source = folder / "ready.mp4"
    source.write_bytes(b"prepared-byte-content")
    publisher = publisher_type(None, None)
    publisher._manager = Transport(publisher)
    publisher._prepared = source
    publisher._prepared_size = publisher._upload_size = source.stat().st_size
    publisher._temporary = True
    publisher._token = "test-only-token"
    publisher._upload_url = "https://upload.example.invalid/upload?item=one"
    publisher._upload_item = "one"
    publisher._upload_digest = "a" * 64
    errors, retries, accepted, stages = [], [], [], []
    publisher.failed.connect(errors.append)
    publisher.retryable.connect(lambda: retries.append(True))
    publisher.sent.connect(lambda *args: accepted.append((args, source.is_file())))
    publisher.progress.connect(lambda *_args: stages.append(_args))
    if hasattr(publisher, "verifying"):
        publisher.verifying.connect(lambda: stages.append(("verifying",)))
    yield publisher, source, errors, retries, accepted, stages
    publisher.begin_shutdown()
    qtbot.waitUntil(lambda: publisher.drained, timeout=5000)
    publisher.deleteLater()
    QCoreApplication.processEvents()


def last_patch(publisher):
    publisher._send_piece(0)
    reply = publisher._manager.requests[-1][-1]
    reply.uploadProgress.emit(publisher._upload_size, publisher._upload_size)
    assert publisher.awaiting_final_reply
    return reply


def wait_status(publisher, qtbot):
    qtbot.waitUntil(
        lambda: any(row[0] == "GET" for row in publisher._manager.requests), timeout=2500,
    )
    return [row[-1] for row in publisher._manager.requests if row[0] == "GET"][-1]


@pytest.mark.parametrize("deadline", [False, True], ids=["network-timeout", "ack-deadline"])
def test_all_bytes_then_lost_final_ack_uses_status_without_queue_retry(
    transfer, qtbot, deadline,
):
    publisher, source, errors, retries, accepted, _stages = transfer
    reply = last_patch(publisher)
    if deadline:
        # Trigger the real owned deadline callback, which aborts the reply.
        publisher._reply_bodies[id(reply)].timer.timeout.emit()
    else:
        complete(reply, None, error=QNetworkReply.NetworkError.TimeoutError)
    status = wait_status(publisher, qtbot)
    assert not errors and not retries and not accepted
    assert source.is_file() and publisher.prepared_path == source
    assert [row[0] for row in publisher._manager.requests] == ["PATCH", "GET"]
    complete(status, payload={"url": "https://upload.example.invalid/media/one.mp4", "title": "One"})
    assert accepted == [(("https://upload.example.invalid/media/one.mp4", "One"), True)]
    assert not errors and not retries
    qtbot.waitUntil(lambda: publisher.drained)


def test_verifying_status_never_resends_bytes_and_accepts_url_once(transfer, qtbot):
    publisher, source, errors, retries, accepted, stages = transfer
    reply = last_patch(publisher)
    body = {"state": "verifying", "size": publisher._upload_size, "offset": publisher._upload_size}
    complete(reply, 202, body)
    assert not errors and not retries and source.is_file()
    assert publisher.awaiting_final_reply
    first_status = wait_status(publisher, qtbot)
    complete(first_status, 202, body)
    qtbot.waitUntil(lambda: len(publisher._manager.requests) >= 3, timeout=3500)
    second_status = publisher._manager.requests[-1][-1]
    assert [row[0] for row in publisher._manager.requests] == ["PATCH", "GET", "GET"]
    assert stages.count(("verifying",)) == 1, stages
    complete(second_status, payload={"url": "https://upload.example.invalid/media/one.mp4", "title": "One"})
    assert len(accepted) == 1 and accepted[0][1] is True
    # Late delivery cannot publish twice, restart a poll, or remove a new owner.
    second_status.finished.emit()
    assert len(accepted) == 1 and not errors and not retries
    qtbot.waitUntil(lambda: publisher.drained)


@pytest.mark.parametrize("bad", [
    {"state": "verifying", "offset": 20, "size": 21},
    {"state": "verifying", "offset": 99, "size": 99},
    {"state": "verifying", "offset": True, "size": 21},
])
def test_contradictory_verifying_receipt_is_terminal_not_a_new_upload(transfer, bad):
    publisher, _source, errors, retries, accepted, _stages = transfer
    reply = last_patch(publisher)
    complete(reply, 202, bad)
    assert errors and not retries and not accepted
    assert [row[0] for row in publisher._manager.requests] == ["PATCH"]


def test_cancel_during_verification_aborts_status_and_stops_future_polls(transfer, qtbot):
    publisher, source, errors, retries, accepted, _stages = transfer
    reply = last_patch(publisher)
    complete(reply, 202, {"state": "verifying", "offset": publisher._upload_size,
                          "size": publisher._upload_size})
    status = wait_status(publisher, qtbot)
    publisher.cancel()
    assert status.error() == QNetworkReply.NetworkError.OperationCanceledError
    qtbot.waitUntil(lambda: publisher.drained)
    count = len(publisher._manager.requests)
    assert not source.exists()
    # Force any outstanding timer signal: cancelled generation must remain inert.
    for timer in publisher.findChildren(QTimer):
        if timer.isActive():
            timer.timeout.emit()
    QCoreApplication.processEvents()
    assert len(publisher._manager.requests) == count
    assert not accepted and not errors and not retries


def test_partial_body_timeout_preserves_resume_instead_of_claiming_verification(transfer):
    publisher, source, errors, retries, accepted, _stages = transfer
    publisher._send_piece(0)
    reply = publisher._manager.requests[-1][-1]
    reply.uploadProgress.emit(3, publisher._upload_size)
    complete(reply, None, error=QNetworkReply.NetworkError.TimeoutError)
    assert retries == [True] and not errors and not accepted
    assert source.is_file()
    assert [row[0] for row in publisher._manager.requests] == ["PATCH"]


def test_verification_status_timeout_stays_in_its_owner_until_overall_deadline(transfer, qtbot):
    publisher, source, errors, retries, accepted, _stages = transfer
    reply = last_patch(publisher)
    body = {"state": "verifying", "size": publisher._upload_size, "offset": publisher._upload_size}
    complete(reply, 202, body)
    status = wait_status(publisher, qtbot)
    complete(status, None, error=QNetworkReply.NetworkError.TimeoutError)
    assert publisher.awaiting_final_reply and source.is_file()
    assert not errors and not retries
    qtbot.waitUntil(lambda: len(publisher._manager.requests) == 3, timeout=3500)
    status = publisher._manager.requests[-1][-1]
    publisher._verification_started = time.monotonic() - 1801
    complete(status, 202, body)
    assert len(errors) == 1 and not retries and not accepted
    assert not publisher.awaiting_final_reply
    assert not publisher._verification_poll.isActive()
    assert [row[0] for row in publisher._manager.requests] == ["PATCH", "GET", "GET"]


def test_status_partial_receipt_resumes_only_tail_and_leaves_verification_state(transfer, qtbot):
    publisher, source, errors, retries, accepted, _stages = transfer
    reply = last_patch(publisher)
    complete(reply, None, error=QNetworkReply.NetworkError.TimeoutError)
    status = wait_status(publisher, qtbot)
    complete(status, payload={"offset": 5, "size": publisher._upload_size})
    verb, request, device, _reply = publisher._manager.requests[-1]
    assert [row[0] for row in publisher._manager.requests] == ["PATCH", "GET", "PATCH"]
    assert verb == "PATCH" and bytes(request.rawHeader("Upload-Offset")) == b"5"
    assert device.pos() == 5 and bytes(device.peek(publisher._upload_size)) == source.read_bytes()[5:]
    assert not errors and not retries and not accepted
    assert not publisher._verification_pending
    assert not publisher._verification_poll.isActive()
    assert not publisher.awaiting_final_reply
