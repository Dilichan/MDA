"""Переход между серверами не переносит согласие и отложенные отчёты."""

from __future__ import annotations

import importlib
from contextlib import nullcontext
from types import SimpleNamespace

from PySide6.QtCore import QCoreApplication, QObject, QTimer, Signal

from mediadl.config.settings import ServerEntry
from mediadl.services.diagnostics import DiagnosticOutbox, DiagnosticReporter
from mediadl.watch.room_client import RoomClient, _MembershipPhase
from tests.unit.diagnostic_helpers import collection_finished
from tests.unit.test_watch_controller_lifecycle import make_controller


def test_watch_consent_and_server_switch_rebind_the_reporter(monkeypatch, settings, tmp_path):
    a = ServerEntry(id="a", name="А", url="wss://a.example/ws", fingerprint="pin-a")
    b = ServerEntry(id="b", name="Б", url="wss://b.example/ws", fingerprint="pin-b")
    settings.watch.servers = [a, b]
    settings.watch.current_server = "a"
    monkeypatch.setattr(type(settings), "save", lambda _self, _path=None: None)
    controller = make_controller(monkeypatch, settings)
    room = controller._room
    room._server_url = a.url
    room._upload_token = "token-a"
    room._room_code = "room-a"
    room._membership.phase = _MembershipPhase.JOINED
    monkeypatch.setattr(RoomClient, "connected", property(lambda _self: True))

    current = [controller.diagnostic_destination()]
    outbox = DiagnosticOutbox(tmp_path / "pending")
    reporter = DiagnosticReporter(lambda: current[0], outbox=outbox)
    # The real collector persists accepted requests; this scenario disables
    # only networking and waits on each persistence boundary explicitly.
    monkeypatch.setattr(reporter, "flush_soon", lambda: None)

    def sync() -> None:
        current[0] = controller.diagnostic_destination()
        reporter.update(current[0])

    controller.diagnosticsChanged.connect(sync)
    controller.diagnosticsRevoked.connect(reporter.revoke)
    try:
        assert current[0] is None
        assert not reporter.capture("ошибка до согласия")
        assert all(not row["diagnosticsConsent"] for row in controller.servers)

        controller.setDiagnosticConsent("a", True)
        assert a.diagnostics_consent
        assert settings.watch.diagnostics_server == ""
        assert current[0] is None
        assert not reporter.capture("ошибка до выбора адресата")
        controller.selectDiagnosticServer("a")
        assert settings.watch.diagnostics_server == "a"
        assert current[0].server_id == "a"
        assert current[0].ready
        assert controller.servers[0]["diagnosticsConsent"]
        report_a = reporter.capture("ошибка А")
        collection_finished(reporter)
        assert report_a
        assert len(outbox.pending(current[0])) == 1

        controller.selectServer("b")
        assert current[0].server_id == "a"
        assert current[0].consent
        assert not current[0].token
        queued_a = reporter.capture("ошибка после перехода")
        collection_finished(reporter)
        assert queued_a and queued_a != report_a
        assert sorted(path.stem for path in outbox.root.glob("*.json")) == sorted(
            [report_a, queued_a]
        )

        controller.selectServer("a")
        assert current[0].server_id == "a"
        controller.setDiagnosticConsent("a", False)
        collection_finished(reporter)
        assert not a.diagnostics_consent
        assert settings.watch.diagnostics_server == ""
        assert not list(outbox.root.glob("*.json"))
        assert not reporter.capture("ошибка после отзыва")

        controller.setDiagnosticConsent("a", True)
        controller.selectDiagnosticServer("a")
        assert reporter.capture("ошибка перед удалением")
        collection_finished(reporter)
        controller.removeServer("a")
        collection_finished(reporter)
        assert current[0] is None
        assert settings.watch.diagnostics_server == ""
        assert not list(outbox.root.glob("*.json"))
    finally:
        reporter.close()
        controller.shutdown()


def test_insecure_server_cannot_gain_diagnostic_consent(monkeypatch, settings):
    entry = ServerEntry(id="plain", url="ws://plain.example/ws")
    settings.watch.servers = [entry]
    settings.watch.current_server = entry.id
    monkeypatch.setattr(type(settings), "save", lambda _self, _path=None: None)
    controller = make_controller(monkeypatch, settings)
    try:
        controller.setDiagnosticConsent(entry.id, True)
        assert not entry.diagnostics_consent
        assert controller.diagnostic_destination() is None
    finally:
        controller.shutdown()


def test_destination_debug_permission_follows_current_log_level(monkeypatch, settings):
    entry = ServerEntry(
        id="a", url="wss://a.example/watch/ws", fingerprint="pin-a",
        diagnostics_consent=True,
    )
    settings.watch.servers = [entry]
    settings.watch.current_server = entry.id
    settings.watch.diagnostics_server = entry.id
    monkeypatch.setattr(type(settings), "save", lambda _self, _path=None: None)
    controller = make_controller(monkeypatch, settings)
    try:
        settings.advanced.log_level = "INFO"
        assert not controller.diagnostic_destination().debug_logs
        settings.advanced.log_level = "DEBUG"
        assert controller.diagnostic_destination().debug_logs
        settings.advanced.log_level = "INFO"
        assert not controller.diagnostic_destination().debug_logs
        controller.clearDiagnosticServer()
        assert controller.diagnostic_destination() is None
    finally:
        controller.shutdown()


def test_manual_diagnostic_status_requires_matching_server_ack(monkeypatch, settings):
    entry = ServerEntry(
        id="a", url="wss://a.example/watch/ws", fingerprint="pin-a",
        diagnostics_consent=True,
    )
    settings.watch.servers = [entry]
    settings.watch.diagnostics_server = entry.id
    settings.advanced.log_level = "DEBUG"
    monkeypatch.setattr(type(settings), "save", lambda _self, _path=None: None)
    controller = make_controller(monkeypatch, settings)
    requested = []
    controller.diagnosticSendRequested.connect(lambda: requested.append(True))
    try:
        controller.sendDiagnosticNow()
        assert requested == [True]
        controller.diagnostic_submission("report-a")
        assert "Собираю" in controller.diagnosticSendStatus
        controller.diagnosticReportSaved.emit("another-report", True)
        assert "Собираю" in controller.diagnosticSendStatus
        controller.diagnosticReportSaved.emit("report-a", True)
        assert "Сохранено" in controller.diagnosticSendStatus
        controller.diagnosticReportDelivered.emit("another-report")
        assert "Сохранено" in controller.diagnosticSendStatus
        controller.diagnosticReportDelivered.emit("report-a")
        assert controller.diagnosticSendStatus == "Отчёт отправлен"
        controller.clearDiagnosticServer()
        assert controller.diagnosticSendStatus == ""
    finally:
        controller.shutdown()


def test_application_wires_destination_changes_and_revocation_without_threads(
    monkeypatch, settings, _application_module=None,
):
    """Проверить именно wiring Application, заменив создание прочих служб."""
    QCoreApplication.instance() or QCoreApplication([])
    resource_instances = []
    closed_services = []
    stopped_boots = []

    class QuietResources:
        def __init__(self, *args, **kwargs):
            self.enabled = []
            self.closed = False
            resource_instances.append(self)

        def set_enabled(self, enabled):
            assert not self.closed
            self.enabled.append(enabled)

        def snapshot(self):
            return None

        def close(self):
            self.closed = True
            closed_services.append("resources")

        def begin_shutdown(self):
            self.close()

        @property
        def drained(self):
            return self.closed

    class QuietController(QObject):
        currentPageChanged = Signal()
        themeInvalidated = Signal()
        hotkeysChanged = Signal()
        settingsChanged = Signal()
        taskUpdated = Signal(str)
        queueChanged = Signal()
        historyPersisted = Signal()
        roomChanged = Signal()
        roomRunningChanged = Signal()
        downloadChanged = Signal()
        publishingChanged = Signal()
        stateChanged = Signal()
        playbackChanged = Signal()
        ownerSnapshotReady = Signal(dict)

        def __init__(self, *args, **kwargs):
            super().__init__()
            self.currentRoute = "home"
            self.logging_syncs = 0
            self.running_count = 0
            self.inRoom = False
            self.roomReserved = False
            self.roomRunning = False
            self.downloading = False
            self.publishing = False
            self.state = "idle"

        def follow(self, *args):
            pass

        def setPresented(self, *args):
            pass

        def reinstallHotkeys(self):
            pass

        def refreshPauseAutoHide(self):
            pass

        def sync_player_logging(self):
            self.logging_syncs += 1

        def systemThemeChanged(self):
            pass

        def system_suspend(self):
            pass

        def system_resume(self):
            pass

        def shutdown(self):
            self.stopped = True

        def seal_shutdown(self):
            self._closing = True

        def begin_shutdown(self):
            self.shutdown()

        @property
        def drained(self):
            # This wiring fake starts no physical work or owned process.
            return True

        def stop(self):
            self.stopped = True

    class QuietWatch(QuietController):
        diagnosticsChanged = Signal()
        diagnosticsRevoked = Signal(str)
        diagnosticSendRequested = Signal()
        diagnosticReportDelivered = Signal(str)
        diagnosticReportSaved = Signal(str, bool)

        def __init__(self, *args, **kwargs):
            super().__init__()
            self.destination = "a"
            self.manual_reports = []

        def diagnostic_destination(self):
            return self.destination

        def diagnostic_submission(self, report_id):
            self.manual_reports.append(report_id)

        def preserve_handoff_copy(self):
            return nullcontext()

    class QuietReporter:
        def __init__(self, binding):
            self.binding = binding
            self.updates = []
            self.revoked = []
            self.snapshots = 0
            self.send_allowed = None
            self.flushes = 0
            self.manual_snapshots = 0
            self.delivery_callback = None
            self.save_callback = None
            self.closed = False

        def update(self, destination):
            self.updates.append(destination)

        def revoke(self, server_id):
            self.revoked.append(server_id)

        def pulse(self):
            self.snapshots += 1

        def set_send_allowed(self, callback):
            self.send_allowed = callback

        def flush_soon(self):
            self.flushes += 1

        def snapshot_now(self):
            self.manual_snapshots += 1
            return "manual-report-id"

        def set_delivery_callback(self, callback):
            self.delivery_callback = callback

        def set_save_callback(self, callback):
            self.save_callback = callback

        def close(self):
            self.closed = True
            closed_services.append("diagnostics")

        def begin_shutdown(self):
            self.close()

        @property
        def drained(self):
            return self.closed

    class DiagnosticRoom(QObject):
        credentialsChanged = Signal()
        connectionChanged = Signal()

        def __init__(self, _parent):
            super().__init__()
            self.connected = False
            self.upload_token = ""
            self.opened = []

        def open(self, url, _name, _pin):
            self.opened.append(url)
            self.connected = True
            self.upload_token = "token-" + url
            self.credentialsChanged.emit()

        def close(self):
            self.connected = False
            self.upload_token = ""

        def system_suspend(self):
            pass

        def system_resume(self):
            pass

    classes = {
        "mediadl.downloader.metadata_service": ["MetadataService"],
        "mediadl.queue.manager": ["QueueManager"],
        "mediadl.services.clipboard": ["ClipboardMonitor"],
        "mediadl.services.cookies": ["CookieService"],
        "mediadl.services.vps_install": ["VpsInstaller"],
        "mediadl.ui.controllers.app_controller": ["AppController"],
        "mediadl.ui.controllers.converter_controller": ["ConverterController"],
        "mediadl.ui.controllers.history_controller": ["HistoryController"],
        "mediadl.ui.controllers.link_controller": ["LinkController"],
        "mediadl.ui.controllers.player_controller": ["PlayerController"],
        "mediadl.ui.controllers.queue_controller": ["QueueController"],
        "mediadl.ui.controllers.settings_controller": ["SettingsController"],
        "mediadl.ui.controllers.update_controller": ["UpdateController"],
    }
    for module_name, names in classes.items():
        module = importlib.import_module(module_name)
        for name in names:
            monkeypatch.setattr(module, name, QuietController)
    watch_module = importlib.import_module("mediadl.ui.controllers.watch_controller")
    monkeypatch.setattr(watch_module, "WatchController", QuietWatch)
    diagnostic_module = importlib.import_module("mediadl.services.diagnostics")
    monkeypatch.setattr(diagnostic_module, "DiagnosticReporter", QuietReporter)
    room_module = importlib.import_module("mediadl.watch.room_client")
    monkeypatch.setattr(room_module, "RoomClient", DiagnosticRoom)

    settings.advanced.log_level = "DEBUG"
    settings.watch.servers = [
        ServerEntry(id="a", url="wss://a.example/ws", diagnostics_consent=True),
        ServerEntry(id="b", url="wss://b.example/ws", diagnostics_consent=True),
    ]
    settings.watch.diagnostics_server = "a"

    from mediadl.app import application as application_module

    if _application_module is not None:
        application_module = _application_module

    monkeypatch.setattr(application_module, "ResourceMonitor", QuietResources, raising=False)
    def finish_boot(boot, *, save_settings=True):
        stopped_boots.append(boot)
        return True

    monkeypatch.setattr(application_module, "shutdown", finish_boot)

    application = application_module.Application(SimpleNamespace(settings=settings))
    monkeypatch.setattr(application, "theme", lambda: QuietController())
    controllers = application.build_controllers()
    assert len(resource_instances) == 1, "Application never starts its DEBUG resource monitor"
    resources = application._services["resources"]
    assert resources is resource_instances[0]
    assert resources.enabled[-1] is True
    watch = controllers["watch"]
    reporter = application._services["diagnostics"]
    idle_timer = getattr(application, "_diagnostic_idle_timer", None)
    assert idle_timer is not None
    assert reporter.send_allowed is not None
    assert reporter.binding().server_id == "a"
    assert reporter.binding().token == "token-wss://a.example/ws"
    assert application._diagnostic_client.opened == ["wss://a.example/ws"]
    watch.diagnosticSendRequested.emit()
    assert reporter.manual_snapshots == 1
    assert watch.manual_reports == ["manual-report-id"]
    acknowledgements = []
    watch.diagnosticReportDelivered.connect(acknowledgements.append)
    assert reporter.delivery_callback is not None
    reporter.delivery_callback("manual-report-id")
    assert acknowledgements == ["manual-report-id"]
    persisted = []
    watch.diagnosticReportSaved.connect(lambda identifier, saved: persisted.append((identifier, saved)))
    assert reporter.save_callback is not None
    reporter.save_callback("manual-report-id", True)
    assert persisted == [("manual-report-id", True)]

    settings.watch.diagnostics_server = "b"
    watch.diagnosticsChanged.emit()
    assert reporter.binding().server_id == "b"
    assert reporter.binding().token == "token-wss://b.example/ws"
    assert application._diagnostic_client.opened[-1] == "wss://b.example/ws"
    watch.diagnosticsRevoked.emit("a")
    assert reporter.revoked == ["a"]

    settings.watch.diagnostics_server = ""
    controllers["settings"].settingsChanged.emit()
    assert reporter.updates[-1] is None
    assert reporter.binding() is None
    assert watch.logging_syncs == 1
    assert controllers["player"].logging_syncs == 1
    timers = [timer for timer in watch.findChildren(QTimer)
              if timer.interval() == 60_000 and timer.isActive()]
    assert len(timers) == 1
    timers[0].timeout.emit()
    assert reporter.snapshots == 1
    timers[0].stop()

    assert reporter.send_allowed is not None
    queue = application._services["queue_manager"]
    player = controllers["player"]
    assert idle_timer.isSingleShot()
    assert idle_timer.interval() == 5_000
    assert idle_timer.isActive()
    assert not reporter.send_allowed()
    idle_timer.timeout.emit()
    idle_timer.stop()
    assert reporter.send_allowed()

    # The updater owns the same network priority as downloads. A stale idle
    # callback during its transfer must never release the diagnostic sender.
    from mediadl.ui.controllers.update_controller import DOWNLOADING

    updater = controllers["update"]
    updater.state = DOWNLOADING
    updater.stateChanged.emit()
    assert not reporter.send_allowed(), "update download did not hold diagnostic traffic"
    assert not idle_timer.isActive()
    previous_flushes = reporter.flushes
    idle_timer.timeout.emit()
    assert not reporter.send_allowed(), "stale idle timer bypassed update download"
    assert reporter.flushes == previous_flushes
    updater.state = "ready"
    updater.stateChanged.emit()
    assert idle_timer.isActive()
    assert not reporter.send_allowed()
    idle_timer.timeout.emit()
    idle_timer.stop()
    assert reporter.send_allowed()

    # A paused room frees the DEBUG queue after the idle period. Playback,
    # download and reconnect still hold it; a pause during upload must not
    # be confused with losing the room reservation.
    watch.inRoom = True
    watch.roomReserved = True
    watch.roomRunning = False
    watch.roomChanged.emit()
    assert idle_timer.isActive()
    idle_timer.timeout.emit()
    idle_timer.stop()
    assert reporter.send_allowed()
    watch.roomRunning = True
    watch.roomRunningChanged.emit()
    assert not reporter.send_allowed()
    watch.roomRunning = False
    watch.roomRunningChanged.emit()
    assert idle_timer.isActive()
    idle_timer.timeout.emit()
    idle_timer.stop()
    assert reporter.send_allowed()
    watch.inRoom = False
    watch.roomReserved = False
    watch.roomChanged.emit()

    def emit_activity(owner, signal):
        if signal == "taskUpdated":
            owner.taskUpdated.emit("task-a")
        else:
            getattr(owner, signal).emit()

    for owner, field, signal in (
        (queue, "running_count", "taskUpdated"),
        (watch, "roomRunning", "roomRunningChanged"),
        (watch, "downloading", "downloadChanged"),
        (watch, "publishing", "publishingChanged"),
        (player, "downloading", "downloadChanged"),
    ):
        setattr(owner, field, 1 if field == "running_count" else True)
        emit_activity(owner, signal)
        assert not reporter.send_allowed(), (field, signal)
        previous_flushes = reporter.flushes
        setattr(owner, field, 0 if field == "running_count" else False)
        emit_activity(owner, signal)
        assert idle_timer.isActive()
        assert not reporter.send_allowed(), (field, signal)
        assert reporter.flushes == previous_flushes
        idle_timer.timeout.emit()
        idle_timer.stop()
        assert reporter.send_allowed(), (field, signal)
        assert reporter.flushes > previous_flushes

    queue.running_count = 1
    queue.taskUpdated.emit("task-a")
    assert not idle_timer.isActive()
    queue.running_count = 0
    queue.taskUpdated.emit("task-a")
    assert idle_timer.isActive()
    assert not reporter.send_allowed()
    previous_flushes = reporter.flushes
    queue.running_count = 1
    queue.queueChanged.emit()
    assert not idle_timer.isActive()
    idle_timer.timeout.emit()  # Даже запоздалый вызов не обходит новую загрузку.
    assert not reporter.send_allowed()
    assert reporter.flushes == previous_flushes
    queue.running_count = 0
    queue.queueChanged.emit()
    assert idle_timer.isActive()
    assert not reporter.send_allowed()
    idle_timer.timeout.emit()
    idle_timer.stop()
    assert reporter.send_allowed()

    queue.running_count = 1
    queue.taskUpdated.emit("task-a")
    queue.running_count = 0
    queue.taskUpdated.emit("task-a")
    assert idle_timer.isActive()
    application._on_system_suspend()
    assert not idle_timer.isActive()
    assert not reporter.send_allowed()
    previous_flushes = reporter.flushes
    idle_timer.timeout.emit()
    assert not reporter.send_allowed()
    assert reporter.flushes == previous_flushes
    application._on_system_resume()
    assert idle_timer.isActive()
    assert not reporter.send_allowed()
    idle_timer.timeout.emit()
    idle_timer.stop()
    assert reporter.send_allowed()

    # A dropped room remains reserved while RoomClient reconnects. This is
    # still active synchronization work even though inRoom is temporarily false.
    watch.roomReserved = True
    watch.roomChanged.emit()
    assert not idle_timer.isActive()
    assert not reporter.send_allowed()
    idle_timer.timeout.emit()  # A stale timeout cannot open the gate.
    assert not reporter.send_allowed()
    watch.roomReserved = False
    watch.roomChanged.emit()
    assert idle_timer.isActive()
    idle_timer.timeout.emit()
    idle_timer.stop()
    assert reporter.send_allowed()

    # Resource sampling remains local and active after the report server was
    # cleared above. The real settings signal owns DEBUG/INFO transitions.
    assert not settings.watch.diagnostics_server
    assert resources.enabled[-1] is True
    settings.advanced.log_level = "INFO"
    controllers["settings"].settingsChanged.emit()
    assert resources.enabled[-1] is False
    settings.advanced.log_level = "DEBUG"
    controllers["settings"].settingsChanged.emit()
    assert resources.enabled[-1] is True

    application._on_quit()
    assert resources.closed
    assert closed_services[:2] == ["resources", "diagnostics"]
    assert stopped_boots == [application._boot]
