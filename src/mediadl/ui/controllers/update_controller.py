"""Мост к обновлению приложения: найти выпуск, спросить, скачать, поставить.

Решает `services/app_update`; здесь только слова, ход загрузки и выход.
Спрашиваем одним окном: без согласия человека приложение ничего не ставит.
"""

from __future__ import annotations

import logging
import time
from concurrent.futures import CancelledError, Future
from threading import Event
from typing import Any

from PySide6.QtCore import Property, QObject, QThreadPool, QTimer, Signal, Slot

from mediadl.app import single_instance
from mediadl.services import app_update
from mediadl.ui.controllers.background import Job
from mediadl.utils.formatting import format_size

log = logging.getLogger(__name__)

# Спрашиваем не в первую секунду: окно только что показалось, и сеть
# нужнее тому, что человек открыл приложение сделать.
CHECK_DELAY_MS = 5000
# Ход загрузки — не чаще пяти раз в секунду: чаще интерфейс захлёбывается.
PROGRESS_EVERY_SEC = 0.2
INSTALL_APPROVAL_LIMIT_SECONDS = 10.0

IDLE, OFFERED, DOWNLOADING, FAILED = "idle", "offered", "downloading", "failed"


class UpdateController(QObject):
    stateChanged = Signal()
    progressChanged = Signal()
    quitRequested = Signal()
    # Из рабочего потока — в поток интерфейса.
    _found = Signal(object)
    _received = Signal(int)
    _downloaded = Signal(object)
    _install_requested = Signal(object)
    _installed = Signal(bool)

    def __init__(self, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._state = IDLE
        self._release: app_update.AppRelease | None = None
        self._received_bytes = 0
        self._told_at = 0.0
        self._closing = False
        self._installing = False
        self._installer_notice_suspended = False
        self._stopped = Event()
        self._pool = QThreadPool(self)
        self._pool.setMaxThreadCount(1)
        self._found.connect(self._on_found)
        self._received.connect(self._on_received)
        self._downloaded.connect(self._on_downloaded)
        self._install_requested.connect(self._on_install_requested)
        self._installed.connect(self._on_installed)

    # ------------------------------------------------------------ свойства

    def _get_state(self) -> str:
        return self._state

    def _get_title(self) -> str:
        if self._release is None:
            return ""
        return f"Вышла версия {app_update.release_label(self._release)}"

    def _get_detail(self) -> str:
        release = self._release
        if release is None:
            return ""
        if self._state == DOWNLOADING:
            return (
                f"Скачиваем обновление: {format_size(self._received_bytes)} "
                f"из {format_size(release.size)}. Потом приложение закроется, "
                "поставит новую версию и откроется само."
            )
        if self._state == FAILED:
            return "Не удалось обновить приложение. Попробуем при следующем запуске."
        return (
            f"Сейчас у вас {app_update.running_label()}. Обновление весит "
            f"{format_size(release.size)}: приложение скачает его, закроется, "
            "поставит новую версию и откроется само. Настройки, история и "
            "начатые загрузки сохранятся."
        )

    def _get_progress(self) -> float:
        if self._release is None or self._release.size <= 0:
            return 0.0
        return min(1.0, self._received_bytes / self._release.size)

    state = Property(str, _get_state, notify=stateChanged)
    title = Property(str, _get_title, notify=stateChanged)
    detail = Property(str, _get_detail, notify=progressChanged)
    progress = Property(float, _get_progress, notify=progressChanged)

    # ------------------------------------------------------------ действия

    def check_soon(self) -> None:
        """Спросить о новой версии через несколько секунд после запуска."""
        QTimer.singleShot(CHECK_DELAY_MS, self._check)

    def _check(self) -> None:
        if not self._closing:
            self._pool.start(Job(self._find_release))

    def _find_release(self) -> None:
        if self._stopped.is_set():
            return
        try:
            app_update.sweep()
            release = app_update.find_newer_release(cancelled=self._stopped.is_set)
        except Exception as exc:
            log.info("Проверка обновления не завершена: %s", type(exc).__name__)
            release = None
        if not self._stopped.is_set():
            self._found.emit(release)

    @Slot()
    def install(self) -> None:
        release = self._release
        if self._closing or self._installing or release is None or self._state == DOWNLOADING:
            return
        self._received_bytes = 0
        self._set_state(DOWNLOADING)
        if self._closing:
            return
        self._pool.start(Job(lambda: self._download_release(release)))

    def _download_release(self, release: app_update.AppRelease) -> None:
        if self._stopped.is_set():
            return
        try:
            setup = app_update.download(
                release, self._received.emit, cancelled=self._stopped.is_set,
            )
        except Exception as exc:
            log.warning("Загрузка обновления не завершена: %s", type(exc).__name__)
            setup = None
        if not self._stopped.is_set():
            self._downloaded.emit(setup)

    def seal_shutdown(self) -> None:
        self._closing = True
        self._stopped.set()

    def shutdown(self) -> None:
        self.seal_shutdown()

    @property
    def drained(self) -> bool:
        return not self._installing and self._pool.waitForDone(0)

    @Slot()
    def later(self) -> None:
        if self._state != DOWNLOADING:
            if self._state == OFFERED and self._release is not None:
                log.info("Обновление до %s отложено", app_update.release_label(self._release))
            self._set_state(IDLE)

    # ------------------------------------------------------------ ответы

    @Slot(object)
    def _on_found(self, release: Any) -> None:
        if (not self._closing and self._state != DOWNLOADING
                and isinstance(release, app_update.AppRelease)):
            self._release = release
            self._set_state(OFFERED)

    @Slot(int)
    def _on_received(self, received: int) -> None:
        if self._closing:
            return
        self._received_bytes = received
        now = time.monotonic()
        if now - self._told_at >= PROGRESS_EVERY_SEC:
            self._told_at = now
            self.progressChanged.emit()

    @Slot(object)
    def _on_downloaded(self, setup: Any) -> None:
        if self._closing or self._installing:
            return
        if setup is None:
            self._set_state(FAILED)
            return
        self._installing = True
        self._set_state(DOWNLOADING)
        if self._closing:
            self._installing = False
            return
        self._pool.start(Job(lambda: self._start_install(setup)))

    def _start_install(self, setup: Any) -> None:
        started = False
        try:
            started = app_update.start_installer(
                setup, stop=self._stopped, approve=self._approve_install,
            )
        except Exception:
            log.exception("Подготовка установки обновления не завершена")
        finally:
            self._installed.emit(started)

    def _approve_install(self) -> bool:
        # Future's pending->running/cancelled transition is the single commit
        # permit. A delayed Qt callback cannot revive a cancelled attempt.
        receipt: Future[bool] = Future()
        self._install_requested.emit(receipt)
        deadline = time.monotonic() + INSTALL_APPROVAL_LIMIT_SECONDS
        while True:
            try:
                return receipt.result(timeout=0.05)
            except CancelledError:
                return False
            except TimeoutError:
                if (self._stopped.is_set() or time.monotonic() >= deadline) and receipt.cancel():
                    log.debug("Установка отменена до допуска к публикации")
                    return False

    @Slot(object)
    def _on_install_requested(self, receipt: Future[bool]) -> None:
        if self._closing or not self._installing:
            receipt.cancel()
            return
        if not receipt.set_running_or_notify_cancel():
            return
        try:
            # Keep Windows' busy guard through preparation. Only GUI grants
            # this permit; workers never mutate the process-wide handle.
            self._installer_notice_suspended = bool(single_instance.stop_telling_the_installer())
            log.debug("Подготовка обновления завершена, публикация разрешена")
            receipt.set_result(True)
        except Exception as exc:
            receipt.set_exception(exc)

    @Slot(bool)
    def _on_installed(self, started: bool) -> None:
        self._installing = False
        suspended, self._installer_notice_suspended = self._installer_notice_suspended, False
        if self._closing:
            return
        if not started:
            if suspended:
                single_instance.tell_the_installer_we_are_here()
            self._set_state(FAILED)
            return
        self.quitRequested.emit()

    def _set_state(self, state: str) -> None:
        self._state = state
        self.stateChanged.emit()
        self.progressChanged.emit()
