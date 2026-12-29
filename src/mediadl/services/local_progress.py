"""One lazy disk owner for local playback bookmarks and identity lookups."""

from __future__ import annotations

import logging
import sqlite3
import threading
import time
from collections import OrderedDict
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from PySide6.QtCore import QObject, Qt, Signal, Slot

from mediadl.database.local_progress import (
    LocalProgressRepository,
    ProgressCancelledError,
    ProgressEntry,
    ProgressStaleError,
)

log = logging.getLogger(__name__)
MAX_PENDING_WRITES = 64


@dataclass(frozen=True, slots=True)
class _Lookup:
    kind: str
    token: int
    folder: Path | None
    files: tuple[Path, ...]
    stop: threading.Event
    last_folder: bool = False


@dataclass(frozen=True, slots=True)
class _Write:
    entry: ProgressEntry | None = None
    position: float = 0.0
    duration: float = 0.0
    completed: bool = False
    folder: str = ""


class LocalProgressOwner(QObject):
    """GUI submits immutable values; one worker owns every stat/hash/SQL call.

    Lookups replace only their own kind. Accepted writes are never cancelled
    by a lookup or shutdown; coalescing replaces a file's older pending
    checkpoint, not another file's bookmark. The owner must stay alive until
    drained, as with the application's other asynchronous shutdown owners.
    """

    resolved = Signal(str, int, object)
    lastFolder = Signal(int, str)
    saved = Signal(str)
    failed = Signal(str, int, str)
    stopped = Signal()
    _reply = Signal(object, object)
    _error = Signal(str, int, str, object)
    _written = Signal(str)
    _exited = Signal()

    def __init__(self, repository: LocalProgressRepository | None = None,
                 parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._repository = repository or LocalProgressRepository()
        self._guard = threading.Condition()
        self._lookups: OrderedDict[str, _Lookup] = OrderedDict()
        self._writes: OrderedDict[str, _Write] = OrderedDict()
        self._latest: dict[str, _Lookup] = {}
        self._active: _Lookup | None = None
        self._thread: threading.Thread | None = None
        self._sealed = False
        self._closing = False
        self._exit_received = False
        self._failures = 0
        queued = Qt.ConnectionType.QueuedConnection
        self._reply.connect(self._on_reply, queued)
        self._error.connect(self._on_error, queued)
        self._written.connect(self.saved, queued)
        self._exited.connect(self._on_exit, queued)

    @property
    def finished(self) -> bool:
        with self._guard:
            return self._thread is None or not self._thread.is_alive()

    @property
    def drained(self) -> bool:
        with self._guard:
            return (self._closing and self._exit_received and not self._writes
                    and (self._thread is None or not self._thread.is_alive()))

    @property
    def failures(self) -> int:
        with self._guard:
            return self._failures

    def resolve(self, kind: str, token: int, folder: Path | None,
                files: Sequence[Path]) -> bool:
        if kind not in {"folder", "file"}:
            raise ValueError("Unknown local progress lookup kind")
        return self._submit(_Lookup(kind, token, folder, tuple(files), threading.Event()))

    def last_folder(self, token: int = 0) -> bool:
        # The optional initial read shares the folder slot, never a third queue.
        return self._submit(_Lookup("folder", token, None, (), threading.Event(), True))

    def _submit(self, lookup: _Lookup) -> bool:
        with self._guard:
            if self._sealed:
                return False
            old = self._lookups.pop(lookup.kind, None)
            if old is not None:
                old.stop.set()
            if self._active is not None and self._active.kind == lookup.kind:
                self._active.stop.set()
            self._lookups[lookup.kind] = lookup
            self._latest[lookup.kind] = lookup
            self._start_locked()
            self._guard.notify()
            return True

    def cancel(self, kind: str | None = None) -> None:
        with self._guard:
            kinds = (kind,) if kind is not None else ("folder", "file")
            for item in kinds:
                pending = self._lookups.pop(item, None)
                if pending is not None:
                    pending.stop.set()
                self._latest.pop(item, None)
                if self._active is not None and self._active.kind == item:
                    self._active.stop.set()

    def save(self, entry: ProgressEntry, position: float, duration: float,
             completed: bool = False) -> bool:
        if not isinstance(entry, ProgressEntry) or not entry.identity.fingerprint:
            return False
        return self._enqueue("file:" + entry.file_id,
                             _Write(entry, position, duration, completed))

    def remember_folder(self, folder: str) -> bool:
        # Do not resolve or stat here: this method belongs to the GUI thread.
        return self._enqueue("folder", _Write(folder=folder))

    def _enqueue(self, key: str, write: _Write) -> bool:
        with self._guard:
            if self._sealed:
                return False
            if key not in self._writes and len(self._writes) >= MAX_PENDING_WRITES:
                self._failures += 1
                self._error.emit("save", 0, "queue_full", None)
                return False
            self._writes[key] = write
            self._writes.move_to_end(key)
            self._start_locked()
            self._guard.notify()
            return True

    def _start_locked(self) -> None:
        if self._thread is None:
            self._thread = threading.Thread(target=self._run,
                                            name="mda-local-progress", daemon=True)
            self._thread.start()

    def seal_shutdown(self) -> None:
        with self._guard:
            self._sealed = True
        self.cancel()

    def begin_shutdown(self) -> None:
        self.seal_shutdown()
        with self._guard:
            if self._closing:
                return
            self._closing = True
            if self._thread is None:
                self._exit_received = True
            self._guard.notify()
        if self._thread is None:
            self.stopped.emit()

    def _run(self) -> None:
        try:
            while True:
                with self._guard:
                    while not self._writes and not self._lookups and not self._closing:
                        self._guard.wait()
                    if self._writes:
                        _, write = self._writes.popitem(last=False)
                        lookup = None
                    elif self._lookups and not self._closing:
                        _, lookup = self._lookups.popitem(last=False)
                        self._active = lookup
                        write = None
                    else:
                        break
                if write is not None:
                    self._write(write)
                elif lookup is not None:
                    self._lookup(lookup)
                    with self._guard:
                        if self._active is lookup:
                            self._active = None
        except Exception as error:
            # A broken worker cannot report successful persistence or silently
            # strand accepted writes; surface an explicit terminal failure.
            self._report("worker", 0, error)
            with self._guard:
                self._sealed = True
                self._lookups.clear()
                self._writes.clear()
        finally:
            self._exited.emit()

    def _write(self, write: _Write) -> None:
        started = time.monotonic()
        for attempt in range(3):
            try:
                if write.entry is not None:
                    self._repository.save(write.entry, write.position, write.duration, write.completed)
                else:
                    self._repository.remember_folder(write.folder)
                self._written.emit(write.entry.file_id if write.entry is not None else "folder")
                log.debug("local_progress write=%s completed=%s elapsed_ms=%.1f",
                          "file" if write.entry is not None else "folder", write.completed,
                          (time.monotonic() - started) * 1000)
                return
            except sqlite3.OperationalError as error:
                if attempt < 2 and getattr(error, "sqlite_errorcode", None) in {
                    sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED,
                }:
                    # This wait is in the disk worker. A newer checkpoint for
                    # the same file remains queued and is still drained next.
                    threading.Event().wait(0.05 * (attempt + 1))
                    continue
                self._report("save", 0, error)
                return
            except Exception as error:
                self._report("save", 0, error)
                return

    def _lookup(self, lookup: _Lookup) -> None:
        started = time.monotonic()
        try:
            if lookup.stop.is_set():
                return
            result = (self._repository.last_folder() if lookup.last_folder else
                      self._repository.resolve(lookup.folder, lookup.files, lookup.stop.is_set))
            if not lookup.stop.is_set():
                log.debug("local_progress lookup=%s token=%s files=%s elapsed_ms=%.1f",
                          lookup.kind, lookup.token, len(lookup.files),
                          (time.monotonic() - started) * 1000)
                self._reply.emit(lookup, result)
        except ProgressCancelledError:
            pass
        except Exception as error:
            if not lookup.stop.is_set():
                self._report(lookup.kind, lookup.token, error, lookup)

    def _report(self, kind: str, token: int, error: Exception,
                lookup: _Lookup | None = None) -> None:
        if isinstance(error, ProgressStaleError):
            code = "source_changed"
        elif isinstance(error, OSError):
            code = "file_unavailable"
        elif isinstance(error, sqlite3.Error):
            code = "database_error"
        elif isinstance(error, ValueError):
            code = "invalid_data"
        else:
            code = "worker_error"
        with self._guard:
            self._failures += 1
        # Neither source paths nor exception text enter diagnostics.
        log.warning("local_progress operation=%s outcome=%s sqlite=%s", kind, code,
                    getattr(error, "sqlite_errorname", "-"))
        self._error.emit(kind, token, code, lookup)

    @Slot(object, object)
    def _on_reply(self, lookup: _Lookup, result: object) -> None:
        with self._guard:
            valid = (not self._sealed and not lookup.stop.is_set()
                     and self._latest.get(lookup.kind) is lookup)
        if not valid:
            return
        if lookup.last_folder:
            self.lastFolder.emit(lookup.token, str(result))
        else:
            self.resolved.emit(lookup.kind, lookup.token, result)

    @Slot(str, int, str, object)
    def _on_error(self, kind: str, token: int, code: str, lookup: _Lookup | None) -> None:
        with self._guard:
            valid = lookup is None or (
                not self._sealed and not lookup.stop.is_set()
                and self._latest.get(kind) is lookup)
        if valid:
            self.failed.emit(kind, token, code)

    @Slot()
    def _on_exit(self) -> None:
        with self._guard:
            self._exit_received = True
        self.stopped.emit()
