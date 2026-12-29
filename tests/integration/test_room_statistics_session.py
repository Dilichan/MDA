"""Exact physical reports, scoped HTTP evidence and hidden durable dashboard.

The player adapters, room lease, optional HTTP owner and SQLite writer are real.
The HTTP peer is controlled at QNetworkReply, and no native player is launched.
"""

from __future__ import annotations

import json
import logging
import os
import threading
from types import SimpleNamespace

import pytest

from tests.unit.room_client_state import joined_room, transport_ready
from tests.unit.test_analytics_transport import Manager, operation_capability
from tests.unit.test_room_statistics import room_summary
from tests.unit.test_watch_controller_lifecycle import FakeSession, make_controller


def _cards(snapshot):
    return {row["title"]: row for group in snapshot["groups"] if group["id"] == 2 for row in group["cards"]}


def _room_owner(monkeypatch, settings):
    from mediadl.config.settings import ServerEntry

    settings.advanced.log_level = "INFO"
    settings.watch.servers = [ServerEntry(id="secure", name="Private server", url="wss://offline.invalid/ws"),
                              ServerEntry(id="plain", name="Open server", url="ws://offline.invalid/ws")]
    settings.watch.current_server = "secure"
    owner = make_controller(monkeypatch, settings)
    assert hasattr(owner, "setAnalyticsConsent"), "baseline has no scoped room analytics owner"
    return owner


def _connected(owner, *, code="ACD-34F"):
    room = owner._room
    transport_ready(room)
    joined_room(room, code)
    room._server_url = owner._settings.watch.servers[0].url
    room._fingerprint = ""
    room._peer_id = "own-peer"
    room._server_epoch = "server-epoch"
    room._source_revision = 7
    room._playback_revision = 8
    return room


def test_scoped_optin_is_secure_distinct_and_revoked_by_destination_changes(settings, monkeypatch, qtbot):
    owner = _room_owner(monkeypatch, settings)
    calls = []
    monkeypatch.setattr(owner._room, "set_analytics_consent", lambda enabled, pseudonym="": calls.append((enabled, pseudonym)))
    try:
        room = _connected(owner)
        secure, plain = settings.watch.servers
        assert not any(row["analyticsConsent"] for row in owner.servers)
        owner.setAnalyticsConsent("plain", True)
        assert not plain.analytics_consent
        secure.diagnostics_consent = True
        assert not owner.servers[0]["analyticsConsent"], "diagnostics implicitly enabled viewing correlation"
        owner.setAnalyticsConsent("secure", True)
        assert owner.servers[0]["analyticsConsent"] and calls[-1] == (True, "")
        binding = secure.analytics_destination
        assert len(binding) == 64 and "offline" not in binding
        owner.setAnalyticsPseudonym("secure", "  Optional name  ")
        assert secure.analytics_pseudonym == "Optional name" and calls[-1] == (True, "Optional name")
        owner.setAnalyticsPseudonym("secure", "x" * 65)
        assert secure.analytics_pseudonym == "Optional name"
        owner.setAnalyticsPseudonym("secure", "bad\nname")
        assert secure.analytics_pseudonym == "Optional name"
        for field, changed in (("url", "wss://other.invalid/ws"), ("fingerprint", "b" * 64)):
            previous = getattr(secure, field)
            setattr(secure, field, changed)
            owner.refreshAnalyticsConsent()
            assert not owner.servers[0]["analyticsConsent"] and calls[-1][0] is False
            setattr(secure, field, previous)
            owner.refreshAnalyticsConsent()
        settings.advanced.log_level = "WARNING"
        owner.refreshAnalyticsConsent()
        assert calls[-1][0] is False
        assert owner.servers[0]["analyticsConsent"], "log level erased the saved explicit preference"
        settings.advanced.log_level = "DEBUG"
        owner.refreshAnalyticsConsent()
        assert calls[-1] == (True, "Optional name")
        secure.url = "wss://new-consented-owner.invalid/ws"
        owner.setAnalyticsConsent("secure", True)
        assert secure.analytics_pseudonym == "", "explicit consent for a new owner silently transferred the former pseudonym"
        assert secure.analytics_destination != binding and calls[-1] == (False, "")
        room._server_url = secure.url
        owner.refreshAnalyticsConsent()
        assert calls[-1] == (True, "")
        room._server_url = plain.url
        owner.refreshAnalyticsConsent()
        assert calls[-1][0] is False
        owner.setAnalyticsConsent("secure", False)
        assert not secure.analytics_consent and secure.analytics_pseudonym == "" and secure.analytics_destination == ""
    finally:
        owner.shutdown()
        qtbot.waitUntil(lambda: owner.drained, timeout=5000)


@pytest.mark.parametrize("backend", ["native", "browser"])
def test_actual_reports_exact_load_revoke_and_room_switch_share_one_hidden_archive(
    settings, monkeypatch, qtbot, tmp_path, backend, record_property,
):
    from mediadl.services.statistics import ArchiveHandler
    from mediadl.ui.controllers import playback_controller, statistics_controller, watch_controller
    from mediadl.watch import browser_player, player_proxy
    from mediadl.watch import player_ipc as ipc

    root = logging.getLogger()
    monkeypatch.setattr(root, "level", logging.INFO)
    clock = SimpleNamespace(value=1000.0)
    deterministic = SimpleNamespace(monotonic=lambda: clock.value,
                                    monotonic_ns=lambda: int(clock.value * 1_000_000_000))
    monkeypatch.setattr(watch_controller, "time", deterministic)
    module = player_proxy if backend == "native" else browser_player
    monkeypatch.setattr(module, "time", deterministic)
    owner = _room_owner(monkeypatch, settings)
    archive = ArchiveHandler(tmp_path / "shared-room-archive.sqlite", interval_seconds=.01, track_activity=False)
    root.addHandler(archive)
    page = None
    player = module.PlayerProcess() if backend == "native" else module.BrowserPlayer()
    if backend == "native":
        monkeypatch.setattr(player, "start", lambda: True)
        player._authorised = True
    reads = []
    original_snapshot = archive.snapshot

    def read_archive():
        reads.append(("archive", threading.get_ident()))
        return original_snapshot()

    monkeypatch.setattr(archive, "snapshot", read_archive)

    class Repository:
        def snapshot(self):
            reads.append(("history", threading.get_ident()))
            return {"downloads": 0, "bytes": 0, "duration": 0, "audio": 0, "days": []}

    page = statistics_controller.StatisticsController(settings, archive=archive, repository=Repository())
    transport = owner._room._room_analytics
    manager = Manager(transport)
    transport._manager = manager
    timeline = []

    def checkpoint(label):
        timeline.append({"step": label, "lease": owner._room.analytics_lease,
                         "intervals": len(intervals()), "writer_alive": archive._thread.is_alive()})

    def intervals():
        return [json.loads(raw)["intervals"][0] for request, raw, _reply in manager.requests
                if request.url().path().endswith("/intervals")]

    def report(position, **fields):
        clock.value += 1
        values = {"position": position, "duration": 100, "ready": True, "paused": False,
                  "buffering": False, "seeking": False, "seekable": True, **fields}
        if backend == "native":
            player._handle({"t": ipc.STATE, ipc.APPLIED_NUMBER: player._commands,
                            "sample_mono_ms": int(clock.value * 1000), **values})
        else:
            player.accept_report({"sourceRevision": player._source_revision,
                                  "command": player._command, **values})

    def confirmed_summary(sequence=1, active=0, together=0):
        return room_summary(scope="server-room-instance", sequence=sequence, active_ms=active, together_ms=together)

    def consent_ack(enabled=True):
        manager.last.complete({"schema": 1, "enabled": enabled, "generation": transport._consent_sequence})
        if enabled:
            manager.last.complete(confirmed_summary(10, 2000, 1000))

    try:
        room = _connected(owner)
        room.clock.observe(sent_at_ms=1_000_000, server_ms=1_990_000, received_at_ms=1_000_000)
        owner.setAnalyticsConsent("secure", True)
        transport.configure(room.server_url, "temporary-local-bearer", "")
        manager.last.complete(operation_capability())
        consent_ack()
        assert room.analytics_ready
        owner._player = player
        owner._player_events = playback_controller._PlayerEvents(owner, player)
        monkeypatch.setattr(owner, "_sync_overlay", lambda: None)
        monkeypatch.setattr(owner, "_sync_pause_auto_hide", lambda: None)
        session = FakeSession(room, player)
        owner._session = session
        session.anchor.update({"position": 0, "at_mono_ms": 1_990_000, "paused": False})
        logical = "https://media.invalid/current.mp4"
        session.source_url = logical
        old, current = tmp_path / "old-private.mp4", tmp_path / "new-private.mp4"
        old.write_bytes(b"old deterministic accepted state")
        current.write_bytes(b"new deterministic accepted state")
        owner._copy.path = str(old)
        owner._copy._source_url = "https://media.invalid/old.mp4"
        assert owner._load_analytics_media(str(old), content_id="1" * 64, kind="url")
        room.set_loaded_revision(7)  # Protocol readiness is deliberately earlier than LOAD.
        for position in (0, 1, 2):
            report(position)
        owner._room_motion.flush()
        assert not intervals(), "old physical reports were credited to the promised new revision"
        checkpoint("early-loaded-revision")
        owner._copy.path, owner._copy._source_url = str(current), logical
        real_load = player.load

        def source_changed_during_load(*args):
            real_load(*args)
            room._source_revision = 8

        monkeypatch.setattr(player, "load", source_changed_during_load)
        assert owner._load_analytics_media(str(current), content_id="2" * 64, kind="url")
        for position in (0, 1):
            report(position)
        owner._room_motion.flush()
        assert not intervals(), "a reentrant source change inherited the previous LOAD's room revision"
        monkeypatch.setattr(player, "load", real_load)
        room._source_revision = 7
        assert owner._load_analytics_media(str(current), content_id="2" * 64, kind="url")
        for position in (0, 1, 2):
            report(position)
        assert owner._room_motion.flush() and len(intervals()) == 1
        first = intervals()[0]
        assert first["source_revision"] == 7 and first["playback_revision"] == 8
        assert first["end_ms"] - first["start_ms"] == 2000
        assert first["end_ms"] == int(clock.value * 1000) + 990_000
        manager.last.complete(confirmed_summary(11, 2000, 1000))
        assert archive.drain(5)
        assert not reads and not page.busy, "hidden dashboard performed SQL during accepted reports"
        checkpoint("exact-load")
        for position in (3, 4):
            report(position)
        assert owner._room_motion.flush()
        held = manager.last
        owner.setAnalyticsConsent("secure", False)
        assert held.aborts == 1 and owner._room_motion.pending_seconds == 0
        held.complete(confirmed_summary(12, 4000, 3000))
        consent_ack(False)
        assert archive.drain(5)
        assert original_snapshot()["confirmed_rooms"]["counters"]["active_ms"] == 2000
        checkpoint("revoked-late-http")
        owner.setAnalyticsConsent("secure", True)
        consent_ack()
        for position in (20, 21):
            report(position)
        assert owner._room_motion.flush()
        assert intervals()[-1]["end_ms"] - intervals()[-1]["start_ms"] == 1000
        manager.last.complete(confirmed_summary(13, 3000, 1500))
        before = len(intervals())
        # A direct backend reload is a new physical generation. An old owner
        # binding and a room loaded_revision cannot authorize its reports.
        player.load(str(current))
        for position in (30, 31):
            report(position)
        owner._room_motion.flush()
        assert len(intervals()) == before
        assert owner._load_analytics_media(str(current), content_id="2" * 64, kind="url")
        for position in (40, 41):
            report(position)
        owner._room_motion.flush()
        assert len(intervals()) == before + 1
        manager.last.complete(confirmed_summary(14, 4000, 2000))
        checkpoint("new-physical-generation")
        report(42)
        assert owner._room_motion.pending_seconds == 1
        def patch_suspend():
            pass
        monkeypatch.setattr(session, "system_suspend", patch_suspend, raising=False)
        monkeypatch.setattr(session, "system_resume", patch_suspend, raising=False)
        owner.system_suspend()
        assert owner._room_motion.pending_seconds == 0 and not room.analytics_ready
        report(43)
        owner._room_motion.flush()
        assert len(intervals()) == before + 1, "sleep uploaded an unconfirmed pending tail"
        checkpoint("sleep-discards-unsent-tail")
        owner.system_resume()
        room._reconnect_timer.stop()  # The controlled peer supplies the next accepted lease.
        room = _connected(owner)
        room.clock.observe(sent_at_ms=int(clock.value * 1000), server_ms=int(clock.value * 1000) + 990_000,
                           received_at_ms=int(clock.value * 1000))
        if backend == "native":
            player._authorised = True
        owner.refreshAnalyticsConsent()
        transport.configure(room.server_url, "temporary-resumed-bearer", "")
        manager.last.complete(operation_capability())
        consent_ack()
        for position in (50, 51):
            report(position)
        owner._room_motion.flush()
        assert len(intervals()) == before + 2
        assert intervals()[-1]["end_ms"] - intervals()[-1]["start_ms"] == 1000
        manager.last.complete(confirmed_summary(15, 5000, 2500))
        checkpoint("fresh-confirmed-resume")
        # New membership cannot inherit physical proof from a different room,
        # including when the room happens to use exactly the same source URL.
        joined_room(room, "DEF-67H")
        room._membership.generation += 1
        for position in (52, 53):
            report(position)
        owner._room_motion.flush()
        assert len(intervals()) == before + 2
        checkpoint("room-changed-same-source")
        settings.advanced.log_level = "WARNING"
        monkeypatch.setattr(root, "level", logging.WARNING)
        owner.refreshAnalyticsConsent()
        for position in (54, 55):
            report(position)
        owner._room_motion.flush()
        assert len(intervals()) == before + 2
        assert not reads
        assert archive.drain(5)
        page.setPresented(True)
        qtbot.waitUntil(lambda: not page.busy, timeout=5000)
        assert reads and all(thread_id != threading.get_ident() for _name, thread_id in reads)
        assert page.snapshot["archive"]["confirmed_rooms"]["counters"]["active_ms"] == 5000
        assert _cards(page.snapshot)["Подтверждено вместе"]["enabled"] is False
        read_count = len(reads)
        page.setPresented(False)
        page.refresh()
        settings.advanced.log_level = "DEBUG"
        page.updatePresentation()
        assert len(reads) == read_count and not page.busy
        record_property("room_statistics_timeline", json.dumps(timeline))
    finally:
        if page is not None:
            page.shutdown()
            qtbot.waitUntil(lambda: page._jobs.idle, timeout=5000)
        owner.shutdown()
        qtbot.waitUntil(lambda: owner.drained, timeout=5000)
        player.stop()
        archive.close()
        root.removeHandler(archive)
        assert archive.drained


@pytest.mark.parametrize("boundary", ["membership", "transport", "room", "peer"])
def test_queued_summary_from_retired_local_lease_cannot_reach_durable_archive(
    settings, monkeypatch, qtbot, tmp_path, boundary,
):
    from PySide6.QtCore import QCoreApplication, QEvent, Qt

    from mediadl.services.statistics import ArchiveHandler

    root = logging.getLogger()
    monkeypatch.setattr(root, "level", logging.INFO)
    owner = _room_owner(monkeypatch, settings)
    archive = ArchiveHandler(tmp_path / "queued-lease.sqlite", interval_seconds=.01, track_activity=False)
    root.addHandler(archive)
    try:
        room = _connected(owner)
        owner.setAnalyticsConsent("secure", True)
        transport = room._room_analytics
        transport._available = transport._consented = True
        room.analyticsChanged.disconnect(owner._on_room_analytics)
        room.analyticsChanged.connect(owner._on_room_analytics, Qt.ConnectionType.QueuedConnection)
        captured = []
        room.analyticsChanged.connect(captured.append)
        old = room_summary(active_ms=600_000, together_ms=600_000)
        transport.changed.emit(old)
        assert captured and tuple(captured[-1]["local_lease"]) == room.analytics_lease
        if boundary == "membership":
            room._membership.generation += 1
        elif boundary == "transport":
            room._transport_generation += 1
        elif boundary == "room":
            room._room_code = "DEF-67H"
        else:
            room._peer_id = "different-peer"
        QCoreApplication.sendPostedEvents(None, QEvent.Type.MetaCall)
        assert archive.drain(5)
        assert archive.snapshot().get("confirmed_rooms", {}).get("scopes", 0) == 0
        assert not any(row["id"] == "A17" for row in archive.pending_notifications())
        transport.changed.emit(room_summary(scope="fresh", active_ms=1000, together_ms=500))
        QCoreApplication.sendPostedEvents(None, QEvent.Type.MetaCall)
        assert archive.drain(5)
        assert archive.snapshot()["confirmed_rooms"]["counters"]["active_ms"] == 1000
        old["active_ms"] = 999_000_000
        assert captured[0]["active_ms"] == 600_000, "RoomClient forwarded a mutable external snapshot"
    finally:
        owner.shutdown()
        qtbot.waitUntil(lambda: owner.drained, timeout=5000)
        archive.close()
        root.removeHandler(archive)
        assert archive.drained


@pytest.mark.parametrize("saved_inbox", [False, True], ids=["new-database", "saved-unacknowledged-award"])
def test_notifications_during_initial_sqlite_schema_commit_are_empty_then_publish_real_award(
    tmp_path, monkeypatch, saved_inbox,
):
    import sqlite3

    from mediadl.services import statistics

    monkeypatch.setattr(logging.getLogger(), "level", logging.INFO)
    path = tmp_path / "initial-schema.sqlite"
    if saved_inbox:
        previous = statistics.ArchiveHandler(path, interval_seconds=.01, track_activity=False)
        try:
            assert previous.record_feature("cache_hit", 1, event_id="b" * 32)
            assert previous.drain(5)
        finally:
            previous.close()
            assert previous.drained
    connected, release = threading.Event(), threading.Event()
    native_connect = sqlite3.connect

    def hold_worker_connection(database, *args, **kwargs):
        connection = native_connect(database, *args, **kwargs)
        if (threading.current_thread().name == "mda-statistics" and str(database) == str(path)):
            connected.set()  # Real file exists, but no schema has committed.
            assert release.wait(5), "test did not release its SQLite initializer"
        return connection

    monkeypatch.setattr(sqlite3, "connect", hold_worker_connection)
    archive = None
    try:
        archive = statistics.ArchiveHandler(path, interval_seconds=.01, track_activity=False)
        assert connected.wait(3)
        assert path.is_file()
        assert archive._submitted == 0, "the startup window must not depend on an admitted event"
        assert archive.pending_notifications() == []
        notified = threading.Event()
        archive.add_achievement_listener(notified.set)
        release.set()
        assert notified.wait(3), "schema readiness must wake the inbox without admitting an event"
        assert archive._submitted == 0
        assert {row["id"] for row in archive.pending_notifications()} == ({"A53"} if saved_inbox else set())
        assert archive.record_feature("cache_hit", 1, event_id="a" * 32)
        assert archive.drain(5)
        notifications = archive.pending_notifications()
        assert len(notifications) == 1 and notifications[0]["id"] == "A53"
    finally:
        release.set()
        if archive is not None:
            archive.close()
            assert archive.drained


@pytest.mark.parametrize("level", ["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"])
def test_confirmed_cards_keep_levels_unknowns_and_own_population_semantics(settings, qtbot, level):
    from mediadl.ui.controllers.statistics_controller import StatisticsController

    settings.advanced.log_level = level
    owner = StatisticsController(settings, archive=SimpleNamespace(), repository=SimpleNamespace())
    try:
        base = {"downloads": 0, "bytes": 0, "duration": 0, "audio": 0, "days": [], "archive": {}}
        missing = _cards(owner._view(base))
        assert missing["Подтверждено вместе"]["value"] == "—"
        counters = {"together_ms": 600_000, "shared_sessions": 1, "queue_played": 3,
                    "queue_substantial": 2, "hosted_sessions": 1, "group_finals": 5,
                    "role_ms:host": 120_000, "own_population_ms:2": 300_000,
                    "own_population_ms:4": 100_000, "population_ms:10": 99_000_000,
                    "sync_observed_ms": 2000, "sync_in_budget_ms": 1500}
        data = {**base, "archive": {"confirmed_rooms": {"scopes": 1, "counters": counters}}}
        cards = _cards(owner._view(data))
        assert cards["Средний размер компании"]["value"] == "2.5"
        assert cards["Моя очередь · играли"]["value"] == "3"
        assert cards["Подтверждено вместе"]["enabled"] is (level in {"INFO", "DEBUG"})
        assert cards["Подтверждённая синхронизация"]["enabled"] is (level == "DEBUG")
        assert cards["В допуске · подтверждено"]["value"] == "75.0%"
        assert cards["Хозяин комнаты"]["advanced"] and cards["Совместные финалы · по комнатам"]["advanced"]
        assert "один ролик" in cards["Совместные финалы · по комнатам"]["hint"] or level not in {"INFO", "DEBUG"}
        del counters["sync_observed_ms"]
        assert "Подтверждённая синхронизация" not in _cards(owner._view(data)), "missing observations became measured zero"
    finally:
        owner.shutdown()
        qtbot.waitUntil(lambda: owner._jobs.idle, timeout=5000)


def test_actual_narrow_optin_pseudonym_and_advanced_cards(request, tmp_path):
    from tests.unit.isolated_child import run_isolated_child

    if os.environ.get("MDA_ROOM_STATISTICS_UI_CHILD") != "1":
        run_isolated_child(__file__, request.node.name, tmp_path, timeout=45,
                           env={**os.environ, "MDA_ROOM_STATISTICS_UI_CHILD": "1",
                                "QT_QPA_PLATFORM": "offscreen", "QT_QUICK_BACKEND": "software"})
        return
    _narrow_ui(request, tmp_path)


def _narrow_ui(request, tmp_path):
    from PySide6.QtCore import (
        Property,
        QObject,
        QPoint,
        QPointF,
        Qt,
        QUrl,
        Signal,
        qInstallMessageHandler,
    )
    from PySide6.QtGui import QGuiApplication
    from PySide6.QtQml import QQmlComponent, QQmlEngine, qmlRegisterSingletonInstance
    from PySide6.QtQuick import QQuickWindow
    from PySide6.QtTest import QTest

    from mediadl.config.settings import AppSettings
    from mediadl.ui.controllers.statistics_controller import StatisticsController
    from mediadl.ui.controllers.theme_controller import ThemeController
    from mediadl.utils.paths import qml_root

    app = QGuiApplication([])
    patch = pytest.MonkeyPatch()
    settings = AppSettings()
    owner = _room_owner(patch, settings)
    settings.watch.servers = settings.watch.servers[:1]
    _connected(owner)
    theme = ThemeController(settings)
    qmlRegisterSingletonInstance(ThemeController, "MdaTheme", 1, 0, "ThemeSource", theme)

    class Presentation(QObject):
        changed = Signal()
        expanded = False
        showAdvanced = Property(bool, lambda self: self.expanded, notify=changed)

    presentation = Presentation()
    archive = SimpleNamespace(snapshot=lambda: {"confirmed_rooms": {"scopes": 1, "counters": {
        "together_ms": 600_000, "group_finals": 1, "role_ms:host": 600_000}}})
    page = StatisticsController(settings, archive=archive, repository=SimpleNamespace(
        snapshot=lambda: {"downloads": 0, "bytes": 0, "duration": 0, "audio": 0, "days": []}))
    engine = QQmlEngine()
    qml = qml_root()
    engine.addImportPath(str(qml))
    engine.rootContext().setContextProperty("watchController", owner)
    engine.rootContext().setContextProperty("settingsController", presentation)
    engine.rootContext().setContextProperty("statisticsController", page)
    complaints = []
    old_handler = qInstallMessageHandler(lambda _kind, _context, message: complaints.append(message))
    source = b'''import QtQuick
import "pages"
import "components"
Item {
    property bool statisticsMode: false
    width: 420; height: 1400
    ServersPage { anchors.fill: parent; visible: !parent.statisticsMode }
    StatisticsPanel { objectName: "roomStatisticsPanel"; width: parent.width; visible: parent.statisticsMode; selectedGroup: 2 }
}'''
    component = QQmlComponent(engine)
    component.setData(source, QUrl.fromLocalFile(str(qml / "RoomStatisticsProbe.qml")))
    sheet = component.create()
    assert sheet is not None, [error.toString() for error in component.errors()]
    window = QQuickWindow()
    window.setGeometry(0, 0, 420, 1400)
    sheet.setParentItem(window.contentItem())
    window.show()

    def settle():
        for _ in range(8):
            app.processEvents()
            QTest.qWait(5)

    def walk(item):
        yield item
        for child in item.childItems():
            yield from walk(child)

    def find(name):
        value = next((item for item in walk(sheet) if item.objectName() == name and item.isVisible()), None)
        assert value is not None, f"actual narrow UI has no visible {name}"
        return value

    def click(item):
        point = item.mapToScene(QPointF(item.width() / 2, item.height() / 2))
        QTest.mouseClick(window, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier,
                         QPoint(round(point.x()), round(point.y())))
        settle()

    try:
        settle()
        toggle = find("serverAnalyticsConsent")
        assert toggle.isEnabled() and toggle.property("checked") is False
        assert toggle.width() > 0 and toggle.height() > 0
        click(toggle)
        assert settings.watch.servers[0].analytics_consent
        presentation.expanded = True
        presentation.changed.emit()
        settle()
        editor = find("serverAnalyticsPseudonym")
        assert editor.width() >= 100 and editor.property("maximumLength") == 64
        click(editor)
        for character in "OPTIONAL NAME":
            QTest.keyClick(window, ord(character))
        settle()
        assert editor.property("text") == "OPTIONAL NAME"
        assert settings.watch.servers[0].analytics_pseudonym == "", "typing wrote settings before editing finished"
        # Discovery/model updates are allowed while the person edits. Their
        # unsaved value and focus must survive until the explicit finish.
        owner.serversChanged.emit()
        settle()
        editor = find("serverAnalyticsPseudonym")
        assert editor.property("text") == "OPTIONAL NAME" and editor.property("activeFocus"), "server model refresh destroyed the active pseudonym edit"
        QTest.keyClick(window, Qt.Key.Key_Tab)
        settle()
        assert settings.watch.servers[0].analytics_pseudonym == "OPTIONAL NAME"
        sheet.setProperty("statisticsMode", True)
        settle()
        page.setPresented(True)
        while page.busy:
            app.processEvents()
        panel = find("roomStatisticsPanel")
        expanded = panel.property("activeCards").toVariant()
        assert any(row["advanced"] for row in expanded)
        presentation.expanded = False
        presentation.changed.emit()
        settle()
        collapsed = panel.property("activeCards").toVariant()
        assert collapsed and not any(row["advanced"] for row in collapsed)
        assert any(row["title"] == "Подтверждено вместе" for row in collapsed)
        for item in walk(sheet):
            if item.isVisible() and item.objectName() in {"roomStatisticsPanel", "serverAnalyticsConsent", "serverAnalyticsPseudonym"}:
                assert item.width() <= 420 and item.width() > 0
        assert not [message for message in complaints if "ReferenceError" in message or "TypeError" in message or "Binding loop" in message], complaints
    finally:
        page.shutdown()
        owner.shutdown()
        for _ in range(40):
            app.processEvents()
            if page._jobs.idle and owner.drained:
                break
            QTest.qWait(10)
        assert page._jobs.idle and owner.drained
        window.close()
        sheet.setParentItem(None)
        sheet.deleteLater()
        engine.deleteLater()
        app.processEvents()
        qInstallMessageHandler(old_handler)
        patch.undo()
