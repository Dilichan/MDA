"""Ownership records for conversion parts outside the application directory."""

from __future__ import annotations

import json
import logging
import os
import re
from pathlib import Path

from mediadl.services import cleanup
from mediadl.utils import paths, state_file

log = logging.getLogger(__name__)
_PART_NAME = re.compile(r"\.[a-f0-9]{12}\.[a-f0-9]{12}\.part\.[^/\\.]+")
_RECORD_NAME = re.compile(r"[0-9]+-[a-f0-9]{12}-[a-f0-9]{12}\.json")


def records_root() -> Path:
    return paths.app_data_dir() / "recovery" / "conversion"


def register_partial(partial: Path) -> Path:
    """Reserve the inode and persist ownership before FFmpeg may write bytes."""
    partial = partial.absolute()
    if _PART_NAME.fullmatch(partial.name) is None:
        raise ValueError("Invalid owned conversion part")
    root = records_root()
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    record = root / f"{cleanup.own_name()}.json"
    temporary = record.with_suffix(".tmp")
    with partial.open("xb") as output:
        item = os.fstat(output.fileno())
    try:
        with temporary.open("x", encoding="utf-8") as stream:
            json.dump({"version": 1, "path": str(partial),
                       "device": item.st_dev, "inode": item.st_ino}, stream)
            stream.flush()
            os.fsync(stream.fileno())
        state_file.replace(temporary, record)
    except BaseException:
        partial.unlink(missing_ok=True)
        record.unlink(missing_ok=True)
        raise
    finally:
        temporary.unlink(missing_ok=True)
    return record


def retire_partial(record: Path, partial: Path) -> None:
    """A failed unlink keeps its record so a later startup can finish it."""
    if not partial.exists():
        try:
            record.unlink(missing_ok=True)
        except OSError:
            log.debug("Запись завершённой конвертации будет убрана при следующем запуске")


def sweep_conversion_parts() -> int:
    """Called after the profile's single-instance lease, before starting work."""
    removed = 0
    root = records_root()
    for record in (*root.glob("*.json"), *root.glob("*.tmp")):
        if (_RECORD_NAME.fullmatch(record.with_suffix(".json").name) is None or record.is_symlink()
                or cleanup.is_own(record)):
            continue
        try:
            if record.stat().st_size > 16 * 1024:
                continue
            value = json.loads(record.read_bytes())
            if not isinstance(value, dict) or value.get("version") != 1:
                raise ValueError("Invalid conversion record")
            name = value.get("path")
            if (not isinstance(name, str) or type(value.get("device")) is not int
                    or type(value.get("inode")) is not int):
                raise ValueError("Invalid conversion identity")
            partial = Path(name)
            if not partial.is_absolute() or _PART_NAME.fullmatch(partial.name) is None:
                raise ValueError("Invalid conversion path")
            try:
                item = partial.lstat()
            except FileNotFoundError:
                record.unlink(missing_ok=True)
                continue
            if (not partial.is_symlink() and partial.is_file()
                    and (item.st_dev, item.st_ino) == (value.get("device"), value.get("inode"))):
                partial.unlink()
                removed += 1
            # A replacement belongs to someone else; never retry deleting it.
            record.unlink(missing_ok=True)
        except ValueError:
            # A killed initial writer cannot have started FFmpeg: only an
            # empty reserved inode may exist. Never retain a broken intent
            # as a permanent veto on uninstall. Published JSON is atomic.
            if record.suffix == ".tmp":
                try:
                    record.unlink(missing_ok=True)
                except OSError:
                    log.warning("Не убрана незавершённая запись конвертации")
            else:
                log.warning("Повреждена запись восстановления конвертации; она сохранена")
        except OSError:
            log.warning("Не удалось убрать остаток конвертации; запись сохранена")
    if removed:
        log.info("Убрано незавершённых конвертаций прошлого запуска: %s", removed)
    return removed
