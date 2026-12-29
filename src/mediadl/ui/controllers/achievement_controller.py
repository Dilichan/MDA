"""Event-driven durable achievement inbox, independent of dashboard reads."""

from __future__ import annotations

import logging
from threading import Event
from typing import Any

from PySide6.QtCore import Property, QObject, QTimer, Signal, Slot

from mediadl.config.settings import AppSettings
from mediadl.database.statistics_repository import StatisticsRepository
from mediadl.services.background_jobs import LatestJob
from mediadl.services.statistics import ArchiveHandler, get_archive

log = logging.getLogger(__name__)


class AchievementController(QObject):
    changed = Signal()
    _arrival = Signal()
    _ready = Signal(object, object, object, str)

    def __init__(self, settings: AppSettings, archive: ArchiveHandler | None = None,
                 repository: StatisticsRepository | None = None, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._archive = archive if archive is not None else get_archive()
        self._repository = repository or StatisticsRepository()
        self._jobs = LatestJob(self)
        self._presented = self._closing = False
        self._blockers = 0
        self._pending: dict[str, Any] = {}
        self._seen: set[str] = set()
        self._acks: set[str] = set()
        self._token = object()
        self._scheduled = False
        self._failures = 0
        self._retry = QTimer(self)
        self._retry.setSingleShot(True)
        self._retry.timeout.connect(self._read)
        self._arrival.connect(self.check)
        self._ready.connect(self._on_ready)
        self._unsubscribe = self._archive.add_achievement_listener(self._arrival.emit) if self._archive else lambda: None

    @Property("QVariantMap", notify=changed)
    def pending(self) -> dict[str, Any]:
        return dict(self._pending)

    @Property(bool, notify=changed)
    def canPresent(self) -> bool:
        return bool(self._presented and not self._closing and not self._blockers and self._pending)

    @Slot(bool)
    def setPresented(self, presented: bool) -> None:
        if self._closing or self._presented == presented:
            return
        self._presented = presented
        self._token = object()
        if presented:
            self.check()
        elif not self._acks:
            self._jobs.cancel()
            self._retry.stop()
        self.changed.emit()

    @Slot()
    def modalOpened(self) -> None:
        self._blockers += 1
        self.changed.emit()

    @Slot()
    def modalClosed(self) -> None:
        self._blockers = max(0, self._blockers - 1)
        # Popup.visible can change before its onClosed acknowledges the award.
        # Defer presentation so the old notice cannot reopen reentrantly.
        QTimer.singleShot(0, self._publish)

    def _publish(self) -> None:
        if not self._closing:
            self.changed.emit()

    @Slot()
    def check(self) -> None:
        if self._closing or not self._presented or self._scheduled:
            return
        self._scheduled = True
        QTimer.singleShot(0, self._read)

    def _read(self) -> None:
        self._scheduled = False
        if self._closing and not self._acks:
            return
        if not self._presented and not self._acks:
            return
        token = self._token = object()
        acknowledgements = tuple(self._acks)
        archive, repository = self._archive, self._repository

        def work(stop: Event) -> None:
            try:
                # An accepted UI acknowledgement is a write, not a cancellable
                # dashboard read. It survives hide/replacement/shutdown.
                rows = repository.pending_notifications(acknowledgements)
                if stop.is_set():
                    self._ready.emit(token, [], acknowledgements, "")
                    return
                if archive is not None:
                    rows.extend(archive.pending_notifications())
            except Exception:
                log.exception("Не удалось обновить уведомления о достижениях")
                self._ready.emit(token, [], [], "Не удалось сохранить уведомление")
            else:
                self._ready.emit(token, rows, acknowledgements, "")
        self._jobs.submit(work)

    @Slot(object, object, object, str)
    def _on_ready(self, token: object, rows: object, acknowledged: object, error: str) -> None:
        self._acks.difference_update(acknowledged if isinstance(acknowledged, (list, tuple)) else ())
        if error:
            self._failures += 1
            if self._failures <= 5 and (self._acks or (self._presented and not self._closing)):
                self._retry.start(min(2000, 100 * 2**self._failures))
            return
        self._failures = 0
        if self._closing:
            if not self._acks:
                self._jobs.shutdown()
            return
        if token is not self._token or not self._presented or error or not isinstance(rows, list):
            return
        if not self._pending:
            self._pending = next((dict(row) for row in rows if row["id"] not in self._seen), {})
            self.changed.emit()

    @Slot(str, result=bool)
    def acknowledge(self, identity: str) -> bool:
        if self._closing or not identity or self._pending.get("id") != identity:
            return False
        if self._pending["scope"] == "playback":
            if self._archive is None or not self._archive.acknowledge_notification(identity):
                return False
        else:
            self._acks.add(identity)
        self._seen.add(identity)
        log.info("Achievement acknowledged id=%s", identity)
        self._pending = {}
        self.changed.emit()
        self._read()
        return True

    @property
    def drained(self) -> bool:
        return self._jobs.idle and not self._acks

    def seal_shutdown(self) -> None:
        self.shutdown()

    def shutdown(self) -> None:
        if self._closing:
            return
        self._closing = True
        self._unsubscribe()
        self._retry.stop()
        self._token = object()
        if self._acks:
            self._read()
        else:
            self._jobs.shutdown()
