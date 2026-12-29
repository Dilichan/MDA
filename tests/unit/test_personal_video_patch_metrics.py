"""Числовые метрики PATCH без адресов и данных личного видео."""

from __future__ import annotations

import logging
import re

import pytest
from PySide6.QtCore import QCoreApplication
from PySide6.QtNetwork import QNetworkReply

from mediadl.watch import personal_video
from mediadl.watch.personal_video import PersonalVideoPublisher
from tests.qt_http_reply import BufferedReply as _Reply


class _Manager:
    def __init__(self, reply: _Reply) -> None:
        self.reply = reply
        self.requests = []

    def sendCustomRequest(self, request, verb, device):
        self.requests.append((request, verb, device))
        return self.reply


@pytest.mark.parametrize(
    ("status", "error", "payload", "sent", "expected_status"),
    [
        (200, QNetworkReply.NetworkError.NoError,
         b'{"url":"https://example.test/media/ready","title":"ready"}', 15, 200),
        (503, QNetworkReply.NetworkError.InternalServerError,
         b'{"error":"server busy"}', 7, 503),
        (None, QNetworkReply.NetworkError.TimeoutError, b"", 7, 0),
    ],
)
def test_patch_start_and_end_report_numbers_without_private_context(
    tmp_path, caplog, status, error, payload, sent, expected_status,
) -> None:
    QCoreApplication.instance() or QCoreApplication([])
    prepared = tmp_path / "PRIVATE_FILENAME.mp4"
    prepared.write_bytes(b"0123456789abcdefghij")
    reply = _Reply(status, error, payload)
    manager = _Manager(reply)
    publisher = PersonalVideoPublisher(None, None)
    publisher._manager = manager
    publisher._prepared = prepared
    publisher._temporary = False
    publisher._upload_url = (
        "https://PRIVATE_HOST/upload?token=PRIVATE_QUERY&room=PRIVATE_ROOM"
    )
    publisher._token = "PRIVATE_TOKEN"
    publisher._upload_item = "PRIVATE_ITEM"
    publisher._upload_size = 20
    publisher._upload_started = 1.0

    with caplog.at_level(logging.INFO, logger="mediadl.watch.personal_video"):
        publisher._send_piece(5)
        reply.uploadProgress.emit(sent, 15)
        reply.uploadProgress.emit(max(0, sent - 2), 15)
        reply.finished.emit()

    metrics = [record.getMessage() for record in caplog.records
               if record.name == "mediadl.watch.personal_video"
               and record.getMessage().startswith("upload_patch_")]
    assert len(metrics) == 2, metrics
    assert metrics[0] == "upload_patch_start offset=5 size=15"
    assert metrics[1].startswith(
        f"upload_patch_end offset=5 size=15 sent={sent} "
    )
    assert re.search(
        rf"\belapsed_ms=\d+ status={expected_status} error={error.value}$",
        metrics[1],
    )
    assert manager.requests[0][1] == b"PATCH"
    for forbidden in (
        "PRIVATE_HOST", "PRIVATE_QUERY", "PRIVATE_ROOM", "PRIVATE_TOKEN",
        "PRIVATE_FILENAME", "PRIVATE_ITEM", str(prepared),
    ):
        assert all(forbidden not in metric for metric in metrics)
    publisher.cleanup()


def test_paused_patch_reports_partial_bytes_without_logging_context(tmp_path, caplog) -> None:
    QCoreApplication.instance() or QCoreApplication([])
    prepared = tmp_path / "PRIVATE_FILENAME.mp4"
    prepared.write_bytes(b"0123456789")
    reply = _Reply(None, QNetworkReply.NetworkError.OperationCanceledError, b"")
    publisher = PersonalVideoPublisher(None, None)
    publisher._manager = _Manager(reply)
    publisher._prepared = prepared
    publisher._upload_url = "https://PRIVATE_HOST/upload?room=PRIVATE_ROOM"
    publisher._token = "PRIVATE_TOKEN"
    publisher._upload_size = 10

    with caplog.at_level(logging.INFO, logger="mediadl.watch.personal_video"):
        publisher._send_piece(0)
        reply.uploadProgress.emit(3, 10)
        publisher.pause_network()

    metrics = [record.getMessage() for record in caplog.records
               if record.getMessage().startswith("upload_patch_")]
    assert metrics[0] == "upload_patch_start offset=0 size=10"
    assert re.fullmatch(
        r"upload_patch_abort offset=0 size=10 sent=3 elapsed_ms=\d+", metrics[1]
    )
    assert len(metrics) == 2
    assert all("PRIVATE_" not in metric for metric in metrics)
    publisher.cleanup()


def test_final_ack_guard_needs_complete_patch_and_survives_network_abort_until_cancel(
    tmp_path, monkeypatch,
) -> None:
    QCoreApplication.instance() or QCoreApplication([])
    prepared = tmp_path / "video.mp4"
    prepared.write_bytes(b"0123456789abcdefghij")
    publisher = PersonalVideoPublisher(None, None)
    publisher._prepared = prepared
    publisher._upload_url = "https://example.test/upload"
    publisher._upload_size = 20
    monkeypatch.setattr(personal_video.protocol, "UPLOAD_PIECE_BYTES", 6)

    first = _Reply(None, QNetworkReply.NetworkError.NoError, b"")
    publisher._manager = _Manager(first)
    publisher._send_piece(0)
    first.uploadProgress.emit(6, 6)
    assert publisher.awaiting_final_reply is False
    publisher.pause_network()

    last = _Reply(None, QNetworkReply.NetworkError.NoError, b"")
    publisher._manager = _Manager(last)
    publisher._send_piece(14)
    assert publisher.awaiting_final_reply is False
    last.uploadProgress.emit(5, 6)
    assert publisher.awaiting_final_reply is False
    last.uploadProgress.emit(6, 6)
    assert publisher.awaiting_final_reply is True
    publisher.pause_network()
    assert publisher.awaiting_final_reply is True
    publisher.cancel()
    assert publisher.awaiting_final_reply is False
    publisher.cleanup()


def test_final_ack_guard_recognizes_qfile_advanced_before_progress_signal(tmp_path) -> None:
    QCoreApplication.instance() or QCoreApplication([])
    prepared = tmp_path / "video.mp4"
    prepared.write_bytes(b"0123456789")
    publisher = PersonalVideoPublisher(None, None)
    publisher._prepared = prepared
    publisher._upload_url = "https://example.test/upload"
    publisher._upload_size = 10
    publisher._manager = _Manager(_Reply(None, QNetworkReply.NetworkError.NoError, b""))

    publisher._send_piece(0)
    assert publisher.awaiting_final_reply is False
    assert publisher._file is not None
    assert publisher._file.seek(10)
    assert publisher.awaiting_final_reply is True
    publisher.pause_network()
    publisher.cleanup()
