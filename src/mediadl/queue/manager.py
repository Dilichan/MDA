"""Менеджер очереди загрузок (разделы 17–18 ТЗ).

Отвечает за:

* ограничение числа одновременных задач;
* запуск воркеров в пуле потоков;
* защиту от дубликатов и повторных нажатий;
* паузу, отмену, повтор;
* запись истории и сохранение очереди между запусками.
"""

from __future__ import annotations

import json
import logging
import threading
import weakref
from collections import OrderedDict
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

from PySide6.QtCore import QObject, QThreadPool, QTimer, Signal, Slot

from mediadl.config.defaults import MAX_CONCURRENT_DOWNLOADS
from mediadl.config.settings import AppSettings
from mediadl.core.models import DownloadTask, MediaInfo, TaskStage, TaskStatus
from mediadl.database.settings_repository import QueueStateRepository
from mediadl.downloader.download_worker import DownloadWorker
from mediadl.downloader.exceptions import classify
from mediadl.queue.deduplication import Deduplicator, DuplicateMatch
from mediadl.queue.persistence import QUEUE_BACKPRESSURE, QueuePersistence
from mediadl.queue.task import build_options, create_task, task_to_state
from mediadl.utils.logging import safe_url_for_log
from mediadl.utils.url_parser import EMPTY_URL

if TYPE_CHECKING:
    from mediadl.app.bootstrap import BootstrapResult
    from mediadl.services.cookies import CookieService

log = logging.getLogger(__name__)

# Сеть после системного пробуждения может появиться значительно позже Qt.
# Повторяем только сетевой отказ задач, которые уже работали до сна.
_WAKE_RETRY_DELAYS_MS = (2000, 4000, 8000, 16000, 32000)
_WAKE_RETRY_CODES = frozenset(("network_error", "timeout"))
_TASK_TRANSITIONS = {
    TaskStatus.QUEUED: frozenset((TaskStatus.RUNNING, TaskStatus.PAUSED, TaskStatus.COMPLETED,
                                 TaskStatus.FAILED, TaskStatus.CANCELLED)),
    TaskStatus.RUNNING: frozenset((TaskStatus.QUEUED, TaskStatus.PAUSED, TaskStatus.COMPLETED,
                                  TaskStatus.FAILED, TaskStatus.CANCELLED)),
    TaskStatus.PAUSED: frozenset((TaskStatus.QUEUED, TaskStatus.COMPLETED,
                                 TaskStatus.FAILED, TaskStatus.CANCELLED)),
}


class _WorkerEvents(QObject):
    """Deliver queued events only while this exact execution owns its slot."""

    def __init__(self, manager: QueueManager, worker: DownloadWorker) -> None:
        super().__init__(manager)
        # Qt owns this receiver. Strong back-edges to its parent create a
        # Python/Qt lifetime cycle; _workers alone owns live executions.
        self._manager = weakref.ref(manager)
        self._worker = weakref.ref(worker)

    def _deliver(self, event: str, task_id: str, *args: Any, terminal: bool = False) -> None:
        manager = self._manager()
        worker = self._worker()
        if manager is None or worker is None:
            return
        with manager._lock:
            if manager._workers.get(task_id) is not worker:
                return
            if terminal:
                # Workers send terminal only after releasing files/processes.
                # Removing a card never reaches this ownership boundary.
                manager._workers.pop(task_id)
        try:
            if terminal and manager.task(task_id) is None:
                # The card was removed while this execution still owned files.
                # Failure/keep-partial policy must not strand its directory.
                manager._removed_worker_done(task_id)
            if not manager._shutting_down or terminal:
                getattr(manager, "_on_" + event)(task_id, *args)
        finally:
            if terminal:
                self.deleteLater()
                manager._pump()
                manager._check_shutdown()

    @Slot(str)
    def started(self, task_id: str) -> None:
        self._deliver("started", task_id)

    @Slot(str, dict)
    def progress(self, task_id: str, payload: dict) -> None:
        self._deliver("progress", task_id, payload)

    @Slot(str, str)
    def stage(self, task_id: str, stage: str) -> None:
        self._deliver("stage", task_id, stage)

    @Slot(str, object)
    def info(self, task_id: str, info: object) -> None:
        self._deliver("info", task_id, info)

    @Slot(str, str, list)
    def finished(self, task_id: str, path: str, extras: list) -> None:
        self._deliver("finished", task_id, path, extras, terminal=True)

    @Slot(str, dict)
    def failed(self, task_id: str, error: dict) -> None:
        self._deliver("failed", task_id, error, terminal=True)

    @Slot(str)
    def cancelled(self, task_id: str) -> None:
        self._deliver("cancelled", task_id, terminal=True)

    @Slot(str)
    def suspended(self, task_id: str) -> None:
        self._deliver("suspended", task_id, terminal=True)

    @Slot(str, str)
    def warning(self, task_id: str, message: str) -> None:
        self._deliver("warning", task_id, message)

    @Slot(str, str)
    def conflict(self, task_id: str, name: str) -> None:
        self._deliver("conflict", task_id, name)

    @Slot(str)
    def conflict_settled(self, task_id: str) -> None:
        self._deliver("conflict_settled", task_id)


class QueueManager(QObject):
    """Управление очередью задач."""

    taskAdded = Signal(str)                  # task_id
    taskUpdated = Signal(str)                # task_id
    taskRemoved = Signal(str)
    taskFinished = Signal(str)               # успешно завершена
    taskFailed = Signal(str, dict)
    # task_id существующей задачи, заголовок и слова, которыми это
    # объясняют человеку. Слова идут отсюда, а не из разметки: их
    # выбирает `DuplicateMatch`, и вариантов у него два.
    duplicateFound = Signal(str, str, str)
    queueChanged = Signal()
    warningRaised = Signal(str, str)         # task_id, текст
    conflictRaised = Signal(str, str)        # task_id, занятое имя файла
    conflictSettled = Signal(str)            # task_id: задача больше не ждёт ответа
    pausedChanged = Signal()
    historyPersisted = Signal()
    restoreFinished = Signal(int)
    drainedChanged = Signal()

    def __init__(
        self,
        settings: AppSettings,
        cookies: CookieService,
        boot: BootstrapResult,
        parent: QObject | None = None,
    ) -> None:
        super().__init__(parent)
        self._settings = settings
        self._cookies = cookies
        self._boot = boot

        self._tasks: OrderedDict[str, DownloadTask] = OrderedDict()
        self._workers: dict[str, DownloadWorker] = {}
        self._lock = threading.RLock()
        self._dedup = Deduplicator()
        self._paused = False
        # Задачи, которые человек сам продолжил, пока вся очередь на паузе:
        # «Продолжить» на карточке — просьба именно о ней.
        self._chosen: set[str] = set()
        self._shutting_down = False
        self._pumping = False
        self._sleeping = False
        # Запущенные до сна задачи продолжаются после пробуждения даже если
        # общая пауза запрещает запуск новых задач.
        self._resume_after_sleep: set[str] = set()
        self._cancel_requested: set[str] = set()
        self._wake_retry_counts: dict[str, int] = {}
        self._wake_retry_waiting: dict[str, object] = {}
        # Отказы SQLite: задачи, о несохранённости которых человек уже знает,
        # и строки законченных задач, которые не удалось убрать с диска.
        self._unsaved: set[str] = set()
        self._stale_rows: set[str] = set()

        self._state = QueueStateRepository()
        self._persistence = QueuePersistence(self._state, self)
        self._persistence.acknowledged.connect(self._on_persistence_ready)
        self._persistence.restoreReady.connect(self._on_restore_ready)
        self._persistence.stopped.connect(self._check_shutdown)
        self._attempts: dict[str, int] = {}
        self._save_revisions: dict[str, tuple[int, int]] = {}
        self._terminal_leases: dict[str, int] = {}
        self._saved: set[str] = set()
        self._restore_token = 0
        self._restoring = False
        self._restore_pause = False
        self._restore_count = 0
        self._restore_rows: list[str] = []
        self._restore_ignored: set[str] = set()
        self._restore_index = 0
        self._drain_notified = False
        self._shutdown_started = False
        self._drain_timer = QTimer(self)
        self._drain_timer.setInterval(10)
        self._drain_timer.timeout.connect(self._check_shutdown)

        self._pool = QThreadPool(self)
        self._pool.setMaxThreadCount(MAX_CONCURRENT_DOWNLOADS)
        # Пул не должен «съедать» задачи после закрытия окна.
        self._pool.setExpiryTimeout(30_000)

        log.info("Очередь готова, одновременных задач: %s", MAX_CONCURRENT_DOWNLOADS)

    def _transition(self, task: DownloadTask, status: TaskStatus, *, retry: bool = False) -> bool:
        """Visible states belong to this GUI owner, not to a worker snapshot.

        QUEUED/PAUSED may still own a stopping execution. Only _workers
        determines physical admission; terminal states are absorbing until
        an explicit retry, and duplicate outcomes have no side effects.
        """
        if task.status == status and not status.is_final:
            return True
        allowed = (
            status == TaskStatus.QUEUED and retry
            if task.status.is_final else status in _TASK_TRANSITIONS[task.status]
        )
        if not allowed:
            log.debug("Переход задачи %s отклонён: %s → %s", task.id, task.status, status)
            return False
        task.status = status
        return True

    # ------------------------------------------------------------ свойства

    @property
    def tasks(self) -> list[DownloadTask]:
        with self._lock:
            return list(self._tasks.values())

    def task(self, task_id: str) -> DownloadTask | None:
        with self._lock:
            return self._tasks.get(task_id)

    @property
    def paused(self) -> bool:
        return self._paused

    @property
    def busy_task_ids(self) -> list[str]:
        """Задачи, чьи временные файлы сейчас нужны.

        По этим именам названы каталоги в ``temp``: очистка кеша обязана
        их обойти, иначе она сносит данные из-под работающего yt-dlp.
        Приостановленные тоже входят: у них лежат части для возобновления.
        """
        with self._lock:
            return list(dict.fromkeys([
                task_id for task_id, task in self._tasks.items()
                if not task.status.is_final
            ] + list(self._workers)))

    @property
    def active_count(self) -> int:
        with self._lock:
            return sum(
                1 for t in self._tasks.values()
                if t.status in (TaskStatus.RUNNING, TaskStatus.QUEUED)
            )

    @property
    def running_count(self) -> int:
        with self._lock:
            return sum(1 for t in self._tasks.values() if t.status == TaskStatus.RUNNING)

    # ------------------------------------------------------------ добавление

    def check_duplicate(self, url: str, overrides: dict[str, Any] | None = None) -> DuplicateMatch | None:
        return self._dedup.find_duplicate(url, build_options(self._settings, overrides))

    def add(
        self,
        url: str,
        *,
        media_info: MediaInfo | None = None,
        overrides: dict[str, Any] | None = None,
        quality_label: str = "",
        allow_duplicate: bool = False,
        _lease: int | None = None,
    ) -> tuple[str, str]:
        """Добавить задачу. Возвращает ``(task_id, сообщение_об_ошибке)``."""
        if self._shutting_down:
            if _lease is not None:
                self._persistence.release_unused(_lease)
            return "", ""
        url = (url or "").strip()
        if not url:
            if _lease is not None:
                self._persistence.release_unused(_lease)
            return "", EMPTY_URL

        # Опции собираются один раз: и для проверки на повтор, и для задачи.
        # На плейлисте в двести записей вторая сборка — это ещё двести
        # обращений к системной папке «Загрузки» в потоке интерфейса.
        options = build_options(self._settings, overrides)
        if not allow_duplicate:
            duplicate = self._dedup.find_duplicate(url, options)
            if duplicate is not None and duplicate.same_options:
                if _lease is not None:
                    self._persistence.release_unused(_lease)
                if self._dedup.is_rapid_repeat(url):
                    # Двойное нажатие: задача уже стоит, окно «уже в очереди»
                    # ни к чему. Молчим только тогда — повтор удалённой задачи
                    # или с другими параметрами проходит как обычно.
                    log.debug("Повторное нажатие проигнорировано: %s", safe_url_for_log(url))
                    return "", ""
                log.info("Ссылка уже в очереди: %s", duplicate.task_id)
                self.duplicateFound.emit(
                    duplicate.task_id, duplicate.title, duplicate.message
                )
                return "", duplicate.message

        task = create_task(
            url,
            self._settings,
            media_info=media_info,
            quality_label=quality_label,
            options=options,
        )

        if _lease is None:
            leases = self._persistence.reserve_many(1)
            if leases is None:
                return "", QUEUE_BACKPRESSURE
            _lease = leases[0]
        self._persistence.bind(_lease, task.id)
        self._attempts[task.id] = _lease
        self._restore_pause = False

        with self._lock:
            self._tasks[task.id] = task
            self._dedup.register(task)
            self._dedup.note_submit(url)
            position = len(self._tasks)

        self._persist(task, position)
        self.taskAdded.emit(task.id)
        self.queueChanged.emit()
        log.info("Задача добавлена: %s (%s)", task.id, task.platform)

        self._pump()
        return task.id, ""

    def add_many(
        self,
        urls: list[str],
        *,
        overrides: dict[str, Any] | None = None,
        quality_label: str = "",
    ) -> tuple[int, int]:
        """Пакетное добавление. Возвращает ``(добавлено, пропущено)``."""
        if self._shutting_down:
            return 0, 0
        # Reserve the whole input before any externally reentrant signal.
        # Backpressure cannot turn an unaccepted URL into a "duplicate" or
        # partially consume a playlist the controller may then clear.
        leases = self._persistence.reserve_many(len(urls))
        if leases is None:
            self.warningRaised.emit("", QUEUE_BACKPRESSURE)
            return 0, 0
        added = skipped = 0
        for url, lease in zip(urls, leases, strict=True):
            task_id, error = self.add(
                url, overrides=overrides, quality_label=quality_label, allow_duplicate=False,
                _lease=lease,
            )
            if task_id:
                added += 1
            else:
                skipped += 1
            if error:
                log.debug("Пропущено «%s»: %s", safe_url_for_log(url), error)
        return added, skipped

    # ------------------------------------------------------------ запуск

    def _pump(self) -> None:
        """Запустить столько задач, сколько позволяет ограничение.

        На общей паузе идут только те, что человек продолжил сам.
        """
        if self._shutting_down or self._sleeping or self._pumping:
            return
        # Admission is serialized even when a UI subscriber issues another
        # command synchronously from taskUpdated. Physical attempts, including
        # removed/stopping ones, own capacity until their terminal event.
        self._pumping = True
        try:
            while not self._shutting_down and not self._sleeping:
                with self._lock:
                    if len(self._workers) >= MAX_CONCURRENT_DOWNLOADS:
                        return
                    task = next((
                        task for task in self._tasks.values()
                        if task.status == TaskStatus.QUEUED
                        and task.id not in self._workers
                        and task.id not in self._wake_retry_waiting
                        and (not self._paused or task.id in self._chosen)
                    ), None)
                    # Durability gates admission; it must not reorder the
                    # user's FIFO merely because a later row ACK arrived first.
                    if task is None or task.id not in self._saved:
                        return
                    self._transition(task, TaskStatus.RUNNING)
                    task.started_at = datetime.now()
                    self._chosen.discard(task.id)
                self._start_worker(task)
        finally:
            self._pumping = False

    def _start_worker(self, task: DownloadTask) -> None:
        if (self._shutting_down or self._tasks.get(task.id) is not task
                or task.status != TaskStatus.RUNNING):
            return
        try:
            worker = DownloadWorker(
                task,
                self._settings,
                self._cookies,
                self._boot.ffmpeg_path,
                self._boot.ffprobe_path,
            )
        except Exception as exc:
            self._on_failed(task.id, classify(exc).to_dict())
            return

        events = _WorkerEvents(self, worker)
        worker.signals.started.connect(events.started)
        worker.signals.progress.connect(events.progress)
        worker.signals.stageChanged.connect(events.stage)
        worker.signals.infoReady.connect(events.info)
        worker.signals.finished.connect(events.finished)
        worker.signals.failed.connect(events.failed)
        worker.signals.cancelled.connect(events.cancelled)
        worker.signals.suspended.connect(events.suspended)
        worker.signals.warning.connect(events.warning)
        worker.signals.conflict.connect(events.conflict)
        worker.signals.conflictSettled.connect(events.conflict_settled)

        with self._lock:
            self._workers[task.id] = worker

        try:
            self._pool.start(worker)
        except Exception as exc:
            # Qt did not accept the runnable. No execution owns files yet.
            self._workers.pop(task.id, None)
            events.deleteLater()
            self._on_failed(task.id, classify(exc).to_dict())
            return
        self.taskUpdated.emit(task.id)

    # ------------------------------------------------------------ обработчики воркера

    @Slot(str)
    def _on_started(self, task_id: str) -> None:
        task = self.task(task_id)
        if (
            task is not None and task_id not in self._resume_after_sleep
            and task_id not in self._cancel_requested
            and self._transition(task, TaskStatus.RUNNING)
        ):
            self.taskUpdated.emit(task_id)

    @Slot(str, dict)
    def _on_progress(self, task_id: str, payload: dict[str, Any]) -> None:
        task = self.task(task_id)
        if (task is None or task.status != TaskStatus.RUNNING
                or task_id in self._resume_after_sleep or task_id in self._cancel_requested):
            return

        percent = float(payload.get("percent", 0.0))
        task.progress = percent if percent >= 0 else task.progress
        if "downloadedBytes" in payload:
            task.downloaded_bytes = int(payload.get("downloadedBytes") or 0)
        if payload.get("totalBytes"):
            task.total_bytes = int(payload["totalBytes"])
        task.speed = float(payload.get("speed") or 0) or None
        task.eta = float(payload.get("eta") or 0) or None

        self.taskUpdated.emit(task_id)

    @Slot(str, str)
    def _on_stage(self, task_id: str, stage: str) -> None:
        task = self.task(task_id)
        if (task is None or task.status != TaskStatus.RUNNING
                or task_id in self._resume_after_sleep or task_id in self._cancel_requested):
            return
        try:
            task.stage = TaskStage(stage)
        except ValueError:
            return
        self.taskUpdated.emit(task_id)

    @Slot(str, object)
    def _on_info(self, task_id: str, info: object) -> None:
        task = self.task(task_id)
        if (task is None or not isinstance(info, MediaInfo) or task.status != TaskStatus.RUNNING
                or task_id in self._resume_after_sleep or task_id in self._cancel_requested):
            return
        task.media_info = info
        self._dedup.update_title(task_id, info.title)
        self.taskUpdated.emit(task_id)

    @Slot(str, str, list)
    def _on_finished(self, task_id: str, output_path: str, extras: list[str]) -> None:
        task = self.task(task_id)
        # Уже законченную второй раз не записываем: при выходе очередь берёт
        # итог у воркера сама, и запоздавший сигнал удвоил бы историю.
        if task is None or not self._transition(task, TaskStatus.COMPLETED):
            return
        task.stage = TaskStage.DONE
        task.progress = 100.0
        task.speed = None
        task.eta = None
        task.output_path = output_path
        task.extra_paths = list(extras)
        task.completed_at = datetime.now()

        self._cleanup_task(task_id, history_task=task)
        self.taskUpdated.emit(task_id)
        self.taskFinished.emit(task_id)
        self.queueChanged.emit()
        log.info("Задача завершена: %s → %s", task_id, Path(output_path).name)

        self._pump()

    @Slot(str, dict)
    def _on_failed(self, task_id: str, error: dict[str, Any]) -> None:
        task = self.task(task_id)
        if task is None or task.status.is_final:
            return
        # An error can be chosen before finally while the user cancels.
        # Cancellation still owns the intent; committed output is handled
        # separately by _on_finished and is never discarded here.
        if task_id in self._cancel_requested:
            self._on_cancelled(task_id)
            return

        code = str(error.get("code") or "")
        attempts = self._wake_retry_counts.get(task_id)
        if (
            attempts is not None
            and code in _WAKE_RETRY_CODES
            and attempts < len(_WAKE_RETRY_DELAYS_MS)
        ):
            delay = _WAKE_RETRY_DELAYS_MS[attempts]
            self._wake_retry_counts[task_id] = attempts + 1
            self._resume_after_sleep.discard(task_id)
            token = object()
            self._wake_retry_waiting[task_id] = token
            self._transition(task, TaskStatus.QUEUED)
            task.stage = TaskStage.WAITING
            task.speed = None
            task.eta = None
            if self._paused:
                self._chosen.add(task_id)
            self._persist(task, list(self._tasks).index(task_id))
            log.info("Сеть после сна недоступна; повтор задачи %s через %s мс", task_id, delay)
            QTimer.singleShot(delay, lambda: self._retry_after_wake(task_id, token))
            self.taskUpdated.emit(task_id)
            self.queueChanged.emit()
            self._pump()
            return

        self._transition(task, TaskStatus.FAILED)
        task.stage = TaskStage.ERROR
        task.error = str(error.get("message") or "Неизвестная ошибка")
        task.error_details = str(error.get("details") or "")
        task.error_code = str(error.get("code") or "unknown")
        task.speed = None
        task.eta = None

        self._cleanup_task(task_id, history_task=task)
        self.taskUpdated.emit(task_id)
        self.taskFailed.emit(task_id, error)
        self.queueChanged.emit()

        self._pump()

    def _retry_after_wake(self, task_id: str, token: object) -> None:
        if self._wake_retry_waiting.get(task_id) is not token:
            return
        self._wake_retry_waiting.pop(task_id)
        self._pump()

    @Slot(str)
    def _on_cancelled(self, task_id: str) -> None:
        task = self.task(task_id)
        if task is None or not self._transition(task, TaskStatus.CANCELLED):
            return
        task.stage = TaskStage.CANCELLED
        task.speed = None
        task.eta = None

        self._cleanup_task(task_id)
        self.taskUpdated.emit(task_id)
        self.queueChanged.emit()
        self._pump()

    @Slot(str)
    def _on_suspended(self, task_id: str) -> None:
        """Сохранить частичную загрузку и освободить место для нового воркера."""
        discard = False
        cancelled = False
        with self._lock:
            task = self._tasks.get(task_id)
            cancelled = task_id in self._cancel_requested
            self._cancel_requested.discard(task_id)
            if task is None:
                discard = True
            elif cancelled:
                self._transition(task, TaskStatus.CANCELLED)
                task.stage = TaskStage.CANCELLED
                task.speed = None
                task.eta = None
            elif not task.status.is_final:
                # A user pause supersedes automatic wake/resume intent.
                if task.status != TaskStatus.PAUSED or task_id in self._resume_after_sleep:
                    self._transition(task, TaskStatus.QUEUED)
                task.speed = None
                task.eta = None
                if task_id in self._resume_after_sleep and self._paused:
                    self._chosen.add(task_id)
            self._resume_after_sleep.discard(task_id)
        if discard:
            return
        if task is None or (task.status.is_final and not cancelled):
            return
        if cancelled:
            self._cleanup_task(
                task_id, cleanup_files=True,
                keep_partial=self._settings.download.keep_partial_on_cancel,
            )
        else:
            self._persist(task, list(self._tasks).index(task_id))
        self.taskUpdated.emit(task_id)
        self.queueChanged.emit()
        self._pump()

    @Slot(str, str)
    def _on_warning(self, task_id: str, message: str) -> None:
        task = self.task(task_id)
        if task is not None and not task.status.is_final and task_id not in self._cancel_requested:
            self.warningRaised.emit(task_id, message)

    @Slot(str, str)
    def _on_conflict(self, task_id: str, file_name: str) -> None:
        """Имя файла занято, а в настройках выбрано «Спросить»."""
        task = self.task(task_id)
        if task is not None and task.status == TaskStatus.RUNNING and task_id not in self._cancel_requested:
            self.conflictRaised.emit(task_id, file_name)

    def _on_conflict_settled(self, task_id: str) -> None:
        self.conflictSettled.emit(task_id)

    def answer_conflict(self, task_id: str, policy: str) -> None:
        """Передать воркеру решение пользователя о совпавшем имени."""
        if self._shutting_down:
            return
        with self._lock:
            worker = self._workers.get(task_id)
        if worker is None:
            return
        worker.answer_conflict(policy)

    def _cleanup_task(
        self, task_id: str, *, history_task: DownloadTask | None = None,
        cleanup_files: bool = False, keep_partial: bool = False,
    ) -> None:
        with self._lock:
            self._chosen.discard(task_id)
            self._resume_after_sleep.discard(task_id)
            self._cancel_requested.discard(task_id)
            self._wake_retry_counts.pop(task_id, None)
            self._wake_retry_waiting.pop(task_id, None)
        self._dedup.unregister(task_id)
        # Предупреждение о несохранённой задаче больше не нужно после её
        # окончательного завершения/удаления. Иначе id копятся за весь сеанс
        # при долгой ошибке SQLite, даже когда очередь уже пуста.
        self._unsaved.discard(task_id)
        self._save_revisions.pop(task_id, None)
        self._saved.discard(task_id)
        lease = self._attempts.pop(task_id, None)
        if lease is not None:
            payload = ""
            if history_task is not None:
                self._terminal_leases[task_id] = lease
                raw = history_task.model_dump(
                    mode="json", exclude={"media_info": {"formats", "audio_formats"}},
                )
                if history_task.media_info is not None:
                    raw["media_info"]["width"], raw["media_info"]["height"] = (
                        history_task.media_info.source_resolution
                    )
                payload = json.dumps(raw, ensure_ascii=False)
            else:
                self._terminal_leases.pop(task_id, None)
            self._persistence.finish(
                lease, payload, cleanup_files=cleanup_files, keep_partial=keep_partial,
            )

    def _removed_worker_done(self, task_id: str) -> None:
        self._cleanup_task(task_id, cleanup_files=True)

    def _reserve_cleanup(self, task_id: str) -> bool:
        leases = self._persistence.reserve_many(1)
        if leases is None:
            self.warningRaised.emit(task_id, QUEUE_BACKPRESSURE)
            return False
        self._persistence.bind(leases[0], task_id)
        self._persistence.finish(leases[0], cleanup_files=True)
        return True

    # ------------------------------------------------------------ действия

    def cancel(self, task_id: str) -> bool:
        if self._shutting_down:
            return False
        self._restore_pause = False
        with self._lock:
            task = self._tasks.get(task_id)
            worker = self._workers.get(task_id)

        if task is None:
            return False

        if worker is not None:
            with self._lock:
                self._cancel_requested.add(task_id)
                lease = self._attempts.get(task_id)
                if lease is not None:
                    self._persistence.invalidate(lease)
                self._save_revisions.pop(task_id, None)
                self._saved.discard(task_id)
            worker.cancel()
            return True

        # Задача ещё не запущена — отменяем сразу.
        if not self._transition(task, TaskStatus.CANCELLED):
            return False
        task.stage = TaskStage.CANCELLED
        self._cleanup_task(task_id)
        self.taskUpdated.emit(task_id)
        self.queueChanged.emit()
        return True

    def retry(self, task_id: str) -> bool:
        if self._shutting_down:
            return False
        self._restore_pause = False
        with self._lock:
            task = self._tasks.get(task_id)
            if task is None or not task.status.is_final or task_id in self._workers:
                return False

            leases = self._persistence.reserve_many(1)
            if leases is None:
                self.warningRaised.emit(task_id, QUEUE_BACKPRESSURE)
                return False
            self._persistence.bind(leases[0], task_id)
            self._attempts[task_id] = leases[0]
            self._terminal_leases.pop(task_id, None)

            self._transition(task, TaskStatus.QUEUED, retry=True)
            task.stage = TaskStage.WAITING
            task.progress = 0.0
            task.downloaded_bytes = 0
            task.error = ""
            task.error_details = ""
            task.error_code = ""
            task.retry_count += 1
            if self._paused:
                # «Повторить» — просьба именно об этой задаче, как и
                # «Продолжить»: общая пауза её не держит.
                self._chosen.add(task_id)
            self._dedup.register(task)
            position = list(self._tasks).index(task_id)
            # Повтор должен пережить аварийное закрытие даже если процесс
            # завершится сразу после запуска воркера. Поэтому сначала
            # фиксируем QUEUED в БД и только затем отдаём задачу пулу.
            self._persist(task, position)

        self.taskUpdated.emit(task_id)
        self.queueChanged.emit()
        self._pump()
        return True

    def remove(self, task_id: str) -> bool:
        if self._shutting_down:
            return False
        with self._lock:
            running = task_id in self._workers
            task = self._tasks.get(task_id)
        if task is None:
            return False
        if running:
            self.cancel(task_id)
        elif task_id in self._attempts:
            self._cleanup_task(task_id, cleanup_files=True)
        elif not self._reserve_cleanup(task_id):
            return False
        with self._lock:
            removed = self._tasks.pop(task_id, None)
        if removed is None:
            return False
        if running:
            # Preserve the lease and physical slot until this execution's
            # terminal event; only then may persistence touch its directory.
            self._dedup.unregister(task_id)
        if self._restoring:
            self._restore_ignored.add(task_id)
        self._terminal_leases.pop(task_id, None)
        self._restore_pause = False
        self.taskRemoved.emit(task_id)
        self.queueChanged.emit()
        # Место освободилось сейчас: отмена воркера придёт позже и о задаче,
        # которой в списке уже нет, — её обработчик очередь не запустит.
        self._pump()
        return True

    def clear_finished(self) -> int:
        if self._shutting_down:
            return 0
        with self._lock:
            finished = [tid for tid, t in self._tasks.items() if t.status.is_final]
        removed: list[str] = []
        for task_id in finished:
            if not self._reserve_cleanup(task_id):
                break
            self._tasks.pop(task_id, None)
            if self._restoring:
                self._restore_ignored.add(task_id)
            self._terminal_leases.pop(task_id, None)
            removed.append(task_id)
        # Retire all accepted cards before a subscriber can retry another
        # card synchronously from the first removal notification.
        for task_id in removed:
            self.taskRemoved.emit(task_id)
        if removed:
            self.queueChanged.emit()
        return len(removed)

    def pause_all(self) -> None:
        """Остановить выдачу новых задач. Текущие продолжают работу."""
        if self._shutting_down or self._paused:
            return
        self._restore_pause = False
        self._paused = True
        with self._lock:
            self._chosen.clear()
            for task in self._tasks.values():
                if task.status == TaskStatus.QUEUED:
                    self._transition(task, TaskStatus.PAUSED)
                    self._persist(task, list(self._tasks).index(task.id))
        self.pausedChanged.emit()
        self.queueChanged.emit()
        log.info("Очередь приостановлена")

    def system_suspend(self) -> None:
        """Остановить сетевые воркеры, сохранив части для докачки."""
        if self._shutting_down or self._sleeping:
            return
        self._sleeping = True
        with self._lock:
            workers = list(self._workers.values())
            self._resume_after_sleep.update(worker.task.id for worker in workers)
            for worker in workers:
                self._wake_retry_counts.setdefault(worker.task.id, 0)
            for worker in workers:
                task = self._tasks.get(worker.task.id)
                if task is not None and not task.status.is_final:
                    self._transition(task, TaskStatus.PAUSED)
                    task.speed = None
                    task.eta = None
                    self._persist(task, list(self._tasks).index(task.id))
        for worker in workers:
            worker.suspend()
            self.taskUpdated.emit(worker.task.id)
        if workers:
            self.queueChanged.emit()
        log.info("Очередь остановлена перед сном: %s задач", len(workers))

    def system_resume(self) -> None:
        """Продолжить прежние сетевые задачи после реального пробуждения."""
        if self._shutting_down or not self._sleeping:
            return
        self._sleeping = False
        self._pump()

    def resume_all(self) -> None:
        if self._shutting_down or not self._paused:
            return
        self._restore_pause = False
        self._paused = False
        with self._lock:
            self._chosen.clear()
            for task in self._tasks.values():
                if task.status == TaskStatus.PAUSED:
                    self._transition(task, TaskStatus.QUEUED)
                    self._persist(task, list(self._tasks).index(task.id))
        self.pausedChanged.emit()
        self.queueChanged.emit()
        log.info("Очередь возобновлена")
        self._pump()

    def toggle_pause(self) -> None:
        self.resume_all() if self._paused else self.pause_all()

    def pause_task(self, task_id: str) -> bool:
        """Приостановить ожидающую задачу (запущенную — только отмена)."""
        if self._shutting_down:
            return False
        self._restore_pause = False
        with self._lock:
            task = self._tasks.get(task_id)
            if task is None or task.status != TaskStatus.QUEUED:
                return False
            self._transition(task, TaskStatus.PAUSED)
            self._chosen.discard(task_id)
            self._resume_after_sleep.discard(task_id)
            self._persist(task, list(self._tasks).index(task_id))
        self.taskUpdated.emit(task_id)
        return True

    def resume_task(self, task_id: str) -> bool:
        if self._shutting_down:
            return False
        self._restore_pause = False
        with self._lock:
            task = self._tasks.get(task_id)
            if task is None or task.status != TaskStatus.PAUSED:
                return False
            self._transition(task, TaskStatus.QUEUED)
            self._persist(task, list(self._tasks).index(task_id))
            if self._paused:
                # После восстановления очередь стоит на общей паузе, и
                # продолженная задача оставалась «В очереди», пока человек
                # не найдёт общую кнопку.
                self._chosen.add(task_id)
        self.taskUpdated.emit(task_id)
        self._pump()
        return True

    # ------------------------------------------------------------ состояние

    def _persist(self, task: DownloadTask, position: int) -> None:
        lease = self._attempts.get(task.id)
        if lease is None or task.status.is_final:
            return
        self._saved.discard(task.id)
        try:
            revision = self._persistence.save(
                lease, json.dumps(task_to_state(task, position), ensure_ascii=False),
            )
        except (RuntimeError, TypeError, ValueError):
            self._save_revisions.pop(task.id, None)
            self._storage_failure(task.id)
        else:
            self._save_revisions[task.id] = lease, revision

    def _storage_failure(self, task_id: str) -> None:
        task = self.task(task_id)
        if task is not None and task.status == TaskStatus.QUEUED:
            self._transition(task, TaskStatus.PAUSED)
        self.taskUpdated.emit(task_id)
        self.queueChanged.emit()
        if task_id not in self._unsaved:
            self._unsaved.add(task_id)
            self.warningRaised.emit(
                task_id,
                "Не удалось сохранить очередь на диск. Ожидающая задача остановлена; "
                "проверьте свободное место и нажмите «Продолжить». "
                "Изменения могут не пережить перезапуск приложения.",
            )

    @Slot()
    def _on_persistence_ready(self) -> None:
        for result in self._persistence.take_acknowledgements():
            self._on_persisted(*result)

    def _on_persisted(
        self, lease: int, revision: int, task_id: str, kind: str,
        record_id: int, success: bool,
    ) -> None:
        if kind == "terminal":
            if success:
                self._stale_rows.discard(task_id)
                task = self.task(task_id)
                if (record_id and task is not None and task.status == TaskStatus.COMPLETED
                        and self._terminal_leases.get(task_id) == lease):
                    task.history_id = record_id
                if record_id:
                    self.historyPersisted.emit()
            else:
                self._stale_rows.add(task_id)
                self.warningRaised.emit(
                    task_id, "Не удалось сохранить итог задачи. Он будет повторно записан "
                    "при следующей записи этой задачи или завершении приложения.",
                )
        elif (self._attempts.get(task_id) == lease
                and self._save_revisions.get(task_id) == (lease, revision)):
            if success:
                self._unsaved.discard(task_id)
                if not self._shutting_down:
                    self._saved.add(task_id)
            else:
                self._storage_failure(task_id)
        # A failed head becomes PAUSED. Release the FIFO gate for the next
        # durable task as well as after a successful acknowledgement.
        self._pump()
        self._check_shutdown()

    def restore_pending(self) -> bool:
        """Request a bounded restore; restoreFinished reports the actual count."""
        if self._shutting_down or self._restoring:
            return False
        self._restore_token += 1
        self._restoring = True
        self._restore_pause = not self._tasks
        self._restore_ignored = set(self._tasks)
        self._restore_count = 0
        if not self._persistence.restore(self._restore_token, self._settings.model_dump_json()):
            self._restoring = False
            return False
        return True

    @Slot(int, str, bool)
    def _on_restore_ready(self, token: int, payload: str, success: bool) -> None:
        if token != self._restore_token or self._shutting_down:
            return
        if not success:
            self._restoring = False
            self.warningRaised.emit("", "Не удалось прочитать сохранённую очередь.")
            self.restoreFinished.emit(0)
            return
        self._restore_rows = json.loads(payload)
        self._restore_index = 0
        self._apply_restore_batch(token)

    def _apply_restore_batch(self, token: int) -> None:
        if token != self._restore_token or self._shutting_down:
            return
        end = min(self._restore_index + 32, len(self._restore_rows))
        for entry in self._restore_rows[self._restore_index:end]:
            task = DownloadTask.model_validate_json(entry)
            with self._lock:
                if (task.id in self._tasks or task.id in self._workers
                        or task.id in self._stale_rows or task.id in self._restore_ignored):
                    continue
                leases = self._persistence.reserve_many(1)
                if leases is None:
                    self.warningRaised.emit("", "Восстановлена часть очереди. "
                                            "Остальные задачи сохранены на диске; "
                                            "повторите восстановление после завершения задач.")
                    end = len(self._restore_rows)
                    break
                self._persistence.bind(leases[0], task.id)
                self._attempts[task.id] = leases[0]
                self._tasks[task.id] = task
                self._dedup.register(task)
                # The row was read on the I/O worker, so it is already durable.
                self._saved.add(task.id)
            self.taskAdded.emit(task.id)
            self._restore_count += 1
            if token != self._restore_token or self._shutting_down:
                return
        if token != self._restore_token or self._shutting_down:
            return
        self._restore_index = end
        if end < len(self._restore_rows):
            QTimer.singleShot(0, lambda: self._apply_restore_batch(token))
            return
        self._restore_rows = []
        self._restore_ignored.clear()
        self._restoring = False
        if self._restore_count and self._restore_pause:
            self._paused = True
            self.pausedChanged.emit()
        if self._restore_count:
            self.queueChanged.emit()
            log.info("Восстановлено незавершённых задач: %s", self._restore_count)
        self._persistence.sweep(tuple(self.busy_task_ids))
        self.restoreFinished.emit(self._restore_count)

    @property
    def drained(self) -> bool:
        return (self._shutting_down and not self._workers
                and self._pool.activeThreadCount() == 0 and self._persistence.drained)

    def seal_shutdown(self) -> None:
        self._shutting_down = True

    def begin_shutdown(self) -> None:
        """Close admission first; physical workers and accepted writes drain asynchronously."""
        if self._shutdown_started:
            return
        self._shutdown_started = True
        self.seal_shutdown()
        self._restore_token += 1
        self._restore_rows = []
        self._restoring = False
        self._saved.clear()
        self._save_revisions.clear()
        with self._lock:
            workers = list(self._workers.values())
            for position, task in enumerate(self._tasks.values(), start=1):
                if not task.status.is_final:
                    self._transition(task, TaskStatus.PAUSED)
                    self._persist(task, position)
        for worker in workers:
            worker.suspend()
        self._drain_timer.start()
        self._check_shutdown()

    @Slot()
    def _check_shutdown(self) -> None:
        if not self._shutting_down:
            return
        if not self._workers and self._pool.activeThreadCount() == 0:
            self._persistence.begin_shutdown()
        if self.drained and not self._drain_notified:
            self._drain_notified = True
            self._drain_timer.stop()
            self.drainedChanged.emit()
            log.info("Очередь остановлена; workers и запись состояния завершены")

    def shutdown(self) -> None:
        self.begin_shutdown()
