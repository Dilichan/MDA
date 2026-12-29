"""Порядок «лучше» для дорожек — одна функция на три решения."""

from __future__ import annotations

from pathlib import Path

from mediadl.core.models import MediaFormat, audio_rank, video_rank

SOURCE = Path(__file__).resolve().parents[2] / "src" / "mediadl"


def _video(format_id: str, **fields) -> MediaFormat:
    return MediaFormat(format_id=format_id, has_video=True, width=1920, height=1080, **fields)


def test_size_is_the_last_word_when_everything_else_is_equal():
    """Ключевое требование: у равных по кадру и битрейту побеждает больший файл.

    ``best_video_format`` не смотрел на размер и совпадал с сортировкой
    только потому, что ``max`` берёт первый из равных в уже отсортированном
    списке.
    """
    small, big = _video("s", file_size=1), _video("b", file_size=5)

    assert max([small, big], key=video_rank) is big
    assert audio_rank(MediaFormat(format_id="a", has_audio=True, audio_bitrate=160)) > audio_rank(
        MediaFormat(format_id="b", has_audio=True, audio_bitrate=128)
    )


def test_nobody_spells_the_key_by_hand():
    for rel in ("core/models.py", "downloader/metadata_service.py", "downloader/format_selector.py"):
        source = (SOURCE / rel).read_text(encoding="utf-8")
        assert "lambda f: (f.pixels" not in source, rel
        assert "lambda f: (f.audio_bitrate" not in source, rel
