"""One process owner for automatic display/system idle inhibition during playback.

Never blocks an explicit user suspend. D-Bus requests are asynchronous; private
connections release session inhibitors even if an Inhibit reply arrives late.
"""

from __future__ import annotations

import contextlib
import ctypes
import logging
import os
import sys
import uuid
from typing import Any

from PySide6.QtCore import QObject

log = logging.getLogger(__name__)


class PlaybackInhibitor(QObject):
    def __init__(self, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._wanted = False
        self._closing = False
        self._generation = 0
        self._connections: list[str] = []
        self._pending: set[Any] = set()
        self._idle_fd: int | None = None
        self._windows_held = False

    @property
    def drained(self) -> bool:
        return not self._pending and not self._connections and self._idle_fd is None

    def set_active(self, active: bool) -> None:
        wanted = bool(active and not self._closing)
        if wanted == self._wanted:
            return
        self._wanted = wanted
        self._generation += 1
        if sys.platform == "win32":
            self._set_windows(wanted)
        elif sys.platform.startswith("linux"):
            self._release_linux()
            if wanted:
                self._acquire_linux()

    def _set_windows(self, active: bool) -> None:
        if not active and not self._windows_held:
            return
        try:
            call = ctypes.windll.kernel32.SetThreadExecutionState
            call.argtypes = [ctypes.c_uint32]
            call.restype = ctypes.c_uint32
            # Continuous + system/display required; no away mode or user-input spoof.
            if not call(0x80000003 if active else 0x80000000):
                raise OSError("SetThreadExecutionState refused")
            self._windows_held = active
            log.info("playback_inhibit backend=windows active=%s", active)
        except (OSError, AttributeError):
            log.warning("Не удалось сообщить Windows об активном просмотре")

    def _acquire_linux(self) -> None:
        try:
            from PySide6.QtDBus import QDBusConnection
        except ImportError:
            log.warning("Удержание экрана недоступно: Qt D-Bus отсутствует")
            return
        generation = self._generation
        for bus_type, endpoints in (
            (QDBusConnection.BusType.SessionBus, (
                ("org.freedesktop.ScreenSaver", "/org/freedesktop/ScreenSaver",
                 "org.freedesktop.ScreenSaver", ["MDA", "Воспроизведение видео"], False),
                ("org.freedesktop.PowerManagement", "/org/freedesktop/PowerManagement/Inhibit",
                 "org.freedesktop.PowerManagement.Inhibit", ["MDA", "Воспроизведение видео"], False),
            )),
            (QDBusConnection.BusType.SystemBus, (
                ("org.freedesktop.login1", "/org/freedesktop/login1",
                 "org.freedesktop.login1.Manager", ["idle", "MDA", "Video playback", "block"], True),
            )),
        ):
            name = "mda-playback-" + uuid.uuid4().hex
            bus = QDBusConnection.connectToBus(bus_type, name)
            if not bus.isConnected():
                QDBusConnection.disconnectFromBus(name)
                log.debug("playback_inhibit outcome=bus_unavailable")
                continue
            self._connections.append(name)
            for service, path, interface, arguments, takes_fd in endpoints:
                self._request(bus, service, path, interface, arguments, takes_fd, generation)

    def _request(
        self, bus: Any, service: str, path: str, interface: str,
        arguments: list[str], takes_fd: bool, generation: int,
    ) -> None:
        from PySide6.QtDBus import QDBusMessage, QDBusPendingCallWatcher

        message = QDBusMessage.createMethodCall(service, path, interface, "Inhibit")
        message.setArguments(arguments)
        watcher = QDBusPendingCallWatcher(bus.asyncCall(message, 3000), self)
        self._pending.add(watcher)

        def finished(done: Any) -> None:
            try:
                reply = done.reply()
                if reply.type() == QDBusMessage.MessageType.ErrorMessage:
                    log.debug("playback_inhibit backend=%s outcome=unavailable", interface)
                    return
                values = reply.arguments()
                if not values:
                    log.debug("playback_inhibit backend=%s outcome=invalid_reply", interface)
                    return
                if takes_fd:
                    if not hasattr(values[0], "takeFileDescriptor"):
                        log.debug("playback_inhibit backend=%s outcome=missing_fd", interface)
                        return
                    fd = values[0].takeFileDescriptor()
                    if fd >= 0:
                        if generation == self._generation and self._wanted:
                            self._idle_fd = fd
                        else:
                            os.close(fd)
                if generation == self._generation and self._wanted:
                    log.info("playback_inhibit backend=%s active=True", interface)
            finally:
                self._pending.discard(done)
                done.deleteLater()

        watcher.finished.connect(finished)

    def _release_linux(self) -> None:
        if self._idle_fd is not None:
            fd, self._idle_fd = self._idle_fd, None
            with contextlib.suppress(OSError):
                os.close(fd)
        if self._connections:
            from PySide6.QtDBus import QDBusConnection

            connections, self._connections = self._connections, []
            # The ScreenSaver/PowerManagement cookies belong to these unique
            # bus names. Disconnect releases them without a uint marshalling shim.
            for name in connections:
                QDBusConnection.disconnectFromBus(name)
            log.info("playback_inhibit backend=linux active=False")

    def begin_shutdown(self) -> None:
        self._closing = True
        self.set_active(False)

    seal_shutdown = begin_shutdown
