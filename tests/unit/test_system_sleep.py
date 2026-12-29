"""Переходы сна и пробуждения без настоящего системного suspend."""

from __future__ import annotations

import ctypes
import sys
from ctypes import wintypes
from types import ModuleType, SimpleNamespace

from PySide6.QtCore import QCoreApplication


def test_windows_power_events_include_automatic_resume():
    from mediadl.services.system_sleep import windows_power_event

    assert windows_power_event(0x0218, 0x0004) == "suspend"
    assert windows_power_event(0x0218, 0x0007) == "resume"
    assert windows_power_event(0x0218, 0x0012) == "resume"
    assert windows_power_event(0x0218, 0x9999) == ""
    assert windows_power_event(0x000F, 0x0004) == ""


def test_logind_sleep_transitions_are_emitted_once():
    from mediadl.services.system_sleep import SystemSleepMonitor

    QCoreApplication.instance() or QCoreApplication([])
    monitor = SystemSleepMonitor()
    observed: list[str] = []
    monitor.suspending.connect(lambda: observed.append("suspend"))
    monitor.resumed.connect(lambda: observed.append("resume"))

    monitor._on_prepare_for_sleep(True)
    monitor._on_prepare_for_sleep(True)
    monitor._on_prepare_for_sleep(False)
    monitor._on_prepare_for_sleep(False)

    assert observed == ["suspend", "resume"]


def test_windows_automatic_resume_without_prior_suspend_is_reported_once():
    from mediadl.services.system_sleep import SystemSleepMonitor

    QCoreApplication.instance() or QCoreApplication([])
    monitor = SystemSleepMonitor()
    observed: list[str] = []
    monitor.suspending.connect(lambda: observed.append("suspend"))
    monitor.resumed.connect(lambda: observed.append("resume"))

    monitor._on_windows_power(0x0012)  # wake timer without delivered suspend
    monitor._on_windows_power(0x0007)  # user resume for the same wake
    monitor._on_windows_power(0x0004)
    monitor._on_windows_power(0x0004)
    monitor._on_windows_power(0x0007)

    assert observed == ["resume", "suspend", "resume"]


def test_linux_monitor_subscribes_to_exact_logind_signal_and_unsubscribes(monkeypatch):
    from mediadl.services import system_sleep

    class Bus:
        def __init__(self):
            self.connected: list[tuple] = []
            self.disconnected: list[tuple] = []

        def isConnected(self):
            return True

        def connect(self, *args):
            self.connected.append(args)
            return True

        def disconnect(self, *args):
            self.disconnected.append(args)
            return True

    bus = Bus()
    fake_qt_dbus = ModuleType("PySide6.QtDBus")
    fake_qt_dbus.QDBusConnection = SimpleNamespace(systemBus=lambda: bus)
    monkeypatch.setitem(sys.modules, "PySide6.QtDBus", fake_qt_dbus)
    monkeypatch.setattr(system_sleep.sys, "platform", "linux")
    app = QCoreApplication.instance() or QCoreApplication([])
    monitor = system_sleep.SystemSleepMonitor()

    assert monitor.start(app)
    assert len(bus.connected) == 1
    subscription = bus.connected[0]
    assert subscription[:5] == (
        "org.freedesktop.login1", "/org/freedesktop/login1",
        "org.freedesktop.login1.Manager", "PrepareForSleep", "b",
    )
    assert subscription[5] is monitor
    assert subscription[6] == "1_on_prepare_for_sleep(bool)"
    monitor.stop()
    assert bus.disconnected == bus.connected


def test_windows_native_filter_passes_message_to_qt_after_dispatch():
    from mediadl.services.system_sleep import _WindowsPowerFilter

    power_messages: list[int] = []
    native_filter = _WindowsPowerFilter(power_messages.append)
    message = wintypes.MSG()
    message.message = 0x0218
    message.wParam = 0x0004

    assert native_filter.nativeEventFilter(b"windows_generic_MSG", ctypes.addressof(message)) == (False, 0)
    assert power_messages == [0x0004]
    assert native_filter.nativeEventFilter(b"other", ctypes.addressof(message)) == (False, 0)
    assert power_messages == [0x0004]
