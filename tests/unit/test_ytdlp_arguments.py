"""Ключи yt-dlp, от которых зависит полноценная поддержка YouTube.

yt-dlp зовут отдельной программой, и всё, что приложение о ней решает,
превращается в ключи командной строки. Здесь проверяется, что решения
доезжают: движок JavaScript, путь к FFmpeg, повторы, предел скорости и
правило «свой User-Agent не навязываем».
"""

from pathlib import Path

import pytest

from mediadl.config.defaults import (
    DOWNLOAD_RETRIES,
    FRAGMENT_RETRIES,
    SOCKET_TIMEOUT_SECONDS,
)
from mediadl.config.settings import AppSettings
from mediadl.downloader.exceptions import ErrorCode, classify, refine_with_cookies
from mediadl.downloader.ytdlp_cli import (
    arguments_without_cookies,
    base_arguments,
    retry_without_cookies,
)


def value_of(arguments: list[str], key: str) -> str:
    """Что стоит за ключом. Ключа нет — пустая строка."""
    return arguments[arguments.index(key) + 1] if key in arguments else ""


def test_bundled_deno_is_passed_to_ytdlp(monkeypatch):
    """YouTube challenges должны решаться поставляемым runtime, а не системным."""
    deno = Path("C:/app/deno/deno.exe")
    monkeypatch.setattr("mediadl.downloader.ytdlp_cli.components.deno_path", lambda: deno)

    arguments = base_arguments(AppSettings())

    assert value_of(arguments, "--js-runtimes") == f"deno:{deno}"


def test_missing_deno_keeps_other_sites_working(monkeypatch):
    """Отсутствие runtime не должно ломать экстракторы, которым JavaScript не нужен."""
    monkeypatch.setattr("mediadl.downloader.ytdlp_cli.components.deno_path", lambda: None)

    assert "--js-runtimes" not in base_arguments(AppSettings())


def test_user_agent_is_left_to_ytdlp():
    """Ключевое требование: свой User-Agent не навязывается.

    Приложение подставляло один заголовок на все запросы — строку Chrome,
    записанную в коде. yt-dlp же выбирает его под каждый видеосервис: у
    YouTube он свой для каждого внутреннего клиента. Общая подмена ссорит
    заголовок с тем, от чьего имени запрошен адрес, и ответом приходит 403
    «Видеосервис не отдал файл».
    """
    arguments = base_arguments(AppSettings())

    assert "--user-agent" not in arguments, (
        "приложение снова навязывает заголовок yt-dlp"
    )
    assert "--add-headers" not in arguments


def test_debug_level_turns_on_ytdlp_details():
    """Ключевое требование: DEBUG значит DEBUG.

    Подробности yt-dlp включались отдельным флажком рядом с уровнем
    журнала. Человек ставил DEBUG, у него просили вывод yt-dlp — и не
    получали: флажок рядом остался выключенным.
    """
    settings = AppSettings()
    settings.advanced.log_level = "DEBUG"

    assert "--verbose" in base_arguments(settings)


def test_ordinary_level_keeps_the_log_readable():
    settings = AppSettings()
    settings.advanced.log_level = "INFO"

    assert "--verbose" not in base_arguments(settings)


def test_how_the_app_downloads_is_decided_by_the_app():
    """Ключевое требование: повторы и тайм-аут задаёт приложение.

    Раньше это были четыре поля на странице настроек, и рядом с ними жило
    невидимое `network.timeout`, которое перебивало видимое. Выставить их
    осмысленно, не зная устройства yt-dlp, всё равно нельзя, а неудачное
    значение оборачивается отказом, который пользователю не с чем связать.
    """
    arguments = base_arguments(AppSettings())

    assert value_of(arguments, "--socket-timeout") == str(SOCKET_TIMEOUT_SECONDS)
    assert value_of(arguments, "--retries") == str(DOWNLOAD_RETRIES)
    assert value_of(arguments, "--fragment-retries") == str(FRAGMENT_RETRIES)


def test_speed_limit_stays_with_the_user():
    """Оно не про устройство приложения, а про то, отдавать ли ему канал."""
    settings = AppSettings()
    settings.download.speed_limit_kib = 500

    assert value_of(base_arguments(settings), "--limit-rate") == "500K"
    assert "--limit-rate" not in base_arguments(AppSettings())


def test_speed_limit_is_not_copied_into_the_task():
    """Ключевое требование: снятый предел действует и на то, что уже в очереди.

    Предел копировался в задачу при добавлении, а воркер подставлял копию
    поверх настройки — но только когда она больше нуля. Включённый предел
    доходил до стоявших в очереди задач, а снятый до них не доходил: они
    продолжали качаться с прежним потолком, и объяснить это было нечем.
    """
    from mediadl.core.models import DownloadOptions

    assert "speed_limit_kib" not in DownloadOptions().model_dump()

    worker = Path("src/mediadl/downloader/download_worker.py").read_text(encoding="utf-8")
    assert "--limit-rate" not in worker, "воркер снова задаёт предел мимо настроек"


class TestFfmpegIsAlwaysAtHand:
    """FFmpeg лежит в комплекте — значит, yt-dlp обязан о нём знать всегда.

    Помнить про него должен был каждый вызывающий, и половина забыла:
    комната качала ролик без `ffmpeg_location`, yt-dlp отказывался
    склеивать дорожки, и ролик с YouTube у участника не скачивался вовсе.
    В журналах одного вечера это одиннадцать отказов на двоих — при том
    что FFmpeg был на месте и найден при запуске.
    """

    def test_it_is_found_without_being_named(self, monkeypatch):
        """Ключевое требование: не назвали — найдём сами."""
        monkeypatch.setattr(
            "mediadl.utils.paths.find_binary",
            lambda _name, _override=None: Path("C:/app/ffmpeg/ffmpeg.exe"),
        )

        arguments = base_arguments(AppSettings())

        assert value_of(arguments, "--ffmpeg-location") == str(Path("C:/app/ffmpeg"))

    def test_a_named_path_wins(self, monkeypatch):
        """Задача со своим FFmpeg берёт свой, а не найденный."""
        monkeypatch.setattr(
            "mediadl.utils.paths.find_binary",
            lambda _name, _override=None: Path("C:/app/ffmpeg/ffmpeg.exe"),
        )

        arguments = base_arguments(AppSettings(), ffmpeg_path=Path("D:/свой/ffmpeg.exe"))

        assert value_of(arguments, "--ffmpeg-location") == str(Path("D:/свой"))

    def test_without_ffmpeg_the_key_is_absent(self, monkeypatch):
        """Нет его на машине — не выдумываем путь: yt-dlp разберётся сам."""
        monkeypatch.setattr(
            "mediadl.utils.paths.find_binary",
            lambda _name, _override=None: None,
        )

        assert "--ffmpeg-location" not in base_arguments(AppSettings())


class TestCookiesDoNotBreakEverything:
    """Нечитаемые cookies браузера — не повод бросать загрузку.

    Открытый Chrome не отдаёт свою базу («Could not copy Chrome cookie
    database»), а его новое шифрование yt-dlp читать не умеет («Failed to
    decrypt with DPAPI»). В журналах вечера это девять отказов у двоих
    участников: не разбиралась ссылка, не качался ролик — хотя cookies
    нужны меньшинству ссылок.
    """

    def cookie_error(self) -> Exception:
        return Exception(
            "ERROR: Could not copy Chrome cookie database. "
            "See https://github.com/yt-dlp/yt-dlp/issues/7271 for more info"
        )

    def asked(self) -> list[str]:
        return ["--cookies-from-browser", "chrome", "--dump-single-json", "ссылка"]

    def test_the_work_is_repeated_without_them(self):
        """Ключевое требование: отказ из-за cookies — повтор без cookies."""
        seen: list[list[str]] = []

        def work(arguments):
            seen.append(list(arguments))
            if "--cookies-from-browser" in arguments:
                raise self.cookie_error()
            return "готово"

        answer = retry_without_cookies(self.asked(), work)

        assert answer == "готово"
        assert len(seen) == 2
        assert "--cookies-from-browser" not in seen[1]
        assert "--dump-single-json" in seen[1], "повтор потерял саму работу"

    def test_dpapi_is_the_same_trouble(self):
        def work(arguments):
            if "--cookies-from-browser" in arguments:
                raise Exception("ERROR: Failed to decrypt with DPAPI. See ...")
            return "готово"

        assert retry_without_cookies(self.asked(), work) == "готово"

    def test_another_failure_is_not_hidden(self):
        """Дело не в cookies — ошибка уходит наружу как есть."""
        def work(_arguments):
            raise RuntimeError("Video unavailable")

        with pytest.raises(RuntimeError):
            retry_without_cookies(self.asked(), work)

    def test_without_cookies_there_is_nothing_to_retry(self):
        """Cookies и не просили — повторять бессмысленно."""
        tries: list[int] = []

        def work(_arguments):
            tries.append(1)
            raise Exception("ERROR: Failed to decrypt with DPAPI")

        with pytest.raises(Exception, match="DPAPI"):
            retry_without_cookies(["--dump-single-json"], work)

        assert len(tries) == 1

    def test_the_file_of_cookies_steps_aside_too(self):
        """Свой файл cookies тоже бывает негодным — и тоже не роняет работу."""
        assert arguments_without_cookies(
            ["--cookies", "C:/куки.txt", "--dump-single-json"]
        ) == ["--dump-single-json"]

    def test_the_trouble_is_named_in_words(self):
        """Человеку нужно другое, чем при устаревших cookies: закрыть браузер."""
        known = classify(self.cookie_error())

        assert known.code is ErrorCode.COOKIES_UNREADABLE
        assert "браузер" in known.hint


class TestWhenCookiesAreOnButTheSiteStillAsks:
    """«Войдите в аккаунт» значит разное — смотря есть ли cookies.

    Без них их надо подключить; с подключёнными они больше не
    действуют, и подключать нечего — надо выгрузить файл заново.
    Подсказки у этих случаев противоположные.
    """

    def refusal(self):
        return classify(Exception("ERROR: Sign in to confirm you're not a bot"))

    def test_without_cookies_it_stays_a_request_to_sign_in(self):
        known = refine_with_cookies(self.refusal(), has_cookies=False)

        assert known.code is ErrorCode.AUTH_REQUIRED

    def test_with_cookies_it_becomes_expired_ones(self):
        known = refine_with_cookies(self.refusal(), has_cookies=True)

        assert known.code is ErrorCode.COOKIES_EXPIRED

    def test_other_failures_are_left_alone(self):
        removed = classify(Exception("ERROR: Video unavailable"))

        assert refine_with_cookies(removed, has_cookies=True).code is removed.code
