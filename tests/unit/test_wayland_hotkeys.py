"""GlobalShortcuts portal: разрешение, фактические клавиши и жизненный цикл."""

from __future__ import annotations

import asyncio
import sys
from types import ModuleType, SimpleNamespace
from typing import ClassVar

import pytest
from PySide6.QtCore import QCoreApplication, QObject, Signal


class Variant:
    def __init__(self, signature, value):
        self.signature = signature
        self.value = value


def install_portal(monkeypatch, *, bind_code=0, changed_during_bind=False):
    """Тот же Request::Response и пути D-Bus, что отдаёт портал Plasma."""
    from mediadl.watch import wayland_hotkeys as portal_module

    class Request:
        def __init__(self):
            self.response = None

        def on_response(self, callback):
            self.response = callback

        def off_response(self, callback):
            if self.response is callback:
                self.response = None

        def emit(self, code, results):
            assert self.response is not None
            self.response(code, results)

    class Session:
        def __init__(self):
            self.closed = None

        def on_closed(self, callback):
            self.closed = callback

        def close(self):
            assert self.closed is not None
            self.closed({})

    class Portal:
        def __init__(self, bus):
            self.bus = bus
            self.activated = None
            self.changed = None
            self.bind_calls = []
            self.list_calls = 0
            self.listed = [("volume_up", {"trigger_description": Variant("s", "Ctrl+Shift+Up")})]

        def on_activated(self, callback):
            self.activated = callback

        def on_shortcuts_changed(self, callback):
            self.changed = callback

        async def call_create_session(self, options):
            assert options["session_handle_token"].signature == "s"
            return self.bus.respond(options, 0, {
                "session_handle": Variant("s", self.bus.session_path),
            })

        async def call_bind_shortcuts(self, session_path, shortcuts, parent_window, options):
            assert session_path == self.bus.session_path
            assert parent_window == ""
            self.bind_calls.append(shortcuts)
            if changed_during_bind:
                self.changed(session_path, [("toggle", {})])
            return self.bus.respond(options, bind_code, {
                "shortcuts": Variant("a(sa{sv})", [
                    ("toggle", {"trigger_description": Variant("s", "Meta+P")}),
                ]),
            })

        async def call_list_shortcuts(self, session_path, options):
            assert session_path == self.bus.session_path
            self.list_calls += 1
            return self.bus.respond(options, 0, {
                "shortcuts": Variant("a(sa{sv})", self.listed),
            })

    class Bus:
        unique_name = ":1.42"
        session_path = "/org/freedesktop/portal/desktop/session/1_42/session_mda"

        def __init__(self):
            self.requests = {}
            self.session = Session()
            self.portal = Portal(self)
            self.calls = []
            self.disconnected = False

        async def connect(self):
            return self

        async def call(self, message):
            self.calls.append(message)
            return SimpleNamespace(message_type=0)

        async def introspect(self, service, path):
            assert service == "org.freedesktop.portal.Desktop"
            assert path == "/org/freedesktop/portal/desktop"
            return object()

        def get_proxy_object(self, _service, path, _node):
            if path == "/org/freedesktop/portal/desktop":
                interface = self.portal
            elif path == self.session_path:
                interface = self.session
            else:
                interface = self.requests.setdefault(path, Request())
            return SimpleNamespace(get_interface=lambda _name: interface)

        def respond(self, options, code, results):
            token = options["handle_token"].value
            path = f"/org/freedesktop/portal/desktop/request/1_42/{token}"
            asyncio.get_running_loop().call_soon(self.requests[path].emit, code, results)
            return path

        def disconnect(self):
            self.disconnected = True

    fake_dbus = ModuleType("dbus_next")
    fake_dbus.Message = lambda **kwargs: SimpleNamespace(**kwargs)
    fake_dbus.MessageType = SimpleNamespace(ERROR=1)
    fake_dbus.Variant = Variant
    fake_aio = ModuleType("dbus_next.aio")
    bus = Bus()
    fake_aio.MessageBus = lambda: bus
    monkeypatch.setitem(sys.modules, "dbus_next", fake_dbus)
    monkeypatch.setitem(sys.modules, "dbus_next.aio", fake_aio)
    return portal_module, bus


async def spin_until(predicate):
    for _ in range(30):
        if predicate():
            return
        await asyncio.sleep(0)
    assert predicate(), "асинхронный ответ портала не дошёл"


def test_global_shortcuts_proxy_does_not_introspect_unrelated_portal_interfaces(monkeypatch):
    portal_module, bus = install_portal(monkeypatch)

    async def unrelated_interface(_service, _path):
        raise RuntimeError("unrelated PowerProfileMonitor property has a hyphen")

    monkeypatch.setattr(bus, "introspect", unrelated_interface)
    published = []
    run = portal_module._PortalRun(
        {"toggle": "Ctrl+Alt+P"},
        lambda assigned, pending, error: published.append((assigned, pending, error)),
        lambda _action: None,
    )

    async def scenario():
        task = asyncio.create_task(run._run())
        await spin_until(lambda: bool(published) or task.done())
        if task.done():
            await task
        assert published[0] == ({"toggle": "Meta+P"}, False, "")
        bus.session.close()
        await task

    asyncio.run(scenario())


def test_partial_global_shortcuts_xml_is_accepted_by_dbus_next():
    from mediadl.watch import wayland_hotkeys

    introspection = pytest.importorskip("dbus_next.introspection")
    node = introspection.Node.parse(wayland_hotkeys._SHORTCUTS_XML)
    interfaces = {interface.name: interface for interface in node.interfaces}
    shortcuts = interfaces["org.freedesktop.portal.GlobalShortcuts"]
    assert {method.name for method in shortcuts.methods} == {
        "CreateSession", "BindShortcuts", "ListShortcuts",
    }
    assert {signal.name for signal in shortcuts.signals} == {
        "Activated", "Deactivated", "ShortcutsChanged",
    }


def test_portal_bind_partial_then_list_after_changed_and_activate_by_id(monkeypatch):
    portal_module, bus = install_portal(monkeypatch)
    published = []
    activated = []
    run = portal_module._PortalRun(
        {"toggle": "Ctrl+Alt+P", "volume_up": "Ctrl+Shift+Up"},
        lambda assigned, pending, error: published.append((assigned, pending, error)),
        activated.append,
    )

    async def scenario():
        task = asyncio.create_task(run._run())
        await spin_until(lambda: len(published) == 1)
        assert published[0] == ({"toggle": "Meta+P"}, False, "")
        assert len(bus.portal.bind_calls) == 1
        offered = dict(bus.portal.bind_calls[0])
        assert offered["toggle"]["preferred_trigger"].value == "CTRL+ALT+p"
        assert offered["volume_up"]["preferred_trigger"].value == "CTRL+SHIFT+Up"

        bus.portal.activated(bus.session_path, "toggle", 1, {})
        bus.portal.activated(bus.session_path, "volume_up", 2, {})
        bus.portal.activated("/other/session", "toggle", 3, {})
        assert activated == ["toggle"]

        bus.portal.changed(bus.session_path, [("toggle", {})])
        await spin_until(lambda: len(published) == 2)
        assert bus.portal.list_calls == 1
        assert published[1] == ({"volume_up": "Ctrl+Shift+Up"}, False, "")
        bus.portal.activated(bus.session_path, "toggle", 4, {})
        bus.portal.activated(bus.session_path, "volume_up", 5, {})
        assert activated == ["toggle", "volume_up"]

        bus.session.close()
        await task
        assert published[-1][0] == {}
        assert bus.disconnected
        assert any(call.member == "Close" and call.path == bus.session_path for call in bus.calls)

    asyncio.run(scenario())


def test_portal_denial_is_visible_and_session_is_closed(monkeypatch):
    portal_module, bus = install_portal(monkeypatch, bind_code=2)
    published = []
    run = portal_module._PortalRun(
        {"toggle": "Ctrl+Alt+P"},
        lambda assigned, pending, error: published.append((assigned, pending, error)),
        lambda _action: None,
    )

    run._thread_main()
    assert published and published[-1][0] == {}
    assert "разрешены" in published[-1][2]
    assert bus.disconnected
    assert any(call.member == "Close" for call in bus.calls)


def test_change_during_permission_dialog_is_refreshed_after_bind(monkeypatch):
    portal_module, bus = install_portal(monkeypatch, changed_during_bind=True)
    published = []
    run = portal_module._PortalRun(
        {"toggle": "Ctrl+Alt+P", "volume_up": "Ctrl+Shift+Up"},
        lambda assigned, _pending, _error: published.append(assigned),
        lambda _action: None,
    )

    async def scenario():
        task = asyncio.create_task(run._run())
        await spin_until(lambda: len(published) >= 2)
        assert published == [
            {"toggle": "Meta+P"},
            {"volume_up": "Ctrl+Shift+Up"},
        ]
        assert bus.portal.list_calls == 1
        bus.session.close()
        await task

    asyncio.run(scenario())


def test_cancel_closes_portal_session_and_disconnects_bus(monkeypatch):
    portal_module, bus = install_portal(monkeypatch)
    published = []
    run = portal_module._PortalRun(
        {"toggle": "Ctrl+Alt+P"},
        lambda assigned, _pending, _error: published.append(assigned),
        lambda _action: None,
    )

    async def scenario():
        task = asyncio.create_task(run._run())
        await spin_until(lambda: bool(published))
        run.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert bus.disconnected
        assert any(call.member == "Close" for call in bus.calls)

    asyncio.run(scenario())


def test_rebind_and_cancel_ignore_answers_from_previous_portal_session(monkeypatch):
    from mediadl.watch import wayland_hotkeys as portal_module

    class Run:
        instances: ClassVar[list[Run]] = []

        def __init__(self, bindings, publish, activate):
            self.bindings = bindings
            self.publish = publish
            self.activate = activate
            self.cancelled = False
            self.instances.append(self)

        def start(self):
            pass

        def cancel(self):
            self.cancelled = True

        @property
        def drained(self):
            # This session fake has no thread or D-Bus resources.
            return self.cancelled

    monkeypatch.setattr(portal_module, "_PortalRun", Run)
    QCoreApplication.instance() or QCoreApplication([])
    owner = portal_module.WaylandPortalHotkeys()
    maps = []
    actions = []
    owner.assignedChanged.connect(maps.append)
    owner.triggered.connect(actions.append)

    owner.register_all({"toggle": "Ctrl+Alt+P"})
    old = Run.instances[-1]
    assert owner.pending
    old.publish({"toggle": "Meta+P"}, False, "")
    assert maps == [{"toggle": "Meta+P"}]

    owner.register_all({"toggle": "Ctrl+Alt+F9"})
    new = Run.instances[-1]
    assert old.cancelled and new is not old
    old.publish({"toggle": "stale"}, False, "")
    old.activate("toggle")
    assert maps == [{"toggle": "Meta+P"}]
    assert actions == []
    new.publish({"toggle": "Ctrl+Alt+F9"}, False, "")
    new.activate("toggle")
    assert maps[-1] == {"toggle": "Ctrl+Alt+F9"}
    assert actions == ["toggle"]

    owner.unregister_all()
    assert new.cancelled
    new.activate("toggle")
    assert actions == ["toggle"]


def test_hotkey_manager_routes_wayland_to_portal_not_win32(monkeypatch):
    from mediadl.watch import hotkeys, wayland_hotkeys

    class Portal(QObject):
        triggered = Signal(str)
        assignedChanged = Signal(dict)
        rejected = Signal(str, str)

        def __init__(self, parent=None):
            super().__init__(parent)
            self.pending = False
            self.registered = []
            self.cancelled = 0

        def register_all(self, bindings):
            self.registered.append(bindings)

        def unregister_all(self):
            self.cancelled += 1

        def seal_shutdown(self):
            pass

        def begin_shutdown(self):
            self.unregister_all()

        @property
        def drained(self):
            return self.cancelled > 0

    monkeypatch.setattr(wayland_hotkeys, "WaylandPortalHotkeys", Portal)
    monkeypatch.setattr(hotkeys, "_is_wayland", lambda: True)
    monkeypatch.setattr(hotkeys, "_IS_WINDOWS", False)
    QCoreApplication.instance() or QCoreApplication([])
    manager = hotkeys.HotkeyManager()
    maps = []
    actions = []
    manager.assignedChanged.connect(maps.append)
    manager.triggered.connect(actions.append)

    assert manager.supported and manager.is_portal
    assert manager.register_all({"toggle": "Ctrl+Alt+P"}) == {}
    assert manager._portal.registered == [{"toggle": "Ctrl+Alt+P"}]
    manager._portal.assignedChanged.emit({"toggle": "Meta+P"})
    manager._portal.triggered.emit("toggle")
    assert maps == [{"toggle": "Meta+P"}]
    assert actions == ["toggle"]
    manager.shutdown()
    assert manager._portal.cancelled >= 1


def test_x11_without_portal_and_windows_keep_their_own_branches(monkeypatch):
    from mediadl.watch import hotkeys

    monkeypatch.setattr(hotkeys, "_is_wayland", lambda: False)
    monkeypatch.setattr(hotkeys, "_IS_WINDOWS", False)
    x11 = hotkeys.HotkeyManager()
    assert not x11.is_portal
    assert not x11.supported
    assert x11.register_all({"toggle": "Ctrl+Alt+P"}) == {}
    x11.shutdown()

    class NativeCall:
        def __init__(self):
            self.calls = []

        def __call__(self, *args):
            self.calls.append(args)
            return True

    register = NativeCall()
    unregister = NativeCall()
    monkeypatch.setattr(
        hotkeys.ctypes, "windll",
        SimpleNamespace(user32=SimpleNamespace(RegisterHotKey=register,
                                             UnregisterHotKey=unregister)),
        raising=False,
    )
    monkeypatch.setattr(hotkeys, "_IS_WINDOWS", True)
    windows = hotkeys.HotkeyManager()
    monkeypatch.setattr(windows, "install", lambda: None)
    pressed = []
    windows.triggered.connect(pressed.append)
    assert windows.supported and not windows.is_portal
    assert windows.register_all({"toggle": "Ctrl+Alt+P"}) == {"toggle": "Ctrl+Alt+P"}
    assert len(register.calls) == 1
    windows._on_hotkey(next(iter(windows._actions)))
    assert pressed == ["toggle"]
    windows.shutdown()
    assert len(unregister.calls) == 1


def test_playback_hints_follow_portal_reply_not_saved_preference():
    from mediadl.config.settings import AppSettings
    from mediadl.ui.controllers.playback_controller import PlaybackController

    controller = PlaybackController.__new__(PlaybackController)
    QObject.__init__(controller)
    controller._playback_closing = False
    controller._settings = AppSettings()
    controller._hotkeys_started = True
    controller._hotkeys = SimpleNamespace(is_portal=True, pending=False)
    controller._assigned_hotkeys = {}
    changes = []
    controller.overlayChanged.connect(lambda: changes.append(True))

    controller._on_hotkeys_assigned({"toggle": "Meta+P"})
    assert changes == [True]
    assert controller._assigned_hotkeys == {"toggle": "Meta+P"}
    assert any("Meta+P" in hint for hint in controller.hotkeyHints)
    assert any("клавиша не назначена" in hint for hint in controller.hotkeyHints)
