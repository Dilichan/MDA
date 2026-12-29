"""Компоненты обновляются сами: FFmpeg, проигрыватель, Deno и yt-dlp.

Зачем это. Видеосервисы ломают чужие клиенты каждую неделю, и починка
приезжает новой версией yt-dlp — иногда через день. FFmpeg и проигрыватель
живут спокойнее, но и у них выходят исправления, которых человек ждать не
должен. Ждать нашей сборки ради чужой починки бессмысленно: человек видит
«Видеосервис не отдал файл» и сделать ничего не может.

Установщик при этом остаётся полным: все компоненты приезжают с ним, и
приложение работает сразу — хоть офлайн. Обновление — надстройка, которая
молчит без сети.

Правила, которые делают это безопасным, и менять их нельзя:

* **рабочий файл не бывает недописанным.** Новый сначала целиком кладётся
  рядом, затем публикуется атомарной заменой. До первого обращения ставятся
  обязательные компоненты; в фоне — только явно необязательный помощник;
* **скачанное спрашивают, кто оно.** Программу запускают, библиотеку
  загружают и спрашивают версию её API. Не ответила — выбрасываем, не
  ставя;
* **до запуска сверяют SHA-256 издателя.** Выпуск без суммы не ставится,
  HTTPS нельзя понизить редиректом, а загрузка и распаковка ограничены по
  размеру;
* **отказ откатывается молча.** Не запустился — возвращаемся на то, что
  пришло с установщиком, и пишем строку в журнал. Человек обновления не
  просил и разбираться с его последствиями не должен;
* **где искать свежее, сказано в одном месте** — `packaging/components.json`.
  По нему же собирается установщик, поэтому источник компонента описан
  один раз, а не дважды.
"""

from __future__ import annotations

import contextlib
import ctypes
import hashlib
import http.client
import json
import logging
import lzma
import re
import shutil
import ssl
import stat
import sys
import tarfile
import tempfile
import time
import urllib.error
import urllib.request
import uuid
import zipfile
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from threading import Event
from typing import IO
from urllib.parse import urljoin, urlsplit

from mediadl.downloader import ytdlp_cli
from mediadl.media.ffmpeg_service import FFmpegService
from mediadl.media.hardware_encoder import HardwareEncoderDetector
from mediadl.services import cleanup
from mediadl.utils import network, paths, processes

log = logging.getLogger(__name__)

# Как часто ходить за новостями. Чаще незачем: yt-dlp выпускается раз в
# несколько дней, остальные реже, а лишние запросы к чужому серверу —
# плохие манеры.
CHECK_EVERY_HOURS = 12

ANSWER_TIMEOUT = 20.0
DOWNLOAD_TIMEOUT = 600.0

# Меньше этого не бывает ни один наш компонент: самый лёгкий — Deno под
# тридцать мегабайт в архиве. Обрезанная загрузка иначе прошла бы за
# настоящую.
LEAST_SIZE = 1024 * 1024

# Внешний сервер не выбирает, сколько занять памяти и диска пользователя.
# Значения с большим запасом покрывают нынешние FFmpeg/libmpv/Deno.
MAX_DOWNLOAD_BYTES = 512 * 1024**2
MAX_UNPACKED_BYTES = 1536 * 1024**2
MAX_ARCHIVE_ENTRIES = 20_000
MAX_METADATA_BYTES = 2 * 1024**2
DOWNLOAD_CHUNK_BYTES = 256 * 1024

# Рабочие каталоги обновления живут в управляемом temp приложения. Имя
# содержит метку запуска: следующий процесс отличает свои файлы от остатков
# аварийно завершённого и убирает только чужие.
UPDATE_DIR_PREFIX = "component-"
STAGED_FILE_PREFIX = ".mda-update-"
LEGACY_DIR_PREFIX = "mediadl-update-"


@dataclass(frozen=True, slots=True)
class Release:
    """Что предлагает выпуск: версия, адрес архива и вид упаковки."""

    name: str
    version: str
    url: str
    archive: str
    files: tuple[str, ...]
    # Важный компонент ставится до главного окна. Фоновым может быть лишь
    # помощник, без которого основные функции уже работают.
    startup_required: bool = True
    # Без заранее полученной от издателя суммы бинарник нельзя ни запускать,
    # ни загружать как DLL. HTTPS защищает дорогу, но не подмену артефакта.
    sha256: str = ""
    download_size: int = 0


def blocks_startup(release: Release) -> bool:
    """Нужно ли закончить установку до открытия главного окна."""
    return release.startup_required


def bin_dir() -> Path:
    """Куда кладём обновлённое. Установщик убирает этот каталог целиком."""
    return paths.updates_bin_dir()


def work_root() -> Path:
    """Управляемый каталог загрузок, который чистит следующий запуск."""
    return paths.temp_root() / "обновления-компонентов"


def sweep_update_leftovers() -> int:
    """Убрать рабочие файлы прошлых аварийных запусков."""
    removed = cleanup.sweep_foreign(work_root(), prefix=UPDATE_DIR_PREFIX)

    # До 1.18.2 TemporaryDirectory создавался в системном TEMP без метки
    # процесса. Однократно подбираем и эти остатки. Одновременно обновляться
    # два экземпляра MDA не могут: второй отсеивает single-instance lock.
    legacy_root = Path(tempfile.gettempdir())
    for entry in legacy_root.glob(f"{LEGACY_DIR_PREFIX}*"):
        if cleanup.remove_path(entry):
            removed += 1
    if removed:
        log.info("Убрано аварийных каталогов обновления: %s", removed)
    return removed


def manifest() -> list[dict]:
    """Описание компонентов — то же, по которому собран установщик.

    Оно едет в комплекте приложения: иначе список источников пришлось бы
    держать в двух местах, и они разошлись бы на первом же переезде
    компонента к другому издателю.

    Раздел — для своей системы: Windows-файлы Linux не годятся, и у Linux
    свой список в той же описи.
    """
    file = paths.components_manifest()
    if file is None:
        log.info("Описание компонентов не найдено — обновлять нечего")
        return []
    section = "components" if sys.platform == "win32" else "linux"
    try:
        return list(json.loads(file.read_text(encoding="utf-8"))[section])
    except (OSError, ValueError, KeyError) as error:
        log.warning("Описание компонентов не прочиталось: %s", error)
        return []


def _state() -> Path:
    return bin_dir() / "установлено.json"


def installed_versions() -> dict[str, str]:
    """Что уже обновлено и до какой версии. Пусто — обновлений не было."""
    return _read_dict(_state())


def _read_dict(path: Path) -> dict:
    """Словарь из JSON в каталоге данных. Нет файла — пусто, и это норма.

    Испорченный файл — не норма: о нём пишется в журнал, и он убирается,
    чтобы следующая запись его пересоздала. Молчать здесь нельзя: без
    списка установленного обновление считало бы поставочную версию
    текущей и качало бы одно и то же при каждом запуске.
    """
    try:
        found = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as error:
        log.warning("Файл состояния %s не читается: %s", path.name, error)
        with contextlib.suppress(OSError):
            path.unlink()
        return {}
    if not isinstance(found, dict):
        log.warning("Файл состояния %s не словарь, убираю", path.name)
        with contextlib.suppress(OSError):
            path.unlink()
        return {}
    return found


def _write_dict(path: Path, value: dict) -> bool:
    """Атомарно записать состояние, не оставив обрезанный JSON."""
    staged = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        staged.write_text(
            json.dumps(value, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        staged.replace(path)
        return True
    except OSError as error:
        log.warning("Файл состояния %s не записался: %s", path.name, error)
        return False
    finally:
        _remove(staged)


def remember_version(name: str, version: str) -> bool:
    known = installed_versions()
    known[name] = version
    return _write_dict(_state(), known)


def forget_version(name: str) -> bool:
    known = installed_versions()
    if known.pop(name, None) is None:
        return True
    return _write_dict(_state(), known)


def _marker() -> Path:
    return bin_dir() / "проверено.json"


def checked_recently() -> bool:
    """Ходили ли за новостями недавно."""
    try:
        stamp = float(_read_dict(_marker()).get("время", 0))
    except (TypeError, ValueError):
        return False
    return (time.time() - stamp) < CHECK_EVERY_HOURS * 3600


def remember_check() -> None:
    _write_dict(_marker(), {"время": time.time()})


# ------------------------------------------------------------ годен ли файл
#
# «Запускается» — мало. Новая версия компонента может запускаться и при
# этом не уметь того, на чём стоит приложение: FFmpeg без libx264 не
# соберёт ни одного ролика, libmpv с другим номером ABI не даст ни одной
# функции, которую мы у неё зовём.
#
# Поэтому у каждого компонента спрашивают ровно то, чем мы пользуемся, —
# это и есть точки соприкосновения, названные вслух.

# Какой ABI проигрывателя мы умеем. Номер меняется, когда меняются сами
# функции: с чужим номером имена, которые мы связываем при загрузке,
# просто не найдутся, и приложение упадёт на первом же ролике.
MPV_API_MAJOR = 2

# Чем кодируем и что накладываем. Всё это перечисляет сам FFmpeg.
NEEDED_ENCODERS = ("libx264", "aac")
NEEDED_FILTER = "subtitles"


def fit_for_us(file: Path, called: str = "", *, stop: Event | None = None) -> bool:
    """Годен ли компонент для этого приложения, а не вообще.

    Спрашивается то, чем мы пользуемся. Проверка «запустился» пропустила
    бы FFmpeg без нужного кодировщика: он бодро печатает версию, а ролики
    после обновления перестают собираться — и виноватым выглядит
    приложение.
    """
    name = (called or file.name).lower()
    if not works(file, called=name, stop=stop):
        return False
    if _tool_name(file, name) == "ffmpeg":
        return _ffmpeg_can_do(file, stop=stop)
    if _tool_name(file, name) == "ffprobe":
        return _ffprobe_speaks_json(file, stop=stop)
    if stop is not None and stop.is_set():
        return False
    if _is_library(name):
        return _mpv_abi_is_ours(file)
    return True


def _ffmpeg_can_do(file: Path, *, stop: Event | None = None) -> bool:
    """Есть ли кодировщики и фильтр, без которых нам нечем работать.

    Таблицы FFmpeg разбирает тот же код, что выбирает кодировщик в media/.
    Своя проверка подстрокой находила «aac» в описании любого декодера и
    «libx264» в «libx264rgb» — и признавала годным FFmpeg, которым потом
    нечем собрать ролик.
    """
    detector = HardwareEncoderDetector(file)
    available = detector.encoders(stop=stop)
    missing = [name for name in NEEDED_ENCODERS if name not in available]
    if missing:
        log.warning("В новом FFmpeg нет кодировщиков: %s", ", ".join(missing))
        return False
    if NEEDED_FILTER not in detector.filters(stop=stop):
        log.warning("В новом FFmpeg нет фильтра %s", NEEDED_FILTER)
        return False
    return True


def _ffprobe_speaks_json(file: Path, *, stop: Event | None = None) -> bool:
    """Отвечает ли FFprobe тем же JSON, который приложение разбирает."""
    answer = _say(
        file,
        ["-hide_banner", "-loglevel", "quiet", "-print_format", "json",
         "-show_program_version"], stop=stop,
    )
    try:
        return "program_version" in json.loads(answer or "{}")
    except ValueError:
        log.warning("Новый FFprobe отвечает не тем JSON, что мы читаем")
        return False


def _mpv_abi_is_ours(file: Path) -> bool:
    """Тот ли у проигрывателя набор функций, который мы связываем."""
    major = _mpv_api_version(file) >> 16
    if major == MPV_API_MAJOR:
        return True
    log.warning("У нового проигрывателя чужой ABI: %s вместо %s", major, MPV_API_MAJOR)
    return False


def _say(file: Path, keys: list[str], *, stop: Event | None = None) -> str:
    """Что программа отвечает на такой вопрос. Молчит — пустая строка."""
    try:
        done = processes.run_owned(
            [str(file), *keys],
            text=True,
            errors="replace",
            timeout=60,
            cancelled=stop.is_set if stop is not None else None,
            **processes.quiet_kwargs(),
        )
    except Exception as error:
        log.info("%s не ответил: %s", file.name, error)
        return ""
    return done.stdout or ""


def works(file: Path, called: str = "", *, stop: Event | None = None) -> bool:
    """Спросить у файла, кто он. Молчит — значит, негоден.

    Программу запускаем, библиотеку загружаем: у DLL спросить нечего,
    кроме версии её API, зато этого достаточно — битый файл не загрузится
    вовсе.

    ``called`` — имя, под которым файл будет работать. Пока он ждёт своей
    очереди, он лежит с припиской, и по ней библиотеку не отличить от
    программы: проверка пыталась запустить `libmpv-2.dll.новый` как
    программу и объявляла негодным исправный проигрыватель.
    """
    if stop is not None and stop.is_set():
        return False
    if not file.is_file() or file.stat().st_size < LEAST_SIZE:
        return False
    if _is_library(called or file.name):
        return _library_answers(file)
    return _program_answers(file, called=called or file.name, stop=stop)


# Библиотека проигрывателя: `libmpv-2.dll` у Windows, `libmpv.so.2` у Linux.
_LIBRARY_NAME = re.compile(r"\.(dll|so(\.\d+)*)$", re.IGNORECASE)


def _is_library(name: str) -> bool:
    return bool(_LIBRARY_NAME.search(name))


def _tool_name(file: Path, called: str) -> str:
    """Имя программы без приписки системы: `ffmpeg.exe` у Windows — `ffmpeg` у Linux."""
    return (called or file.name).lower().removesuffix(".exe")


def _program_answers(file: Path, called: str = "", *, stop: Event | None = None) -> bool:
    """Отвечает ли программа на вопрос о версии.

    У yt-dlp и FFmpeg спрашивают тем же кодом, что и приложение при
    запуске (``ytdlp_cli.version_of``, ``FFmpegService.version``): два
    способа разошлись бы в том, что считать ответом, и обновление признало
    бы годным файл, который при запуске отвечает пусто.
    """
    name = _tool_name(file, called)
    if name == "yt-dlp":
        return bool(ytdlp_cli.version_of(file, cancelled=stop.is_set if stop is not None else None))
    if name == "ffmpeg":
        return bool(FFmpegService(file).version(cancelled=stop.is_set if stop is not None else None))
    for key in ("--version", "-version"):
        try:
            done = processes.run_owned(
                [str(file), key],
                text=True,
                timeout=30,
                cancelled=stop.is_set if stop is not None else None,
                **processes.quiet_kwargs(),
            )
        except Exception as error:
            log.info("%s не запустился: %s", file.name, error)
            return False
        if done.returncode == 0 and done.stdout.strip():
            return True
    return False


def _mpv_api_version(file: Path) -> int:
    """Версия API библиотеки (старший номер в верхних битах). Ноль — не загрузилась.

    Загрузить, спросить и **отпустить**: загруженную DLL Windows держит
    открытой, и после проверки её нельзя ни удалить, ни заменить —
    скачанный проигрыватель проверку проходил, а на место встать не мог.
    Загрузка одна на оба вопроса, «отвечает ли» и «наш ли ABI»: пока их
    было две, починка отпускания досталась бы одной.
    """
    library = None
    try:
        library = ctypes.CDLL(str(file))
        library.mpv_client_api_version.restype = ctypes.c_ulonglong
        return int(library.mpv_client_api_version())
    except Exception as error:
        log.info("%s не загрузилась: %s", file.name, error)
        return 0
    finally:
        if library is not None:
            _release(library)


def _library_answers(file: Path) -> bool:
    return _mpv_api_version(file) != 0


def _release(library: ctypes.CDLL) -> None:
    """Отдать библиотеку системе. Не вышло — не беда, но в журнал.

    Вне Windows отдавать нечем: `windll` там нет, библиотека остаётся в
    процессе до выхода, как и прежде.
    """
    if sys.platform != "win32":
        return
    try:
        ctypes.windll.kernel32.FreeLibrary(ctypes.c_void_p(library._handle))
    except Exception as error:
        log.debug("Библиотека не отпустилась: %s", error)


# ------------------------------------------------------------ при запуске


def install(release: Release, into: Path | None = None, *, stop: Event | None = None) -> bool:
    """Скачать, проверить и поставить на место. Сразу, без откладывания.

    Обязательные компоненты ставятся до запуска: проигрыватель ещё не
    загружен и ни одна загрузка не идёт. Фоновым может быть только явно
    необязательный помощник, который не держит приложение. Отложенная
    подмена «до следующего раза» заставила бы человека ждать исправления
    лишний запуск.
    """
    if stop is not None and stop.is_set():
        return False
    if not release.url.startswith("https://"):
        log.warning("Адрес обновления %s не тот, что ожидали", release.name)
        return False
    if not re.fullmatch(r"[0-9a-fA-F]{64}", release.sha256):
        log.warning(
            "Обновление %s пропущено: издатель не дал доверенную SHA-256",
            release.name,
        )
        return False
    if release.download_size < 0 or release.download_size > MAX_DOWNLOAD_BYTES:
        log.warning("Обновление %s больше допустимого предела", release.name)
        return False

    target_dir = into or bin_dir()
    target_dir.mkdir(parents=True, exist_ok=True)
    root = work_root()
    root.mkdir(parents=True, exist_ok=True)
    work_name = cleanup.own_name(UPDATE_DIR_PREFIX)
    with tempfile.TemporaryDirectory(prefix=work_name, dir=root) as folder:
        work = Path(folder)
        archive = work / "загрузка"
        if not _pull(release, archive, stop=stop):
            return False
        unpacked = work / "распаковано"
        if not _unpack(archive, release, unpacked, stop=stop):
            return False

        ready: list[tuple[Path, Path]] = []
        for name in release.files:
            if stop is not None and stop.is_set():
                return False
            found = next(unpacked.rglob(name), None)
            try:
                safe = (
                    found is not None
                    and found.is_file()
                    and not found.is_symlink()
                    and found.resolve(strict=True).is_relative_to(
                        unpacked.resolve(strict=True)
                    )
                )
            except OSError:
                safe = False
            if not safe or found is None or not fit_for_us(found, called=name, stop=stop):
                log.warning("В обновлении %s нет годного %s", release.name, name)
                return False
            ready.append((found, target_dir / name))

        # Копирование прямо в target обнуляло старый EXE до того, как новый
        # успевал записаться. При выключении питания запись старой версии
        # оставалась, и следующая очистка доверяла половине бинарника.
        staged: list[tuple[Path, Path]] = []
        try:
            for found, target in ready:
                nearby = target_dir / (
                    f"{STAGED_FILE_PREFIX}{uuid.uuid4().hex}-{target.name}"
                )
                staged.append((nearby, target))
                with found.open("rb") as source:
                    copy_capped(source, nearby, stop=stop)
                shutil.copystat(found, nearby)
        except OSError as error:
            log.warning("Обновление %s не подготовилось рядом: %s", release.name, error)
            for nearby, _target in staged:
                _remove(nearby)
            return False

        # Отсутствующая версия — журнал транзакции. После этой точки любой
        # обрыв заставит следующий запуск удалить весь неполный набор и
        # вернуться к компоненту из установщика.
        # Cancellation is checked before the transaction. Once publication
        # starts it must finish or roll back the whole file set.
        if (stop is not None and stop.is_set()) or not forget_version(release.name):
            for nearby, _target in staged:
                _remove(nearby)
            return False

        try:
            for nearby, target in staged:
                nearby.replace(target)
        except OSError as error:
            log.warning("Обновление %s не опубликовалось: %s", release.name, error)
            # Набор из нескольких файлов нельзя оставлять наполовину новым.
            # Удаляем обновлённую копию целиком: поставочная остаётся рядом
            # с приложением и будет выбрана автоматически.
            for _found, target in ready:
                _remove(target)
            for nearby, _target in staged:
                _remove(nearby)
            return False

        if not remember_version(release.name, release.version):
            for _found, target in ready:
                _remove(target)
            return False

        for nearby, _target in staged:
            _remove(nearby)

    log.info("Компонент обновлён: %s %s", release.name, release.version)
    return True


def drop_broken() -> list[str]:
    """Убрать оборванную установку: файлы есть, а записи о версии нет.

    Годность обновления решается один раз — при установке, до того как
    файл встанет на место (``install``). Запись о версии делается после
    последнего скопированного файла, поэтому выключенное посреди
    копирования питание оставляет файлы без записи — их и убираем.

    Спрашивать каждую программу заново при каждом запуске нельзя: это
    десяток чужих процессов и две загрузки DLL в главном потоке до первого
    кадра, на слабой машине — секунды. Возврат на поставочное молчаливый:
    человек обновления не просил.
    """
    sweep_update_leftovers()
    for staged in bin_dir().glob(f"{STAGED_FILE_PREFIX}*"):
        _remove(staged)

    known = installed_versions()
    dropped: list[str] = []
    for item in manifest():
        owned = {Path(file["target"]).name for file in item.get("files", [])}
        present = [file for file in sorted(bin_dir().glob("*")) if file.name in owned]
        if not present:
            continue
        if item["name"] not in known:
            log.warning(
                "Обновление %s оборвано — возвращаемся на поставочный", item["name"]
            )
        elif not item.get("свежее"):
            # Компонент закрепили, а прежняя версия приложения успела его
            # обновить. Обновлённый файл сильнее поставочного
            # (`paths._candidate_binary_dirs`) — не убрав его, приложение
            # так и работало бы на сборке, от которой отказались.
            log.warning(
                "%s больше не обновляется — возвращаемся на поставочный", item["name"]
            )
            forget_version(item["name"])
        else:
            continue
        for file in present:
            _remove(file)
            dropped.append(file.name)
    return dropped


def _forget_by_files(names: list[str]) -> None:
    for item in manifest():
        owned = {Path(file["target"]).name for file in item.get("files", [])}
        if owned & set(names):
            forget_version(item["name"])


# ------------------------------------------------------------ поиск нового


def current_version(item: dict) -> str:
    """Какая версия компонента работает: обновлённая либо поставочная."""
    return installed_versions().get(item["name"], str(item.get("version") or ""))


def look_for_update(item: dict, *, stop: Event | None = None) -> Release | None:
    """Есть ли версия свежее. Нет сети — нет и ответа."""
    if stop is not None and stop.is_set():
        return None
    where = item.get("свежее") or {}
    kind = where.get("вид")
    try:
        if kind == "github":
            data = _ask_json(
                f"https://api.github.com/repos/{where['хранилище']}/releases/latest", stop=stop,
            )
            version = str(data.get("tag_name") or "").strip()
            url, digest, size = _asset_details(
                data, str(where.get("файл") or "")
            )
        elif kind == "gyan":
            version = _ask_text(str(where["версия"]), stop=stop).strip()
            url = str(where["адрес"]).replace("{версия}", version)
            # Страница версии не подписывает конкретный архив и не отдаёт
            # его сумму. Такой бинарник можно закрепить в манифесте новой
            # сборкой, но нельзя тихо запускать на машине пользователя.
            digest = ""
            size = 0
        else:
            return None
    except Exception as error:
        log.info("Про свежий %s спросить не удалось: %s", item["name"], error)
        return None

    if not version or not url or version == current_version(item):
        return None
    if not re.fullmatch(r"[0-9a-fA-F]{64}", digest):
        log.warning(
            "Свежий %s найден, но издатель не дал SHA-256 — обновление пропущено",
            item["name"],
        )
        return None
    if size < 0 or size > MAX_DOWNLOAD_BYTES:
        log.warning("Свежий %s имеет недопустимый размер", item["name"])
        return None
    return Release(
        name=item["name"],
        version=version,
        url=url,
        archive=str(item.get("archive") or "file"),
        files=tuple(Path(file["target"]).name for file in item.get("files", [])),
        startup_required=str(item.get("startup") or "required") != "background",
        sha256=digest.lower(),
        download_size=size,
    )


def _asset_details(data: dict, pattern: str) -> tuple[str, str, int]:
    """Адрес, SHA-256 и размер одного артефакта GitHub Release."""
    from fnmatch import fnmatch

    for asset in data.get("assets") or []:
        if fnmatch(str(asset.get("name") or ""), pattern):
            raw_digest = str(asset.get("digest") or "")
            algorithm, separator, digest = raw_digest.partition(":")
            if not separator or algorithm.lower() != "sha256":
                digest = ""
            try:
                size = int(asset.get("size") or 0)
            except (TypeError, ValueError):
                size = -1
            return str(asset.get("browser_download_url") or ""), digest, size
    return "", "", 0


@contextlib.contextmanager
def _open_url(
    url: str, timeout: float, *, github: bool = False,
    cancelled: Callable[[], bool] | None = None,
) -> Iterator:
    """Открыть только HTTPS с запретом понижения защиты на редиректе."""
    if urlsplit(url).scheme.lower() != "https":
        raise urllib.error.URLError("разрешены только HTTPS-адреса")
    headers = {"User-Agent": "MDA"}
    if github:
        headers["Accept"] = "application/vnd.github+json"
    stopped = cancelled or (lambda: False)
    deadline = time.monotonic() + timeout
    # Redirects share the original deadline and must remain HTTPS. The
    # common transport owns cancellation from DNS through the response body.
    for _redirect in range(11):
        remaining = deadline - time.monotonic()
        if stopped() or remaining <= 0:
            raise InterruptedError("Update request interrupted")
        transfer = network.HttpTransfer(stopped)
        with transfer.open_response(
            url, timeout=remaining, headers=headers, redirects=False,
            ssl_context=ssl.create_default_context(),
        ) as answer:
            status = getattr(answer, "status", 200)
            if status in (301, 302, 303, 307, 308):
                location = answer.headers.get("Location", "")
                target = urljoin(url, location)
                if not location or urlsplit(target).scheme.lower() != "https":
                    raise urllib.error.URLError("HTTPS redirect refused")
                url = target
                continue
            if status >= 400:
                raise urllib.error.HTTPError(url, status, "Update request failed", answer.headers, None)
            yield answer
            if stopped() or time.monotonic() >= deadline:
                raise InterruptedError("Update request interrupted")
            return
    raise urllib.error.URLError("Too many update redirects")


def _read_limited(answer, limit: int = MAX_METADATA_BYTES) -> bytes:
    """Прочитать небольшой ответ, не доверяя Content-Length сервера."""
    result = bytearray()
    while True:
        chunk = answer.read(min(DOWNLOAD_CHUNK_BYTES, limit + 1 - len(result)))
        if not chunk:
            return bytes(result)
        result.extend(chunk)
        if len(result) > limit:
            raise ValueError("ответ сервера превышает допустимый размер")


def _ask_json(url: str, *, stop: Event | None = None) -> dict:
    with _open_url(url, ANSWER_TIMEOUT, github=True,
                   cancelled=stop.is_set if stop is not None else None) as answer:
        return dict(json.loads(_read_limited(answer).decode("utf-8", "replace")))


def fetch_bytes(
    url: str, limit: int = MAX_METADATA_BYTES, *,
    cancelled: Callable[[], bool] | None = None,
) -> bytes:
    """Небольшой ответ по HTTPS — опись выпуска, подпись, список версий."""
    with _open_url(url, ANSWER_TIMEOUT, cancelled=cancelled) as answer:
        return _read_limited(answer, limit)


def _ask_text(url: str, *, stop: Event | None = None) -> str:
    return fetch_bytes(url, cancelled=stop.is_set if stop is not None else None).decode("utf-8", "replace")


# ------------------------------------------------------------ загрузка


def download_verified(
    url: str,
    target: Path,
    *,
    sha256: str,
    size: int,
    limit: int = MAX_DOWNLOAD_BYTES,
    minimum_size: int = LEAST_SIZE,
    progress: Callable[[int], None] | None = None,
    cancelled: Callable[[], bool] | None = None,
) -> bool:
    """Скачать файл и принять его, только если совпали размер и SHA-256.

    Одно правило на компоненты и на само приложение: только HTTPS, без
    понижения на редиректе, с жёстким пределом размера и суммой издателя.
    ``size`` — ноль, если издатель размера не назвал. ``progress`` получает
    число принятых байт. ``minimum_size`` позволяет сборщику получать маленькие
    файлы с точными закреплёнными размером и SHA; поставочные архивы по умолчанию
    сохраняют нижнюю границу LEAST_SIZE.
    """
    expected = sha256.lower()
    digest = hashlib.sha256()
    received = 0
    stopped = cancelled or (lambda: False)
    try:
        if stopped():
            return False
        with _open_url(url, DOWNLOAD_TIMEOUT, cancelled=stopped) as answer:
            final_url = str(getattr(answer, "geturl", lambda: url)())
            if urlsplit(final_url).scheme.lower() != "https":
                raise urllib.error.URLError("редирект понизил HTTPS до открытого адреса")
            raw_length = getattr(answer, "headers", {}).get("Content-Length", "")
            declared = int(raw_length) if str(raw_length).isdigit() else 0
            if declared > limit:
                raise ValueError("файл превышает допустимый размер")
            with target.open("wb") as file:
                while True:
                    if stopped():
                        raise InterruptedError("Update download interrupted")
                    chunk = answer.read(DOWNLOAD_CHUNK_BYTES)
                    if not chunk:
                        break
                    received += len(chunk)
                    if received > limit:
                        raise ValueError("файл превышает допустимый размер")
                    digest.update(chunk)
                    file.write(chunk)
                    if progress is not None:
                        progress(received)
    except (urllib.error.URLError, http.client.HTTPException, OSError, ValueError) as error:
        # HTTPException — не OSError: оборванный ответ по частям приходит
        # как IncompleteRead. Пропусти его — окно обновления приложения
        # повисло бы на «Скачиваем…», а остальные компоненты не обновились.
        log.info("Обновление не скачалось: %s", error)
        return False
    if stopped():
        return False
    if received < minimum_size:
        log.warning("Скачанное слишком мало: %s байт", received)
        return False
    if size and received != size:
        log.warning(
            "Размер %s не совпал: ожидалось %s, получено %s", target.name, size, received
        )
        return False
    if digest.hexdigest() != expected:
        log.warning("Контрольная сумма %s не совпала", target.name)
        return False
    return True


def _pull(release: Release, target: Path, *, stop: Event | None = None) -> bool:
    return download_verified(
        release.url, target, sha256=release.sha256, size=release.download_size,
        cancelled=stop.is_set if stop is not None else None,
    )


def _unsafe_entry(name: str) -> bool:
    """Ведёт ли запись архива за пределы каталога распаковки."""
    path = PurePosixPath(name.replace("\\", "/"))
    return path.is_absolute() or ".." in path.parts or bool(path.parts and ":" in path.parts[0])


def copy_capped(source: IO[bytes], target: Path, *, stop: Event | None = None) -> None:
    """Переписать файл с отменой, не дав ему вырасти сверх предела."""
    written = 0
    with target.open("wb") as output:
        while chunk := source.read(DOWNLOAD_CHUNK_BYTES):
            if stop is not None and stop.is_set():
                raise InterruptedError("Component copy cancelled")
            written += len(chunk)
            if written > MAX_UNPACKED_BYTES:
                raise ValueError("файл из архива слишком велик")
            output.write(chunk)


def _unpack(archive: Path, release: Release, into: Path, *, stop: Event | None = None) -> bool:
    """Достать файлы. Zip и tar.xz читает Python, 7z — системный tar."""
    if stop is not None and stop.is_set():
        return False
    into.mkdir(parents=True, exist_ok=True)
    if not release.files or any(Path(name).name != name for name in release.files):
        log.warning("Обновление %s запросило небезопасное имя файла", release.name)
        return False
    if release.archive == "file":
        try:
            with archive.open("rb") as source:
                copy_capped(source, into / release.files[0], stop=stop)
            shutil.copystat(archive, into / release.files[0])
        except (OSError, IndexError) as error:
            log.warning("Обновление %s не разложилось: %s", release.name, error)
            return False
        return True

    if release.archive == "zip":
        try:
            with zipfile.ZipFile(archive) as pack:
                entries = pack.infolist()
                if len(entries) > MAX_ARCHIVE_ENTRIES:
                    raise ValueError("слишком много файлов в архиве")
                expanded = sum(max(0, entry.file_size) for entry in entries)
                if expanded > MAX_UNPACKED_BYTES:
                    raise ValueError("распакованный архив слишком велик")

                wanted = set(release.files)
                extracted: set[str] = set()
                for entry in entries:
                    if stop is not None and stop.is_set():
                        return False
                    mode = entry.external_attr >> 16
                    if (
                        _unsafe_entry(entry.filename)
                        or stat.S_IFMT(mode) == stat.S_IFLNK
                        or entry.flag_bits & 0x1
                    ):
                        raise ValueError("небезопасная запись в архиве")
                    name = PurePosixPath(entry.filename.replace("\\", "/")).name
                    if entry.is_dir() or name not in wanted or name in extracted:
                        continue
                    with pack.open(entry) as source:
                        copy_capped(source, into / name, stop=stop)
                    extracted.add(name)
        except (zipfile.BadZipFile, OSError, ValueError) as error:
            log.warning("Архив %s не открылся: %s", release.name, error)
            return False
        return True

    if release.archive == "tar.xz":
        # Так приходят Linux-сборки FFmpeg. Архив читается потоком, записи
        # по порядку: ссылки и устройства отвергаются, как в zip, а пределы
        # считаются по ходу — до того, как бомба успеет развернуться.
        try:
            wanted = set(release.files)
            extracted = set()
            count = expanded = 0
            with tarfile.open(archive, "r|xz") as pack:
                for member in pack:
                    if stop is not None and stop.is_set():
                        return False
                    count += 1
                    if count > MAX_ARCHIVE_ENTRIES:
                        raise ValueError("слишком много файлов в архиве")
                    if _unsafe_entry(member.name) or not (member.isreg() or member.isdir()):
                        raise ValueError("небезопасная запись в архиве")
                    expanded += max(0, member.size)
                    if expanded > MAX_UNPACKED_BYTES:
                        raise ValueError("распакованный архив слишком велик")
                    name = PurePosixPath(member.name.replace("\\", "/")).name
                    if member.isdir() or name not in wanted or name in extracted:
                        continue
                    stream = pack.extractfile(member)
                    if stream is None:
                        raise ValueError("запись архива не читается")
                    with stream:
                        copy_capped(stream, into / name, stop=stop)
                    extracted.add(name)
            if extracted != wanted:
                raise ValueError("в архиве нет нужного файла")
        except (tarfile.TarError, lzma.LZMAError, EOFError, OSError, ValueError) as error:
            log.warning("Архив %s не открылся: %s", release.name, error)
            return False
        return True

    # 7z Python не открывает, а сторонний пакет ради одного компонента в
    # приложение не тащим: системный tar на libarchive читает его сам.
    tar = Path(paths.system_root()) / "System32" / "tar.exe"
    if not tar.is_file():
        log.info("Нечем распаковать %s: системного tar нет", release.name)
        return False
    # Отказ tar называем так же, как сорванный запуск: молчать нельзя.
    # Обновление проигрывателя не вставало, а в журнале между «Обновляются
    # компоненты» и запуском не было ни строки — понять, почему приложение
    # каждые двенадцать часов берётся за одно и то же, было нечем.
    trouble = ""
    try:
        done = processes.run_owned(
            [str(tar), "-xf", str(archive), "-C", str(into), *release.files],
            timeout=300,
            cancelled=stop.is_set if stop is not None else None,
            **processes.quiet_kwargs(),
        )
    except Exception as error:
        trouble = str(error)
    else:
        if done.returncode != 0:
            said = done.stderr.decode("utf-8", "replace").strip()[:200] if done.stderr else ""
            trouble = f"tar вернул {done.returncode}" + (f" — {said}" if said else "")

    if trouble:
        log.warning("Архив %s не распаковался: %s", release.name, trouble)
        return False
    try:
        extracted_files = [next(into.rglob(name), None) for name in release.files]
        if any(file is None or file.is_symlink() for file in extracted_files):
            raise ValueError("архив создал ссылку или не отдал нужный файл")
        total = sum(file.stat().st_size for file in extracted_files if file is not None)
        if total > MAX_UNPACKED_BYTES:
            raise ValueError("распакованный архив слишком велик")
    except (OSError, ValueError) as error:
        log.warning("Архив %s небезопасен: %s", release.name, error)
        return False
    return True


# ------------------------------------------------------------ весь ход


def what_is_new(*, stop: Event | None = None) -> list[Release]:
    """Что вышло свежее того, что стоит. Ходит в сеть, отвечает быстро."""
    if (stop is not None and stop.is_set()) or checked_recently():
        return []
    found: list[Release | None] = []
    for item in manifest():
        if stop is not None and stop.is_set():
            return []
        found.append(look_for_update(item, stop=stop))
    if stop is not None and stop.is_set():
        return []
    remember_check()
    return [release for release in found if release is not None]


def _remove(path: Path) -> None:
    try:
        path.unlink(missing_ok=True)
    except OSError as error:
        log.debug("Файл %s убрать не удалось: %s", path.name, error)
