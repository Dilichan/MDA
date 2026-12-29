"""Битрейт выше исходного: одно правило на страницу ссылки и на конвертер."""

from __future__ import annotations

from pathlib import Path

from mediadl.media.converter import DEFAULT_AUDIO_KBPS, pointless_upscale, requested_bitrate

SOURCE = Path(__file__).resolve().parents[2] / "src" / "mediadl"


def test_a_higher_bitrate_than_the_source_is_pointless():
    assert "128" in pointless_upscale(128, "320", "mp3")


def test_ten_percent_headroom_is_not_an_upscale():
    assert pointless_upscale(128, "140", "mp3") == ""


def test_lossless_formats_take_no_bitrate_and_get_no_warning():
    """Ключевое требование: страница предупреждала о FLAC, конвертер битрейт ему не ставил."""
    assert pointless_upscale(128, "320", "flac") == ""
    assert pointless_upscale(128, "320", "original") == ""
    assert pointless_upscale(128, "original", "mp3") == ""


def test_an_unreadable_setting_means_the_converter_default():
    assert requested_bitrate("много") == DEFAULT_AUDIO_KBPS
    assert pointless_upscale(DEFAULT_AUDIO_KBPS, "много", "mp3") == ""


def test_the_rule_is_written_once():
    page = (SOURCE / "ui/controllers/link_controller.py").read_text(encoding="utf-8")
    assert "* 1.1" not in page
    assert "check_container_compatibility" not in page
    assert page.count("self._current_option()") >= 4
