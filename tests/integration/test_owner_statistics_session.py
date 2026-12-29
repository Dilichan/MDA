"""Real SSH task → Application → common archive while actual QML is hidden."""

from __future__ import annotations

import contextlib
import copy
import hashlib
import importlib.util
import json
import logging
import os
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from tests.unit.isolated_child import run_isolated_child
from tests.unit.test_owner_statistics import measurement, owner_history
from tests.unit.test_owner_statistics_storage import dimension
from tests.unit.test_server_owner_statistics import Channel, Connection, encoded

ROOT = Path(__file__).resolve().parents[2]
SOURCES = ("app/application.py", "services/server_owner.py", "services/statistics.py",
           "core/owner_statistics.py", "database/owner_statistics.py",
           "core/achievements.py", "ui/controllers/statistics_controller.py",
           "ui/qml/components/StatisticsPanel.qml")


@pytest.mark.parametrize("width", [400, 900])
def test_actual_owner_task_hidden_archive_and_lazy_narrow_panel(
    width, request, tmp_path, monkeypatch, settings, database, record_property,
):
    if os.environ.get("MDA_OWNER_SESSION_CHILD") != str(width):
        run_isolated_child(__file__, request.node.name, tmp_path, timeout=60,
            env={**os.environ, "MDA_OWNER_SESSION_CHILD": str(width),
                 "QT_QPA_PLATFORM": "offscreen", "QT_QUICK_BACKEND": "software"},
            pytest_args=("-c", str(ROOT / "pyproject.toml")), cwd=ROOT)
        return
    from PySide6.QtCore import QObject, QPoint, QPointF, Qt, QUrl, qInstallMessageHandler
    from PySide6.QtGui import QFontDatabase, QGuiApplication
    from PySide6.QtQml import QQmlComponent, QQmlEngine
    from PySide6.QtQuick import QQuickWindow
    from PySide6.QtTest import QTest

    import mediadl
    from mediadl.app import application
    from mediadl.app.bootstrap import BootstrapResult
    from mediadl.services import server_owner, statistics, vps_install
    from mediadl.ui.controllers import playback_controller, watch_controller
    from mediadl.utils import paths

    assert QGuiApplication.instance() is None, "native font/layout probe needs a fresh QGuiApplication"
    assert Path(mediadl.__file__).resolve() == ROOT / "src/mediadl/__init__.py"
    source_hashes = {name: hashlib.sha256((ROOT / "src/mediadl" / name).read_bytes()).hexdigest()
                     for name in SOURCES}
    print("OWNER_SESSION_SOURCES=" + json.dumps(source_hashes), flush=True)
    app = QGuiApplication([])
    app.setQuitOnLastWindowClosed(False)
    if sys.platform == "win32":
        assert QFontDatabase.addApplicationFont(str(Path(os.environ["WINDIR"]) / "Fonts/segoeui.ttf")) >= 0
    settings.advanced.log_level = "DEBUG"
    settings.general.show_advanced_settings = True
    settings.watch.servers = []
    monkeypatch.setattr(paths, "settings_path", lambda: tmp_path / "settings.json")
    runtime = tmp_path / "runtime"
    runtime.mkdir(mode=0o700)
    monkeypatch.setattr(paths, "runtime_dir", lambda: runtime)
    monkeypatch.setattr(playback_controller.PlaybackController, "_install_hotkeys", lambda _self: None)
    monkeypatch.setattr(watch_controller.ServerLoad, "check", lambda *_a, **_k: None)
    root = logging.getLogger()
    monkeypatch.setattr(root, "level", logging.DEBUG)
    archive = statistics.ArchiveHandler(tmp_path / "shared-owner.sqlite", interval_seconds=.01, track_activity=False)
    root.addHandler(archive)
    cls = application.Application
    revision = os.environ.get("MDA_TEST_OWNER_STATISTICS_REVISION", "")
    if revision:
        raw = subprocess.run(["git", "show", f"{revision}:src/mediadl/app/application.py"],
                             cwd=ROOT, capture_output=True, check=True).stdout
        source = tmp_path / "baseline_application.py"
        source.write_bytes(raw)
        spec = importlib.util.spec_from_file_location("owner_session_baseline_app", source)
        assert spec and spec.loader
        module = importlib.util.module_from_spec(spec)
        monkeypatch.setitem(sys.modules, spec.name, module)
        spec.loader.exec_module(module)
        cls = module.Application
    owner = cls(BootstrapResult(settings, database, tmp_path / "mda.log", None, None))
    owner._app = app
    entered, release = threading.Event(), threading.Event()
    session = {"state": "held", "calls": 0}
    connections = []
    key = b"authenticated-owner-public-key"
    identity = hashlib.sha256(b"MDA owner statistics\0" + key).hexdigest()[:32]
    metrics = [measurement(metric="loop_lag_ms", label=""),
               {"metric": "cpu_seconds", "label": "", "value": 4, "count": 1, "minimum": 4, "maximum": 4},
               {"metric": "uptime_seconds", "label": "", "value": 100, "count": 1, "minimum": 100, "maximum": 100}]
    history = owner_history(viewer_ms=3_600_000, shared_ms=600_000, metrics=metrics,
        daily_dimensions=[dimension(metric="uploads_committed", count=10)],
        cost={"available": True, "currency": "USD", "direction": "egress", "estimated_cost": 1.25,
              "period_days": 30, "measured_bytes": 200, "included_bytes": 100})

    @contextlib.contextmanager
    def remote_boundary(remote, _password, _client):
        session["calls"] += 1
        if session["state"] == "revoked":
            raise vps_install.InstallError("Controlled SSH access revoked")
        if session["state"] == "held":
            entered.set()
            assert release.wait(8), "held SSH boundary was not released"
        connection = Connection(Channel(encoded(analytics=copy.deepcopy(history), owner_identity="f" * 32,
            public_probe={"url": "https://private-owner.invalid/healthz", "fingerprint": ""},
            captured_utc="2026-10-29T12:00:01+00:00")))
        connection.get_transport = lambda: SimpleNamespace(is_authenticated=lambda: True,
            get_remote_server_key=lambda: SimpleNamespace(asbytes=lambda: key))
        connections.append(connection)
        yield connection

    monkeypatch.setattr(server_owner.VpsOwnerSnapshot, "_session", remote_boundary)
    monkeypatch.setattr(server_owner, "external_probe", lambda *_a: {
        "schema": 1, "id": "1" * 32, "external": True, "captured_utc": "2026-10-29T12:00:01+00:00",
        "outcome": "success", "elapsed_ms": 5})
    # Any accidentally constructed remote other than the controlled transport
    # fails before a real SSH connection can leave this isolated environment.
    monkeypatch.setattr(vps_install.Remote, "_connect", lambda *_a, **_k: pytest.fail("unexpected real SSH"), raising=False)
    complaints, delivery, failures = [], [], []
    reads = {"archive": 0, "history": 0}
    original_snapshot = archive.snapshot
    engine = window = sheet = None
    previous_handler = qInstallMessageHandler(lambda _mode, _context, message:
        complaints.append(message) if ".qml" in message or "QML" in message else None)

    def wait(predicate, reason, seconds=5):
        deadline = time.monotonic() + seconds
        while not predicate():
            assert time.monotonic() < deadline, reason + "\n" + "\n".join(complaints)
            app.processEvents()
            QTest.qWait(5)
        app.processEvents()

    def walk(item):
        yield item
        for child in item.childItems():
            yield from walk(child)

    def find(name):
        result = next((item for item in walk(sheet) if item.objectName() == name), None)
        return result if result is not None else sheet.findChild(QObject, name)

    def click(item):
        position = item.mapToScene(QPointF(item.width() / 2, item.height() / 2))
        QTest.mouseClick(window, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier,
                         QPoint(round(position.x()), round(position.y())))
        app.processEvents()

    try:
        controllers = owner.build_controllers()
        page = controllers["statistics"]
        installer = owner._vps_installer
        installer.ownerSnapshotReady.connect(lambda value: delivery.append((value, threading.get_ident(), installer.busy)))
        installer.failed.connect(failures.append)
        native_history = page._repository.snapshot

        def dashboard_history():
            reads["history"] += 1
            return native_history()

        def dashboard_archive():
            reads["archive"] += 1
            return original_snapshot()

        monkeypatch.setattr(page._repository, "snapshot", dashboard_history)
        monkeypatch.setattr(archive, "snapshot", dashboard_archive)
        installer.inspectServer("private-owner.invalid", "root", "ephemeral-owner-password")
        wait(entered.is_set, "real owner QRunnable did not reach the SSH boundary")
        assert installer.busy and reads == {"archive": 0, "history": 0}
        installer.inspectServer("second.invalid", "root", "ignored-password")
        assert session["calls"] == 1
        release.set()
        wait(lambda: not installer.busy, "real installer did not deliver its owner snapshot")
        assert len(delivery) == 1 and delivery[0][1:] == (threading.get_ident(), True)
        assert delivery[0][0].get("owner_identity") == identity, "remote JSON overrode authenticated SSH identity"
        assert archive.drain(5)
        saved = original_snapshot()
        assert saved.get("owner_statistics", {}).get("counters", {}).get("viewer_ms") == 3_600_000, \
            "Application did not forward ownerSnapshotReady into the hidden common archive"
        assert reads == {"archive": 0, "history": 0}, "hidden dashboard performed SQL reads"
        assert {row["id"] for row in saved["achievements"] if row["earned"]} >= {"A65", "A66", "A67", "A71", "A72"}
        assert all(channel.channel.closed for channel in connections)
        assert not any(secret in repr(saved["owner_statistics"]) for secret in (
            "private-owner.invalid", "ephemeral-owner-password", "authenticated-owner-public-key"))
        session["state"] = "revoked"
        installer.inspectServer("private-owner.invalid", "root", "revoked-password")
        wait(lambda: not installer.busy, "revoked SSH task did not finish")
        assert len(failures) == 1 and len(delivery) == 1
        assert original_snapshot()["owner_statistics"] == saved["owner_statistics"]
        assert reads == {"archive": 0, "history": 0}

        engine = QQmlEngine()
        engine.addImportPath(str(paths.qml_root()))
        engine.rootContext().setContextProperty("statisticsController", page)
        engine.rootContext().setContextProperty("settingsController", controllers["settings"])
        component = QQmlComponent(engine)
        component.setData(f'''import QtQuick
import themes
import "components"
Rectangle {{ width: {width}; height: panel.implicitHeight + 24; color: Theme.background
    StatisticsPanel {{ id: panel; width: parent.width - 24; x: 12; y: 12; visible: false }}
}}'''.encode(), QUrl.fromLocalFile(str(paths.qml_root() / "OwnerStatisticsProbe.qml")))
        sheet = component.create()
        assert sheet is not None, [error.toString() for error in component.errors()]
        window = QQuickWindow()
        window.setGeometry(0, 0, width, 3000)
        sheet.setParentItem(window.contentItem())
        window.show()
        app.processEvents()
        panel = find("statisticsPanel")
        loader = find("statisticsOwnerServersLoader")
        assert loader is not None, "actual product QML lacks the lazy owner server list"
        assert not loader.property("active") and loader.property("item") is None
        assert reads == {"archive": 0, "history": 0}
        panel.setProperty("visible", True)
        wait(lambda: not page.busy and bool(page.snapshot.get("groups")), "actual controller read did not finish")
        assert not loader.property("active") and loader.property("item") is None
        before_reads = dict(reads)
        navigation = next(item for item in walk(sheet) if item.metaObject().className().startswith("AppButton_")
                          and item.property("text") == "Мои серверы")
        click(navigation)
        wait(lambda: loader.property("active") and find("statisticsOwnerServerCard") is not None,
             "owner navigation did not instantiate the lazy card")
        card = find("statisticsOwnerServerCard")
        detail = find("statisticsOwnerServerDetailsLoader")
        assert detail is not None and not detail.property("active") and detail.property("item") is None
        button = next(item for item in walk(card) if item.metaObject().className().startswith("IconButton_")
                      and item.property("tooltip") == "Показатели сервера")
        click(button)
        wait(lambda: detail.property("item") is not None, "actual owner expand click did not create details")
        rows = {row["title"]: row for row in page.snapshot["ownerServers"][0]["rows"]}
        assert rows["Цикл событий · p95"]["value"] == "≤ 10 мс"
        assert rows["Цикл событий · p50"]["value"] == "≤ 5 мс"
        assert rows["CPU службы · среднее"]["value"] == "4.0%"
        assert rows["Расчёт по тарифу"]["value"] == "1.25 USD"
        assert page.snapshot["ownerServers"][0]["label"].startswith("Сохранённый сервер")
        assert reads == before_reads, "owner navigation or detail expansion queried SQL"
        overflows = []
        for item in walk(card):
            if not item.isVisible() or not item.metaObject().className().startswith("QQuickText"):
                continue
            left = item.mapToItem(panel, QPointF(0, 0)).x()
            if left < -1 or left + item.width() > panel.width() + 1:
                overflows.append((item.property("text"), left, item.width(), panel.width()))
        assert not overflows, overflows
        controllers["settings"].set("advanced.log_level", "INFO")
        app.processEvents()
        rows = {row["title"]: row for row in page.snapshot["ownerServers"][0]["rows"]}
        assert not rows["CPU службы · среднее"]["enabled"] and rows["Свободное место"]["enabled"]
        assert rows["CPU службы · среднее"]["hint"] == "Доступно при DEBUG"
        assert reads == before_reads
        controllers["settings"].set("general.show_advanced_settings", False)
        wait(lambda: not loader.property("active") and loader.property("item") is None,
             "basic presentation retained the advanced owner subtree")
        controllers["settings"].set("general.show_advanced_settings", True)
        wait(lambda: loader.property("active"), "advanced owner subtree did not return")
        panel.setProperty("visible", False)
        wait(lambda: not loader.property("active") and loader.property("item") is None,
             "hidden owner page retained its server subtree")
        page.refresh()
        assert reads == before_reads
        owner._closing = True
        installer.ownerSnapshotReady.emit(delivery[0][0])
        assert archive.drain(5)
        assert original_snapshot()["owner_statistics"] == saved["owner_statistics"], "late quit callback mutated owner ledger"
        record_property("owner_session", json.dumps({"width": width, "reads": reads, "ssh_calls": session["calls"],
            "archive_writer_alive_before_close": archive._thread.is_alive(), "delivery_on_gui": True,
            "lazy_list_and_details": True, "overflow": overflows, "sources": source_hashes}))
    finally:
        release.set()
        if sheet is not None:
            sheet.setParentItem(None)
        if window is not None:
            window.close()
        owner._closing = True
        assert owner._shutdown_owned_resources(), "real application owners did not drain"
        root.removeHandler(archive)
        archive.close()
        assert archive.drained and not archive._thread.is_alive()
        if engine is not None:
            engine.clearComponentCache()
        app.processEvents()
        qInstallMessageHandler(previous_handler)
    assert not complaints, complaints
