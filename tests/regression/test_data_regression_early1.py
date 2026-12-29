"""Критик 1, блок «Настройки и данные»: падающие проверки найденных дефектов.

Проверки идут настоящим yt-dlp: дефект живёт в его договоре — ключ
``--cookies ФАЙЛ`` не только читает файл, но и **переписывает его на месте**
при выходе каждого процесса («read cookies from and dump cookie jar in»,
`yt_dlp/cookies.py`, `YoutubeDLCookieJar.save` открывает файл на запись с
усечением). Заглушка, которая файл только читает, спрятала бы поломку.
"""

from __future__ import annotations

import functools
import http.server
import threading
import time
from pathlib import Path

import pytest

OLD_MARK = "old_session"
FRESH_MARK = "fresh_session"


def _real_ytdlp() -> Path | None:
    import os

    from mediadl.services import components

    override = os.environ.get("MDA_YTDLP", "")
    if override and Path(override).is_file():
        return Path(override)
    return components.ytdlp_path()


def _cookie_file(path: Path, name: str) -> Path:
    path.write_text(
        "# Netscape HTTP Cookie File\n"
        f".example.com\tTRUE\t/\tTRUE\t2147483647\t{name}\tvalue\n",
        encoding="utf-8",
    )
    return path


class TestFreshCookiesSurviveRunningDownload:
    """C1-4. Свежий cookies.txt затирается старым, пока идёт загрузка."""

    def test_imported_cookie_file_is_not_overwritten_by_a_running_download(
        self, tmp_path, settings, monkeypatch
    ):
        """Ключевое требование: принятый файл cookies остаётся тем, что принят.

        Что видит человек: загрузка падает с «Cookies устарели», он
        выгружает свежий cookies.txt и выбирает его в «Настройках» —
        «Файл cookies принят». Но пока шла любая другая загрузка, её yt-dlp
        держит в памяти прежние cookies и при выходе записывает их поверх
        принятого файла. Следующая загрузка снова «Cookies устарели»,
        свежего файла у приложения больше нет.

        Той же дорогой cookies теряются и без участия человека: процессы
        yt-dlp (две загрузки, разбор ссылки, субтитры) переписывают один и
        тот же файл на месте. Замер на этой машине: 8 параллельных запусков
        с файлом на 3000 записей — после третьего круга в файле 1582.

        Причина: `CookieService.ytdlp_arguments` (`services/cookies.py:253`)
        отдаёт каждому запуску сам сохранённый файл
        (`paths.cookies_store_path()`), а не его копию.
        """
        from mediadl.downloader import ytdlp_cli
        from mediadl.services import components
        from mediadl.services.cookies import CookieService

        binary = _real_ytdlp()
        if binary is None:
            pytest.skip("нет настоящего yt-dlp (vendor/ или MDA_YTDLP)")
        monkeypatch.setattr(components, "ytdlp_path", lambda: binary)

        class Slow(http.server.SimpleHTTPRequestHandler):
            def log_message(self, *_args):
                pass

            def copyfile(self, source, outputfile):
                try:
                    while chunk := source.read(64 * 1024):
                        outputfile.write(chunk)
                        time.sleep(0.05)
                except ConnectionError:
                    pass

        served = tmp_path / "served"
        served.mkdir()
        # ~4 секунды отдачи: загрузка ещё идёт, когда человек меняет файл.
        (served / "clip.mp4").write_bytes(b"\0" * (5 * 1024 * 1024))
        server = http.server.ThreadingHTTPServer(
            ("127.0.0.1", 0), functools.partial(Slow, directory=str(served))
        )
        server.daemon_threads = True
        threading.Thread(target=server.serve_forever, daemon=True).start()

        service = CookieService(settings)
        ok, _message = service.set_file(_cookie_file(tmp_path / "old.txt", OLD_MARK))
        assert ok

        work = tmp_path / "task"
        work.mkdir()
        arguments = [
            "--ignore-config", "--no-playlist",
            *service.ytdlp_arguments(),
            "-o", str(work / "media.%(ext)s"),
            "--", f"http://127.0.0.1:{server.server_address[1]}/clip.mp4",
        ]
        finished: dict = {}
        download = threading.Thread(
            target=lambda: finished.setdefault("done", ytdlp_cli.run_download(arguments))
        )
        try:
            download.start()
            time.sleep(2.5)
            assert download.is_alive(), "загрузка кончилась раньше, чем человек сменил файл"
            ok, _message = service.set_file(_cookie_file(tmp_path / "fresh.txt", FRESH_MARK))
            assert ok
            download.join(timeout=120)
        finally:
            server.shutdown()

        assert finished["done"].returncode == 0, finished["done"].stderr[-500:]
        # Файл, который приложение считает принятым: его и увидит следующая загрузка.
        stored = Path(settings.cookies.file).read_text(encoding="utf-8")
        assert FRESH_MARK in stored, (
            "принятый свежий файл cookies затёрт прежним: " + stored[:300]
        )
