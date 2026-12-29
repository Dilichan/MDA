"""GlobalShortcuts portal for Plasma Wayland.

The portal owns the bindings. Its reply (and later ShortcutsChanged signal),
not the preferred keys saved in MDA, is the source of displayed shortcuts.
An asyncio D-Bus connection lives in a short-lived worker thread so the
permission dialog never blocks Qt's event loop.
"""

from __future__ import annotations

import asyncio
import logging
import secrets
import threading
from collections.abc import Callable
from contextlib import suppress
from typing import Any

from PySide6.QtCore import QObject, QTimer, Signal

from mediadl.config.defaults import HOTKEY_ACTIONS
from mediadl.watch.hotkeys import HotkeyError, parse_hotkey

log = logging.getLogger(__name__)

_SERVICE = "org.freedesktop.portal.Desktop"
_DESKTOP = "/org/freedesktop/portal/desktop"
_SHORTCUTS = "org.freedesktop.portal.GlobalShortcuts"
_REQUEST_XML = """<node><interface name="org.freedesktop.portal.Request">
  <signal name="Response"><arg type="u"/><arg type="a{sv}"/></signal>
</interface></node>"""
_SESSION_XML = """<node><interface name="org.freedesktop.portal.Session">
  <method name="Close"/><signal name="Closed"><arg type="a{sv}"/></signal>
</interface></node>"""
# Только нужный интерфейс, как он описан xdg-desktop-portal 1.20 на Steam Deck.
# Интроспекция всего объекта портала приносит и PowerProfileMonitor со
# свойством `power-saver-enabled`: dbus-next не принимает дефис в имени и
# бросал InvalidMemberNameError, глобальные клавиши не работали вовсе.
_SHORTCUTS_XML = """<node><interface name="org.freedesktop.portal.GlobalShortcuts">
  <method name="CreateSession">
    <arg type="a{sv}" name="options" direction="in"/>
    <arg type="o" name="handle" direction="out"/>
  </method>
  <method name="BindShortcuts">
    <arg type="o" name="session_handle" direction="in"/>
    <arg type="a(sa{sv})" name="shortcuts" direction="in"/>
    <arg type="s" name="parent_window" direction="in"/>
    <arg type="a{sv}" name="options" direction="in"/>
    <arg type="o" name="request_handle" direction="out"/>
  </method>
  <method name="ListShortcuts">
    <arg type="o" name="session_handle" direction="in"/>
    <arg type="a{sv}" name="options" direction="in"/>
    <arg type="o" name="request_handle" direction="out"/>
  </method>
  <signal name="Activated">
    <arg type="o" name="session_handle"/><arg type="s" name="shortcut_id"/>
    <arg type="t" name="timestamp"/><arg type="a{sv}" name="options"/>
  </signal>
  <signal name="Deactivated">
    <arg type="o" name="session_handle"/><arg type="s" name="shortcut_id"/>
    <arg type="t" name="timestamp"/><arg type="a{sv}" name="options"/>
  </signal>
  <signal name="ShortcutsChanged">
    <arg type="o" name="session_handle"/><arg type="a(sa{sv})" name="shortcuts"/>
  </signal>
  <property type="u" name="version" access="read"/>
</interface></node>"""

_KEY_NAMES = {
    "space": "space", "пробел": "space", "enter": "Return", "return": "Return",
    "tab": "Tab", "esc": "Escape", "escape": "Escape", "backspace": "BackSpace",
    "delete": "Delete", "del": "Delete", "insert": "Insert", "home": "Home",
    "end": "End", "pageup": "Prior", "pagedown": "Next", "left": "Left",
    "right": "Right", "up": "Up", "down": "Down", "plus": "plus",
    "minus": "minus", "comma": "comma", "period": "period",
}


def preferred_trigger(combination: str) -> str:
    """Convert MDA's validated key notation to the XDG shortcut notation."""
    parse_hotkey(combination)
    parts = [part.strip().lower() for part in combination.replace("-", "+").split("+")]
    modifiers = {"ctrl": "CTRL", "control": "CTRL", "alt": "ALT", "shift": "SHIFT",
                 "win": "LOGO", "meta": "LOGO"}
    keys = [part for part in parts if part and part not in modifiers]
    key = keys[0]
    if key.startswith("f") and key[1:].isdigit():
        xkb = key.upper()
    else:
        xkb = _KEY_NAMES.get(key, key.lower() if len(key) == 1 else key)
    return "+".join([*(modifiers[part] for part in parts if part in modifiers), xkb])


def _bound_shortcuts(value: Any, allowed: set[str]) -> dict[str, str]:
    """Only expose IDs actually returned by this session's portal reply."""
    result: dict[str, str] = {}
    if not isinstance(value, (list, tuple)):
        return result
    for item in value:
        if not isinstance(item, (list, tuple)) or len(item) != 2:
            continue
        action, properties = item
        if not isinstance(action, str) or action not in allowed or not isinstance(properties, dict):
            continue
        trigger = properties.get("trigger_description")
        description = getattr(trigger, "value", "")
        result[action] = description if isinstance(description, str) and description else "Назначено в системе"
    return result


class _PortalRun:
    """One D-Bus session. Cancelling it closes the session and its bus."""

    def __init__(
        self,
        bindings: dict[str, str],
        publish: Callable[[dict[str, str], bool, str], None],
        activate: Callable[[str], None],
    ) -> None:
        self.bindings = bindings
        self.publish = publish
        self.activate = activate
        self._stopped = threading.Event()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._task: asyncio.Task[None] | None = None
        self._thread = threading.Thread(target=self._thread_main, name="mda-portal-hotkeys", daemon=True)

    def start(self) -> None:
        self._thread.start()

    def cancel(self) -> None:
        self._stopped.set()
        if self._loop is not None and self._task is not None:
            with suppress(RuntimeError):
                self._loop.call_soon_threadsafe(self._task.cancel)

    @property
    def drained(self) -> bool:
        return not self._thread.is_alive()

    def _thread_main(self) -> None:
        try:
            asyncio.run(self._run())
        except asyncio.CancelledError:
            pass
        except PermissionError:
            self.publish({}, False, "Глобальные клавиши не разрешены в Plasma Wayland.")
        except Exception as exc:
            log.warning("GlobalShortcuts portal failed: %s", type(exc).__name__)
            self.publish({}, False, "Глобальные клавиши Wayland недоступны. Проверьте портал Plasma.")

    async def _run(self) -> None:
        from dbus_next import Message, MessageType, Variant
        from dbus_next.aio import MessageBus

        self._loop = asyncio.get_running_loop()
        self._task = asyncio.current_task()
        if self._stopped.is_set():
            return
        bus = await MessageBus().connect()
        session_path = ""
        try:
            # A host AppImage is not sandboxed. On portal versions with the
            # host registry, identify the installed mda.desktop before any
            # portal call; older versions may infer the ID from the cgroup.
            registration = Message(
                destination=_SERVICE, path=_DESKTOP,
                interface="org.freedesktop.host.portal.Registry", member="Register",
                signature="sa{sv}", body=["mda", {}],
            )
            try:
                reply = await asyncio.wait_for(bus.call(registration), timeout=5)
                if reply is None or reply.message_type == MessageType.ERROR:
                    log.debug("Host portal registry unavailable; using desktop detection")
            except Exception:
                log.debug("Host portal registry unavailable; using desktop detection")
            # Методы `call_*` и сигналы `on_*` dbus-next создаёт по описанию
            # интерфейса во время работы, заглушкам типов они неизвестны.
            portal: Any = bus.get_proxy_object(
                _SERVICE, _DESKTOP, _SHORTCUTS_XML  # type: ignore[arg-type]
            ).get_interface(_SHORTCUTS)
            if not bus.unique_name:
                raise RuntimeError("D-Bus assigned no unique name")
            sender = bus.unique_name.lstrip(":").replace(".", "_")

            async def request(call: Callable[[dict[str, Any]], Any]) -> dict[str, Any]:
                token = f"mda_{secrets.token_hex(12)}"
                path = f"{_DESKTOP}/request/{sender}/{token}"
                # XML-описание dbus-next разбирает сам; заглушка типов ждёт
                # только готовый `Node`.
                proxy = bus.get_proxy_object(_SERVICE, path, _REQUEST_XML)  # type: ignore[arg-type]
                interface: Any = proxy.get_interface("org.freedesktop.portal.Request")
                future: asyncio.Future[tuple[int, dict[str, Any]]] = self._loop.create_future()  # type: ignore[union-attr]

                def on_response(code: int, results: dict[str, Any]) -> None:
                    if not future.done():
                        future.set_result((code, results))

                interface.on_response(on_response)
                try:
                    returned_path = await call({"handle_token": Variant("s", token)})
                    if returned_path != path:
                        raise RuntimeError("portal returned an unexpected request path")
                    code, results = await asyncio.wait_for(future, timeout=180)
                    if code != 0:
                        raise PermissionError("portal request denied")
                    return results
                finally:
                    interface.off_response(on_response)

            async def create(options: dict[str, Any]) -> str:
                options["session_handle_token"] = Variant("s", f"mda_{secrets.token_hex(12)}")
                return await portal.call_create_session(options)

            created = await request(create)
            handle = created.get("session_handle")
            session_path = getattr(handle, "value", "")
            if not isinstance(session_path, str) or not session_path.startswith(_DESKTOP + "/session/"):
                raise RuntimeError("portal returned no session")

            session: Any = bus.get_proxy_object(
                _SERVICE, session_path, _SESSION_XML  # type: ignore[arg-type]
            ).get_interface(
                "org.freedesktop.portal.Session"
            )
            closed = asyncio.Event()
            session.on_closed(lambda _details: closed.set())
            allowed = set(self.bindings)
            assigned: dict[str, str] = {}
            binding_finished = False
            change_pending = False
            refresh_task: asyncio.Task[None] | None = None

            def on_activated(handle: str, action: str, _time: int, _options: dict[str, Any]) -> None:
                if handle == session_path and action in assigned:
                    self.activate(action)

            async def refresh() -> None:
                nonlocal assigned
                try:
                    async def list_shortcuts(options: dict[str, Any]) -> str:
                        return await portal.call_list_shortcuts(session_path, options)

                    listed = await request(list_shortcuts)
                    value = listed.get("shortcuts")
                    assigned = _bound_shortcuts(getattr(value, "value", value), allowed)
                    self.publish(assigned, False, "")
                except asyncio.CancelledError:
                    raise
                except Exception:
                    assigned = {}
                    self.publish({}, False, "Не удалось обновить глобальные клавиши Wayland.")

            async def refresh_loop() -> None:
                nonlocal change_pending
                while change_pending:
                    change_pending = False
                    await refresh()

            def on_changed(handle: str, _shortcuts: Any) -> None:
                nonlocal change_pending, refresh_task
                if handle != session_path:
                    return
                change_pending = True
                if binding_finished and (refresh_task is None or refresh_task.done()):
                    # This signal may contain only changed IDs. ListShortcuts
                    # returns the complete current set, including removals.
                    refresh_task = asyncio.create_task(refresh_loop())

            portal.on_activated(on_activated)
            portal.on_shortcuts_changed(on_changed)
            labels = {action: label for action, _field, label, _short in HOTKEY_ACTIONS}
            shortcuts = [
                [action, {
                    "description": Variant("s", labels.get(action, action)),
                    "preferred_trigger": Variant("s", preferred_trigger(combination)),
                }]
                for action, combination in self.bindings.items()
            ]

            async def bind(options: dict[str, Any]) -> str:
                return await portal.call_bind_shortcuts(session_path, shortcuts, "", options)

            bound = await request(bind)
            value = bound.get("shortcuts")
            assigned = _bound_shortcuts(getattr(value, "value", value), allowed)
            self.publish(assigned, False, "")
            binding_finished = True
            if change_pending:
                refresh_task = asyncio.create_task(refresh_loop())
            await closed.wait()
            self.publish({}, False, "Сеанс глобальных клавиш Wayland завершён.")
        finally:
            if session_path:
                try:
                    message = Message(destination=_SERVICE, path=session_path,
                                      interface="org.freedesktop.portal.Session", member="Close")
                    reply = await asyncio.wait_for(bus.call(message), timeout=3)
                    if reply is not None and reply.message_type == MessageType.ERROR:
                        log.debug("GlobalShortcuts session already closed")
                except Exception:
                    pass
            bus.disconnect()


class WaylandPortalHotkeys(QObject):
    """Qt-facing owner of the asynchronous Wayland portal session."""

    triggered = Signal(str)
    assignedChanged = Signal(dict)
    rejected = Signal(str, str)

    def __init__(self, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._generation = 0
        self._run: _PortalRun | None = None
        self._retired: list[_PortalRun] = []
        self._closing = False
        self._shutdown_started = False
        self._pending_bindings: dict[str, str] | None = None
        self._retire_timer = QTimer(self)
        self._retire_timer.setInterval(25)
        self._retire_timer.timeout.connect(self._start_pending)
        self.pending = False

    def register_all(self, bindings: dict[str, str]) -> None:
        if self._closing:
            return
        self.unregister_all()
        valid: dict[str, str] = {}
        for action, combination in bindings.items():
            if not combination.strip():
                continue
            try:
                preferred_trigger(combination)
            except HotkeyError as exc:
                self.rejected.emit(action, str(exc))
            else:
                valid[action] = combination
        if not valid:
            return
        self.pending = True
        if self._retired:
            # A portal can spend time closing D-Bus after cancellation. Keep
            # one latest binding request, without creating more live threads.
            self._pending_bindings = valid
            self._retire_timer.start()
            return
        generation = self._generation

        def publish(assigned: dict[str, str], pending: bool, error: str) -> None:
            if generation != self._generation:
                return
            self.pending = pending
            self.assignedChanged.emit(assigned)
            if error:
                self.rejected.emit("portal", error)

        def activate(action: str) -> None:
            if generation == self._generation:
                self.triggered.emit(action)

        self._run = _PortalRun(valid, publish, activate)
        self._run.start()

    def unregister_all(self) -> None:
        self._generation += 1
        self._pending_bindings = None
        self._retire_timer.stop()
        if self._run is not None:
            self._run.cancel()
            self._retired.append(self._run)
            self._run = None
        self._retired = [run for run in self._retired if not run.drained]
        self.pending = False
        if self._retired:
            self._retire_timer.start()

    def _start_pending(self) -> None:
        self._retired = [run for run in self._retired if not run.drained]
        if self._retired:
            return
        bindings = self._pending_bindings
        self._retire_timer.stop()
        if bindings is not None and not self._closing:
            self.register_all(bindings)

    @property
    def drained(self) -> bool:
        self._retired = [run for run in self._retired if not run.drained]
        if not self._retired and self._pending_bindings is None:
            self._retire_timer.stop()
        return (self._closing and self._run is None and not self._retired
                and self._pending_bindings is None)

    def seal_shutdown(self) -> None:
        self._closing = True

    def begin_shutdown(self) -> None:
        if self._shutdown_started:
            return
        self.seal_shutdown()
        self._shutdown_started = True
        self.unregister_all()

    def shutdown(self) -> None:
        self.begin_shutdown()
