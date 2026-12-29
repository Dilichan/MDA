"""Песочница живых проверок: свой профиль на запуск и уборка только своего.

Каждый запуск получает каталог ``<TEMP>/mda-check-runs-v1/run-<16 hex>`` с
подписью владельца ``.owner.json`` и направляет туда HOME, XDG_*, APPDATA,
LOCALAPPDATA и TEMP. Удаляется только каталог с совпавшей подписью: свой —
при выходе, оставшийся от прежнего запуска — если его процесс-владелец
мёртв и каталогом не пользуется ни один живой процесс проверки. Каталоги
без подписи, с чужой подписью и прежние ``mediadl-check-*`` прямо в TEMP
модуль не удаляет: их владелец не подтверждён.

Аллокация — транзакция. Обработчики выхода и прерывания записываются до
создания первого файла. Каталог создаётся эксклюзивным ``mkdir`` — значит,
он наш, — и подписывается атомарно: временный файл рядом и ``os.replace``.
Любой отказ до подписи убирает именно этот новый каталог, а отказ его
удаления печатается и поднимается исключением. Удаление же идёт подписью
последней: прерванная уборка оставляет подписанный каталог, и его доберёт
следующий запуск.

Не стенд: у него нет BUILD_CHECK, и registry знает об этом.
"""

from __future__ import annotations

import atexit
import contextlib
import faulthandler
import importlib
import json
import logging
import os
import re
import secrets
import shutil
import signal
import sys
import tempfile
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import psutil

_SIGNATURE = "MDA_CHECK_SANDBOX_V1"
_MARKER = ".owner.json"
_RUN_NAME = re.compile(r"run-[0-9a-f]{16}")
_PROCESS = psutil.Process()
_OWNER = _PROCESS.username()
_BORN = _PROCESS.create_time()
# Tool discovery may read this process's inherited profile, never write there.
ORIGINAL_USERPROFILE = os.environ.get("USERPROFILE", "")
_CLOSERS: list[Callable[[], object]] = []

# Подтверждённый (подписанный) каталог этого запуска. До подписи — None:
# уборке при выходе убирать нечего, новый каталог убирает сама аллокация.
_root: Path | None = None
_closed = False
_exiting = False
# Критический участок: аллокация или уборка. Первый сигнал в нём ждёт
# конца участка, а не рвёт запись подписи или удаление посередине.
_deferring = False
_pending_signal: int | None = None


# ---------------------------------------------------------------- выход и сигналы


def _interrupted(number: int, _frame: object) -> None:
    """SIGINT/SIGTERM: выйти через SystemExit, чтобы atexit убрал песочницу.

    Повторный сигнал во время критического участка прерывает сразу:
    зависшая уборка не должна держать процесс. Оставшийся тогда каталог
    ещё подписан, и его доберёт следующий запуск.
    """
    global _pending_signal
    if _deferring and _pending_signal is None:
        _pending_signal = number
        return
    raise SystemExit(128 + number)


@contextlib.contextmanager
def _signals_deferred() -> Iterator[None]:
    """Отложить первый сигнал до конца участка, затем исполнить его."""
    global _deferring, _pending_signal
    _deferring = True
    try:
        yield
    finally:
        _deferring = False
    # Сюда доходим только без исключения. При выходе процесс и так
    # завершается: код возврата уже задан тем, что начало выход.
    if _pending_signal is not None and not _exiting:
        number, _pending_signal = _pending_signal, None
        raise SystemExit(128 + number)


def _cleanup_at_exit() -> None:
    global _exiting
    _exiting = True
    cleanup()


# ---------------------------------------------------------------- владение


def _is_link(path: Path) -> bool:
    """Символьная ссылка или junction Windows: по ним уборка не ходит."""
    return path.is_symlink() or bool(getattr(path, "is_junction", lambda: False)())


def _live(pid: int, born: float) -> bool:
    try:
        return psutil.Process(pid).create_time() == born
    except psutil.NoSuchProcess:
        return False
    except psutil.AccessDenied:
        return True


def _read_marker(root: Path) -> dict[str, Any]:
    """Подпись каталога запуска или отказ: владелец должен быть подтверждён."""
    if (root.parent != _PARENT or not _RUN_NAME.fullmatch(root.name)
            or _is_link(root) or root.resolve() != root):
        raise OSError("владение каталогом проверки не подтверждено")
    if hasattr(os, "getuid") and root.lstat().st_uid != os.getuid():
        raise OSError("каталог проверки принадлежит другому пользователю")
    path = root / _MARKER
    if _is_link(path):
        raise OSError("подпись каталога проверки — ссылка")
    marker = json.loads(path.read_bytes().decode("utf-8"))
    if (not isinstance(marker, dict) or marker.get("signature") != _SIGNATURE
            or marker.get("owner") != _OWNER or marker.get("path") != str(root)
            or not isinstance(marker.get("pid"), int)
            or not isinstance(marker.get("born"), int | float)):
        raise OSError("подпись каталога проверки не совпала")
    return marker


def _ensure_unused(root: Path, born: float) -> None:
    """Каталогом не пользуется ни один живой процесс проверки.

    Потомки проверки наследуют MDA_CHECK_RUN_ROOT: приложение строит
    окружение детей из своего. Процесс старше владельца унаследовать его не
    мог. Процесс, окружение которого закрыто (повышенный, защищённый,
    setuid), тоже не потомок: проверка запускает детей с теми же правами,
    и их окружение читается. На Windows у обычного пользователя таких
    закрытых процессов больше десятка (службы производителя, Steam,
    conhost повышенной консоли), и отказ на каждом запрещал бы любую уборку.
    """
    for process in psutil.process_iter(["username", "create_time"]):
        info = process.info
        if process.pid == os.getpid() or info["username"] != _OWNER:
            continue
        created = info["create_time"]
        if created is not None and created < born:
            continue
        try:
            inherited = process.environ().get("MDA_CHECK_RUN_ROOT")
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            continue
        if inherited == str(root):
            raise OSError(f"каталогом проверки ещё пользуется процесс {process.pid}")


def _ensure_no_links(root: Path) -> None:
    for directory, folders, files in os.walk(root, followlinks=False):
        for name in (*folders, *files):
            if _is_link(Path(directory) / name):
                raise OSError("в каталоге проверки есть ссылка")


def _remove(root: Path, *, current: bool = False) -> bool:
    """Удалить подтверждённый каталог запуска. ``False`` — владелец ещё жив.

    Подпись удаляется последней: прерванное или упавшее на занятом файле
    удаление оставляет подписанный каталог, а не безымянный мусор.
    """
    marker = _read_marker(root)
    if current:
        if marker["pid"] != os.getpid() or marker["born"] != _BORN:
            raise OSError("подпись каталога принадлежит другому процессу")
    elif _live(marker["pid"], marker["born"]):
        return False
    _ensure_unused(root, float(marker["born"]))
    _ensure_no_links(root)
    for entry in root.iterdir():
        if entry.name == _MARKER:
            continue
        if entry.is_dir():
            shutil.rmtree(entry)
        else:
            entry.unlink()
    (root / _MARKER).unlink()
    root.rmdir()
    return True


# ---------------------------------------------------------------- аллокация


def _temp_base() -> Path:
    """TEMP этого процесса — ровно тот, что задан окружением.

    Не ``tempfile.gettempdir()``: он пишет пробный файл и при отказе молча
    берёт следующий кандидат — системный TEMP или даже текущий каталог.
    Песочница легла бы там, где её не ищут ни уборка, ни запускатель
    проверок. Порядок переменных тот же, что у tempfile; каталога нет —
    честный отказ, а не создание чужого TEMP.
    """
    for name in ("TMPDIR", "TEMP", "TMP"):
        value = os.environ.get(name)
        if value:
            base = Path(value).resolve()
            break
    else:
        if os.name == "nt":
            raise OSError("не задан TEMP: песочнице проверки негде лечь")
        base = Path("/tmp")
    if not base.is_dir():
        raise OSError(f"TEMP не каталог: {base}")
    return base


def _prepare_parent() -> None:
    if _is_link(_PARENT):
        raise OSError(f"каталог запусков проверок — ссылка: {_PARENT}")
    _PARENT.mkdir(mode=0o700, exist_ok=True)
    if not _PARENT.is_dir() or _is_link(_PARENT):
        raise OSError(f"каталог запусков проверок не каталог: {_PARENT}")
    info = _PARENT.lstat()
    if hasattr(os, "getuid") and (info.st_uid != os.getuid() or info.st_mode & 0o777 != 0o700):
        raise OSError(f"владелец или права каталога запусков небезопасны: {_PARENT}")


def _sweep() -> None:
    """Убрать подписанные каталоги мёртвых запусков. Прочее не трогать."""
    for old in sorted(_PARENT.glob("run-*")):
        try:
            _remove(old)
        except (OSError, ValueError, psutil.Error) as exc:
            print(f"Каталог проверки оставлен: {old}: {exc}", file=sys.stderr)


def _new_run_dir() -> Path:
    """Новый каталог запуска. ``mkdir`` эксклюзивный: созданный — наш."""
    for _attempt in range(100):
        root = _PARENT / f"run-{secrets.token_hex(8)}"
        try:
            root.mkdir(mode=0o700)
        except FileExistsError:
            continue
        return root
    raise FileExistsError(f"нет свободного имени для запуска проверки в {_PARENT}")


def _write_marker(root: Path) -> None:
    """Подписать каталог атомарно: временный файл рядом и ``os.replace``.

    Читатель видит либо полную подпись, либо никакой: оборванная запись не
    выдаёт каталог за подтверждённый.
    """
    data = json.dumps({
        "signature": _SIGNATURE, "owner": _OWNER, "path": str(root),
        "pid": os.getpid(), "born": _BORN,
    }).encode("utf-8")
    with tempfile.NamedTemporaryFile(
        dir=root, prefix=_MARKER + ".", suffix=".tmp", delete=False,
    ) as stream:
        temporary = Path(stream.name)
        stream.write(data)
        stream.flush()
        os.fsync(stream.fileno())
    temporary.replace(root / _MARKER)


def _discard_new(root: Path) -> None:
    """Убрать каталог, который этот процесс только что создал.

    Внутри могут лежать лишь файлы самой аллокации: их удаляем по имени, а
    каталог — ``rmdir``, который ничего непредвиденного не удалит.
    """
    for entry in root.iterdir():
        if entry.name == _MARKER or (
            entry.name.startswith(_MARKER + ".") and entry.name.endswith(".tmp")
        ):
            entry.unlink()
    root.rmdir()


def _allocate() -> Path:
    global _root
    with _signals_deferred():
        root = _new_run_dir()
        try:
            _write_marker(root)
        except BaseException as failure:
            try:
                _discard_new(root)
            except OSError as leftover:
                message = (
                    f"новый каталог проверки {root} не удалён после отказа аллокации "
                    f"({type(failure).__name__}: {failure}): {leftover}"
                )
                print(f"CHECK SANDBOX FAILED: {message}", file=sys.stderr)
                raise OSError(message) from leftover
            raise
        _root = root
    return root


# ---------------------------------------------------------------- уборка


def register_cleanup(closer: Callable[[], object]) -> None:
    """Закрыть ресурс до удаления песочницы. Закрываются в обратном порядке."""
    _CLOSERS.append(closer)


def _close_resources(root: Path | None) -> list[str]:
    failures: list[str] = []
    for closer in reversed(_CLOSERS):
        try:
            closer()
        except Exception as exc:
            failures.append(f"остановка ресурса: {type(exc).__name__}: {exc}")
    if root is None:
        return failures
    database = sys.modules.get("mediadl.database.connection")
    instance = getattr(database, "_instance", None)
    if instance is not None and Path(instance._path).resolve().is_relative_to(root):
        try:
            instance.close()
        except Exception as exc:
            failures.append(f"закрытие SQLite: {exc}")
    crashes = sys.modules.get("mediadl.services.crash_reports")
    fault = getattr(crashes, "_fault_file", None)
    if fault is not None and Path(fault.name).resolve().is_relative_to(root):
        try:
            faulthandler.disable()
            fault.close()
            crashes._fault_file = None  # type: ignore[union-attr]
        except Exception as exc:
            failures.append(f"закрытие журнала сбоев: {exc}")
    statistics = sys.modules.get("mediadl.services.statistics")
    archive_type = getattr(statistics, "ArchiveHandler", None)
    for logger in (logging.getLogger(), *logging.Logger.manager.loggerDict.values()):
        if isinstance(logger, logging.Logger):
            for handler in tuple(logger.handlers):
                if (isinstance(archive_type, type) and isinstance(handler, archive_type)
                        and Path(handler.path).resolve().is_relative_to(root)):
                    try:
                        handler.begin_shutdown()
                        saved = handler.drain(timeout=3.0)
                        handler.close()
                        if not saved or not handler.drained:
                            failures.append("архив статистики не завершил сохранение/остановку")
                        else:
                            logger.removeHandler(handler)
                    except Exception as exc:
                        failures.append(f"закрытие архива статистики: {exc}")
                if (isinstance(handler, logging.FileHandler)
                        and Path(handler.baseFilename).resolve().is_relative_to(root)):
                    try:
                        handler.flush()
                        handler.close()
                        logger.removeHandler(handler)
                    except Exception as exc:
                        failures.append(f"закрытие журнала: {exc}")
    return failures


def cleanup() -> list[str]:
    """Закрыть Qt, SQLite и журналы проверки, затем удалить её песочницу.

    Возвращает отказы; они же печатаются в stderr. Песочница не удаляется,
    если хоть один ресурс не закрылся: её подпись остаётся, и следующий
    запуск доберёт каталог, когда процесс уже не будет его держать.
    """
    global _closed
    if _closed:
        return []
    _closed = True
    with _signals_deferred():
        root = _root
        failures = _close_resources(root)
        if root is not None and not failures:
            try:
                _remove(root, current=True)
            except (OSError, ValueError, psutil.Error) as exc:
                failures.append(f"уборка песочницы {root}: {exc}")
        for failure in failures:
            print(f"CHECK CLEANUP FAILED: {failure}", file=sys.stderr)
    return failures


# ---------------------------------------------------------------- запуск

# Обработчики выхода и прерывания — раньше любого файла и каталога.
atexit.register(_cleanup_at_exit)
for _signal_name in ("SIGINT", "SIGTERM", "SIGBREAK"):
    _signal_number = getattr(signal, _signal_name, None)
    if _signal_number is not None:
        signal.signal(_signal_number, _interrupted)

_PARENT = _temp_base() / "mda-check-runs-v1"
_prepare_parent()
_sweep()
ROOT = _allocate()

for _name, _folder in {
    "HOME": "home", "USERPROFILE": "home", "APPDATA": "config",
    "LOCALAPPDATA": "data", "XDG_DATA_HOME": "data", "XDG_CONFIG_HOME": "config",
    "XDG_CACHE_HOME": "cache", "XDG_RUNTIME_DIR": "runtime", "MDA_INSTALL_ROOT": "install",
    "TEMP": "temp", "TMP": "temp", "TMPDIR": "temp",
}.items():
    _path = ROOT / _folder
    _path.mkdir(mode=0o700, exist_ok=True)
    os.environ[_name] = str(_path)
os.environ["MDA_CHECK_RUN_ROOT"] = str(ROOT)
os.environ.pop("MEDIADL_PORTABLE", None)
tempfile.tempdir = None

# PySide при импорте QtCore записывает в atexit уничтожение QCoreApplication.
# atexit идёт в обратном порядке, и уборка, записанная выше, при прерывании
# исполнялась бы уже без приложения Qt: закрыватели контроллеров работали бы
# с удалёнными объектами. Вторая запись после импорта QtCore исполняется
# раньше Qt; повторный вызов cleanup ничего не делает.
importlib.import_module("PySide6.QtCore")
atexit.register(_cleanup_at_exit)
