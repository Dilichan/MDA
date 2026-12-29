"""Functional local bookmarks, independent of logs and analytics retention.

Only the caller's disk worker may use this repository. Identity follows a
file through a rename; bounded content samples additionally guard inode reuse
and support an unambiguous copy to another filesystem. They are deliberately
not a full-file checksum or an authenticity guarantee.
"""

from __future__ import annotations

import hashlib
import math
import os
import sqlite3
import stat
import time
import uuid
from collections import Counter
from collections.abc import Callable, Sequence
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from typing import Any

from mediadl.database.connection import Database, get_database

SAMPLE_BYTES = 32 * 1024
MAX_FILES = 500


@dataclass(frozen=True, slots=True)
class ProgressIdentity:
    device: int
    inode: int
    size: int
    mtime_ns: int
    fingerprint: str = ""


@dataclass(frozen=True, slots=True)
class ProgressEntry:
    path: str
    file_id: str
    identity: ProgressIdentity
    position: float = 0.0
    duration: float = 0.0
    completed: bool = False
    folder_id: str = ""
    folder_path: str = ""
    requested_path: str = ""

    def payload(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True, slots=True)
class ProgressPlan:
    folder: str
    entries: tuple[ProgressEntry, ...]
    selected_index: int = -1

    def payload(self) -> dict[str, Any]:
        return {"folder": self.folder, "entries": [entry.payload() for entry in self.entries],
                "selected_index": self.selected_index}


class ProgressCancelledError(InterruptedError):
    """No result or database mutation belongs to an obsolete lookup."""


class ProgressStaleError(ValueError):
    """The selected path no longer identifies the file that was opened."""


def create_progress_schema(conn: sqlite3.Connection) -> None:
    """Migration body; never commits its caller's transaction."""
    statements = (
        """CREATE TABLE IF NOT EXISTS local_progress_files (
            id TEXT PRIMARY KEY, device TEXT NOT NULL, inode TEXT NOT NULL,
            size INTEGER NOT NULL, mtime_ns INTEGER NOT NULL,
            fingerprint TEXT NOT NULL, path TEXT NOT NULL,
            position REAL NOT NULL, duration REAL NOT NULL,
            completed INTEGER NOT NULL, updated_ns INTEGER NOT NULL,
            folder_id TEXT NOT NULL DEFAULT '')""",
        """CREATE INDEX IF NOT EXISTS local_progress_identity
            ON local_progress_files(device,inode,size)""",
        """CREATE INDEX IF NOT EXISTS local_progress_content
            ON local_progress_files(size,fingerprint)""",
        """CREATE TABLE IF NOT EXISTS local_progress_folders (
            id TEXT PRIMARY KEY, device TEXT NOT NULL, inode TEXT NOT NULL,
            path TEXT NOT NULL, last_file_id TEXT NOT NULL DEFAULT '',
            updated_ns INTEGER NOT NULL)""",
        """CREATE INDEX IF NOT EXISTS local_progress_folder_identity
            ON local_progress_folders(device,inode)""",
        """CREATE INDEX IF NOT EXISTS local_progress_folder_path
            ON local_progress_folders(path)""",
        """CREATE TABLE IF NOT EXISTS local_progress_state (
            key TEXT PRIMARY KEY, value TEXT NOT NULL)""",
    )
    for statement in statements:
        conn.execute(statement)


def _check(stopped: Callable[[], bool]) -> None:
    if stopped():
        raise ProgressCancelledError("Local progress lookup cancelled")


def _path(path: Path) -> str:
    # Resolving in the worker also makes symlink aliases share a bookmark.
    # Preserve spelling for display and the existing track-choice owner.
    return str(path.resolve(strict=True))


def _identity(info: os.stat_result, fingerprint: str = "") -> ProgressIdentity:
    return ProgressIdentity(info.st_dev, info.st_ino, info.st_size,
                            info.st_mtime_ns, fingerprint)


def _fingerprint(path: Path, expected: ProgressIdentity,
                 stopped: Callable[[], bool]) -> str:
    """Read at most 96 KiB, checking cancellation and identity at each boundary."""
    _check(stopped)
    digest = hashlib.sha256(b"MDA local progress v1\0")
    digest.update(str(expected.size).encode("ascii"))
    offsets = sorted({0, max(0, (expected.size - SAMPLE_BYTES) // 2),
                      max(0, expected.size - SAMPLE_BYTES)})
    with path.open("rb") as stream:
        if _identity(os.fstat(stream.fileno())) != replace(expected, fingerprint=""):
            raise ProgressStaleError("Local file changed before reading")
        for offset in offsets:
            _check(stopped)
            stream.seek(offset)
            chunk = stream.read(min(SAMPLE_BYTES, max(0, expected.size - offset)))
            if len(chunk) != min(SAMPLE_BYTES, max(0, expected.size - offset)):
                raise ProgressStaleError("Local file changed while reading")
            digest.update(offset.to_bytes(8, "big"))
            digest.update(chunk)
        _check(stopped)
        if _identity(os.fstat(stream.fileno())) != replace(expected, fingerprint=""):
            raise ProgressStaleError("Local file changed while reading")
    if _identity(path.stat()) != replace(expected, fingerprint=""):
        raise ProgressStaleError("Local file changed after reading")
    return digest.hexdigest()


def _seconds(value: float) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError("Invalid local progress time")
    value = float(value)
    if not math.isfinite(value) or value < 0 or value >= 2**53:
        raise ValueError("Invalid local progress time")
    return value


class LocalProgressRepository:
    def __init__(self, db: Database | None = None) -> None:
        self._db = db or get_database()

    def last_folder(self) -> str:
        row = self._db.query_one(
            "SELECT value FROM local_progress_state WHERE key='last_folder'",
        )
        if row:
            try:
                if Path(str(row[0])).is_dir():
                    return str(row[0])
            except OSError:
                pass
        # A temporarily absent SD card does not erase its durable preference.
        return ""

    def remember_folder(self, folder: str) -> None:
        path = Path(_path(Path(folder)))
        info = path.stat()
        if not stat.S_ISDIR(info.st_mode):
            raise ValueError("Local progress folder is not a directory")
        with self._db.transaction() as conn:
            row = conn.execute("""SELECT id FROM local_progress_folders
                WHERE device=? AND inode=? AND (inode<>'0' OR path=?)
                ORDER BY updated_ns DESC LIMIT 1""",
                               (str(info.st_dev), str(info.st_ino), str(path))).fetchone()
            folder_id = str(row[0]) if row else uuid.uuid4().hex
            conn.execute("""INSERT INTO local_progress_folders
                (id,device,inode,path,last_file_id,updated_ns) VALUES(?,?,?,?,'',?)
                ON CONFLICT(id) DO UPDATE SET path=excluded.path,
                    updated_ns=excluded.updated_ns""",
                         (folder_id, str(info.st_dev), str(info.st_ino), str(path), time.time_ns()))
            conn.execute("""INSERT INTO local_progress_state(key,value)
                VALUES('last_folder',?) ON CONFLICT(key) DO UPDATE SET value=excluded.value""",
                         (str(path),))

    def resolve(self, folder: Path | None, files: Sequence[Path],
                stopped: Callable[[], bool] = lambda: False) -> ProgressPlan:
        if len(files) > MAX_FILES:
            raise ValueError("Too many local progress files")
        _check(stopped)
        folder_path = _path(folder) if folder is not None else ""
        folder_row: sqlite3.Row | None = None
        if folder_path:
            info = Path(folder_path).stat()
            if not stat.S_ISDIR(info.st_mode):
                raise ValueError("Local progress folder is not a directory")
            if info.st_ino:
                folder_row = self._db.query_one("""SELECT * FROM local_progress_folders
                    WHERE device=? AND inode=? ORDER BY updated_ns DESC LIMIT 1""",
                                                (str(info.st_dev), str(info.st_ino)))
            else:
                folder_row = self._db.query_one("""SELECT * FROM local_progress_folders
                    WHERE path=? AND device=? AND inode='0' LIMIT 1""",
                                                (folder_path, str(info.st_dev)))
        folder_id = str(folder_row["id"]) if folder_row else (
            uuid.uuid4().hex if folder_path else "")
        candidates: list[tuple[str, ProgressIdentity, str]] = []
        seen: set[str] = set()
        for item in files:
            _check(stopped)
            try:
                path = _path(item)
                info = Path(path).stat()
                key = os.path.normcase(path)
                if key in seen or not stat.S_ISREG(info.st_mode):
                    continue
            except OSError:
                continue
            seen.add(key)
            candidates.append((path, _identity(info), str(item)))
        current_ids = {(str(identity.device), str(identity.inode))
                       for _, identity, _ in candidates if identity.inode}
        rows: list[sqlite3.Row | None] = []
        entries: list[ProgressEntry] = []
        strong: list[bool] = []
        for path, identity, requested_path in candidates:
            _check(stopped)
            known_size = self._db.query_one(
                "SELECT 1 FROM local_progress_files WHERE size=? LIMIT 1", (identity.size,),
            )
            row = None
            exact = False
            if known_size:
                try:
                    identity = replace(identity, fingerprint=_fingerprint(Path(path), identity, stopped))
                except (OSError, ProgressStaleError):
                    continue
                matches = self._db.query("""SELECT * FROM local_progress_files
                    WHERE device=? AND inode=? AND size=? AND fingerprint=?
                    ORDER BY updated_ns DESC LIMIT 2""",
                                         (str(identity.device), str(identity.inode),
                                          identity.size, identity.fingerprint)) if identity.inode else []
                if matches:
                    # A same-inode rewrite may alter bytes outside the samples.
                    # Rename preserves mtime; a changed mtime is conservatively
                    # a new source, even if its sampled bytes stayed equal.
                    current = [item for item in matches
                               if int(item["mtime_ns"]) == identity.mtime_ns]
                    if len(current) == 1:
                        row, exact = current[0], True
                else:
                    matches = self._db.query("""SELECT * FROM local_progress_files
                        WHERE size=? AND fingerprint=? LIMIT 2""",
                                             (identity.size, identity.fingerprint))
                    if len(matches) == 1 and (str(matches[0]["device"]),
                                             str(matches[0]["inode"])) not in current_ids:
                        candidate = matches[0]
                        if (os.path.normcase(str(candidate["path"])) != os.path.normcase(path)
                                or int(candidate["mtime_ns"]) == identity.mtime_ns):
                            row = candidate
            rows.append(row)
            strong.append(exact)
            entries.append(ProgressEntry(
                path, str(row["id"]) if row else uuid.uuid4().hex, identity,
                float(row["position"]) if row else 0.0,
                float(row["duration"]) if row else 0.0,
                bool(row["completed"]) if row else False, folder_id, folder_path, requested_path,
            ))
        # Two copies of the same moved episode do not identify the intended one.
        counts = Counter(entry.file_id for entry in entries)
        for index, entry in enumerate(entries):
            if counts[entry.file_id] > 1 and not strong[index]:
                entries[index] = replace(entry, file_id=uuid.uuid4().hex, position=0.0,
                                         duration=0.0, completed=False)
                rows[index] = None
        selected = -1
        last_id = str(folder_row["last_file_id"]) if folder_row else ""
        if last_id:
            selected = next((i for i, entry in enumerate(entries)
                             if entry.file_id == last_id), -1)
        if selected < 0:
            saved = [(int(row["updated_ns"]), i) for i, row in enumerate(rows) if row is not None]
            selected = max(saved)[1] if saved else (0 if entries else -1)
        # Unseen episodes need no content I/O. Only the one about to be opened
        # needs an identity that may later be accepted by save().
        if selected >= 0 and not entries[selected].identity.fingerprint:
            entry = entries[selected]
            _check(stopped)
            fingerprint = _fingerprint(Path(entry.path), entry.identity, stopped)
            entries[selected] = replace(entry, identity=replace(entry.identity,
                                                               fingerprint=fingerprint))
        _check(stopped)
        return ProgressPlan(folder_path, tuple(entries), selected)

    def save(self, entry: ProgressEntry, position: float, duration: float,
             completed: bool = False) -> None:
        position, duration = _seconds(position), _seconds(duration)
        if duration:
            position = min(position, duration)
        identity = entry.identity
        if (not entry.file_id or len(entry.file_id) > 64 or len(identity.fingerprint) != 64
                or any(char not in "0123456789abcdef" for char in identity.fingerprint)):
            raise ValueError("Local progress identity is not confirmed")
        path = Path(entry.path)
        if _identity(path.stat()) != replace(identity, fingerprint=""):
            raise ProgressStaleError("Local file no longer matches opened source")
        folder_info = Path(entry.folder_path).stat() if entry.folder_path and entry.folder_id else None
        now = time.time_ns()
        with self._db.transaction() as conn:
            folder_id = entry.folder_id
            if folder_info is not None:
                if not stat.S_ISDIR(folder_info.st_mode):
                    raise ProgressStaleError("Local progress folder changed")
                # remember_folder may have committed after the read-only plan.
                # Reuse its owner ID instead of creating a competing bookmark.
                row = conn.execute("""SELECT id FROM local_progress_folders
                    WHERE device=? AND inode=? AND (inode<>'0' OR path=?)
                    ORDER BY updated_ns DESC LIMIT 1""",
                                   (str(folder_info.st_dev), str(folder_info.st_ino),
                                    entry.folder_path)).fetchone()
                if row is not None:
                    folder_id = str(row[0])
            conn.execute("""INSERT INTO local_progress_files
                (id,device,inode,size,mtime_ns,fingerprint,path,position,duration,
                 completed,updated_ns,folder_id) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)
                ON CONFLICT(id) DO UPDATE SET device=excluded.device,inode=excluded.inode,
                    size=excluded.size,mtime_ns=excluded.mtime_ns,fingerprint=excluded.fingerprint,
                    path=excluded.path,position=excluded.position,duration=excluded.duration,
                    completed=excluded.completed,updated_ns=excluded.updated_ns,
                    folder_id=CASE WHEN excluded.folder_id<>'' THEN excluded.folder_id
                                   ELSE local_progress_files.folder_id END""",
                         (entry.file_id, str(identity.device), str(identity.inode), identity.size,
                          identity.mtime_ns, identity.fingerprint, entry.path, position, duration,
                          int(completed), now, folder_id))
            if folder_info is not None:
                conn.execute("""INSERT INTO local_progress_folders
                    (id,device,inode,path,last_file_id,updated_ns) VALUES(?,?,?,?,?,?)
                    ON CONFLICT(id) DO UPDATE SET device=excluded.device,inode=excluded.inode,
                        path=excluded.path,last_file_id=excluded.last_file_id,
                        updated_ns=excluded.updated_ns""",
                             (folder_id, str(folder_info.st_dev), str(folder_info.st_ino),
                              entry.folder_path, entry.file_id, now))
