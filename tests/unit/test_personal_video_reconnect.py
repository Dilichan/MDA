"""Классификация HTTP-отказов личного видео при reconnect."""

from __future__ import annotations

import gc
import weakref
from pathlib import Path

import pytest
from PySide6.QtCore import QCoreApplication, QEvent, QThreadPool
from PySide6.QtNetwork import QNetworkReply

from mediadl.watch.personal_video import HTTP_IDLE_TIMEOUT_MS, PersonalVideoPublisher
from tests.qt_http_reply import BufferedReply


class Reply:
    def __init__(self, status, error=QNetworkReply.NetworkError.NoError) -> None:
        self.status = status
        self.network_error = error

    def attribute(self, _attribute):
        return self.status

    def error(self):
        return self.network_error

    def deleteLater(self):
        pass


def test_missing_network_response_is_retryable():
    reply = Reply(None, QNetworkReply.NetworkError.ConnectionRefusedError)

    assert PersonalVideoPublisher._is_retryable_reply(reply) is True


def test_stalled_transfer_timeout_is_retryable():
    reply = Reply(None, QNetworkReply.NetworkError.TimeoutError)

    assert PersonalVideoPublisher._is_retryable_reply(reply) is True


def test_upload_timeout_keeps_prepared_file_for_retry(tmp_path: Path):
    prepared = tmp_path / "prepared.mp4"
    prepared.write_bytes(b"ready")
    publisher = PersonalVideoPublisher(None, None)
    publisher._prepared = prepared
    publisher._temporary = True
    reply = Reply(None, QNetworkReply.NetworkError.TimeoutError)
    publisher._reply = reply  # type: ignore[assignment]
    retries: list[bool] = []
    publisher.retryable.connect(lambda: retries.append(True))

    publisher._piece_finished(reply)  # type: ignore[arg-type]

    assert retries == [True]
    assert publisher.prepared_path == prepared
    assert prepared.is_file()
    publisher.cleanup()


def test_every_http_request_has_an_inactivity_watchdog():
    publisher = PersonalVideoPublisher(None, None)
    publisher._token = "secret"

    request = publisher._request("https://example.test/upload")

    assert request.transferTimeout() == HTTP_IDLE_TIMEOUT_MS


def test_rejected_live_upload_token_is_terminal_until_credentials_rotate():
    reply = Reply(401, QNetworkReply.NetworkError.AuthenticationRequiredError)

    assert PersonalVideoPublisher._is_retryable_reply(reply) is False


def test_valid_terminal_client_errors_are_not_retried_forever():
    for status in (400, 403, 404, 413, 415):
        reply = Reply(status, QNetworkReply.NetworkError.ContentAccessDenied)
        assert PersonalVideoPublisher._is_retryable_reply(reply) is False


def test_server_response_wins_over_generic_network_error():
    reply = Reply(500, QNetworkReply.NetworkError.InternalServerError)

    assert PersonalVideoPublisher._is_retryable_reply(reply) is False


# Ответ сервера как есть — байтами: в литерале b"…" кириллице места нет.
ANSWER = '{"url": "https://сервер/media/1.mp4", "title": "Фильм"}'.encode()


@pytest.mark.parametrize("cancelled", [False, True])
def test_digest_workers_and_publishers_are_released(qtbot, tmp_path, monkeypatch, cancelled):
    """Каждая проверка SHA-256 освобождает Qt-объекты, включая отмену."""
    source = tmp_path / "digest.mp4"
    source.write_bytes(b"video")
    monkeypatch.setattr(PersonalVideoPublisher, "_start_upload_session", lambda _self: None)
    pool = QThreadPool()
    references = []
    for _ in range(3):
        publisher = PersonalVideoPublisher(None, None)
        publisher._pool = pool
        publisher._prepared = source
        publisher.send("wss://server.test/ws", "token", "item")
        worker = publisher._digest_worker
        assert worker is not None
        references.extend([weakref.ref(publisher), weakref.ref(worker), weakref.ref(worker.signals)])
        if cancelled:
            publisher.cancel()
        assert pool.waitForDone(5000)
        if not cancelled:
            qtbot.waitUntil(lambda current=publisher: current._digest_worker is None)
        publisher.deleteLater()
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        del worker, publisher
    gc.collect()
    assert all(reference() is None for reference in references)


class TestTheFinishedFileIsHandedOver:
    """Готовый файл нужен ещё одному человеку — его владельцу.

    Он только что пережал фильм и отдал его серверу. Если файл удалить
    сразу, через минуту комната включит этот же ролик, и владелец пойдёт
    качать с сервера ровно то, что сам туда положил, — дольше всех, потому
    что он ещё и кодировал.

    Раньше `cleanup()` шёл перед сигналом, и слушателю доставался путь к
    уже удалённому файлу. Ошибки при этом не было ни одной.
    """

    class _Ok(BufferedReply):
        """Ответ сервера: файл принят, вот ссылка."""

        def __init__(self, payload: bytes) -> None:
            super().__init__(200, payload=payload)

    def _publisher(self, prepared: Path, *, temporary: bool) -> PersonalVideoPublisher:
        publisher = PersonalVideoPublisher(None, None)
        publisher._prepared = prepared
        publisher._temporary = temporary
        return publisher

    def test_the_file_is_still_there_when_the_signal_arrives(self, tmp_path: Path):
        """Ключевое требование: слушатель успевает забрать готовый файл."""
        folder = tmp_path / "подготовка"
        folder.mkdir()
        prepared = folder / "готовое.mp4"
        prepared.write_bytes(b"ready")
        publisher = self._publisher(prepared, temporary=True)
        reply = self._Ok(ANSWER)
        publisher._track_reply(reply, publisher._piece_finished, uploading=True)
        seen: list[bool] = []
        publisher.sent.connect(lambda *_args: seen.append(prepared.is_file()))

        reply.finished.emit()

        assert seen == [True], "к приходу сигнала файла уже не было"

    def test_and_is_cleaned_up_right_after(self, tmp_path: Path, qtbot):
        """Никто не забрал — файл всё равно не остаётся навсегда."""
        folder = tmp_path / "подготовка"
        folder.mkdir()
        prepared = folder / "готовое.mp4"
        prepared.write_bytes(b"ready")
        publisher = self._publisher(prepared, temporary=True)
        reply = self._Ok(ANSWER)
        publisher._track_reply(reply, publisher._piece_finished, uploading=True)

        reply.finished.emit()

        qtbot.waitUntil(lambda: publisher.drained)
        assert not prepared.exists()
        assert publisher.prepared_path is None

    def test_a_file_of_the_person_is_never_ours_to_take(self, tmp_path: Path):
        """Файл подошёл как есть — значит, он лежит у человека, а не у нас.

        Такой не двигают и не удаляют: это его фильм в его папке.
        """
        prepared = tmp_path / "Фильм.mp4"
        prepared.write_bytes(b"ready")
        publisher = self._publisher(prepared, temporary=False)
        reply = self._Ok(ANSWER)
        publisher._track_reply(reply, publisher._piece_finished, uploading=True)
        ours: list[bool] = []
        publisher.sent.connect(lambda *_args: ours.append(publisher.prepared_is_ours))

        reply.finished.emit()

        assert ours == [False]
        assert prepared.is_file(), "файл человека удалили"
