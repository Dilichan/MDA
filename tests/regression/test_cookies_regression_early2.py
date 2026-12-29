"""Критик 2, сосед исправления C1-4: «Проверить» cookies браузера после личных копий.

Проверка идёт настоящим yt-dlp и настоящим профилем Firefox: база cookies
Firefox — обычный SQLite без шифрования, и yt-dlp читает её так же, как у
человека. Заглушка `ytdlp_cli.run`, которой проверяют `check_browser` в
`test_cookies.py`, спрятала поломку: она пишет файл прямо туда, куда
просили, а настоящий `run` с C1-4 подменяет этот путь личной копией.
"""

from __future__ import annotations

import os
import sqlite3
from pathlib import Path

import pytest

COOKIE_NAME = "probe_session"


def _real_ytdlp() -> Path | None:
    from mediadl.services import components

    override = os.environ.get("MDA_YTDLP", "")
    if override and Path(override).is_file():
        return Path(override)
    return components.ytdlp_path()


def _firefox_profile(appdata: Path) -> Path:
    """Профиль Firefox с одной записью — так, как его держит сам браузер."""
    profile = appdata / "Mozilla" / "Firefox" / "Profiles" / "abcd1234.default-release"
    profile.mkdir(parents=True)
    base = sqlite3.connect(profile / "cookies.sqlite")
    try:
        base.execute(
            "CREATE TABLE moz_cookies (id INTEGER PRIMARY KEY, "
            "originAttributes TEXT NOT NULL DEFAULT '', name TEXT, value TEXT, host TEXT, "
            "path TEXT, expiry INTEGER, lastAccessed INTEGER, creationTime INTEGER, "
            "isSecure INTEGER, isHttpOnly INTEGER, inBrowserElement INTEGER DEFAULT 0, "
            "sameSite INTEGER DEFAULT 0, rawSameSite INTEGER DEFAULT 0, "
            "schemeMap INTEGER DEFAULT 0)"
        )
        base.execute(
            "INSERT INTO moz_cookies (name, value, host, path, expiry, lastAccessed, "
            "creationTime, isSecure, isHttpOnly) "
            f"VALUES ('{COOKIE_NAME}', 'v', '.example.com', '/', 2147483647, 0, 0, 1, 0)"
        )
        base.commit()
    finally:
        base.close()
    return profile


class TestBrowserCookieCheckTellsTheTruth:
    """C2-2. «Проверить» говорит «не удалось прочитать» о cookies, которые читаются."""

    @pytest.mark.skipif(
        os.sys.platform != "win32",
        reason="интеграционная проверка профиля Firefox в APPDATA относится к Windows",
    )
    def test_readable_firefox_cookies_are_reported_as_readable(
        self, tmp_path, settings, monkeypatch
    ):
        """Ключевое требование: проверка cookies браузера отвечает правду.

        Что видит человек: в «Настройках → Cookies» выбирает Firefox (или
        жмёт «Проверить») — и всегда читает «Не удалось прочитать cookies
        браузера firefox», хотя браузер закрыт и cookies в порядке. Верит
        этому, отключает cookies или ищет расширение для cookies.txt, а
        ролик с возрастным ограничением так и не качается. До C1-4 тот же
        профиль отвечал «читаются: записей N».

        Причина: `CookieService.check_browser` (`services/cookies.py:200-207`)
        просит yt-dlp выгрузить cookies браузера в свой временный файл
        ключом `--cookies <файл>` и считает записи в нём. С C1-4 каждый
        запуск идёт через `ytdlp_cli.private_cookies` (`ytdlp_cli.py:477-494`):
        он копирует файл после `--cookies`, а файла ещё нет — копия не
        создаётся, и ключ `--cookies` выбрасывается вовсе («запуск без
        cookies»). yt-dlp ничего не выгружает, записей ноль. А будь файл на
        месте, выгрузка ушла бы в личную копию и была бы стёрта вместе с ней.
        """
        from mediadl.services import components
        from mediadl.services.cookies import CookieService

        binary = _real_ytdlp()
        if binary is None:
            pytest.skip("нет настоящего yt-dlp (vendor/ или MDA_YTDLP)")
        monkeypatch.setattr(components, "ytdlp_path", lambda: binary)

        appdata = tmp_path / "Roaming"
        _firefox_profile(appdata)
        # Там Firefox держит профили в Windows; yt-dlp ищет их там же.
        monkeypatch.setenv("APPDATA", str(appdata))

        works, message = CookieService(settings).check_browser("firefox")

        assert works, f"cookies Firefox читаются, а проверка ответила: «{message}»"
        assert "записей 1" in message
