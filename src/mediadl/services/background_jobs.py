"""Shared bounded background work with one active and one latest request."""

from __future__ import annotations

import logging
from collections.abc import Callable
from threading import Event

from PySide6.QtCore import QObject, QRunnable, Qt, QThreadPool, Signal


class _LatestTask(QRunnable):
    def __init__(self, owner: LatestJob, work: Callable[[Event], None]) -> None:
        super().__init__()
        # No tryTake or native calls after start: Qt owns its runnable.
        self.setAutoDelete(True)
        self.stop = Event()
        self.owner = owner
        self.work = work

    def run(self) -> None:
        try:
            if not self.stop.is_set():
                self.work(self.stop)
        finally:
            try:
                self.owner._completed.emit(self)
            except RuntimeError:
                logging.getLogger(__name__).debug("Background job finished after its owner closed")


class LatestJob(QObject):
    """One running cancellable operation and at most one newest request."""

    _completed = Signal(object)

    def __init__(self, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._pool = QThreadPool(self)
        self._pool.setMaxThreadCount(1)
        self._active: _LatestTask | None = None
        self._pending: Callable[[Event], None] | None = None
        self._closing = False
        self._completed.connect(self._finished, Qt.ConnectionType.QueuedConnection)

    def submit(self, work: Callable[[Event], None]) -> None:
        if self._closing:
            return
        if self._active is not None:
            self._active.stop.set()
            self._pending = work
            return
        task = _LatestTask(self, work)
        self._active = task
        self._pool.start(task)

    def cancel(self) -> None:
        self._pending = None
        if self._active is not None:
            self._active.stop.set()

    @property
    def idle(self) -> bool:
        """No pending work, queued reply or physically running runnable."""
        return (
            self._active is None and self._pending is None
            and self._pool.waitForDone(0)
        )

    def shutdown(self) -> None:
        self._closing = True
        self.cancel()

    def _finished(self, task: _LatestTask) -> None:
        if self._active is not task:
            return
        self._active = None
        pending, self._pending = self._pending, None
        if pending is not None:
            self.submit(pending)
