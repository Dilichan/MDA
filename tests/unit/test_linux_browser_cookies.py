"""Cookies браузера под Linux: Flatpak, Snap и профиль Firefox по XDG.

Что видит человек: на Steam Deck Firefox стоит из Flatpak. В «Настройках →
Cookies» он есть в списке браузеров, «Проверить» отвечает «читаются», и
ролик с возрастным ограничением качается. Раньше браузер либо не попадал в
список, либо попадал, а yt-dlp искал его профиль там, где его нет, — в
списке есть, cookies нет.

Отсюда главное требование: каталог, по которому браузер признан
установленным, ровно он и уезжает в yt-dlp — и при проверке, и при
загрузке.

Домашний каталог и ``XDG_CONFIG_HOME`` — во временном месте; под Windows
Linux изображается подменой ``sys.platform``, под Linux проверка идёт на
настоящем.
"""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

import pytest

from mediadl.downloader import ytdlp_cli
from mediadl.services import cookies as cookies_module
from mediadl.services.cookies import CookieService

ON_LINUX = sys.platform.startswith("linux")

FIREFOX_PLACES = {
    "~/.mozilla": ("home", ".mozilla/firefox"),
    "XDG": ("config", "mozilla/firefox"),
    "Flatpak": ("home", ".var/app/org.mozilla.firefox/.mozilla/firefox"),
    "Flatpak по XDG": ("home", ".var/app/org.mozilla.firefox/config/mozilla/firefox"),
    "Snap": ("home", "snap/firefox/common/.mozilla/firefox"),
}

CHROME_PLACES = {
    "XDG": ("config", "google-chrome"),
    "Flatpak": ("home", ".var/app/com.google.Chrome/config/google-chrome"),
}


class _Machine:
    """Домашний каталог и каталог настроек «этой машины»."""

    def __init__(self, home: Path, config: Path) -> None:
        self.home = home
        self.config = config

    def place(self, base: str, relative: str) -> Path:
        return (self.home if base == "home" else self.config) / relative

    def install(self, base: str, relative: str) -> Path:
        """Профиль браузера так, как его оставляет сам браузер."""
        folder = self.place(base, relative)
        profile = folder / "abcd1234.default-release"
        profile.mkdir(parents=True)
        (profile / "cookies.sqlite").write_bytes(b"SQLite format 3\0")
        return folder


@pytest.fixture
def machine(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> _Machine:
    home = tmp_path / "дом"
    config = tmp_path / "настройки"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(config))
    if not ON_LINUX:
        monkeypatch.setattr(sys, "platform", "linux")
    return _Machine(home, config)


class TestFoundWhereItLives:
    """Браузер находится там, где его держит установка."""

    @pytest.mark.parametrize("place", list(FIREFOX_PLACES.values()), ids=list(FIREFOX_PLACES))
    def test_firefox_is_found(self, machine, place):
        """Ключевое требование: Firefox найден в любом из своих мест."""
        folder = machine.install(*place)

        assert cookies_module.browser_home("firefox") == folder, f"Firefox в {folder} не найден"
        assert cookies_module.installed_browsers() == ["firefox"]
        assert cookies_module.browser_source("firefox") == f"firefox:{folder}"

    @pytest.mark.parametrize("place", list(CHROME_PLACES.values()), ids=list(CHROME_PLACES))
    def test_chrome_is_found(self, machine, place):
        """Chrome — и обычный по XDG, и из Flatpak."""
        folder = machine.install(*place)

        assert cookies_module.browser_home("chrome") == folder, f"Chrome в {folder} не найден"
        assert cookies_module.installed_browsers() == ["chrome"]
        assert cookies_module.browser_source("chrome") == f"chrome:{folder}"

    def test_without_xdg_config_home_it_is_dot_config(self, machine, monkeypatch):
        """Без ``XDG_CONFIG_HOME`` каталог настроек — ``~/.config``."""
        monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
        folder = machine.install("home", ".config/google-chrome")

        assert cookies_module.browser_home("chrome") == folder

    def test_a_file_in_place_of_the_profile_does_not_count(self, machine):
        """На месте каталога профиля — файл: браузера нет."""
        stray = machine.place("home", ".mozilla/firefox")
        stray.parent.mkdir(parents=True)
        stray.write_text("не профиль", encoding="utf-8")

        assert cookies_module.browser_home("firefox") is None
        assert cookies_module.installed_browsers() == []


class TestUsualInstallComesFirst:
    """Две установки сразу: обычная сильнее Flatpak."""

    def test_firefox_from_mozilla_beats_flatpak(self, machine):
        usual = machine.install(*FIREFOX_PLACES["~/.mozilla"])
        machine.install(*FIREFOX_PLACES["Flatpak"])

        assert cookies_module.browser_home("firefox") == usual
        assert cookies_module.browser_source("firefox") == f"firefox:{usual}"

    def test_chrome_from_config_beats_flatpak(self, machine):
        usual = machine.install(*CHROME_PLACES["XDG"])
        machine.install(*CHROME_PLACES["Flatpak"])

        assert cookies_module.browser_home("chrome") == usual


class TestTheListShowsOnlyWhatIsThere:
    def test_only_found_browsers_are_listed(self, machine):
        """Ключевое требование: в списке только найденные браузеры, по алфавиту."""
        machine.install(*CHROME_PLACES["Flatpak"])
        machine.install(*FIREFOX_PLACES["Snap"])

        assert cookies_module.installed_browsers() == ["chrome", "firefox"]

    def test_nothing_installed_means_an_empty_list(self, machine):
        assert cookies_module.installed_browsers() == []
        assert cookies_module.browser_source("firefox") == "firefox"


# ------------------------------------------------------------------ одно значение для yt-dlp


def _cookies_from_browser(arguments: list[str]) -> list[str]:
    return [
        arguments[index + 1]
        for index, argument in enumerate(arguments)
        if argument == "--cookies-from-browser"
    ]


@pytest.fixture
def probe(monkeypatch: pytest.MonkeyPatch) -> list[list[str]]:
    """Подмена запуска yt-dlp по договору: cookies выгружаются в файл после ``--cookies``.

    Код возврата — ошибка: yt-dlp стучится в закрытый порт и честно не может
    соединиться, но cookies к этому моменту уже выгружены.
    """
    calls: list[list[str]] = []

    def run(arguments, **_options: Any) -> ytdlp_cli.Finished:
        arguments = list(arguments)
        calls.append(arguments)
        jar = Path(arguments[arguments.index("--cookies") + 1])
        row = "\t".join((".example.com", "TRUE", "/", "TRUE", "2147483647", "sid", "v"))
        jar.write_text(f"# Netscape HTTP Cookie File\n{row}\n", encoding="utf-8")
        return ytdlp_cli.Finished(1, "", "ERROR: Unable to connect: connection refused")

    monkeypatch.setattr(ytdlp_cli, "run", run)
    return calls


def test_check_and_download_give_yt_dlp_the_same_profile(machine, settings, probe):
    """Ключевое требование: браузер, признанный установленным, yt-dlp получает с тем же каталогом.

    Firefox из Flatpak: «Проверить» и загрузка обязаны передать yt-dlp одно
    и то же значение ``--cookies-from-browser`` — каталог, по которому
    браузер попал в список. Иначе проверка отвечает одно, а загрузка
    делает другое.
    """
    folder = machine.install(*FIREFOX_PLACES["Flatpak"])
    service = CookieService(settings)
    assert service.set_browser("firefox") == (True, "")

    works, message = service.check_browser("firefox")
    download = ytdlp_cli.base_arguments(settings, service)

    assert works, message
    assert len(probe) == 1, "проверка не запускала yt-dlp"
    expected = [f"firefox:{folder}"]
    assert _cookies_from_browser(probe[0]) == expected, (
        f"проверка передала {_cookies_from_browser(probe[0])}, а браузер найден в {folder}"
    )
    assert _cookies_from_browser(service.ytdlp_arguments()) == expected, (
        f"для загрузки ключи cookies: {service.ytdlp_arguments()}, а браузер найден в {folder}"
    )
    assert _cookies_from_browser(download) == expected, (
        f"загрузка передала {_cookies_from_browser(download)}, а проверка — {expected}"
    )


def test_windows_keeps_the_bare_browser_name(tmp_path, monkeypatch, settings):
    """Под Windows yt-dlp находит профиль сам: передаётся просто имя, как раньше."""
    local = tmp_path / "Local"
    (local / "Google" / "Chrome" / "User Data").mkdir(parents=True)
    monkeypatch.setenv("LOCALAPPDATA", str(local))
    monkeypatch.setattr(sys, "platform", "win32")
    assert cookies_module.browser_home("chrome") is not None, "Chrome не найден — проверять нечего"

    assert cookies_module.browser_source("chrome") == "chrome", (
        "под Windows yt-dlp получает не просто имя браузера"
    )
    service = CookieService(settings)
    service.set_browser("chrome")
    assert service.ytdlp_arguments() == ["--cookies-from-browser", "chrome"]


@pytest.mark.skipif(not ON_LINUX, reason="настоящий sys.platform Linux")
def test_real_linux_finds_flatpak_firefox(machine):
    """На настоящем Linux, без подмены платформы, Flatpak Firefox находится и уходит yt-dlp."""
    assert sys.platform.startswith("linux")
    folder = machine.install(*FIREFOX_PLACES["Flatpak"])

    assert cookies_module.installed_browsers() == ["firefox"]
    assert cookies_module.browser_source("firefox") == f"firefox:{folder}"
