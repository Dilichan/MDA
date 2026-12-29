"""Отказ от загрузки не должен останавливать комнату.

Комната ждёт всех, кто качает ролик. Один участник с медленным
интернетом — или просто не желающий смотреть эту серию — держал бы
просмотр для остальных, и выйти из этого положения было нечем: кнопки
отказа не существовало вовсе. Это и есть тупиковое действие: человек
ничего не делает не по своей воле, а комната стоит.

Отказ выводит его из ожидания, возврат — заводит обратно.

Второй тупик того же рода — неудача. Ролик не скачался, кнопки повтора
нет, а вставить ссылку заново нельзя: она уже стоит в очереди комнаты, и
второй такой же ролик качали бы все. Повтор чинит и это.
"""

from __future__ import annotations

import inspect

from mediadl.ui.controllers.watch_controller import WatchController
from mediadl.watch import protocol

from .test_watch_controller_lifecycle import FakeCopy, make_controller


def reports(controller) -> list[tuple[str, float]]:
    """Что участник рассказал комнате о своей загрузке."""
    return controller._room_reports


def arm(controller, monkeypatch) -> list[tuple[str, float]]:
    """Комната на связи, доклады записываются."""
    controller._room_reports = []
    monkeypatch.setattr(
        controller._room, "report_download",
        # Байты, скорость и номер барьера едут именованными полями.
        lambda state, share=-1.0, **_details: controller._room_reports.append((state, share)),
    )
    monkeypatch.setattr(type(controller._room), "connected", property(lambda _self: True))
    monkeypatch.setattr(type(controller._room), "in_room", property(lambda _self: True))
    return controller._room_reports


class TestDecline:
    def test_cancel_tells_the_room_to_stop_waiting(self, monkeypatch, settings):
        controller = make_controller(monkeypatch, settings)
        spoken = arm(controller, monkeypatch)
        controller._start_download("https://example.com/видео")

        controller.cancelDownload()

        assert spoken[-1][0] == protocol.DOWNLOAD_FAILED
        assert controller.downloadDeclined is True
        assert controller.downloading is False
        controller.shutdown()

    def test_resume_puts_the_peer_back_in_the_queue(self, monkeypatch, settings):
        """Ключевое требование: вернуться можно, и комната снова ждёт."""
        controller = make_controller(monkeypatch, settings)
        spoken = arm(controller, monkeypatch)
        controller._start_download("https://example.com/видео")
        controller.cancelDownload()

        controller.resumeDownload()

        assert controller.downloading is True
        assert controller.downloadDeclined is False
        assert spoken[-1][0] == protocol.DOWNLOAD_RUNNING
        assert FakeCopy.instances[-1].fetched[-1] == "https://example.com/видео"
        controller.shutdown()

    def test_nothing_happens_without_a_download(self, monkeypatch, settings):
        controller = make_controller(monkeypatch, settings)
        spoken = arm(controller, monkeypatch)

        controller.cancelDownload()
        controller.resumeDownload()

        assert spoken == []
        controller.shutdown()

    def test_new_clip_clears_the_refusal(self, monkeypatch, settings):
        """Отказ был про прежний ролик: новый качается как обычно."""
        controller = make_controller(monkeypatch, settings)
        arm(controller, monkeypatch)
        controller._start_download("https://example.com/первый")
        controller.cancelDownload()

        controller._on_open_requested("https://example.com/второй", "")

        assert controller.downloadDeclined is False
        assert controller.downloading is True
        controller.shutdown()


class TestRetry:
    """Ролик не скачался — это не должно быть концом пути."""

    def test_failure_leaves_a_way_back(self, monkeypatch, settings):
        controller = make_controller(monkeypatch, settings)
        spoken = arm(controller, monkeypatch)
        controller._start_download("https://example.com/видео")

        controller._copy.failed.emit("Видеохостинг отказался выдать дорожки")

        assert spoken[-1][0] == protocol.DOWNLOAD_FAILED
        assert controller.downloadFailed is True
        assert controller.downloadErrorText == "Видеохостинг отказался выдать дорожки"
        controller.shutdown()

    def test_retry_takes_the_same_url_and_leaves_the_queue_alone(self, monkeypatch, settings):
        """Ключевое требование: повтор качает то же и ничего не добавляет.

        Единственный доступный раньше путь — вставить ссылку заново —
        ставил в очередь комнаты второй такой же ролик, и качали бы его
        все заново.
        """
        controller = make_controller(monkeypatch, settings)
        spoken = arm(controller, monkeypatch)
        queued: list[str] = []
        monkeypatch.setattr(controller._room, "queue_add_link", queued.append)
        controller._start_download("https://example.com/видео")
        controller._copy.failed.emit("Отказ")

        controller.retryDownload()

        assert FakeCopy.instances[-1].fetched[-1] == "https://example.com/видео"
        assert queued == []
        assert controller.downloadFailed is False
        assert controller.downloading is True
        assert spoken[-1] == (protocol.DOWNLOAD_RUNNING, 0.0)
        controller.shutdown()

    def test_retry_during_playback_does_not_stop_the_room(self, monkeypatch, settings):
        """Ключевое требование: повтор не ставит идущий просмотр на паузу.

        Доклад «качаю» вернул бы участника в ожидание, а комната ждёт всех,
        кто качает: у хозяина заперлась бы даже кнопка паузы. Один человек
        с плохой ссылкой останавливал бы просмотр столько раз, сколько
        нажмёт.
        """
        controller = make_controller(monkeypatch, settings)
        spoken = arm(controller, monkeypatch)
        assert controller._ensure_ready()
        controller._session.anchor.known = True
        controller._session.anchor.paused = False
        controller._start_download("https://example.com/видео")
        controller._copy.failed.emit("Отказ")
        spoken.clear()

        controller.retryDownload()
        controller._on_copy_progress(0.5, 0.0, 0.0)

        assert spoken == [], "комната узнала о повторе и снова его ждёт"

        controller._copy.finish()

        assert spoken[-1][0] == protocol.DOWNLOAD_READY
        controller.shutdown()

    def test_new_clip_takes_the_retry_away(self, monkeypatch, settings):
        """Кнопка живёт, пока комната не сменила ролик."""
        controller = make_controller(monkeypatch, settings)
        arm(controller, monkeypatch)
        controller._start_download("https://example.com/первый")
        controller._copy.failed.emit("Отказ")

        controller._on_open_requested("https://example.com/второй", "")

        assert controller.downloadFailed is False
        assert controller.downloadErrorText == ""
        controller.shutdown()

    def test_nothing_to_retry(self, monkeypatch, settings):
        controller = make_controller(monkeypatch, settings)
        spoken = arm(controller, monkeypatch)

        controller.retryDownload()

        assert spoken == []
        assert FakeCopy.instances[-1].fetched == []
        controller.shutdown()


class TestTheRulesOfTheProject:
    def test_property_uses_its_own_signal(self):
        """Ссылка на сигнал родителя роняет приложение до первой строки лога."""
        source = inspect.getsource(WatchController)

        assert "notify=declineChanged" in source
        assert "notify=retryChanged" in source
        assert "notify=downloadChanged" not in source
