"""Окно ожидания говорит то, что произошло на самом деле."""

from __future__ import annotations

from itertools import pairwise

import pytest

from mediadl.services import component_update
from mediadl.ui.controllers import startup_controller
from mediadl.ui.controllers.startup_controller import StartupController

RELEASE = component_update.Release(
    "ffmpeg", "9.0.2", "https://example.invalid/ffmpeg.zip", "zip", ("ffmpeg.exe",)
)


@pytest.fixture
def installs(monkeypatch):
    """Чем кончилась установка — решает проверка."""
    verdict = {"value": True}

    def install(_release, into=None, *, stop=None):
        return verdict["value"]

    monkeypatch.setattr(startup_controller.component_update, "install", install)
    return verdict


def test_a_successful_install_is_called_done(installs):
    controller = StartupController()

    controller.install([RELEASE])

    assert "готово" in controller.what


def test_a_refused_install_is_not_called_done(installs):
    """Ключевое требование: «готово» о невставшем компоненте — неправда.

    `install` отказывает по шести причинам — не тот адрес, не скачалось,
    не распаковалось, файл не годен для нас, файл занят, — и возвращает
    False. Возврат не читался: в окне было написано «готово», работал
    прежний компонент, а при следующем запуске то же обновление качалось
    снова. Причина при этом лежала в журнале.
    """
    installs["value"] = False
    controller = StartupController()

    controller.install([RELEASE])

    assert "готово" not in controller.what
    assert "не вышло" in controller.what


def test_a_refusal_does_not_stop_the_rest(installs):
    """Не встал проигрыватель — yt-dlp всё равно нужно обновить."""
    seen: list[str] = []
    controller = StartupController()
    controller.changed.connect(lambda: seen.append(controller.what))

    installs["value"] = False
    controller.install([RELEASE, RELEASE])

    assert len(seen) == 4, seen
    # Полоса доходит до конца обновления, а не до края: за ним остаётся
    # сборка интерфейса, и дорисовывать её заранее было бы неправдой.
    assert controller.share == pytest.approx(startup_controller.SHARE_UPDATES[1])


def test_the_first_words_are_about_preparing():
    """Окно открывается раньше любой работы — и уже что-то говорит."""
    assert StartupController().what == startup_controller.PREPARING


def test_a_broken_work_still_lets_the_startup_go_on():
    """Ключевое требование: работа сорвалась — «готово» всё равно пришло.

    Главный поток ждёт этот сигнал в `QEventLoop`, пока идёт опрос
    источников и загрузка. Не пришёл — запуск замирает на окне ожидания
    навсегда, и человеку остаётся диспетчер задач. Это единственный отказ
    новой схемы, который вешает приложение целиком.
    """
    from PySide6.QtCore import QCoreApplication, QEventLoop, QTimer

    QCoreApplication.instance() or QCoreApplication([])
    controller = StartupController()
    arrived: list[bool] = []
    controller.finished.connect(lambda: arrived.append(True))

    waiting = QEventLoop()
    controller.finished.connect(waiting.quit)
    # Сторож: без него непришедший сигнал повесил бы саму проверку.
    guard = QTimer()
    guard.setSingleShot(True)
    guard.timeout.connect(waiting.quit)
    guard.start(5000)

    def broken(_stop) -> None:
        raise RuntimeError("сеть отвалилась посреди загрузки")

    controller.start(broken)
    waiting.exec()

    assert arrived, "«готово» не пришло: запуск замер бы на окне ожидания навсегда"


def test_the_bar_only_moves_forward():
    """Ключевое требование: полоса не пятится назад.

    Этапы приходят рывками, и человек читает движение как признак жизни.
    Шаг назад означал бы, что приложение начало заново.
    """
    stages = (
        startup_controller.SHARE_PREPARING,
        startup_controller.SHARE_CHECKING,
        *startup_controller.SHARE_UPDATES,
        startup_controller.SHARE_OPENING,
        startup_controller.SHARE_READY,
    )

    assert all(later > earlier for earlier, later in pairwise(stages)), stages
    assert stages[0] > 0 and stages[-1] == 1.0
