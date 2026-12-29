"""Тесты разбора глобальных горячих клавиш.

Сочетания задаёт пользователь в настройках, поэтому разбор обязан прощать
мелочи ввода и внятно объяснять, что не так.
"""

from __future__ import annotations

import pytest

from mediadl.watch.hotkeys import (
    MOD_ALT,
    MOD_CONTROL,
    MOD_NOREPEAT,
    MOD_SHIFT,
    MOD_WIN,
    HotkeyError,
    describe_hotkey,
    parse_hotkey,
)


class TestParsing:
    def test_basic_combination(self):
        modifiers, code = parse_hotkey("Ctrl+Alt+Space")
        assert modifiers & MOD_CONTROL
        assert modifiers & MOD_ALT
        assert code == 0x20

    def test_letter_key(self):
        _, code = parse_hotkey("Ctrl+Alt+H")
        assert code == ord("H")

    def test_digit_key(self):
        _, code = parse_hotkey("Ctrl+Shift+5")
        assert code == ord("5")

    @pytest.mark.parametrize(
        ("text", "expected"),
        [
            ("Ctrl+Alt+Up", 0x26),
            ("Ctrl+Alt+Down", 0x28),
            ("Ctrl+Alt+F5", 0x74),
            ("Ctrl+Alt+F12", 0x7B),
            ("Ctrl+Alt+Esc", 0x1B),
            ("Ctrl+Alt+Delete", 0x2E),
        ],
    )
    def test_named_keys(self, text: str, expected: int):
        _, code = parse_hotkey(text)
        assert code == expected

    @pytest.mark.parametrize(
        "text",
        ["ctrl+alt+space", "CTRL+ALT+SPACE", "Ctrl + Alt + Space", "ctrl-alt-space"],
    )
    def test_forgives_how_it_is_typed(self, text: str):
        """Регистр, пробелы и дефисы вместо плюсов не должны мешать."""
        assert parse_hotkey(text) == parse_hotkey("Ctrl+Alt+Space")

    def test_all_modifiers(self):
        modifiers, _ = parse_hotkey("Ctrl+Alt+Shift+Win+P")
        assert modifiers & MOD_CONTROL
        assert modifiers & MOD_ALT
        assert modifiers & MOD_SHIFT
        assert modifiers & MOD_WIN

    def test_repeat_is_suppressed(self):
        """Ключевое требование: удержание клавиши не должно сыпать событиями.

        Без MOD_NOREPEAT зажатая пауза отправила бы в комнату десятки
        команд в секунду.
        """
        modifiers, _ = parse_hotkey("Ctrl+Alt+Space")
        assert modifiers & MOD_NOREPEAT


class TestRejection:
    @pytest.mark.parametrize("text", ["", "   ", "+", "++"])
    def test_empty_is_refused(self, text: str):
        with pytest.raises(HotkeyError, match="не задано"):
            parse_hotkey(text)

    def test_modifier_alone_is_refused(self):
        with pytest.raises(HotkeyError, match="нет клавиши"):
            parse_hotkey("Ctrl+Alt")

    def test_key_without_modifier_is_refused(self):
        """Ключевое требование: без модификатора клавиша отнимается у всей
        системы. Пробел перестал бы работать везде."""
        with pytest.raises(HotkeyError, match="модификатор"):
            parse_hotkey("Space")

    def test_two_keys_are_refused(self):
        with pytest.raises(HotkeyError, match="больше одной клавиши"):
            parse_hotkey("Ctrl+A+B")

    def test_unknown_key_is_refused(self):
        with pytest.raises(HotkeyError, match="Неизвестная клавиша"):
            parse_hotkey("Ctrl+Alt+Абракадабра")


class TestDescribe:
    def test_valid_combination_shown_as_is(self):
        assert describe_hotkey("Ctrl+Alt+Space") == "Ctrl+Alt+Space"

    def test_broken_combination_explains_itself(self):
        assert "модификатор" in describe_hotkey("Space")


class TestFallbacks:
    def test_every_action_has_spares(self):
        """Ключевое требование: у каждого действия есть запасной вариант.

        Пользователь остался без клавиши «спрятать окно» — она была занята
        чужой программой. Окно висело поверх всего, мышь его не брала,
        и пришлось закрывать приложение.
        """
        from mediadl.watch.hotkeys import FALLBACKS

        for action in ("toggle", "volume_up", "volume_down", "overlay", "clicks"):
            assert FALLBACKS.get(action), f"нет запасных для «{action}»"

    def test_all_fallbacks_parse(self):
        from mediadl.watch.hotkeys import FALLBACKS

        for spares in FALLBACKS.values():
            for combination in spares:
                parse_hotkey(combination)

    def test_fallbacks_do_not_collide_with_defaults(self):
        from mediadl.config.settings import WatchSettings
        from mediadl.watch.hotkeys import FALLBACKS

        watch = WatchSettings()
        defaults = {
            parse_hotkey(value)
            for value in (
                watch.hotkey_play_pause, watch.hotkey_volume_up,
                watch.hotkey_volume_down, watch.hotkey_toggle_overlay,
                watch.hotkey_toggle_clicks,
            )
        }

        for spares in FALLBACKS.values():
            for combination in spares:
                assert parse_hotkey(combination) not in defaults

    def test_fallbacks_are_unique_across_actions(self):
        """Иначе запасной вариант одного действия отнял бы клавишу у другого."""
        from mediadl.watch.hotkeys import FALLBACKS

        seen: set[tuple[int, int]] = set()
        for spares in FALLBACKS.values():
            for combination in spares:
                parsed = parse_hotkey(combination)
                assert parsed not in seen, f"«{combination}» встречается дважды"
                seen.add(parsed)


class TestDefaults:
    def test_settings_defaults_all_parse(self):
        """Ключевое требование: значения по умолчанию обязаны работать.

        Иначе пользователь получил бы приложение, у которого управление
        не заведётся, пока он сам не переберёт настройки.
        """
        from mediadl.config.settings import WatchSettings

        watch = WatchSettings()
        combinations = [
            watch.hotkey_play_pause,
            watch.hotkey_volume_up,
            watch.hotkey_volume_down,
            watch.hotkey_toggle_overlay,
            watch.hotkey_toggle_clicks,
        ]

        for combination in combinations:
            parse_hotkey(combination)

    def test_defaults_do_not_collide(self):
        from mediadl.config.settings import WatchSettings

        watch = WatchSettings()
        parsed = [
            parse_hotkey(watch.hotkey_play_pause),
            parse_hotkey(watch.hotkey_volume_up),
            parse_hotkey(watch.hotkey_volume_down),
            parse_hotkey(watch.hotkey_toggle_overlay),
            parse_hotkey(watch.hotkey_toggle_clicks),
        ]
        assert len(set(parsed)) == len(parsed)
