"""Публикация готового временного файла без гонки имён.

Копирование и fsync выполняет worker до входа сюда. Единственный короткий
lock защищает выбор имени между нашими задачами; атомарный no-replace
защищает также от файла, появившегося из другой программы.
"""

from __future__ import annotations

import ctypes
import errno
import logging
import os
import re
import secrets
import stat
import sys
import threading
from collections.abc import Sequence
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path

from mediadl.utils.filename import ConflictPolicy, resolve_output_path
from mediadl.utils.publication_journal import PublicationJournal, journal_root

_COMMIT = threading.Lock()
MAX_PUBLICATION_ATTEMPTS = 100
log = logging.getLogger(__name__)
_JOURNAL: ContextVar[PublicationJournal | None] = ContextVar("publication_journal", default=None)
_JOURNAL_NAME = re.compile(r"[0-9]+-[a-f0-9]{12}-[a-f0-9]{12}\.json")
_PARKED_NAME = re.compile(r"\.mda-publication-[a-f0-9]{32}")

_Identity = tuple[int, int, int, int]


def _identity(path: Path) -> _Identity:
    item = path.lstat()
    return item.st_dev, item.st_ino, item.st_size, item.st_mtime_ns


@dataclass
class _Publication:
    source: Path
    target: Path
    identity: _Identity
    final: Path | None = None
    published: bool = False
    skipped: bool = False
    backup: Path | None = None
    backup_identity: _Identity | None = None
    skipped_file: Path | None = None


def _park_file(path: Path) -> Path | None:
    """Move the current directory entry before deciding whether we own it."""
    for _attempt in range(MAX_PUBLICATION_ATTEMPTS):
        parked = path.with_name(f".mda-publication-{secrets.token_hex(16)}")
        try:
            _rename_without_replace(path, parked)
        except FileExistsError:
            continue
        except FileNotFoundError:
            return None
        return parked
    raise FileExistsError(errno.EEXIST, "Cannot reserve publication recovery path", str(path))


def _restore_parked(path: Path, target: Path, *, rename_if_busy: bool) -> Path:
    destination = target
    for _attempt in range(MAX_PUBLICATION_ATTEMPTS):
        try:
            _rename_without_replace(path, destination)
            return destination
        except FileExistsError:
            if not rename_if_busy:
                raise
            stem = f"{target.stem.lstrip('.') or 'Файл'} (восстановлено)"
            destination, _skip = resolve_output_path(
                target.parent, stem, target.suffix, ConflictPolicy.RENAME
            )
    raise FileExistsError(errno.EEXIST, "Cannot restore publication recovery file", str(path))


def _restore_file(
    path: Path, target: Path, expected: _Identity, *, rename_if_busy: bool = False
) -> None:
    parked = _park_file(path)
    if parked is None:
        raise FileNotFoundError(errno.ENOENT, "Publication file disappeared", str(path))
    if _identity(parked) != expected:
        # The final name was replaced by another program. Put that program's
        # file back without replacing an even newer directory entry.
        try:
            _restore_parked(parked, path, rename_if_busy=True)
        except OSError as error:
            error.add_note(f"Changed publication file preserved at {parked}")
            raise
        raise OSError(errno.ESTALE, "Publication file was changed by another writer", str(path))
    try:
        restored = _restore_parked(parked, target, rename_if_busy=rename_if_busy)
        if restored != target:
            log.warning("Прежний файл восстановлен рядом с изменённым: %s", restored.name)
    except OSError as error:
        error.add_note(f"Publication recovery file preserved at {parked}")
        raise


def _discard_file(path: Path, expected: _Identity) -> None:
    parked = _park_file(path)
    if parked is None:
        return
    if _identity(parked) != expected:
        try:
            _restore_parked(parked, path, rename_if_busy=True)
        except OSError as error:
            error.add_note(f"Changed cleanup file preserved at {parked}")
            raise
        raise OSError(errno.ESTALE, "Publication cleanup file was changed", str(path))
    try:
        parked.unlink()
    except OSError as error:
        error.add_note(f"Committed publication cleanup file preserved at {parked}")
        raise


def _publish_locked(item: _Publication, policy: str) -> None:
    for _attempt in range(MAX_PUBLICATION_ATTEMPTS):
        final, skip = resolve_output_path(
            item.target.parent, item.target.stem, item.target.suffix, policy,
            prepared_stem=True,
        )
        item.final = final
        if skip:
            item.skipped = True
            return
        if policy == ConflictPolicy.OVERWRITE:
            item.backup = _park_file(final)
            if item.backup is not None:
                item.backup_identity = _identity(item.backup)
                if stat.S_ISDIR(item.backup.lstat().st_mode):
                    raise IsADirectoryError(errno.EISDIR, "Output is a directory", str(final))
        try:
            _rename_without_replace(item.source, final)
        except FileExistsError:
            if policy == ConflictPolicy.OVERWRITE:
                raise  # Preserve both the saved original and the competing writer.
            continue
        item.published = True
        if _identity(final) != item.identity:
            raise OSError(errno.ESTALE, "Staged publication file was changed", str(final))
        return
    raise FileExistsError(errno.EEXIST, "Output names keep changing", str(item.target))


def _rollback(items: list[_Publication], failure: BaseException) -> bool:
    complete = True
    for item in reversed(items):
        restores: list[tuple[Path, Path, _Identity, bool]] = []
        if item.published and item.final is not None:
            restores.append((item.final, item.source, item.identity, False))
        if item.skipped_file is not None:
            restores.append((item.skipped_file, item.source, item.identity, False))
        if item.backup is not None and item.backup_identity is not None and item.final is not None:
            restores.append((item.backup, item.final, item.backup_identity, True))
        for path, target, expected, rename_if_busy in restores:
            try:
                _restore_file(path, target, expected, rename_if_busy=rename_if_busy)
            except OSError as error:
                complete = False
                failure.add_note(
                    f"Publication rollback incomplete: {error}; recovery source {path}"
                )
                for note in getattr(error, "__notes__", ()):
                    failure.add_note(note)
                log.error("Откат публикации требует восстановления: %s", error)
    return complete


def publish_ready_many(
    entries: Sequence[tuple[Path, Path]],
    policy: str = ConflictPolicy.RENAME,
) -> list[Path]:
    """Publish one prepared set; rollback all renames on a pre-commit failure.

    The caller prepares its own staged files on the destination volume first.
    Other MDA publishers share this commit lock. Multiple names are not an OS
    transaction: an external writer can prevent rollback; then recovery copies
    are preserved and reported instead of replacing or deleting foreign files.
    Cleanup after the common commit cannot turn success into a retryable error.
    """
    items: list[_Publication] = []
    source_keys = [os.path.normcase(str(source.resolve())) for source, _target in entries]
    if len(set(source_keys)) != len(source_keys):
        raise ValueError("Publication requires distinct staged files")
    for source, target in entries:
        if os.path.normcase(str(target.resolve())) in source_keys:
            raise ValueError("Publication requires separate staged and output files")
        if not stat.S_ISREG(source.lstat().st_mode):
            raise ValueError("Publication requires regular staged files")
        items.append(_Publication(source, target, _identity(source)))
    journal = PublicationJournal()
    token = _JOURNAL.set(journal)
    try:
        return _publish_journaled(items, policy, journal)
    finally:
        _JOURNAL.reset(token)


def _publish_journaled(
    items: list[_Publication], policy: str, journal: PublicationJournal,
) -> list[Path]:
    with _COMMIT:
        try:
            for item in items:
                _publish_locked(item, policy)
            # Do not unlink skipped inputs during the reversible part. Renames
            # consume all staged names together; deletion follows the commit.
            for item in items:
                if item.skipped:
                    item.skipped_file = _park_file(item.source)
                    if item.skipped_file is None:
                        raise FileNotFoundError(
                            errno.ENOENT, "Skipped staged file disappeared", str(item.source)
                        )
                    if _identity(item.skipped_file) != item.identity:
                        raise OSError(
                            errno.ESTALE, "Skipped staged file was changed", str(item.source)
                        )
            disposable = {
                item.backup_identity for item in items if item.backup_identity is not None
            } | {item.identity for item in items if item.skipped_file is not None}
            journal.commit(disposable)
        except BaseException as failure:
            if _rollback(items, failure) and _fully_rolled_back(journal):
                journal.finish()
            raise
        # All renames have succeeded: the whole set is now committed.
        result = [item.final for item in items if item.final is not None]
    cleaned = True
    for item in items:
        cleanup = []
        if item.skipped_file is not None:
            cleanup.append((item.skipped_file, item.identity))
        if item.backup is not None and item.backup_identity is not None:
            cleanup.append((item.backup, item.backup_identity))
        for path, expected in cleanup:
            try:
                _discard_file(path, expected)
            except OSError as error:
                cleaned = False
                log.warning("Набор сохранён; резерв публикации оставлен для уборки: %s", error)
                for note in getattr(error, "__notes__", ()):
                    log.warning("%s", note)
    if cleaned:
        journal.finish()
    return result


def _rename_without_replace(source: Path, target: Path) -> None:
    journal = _JOURNAL.get()
    if journal is not None:
        journal.before_move(source, target, _identity(source))
    if sys.platform == "win32":
        # В отличие от POSIX rename, Windows rename не заменяет target.
        source.rename(target)
        return
    # Поддерживаемые Linux используют glibc >= 2.35. На неподдерживаемом
    # томе честный отказ безопаснее fallback с exists -> replace.
    library = ctypes.CDLL(None, use_errno=True)
    try:
        rename = library.renameat2
    except AttributeError as error:
        raise OSError(errno.ENOSYS, "Atomic no-replace rename is unavailable") from error
    rename.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
    rename.restype = ctypes.c_int
    if rename(-100, os.fsencode(source), -100, os.fsencode(target), 1) != 0:
        code = ctypes.get_errno()
        raise OSError(code, os.strerror(code), str(target))


def _matches(path: Path, expected: _Identity) -> bool:
    try:
        return _identity(path) == expected
    except FileNotFoundError:
        return False


def _fully_rolled_back(journal: PublicationJournal) -> bool:
    originals: dict[_Identity, Path] = {}
    for source, _target, identity in journal.moves:
        originals.setdefault(identity, source)
    try:
        return (
            all(_matches(source, identity) for identity, source in originals.items())
            and not any(target != originals[identity] and _matches(target, identity)
                        for _source, target, identity in journal.moves)
        )
    except OSError:
        return False


def recover_publications() -> int:
    """Recover only durable intents, after acquiring the profile's startup lease.

    Never scan a user's folders for random hidden files. Pre-commit moves
    are undone without replacing a competing writer. After commit, only
    recorded parked files with their original identity may be discarded.
    Recovery moves are journaled too, so another crash remains recoverable.
    """
    from mediadl.services import cleanup

    recovered = 0
    root = journal_root()
    for temporary in root.glob("*.tmp"):
        if (_JOURNAL_NAME.fullmatch(temporary.with_suffix(".json").name)
                and not cleanup.is_own(temporary) and not temporary.is_symlink()):
            try:
                temporary.unlink(missing_ok=True)
            except OSError:
                log.warning("Не убран незавершённый файл журнала публикации")
    for record in root.glob("*.json"):
        if _JOURNAL_NAME.fullmatch(record.name) is None or cleanup.is_own(record):
            continue
        try:
            journal = PublicationJournal.read(record)
            token = _JOURNAL.set(journal)
            try:
                if journal.committed:
                    for _source, parked, expected in tuple(journal.moves):
                        if (expected in journal.disposable
                                and _PARKED_NAME.fullmatch(parked.name)
                                and _matches(parked, expected)):
                            _discard_file(parked, expected)
                else:
                    for source, target, expected in reversed(tuple(journal.moves)):
                        if _matches(source, expected) or not _matches(target, expected):
                            continue
                        _restore_file(target, source, expected, rename_if_busy=True)
                journal.finish()
                recovered += 1
            finally:
                _JOURNAL.reset(token)
        except (OSError, ValueError):
            log.warning("Восстановление публикации отложено; журнал сохранён", exc_info=True)
    if recovered:
        log.info("Восстановлено незавершённых публикаций: %s", recovered)
    return recovered


def publish_ready(
    source: Path,
    target: Path,
    policy: str = ConflictPolicy.RENAME,
) -> Path:
    """Потребить свой готовый staged-файл и вернуть фактический путь.

    source обязан быть собственным временным файлом на томе назначения.
    SKIP удаляет только этот staged-файл; OVERWRITE — явное разрешение
    пользователя. При отказе staged остаётся владельцу для уборки.
    """
    return publish_ready_many([(source, target)], policy)[0]
