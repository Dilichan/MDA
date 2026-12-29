"""Версию yt-dlp спрашивают у файла один раз, а не при каждом запуске.

yt-dlp — упакованная программа на тридцать мегабайт: вопрос «--version»
распаковывает её целиком и стоил секунды с четвертью на каждом запуске
приложения. Это была самая дорогая строчка подготовки — дороже базы,
поиска FFmpeg и всех контроллеров вместе, и всё это до появления окна.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from mediadl.downloader import ytdlp_cli


@pytest.fixture
def yt_dlp(tmp_path, monkeypatch):
    """Файл yt-dlp и счётчик того, сколько раз его о себе спросили."""
    binary = tmp_path / "yt-dlp.exe"
    binary.write_bytes(b"x" * 10)
    asked: list[Path] = []

    monkeypatch.setattr(ytdlp_cli.paths, "cache_dir", lambda: tmp_path)
    monkeypatch.setattr(ytdlp_cli.components, "ytdlp_path", lambda: binary)
    monkeypatch.setattr(
        ytdlp_cli, "version_of", lambda file, **_kwargs: asked.append(file) or "2026.08.19"
    )
    return binary, asked


def test_the_answer_is_remembered(yt_dlp):
    """Ключевое требование: второй запуск не запускает чужую программу."""
    _binary, asked = yt_dlp

    assert ytdlp_cli.version() == "2026.08.19"
    assert ytdlp_cli.version() == "2026.08.19"

    assert len(asked) == 1, f"файл спросили раз: {len(asked)}"


def test_a_replaced_file_is_asked_again(yt_dlp, monkeypatch):
    """Обновление компонента подменяет файл — запомненное к нему не относится."""
    binary, asked = yt_dlp
    assert ytdlp_cli.version() == "2026.08.19"

    binary.write_bytes(b"y" * 20)
    monkeypatch.setattr(ytdlp_cli, "version_of", lambda file, **_kwargs: asked.append(file) or "2026.09.01")

    assert ytdlp_cli.version() == "2026.09.01"
    assert len(asked) == 2


def test_a_broken_memo_is_not_believed(yt_dlp, tmp_path):
    """Испорченный файл — не повод остаться без версии."""
    _binary, asked = yt_dlp
    (tmp_path / ytdlp_cli.VERSION_MEMO).write_text("не json вовсе", encoding="utf-8")

    assert ytdlp_cli.version() == "2026.08.19"
    assert len(asked) == 1


def test_no_program_is_not_remembered_as_an_answer(yt_dlp, monkeypatch):
    """Молчание не запоминается: иначе оно пережило бы переустановку."""
    _binary, asked = yt_dlp
    monkeypatch.setattr(ytdlp_cli, "version_of", lambda file, **_kwargs: asked.append(file) or "")

    assert ytdlp_cli.version() == ""
    assert ytdlp_cli.version() == ""
    assert len(asked) == 2
