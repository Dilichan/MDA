"""Пути приложения: данные, кеш, логи, временные файлы, поиск бинарников.

Поддерживаются два режима работы:

* обычный — данные лежат в ``%LOCALAPPDATA%\\MDA``;
* portable — данные лежат рядом с исполняемым файлом в каталоге ``data``.

Portable-режим включается наличием файла ``portable.txt`` рядом с ``.exe``
(или переменной окружения ``MEDIADL_PORTABLE=1``).
"""

from __future__ import annotations

import errno
import logging
import os
import shlex
import shutil
import sys
import sysconfig
from functools import lru_cache
from pathlib import Path

from PySide6.QtCore import QUrl

from mediadl import APP_NAME
from mediadl.utils.formatting import format_size

log = logging.getLogger(__name__)

_PORTABLE_MARKER = "portable.txt"

_DB_NAME = "mda.db"

# Приложение называлось Media Downloader. Данные прежних версий лежат в
# каталоге и файле базы со старым именем.
_LEGACY_APP_NAME = "MediaDownloader"
_LEGACY_DB_NAME = "mediadownloader.db"


def local_path(value: str) -> Path:
    """Превратить путь из QML в :class:`Path` без ручной правки ``file:``.

    ``FileDialog`` отдаёт URL, где пробелы, ``#`` и национальные символы
    закодированы. Простое удаление префикса оставляло ``%20`` в имени и
    ломало выбор таких файлов. Обычный путь и UNC-адрес остаются как есть.
    """
    text = str(value)
    url = QUrl(text)
    return Path(url.toLocalFile()) if url.isLocalFile() else Path(text)


def is_frozen() -> bool:
    """Приложение запущено из сборки PyInstaller."""
    return bool(getattr(sys, "frozen", False))


def executable_dir() -> Path:
    """Каталог, в котором лежит исполняемый файл (или корень исходников)."""
    if is_frozen():
        return Path(sys.executable).resolve().parent
    return project_root()


@lru_cache(maxsize=1)
def project_root() -> Path:
    """Корень репозитория (каталог, содержащий ``src``)."""
    return Path(__file__).resolve().parents[3]


def _package_dir(name: str) -> Path:
    """Каталог внутри пакета — и из исходников, и из сборки PyInstaller."""
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        bundled = Path(meipass) / "mediadl" / name
        if bundled.exists():
            return bundled
    return Path(__file__).resolve().parents[1] / name


def server_sources() -> Path:
    """Исходники сервера комнат — их приложение ставит на чужой VPS.

    Лежат вне пакета: сервер живёт своей жизнью на Linux и не зависит ни от
    Qt, ни от pydantic. В сборке они кладутся рядом с остальными данными,
    из исходников берутся из корня репозитория.
    """
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        bundled = Path(meipass) / "mediadl" / "server"
        if bundled.exists():
            return bundled
    return project_root() / "server"


def components_manifest() -> Path | None:
    """Описание компонентов — то же, по которому собран установщик.

    Оно едет в комплекте: список источников, откуда берутся FFmpeg,
    проигрыватель, Deno и yt-dlp, должен быть один. Две копии разошлись бы
    на первом же переезде компонента к другому издателю, и обновление
    молча перестало бы находить новое.
    """
    meipass = getattr(sys, "_MEIPASS", None)
    places = []
    if meipass:
        places.append(Path(meipass) / "mediadl" / "components.json")
    places.append(project_root() / "packaging" / "components.json")
    return next((item for item in places if item.is_file()), None)


def system_root() -> Path:
    """Каталог Windows. Оттуда берут системный tar — он читает 7z."""
    return Path(os.environ.get("SYSTEMROOT") or "C:" + os.sep + "Windows")


def qml_root() -> Path:
    """Каталог с QML."""
    return _package_dir("ui/qml")


def resources_root() -> Path:
    """Каталог ресурсов: значки, наборы оформления, изображения."""
    return _package_dir("resources")


def decky_plugin_archive() -> Path | None:
    """Встроенный в Linux-сборку архив плагина Decky.

    Архив не предлагается человеку отдельной загрузкой: AppImage несёт
    совместимую с собой копию и передаёт её уже установленному Decky Loader.
    """
    meipass = getattr(sys, "_MEIPASS", None)
    places = []
    if meipass:
        places.append(Path(meipass) / "mediadl" / "MDA.zip")
    places.append(project_root() / "linux" / "builds" / "MDA.zip")
    return next((item for item in places if item.is_file()), None)


@lru_cache(maxsize=1)
def is_portable() -> bool:
    if os.environ.get("MEDIADL_PORTABLE") == "1":
        return True
    return (executable_dir() / _PORTABLE_MARKER).exists()


def _adopt_legacy_data(base: Path) -> None:
    """Забрать данные, оставшиеся от прежнего имени приложения.

    Переименование в MDA сдвинуло и каталог данных, и файл базы. Без переноса
    пользователь при первом же обновлении потерял бы историю, настройки и
    cookies: они остались бы лежать рядом, но приложение искало бы их в
    другом месте. Перенос делается один раз — дальше старого каталога нет.

    Неудача переноса не должна мешать запуску: каталог мог остаться занятым
    предыдущим экземпляром. Тогда приложение стартует с чистыми данными, а в
    журнале остаётся, где искать прежние.
    """
    legacy = base.parent / _LEGACY_APP_NAME
    if not base.exists() and legacy.is_dir() and legacy != base:
        try:
            legacy.rename(base)
        except OSError as exc:
            log.warning("Данные прежней версии остались в %s: %s", legacy, exc)
            return

    # Спутники WAL живут только между запусками, но если предыдущий сеанс
    # завершился падением — в них лежат несохранённые записи истории.
    for suffix in ("", "-wal", "-shm"):
        old = base / f"{_LEGACY_DB_NAME}{suffix}"
        new = base / f"{_DB_NAME}{suffix}"
        if old.is_file() and not new.exists():
            try:
                old.rename(new)
            except OSError as exc:
                log.warning("Не удалось перенести базу %s: %s", old.name, exc)

    # Qt держит свой кеш в подкаталоге с именем приложения, поэтому после
    # переезда внутри остаётся папка прежнего имени. Пользы от неё нет:
    # Qt соберёт кеш заново под новым именем при первом же запуске.
    stale_cache = base / _LEGACY_APP_NAME
    if stale_cache.is_dir():
        shutil.rmtree(stale_cache, ignore_errors=True)


@lru_cache(maxsize=1)
def app_data_dir() -> Path:
    """Корневой каталог данных приложения."""
    if is_portable():
        base = executable_dir() / "data"
    elif sys.platform == "win32":
        local = os.environ.get("LOCALAPPDATA")
        base = Path(local) / APP_NAME if local else Path.home() / f".{APP_NAME.lower()}"
    else:
        # Linux: данные — по XDG, как у любого приложения рабочего стола.
        xdg = _absolute_xdg_path("XDG_DATA_HOME")
        base = (xdg or Path.home() / ".local" / "share") / APP_NAME
    _adopt_legacy_data(base)
    base.mkdir(mode=0o700, parents=True, exist_ok=True)
    if sys.platform.startswith("linux"):
        base.chmod(0o700)
    return base


def _sub(name: str) -> Path:
    path = app_data_dir() / name
    path.mkdir(parents=True, exist_ok=True)
    return path


def logs_dir() -> Path:
    return _sub("logs")


def temp_root() -> Path:
    """Корень временных каталогов: ``%LOCALAPPDATA%\\MDA\\temp``."""
    return _sub("temp")


def cache_dir() -> Path:
    return _sub("cache")


def thumbnails_dir() -> Path:
    return _sub("thumbnails")


def database_path() -> Path:
    return app_data_dir() / _DB_NAME


def statistics_path() -> Path:
    """Local archive owned by the application's logging worker."""
    return app_data_dir() / "statistics.sqlite3"


def settings_path() -> Path:
    return app_data_dir() / "settings.json"


def themes_dir() -> Path:
    """Наборы оформления пользователя: по подкаталогу на набор."""
    return _sub("themes")


def cookies_store_path() -> Path:
    """Локальная копия импортированного cookies.txt."""
    folder = _sub("cookies")
    store = folder / "cookies.txt"
    if sys.platform.startswith("linux"):
        folder.chmod(0o700)
        if store.is_file() and not store.is_symlink():
            store.chmod(0o600)
    return store


def task_temp_dir(task_id: str) -> Path:
    """Отдельный временный каталог задачи."""
    safe = "".join(ch for ch in task_id if ch.isalnum() or ch in "-_")[:64] or "task"
    path = temp_root() / safe
    path.mkdir(parents=True, exist_ok=True)
    return path


def default_download_dir() -> Path:
    """Папка загрузок по умолчанию: ``<Загрузки>\\Video``."""
    return (_known_downloads() or _xdg_downloads() or Path.home() / "Downloads") / "Video"


def removable_media_dirs(
    *,
    home: Path | None = None,
    mount_roots: tuple[Path, ...] | None = None,
) -> list[Path]:
    """Найти подключённые съёмные накопители на Linux.

    SteamOS монтирует SD-карту в ``/run/media/deck/<метка>``. Нативный
    ``FolderDialog`` Qt не всегда показывает этот каталог в боковой панели,
    хотя у AppImage есть к нему доступ. Возвращаем именно точки монтирования,
    а не весь ``/run/media``: так кнопка ведёт сразу к файлам пользователя.

    Аргументы нужны проверкам; приложение вызывает функцию без них.
    """
    if sys.platform == "win32":
        return []
    user_home = home or Path.home()
    user = user_home.name
    roots = mount_roots or (
        Path("/run/media") / user,
        Path("/run/media"),
        Path("/media") / user,
        Path("/media"),
    )
    found: list[Path] = []
    seen: set[Path] = set()
    for root in roots:
        try:
            children = sorted(
                (item for item in root.iterdir() if item.is_dir()),
                key=lambda item: item.name.casefold(),
            )
        except OSError:
            continue
        for item in children:
            # На общем корне первым уровнем бывает имя пользователя. Его
            # разворачиваем, иначе кнопка открыла бы лишний промежуточный
            # каталог вместо самой SD-карты.
            if item.name == user:
                try:
                    candidates = [child for child in item.iterdir() if child.is_dir()]
                except OSError:
                    candidates = []
            else:
                candidates = [item]
            for candidate in candidates:
                try:
                    resolved = candidate.resolve()
                except OSError:
                    resolved = candidate.absolute()
                if resolved not in seen:
                    seen.add(resolved)
                    found.append(candidate)
    return found


def xdg_config_dir() -> Path:
    """Каталог настроек рабочего стола вне Windows: ``$XDG_CONFIG_HOME`` или ``~/.config``."""
    return _absolute_xdg_path("XDG_CONFIG_HOME") or Path.home() / ".config"


def _absolute_xdg_path(variable: str) -> Path | None:
    """Вернуть XDG base directory, только если он задан абсолютным путём."""
    raw = os.environ.get(variable, "").strip()
    if not raw:
        return None
    candidate = Path(raw)
    return candidate if candidate.is_absolute() else None


def runtime_dir() -> Path | None:
    """Закрытый каталог сессии пользователя вне Windows.

    ``$XDG_RUNTIME_DIR``, а без него — ``/run/user/<uid>``, если он есть и
    наш. Службу MDA поднимает и бэкенд Decky, у которого окружения сессии
    нет, а окно запускается из сессии с переменной. Канал передачи окна и
    сокет API обязаны оказаться в одном каталоге у обоих — иначе ярлык не
    достучится до службы, которая держит замок.
    """
    if sys.platform == "win32":
        return None
    given = _absolute_xdg_path("XDG_RUNTIME_DIR")
    if given is not None:
        return given
    getuid = getattr(os, "getuid", None)
    if getuid is None:
        return None
    uid = getuid()
    session = Path(f"/run/user/{uid}")
    try:
        if session.is_dir() and session.stat().st_uid == uid:
            return session
    except OSError:
        pass
    return None


def autostart_entry() -> Path:
    """Ярлык автозапуска вне Windows: ``~/.config/autostart/mda.desktop``."""
    return xdg_config_dir() / "autostart" / f"{APP_NAME.lower()}.desktop"


# Где дистрибутивы держат общий набор корневых сертификатов — тот же список,
# что у стандартной библиотеки Go: Debian, Ubuntu, Arch и SteamOS; Fedora и
# RHEL (два места); openSUSE; Alpine.
_CA_BUNDLES = (
    "/etc/ssl/certs/ca-certificates.crt",
    "/etc/pki/tls/certs/ca-bundle.crt",
    "/etc/pki/ca-trust/extracted/pem/tls-ca-bundle.pem",
    "/etc/ssl/ca-bundle.pem",
    "/etc/ssl/cert.pem",
)


def system_ca_bundle() -> Path | None:
    """Системный набор корневых сертификатов для OpenSSL внутри сборки.

    Собранное приложение везёт OpenSSL от Ubuntu, а он ищет сертификаты там,
    где их держит Ubuntu (``/usr/lib/ssl``). На SteamOS, Arch и Fedora там
    пусто, и каждое обращение по HTTPS отказывало бы с
    CERTIFICATE_VERIFY_FAILED. ``None`` — указывать нечего: Windows берёт
    сертификаты из своего хранилища, а Python из исходников — системный и
    свои места знает сам.
    """
    if sys.platform == "win32" or not is_frozen():
        return None
    return next((Path(item) for item in _CA_BUNDLES if Path(item).is_file()), None)


def relaunch_command() -> list[str]:
    """Чем запустить это же приложение заново — для ярлыков вне Windows.

    Внутри AppImage ``sys.executable`` лежит во временной точке
    монтирования, которая у каждого запуска своя: ярлык на неё перестал бы
    работать после первого же выхода. Запускать надо сам файл AppImage —
    его путь кладёт в переменную ``APPIMAGE`` среда запуска AppImage.
    """
    if is_frozen():
        return [os.environ.get("APPIMAGE") or sys.executable]
    return [sys.executable, "-m", "mediadl.app.main"]


def _xdg_downloads() -> Path | None:
    """Папка загрузок Linux из ``user-dirs.dirs``, без исполнения shell-кода."""
    if sys.platform == "win32":
        return None
    try:
        lines = (xdg_config_dir() / "user-dirs.dirs").read_text(encoding="utf-8").splitlines()
    except OSError:
        return None

    for line in lines:
        if not line.lstrip().startswith("XDG_DOWNLOAD_DIR="):
            continue
        raw = line.split("=", 1)[1].strip()
        try:
            values = shlex.split(raw, comments=True, posix=True)
        except ValueError:
            return None
        if len(values) != 1:
            return None
        value = values[0]
        home = Path.home()
        if value == "$HOME" or value == "${HOME}":
            return home
        for marker in ("$HOME/", "${HOME}/"):
            if value.startswith(marker):
                # user-dirs.dirs встречается и с повторным разделителем.
                # Остаток не должен стать абсолютным путём и вытеснить HOME.
                return home / value[len(marker):].lstrip("/\\")
        candidate = Path(value)
        return candidate if candidate.is_absolute() else None
    return None


# FOLDERID_Downloads — папка «Загрузки», куда бы человек её ни перенёс.
_FOLDERID_DOWNLOADS = "374DE290-123F-4565-9164-39C4925E467B"


def _known_downloads() -> Path | None:
    """Настоящая папка «Загрузки» по Windows, а не «профиль + Downloads».

    Её переносят на другой диск через «Свойства → Расположение». Профиль
    плюс «Downloads» указывал на пустую старую папку на C:, и ролики
    уезжали туда, где человек их не ищет.
    """
    if sys.platform != "win32":
        return None
    try:
        import ctypes
        import uuid
        from ctypes import wintypes

        class Guid(ctypes.Structure):
            _fields_ = [
                ("data1", wintypes.DWORD),
                ("data2", wintypes.WORD),
                ("data3", wintypes.WORD),
                ("data4", ctypes.c_ubyte * 8),
            ]

        parsed = uuid.UUID(_FOLDERID_DOWNLOADS)
        folder_id = Guid(
            parsed.time_low, parsed.time_mid, parsed.time_hi_version,
            (ctypes.c_ubyte * 8).from_buffer_copy(parsed.bytes[8:]),
        )
        found = ctypes.c_wchar_p()
        shell32 = ctypes.windll.shell32
        shell32.SHGetKnownFolderPath.argtypes = [
            ctypes.POINTER(Guid), wintypes.DWORD, wintypes.HANDLE, ctypes.POINTER(ctypes.c_wchar_p)
        ]
        shell32.SHGetKnownFolderPath.restype = ctypes.HRESULT
        try:
            shell32.SHGetKnownFolderPath(ctypes.byref(folder_id), 0, None, ctypes.byref(found))
            return Path(found.value) if found.value else None
        finally:
            ctypes.windll.ole32.CoTaskMemFree(found)
    except OSError as error:
        # Не молча: иначе файлы тихо уедут в запасное место, и понять,
        # почему они не там, где человек их ищет, будет нечем.
        log.warning("Папку «Загрузки» узнать не вышло: %s", error)
        return None



def updates_bin_dir() -> Path:
    """Куда приложение кладёт обновлённые компоненты.

    Одно имя на поиск и на установку: пока путь собирали в двух модулях
    порознь, переезд каталога дал бы разбор ссылок одним файлом, а
    обновление — другим, и оба «работали» бы.
    """
    return app_data_dir() / "bin"


def _candidate_binary_dirs() -> list[Path]:
    """Где искать компоненты, в порядке старшинства.

    Обновлённое сильнее поставочного: приложение само обновляет FFmpeg,
    проигрыватель, Deno и yt-dlp в фоне и кладёт их в каталог данных.
    Ищи мы сначала рядом с программой — обновление ничего бы не меняло, а
    человек ждал бы починки, которая у него уже скачана.

    Одно правило на все четыре компонента: отдельная разборка «а этот
    откуда» у каждого разошлась бы ровно тогда, когда один обновился, а
    другой нет.
    """
    dirs: list[Path] = [updates_bin_dir()]
    if is_frozen():
        meipass = getattr(sys, "_MEIPASS", None)
        if meipass:
            dirs.append(Path(meipass) / "ffmpeg")
            dirs.append(Path(meipass) / "deno")
            dirs.append(Path(meipass) / "yt-dlp")
            dirs.append(Path(meipass))
        dirs.append(executable_dir() / "ffmpeg")
        dirs.append(executable_dir())
    # Запуск из исходников: компоненты лежат в vendor/, куда их кладёт
    # scripts/fetch_components.ps1. Linux-сборки компонентов — в
    # vendor-linux/: Windows-файлы из vendor/ Linux не годятся, и брать их
    # нельзя даже случайно.
    vendor = project_root() / ("vendor" if sys.platform == "win32" else "vendor-linux")
    dirs.append(vendor / "ffmpeg")
    dirs.append(vendor / "ffmpeg" / "bin")
    dirs.append(vendor / "mpv")
    dirs.append(vendor / "deno")
    dirs.append(vendor / "yt-dlp")
    return dirs


def find_binary(name: str, override: str | None = None) -> Path | None:
    """Найти бинарник (``ffmpeg``/``ffprobe``).

    Порядок поиска: явный путь из настроек → каталоги поставки → системный PATH.
    """
    exe = f"{name}.exe" if os.name == "nt" else name

    if override:
        candidate = Path(override).expanduser()
        if candidate.is_dir():
            candidate = candidate / exe
        if candidate.is_file():
            return candidate.resolve()

    for directory in _candidate_binary_dirs():
        candidate = directory / exe
        if candidate.is_file():
            return candidate.resolve()

    found = shutil.which(name)
    if found:
        return Path(found).resolve()
    return None


def find_library(filename: str) -> Path | None:
    """Найти динамическую библиотеку по полному имени файла.

    Отличается от ``find_binary`` тем, что имя передаётся целиком: у библиотек
    нет единого правила расширения, и ``libmpv-2.dll`` из «mpv» не выводится.
    """
    for directory in [*_candidate_binary_dirs(), *_system_library_dirs()]:
        candidate = directory / filename
        if candidate.is_file():
            return candidate.resolve()
    return None


def _system_library_dirs() -> list[Path]:
    """Где библиотеку находит сама система, если своей копии нет.

    Windows ищет DLL по PATH. Linux по PATH библиотек не ищет: загрузчик
    смотрит LD_LIBRARY_PATH и системные каталоги — туда libmpv кладёт
    пакет дистрибутива.
    """
    if sys.platform == "win32":
        return [Path(entry) for entry in os.environ.get("PATH", "").split(os.pathsep) if entry]
    found = [Path(entry) for entry in os.environ.get("LD_LIBRARY_PATH", "").split(os.pathsep) if entry]
    multiarch = sysconfig.get_config_var("MULTIARCH")
    if multiarch:
        found += [Path("/usr/local/lib") / multiarch, Path("/usr/lib") / multiarch]
    return [*found, Path("/usr/local/lib"), Path("/usr/lib64"), Path("/usr/lib")]


def free_space_bytes(path: Path) -> int:
    """Свободное место на диске, где расположен путь (каталог может не существовать)."""
    probe = path
    while not probe.exists() and probe != probe.parent:
        probe = probe.parent
    try:
        return shutil.disk_usage(probe).free
    except OSError:
        return 0


def require_free_space(reservations: list[tuple[Path, int]]) -> None:
    """Проверить одновременные дополнительные файлы на каждом томе.

    Уже существующие исходники учтены ОС в свободном месте. Здесь передают
    только будущие копии; пути на одном томе складываются. Это preflight,
    а не резервирование: другой процесс всё ещё может занять диск позднее.
    Неизвестный свободный объём не выдаётся за пустой или свободный диск.
    """
    volumes: dict[tuple[int, str], tuple[Path, int]] = {}
    for path, required in reservations:
        if required <= 0:
            continue
        probe = path.resolve()
        while not probe.exists() and probe != probe.parent:
            probe = probe.parent
        device = probe.stat().st_dev
        key = (device, probe.anchor.casefold() if device == 0 else "")
        previous = volumes.get(key)
        volumes[key] = (probe, required + (previous[1] if previous else 0))
    for probe, required in volumes.values():
        available = shutil.disk_usage(probe).free
        log.debug("Проверка места на диске: нужно=%s; свободно=%s байт", required, available)
        if available < required:
            raise OSError(
                errno.ENOSPC,
                f"Недостаточно места на диске: требуется примерно {format_size(required)}, "
                f"доступно {format_size(available)}.",
            )
