"""Битрейт ↔ байты ↔ секунды — одно правило на загрузчик и на комнату."""

from __future__ import annotations

from pathlib import Path

from mediadl.utils.bitrate import bytes_for, kbps_for, seconds_for

SOURCE = Path(__file__).resolve().parents[2] / "src" / "mediadl"


def test_the_three_directions_agree():
    assert bytes_for(850, 60) == 6_375_000
    assert kbps_for(6_375_000, 60) == 850
    assert seconds_for(6_375_000, 850) == 60


def test_zero_length_does_not_divide_by_zero():
    assert kbps_for(1_000, 0) > 0
    assert seconds_for(1_000, 0) > 0


def test_nobody_writes_the_formula_by_hand():
    """Ключевое требование: формула не переписана ни в загрузчике, ни в комнате."""
    for rel in ("downloader/metadata_service.py", "watch/personal_video.py"):
        source = (SOURCE / rel).read_text(encoding="utf-8")
        assert "* 1000 / 8" not in source, rel
        assert "* 8 / " not in source, rel
