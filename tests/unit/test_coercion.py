"""Значение из QML — в тип поля: одно правило на настройки и параметры задачи."""

from __future__ import annotations

import pytest

from mediadl.utils.coercion import TRUTHY_WORDS, coerce_value, kind_of


class TestCoercion:
    @pytest.mark.parametrize("word", sorted(TRUTHY_WORDS))
    def test_every_truthy_word_is_yes(self, word):
        assert coerce_value(f"  {word.upper()} ", bool) is True

    def test_anything_else_is_no(self):
        assert coerce_value("нет", bool) is False
        assert coerce_value(0, bool) is False

    def test_numbers_come_as_strings_from_qml(self):
        assert coerce_value("1080.0", int) == 1080
        assert coerce_value("0.5", float) == 0.5

    def test_lists_are_comma_separated(self):
        assert coerce_value("ru, en,,", list) == ["ru", "en"]
        assert coerce_value(("a", "b"), list) == ["a", "b"]

    def test_a_bad_number_raises_so_the_caller_decides(self):
        with pytest.raises(ValueError):
            coerce_value("много", int)

    def test_bool_is_recognised_before_int(self):
        """bool — подкласс int; узнать его нужно первым."""
        assert kind_of(True) is bool
        assert kind_of(3) is int
        assert kind_of(2.5) is float
        assert kind_of([]) is list
        assert kind_of("") is str


class TestTheTwoCallersShareTheRule:
    def test_settings_and_task_options_read_the_same_yes(self):
        """Ключевое требование: переключатель из QML одинаков в настройках и в задаче."""
        from mediadl.config.settings import AppSettings
        from mediadl.core.models import DownloadOptions
        from mediadl.queue.task import apply_overrides

        settings = AppSettings()
        settings.set_path("subtitles.embed", "да")
        options = apply_overrides(DownloadOptions(url="https://example.test/v"), {"subtitle_embed": "да"})

        assert settings.subtitles.embed is True
        assert options.subtitle_embed is True

    def test_the_truthy_words_are_written_once(self):
        from pathlib import Path

        source = Path(__file__).resolve().parents[2] / "src" / "mediadl"
        for rel in ("config/settings.py", "queue/task.py"):
            assert '"да"' not in (source / rel).read_text(encoding="utf-8"), rel
