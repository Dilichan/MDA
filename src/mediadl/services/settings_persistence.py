"""Runtime settings: one atomic write and one latest pending snapshot."""

from __future__ import annotations

import logging
import weakref
from threading import Event

from PySide6.QtCore import QObject, QThread, Signal, Slot

from mediadl.config.settings import AppSettings, SettingsSnapshot
from mediadl.services.background_jobs import LatestJob

log = logging.getLogger(__name__)


class SettingsPersistence(QObject):
    """GUI owns revisions; only immutable snapshots reach the disk worker."""

    committed = Signal(int)
    failed = Signal(int)
    _finished = Signal(int, bool, object)

    def __init__(self, settings: AppSettings, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._settings = settings
        self._jobs = LatestJob(self)
        self._revision = 0
        self._durable_revision = 0
        self._failed_revision = 0
        self._last_snapshot: SettingsSnapshot | None = None
        self._durable_snapshot: SettingsSnapshot | None = None
        self._closing = False
        self._finished.connect(self._on_finished)
        owner = weakref.ref(self)

        def request(model: AppSettings) -> int:
            store = owner()
            # A copied model must not persist a different instance's values.
            if store is None or store._settings is not model:
                return -1
            return store.request_save()

        settings.bind_persistence(request)

    @property
    def revision(self) -> int:
        return self._revision

    @property
    def durable_revision(self) -> int:
        return self._durable_revision

    @property
    def durable_snapshot(self) -> SettingsSnapshot | None:
        """Actual published bytes, available before the public committed ACK."""
        return self._durable_snapshot

    @property
    def drained(self) -> bool:
        return self._closing and self._jobs.idle

    @property
    def saved(self) -> bool:
        return self._durable_revision >= self._revision

    def request_save(self) -> int:
        if self._closing:
            return -1
        self._require_owner_thread()
        return self._submit(self._settings.save_snapshot())

    def _require_owner_thread(self) -> None:
        if QThread.currentThread() != self.thread():
            raise RuntimeError("Settings must be captured by their GUI owner")

    def _submit(self, snapshot: SettingsSnapshot) -> int:
        self._revision += 1
        revision = self._revision
        self._last_snapshot = snapshot

        def write(_stop: Event) -> None:
            # LatestJob may cancel an obsolete runnable before it starts;
            # an already started atomic publication finishes, then the latest
            # snapshot runs. Never interrupt fsync/replace halfway through.
            try:
                saved = snapshot.write()
            except Exception:
                log.exception("Не удалось выполнить запись настроек")
                saved = False
            self._finished.emit(revision, saved, snapshot)

        self._jobs.submit(write)
        return revision

    @Slot(int, bool, object)
    def _on_finished(self, revision: int, saved: bool, snapshot: SettingsSnapshot) -> None:
        if saved:
            if revision > self._durable_revision:
                self._durable_revision = revision
                self._durable_snapshot = snapshot
            self.committed.emit(revision)
        else:
            self._failed_revision = max(self._failed_revision, revision)
            self.failed.emit(revision)

    def begin_shutdown(self) -> None:
        """Reject new requests; finish the latest accepted snapshot for A8."""
        if self._closing:
            return
        self._require_owner_thread()
        self._closing = True
        snapshot = self._settings.save_snapshot()
        if snapshot != self._last_snapshot or self._failed_revision == self._revision:
            self._submit(snapshot)
        # Do not LatestJob.shutdown(): it would drop the accepted pending write.
