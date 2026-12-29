"""Serial queue I/O with reserved terminal capacity and revision acknowledgements.

LatestJob intentionally replaces pending intentions. Queue outcomes cannot be
replaced: each accepted attempt reserves a lease, one coalesced state token and
one ordered terminal token. A retry gets another lease, behind the old terminal.
Only JSON strings cross this owner's worker boundary.
"""

from __future__ import annotations

import json
import logging
import threading
from collections import deque
from dataclasses import dataclass

from PySide6.QtCore import QObject, Signal

from mediadl.config.settings import AppSettings
from mediadl.core.models import DownloadTask, TaskStatus
from mediadl.database.settings_repository import QueueStateRepository
from mediadl.queue.task import task_from_state
from mediadl.services import cleanup

log = logging.getLogger(__name__)
MAX_QUEUE_LEASES = 1024
QUEUE_BACKPRESSURE = (
    "Очередь сохранения занята. Новые ссылки не добавлены; "
    "повторите добавление после завершения текущих задач."
)


@dataclass(frozen=True, slots=True)
class _Write:
    lease: int
    task_id: str
    revision: int
    kind: str
    payload: str
    cleanup_files: bool = False
    keep_partial: bool = False


@dataclass(slots=True)
class _Lease:
    task_id: str
    revision: int = 0
    state: _Write | None = None
    state_queued: bool = False
    terminal: _Write | None = None


class QueuePersistence(QObject):
    """One bounded, serial I/O owner; never waits for SQL on its caller."""

    acknowledged = Signal()
    restoreReady = Signal(int, str, bool)
    stopped = Signal()

    def __init__(self, state: QueueStateRepository, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._state = state
        self._condition = threading.Condition()
        self._leases: dict[int, _Lease] = {}
        self._failed: dict[int, _Write] = {}
        self._results: dict[tuple[int, str], tuple[int, int, str, str, int, bool]] = {}
        self._notification_queued = False
        self._queue: deque[tuple[str, int, str]] = deque()
        self._serial = 0
        self._closing = False
        self._finished = False
        self._restore_queued = False
        self._sweep_queued = False
        self._thread = threading.Thread(target=self._run, name="queue-persistence", daemon=True)
        self._thread.start()

    @property
    def drained(self) -> bool:
        return self._closing and self._finished and not self._thread.is_alive()

    def reserve_many(self, count: int) -> list[int] | None:
        """Reserve before accepting cards, including their future terminal writes."""
        with self._condition:
            if self._closing or len(self._leases) + count > MAX_QUEUE_LEASES:
                return None
            result = []
            for _ in range(count):
                self._serial += 1
                self._leases[self._serial] = _Lease("")
                result.append(self._serial)
            return result

    def bind(self, lease: int, task_id: str) -> None:
        with self._condition:
            self._leases[lease].task_id = task_id

    def release_unused(self, lease: int) -> None:
        with self._condition:
            self._leases.pop(lease, None)

    def save(self, lease: int, payload: str) -> int:
        with self._condition:
            entry = self._leases[lease]
            if self._closing or entry.terminal is not None:
                raise RuntimeError("Queue persistence is closed for this attempt")
            entry.revision += 1
            entry.state = _Write(lease, entry.task_id, entry.revision, "save", payload)
            if not entry.state_queued:
                entry.state_queued = True
                self._queue.append(("save", lease, ""))
            self._condition.notify()
            return entry.revision

    def invalidate(self, lease: int) -> None:
        with self._condition:
            entry = self._leases.get(lease)
            if entry is not None:
                entry.revision += 1
                entry.state = None

    def finish(
        self, lease: int, history_task: str = "", *, cleanup_files: bool = False,
        keep_partial: bool = False,
    ) -> None:
        with self._condition:
            entry = self._leases[lease]
            if entry.terminal is not None:
                return
            entry.revision += 1
            entry.state = None
            entry.terminal = _Write(
                lease, entry.task_id, entry.revision, "terminal", history_task,
                cleanup_files, keep_partial,
            )
            self._queue.append(("terminal", lease, ""))
            self._condition.notify()

    def restore(self, token: int, settings_snapshot: str) -> bool:
        with self._condition:
            if self._closing or self._restore_queued:
                return False
            self._restore_queued = True
            self._queue.append(("restore", token, settings_snapshot))
            self._condition.notify()
            return True

    def sweep(self, protected: tuple[str, ...]) -> None:
        with self._condition:
            if self._closing or self._sweep_queued:
                return
            self._sweep_queued = True
            self._queue.append(("sweep", 0, json.dumps(protected)))
            self._condition.notify()

    def begin_shutdown(self) -> None:
        """Reject new work and finish every accepted write, without joining."""
        with self._condition:
            self._closing = True
            self._condition.notify()

    def take_acknowledgements(self) -> list[tuple[int, int, str, str, int, bool]]:
        """One Qt wakeup carries bounded results, never one event per write."""
        with self._condition:
            results = list(self._results.values())
            self._results.clear()
            self._notification_queued = False
            for lease, _revision, _task_id, kind, _record_id, success in results:
                if kind == "terminal" and success:
                    self._leases.pop(lease, None)
            return results

    def _run(self) -> None:
        try:
            while True:
                with self._condition:
                    self._condition.wait_for(lambda: self._queue or self._closing)
                    if not self._queue:
                        break
                    kind, lease, payload = self._queue.popleft()
                    entry = self._leases.get(lease)
                    write = None
                    if kind == "save" and entry is not None:
                        write, entry.state = entry.state, None
                        entry.state_queued = False
                    elif kind == "terminal" and entry is not None:
                        write = entry.terminal
                if kind == "restore":
                    self._read_restore(lease, payload)
                elif kind == "sweep":
                    try:
                        keep = set(json.loads(payload)) | set(self._state.pending_ids())
                        cleanup.sweep_task_leftovers(keep)
                    except Exception:
                        log.exception("Не удалось убрать остатки очереди")
                    finally:
                        with self._condition:
                            self._sweep_queued = False
                elif write is not None:
                    # An old failed terminal must commit before this task's
                    # retry can overwrite queue_state or start downloading.
                    blocked = any(
                        previous.task_id == write.task_id and not self._execute(previous)
                        for previous in list(self._failed.values())
                        if previous.lease < write.lease
                    )
                    self._execute(write, blocked=blocked)
            # A transient terminal failure gets one final ordered retry at
            # shutdown. Persistent failure is explicit, never an ACK of success.
            for write in list(self._failed.values()):
                blocked = any(
                    previous.task_id == write.task_id and previous.lease < write.lease
                    for previous in self._failed.values()
                )
                self._execute(write, blocked=blocked)
            self._finished = True
        except Exception:
            # A crashed dispatcher is not a physical drain of accepted work.
            # Application's deadline must report failure instead of closing DB.
            log.exception("Worker сохранения очереди завершился до обработки всех записей")
        finally:
            self.stopped.emit()

    def _read_restore(self, token: int, settings_snapshot: str) -> None:
        try:
            settings = AppSettings.model_validate_json(settings_snapshot)
            rows = self._state.load_pending(limit=MAX_QUEUE_LEASES + 1)
            snapshots = []
            for row in rows:
                task = task_from_state(row, settings)
                if task is not None:
                    task.status = TaskStatus.PAUSED
                    snapshots.append(task.model_dump_json())
            self.restoreReady.emit(token, json.dumps(snapshots, ensure_ascii=False), True)
        except Exception:
            log.exception("Не удалось прочитать сохранённую очередь")
            self.restoreReady.emit(token, "[]", False)
        finally:
            with self._condition:
                self._restore_queued = False

    def _execute(self, write: _Write, *, blocked: bool = False) -> bool:
        record_id = 0
        success = False
        try:
            if blocked:
                raise RuntimeError("Previous terminal write has not committed")
            if write.kind == "save":
                self._state.save_task(**json.loads(write.payload))
            else:
                row = None
                if write.payload:
                    task = DownloadTask.model_validate_json(write.payload)
                    row = task.to_history_row()  # Includes stat, on this worker only.
                    if task.error:
                        row["error"] = task.error
                record_id = self._state.finish_task(write.task_id, row)
            success = True
        except Exception:
            log.exception("Не удалось записать состояние задачи %s", write.task_id)
        if write.kind == "terminal":
            if success:
                self._failed.pop(write.lease, None)
            else:
                self._failed[write.lease] = write
            # No worker can still own these files. On retry this command is
            # ahead of the new state ACK, so it cannot delete the new attempt.
            if write.cleanup_files:
                try:
                    cleanup.cleanup_task(write.task_id, keep_partial=write.keep_partial)
                except Exception:
                    log.exception("Не удалось убрать каталог задачи %s", write.task_id)
        with self._condition:
            self._results[write.lease, write.kind] = (
                write.lease, write.revision, write.task_id, write.kind, record_id, success,
            )
            notify = not self._notification_queued
            self._notification_queued = True
        if notify:
            self.acknowledged.emit()
        return success
