"""Проверка cookies браузера не держит окно.

Выбор браузера в настройках и «Проверить» запускали yt-dlp прямо в потоке
интерфейса: окно замирало на всё время чтения базы браузера — от секунды,
а у большого профиля и дольше.
"""

from __future__ import annotations

import threading
import time

import pytest

from mediadl.services.cookies import CookieService
from mediadl.ui.controllers import settings_controller as module


class Boot:
    """Подготовка окружения ровно в том виде, в каком её ждёт контроллер."""

    ffmpeg_path = None
    ffprobe_path = None
    ytdlp_version_text = "2026.08.19"
    warnings: tuple[str, ...] = ()


@pytest.fixture(autouse=True)
def cleanup_controllers(monkeypatch, qtbot):
    instances = []
    original = module.SettingsController.__init__

    def remember(instance, *args, **kwargs):
        original(instance, *args, **kwargs)
        instances.append(instance)

    monkeypatch.setattr(module.SettingsController, "__init__", remember)
    yield
    for instance in instances:
        instance.shutdown()
        qtbot.waitUntil(lambda current=instance: current.drained, timeout=5000)


def _slow_check(monkeypatch) -> threading.Event:
    """Проверка, которая идёт, пока проверка теста её не отпустит."""
    release = threading.Event()

    def check_browser(_self, browser: str, *, cancelled=None, settings_payload=None) -> tuple[bool, str]:
        while not release.wait(0.01):
            if cancelled is not None and cancelled():
                return False, "cancelled"
        return True, f"Cookies браузера {browser} читаются: записей 3"

    monkeypatch.setattr(CookieService, "check_browser", check_browser)
    return release


def test_choosing_a_browser_does_not_wait_for_the_check(settings, qtbot, monkeypatch):
    """Ключевое требование: выбор браузера возвращается сразу, ответ приходит потом."""
    release = _slow_check(monkeypatch)
    controller = module.SettingsController(settings, CookieService(settings), Boot())
    notices: list[tuple[str, str]] = []
    controller.notice.connect(lambda text, kind: notices.append((text, kind)))

    started = time.monotonic()
    controller.setCookieBrowser("firefox")
    waited = time.monotonic() - started
    release.set()

    assert waited < 2, f"выбор браузера ждал проверку {waited:.1f} с — окно всё это время стояло"
    assert settings.cookies.browser == "firefox"
    qtbot.waitUntil(lambda: bool(notices), timeout=5000)
    assert notices == [("Cookies браузера firefox читаются: записей 3", "success")]
    assert controller.cookieAnswer == "Cookies браузера firefox читаются: записей 3"
    assert not controller.cookieChecking


def test_check_button_answers_through_the_property(settings, qtbot, monkeypatch):
    """«Проверить» тоже не ждёт: пока идёт проверка, кнопка занята, ответ — в свойстве."""
    release = _slow_check(monkeypatch)
    settings.cookies.browser = "firefox"
    controller = module.SettingsController(settings, CookieService(settings), Boot())

    controller.checkCookies()
    busy = controller.cookieChecking
    release.set()

    assert busy, "проверка не отметила, что идёт: кнопку можно жать повторно"
    qtbot.waitUntil(lambda: not controller.cookieChecking, timeout=5000)
    assert controller.cookieAnswer == "Cookies браузера firefox читаются: записей 3"


def test_an_old_answer_does_not_override_a_newer_choice(settings, qtbot, monkeypatch):
    """Ключевое требование: ответ о прошлом браузере не перебивает выбор нового.

    Проверка Firefox шла, человек переключился на Chrome — и ответ о Firefox
    приходил последним или первым, но всё равно объявлялся уведомлением и
    писался в «Ответ», хотя выбран уже Chrome.
    """
    release = threading.Event()

    def check_browser(_self, browser: str, *, cancelled=None, settings_payload=None) -> tuple[bool, str]:
        if browser == "firefox":
            while not release.wait(0.01):
                if cancelled is not None and cancelled():
                    return False, "cancelled"
        return True, f"Cookies браузера {browser} читаются: записей 3"

    monkeypatch.setattr(CookieService, "check_browser", check_browser)
    controller = module.SettingsController(settings, CookieService(settings), Boot())
    notices: list[str] = []
    controller.notice.connect(lambda text, _kind: notices.append(text))

    controller.setCookieBrowser("firefox")
    controller.setCookieBrowser("chrome")
    release.set()

    qtbot.waitUntil(lambda: "chrome" in controller.cookieAnswer and not controller.cookieChecking,
                    timeout=5000)
    qtbot.waitUntil(lambda: controller._cookie_jobs._active is None, timeout=5000)
    qtbot.wait(50)
    assert not any("firefox" in text for text in notices), f"устаревший ответ объявлен: {notices}"
    assert "chrome" in controller.cookieAnswer


def test_forgetting_cookies_drops_the_pending_answer(settings, qtbot, monkeypatch):
    """«Не использовать» во время проверки: её ответ больше не показывается."""
    release = _slow_check(monkeypatch)
    controller = module.SettingsController(settings, CookieService(settings), Boot())
    notices: list[str] = []
    controller.notice.connect(lambda text, _kind: notices.append(text))

    controller.setCookieBrowser("firefox")
    controller.forgetCookies()
    release.set()
    qtbot.waitUntil(lambda: controller._cookie_jobs._active is None, timeout=5000)
    qtbot.wait(50)

    assert not any("читаются" in text for text in notices), f"ответ снятой проверки объявлен: {notices}"
    assert "читаются" not in controller.cookieAnswer
    assert not controller.cookieChecking

