"""Окно обновления: что видит человек на каждом шаге и когда приложение уходит."""

from __future__ import annotations

from pathlib import Path

import pytest

from mediadl.services import app_update
from mediadl.ui.controllers import update_controller as module

RELEASE = app_update.AppRelease(
    "9.0.0", 1, f"{app_update.DOWNLOAD_PREFIX}v9.0.0.1/MDA-Setup-9.0.0.1.exe", 200_000_000, "ab" * 32
)


@pytest.fixture
def controller(qapp, qtbot, monkeypatch):
    monkeypatch.setattr(module.single_instance, "stop_telling_the_installer", lambda: None)
    owner = module.UpdateController()
    yield owner
    owner.shutdown()
    qtbot.waitUntil(lambda: owner.drained, timeout=4000)


def test_a_found_release_is_offered(controller):
    controller._on_found(RELEASE)

    assert controller.state == module.OFFERED
    assert "9.0.0" in controller.title


def test_nothing_new_offers_nothing(controller):
    controller._on_found(None)

    assert controller.state == module.IDLE


def test_a_failed_download_is_said_and_the_app_stays(controller):
    """Ключевое требование: сорвавшееся обновление не закрывает приложение."""
    quit_asked: list[bool] = []
    controller.quitRequested.connect(lambda: quit_asked.append(True))
    controller._on_found(RELEASE)
    controller._set_state(module.DOWNLOADING)

    controller._on_downloaded(None)

    assert controller.state == module.FAILED
    assert "Не удалось" in controller.detail
    assert not quit_asked


def test_a_started_installer_makes_the_app_leave(controller, qtbot, monkeypatch, tmp_path):
    """Ключевое требование: установщик запущен — приложение уходит и отпускает свои файлы."""
    quit_asked: list[bool] = []
    controller.quitRequested.connect(lambda: quit_asked.append(True))
    def installer(_setup, *, stop, approve):
        return not stop.is_set() and approve()

    monkeypatch.setattr(module.app_update, "start_installer", installer)
    controller._on_found(RELEASE)

    controller._on_downloaded(Path(tmp_path / "MDA-Setup-9.0.0.1.exe"))

    qtbot.waitUntil(lambda: bool(quit_asked), timeout=4000)
    assert quit_asked == [True]


def test_an_installer_that_did_not_start_keeps_the_app(controller, qtbot, monkeypatch, tmp_path):
    quit_asked: list[bool] = []
    controller.quitRequested.connect(lambda: quit_asked.append(True))
    monkeypatch.setattr(module.app_update, "start_installer", lambda _setup, **_kwargs: False)
    controller._on_found(RELEASE)

    controller._on_downloaded(Path(tmp_path / "MDA-Setup-9.0.0.1.exe"))

    qtbot.waitUntil(lambda: controller.state == module.FAILED, timeout=4000)
    assert controller.state == module.FAILED and not quit_asked


def test_later_does_not_cancel_a_running_download(controller):
    """Скачивание уже идёт — закрыть окно им не помешает, а бросить посреди нельзя."""
    controller._on_found(RELEASE)
    controller._set_state(module.DOWNLOADING)

    controller.later()

    assert controller.state == module.DOWNLOADING
