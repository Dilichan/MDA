"""Каждый запуск yt-dlp получает свою копию файла cookies.

Ключ ``--cookies`` у yt-dlp при выходе переписывает файл на месте. Пока ему
отдавали сохранённый файл человека, свежие cookies, принятые во время
загрузки, затирались прежними, а параллельные запуски теряли записи друг
друга. Поведение на настоящем yt-dlp закреплено в
``test_critic1_data.TestFreshCookiesSurviveRunningDownload``.
"""

from __future__ import annotations

from pathlib import Path

from mediadl.downloader import ytdlp_cli
from mediadl.services import cleanup


def test_the_run_gets_a_copy_and_the_copy_goes_away(tmp_path, monkeypatch):
    """Ключевое требование: yt-dlp не видит сохранённый файл, а его копия не остаётся на диске."""
    monkeypatch.setattr(ytdlp_cli.paths, "temp_root", lambda: tmp_path / "temp")
    saved = tmp_path / "cookies.txt"
    saved.write_text("# Netscape HTTP Cookie File\nfresh\n", encoding="utf-8")

    with ytdlp_cli.private_cookies(["-f", "best", "--cookies", str(saved), "https://x"]) as own:
        given = own[own.index("--cookies") + 1]
        assert given != str(saved), "yt-dlp получил сам сохранённый файл"
        copy = tmp_path / "temp" / Path(given).name
        assert copy.read_text(encoding="utf-8") == saved.read_text(encoding="utf-8")
        copy.write_text("то, что yt-dlp запишет при выходе", encoding="utf-8")

    assert not copy.exists(), "копия cookies осталась на диске"
    assert "fresh" in saved.read_text(encoding="utf-8"), "сохранённый файл тронут"


def test_without_a_copy_the_run_goes_without_cookies(tmp_path, monkeypatch):
    """Копия не удалась — запуск без cookies, но файл человека yt-dlp не отдают."""
    monkeypatch.setattr(ytdlp_cli.paths, "temp_root", lambda: tmp_path / "temp")
    saved = tmp_path / "cookies.txt"
    saved.write_text("fresh\n", encoding="utf-8")

    def refuse(*_args, **_kwargs):
        raise OSError("диск полон")

    monkeypatch.setattr(ytdlp_cli.shutil, "copyfile", refuse)

    with ytdlp_cli.private_cookies(["--cookies", str(saved), "https://x"]) as own:
        assert own == ["https://x"]


def test_a_file_yt_dlp_only_creates_is_passed_as_is(tmp_path, monkeypatch):
    """Файла ещё нет — yt-dlp его создаст (выгрузка cookies браузера): ключ уходит как есть."""
    monkeypatch.setattr(ytdlp_cli.paths, "temp_root", lambda: tmp_path / "temp")
    jar = tmp_path / "выгрузка.txt"

    with ytdlp_cli.private_cookies(["--cookies", str(jar), "https://x"]) as own:
        assert own == ["--cookies", str(jar), "https://x"]


def test_copies_of_a_crashed_run_are_swept(tmp_path, monkeypatch):
    """Копия от упавшего запуска убирается при старте; своя живая — нет."""
    monkeypatch.setattr(ytdlp_cli.paths, "temp_root", lambda: tmp_path)
    foreign = tmp_path / f"{ytdlp_cli.COOKIES_COPY_PREFIX}1-000-abc.txt"
    foreign.write_text("старые cookies", encoding="utf-8")
    own = tmp_path / f"{cleanup.own_name(ytdlp_cli.COOKIES_COPY_PREFIX)}.txt"
    own.write_text("идущая загрузка", encoding="utf-8")

    ytdlp_cli.sweep_cookie_copies()

    assert not foreign.exists(), "копия cookies упавшего запуска осталась"
    assert own.exists(), "уборка сняла копию идущей загрузки"


def test_a_quick_question_to_ytdlp_also_gets_a_copy(tmp_path, monkeypatch):
    """Разбор ссылки идёт через `run`, не через загрузку, — и тоже не видит сохранённый файл."""
    monkeypatch.setattr(ytdlp_cli.paths, "temp_root", lambda: tmp_path / "temp")
    saved = tmp_path / "cookies.txt"
    saved.write_text("fresh\n", encoding="utf-8")
    seen: list[list[str]] = []

    def fake_run(arguments, **_kwargs):
        seen.append(list(arguments))
        return ytdlp_cli.Finished(0, "{}", "")

    monkeypatch.setattr(ytdlp_cli, "_run", fake_run)

    ytdlp_cli.run(["-J", "--cookies", str(saved), "https://x"])

    given = seen[0][seen[0].index("--cookies") + 1]
    assert given != str(saved), "разбор ссылки отдал yt-dlp сам сохранённый файл cookies"
