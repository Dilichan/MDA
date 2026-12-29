"""Доклад yt-dlp «куда сохранено» разбирается в одном месте."""

from __future__ import annotations

from pathlib import Path

from mediadl.downloader import ytdlp_cli


def test_the_report_names_the_file_and_the_title(tmp_path):
    media = tmp_path / "Ролик.mp4"
    media.write_bytes(b"v")
    (tmp_path / ytdlp_cli.REPORT_FILE).write_text(f"{media}\nНазвание\n", encoding="utf-8")

    assert ytdlp_cli.reported_file(tmp_path) == (media, "Название")


def test_a_report_about_a_missing_file_is_no_report(tmp_path):
    """Файл, которого нет, не может быть результатом — пусть ищут сами."""
    (tmp_path / ytdlp_cli.REPORT_FILE).write_text(f"{tmp_path / 'нет.mp4'}\nX\n", encoding="utf-8")

    assert ytdlp_cli.reported_file(tmp_path) == (None, "")


def test_no_report_at_all(tmp_path):
    assert ytdlp_cli.reported_file(tmp_path) == (None, "")


def test_the_arguments_point_at_the_folder(tmp_path):
    arguments = ytdlp_cli.fresh_report(tmp_path)

    assert arguments[:2] == ["--print-to-file", "after_move:filepath,title"]
    assert Path(arguments[2]) == tmp_path / ytdlp_cli.REPORT_FILE


def test_a_second_run_in_the_same_folder_reads_its_own_report(tmp_path):
    """Ключевое требование: «Дорожки отдельно» — два запуска в один каталог.

    yt-dlp доклад **дописывает**, а не переписывает, а читается первая
    пара строк. Вторая дорожка получала путь первой: видео уезжало в папку
    загрузок, звук пропадал вместе с временным каталогом, а человек читал
    отказ про недоступную папку.
    """
    video = tmp_path / "video.mp4"
    video.write_bytes(b"v")
    audio = tmp_path / "audio.m4a"
    audio.write_bytes(b"a")

    def yt_dlp_says(about: Path) -> None:
        """Как это делает сама yt-dlp: дописывает в конец файла."""
        with (tmp_path / ytdlp_cli.REPORT_FILE).open("a", encoding="utf-8") as report:
            report.write(f"{about}\nРолик\n")

    ytdlp_cli.fresh_report(tmp_path)
    yt_dlp_says(video)
    assert ytdlp_cli.reported_file(tmp_path)[0] == video

    ytdlp_cli.fresh_report(tmp_path)
    yt_dlp_says(audio)
    assert ytdlp_cli.reported_file(tmp_path)[0] == audio
