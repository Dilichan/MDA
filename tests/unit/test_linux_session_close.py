"""При завершении Plasma окно закрывается, обычный крестик живёт по настройке."""

from __future__ import annotations

import enum
import json
import sys
from types import SimpleNamespace
from typing import Any

import pytest
from PySide6.QtCore import QCoreApplication
from PySide6.QtQml import QJSEngine

from mediadl.services import linux_integration
from mediadl.ui.controllers import app_controller
from mediadl.utils.paths import qml_root


def _on_closing(ending: bool, action: str, tray_available: bool = True) -> dict:
    source = (qml_root() / "Main.qml").read_text(encoding="utf-8")
    start = source.index("onClosing: function(close) {") + len("onClosing: function(close) {")
    end = source.index("\n    }\n\n    Component.onCompleted", start)
    body = source[start:end]
    QCoreApplication.instance() or QCoreApplication([])
    engine = QJSEngine()
    script = (
        "var events = [];"
        "var close = {accepted: true};"
        "var window = { _quitting: false,"
        "  forceQuit: function() { events.push('quit'); },"
        "  hideToTray: function() { events.push('tray'); return "
        + json.dumps(tray_available)
        + "; } };"
        "var appController = { sessionEnding: function() {"
        "  events.push('session'); return "
        + json.dumps(ending)
        + "; } };"
        "var settingsController = { closeAction: "
        + json.dumps(action)
        + " };"
        "var closeDialog = { open: function() { events.push('dialog'); } };"
        "function handle(close) {"
        + body
        + "\n}"
        "handle(close);"
        "JSON.stringify({events: events, accepted: close.accepted});"
    )
    result = engine.evaluate(script)
    assert not result.isError(), result.toString()
    return json.loads(result.toString())


def test_plasma_logout_closes_without_tray_or_confirmation() -> None:
    for action in ("tray", "ask", "exit"):
        assert _on_closing(True, action) == {
            "events": ["session", "quit"], "accepted": True,
        }


def test_person_closing_window_keeps_the_selected_action() -> None:
    assert _on_closing(False, "tray") == {
        "events": ["session", "tray"], "accepted": False,
    }
    assert _on_closing(False, "ask") == {
        "events": ["session", "dialog"], "accepted": False,
    }
    assert _on_closing(False, "exit") == {
        "events": ["session", "quit"], "accepted": True,
    }
    assert _on_closing(False, "tray", tray_available=False) == {
        "events": ["session", "tray", "quit"], "accepted": True,
    }


def test_real_hide_to_tray_exits_when_tray_unavailable() -> None:
    source = (qml_root() / "Main.qml").read_text(encoding="utf-8")
    hide_start = source.index("function hideToTray() {") + len("function hideToTray() {")
    hide_end = source.index("\n    }\n\n    function restoreFromTray", hide_start)
    close_start = source.index("onClosing: function(close) {") + len(
        "onClosing: function(close) {"
    )
    close_end = source.index("\n    }\n\n    Component.onCompleted", close_start)
    QCoreApplication.instance() or QCoreApplication([])
    engine = QJSEngine()
    script = (
        "var events = []; var close = {accepted: true};"
        "var tray = {available: false};"
        "var window = {_quitting: false, _trayHintShown: false,"
        " hide: function() { events.push('hide'); },"
        " forceQuit: function() { events.push('quit'); }};"
        "function hideToTray() {" + source[hide_start:hide_end] + "\n}"
        "window.hideToTray = hideToTray;"
        "var appController = {sessionEnding: function() { return false; }};"
        "var settingsController = {closeAction: 'tray'};"
        "var closeDialog = {open: function() { events.push('dialog'); }};"
        "function onClosing(close) {" + source[close_start:close_end] + "\n}"
        "onClosing(close);"
        "JSON.stringify({events: events, accepted: close.accepted});"
    )
    result = engine.evaluate(script)
    assert not result.isError(), result.toString()
    assert json.loads(result.toString()) == {"events": ["quit"], "accepted": True}


def test_main_passes_live_tray_availability_to_lazy_settings_page() -> None:
    source = (qml_root() / "Main.qml").read_text(encoding="utf-8")
    settings_page = source.split('page: "SettingsPage"', 1)[1].split(
        'page: "ConverterPage"', 1
    )[0]
    assert "onLoaded:" in settings_page
    assert "item.trayAvailable = Qt.binding" in settings_page
    assert "tray.available" in settings_page
    assert "trayAvailable: tray.available" in source


class _CallMode(enum.Enum):
    """``QDBus.CallMode`` настоящего PySide6 6.9: те же члены и порядок."""

    NoBlock = 0
    Block = 1
    BlockWithGui = 2
    AutoDetect = 3


class _MessageType(enum.Enum):
    """``QDBusMessage.MessageType`` настоящего PySide6 6.9."""

    InvalidMessage = 0
    MethodCallMessage = 1
    ReplyMessage = 2
    ErrorMessage = 3
    SignalMessage = 4


def _fake_qtdbus(connection: Any, create: Any) -> SimpleNamespace:
    """``PySide6.QtDBus`` по договору настоящего модуля.

    У PySide6 перечисления — классы ``enum``: полное имя
    (``QDBus.CallMode.Block``) и плоское (``QDBus.Block``) дают один и тот
    же объект. Заглушка обязана знать оба: заглушки типов PySide6 на Linux
    знают только полные, а код до 13.10.2026 писал плоские.
    """

    class FakeMessage:
        MessageType = _MessageType
        createMethodCall = staticmethod(create)

    for member in _MessageType:
        setattr(FakeMessage, member.name, member)
    return SimpleNamespace(
        QDBus=SimpleNamespace(CallMode=_CallMode, **_CallMode.__members__),
        QDBusConnection=connection,
        QDBusMessage=FakeMessage,
    )


def test_the_fake_dbus_names_match_real_pyside() -> None:
    """Заглушка D-Bus повторяет настоящий PySide6 в тех именах, которыми пользуется код."""
    real = pytest.importorskip("PySide6.QtDBus")
    fake = _fake_qtdbus(SimpleNamespace(), lambda *_args: "request")
    for owner, kind, member in (
        ("QDBus", "CallMode", "Block"),
        ("QDBusMessage", "MessageType", "ReplyMessage"),
        ("QDBusMessage", "MessageType", "ErrorMessage"),
    ):
        for module in (real, fake):
            holder = getattr(module, owner)
            full = getattr(getattr(holder, kind), member)
            assert getattr(holder, member) is full, f"{module}: {owner}.{member}"
        real_kind = getattr(getattr(real, owner), kind)
        assert list(real_kind.__members__) == list(getattr(getattr(fake, owner), kind).__members__)


@pytest.mark.parametrize(
    ("values", "reply_type", "expected"),
    [
        ([True], _MessageType.ReplyMessage, True),
        ([False], _MessageType.ReplyMessage, False),
        ([1], _MessageType.ReplyMessage, False),
        (["true"], _MessageType.ReplyMessage, False),
        ([True, True], _MessageType.ReplyMessage, False),
        ([], _MessageType.ReplyMessage, False),
        ([True], _MessageType.ErrorMessage, False),
    ],
)
def test_kde_session_helper_accepts_only_one_boolean_true_reply(
    monkeypatch, values, reply_type, expected,
) -> None:
    calls = []

    def create(*args):
        calls.append(("method", args))
        return "request"

    class FakeBus:
        def isConnected(self):
            return True

        def call(self, message, mode, timeout):
            calls.append(("call", message, mode, timeout))
            return SimpleNamespace(type=lambda: reply_type, arguments=lambda: values)

    fake_dbus = _fake_qtdbus(SimpleNamespace(sessionBus=lambda: FakeBus()), create)
    monkeypatch.setitem(sys.modules, "PySide6.QtDBus", fake_dbus)
    monkeypatch.setattr(linux_integration.sys, "platform", "linux")

    assert linux_integration.desktop_session_ending() is expected
    assert calls == [
        ("method", (
            "org.kde.ksmserver", "/KSMServer",
            "org.kde.KSMServerInterface", "isShuttingDown",
        )),
        ("call", "request", _CallMode.Block, 250),
    ]


def test_kde_session_helper_fails_open_when_bus_is_missing_or_times_out(monkeypatch) -> None:
    class MissingBus:
        def isConnected(self):
            return False

    class TimeoutBus:
        def isConnected(self):
            return True

        def call(self, _message, _mode, _timeout):
            raise RuntimeError("D-Bus timeout")

    connection = SimpleNamespace(sessionBus=lambda: MissingBus())
    fake_dbus = _fake_qtdbus(connection, lambda *_args: "request")
    monkeypatch.setitem(sys.modules, "PySide6.QtDBus", fake_dbus)
    monkeypatch.setattr(linux_integration.sys, "platform", "linux")
    assert linux_integration.desktop_session_ending() is False

    connection.sessionBus = lambda: TimeoutBus()
    assert linux_integration.desktop_session_ending() is False

    monkeypatch.setattr(linux_integration.sys, "platform", "win32")
    assert linux_integration.desktop_session_ending() is False


def test_app_controller_uses_qt_session_then_kde_helper(monkeypatch) -> None:
    checked = []

    class FakeGuiApplication:
        saving = False

        @classmethod
        def instance(cls):
            return cls()

        def isSavingSession(self):
            return self.saving

    monkeypatch.setattr(app_controller, "QGuiApplication", FakeGuiApplication)
    monkeypatch.setattr(
        app_controller.linux_integration, "desktop_session_ending",
        lambda: checked.append(True) or True,
    )
    FakeGuiApplication.saving = True
    assert app_controller.AppController.sessionEnding(None) is True
    assert checked == []

    FakeGuiApplication.saving = False
    assert app_controller.AppController.sessionEnding(None) is True
    assert checked == [True]
