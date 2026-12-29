"""Очистка временных файлов и кеша превью (раздел 34 ТЗ)."""

from __future__ import annotations

import contextlib
import logging
import os
import shutil
import uuid
from collections.abc import Callable, Iterable
from pathlib import Path

from mediadl.utils import paths

log = logging.getLogger(__name__)

# PID после аварийного завершения может почти сразу достаться новому
# экземпляру. Одна только проверка PID тогда принимала старые гигабайтные
# каталоги за свои и оставляла их до следующего совпадения. Эта метка живёт
# ровно один процесс и отделяет текущую работу от любого прошлого запуска.
_RUN_MARKER = uuid.uuid4().hex[:12]


def cleanup_task(task_id: str, *, keep_partial: bool = False) -> None:
    """Удалить временный каталог задачи.

    При ``keep_partial`` сохраняются части ``.part``/``.ytdl`` — они нужны
    для возобновления загрузки.
    """
    directory = paths.temp_root() / task_id
    if not directory.exists():
        return

    if keep_partial:
        for entry in directory.iterdir():
            if entry.is_file() and entry.suffix.lower() not in {".part", ".ytdl"}:
                try:
                    entry.unlink()
                except OSError:
                    continue
        return

    if not remove_path(directory):
        log.warning(
            "Временный каталог задачи %s занят и не удалён — уберётся при "
            "следующем запуске", task_id,
        )
    else:
        log.debug("Удалён временный каталог задачи %s", task_id)


def looks_like_task_dir(name: str) -> bool:
    """Имя каталога задачи: двенадцать шестнадцатеричных знаков (`uuid4().hex[:12]`)."""
    return len(name) == 12 and all(character in "0123456789abcdef" for character in name)


def sweep_task_leftovers(keep: Iterable[str]) -> int:
    """Убрать каталоги задач, которых в очереди больше нет. Возвращает число убранных.

    Спрашиваем очередь, а не часы: папка задачи на паузе живёт столько,
    сколько живёт задача. Прежняя уборка «старше суток» стирала скачанное
    у задачи, которую отложили на день, — она возобновлялась с нуля без
    единой строки в журнале. Каталоги с другими именами (заготовки комнаты,
    чужие остатки) — не наши: у них свои уборки.
    """
    alive = set(keep)
    root = paths.temp_root()
    if not root.is_dir():
        return 0
    removed = 0
    for entry in root.iterdir():
        if not entry.is_dir() or not looks_like_task_dir(entry.name) or entry.name in alive:
            continue
        if remove_path(entry):
            removed += 1
    return removed


def sweep_foreign(root: Path, *, prefix: str = "") -> int:
    """Убрать из каталога остатки прошлых запусков. Возвращает счёт.

    «Наше» — то, в имени чего стоит номер этого процесса. Приложение
    могло упасть или его могли снять, и файлы остались бы на диске
    навсегда; уборка идёт до первой строчки интерфейса, поэтому цена
    ошибки — стёртый фильм у того, кто прямо сейчас его смотрит. Номер
    процесса снимает эту цену надёжнее замка на файле.

    ``prefix`` отделяет свои каталоги от чужих в общем temp: рядом лежат
    части незавершённых загрузок, которые ждут возобновления.

    Правило одно на две уборки — копий ролика и заготовок личного видео.
    Каждая была написана своя, и одна из них считала убранным то, что
    осталось занятым.
    """
    if not root.is_dir():
        return 0

    removed = 0
    for entry in root.iterdir():
        if not entry.name.startswith(prefix) or is_own(entry, prefix):
            continue
        if remove_path(entry):
            removed += 1
    return removed


def own_name(prefix: str = "") -> str:
    """Имя временного каталога этого запуска.

    ``<префикс><pid>-<метка запуска>-<случайное>`` позволяет уборке отличить
    свою живую работу от прошлого процесса даже при повторно выданном PID.
    Формат создаётся и читается только здесь: разошедшийся разделитель стёр
    бы фильм, который прямо сейчас смотрят.
    """
    return f"{prefix}{os.getpid()}-{_RUN_MARKER}-{uuid.uuid4().hex[:12]}"


def is_own(entry: Path, prefix: str = "") -> bool:
    """Создано этим запуском — по PID и случайной метке запуска."""
    return entry.name.startswith(f"{prefix}{os.getpid()}-{_RUN_MARKER}-")


def remove_path(path: Path) -> bool:
    """Убрать файл или каталог. ``True`` — его больше нет.

    ``ignore_errors`` молчит, поэтому об успехе судят по факту: занятый
    антивирусом, проигрывателем или ещё пишущим FFmpeg файл Windows не
    отдаёт, и запись «удалён» без проверки скрывала бы это от журнала. Одна
    из семи копий этой идиомы проверку уже потеряла и считала убранным
    занятое.
    """
    if path.is_dir():
        shutil.rmtree(path, ignore_errors=True)
    else:
        with contextlib.suppress(OSError):
            path.unlink()
    return not path.exists()


def prepare_task_dir(task_id: str) -> Path:
    """Создать чистый временный каталог для задачи."""
    return paths.task_temp_dir(task_id)


def directory_size(path: Path, *, stopped: Callable[[], bool] | None = None) -> int:
    total = 0
    if not path.exists():
        return 0
    for entry in path.rglob("*"):
        if stopped is not None and stopped():
            break
        try:
            if entry.is_file():
                total += entry.stat().st_size
        except OSError:
            continue
    return total


def cache_report(*, stopped: Callable[[], bool] | None = None) -> dict[str, int]:
    """Размеры служебных каталогов — для раздела настроек."""
    return {
        "temp": directory_size(paths.temp_root(), stopped=stopped),
        "thumbnails": directory_size(paths.thumbnails_dir(), stopped=stopped),
        "cache": directory_size(paths.cache_dir(), stopped=stopped),
    }


def clear_all_caches(
    keep: Iterable[str] = (), *, protected: Callable[[Path], bool] | None = None,
    stopped: Callable[[], bool] | None = None,
) -> int:
    """Очистка временных данных. Возвращает освобождённый объём в байтах.

    ``keep`` — имена каталогов внутри ``temp``, которые трогать нельзя:
    незавершённые загрузки и скачанный для просмотра ролик. Раньше очистка
    сносила ``temp`` целиком, и нажатие «Очистить кеш» посреди загрузки
    роняло её на «файл не найден во временном каталоге» — при том что
    пользователь всего лишь хотел освободить место.
    """
    protected_names = {str(name) for name in keep}
    freed = 0

    root = paths.temp_root()
    for entry in root.iterdir():
        if stopped is not None and stopped():
            return freed
        if entry.name in protected_names or (protected is not None and protected(entry)):
            continue
        size = directory_size(entry, stopped=stopped) if entry.is_dir() else _file_size(entry)
        if stopped is not None and stopped():
            return freed
        if remove_path(entry):
            freed += size

    for directory in (paths.thumbnails_dir(), paths.cache_dir()):
        size = directory_size(directory, stopped=stopped)
        if stopped is not None and stopped():
            return freed
        try:
            shutil.rmtree(directory, ignore_errors=True)
            directory.mkdir(parents=True, exist_ok=True)
            freed += size
        except OSError as exc:
            log.warning("Не удалось очистить %s: %s", directory, exc)

    log.info("Очищено временных данных: %s байт", freed)
    return freed


def _file_size(path: Path) -> int:
    try:
        return path.stat().st_size
    except OSError:
        return 0
