"""Системные события сна и пробуждения для окна и службы MDA."""

from __future__ import annotations

import ctypes
import logging
import sys
from collections.abc import Callable
from ctypes import wintypes
from typing import Any

from PySide6.QtCore import (
    SLOT,
    QAbstractNativeEventFilter,
    QCoreApplication,
    QObject,
    Signal,
    Slot,
)

log = logging.getLogger(__name__)

_LOGIN_SERVICE = "org.freedesktop.login1"
_LOGIN_PATH = "/org/freedesktop/login1"
_LOGIN_INTERFACE = "org.freedesktop.login1.Manager"
_LOGIN_SIGNAL = "PrepareForSleep"

_WM_POWERBROADCAST = 0x0218
_PBT_APMSUSPEND = 0x0004
_PBT_APMRESUMECRITICAL = 0x0006
_PBT_APMRESUMESUSPEND = 0x0007
_PBT_APMRESUMEAUTOMATIC = 0x0012


def windows_power_event(message: int, wparam: int) -> str:
    """Какой переход несёт WM_POWERBROADCAST; остальные события не трогать."""
    if message != _WM_POWERBROADCAST:
        return ""
    if wparam == _PBT_APMSUSPEND:
        return "suspend"
    if wparam in (_PBT_APMRESUMEAUTOMATIC, _PBT_APMRESUMESUSPEND, _PBT_APMRESUMECRITICAL):
        return "resume"
    return ""


class _WindowsPowerFilter(QAbstractNativeEventFilter):
    def __init__(self, dispatch: Callable[[int], None]) -> None:
        super().__init__()
        self._dispatch = dispatch

    def nativeEventFilter(self, event_type: Any, message: Any) -> tuple[bool, int]:
        if event_type not in (b"windows_generic_MSG", "windows_generic_MSG"):
            return False, 0
        try:
            address = int(message)  # type: ignore[call-overload]
            msg = ctypes.cast(address, ctypes.POINTER(wintypes.MSG)).contents
        except (TypeError, ValueError):
            return False, 0
        if msg.message == _WM_POWERBROADCAST:
            self._dispatch(int(msg.wParam))
        # Qt и прочие обработчики тоже получают системное сообщение.
        return False, 0


class SystemSleepMonitor(QObject):
    """logind на Linux, WM_POWERBROADCAST на Windows; сроками сон не угадывать."""

    suspending = Signal()
    resumed = Signal()

    def __init__(self, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._sleeping = False
        self._filter: _WindowsPowerFilter | None = None
        self._app: QCoreApplication | None = None
        self._bus: Any | None = None
        self._slot = SLOT("_on_prepare_for_sleep(bool)")

    def start(self, app: QCoreApplication) -> bool:
        """Подписаться до работы фоновых процессов; отсутствие шины не рушит GUI."""
        if self._app is not None:
            return True
        if sys.platform == "win32":
            self._filter = _WindowsPowerFilter(self._on_windows_power)
            app.installNativeEventFilter(self._filter)
        elif sys.platform.startswith("linux"):
            try:
                from PySide6.QtDBus import QDBusConnection

                bus = QDBusConnection.systemBus()
                # Заглушка PySide ждёт слот байтами, а `SLOT()` отдаёт str;
                # сам PySide принимает str: журнал Deck отказа подписки не знает.
                if not bus.isConnected() or not bus.connect(  # type: ignore[call-overload]
                    _LOGIN_SERVICE, _LOGIN_PATH, _LOGIN_INTERFACE,
                    _LOGIN_SIGNAL, "b", self, self._slot,
                ):
                    log.warning("Сигнал сна logind недоступен")
                    return False
                self._bus = bus
            except (ImportError, RuntimeError) as exc:
                log.warning("Не удалось подписаться на сон logind: %s", exc)
                return False
        else:
            return False
        self._app = app
        app.aboutToQuit.connect(self.stop)
        return True

    @Slot()
    def stop(self) -> None:
        app, self._app = self._app, None
        if app is None:
            return
        if self._filter is not None:
            app.removeNativeEventFilter(self._filter)
            self._filter = None
        if self._bus is not None:
            self._bus.disconnect(
                _LOGIN_SERVICE, _LOGIN_PATH, _LOGIN_INTERFACE,
                _LOGIN_SIGNAL, "b", self, self._slot,
            )
            self._bus = None

    @Slot(bool)
    def _on_prepare_for_sleep(self, sleeping: bool) -> None:
        self._set_sleeping(bool(sleeping))

    def _on_windows_power(self, wparam: int) -> None:
        event = windows_power_event(_WM_POWERBROADCAST, wparam)
        if event == "suspend":
            self._set_sleeping(True)
        elif event == "resume":
            # AUTOMATIC приходит и без предварительного APMSUSPEND. После
            # него RESUMESUSPEND бывает вторым сообщением того же пробуждения.
            self._set_sleeping(
                False,
                force_resume=wparam in (_PBT_APMRESUMEAUTOMATIC, _PBT_APMRESUMECRITICAL),
            )

    def _set_sleeping(self, sleeping: bool, *, force_resume: bool = False) -> None:
        if sleeping:
            if not self._sleeping:
                self._sleeping = True
                log.info("Система переходит в сон")
                self.suspending.emit()
        elif self._sleeping or force_resume:
            self._sleeping = False
            log.info("Система проснулась")
            self.resumed.emit()
