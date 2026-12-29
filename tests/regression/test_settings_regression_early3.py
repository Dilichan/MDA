"""Критик 3, блок «Настройки и данные»: падающие проверки найденных дефектов.

Каждая проверка падает на нынешнем коде ровно по причине дефекта.
"""

from __future__ import annotations

import sys
import types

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
def drain_settings_controllers(monkeypatch, qtbot):
    instances = []
    native = module.SettingsController.__init__

    def construct(instance, *args, **kwargs):
        native(instance, *args, **kwargs)
        instances.append(instance)

    monkeypatch.setattr(module.SettingsController, "__init__", construct)
    yield
    for instance in instances:
        instance.shutdown()
        qtbot.waitUntil(lambda instance=instance: instance.drained, timeout=5000)


def _fake_registry() -> tuple[types.ModuleType, dict[tuple[str, str], str]]:
    """Раздел реестра по договору `winreg`: значения живут, пока их не удалят.

    Удаление отсутствующего значения — `FileNotFoundError`, как у Windows
    («Не удается найти указанный файл»). Реестр машины проверки не трогается.
    """
    values: dict[tuple[str, str], str] = {}

    class Key:
        def __init__(self, path: str) -> None:
            self.path = path

        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            return False

    fake = types.ModuleType("winreg")
    fake.HKEY_CURRENT_USER = object()
    fake.KEY_SET_VALUE = 0x0002
    fake.REG_SZ = 1

    def open_key(_root, path, _reserved=0, _access=0):
        return Key(path)

    def set_value(key, name, _reserved, _kind, value):
        values[(key.path, name)] = value

    def delete_value(key, name):
        try:
            del values[(key.path, name)]
        except KeyError:
            raise FileNotFoundError(2, "Не удается найти указанный файл") from None

    fake.OpenKey = open_key
    fake.SetValueEx = set_value
    fake.DeleteValue = delete_value
    return fake, values


class TestResetAppliesWhatItResets:
    """C3-5. «Сбросить настройки» меняет файл, но не то, что по нему уже работает."""

    @pytest.mark.skipif(sys.platform != "win32", reason="автозапуск есть только у Windows")
    def test_reset_turns_off_windows_autostart(self, settings, monkeypatch, qtbot):
        """Ключевое требование: после сброса MDA не запускается вместе с Windows.

        Что видит человек: когда-то включил «Запускать вместе с Windows»,
        потом нажал «Сбросить настройки» — «Настройки сброшены к значениям по
        умолчанию», переключатель автозапуска выключен. А MDA по-прежнему
        стартует при каждом входе в Windows. Выключить можно только обходом:
        включить переключатель и снова выключить.

        Причина: `SettingsController.resetSettings`
        (`ui/controllers/settings_controller.py:496-503`) подменяет разделы
        настроек и сохраняет файл, но побочные действия, которые `set`
        выполняет через `_react`, не зовёт: `_apply_autostart(False)` не
        выполняется, запись `Run\\MDA` в реестре остаётся.
        """
        fake, values = _fake_registry()
        monkeypatch.setitem(sys.modules, "winreg", fake)
        controller = module.SettingsController(settings, CookieService(settings), Boot())

        # Когда-то человек включил автозапуск переключателем на странице.
        controller.set("general.autostart_with_windows", True)
        assert values, "включение автозапуска не дошло до реестра — проверка ничего не проверила"

        controller.resetSettings()

        assert settings.general.autostart_with_windows is False
        assert not values, (
            "после «Сбросить настройки» переключатель выключен, а в реестре "
            f"осталась запись автозапуска: {values}"
        )

    def test_reset_reinstalls_default_hotkeys(self, settings, qtbot):
        """Ключевое требование: после сброса работают и показаны сочетания по умолчанию.

        Что видит человек: назначил паузе своё сочетание, потом «Сбросить
        настройки». Страница клавиш показывает прежнее сочетание (строки
        привязаны к `hotkeyRows` с сигналом `hotkeysChanged`), и работает
        тоже прежнее — система помнит зарегистрированные клавиши. Сочетание
        по умолчанию не срабатывает до перезапуска.

        Причина: `resetSettings` (`ui/controllers/settings_controller.py:496-503`)
        испускает `settingsChanged` и `themeInvalidated`, но не
        `hotkeysChanged` — а на нём держатся и строки страницы, и
        `reinstallHotkeys` плеера и комнаты (`app/application.py:243-244`).
        """
        controller = module.SettingsController(settings, CookieService(settings), Boot())
        reinstalled: list[int] = []
        controller.hotkeysChanged.connect(lambda: reinstalled.append(1))

        assert controller.setHotkey("toggle", "Ctrl+Alt+P") == ""
        assert reinstalled, "назначение клавиши не перерегистрирует — проверка ничего не проверила"
        before = len(reinstalled)

        controller.resetSettings()

        assert settings.watch.hotkey_play_pause == "Ctrl+Alt+Space"
        assert len(reinstalled) > before, (
            "после сброса сочетания в настройках по умолчанию, а зарегистрированы "
            "и показаны прежние: сигнал hotkeysChanged не пришёл, reinstallHotkeys не звался"
        )

    def test_reset_brings_the_log_level_back(self, settings, qtbot):
        """После сброса журнал пишет с уровнем по умолчанию, а не с подробным."""
        import logging

        controller = module.SettingsController(settings, CookieService(settings), Boot())
        root = logging.getLogger()
        was = root.level
        try:
            controller.set("advanced.log_level", "DEBUG")
            assert root.level == logging.DEBUG, "уровень не применился — проверка ничего не проверила"

            controller.resetSettings()

            assert root.level == logging.INFO, "после сброса журнал так и пишет всё подряд"
        finally:
            root.setLevel(was)

