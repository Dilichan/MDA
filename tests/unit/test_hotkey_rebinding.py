"""Переназначение горячих клавиш.

У одного из трёх участников вечера четырьмя сочетаниями из семи
распоряжались чужие программы. Приложение честно брало запасные, но
выбрать своё человек не мог никак — а именно он знает, что у него занято.

Строку сочетания собирает приложение, а не разметка: разбирает её потом
`parse_hotkey`, и два разных разбора разошлись бы на первой же клавише.
"""

from __future__ import annotations

import pytest

from mediadl.config.defaults import HOTKEY_ACTIONS
from mediadl.config.settings import AppSettings, WatchSettings
from mediadl.watch.hotkeys import HotkeyError, from_qt, parse_hotkey

QT_SHIFT = 0x02000000
QT_CONTROL = 0x04000000
QT_ALT = 0x08000000
KEY_LEFT = 0x01000012
KEY_F9 = 0x01000038
KEY_P = 0x50


class TestReadingTheKeyPress:
    @pytest.mark.parametrize(
        "key, modifiers, expected",
        [
            (KEY_P, QT_CONTROL | QT_ALT, "Ctrl+Alt+P"),
            (KEY_LEFT, QT_CONTROL | QT_ALT, "Ctrl+Alt+Left"),
            (KEY_F9, QT_CONTROL | QT_SHIFT, "Ctrl+Shift+F9"),
            (0x20, QT_ALT, "Alt+Space"),
        ],
    )
    def test_a_press_becomes_a_combination(self, key, modifiers, expected):
        assert from_qt(key, modifiers) == expected

    def test_everything_it_makes_can_be_registered(self):
        """Ключевое требование: собранное здесь разбирается там.

        Строку собирает интерфейс, а разбирает регистрация в системе.
        Разойдись они — человек назначил бы сочетание, которого нет.
        """
        for key, modifiers in (
            (KEY_P, QT_CONTROL),
            (KEY_LEFT, QT_ALT),
            (KEY_F9, QT_CONTROL | QT_SHIFT | QT_ALT),
        ):
            assert parse_hotkey(from_qt(key, modifiers))

    def test_a_bare_key_is_not_a_combination(self):
        """Клавиша без модификатора отберётся у всей системы."""
        assert from_qt(KEY_P, 0) == ""

    def test_modifiers_alone_are_not_a_combination(self):
        """Пока человек держит Ctrl, назначать нечего."""
        assert from_qt(0x01000021, QT_CONTROL) == ""


class TestTheActionsThemselves:
    def test_every_action_has_a_place_in_settings(self):
        watch = WatchSettings()

        for _action, field, label, _short in HOTKEY_ACTIONS:
            assert hasattr(watch, field), field
            assert label.strip()

    def test_the_defaults_are_all_valid_and_different(self):
        watch = WatchSettings()
        combinations = [getattr(watch, field) for _a, field, _l, _s in HOTKEY_ACTIONS]

        for combination in combinations:
            assert parse_hotkey(combination)
        assert len(set(combinations)) == len(combinations), "два действия на одном сочетании"


class TestAssigning:
    def assign(self, settings: AppSettings, action: str, text: str) -> str:
        """То же, что делает контроллер, без Qt: проверить и записать."""
        field = next(f for a, f, _l, _s in HOTKEY_ACTIONS if a == action)
        try:
            parse_hotkey(text)
        except HotkeyError as error:
            return str(error)
        for other, other_field, label, _short in HOTKEY_ACTIONS:
            if other != action and getattr(settings.watch, other_field).lower() == text.lower():
                return f"Это сочетание уже занято действием «{label}»"
        setattr(settings.watch, field, text)
        return ""

    def test_a_new_combination_is_remembered(self):
        settings = AppSettings()

        assert self.assign(settings, "toggle", "Ctrl+Shift+F12") == ""
        assert settings.watch.hotkey_play_pause == "Ctrl+Shift+F12"

    def test_nonsense_is_refused_with_words(self):
        settings = AppSettings()
        before = settings.watch.hotkey_play_pause

        answer = self.assign(settings, "toggle", "просто текст")

        assert answer and settings.watch.hotkey_play_pause == before

    def test_the_same_combination_twice_is_refused(self):
        """Два действия на одном сочетании — это молча неработающее второе."""
        settings = AppSettings()
        taken = settings.watch.hotkey_volume_up

        answer = self.assign(settings, "toggle", taken)

        assert "уже занято" in answer


class TestItStartsWorkingAtOnce:
    """Назначил — работает сразу, а не со следующего запуска.

    Система помнит зарегистрированные сочетания, а не записанные в
    настройках: без перерегистрации новое сочетание молчало бы до
    перезапуска, и человек решил бы, что настройка не работает.
    """

    def test_the_controller_can_rebind_on_the_fly(self):
        from mediadl.ui.controllers.playback_controller import PlaybackController

        assert hasattr(PlaybackController, "reinstallHotkeys")

    def test_the_application_connects_it_to_the_settings(self):
        from pathlib import Path

        source = Path("src/mediadl/app/application.py").read_text(encoding="utf-8")

        assert "hotkeysChanged.connect(watch_controller.reinstallHotkeys)" in source
        assert "hotkeysChanged.connect(player_controller.reinstallHotkeys)" in source
