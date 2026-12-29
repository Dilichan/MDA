"""Cookies для yt-dlp: браузер или файл, и честный ответ о том, что вышло.

Cookies нужны там, где видеосервис требует войти в аккаунт: приватная
запись, возрастное ограничение, «подтвердите, что вы не робот». Четыре
записи в каталоге ошибок отправляют пользователя именно сюда.

**Чтение у браузера работает не всегда, и это не наша беда.** Замер на
машине пользователя, оба браузера настоящие:

* Chrome, пока открыт, не отдаёт свою базу вовсе — «Could not copy Chrome
  cookie database». Просить человека закрыть браузер ради загрузки —
  плохой ответ: браузер у него открыт всегда;
* Edge не отдаёт их и закрытым: с Chrome 127 браузеры Chromium шифруют
  cookies по-новому (App-Bound Encryption), а yt-dlp этого пока не умеет —
  «Failed to decrypt with DPAPI».

Поэтому способов два, и второй не запасной, а равный: файл ``cookies.txt``,
выгруженный расширением браузера. Он читается всегда и не зависит ни от
того, открыт ли браузер, ни от того, как он шифрует свою базу.

Требования безопасности, которые реализует модуль:

* содержимое никогда не пишется в лог и не попадает в отчёт об ошибке;
* файл лежит в каталоге данных приложения — там же, где база и настройки;
* отключается одним действием — выбором «Не использовать».
"""

from __future__ import annotations

import contextlib
import logging
import os
import sys
import tempfile
from collections.abc import Callable
from dataclasses import dataclass
from itertools import islice
from pathlib import Path
from uuid import uuid4

from mediadl.config.settings import AppSettings
from mediadl.downloader import ytdlp_cli
from mediadl.utils import paths

log = logging.getLogger(__name__)

# Браузеры, поддерживаемые yt-dlp для чтения cookies.
SUPPORTED_BROWSERS = frozenset({
    "chrome", "chromium", "edge", "firefox", "brave", "opera", "vivaldi", "safari", "whale",
})

# Где браузеры Windows держат свой профиль. Нужен факт установки: список
# из девяти браузеров, восьми из которых у человека нет, — это не выбор,
# а угадайка. Пути платформенные, и на чужой системе список пуст.
BROWSER_HOMES: dict[str, tuple[str, str]] = {
    "chrome": ("LOCALAPPDATA", "Google/Chrome/User Data"),
    "chromium": ("LOCALAPPDATA", "Chromium/User Data"),
    "edge": ("LOCALAPPDATA", "Microsoft/Edge/User Data"),
    "brave": ("LOCALAPPDATA", "BraveSoftware/Brave-Browser/User Data"),
    "vivaldi": ("LOCALAPPDATA", "Vivaldi/User Data"),
    "whale": ("LOCALAPPDATA", "Naver/Naver Whale/User Data"),
    "firefox": ("APPDATA", "Mozilla/Firefox/Profiles"),
    "opera": ("APPDATA", "Opera Software/Opera Stable"),
}

# Где те же браузеры держат профиль под Linux, по порядку поиска: обычная
# установка, затем Flatpak и Snap. «config» — каталог настроек по XDG
# (обычно ~/.config), «home» — домашний каталог. Firefox 147+ в новых
# установках кладёт профиль по XDG, прежние — в ~/.mozilla. На Steam Deck
# браузеры обычно стоят из Flatpak, а эти каталоги yt-dlp сам не ищет.
LINUX_BROWSER_HOMES: dict[str, tuple[tuple[str, str], ...]] = {
    "chrome": (
        ("config", "google-chrome"),
        ("home", ".var/app/com.google.Chrome/config/google-chrome"),
    ),
    "chromium": (
        ("config", "chromium"),
        ("home", ".var/app/org.chromium.Chromium/config/chromium"),
        ("home", "snap/chromium/common/chromium"),
    ),
    "edge": (
        ("config", "microsoft-edge"),
        ("home", ".var/app/com.microsoft.Edge/config/microsoft-edge"),
    ),
    "brave": (
        ("config", "BraveSoftware/Brave-Browser"),
        ("home", ".var/app/com.brave.Browser/config/BraveSoftware/Brave-Browser"),
    ),
    "vivaldi": (
        ("config", "vivaldi"),
        ("home", ".var/app/com.vivaldi.Vivaldi/config/vivaldi"),
    ),
    "opera": (
        ("config", "opera"),
        ("home", ".var/app/com.opera.Opera/config/opera"),
    ),
    "firefox": (
        ("home", ".mozilla/firefox"),
        ("config", "mozilla/firefox"),
        ("home", ".var/app/org.mozilla.firefox/.mozilla/firefox"),
        ("home", ".var/app/org.mozilla.firefox/config/mozilla/firefox"),
        ("home", "snap/firefox/common/.mozilla/firefox"),
    ),
}

# Как выглядит начало файла, выгруженного расширением. Проверяем не ради
# строгости формата, а чтобы человек не выбрал по ошибке чужой файл.
NETSCAPE_MARKS = ("# netscape http cookie file", "# http cookie file")

# Потолок на файл cookies. Настоящий весит десятки килобайт; всё, что
# больше мегабайта, — не он.
MAX_FILE_BYTES = 4 * 1024 * 1024
COOKIE_DISABLED_MESSAGE = "Использование cookies отключено"
_MANAGED_PREFIX = ".mda-cookie-"
_SWEEP_LIMIT = 64


@dataclass(slots=True)
class CookieStatus:
    browser: str = ""
    file: str = ""

    @property
    def summary(self) -> str:
        if self.file:
            return "Используется файл cookies"
        if self.browser:
            return f"Используются cookies браузера ({self.browser})"
        return "Cookies не используются"


def browser_home(browser: str) -> Path | None:
    """Каталог профиля браузера или ``None``, если его тут нет."""
    if sys.platform.startswith("linux"):
        return _linux_home(browser)
    if sys.platform != "win32":
        return None
    place = BROWSER_HOMES.get(browser)
    if place is None:
        return None
    base = os.environ.get(place[0], "")
    if not base:
        return None
    home = Path(base) / place[1]
    return home if home.is_dir() else None


def _linux_home(browser: str) -> Path | None:
    bases = {"home": Path.home(), "config": paths.xdg_config_dir()}
    for base, relative in LINUX_BROWSER_HOMES.get(browser, ()):
        home = bases[base] / relative
        if home.is_dir():
            return home
    return None


def installed_browsers() -> list[str]:
    """Браузеры, которые на этой машине действительно есть."""
    return [name for name in sorted(SUPPORTED_BROWSERS) if browser_home(name) is not None]


def browser_source(browser: str) -> str:
    """Значение ключа ``--cookies-from-browser`` для браузера.

    Под Windows yt-dlp находит профиль сам. Под Linux — не всегда: Flatpak,
    Snap и профиль Firefox по XDG лежат там, где он не ищет. Поэтому там
    каталог называется явно — тот же, по которому браузер признан
    установленным. Иначе в списке браузер был бы, а cookies — нет.
    """
    if sys.platform == "win32":
        return browser
    home = browser_home(browser)
    return f"{browser}:{home}" if home is not None else browser


def looks_like_cookie_file(text: str) -> bool:
    """Похоже ли начало файла на выгрузку cookies."""
    for line in text.splitlines()[:5]:
        cleaned = line.strip().lower()
        if any(cleaned.startswith(mark) for mark in NETSCAPE_MARKS):
            return True
        # Строка данных: домен, флаги и значение — семь полей через табуляцию.
        if not cleaned.startswith("#") and len(line.split("\t")) >= 6:
            return True
    return False


def copy_cookie_file(
    source: Path, target: Path, *, cancelled: Callable[[], bool] = lambda: False,
) -> tuple[bool, str]:
    """Validate and atomically publish one private copy, without settings access.

    Async callers give each attempt its own target. Cancellation can then
    remove a late publication without touching a newer accepted file.
    """
    if cancelled():
        return False, ""
    try:
        with source.open("rb") as stream:
            contents = stream.read(MAX_FILE_BYTES + 1)
    except OSError:
        log.warning("Не удалось прочитать выбранный файл cookies")
        return False, "Не удалось прочитать файл cookies"
    if len(contents) > MAX_FILE_BYTES:
        return False, "Файл слишком большой для cookies — похоже, это не он"
    head = contents[:4096].decode("utf-8", errors="replace")
    if not looks_like_cookie_file(head):
        return False, (
            "Это не похоже на файл cookies. Нужен cookies.txt, выгруженный "
            "расширением браузера"
        )

    temporary: Path | None = None
    published = False
    try:
        if cancelled():
            return False, ""
        target.parent.mkdir(parents=True, exist_ok=True)
        descriptor, name = tempfile.mkstemp(prefix=".cookies-", dir=target.parent)
        temporary = Path(name)
        with os.fdopen(descriptor, "wb") as saved:
            saved.write(contents)
            saved.flush()
            os.fsync(saved.fileno())
        if cancelled():
            return False, ""
        temporary.replace(target)
        published = True
        if cancelled():
            target.unlink(missing_ok=True)
            return False, ""
        log.info("Взят файл cookies, строк: %s", head.count("\n"))
        return True, "Файл cookies принят"
    except OSError:
        log.warning("Не удалось сохранить локальную копию cookies")
        return False, "Не удалось сохранить файл cookies"
    finally:
        if temporary is not None:
            with contextlib.suppress(OSError):
                temporary.unlink(missing_ok=True)
        if published and cancelled():
            with contextlib.suppress(OSError):
                target.unlink(missing_ok=True)


def managed_cookie_file(path: Path, store: Path) -> bool:
    """Only our private copies may be retired, never a user's source file."""
    if path.parent != store.parent:
        return False
    if path == store:
        return True
    marker = path.name.removeprefix(_MANAGED_PREFIX).removesuffix(".txt")
    return (
        path.name == f"{_MANAGED_PREFIX}{marker}.txt"
        and len(marker) == 32 and all(char in "0123456789abcdef" for char in marker)
    )


def clean_cookie_files(
    store: Path, retired: tuple[Path, ...], keep: frozenset[Path], *, sweep: bool = True,
) -> tuple[tuple[Path, ...], tuple[Path, ...]]:
    """Bounded orphan sweep plus non-coalescible explicit retire obligations."""
    candidates = set(retired)
    if sweep:
        try:
            with os.scandir(store.parent) as entries:
                candidates.update(
                    Path(entry.path) for entry in islice(entries, _SWEEP_LIMIT)
                    if managed_cookie_file(Path(entry.path), store)
                )
        except OSError:
            log.warning("Не удалось просмотреть локальные копии cookies")
    removed, failed = [], []
    for path in candidates:
        if path in keep or not managed_cookie_file(path, store):
            continue
        try:
            path.unlink(missing_ok=True)
            removed.append(path)
        except OSError:
            log.warning("Не удалось удалить старую локальную копию cookies")
            failed.append(path)
    return tuple(removed), tuple(failed)


class CookieService:
    """Откуда брать cookies: браузер, файл или ниоткуда."""

    def __init__(self, settings: AppSettings) -> None:
        self._settings = settings
        # Migrate the permissions of our existing copy, not the user's source.
        self.store = paths.cookies_store_path()

    def new_file_target(self) -> Path:
        """No I/O: async attempts never replace another attempt's target."""
        return self.store.with_name(f"{_MANAGED_PREFIX}{uuid4().hex}.txt")

    def use_file(self, path: Path) -> int:
        """GUI-only adoption after the worker has published a complete copy."""
        self._settings.cookies.file = str(path)
        self._settings.cookies.browser = ""
        return self._settings.request_save()

    # ------------------------------------------------------------ управление

    def set_browser(self, browser: str) -> tuple[bool, str]:
        """Использовать cookies установленного браузера.

        Только запоминает выбор. Читаются ли cookies, говорит `check_browser`:
        это запуск yt-dlp на секунды, и зовут его не из потока интерфейса.
        """
        normalized = (browser or "").strip().lower()
        if not normalized:
            return self.forget()
        ok, message, _revision = self.choose_browser(browser)
        return ok, message

    def choose_browser(self, browser: str) -> tuple[bool, str, int]:
        """GUI-only source change; the async owner handles private file cleanup."""
        normalized = (browser or "").strip().lower()
        if normalized and normalized not in SUPPORTED_BROWSERS:
            return False, f"Браузер «{browser}» не поддерживается", -1

        self._settings.cookies.browser = normalized
        # Источник один: иначе непонятно, чьи cookies поехали в yt-dlp.
        self._settings.cookies.file = ""
        revision = self._settings.request_save()

        log.info("Выбраны cookies браузера: %s", normalized)
        return True, "", revision

    def set_file(self, path: Path) -> tuple[bool, str]:
        """Взять cookies из файла, выгруженного расширением браузера."""
        ok, message = copy_cookie_file(path, self.store)
        if ok:
            self.use_file(self.store)
        return ok, message

    def forget(self) -> tuple[bool, str]:
        """Перестать пользоваться cookies и убрать копию файла."""
        previous = self._settings.cookies.file
        self._settings.cookies.browser = ""
        self._settings.cookies.file = ""
        self._settings.request_save()
        clean_cookie_files(
            self.store, (Path(previous),) if previous else (), frozenset(),
        )
        log.info("Использование cookies отключено")
        return True, COOKIE_DISABLED_MESSAGE

    # ------------------------------------------------------------ проверка

    def check_browser(
        self, browser: str, *, cancelled: Callable[[], bool] | None = None,
        settings_payload: str | None = None,
    ) -> tuple[bool, str]:
        """Прочитать cookies браузера прямо сейчас и сказать, что вышло.

        Проверка настоящая, а не по списку: у Chrome с открытым окном и у
        Edge с новым шифрованием ответ разный, и человеку нужен именно
        он — иначе он узнает о проблеме в середине загрузки.
        """
        if browser_home(browser) is None:
            return False, f"Браузер {browser} на этом компьютере не найден"

        with tempfile.TemporaryDirectory(prefix="mediadl-cookies-") as folder:
            jar_file = Path(folder) / "cookies.txt"
            try:
                settings = (
                    AppSettings.model_validate_json(settings_payload)
                    if settings_payload is not None else self._settings
                )
                done = ytdlp_cli.run([
                    *ytdlp_cli.base_arguments(settings),
                    "--cookies-from-browser", browser_source(browser),
                    "--cookies", str(jar_file),
                    "--simulate",
                    "--no-download",
                    "--", NOWHERE,
                ], timeout=90, cancelled=cancelled)
            except Exception as error:
                return False, self._explain(browser, error)

            found = _cookie_lines(jar_file)
            if found:
                return True, f"Cookies браузера {browser} читаются: записей {found}"
            return False, self._explain(browser, done.stderr)

    def _explain(self, browser: str, error: object) -> str:
        """Отказ словами человека, а не строкой из yt-dlp."""
        text = str(error).lower()
        if "could not copy" in text:
            return (
                f"{browser.capitalize()} держит свою базу cookies, пока открыт. "
                f"Закройте браузер или возьмите файл cookies.txt"
            )
        if "dpapi" in text or "decrypt" in text:
            return (
                f"{browser.capitalize()} шифрует cookies по-новому, и yt-dlp их "
                f"читать не умеет. Помогает только файл cookies.txt"
            )
        return f"Не удалось прочитать cookies браузера {browser}"

    # ------------------------------------------------------------ состояние

    def status(self) -> CookieStatus:
        return CookieStatus(
            browser=self._settings.cookies.browser, file=self._settings.cookies.file
        )

    @property
    def has_cookies(self) -> bool:
        return bool(self._settings.cookies.browser or self._settings.cookies.file)

    # ------------------------------------------------------------ для yt-dlp

    def ytdlp_arguments(self) -> list[str]:
        """Ключи командной строки yt-dlp для cookies. Значения наружу не уходят.

        Файл сильнее браузера: человек, указавший файл, сделал это
        осознанно, а браузер стоит в настройках у большинства и подошёл бы
        всегда.
        """
        file = self._settings.cookies.file
        if file and Path(file).is_file():
            return ["--cookies", file]
        browser = self._settings.cookies.browser
        if browser and browser in SUPPORTED_BROWSERS:
            return ["--cookies-from-browser", browser_source(browser)]
        return []


# Куда стучимся, чтобы заставить yt-dlp прочитать cookies браузера.
#
# Прочитать их отдельной командой нельзя: yt-dlp берётся за них, только
# когда собирается куда-то идти. Поэтому идём в закрытый порт своей же
# машины — соединение не удастся мгновенно и ни один байт не покинет
# компьютер, а cookies к этому моменту уже прочитаны и выгружены в файл.
NOWHERE = "http://127.0.0.1:9/"


def _cookie_lines(path: Path) -> int:
    """Сколько cookies yt-dlp успела выгрузить. Файла нет — ни одной."""
    if not path.is_file():
        return 0
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return 0
    return sum(
        1 for line in text.splitlines() if line.strip() and not line.startswith("#")
    )
