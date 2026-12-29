"""Откуда приложение берёт cookies и что честно говорит о неудаче.

Замер на настоящей машине, оба браузера пользователя настоящие:

* Chrome, пока открыт, не отдаёт свою базу — «Could not copy Chrome
  cookie database». Браузер у человека открыт всегда;
* Edge не отдаёт её и закрытым: с Chrome 127 браузеры Chromium шифруют
  cookies по-новому, и yt-dlp этого не умеет — «Failed to decrypt with
  DPAPI».

Отсюда два требования, которые здесь и проверяются: показывать только те
браузеры, что на машине есть, и уметь файл `cookies.txt` — он читается
всегда.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from mediadl.config.settings import AppSettings
from mediadl.services import cookies as cookies_module
from mediadl.services.cookies import CookieService, looks_like_cookie_file

NETSCAPE = (
    "# Netscape HTTP Cookie File\n"
    ".youtube.com\tTRUE\t/\tTRUE\t1800000000\tSID\tзначение\n"
)


@pytest.fixture
def service(tmp_path, monkeypatch):
    monkeypatch.setattr(
        cookies_module.paths, "cookies_store_path", lambda: tmp_path / "cookies" / "cookies.txt"
    )
    settings = AppSettings()
    monkeypatch.setattr(type(settings), "save", lambda _self, *_args: None)
    return CookieService(settings), settings


class TestOnlyWhatIsInstalled:
    def test_a_browser_without_a_profile_is_not_offered(self, monkeypatch):
        """Ключевое требование: в списке нет браузеров, которых нет.

        Список из девяти, восьми из которых у человека нет, — это не
        выбор, а угадайка: он ткнёт в первый попавшийся и узнает об
        отказе в середине загрузки.
        """
        monkeypatch.setattr(
            cookies_module, "browser_home",
            lambda name: Path("C:/что-то") if name == "chrome" else None,
        )

        assert cookies_module.installed_browsers() == ["chrome"]

    def test_on_another_system_the_list_is_empty(self, monkeypatch):
        monkeypatch.setattr(cookies_module.sys, "platform", "linux")

        assert cookies_module.browser_home("chrome") is None


class TestTheFile:
    def test_a_netscape_file_is_accepted(self, service, tmp_path):
        cookies, settings = service
        source = tmp_path / "cookies.txt"
        source.write_text(NETSCAPE, encoding="utf-8")

        ok, message = cookies.set_file(source)

        assert ok, message
        assert settings.cookies.file
        assert Path(settings.cookies.file).read_text(encoding="utf-8") == NETSCAPE

    def test_a_file_of_data_lines_is_accepted_too(self):
        """Часть расширений выгружает без шапки — это тот же формат."""
        assert looks_like_cookie_file(
            ".youtube.com\tTRUE\t/\tTRUE\t1800000000\tSID\tзначение\n"
        )

    def test_a_stranger_file_is_refused(self, service, tmp_path):
        """Человек выбирает файл в проводнике — значит, ошибётся."""
        cookies, settings = service
        source = tmp_path / "фильм.txt"
        source.write_text("это не cookies, а список покупок", encoding="utf-8")

        ok, message = cookies.set_file(source)

        assert not ok
        assert "не похоже" in message.lower()
        assert settings.cookies.file == ""

    def test_the_file_wins_over_the_browser(self, service, tmp_path):
        """Источник один: иначе непонятно, чьи cookies уехали в yt-dlp."""
        cookies, settings = service
        settings.cookies.browser = "chrome"
        source = tmp_path / "cookies.txt"
        source.write_text(NETSCAPE, encoding="utf-8")

        cookies.set_file(source)

        assert settings.cookies.browser == ""
        assert cookies.ytdlp_arguments()[0] == "--cookies"
        assert "--cookies-from-browser" not in cookies.ytdlp_arguments()

    def test_not_using_switches_the_file_off_too(self, service, tmp_path):
        """Ключевое требование: «Не использовать» выключает cookies целиком.

        Пункт с пустым значением приходит в set_browser(""). Раньше он
        очищал только браузер, а файл оставался: yt-dlp продолжала получать
        --cookies, хотя человеку сказали «отключено».
        """
        cookies, settings = service
        source = tmp_path / "cookies.txt"
        source.write_text(NETSCAPE, encoding="utf-8")
        cookies.set_file(source)

        cookies.set_browser("")

        assert cookies.ytdlp_arguments() == []
        assert settings.cookies.file == ""

    def test_choosing_a_browser_forgets_the_file(self, service, tmp_path):
        cookies, settings = service
        source = tmp_path / "cookies.txt"
        source.write_text(NETSCAPE, encoding="utf-8")
        cookies.set_file(source)

        cookies.set_browser("chrome")

        assert settings.cookies.file == ""

    def test_forgetting_removes_the_copy(self, service, tmp_path):
        """Cookies — то же, что пароль: «не использовать» должно и стирать."""
        cookies, settings = service
        source = tmp_path / "cookies.txt"
        source.write_text(NETSCAPE, encoding="utf-8")
        cookies.set_file(source)
        stored = Path(settings.cookies.file)

        cookies.forget()

        assert not stored.exists()
        assert cookies.ytdlp_arguments() == []

    def test_a_vanished_file_is_not_passed_to_ytdlp(self, service, tmp_path):
        cookies, settings = service
        settings.cookies.file = str(tmp_path / "нет.txt")

        assert cookies.ytdlp_arguments() == []


def refusing(monkeypatch, cookies_module, stderr: str) -> None:
    """yt-dlp отказалась читать cookies и объяснила это в stderr.

    Заглушка повторяет договор: отказ приходит кодом возврата и текстом,
    а файл cookies не появляется вовсе. Отдай она пустой успех — проверка
    подтвердила бы, что читается то, чего прочитать не удалось.
    """
    monkeypatch.setattr(cookies_module, "browser_home", lambda _name: Path("C:/x"))
    monkeypatch.setattr(
        cookies_module.ytdlp_cli,
        "run",
        lambda *_args, **_rest: cookies_module.ytdlp_cli.Finished(1, "", stderr),
    )


class TestSayingWhatWentWrong:
    def test_an_open_browser_is_named_as_the_reason(self, service, monkeypatch):
        """Ключевое требование: человек узнаёт причину, а не строку yt-dlp."""
        cookies, _settings = service
        refusing(monkeypatch, cookies_module,
                 "ERROR: Could not copy Chrome cookie database. See ...")

        ok, message = cookies.check_browser("chrome")

        assert not ok
        assert "закройте браузер" in message.lower()
        assert "cookies.txt" in message

    def test_new_encryption_is_named_too(self, service, monkeypatch):
        """Тут закрывать браузер бесполезно — помогает только файл."""
        cookies, _settings = service
        refusing(monkeypatch, cookies_module,
                 "ERROR: Failed to decrypt with DPAPI. See ...")

        ok, message = cookies.check_browser("edge")

        assert not ok
        assert "по-новому" in message
        assert "cookies.txt" in message

    def test_a_read_jar_is_a_success(self, service, monkeypatch):
        """Файл с cookies появился — значит, браузер отдал свою базу.

        Успех определяется по файлу, а не по коду возврата: yt-dlp по
        дороге стучится в закрытый порт и честно завершается с ошибкой.
        Считай мы успехом код возврата — не работало бы никогда.
        """
        cookies, _settings = service
        monkeypatch.setattr(cookies_module, "browser_home", lambda _name: Path("C:/x"))

        def pretend(arguments, **_rest):
            jar = Path(list(arguments)[list(arguments).index("--cookies") + 1])
            row = "\t".join(
                (".сайт.example", "TRUE", "/", "FALSE", "0", "имя", "значение")
            )
            jar.write_text(
                f"# Netscape HTTP Cookie File\n{row}\n",
                encoding="utf-8",
            )
            return cookies_module.ytdlp_cli.Finished(1, "", "ERROR: connection refused")

        # Подменяем сам запуск процесса, а не `run`: так проверка идёт через
        # `private_cookies`, как у настоящего вызова.
        monkeypatch.setattr(cookies_module.ytdlp_cli, "_run", pretend)

        ok, message = cookies.check_browser("chrome")

        assert ok, message
        assert "записей 1" in message

    def test_the_probe_never_leaves_the_machine(self):
        """Ключевое требование: проверка cookies не ходит в интернет.

        Прочитать cookies отдельной командой yt-dlp не умеет — она берётся
        за них, только когда собирается куда-то идти. Идём поэтому в
        закрытый порт своей же машины.
        """
        assert cookies_module.NOWHERE.startswith("http://127.0.0.1:")

    def test_a_missing_browser_is_told_apart(self, service, monkeypatch):
        cookies, _settings = service
        monkeypatch.setattr(cookies_module, "browser_home", lambda _name: None)

        ok, message = cookies.check_browser("opera")

        assert not ok
        assert "не найден" in message
