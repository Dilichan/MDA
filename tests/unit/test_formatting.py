"""Тесты человекочитаемого форматирования (раздел 37 ТЗ)."""

from __future__ import annotations

import pytest

from mediadl.utils.formatting import (
    format_bitrate,
    format_date,
    format_duration,
    format_eta,
    format_resolution,
    format_resolution_labeled,
    format_seconds,
    format_size,
    format_speed,
    orientation_of,
    plural,
)


class TestSize:
    @pytest.mark.parametrize(
        ("value", "expected"),
        [
            (None, "—"),
            (0, "0 Б"),
            (512, "512 Б"),
            (1300000, "1,24 МБ"),
            (886046720, "845 МБ"),
            (2287656140, "2,13 ГБ"),
        ],
    )
    def test_sizes(self, value, expected):
        assert format_size(value) == expected

    def test_decimal_separator_is_comma(self):
        assert "," in format_size(1300000)
        assert "." not in format_size(1300000)


class TestSpeed:
    def test_speed(self):
        assert format_speed(8_808_038) == "8,4 МБ/с"

    def test_zero_speed(self):
        assert format_speed(0) == "—"
        assert format_speed(None) == "—"


class TestEta:
    @pytest.mark.parametrize(
        ("seconds", "expected"),
        [
            (12, "12 секунд"),
            (134, "2 минуты 14 секунд"),
            (4080, "1 час 8 минут"),
            (1, "1 секунда"),
            (2, "2 секунды"),
            (5, "5 секунд"),
            (11, "11 секунд"),
            (21, "21 секунда"),
            (0, "меньше секунды"),
            (None, "—"),
        ],
    )
    def test_eta(self, seconds, expected):
        assert format_eta(seconds) == expected


class TestDuration:
    @pytest.mark.parametrize(
        ("seconds", "expected"),
        [(47, "00:47"), (135, "02:15"), (4325, "1:12:05"), (None, "—")],
    )
    def test_duration(self, seconds, expected):
        assert format_duration(seconds) == expected


class TestResolution:
    def test_full_resolution(self):
        assert format_resolution(1080, 1920) == "1080 × 1920"

    def test_horizontal_gets_p_label(self):
        assert format_resolution_labeled(1920, 1080) == "1920 × 1080 · 1080p"

    def test_vertical_has_no_p_label(self):
        """Для вертикального видео 1920p было бы бессмыслицей."""
        assert format_resolution_labeled(1080, 1920) == "1080 × 1920"

    def test_square(self):
        assert format_resolution_labeled(1080, 1080) == "1080 × 1080"

    def test_unknown(self):
        assert format_resolution(None, None) == "—"


class TestOrientation:
    @pytest.mark.parametrize(
        ("width", "height", "expected"),
        [
            (1080, 1920, "vertical"),
            (1920, 1080, "horizontal"),
            (1080, 1080, "square"),
            (None, None, "unknown"),
        ],
    )
    def test_orientation(self, width, height, expected):
        assert orientation_of(width, height) == expected


class TestMisc:
    def test_bitrate(self):
        assert format_bitrate(128) == "128 кбит/с"
        assert format_bitrate(2500) == "2,5 Мбит/с"
        assert format_bitrate(None) == "—"

    def test_date(self):
        assert format_date("20260804") == "04.08.2026"
        assert format_date("") == ""

    def test_plural(self):
        assert plural(1, "файл", "файла", "файлов") == "файл"
        assert plural(3, "файл", "файла", "файлов") == "файла"
        assert plural(11, "файл", "файла", "файлов") == "файлов"
        assert plural(21, "файл", "файла", "файлов") == "файл"


class TestSeconds:
    """Секунды в строках состояния плеера — с запятой, как всё остальное.

    Шли точкой в обход этого модуля: «запас 3.2 с» стояло рядом с «сеть
    1,2 МБ/с», в одной строке два разных десятичных разделителя.
    """

    def test_plain(self):
        assert format_seconds(3.24) == "3,2 с"

    def test_signed(self):
        assert format_seconds(0.4, signed=True) == "+0,4 с"
        assert format_seconds(-1.26, signed=True) == "-1,3 с"
