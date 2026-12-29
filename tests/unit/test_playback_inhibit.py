"""One idle inhibitor, with real Qt ownership and no system power changes.

The D-Bus transport models asynchronous pending calls on private connections;
file descriptors are real runner-owned pipes. Windows calls use a fake kernel.
"""

from __future__ import annotations

import contextlib
import ctypes
import importlib.util
import os
import subprocess
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace

import pytest
from PySide6.QtCore import QCoreApplication, QEvent, QObject, QTimer, Signal


@pytest.fixture
def inhibitor_module(monkeypatch, qapp):
    from mediadl.services import playback_inhibit

    return playback_inhibit


class KernelCall:
    def __init__(self, result=1):
        self.calls = []
        self.result = result

    def __call__(self, flags):
        self.calls.append(flags)
        return self.result


def windows_kernel(module, monkeypatch, *, result=1):
    call = KernelCall(result)
    monkeypatch.setattr(module, "sys", SimpleNamespace(platform="win32"))
    monkeypatch.setattr(module, "ctypes", SimpleNamespace(
        c_uint32=ctypes.c_uint32,
        windll=SimpleNamespace(kernel32=SimpleNamespace(SetThreadExecutionState=call)),
    ))
    return call


def test_windows_continuous_playback_is_idempotent_and_release_uses_exact_flags(
    inhibitor_module, monkeypatch,
):
    module = inhibitor_module
    call = windows_kernel(module, monkeypatch)
    owner = module.PlaybackInhibitor()
    try:
        owner.set_active(True)
        owner.set_active(True)
        assert call.calls == [0x80000003]
        assert owner._windows_held
        owner.set_active(False)
        owner.set_active(False)
        assert call.calls == [0x80000003, 0x80000000]
        assert owner.drained and not owner._windows_held
        owner.begin_shutdown()
        owner.set_active(True)
        assert call.calls == [0x80000003, 0x80000000]
    finally:
        owner.begin_shutdown()


def test_windows_refusal_is_visible_and_does_not_invent_a_held_requirement(
    inhibitor_module, monkeypatch, caplog,
):
    module = inhibitor_module
    call = windows_kernel(module, monkeypatch, result=0)
    owner = module.PlaybackInhibitor()
    try:
        owner.set_active(True)
        assert not owner._windows_held
        assert "Windows" in caplog.text
        owner.begin_shutdown()
        assert owner.drained and call.calls == [0x80000003]
    finally:
        owner.begin_shutdown()


class Message:
    MessageType = SimpleNamespace(ErrorMessage=1, ReplyMessage=2)

    def __init__(self, service="", path="", interface="", member="", *, values=(), error=False):
        self.service, self.path, self.interface, self.member = service, path, interface, member
        self.values = list(values)
        self.error = error

    @classmethod
    def createMethodCall(cls, *args):
        return cls(*args)

    def setArguments(self, values):
        self.values = list(values)

    def arguments(self):
        return self.values

    def type(self):
        return self.MessageType.ErrorMessage if self.error else self.MessageType.ReplyMessage


class OwnedFd:
    def __init__(self, fd):
        self.fd = fd

    def takeFileDescriptor(self):
        fd, self.fd = self.fd, -1
        return fd


class BusLab:
    def __init__(self, module, monkeypatch, *, unavailable=()):
        self.connected, self.disconnected, self.calls, self.watchers, self.fds = [], [], [], [], []
        self.finished = False
        self.unavailable = unavailable
        lab = self

        class Bus:
            def __init__(self, kind, name):
                self.kind, self.name = kind, name

            def isConnected(self):
                return self.kind not in lab.unavailable

            def asyncCall(self, message, timeout):
                lab.calls.append((self.name, message, timeout))
                return SimpleNamespace(reply=None)

        class Connection:
            BusType = SimpleNamespace(SessionBus="session", SystemBus="system")

            @staticmethod
            def connectToBus(kind, name):
                lab.connected.append((kind, name))
                return Bus(kind, name)

            @staticmethod
            def disconnectFromBus(name):
                lab.disconnected.append(name)

        class Watcher(QObject):
            finished = Signal(object)

            def __init__(self, pending, parent):
                super().__init__(parent)
                self.pending = pending
                lab.watchers.append(self)

            def reply(self):
                return self.pending.reply

        fake = ModuleType("PySide6.QtDBus")
        fake.QDBusConnection = Connection
        fake.QDBusMessage = Message
        fake.QDBusPendingCallWatcher = Watcher
        monkeypatch.setitem(sys.modules, "PySide6.QtDBus", fake)
        monkeypatch.setattr(module, "sys", SimpleNamespace(platform="linux"))

    def fd(self):
        read, write = os.pipe()
        os.close(write)
        value = OwnedFd(read)
        self.fds.append(value)
        return value, read

    @staticmethod
    def deliver(watcher, *values, error=False):
        watcher.pending.reply = Message(values=values, error=error)
        watcher.finished.emit(watcher)

    def finish(self, owner):
        if self.finished:
            return
        owner.begin_shutdown()
        for watcher in list(owner._pending):
            self.deliver(watcher, error=True)
        assert owner.drained
        for value in self.fds:
            # takeFileDescriptor transfers ownership. Its old number may
            # already identify a different opener's file by cleanup time.
            if value.fd >= 0:
                os.close(value.takeFileDescriptor())
        # The fake's dynamic Qt type and Python callbacks must outlive its
        # native instances. Drain owned DeferredDelete before monkeypatch
        # restores the D-Bus module and the next unrelated event loop starts.
        owner.deleteLater()
        QCoreApplication.sendPostedEvents(owner, QEvent.Type.DeferredDelete)
        self.finished = True


def assert_closed(fd):
    with pytest.raises(OSError):
        os.fstat(fd)


def test_bus_lab_cleanup_does_not_close_a_reused_transferred_descriptor(
    inhibitor_module, monkeypatch, tmp_path,
):
    lab = BusLab(inhibitor_module, monkeypatch)
    owner = inhibitor_module.PlaybackInhibitor()
    replacement = -1
    try:
        owner.set_active(True)
        for watcher in lab.watchers[:2]:
            lab.deliver(watcher, 7)
        value, transferred = lab.fd()
        lab.deliver(lab.watchers[2], value)
        owner.set_active(False)
        assert_closed(transferred)
        replacement = os.open(tmp_path / "replacement", os.O_CREAT | os.O_WRONLY, 0o600)
        if replacement != transferred:
            os.dup2(replacement, transferred)
            os.close(replacement)
            replacement = transferred
        lab.finish(owner)
        os.fstat(replacement)
        assert os.write(replacement, b"still owned by its new opener") > 0
    finally:
        if replacement >= 0:
            with contextlib.suppress(OSError):
                os.close(replacement)
        lab.finish(owner)


def test_linux_uses_three_async_idle_requests_and_private_connections_release_all(
    inhibitor_module, monkeypatch,
):
    module = inhibitor_module
    lab = BusLab(module, monkeypatch)
    owner = module.PlaybackInhibitor()
    try:
        owner.set_active(True)
        owner.set_active(True)
        assert len(lab.calls) == 3 and len(lab.connected) == 2
        assert len({name for _kind, name in lab.connected}) == 2
        assert all(name.startswith("mda-playback-") for _kind, name in lab.connected)
        assert not owner.findChildren(QTimer), "idle inhibit added a polling loop"
        requests = [message for _name, message, timeout in lab.calls if timeout == 3000]
        assert len(requests) == 3 and all(message.member == "Inhibit" for message in requests)
        assert [(message.service, message.path, message.interface) for message in requests] == [
            ("org.freedesktop.ScreenSaver", "/org/freedesktop/ScreenSaver", "org.freedesktop.ScreenSaver"),
            ("org.freedesktop.PowerManagement", "/org/freedesktop/PowerManagement/Inhibit",
             "org.freedesktop.PowerManagement.Inhibit"),
            ("org.freedesktop.login1", "/org/freedesktop/login1", "org.freedesktop.login1.Manager"),
        ]
        assert requests[2].arguments() == ["idle", "MDA", "Video playback", "block"]
        assert all("sleep" not in message.arguments() for message in requests)
        assert all(watcher.parent() is owner for watcher in lab.watchers)
        lab.deliver(lab.watchers[0], 7)
        lab.deliver(lab.watchers[1], 8)
        fd_value, fd = lab.fd()
        lab.deliver(lab.watchers[2], fd_value)
        os.fstat(fd)
        assert owner._idle_fd == fd and not owner.drained
        owner.set_active(False)
        assert_closed(fd)
        assert set(lab.disconnected) == {name for _kind, name in lab.connected}
        assert owner.drained
    finally:
        lab.finish(owner)


def test_linux_stale_fd_reply_cannot_replace_new_generation_or_leak_a_pipe(
    inhibitor_module, monkeypatch,
):
    lab = BusLab(inhibitor_module, monkeypatch)
    owner = inhibitor_module.PlaybackInhibitor()
    try:
        owner.set_active(True)
        old = lab.watchers[:]
        owner.set_active(False)
        assert not owner.drained, "pending replies were declared physically complete"
        owner.set_active(True)
        fresh = lab.watchers[3:]
        current, current_fd = lab.fd()
        lab.deliver(fresh[2], current)
        stale, stale_fd = lab.fd()
        lab.deliver(old[2], stale)
        assert_closed(stale_fd)
        assert owner._idle_fd == current_fd
        os.fstat(current_fd)
        for watcher in old[:2] + fresh[:2]:
            lab.deliver(watcher, 9)
        assert owner._pending == set()
        owner.begin_shutdown()
        assert_closed(current_fd)
        assert owner.drained and len(lab.disconnected) == 4
        owner.set_active(True)
        assert len(lab.calls) == 6
    finally:
        lab.finish(owner)


@pytest.mark.parametrize("response", ["error", "empty", "wrong-fd"])
def test_linux_unavailable_bus_and_failed_reply_do_not_leave_shutdown_resources(
    inhibitor_module, monkeypatch, response,
):
    lab = BusLab(inhibitor_module, monkeypatch, unavailable=("session",))
    owner = inhibitor_module.PlaybackInhibitor()
    try:
        owner.set_active(True)
        assert len(lab.watchers) == len(lab.calls) == 1
        watcher = lab.watchers[0]
        owner.begin_shutdown()
        if response == "error":
            lab.deliver(watcher, error=True)
        elif response == "empty":
            lab.deliver(watcher)
        else:
            lab.deliver(watcher, 12)
        assert owner.drained and len(lab.disconnected) == 2
    finally:
        lab.finish(owner)


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="real Qt Unix FD is Linux-specific")
def test_linux_real_qt_typed_fd_is_adopted_and_closed(inhibitor_module, monkeypatch):
    from PySide6.QtDBus import QDBusUnixFileDescriptor

    assert QDBusUnixFileDescriptor.isSupported()
    lab = BusLab(inhibitor_module, monkeypatch)
    owner = inhibitor_module.PlaybackInhibitor()
    read, write = os.pipe()
    os.close(write)
    try:
        typed = QDBusUnixFileDescriptor(read)
        os.close(read)
        read = -1
        owner.set_active(True)
        lab.deliver(lab.watchers[0], 1)
        lab.deliver(lab.watchers[1], 2)
        lab.deliver(lab.watchers[2], typed)
        fd = owner._idle_fd
        assert isinstance(fd, int) and fd >= 0
        os.fstat(fd)
        owner.begin_shutdown()
        assert_closed(fd)
        assert not typed.isValid() and owner.drained
    finally:
        if read >= 0:
            os.close(read)
        lab.finish(owner)


def test_application_aggregates_both_players_and_manual_sleep_releases_inhibit(
    inhibitor_module, monkeypatch, tmp_path,
):
    from mediadl.app import application as app_module

    app_type = app_module.Application
    revision = os.environ.get("MDA_TEST_INHIBIT_REVISION", "")
    if revision:
        root = Path(__file__).resolve().parents[2]
        raw = subprocess.run(
            ["git", "show", f"{revision}:src/mediadl/app/application.py"], cwd=root,
            capture_output=True, check=True,
        ).stdout
        path = tmp_path / "application_baseline.py"
        path.write_bytes(raw)
        spec = importlib.util.spec_from_file_location("mediadl.app._inhibit_baseline", path)
        assert spec and spec.loader
        baseline = importlib.util.module_from_spec(spec)
        monkeypatch.setitem(sys.modules, spec.name, baseline)
        spec.loader.exec_module(baseline)
        app_type = baseline.Application
    call = windows_kernel(inhibitor_module, monkeypatch)
    owner = inhibitor_module.PlaybackInhibitor()

    class Controller:
        playing = False

        def system_suspend(self):
            self.playing = False

        def system_resume(self):
            pass

    app = app_type()
    watch, player = Controller(), Controller()
    app._controllers = {"watch": watch, "player": player}
    app._services = {"playback_inhibit": owner}
    try:
        app._sync_playback_inhibit()
        assert not call.calls
        watch.playing = True
        app._sync_playback_inhibit()
        player.playing = True
        app._sync_playback_inhibit()
        watch.playing = False
        app._sync_playback_inhibit()
        assert call.calls == [0x80000003]
        app._on_system_suspend()
        assert call.calls == [0x80000003, 0x80000000]
        app._on_system_resume()
        assert len(call.calls) == 2, "resume invented actual playback"
        player.playing = True
        app._sync_playback_inhibit()
        assert call.calls[-1] == 0x80000003
        app._closing = True
        app._sync_playback_inhibit()
        assert call.calls[-1] == 0x80000000
        app._sync_playback_inhibit()
        assert len(call.calls) == 4 and owner.drained
    finally:
        owner.begin_shutdown()
