"""VPS work keeps its accepted server identity when a QML dialog is reused."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import tarfile
import threading
import time
from pathlib import Path

import pytest

from tests.unit.isolated_child import run_isolated_child

ROOT = Path(__file__).resolve().parents[2]
EVIDENCE = ROOT / "Windows/work/vps-context-evidence"
REVISION = "de6cd154c3c423b8c3faf719557768cd7376e36f"
FINGERPRINT = "sha256:" + "ab" * 32
HOST_A, HOST_B = "a.example.invalid", "b.example.invalid"
URL_A, URL_B = f"wss://{HOST_A}:8443/ws", f"wss://{HOST_B}:8443/ws"
NEW_A = f"wss://{HOST_A}:9443/ws"
FAILURE_A = "A operation refused at controlled command boundary"
CASES = (
    *(f"{kind}_{outcome}" for kind in ("remove", "update", "install", "configure")
      for outcome in ("success", "failure")),
    "remove_reentrant", "update_reentrant", "configure_reentrant",
    "remove_cross_failure", "update_cross_failure",
)


@pytest.fixture(scope="module")
def vps_sources(request, tmp_path_factory):
    revision = request.config.getoption("--ui-baseline-revision")
    if not revision:
        return ROOT
    assert revision == REVISION
    archive = EVIDENCE / "baseline-de6cd15.tar"
    assert hashlib.sha256(archive.read_bytes()).hexdigest() == archive.with_suffix(".sha256").read_text().strip()
    target = tmp_path_factory.mktemp("vps-context-immutable")
    with tarfile.open(archive) as saved:
        assert saved.pax_headers["comment"] == REVISION
        saved.extractall(target, filter="data")
    shutil.copyfile(__file__, target / "tests/unit" / Path(__file__).name)
    return target


@pytest.mark.parametrize("case", CASES)
def test_accepted_vps_operation_survives_escape_and_dialog_reuse(
    case, vps_sources, request, tmp_path, monkeypatch, settings,
):
    if os.environ.get("MDA_VPS_CONTEXT_CHILD") != case:
        run_isolated_child(
            vps_sources / "tests/unit" / Path(__file__).name, request.node.name,
            tmp_path, timeout=35, env={**os.environ, "MDA_VPS_CONTEXT_CHILD": case},
            pytest_args=("-c", str(vps_sources / "pyproject.toml")), cwd=vps_sources,
        )
        return
    import mediadl
    from mediadl.services import vps_install
    from mediadl.ui.controllers import watch_controller

    for module, relative in ((mediadl, "src/mediadl/__init__.py"),
                             (vps_install, "src/mediadl/services/vps_install.py"),
                             (watch_controller, "src/mediadl/ui/controllers/watch_controller.py")):
        assert Path(module.__file__).resolve() == ROOT / relative
    print("VPS_SOURCES", json.dumps({"root": str(ROOT), "cwd": str(Path.cwd()),
          "sha256": {str(Path(m.__file__).relative_to(ROOT)):
                     hashlib.sha256(Path(m.__file__).read_bytes()).hexdigest()
                     for m in (vps_install, watch_controller)}}), flush=True)
    lab = VpsScene(tmp_path, monkeypatch, settings, case)
    try:
        lab.start()
        lab.journey()
    finally:
        lab.close()
    print("VPS_RESULT", json.dumps(lab.report, ensure_ascii=True), flush=True)
    assert not lab.violations, "\n".join(lab.violations)


class VpsScene:
    """One real Qt scene, installer, Watch and durable private server registry."""

    def __init__(self, root, monkeypatch, settings, case):
        self.root, self.patch, self.settings = root, monkeypatch, settings
        self.kind, self.outcome = case.split("_", 1)
        self.delivery = "reentrant" if self.outcome == "reentrant" else "held"
        self.cross_dialog = self.outcome == "cross_failure"
        if self.outcome == "reentrant":
            self.outcome = "success"
        elif self.cross_dialog:
            self.outcome = "failure"
        self.case = case
        self.entered, self.release = threading.Event(), threading.Event()
        self.calls, self.checks, self.violations, self.warnings = [], [], [], []
        self.report = {"case": case, "windows": 0, "realSshConnections": 0}
        self.app = self.engine = self.window = self.watch = self.installer = None
        self.persistence = self.heartbeat = None
        self.ticks = 0
        self.components, self.busy_reopens = [], []

    def wait(self, predicate, reason, seconds=5):
        deadline = time.monotonic() + seconds
        while not predicate():
            assert time.monotonic() < deadline, reason
            self.app.processEvents()
            time.sleep(0.002)
        self.app.processEvents()

    def check(self, condition, reason):
        if not condition:
            self.violations.append(reason)

    def start(self):
        from PySide6.QtCore import Property, QObject, QTimer, QUrl
        from PySide6.QtGui import QGuiApplication
        from PySide6.QtQml import QQmlComponent, QQmlEngine, qmlRegisterSingletonInstance
        from PySide6.QtQuick import QQuickWindow  # noqa: F401

        from mediadl.config.settings import ServerEntry
        from mediadl.config.theme import load_pack
        from mediadl.services import vps_install
        from mediadl.services.cookies import CookieService
        from mediadl.services.settings_persistence import SettingsPersistence
        from mediadl.ui.controllers import playback_controller, watch_controller
        from mediadl.utils import paths

        self.app = QGuiApplication.instance() or QGuiApplication([])
        assert isinstance(self.app, QGuiApplication)
        self.app.setQuitOnLastWindowClosed(False)
        self.gui_thread = threading.get_ident()
        self.file = self.root / "server-registry.json"
        self.patch.setattr(paths, "settings_path", lambda: self.file)
        runtime = self.root / "runtime"
        runtime.mkdir(mode=0o700)
        self.patch.setattr(paths, "runtime_dir", lambda: runtime)
        self.patch.setattr(playback_controller.PlaybackController, "_install_hotkeys", lambda _s: None)
        # Discovery is not this transaction. Record real Watch's selected check
        # without opening DNS/TLS/HTTP or changing its result-handling methods.
        self.patch.setattr(watch_controller.ServerLoad, "check", self.record_check)
        self.settings.watch.servers = [
            ServerEntry(id="A", name="Server A", url=URL_A, fingerprint=FINGERPRINT, mine=True),
            ServerEntry(id="B", name="Server B", url=URL_B, fingerprint=FINGERPRINT, mine=True),
        ]
        self.settings.watch.current_server = "A"
        self.persistence = SettingsPersistence(self.settings)
        self.persistence.request_save()
        self.wait(lambda: self.persistence.saved, "initial server registry was not durable")
        self.watch = watch_controller.WatchController(self.settings, CookieService(self.settings), object())
        self.installer = vps_install.VpsInstaller()

        def command(remote, password):
            self.calls.append({"host": remote._target.host, "thread": threading.get_ident(),
                               "passwordAccepted": password == "owned-test-password"})
            self.entered.set()
            if not self.release.wait(15):
                raise vps_install.InstallError("test command boundary was not released")
            if self.outcome == "failure":
                raise vps_install.InstallError(FAILURE_A)
            if self.kind in ("install", "update"):
                return vps_install.Installed(address=NEW_A, fingerprint=FINGERPRINT)
            if self.kind == "configure":
                return 4_000_000_000
            return None

        remote_class = {"remove": vps_install.VpsRemove, "configure": vps_install.VpsConfigure,
                        "install": vps_install.VpsInstall, "update": vps_install.VpsInstall}[self.kind]
        self.patch.setattr(remote_class, "run", command)
        # A mistake in the scene cannot escape the controlled command boundary.
        self.patch.setattr(vps_install.Remote, "_connect", lambda *_a, **_k: pytest.fail("unexpected real SSH"), raising=False)

        class ThemeSource(QObject):
            tokens = Property("QVariantMap", lambda _self: load_pack().tokens(), constant=True)

        self.theme = ThemeSource()
        qmlRegisterSingletonInstance(ThemeSource, "MdaTheme", 1, 0, "ThemeSource", self.theme)
        self.engine = QQmlEngine()
        self.engine.warnings.connect(lambda entries: self.warnings.extend(e.toString() for e in entries))
        self.engine.addImportPath(str(paths.qml_root()))
        self.engine.rootContext().setContextProperty("watchController", self.watch)
        self.engine.rootContext().setContextProperty("vpsInstaller", self.installer)
        component = QQmlComponent(self.engine)
        self.components.append(component)
        component.setData(b'''
            import QtQuick
            import QtQuick.Controls.Basic
            import "dialogs"
            ApplicationWindow {
                width: 1100; height: 900; visible: true
                InstallServerDialog { objectName: "install"; controller: watchController; installer: vpsInstaller }
                RemoveServerDialog { objectName: "remove"; controller: watchController; installer: vpsInstaller }
                ServerSettingsDialog { objectName: "configure"; controller: watchController; installer: vpsInstaller }
                ServerLogsDialog { objectName: "logs"; installer: vpsInstaller }
                HostKeyDialog { objectName: "hostkey"; installer: vpsInstaller }
            }
        ''', QUrl.fromLocalFile(str(paths.qml_root() / "vps-context-scene.qml")))
        self.window = component.create()
        assert self.window is not None, [e.toString() for e in component.errors()]
        QQmlEngine.setObjectOwnership(self.window, QQmlEngine.ObjectOwnership.CppOwnership)
        self.dialog = self.window.findChild(QObject, "install" if self.kind == "update" else self.kind)
        assert self.dialog is not None
        self.report["windows"] = 1
        self.heartbeat = QTimer()
        self.heartbeat.setInterval(5)
        self.heartbeat.timeout.connect(self.tick)
        self.heartbeat.start()

    def tick(self):
        self.ticks += 1

    def record_check(self, *args, **kwargs):
        self.checks.append(args[0] if args else kwargs.get("server_id"))

    def form(self):
        from tests.unit.test_server_buttons_qml import _find

        forms = _find(self.dialog, "SshCredentialsForm")
        assert len(forms) == 1
        return forms[0]

    def show(self, server):
        host = HOST_A if server == "A" else HOST_B
        kind = getattr(self, "kind_of_view", self.kind)
        if kind == "remove":
            self.dialog.show(server, host, f"Server {server}")
        elif kind == "configure":
            self.dialog.show(server, host, 2000, "owned test free space")
        elif kind == "install" and server == "A":
            self.dialog.show()
            self.form().setProperty("address", host)
        else:
            self.dialog.showForUpdate(server, host, f"Server {server}")

    def journey(self):
        from PySide6.QtCore import Qt
        from PySide6.QtTest import QTest

        from mediadl.config.settings import AppSettings
        from tests.unit.test_server_buttons_qml import _find, _press

        self.show("A")
        self.wait(lambda: self.dialog.property("opened"), "A dialog did not open")
        self.form().setProperty("password", "owned-test-password")
        button_text = {"remove": "\u0421\u043d\u044f\u0442\u044c", "update": "\u041e\u0431\u043d\u043e\u0432\u0438\u0442\u044c",
                       "install": "\u0423\u0441\u0442\u0430\u043d\u043e\u0432\u0438\u0442\u044c", "configure": "\u041f\u0440\u0438\u043c\u0435\u043d\u0438\u0442\u044c"}[self.kind]
        buttons = _find(self.dialog, "AppButton", button_text)
        assert len(buttons) == 1 and buttons[0].property("enabled")
        _press(buttons[0])
        self.wait(self.entered.is_set, "real installer task did not reach held command")
        assert self.installer.busy and len(self.calls) == 1
        assert self.calls[0]["host"] == HOST_A
        assert self.calls[0]["thread"] != self.gui_thread
        assert self.calls[0]["passwordAccepted"]
        before = self.ticks
        self.wait(lambda: self.ticks >= before + 3, "held command blocked Qt heartbeat")
        assert {e.id for e in self.settings.watch.servers} == {"A", "B"}

        # Deliver a real Escape to the scene. Safe implementations may keep
        # the busy modal open. The public show(B) must also resist retargeting
        # an accepted operation, or isolate B from A's eventual result.
        if self.delivery == "reentrant":
            def reopen():
                if not self.installer.busy:
                    self.busy_reopens.append("B")
                    self.show("B")
            self.installer.busyChanged.connect(reopen)
        else:
            QTest.keyClick(self.window, Qt.Key.Key_Escape)
            self.wait(lambda: not self.dialog.property("visible") or self.dialog.property("opened"),
                      "Escape transition did not settle")
            self.report["escapeClosedA"] = not bool(self.dialog.property("visible"))
            if self.cross_dialog:
                from PySide6.QtCore import QObject

                self.kind_of_view = "install" if self.kind == "remove" else "configure"
                self.dialog = self.window.findChild(QObject, self.kind_of_view)
                assert self.dialog is not None
            self.show("B")
            self.app.processEvents()
        showing_b = self.form().property("address") == HOST_B
        self.report["showingBWhileAHeld"] = showing_b
        assert len(self.calls) == 1 and self.installer.busy
        self.checks.clear()
        self.release.set()
        self.wait(lambda: not self.installer.busy, "installer did not acknowledge result")
        self.wait(lambda: self.installer._pool.waitForDone(0), "installer pool did not physically exit")
        self.wait(lambda: self.persistence.saved, "server registry result was not durable")
        self.app.processEvents()
        rows = {e.id: e.model_dump() for e in self.settings.watch.servers}
        durable = AppSettings.load(self.file)
        disk = {e.id: e.model_dump() for e in durable.watch.servers}
        self.check(rows == disk, "runtime server registry differs from durable reload")
        self.check("B" in rows and rows["B"]["url"] == URL_B and rows["B"]["name"] == "Server B",
                   "late A result removed, renamed, or replaced unrelated server B")
        if self.outcome == "failure":
            self.check(set(rows) == {"A", "B"} and rows.get("A", {}).get("url") == URL_A,
                       "failed A operation changed the server registry")
            logs = _find(self.dialog, "ProgressLog")
            assert len(logs) == 1
            self.check(not showing_b or FAILURE_A not in str(logs[0].property("last")),
                       "failure of A was displayed as the failure of newly selected B")
        elif self.kind == "remove":
            self.check(set(rows) == {"B"}, "remove A completion did not remove exactly A")
        elif self.kind in ("install", "update"):
            new_rows = [r for r in rows.values() if r["url"] == NEW_A]
            self.check(len(new_rows) == 1, "successful install/update A was not durably remembered once")
            if new_rows:
                expected_name = HOST_A if self.kind == "install" else "Server A"
                self.check(new_rows[0]["name"] == expected_name,
                           "successful A operation used the newly displayed B name")
            if self.kind == "update":
                self.check("A" not in rows, "successful update A left its replaced entry")
        else:
            self.check(set(rows) == {"A", "B"}, "configure unexpectedly changed server membership")
            self.check(self.checks == ["A"], f"configure A refreshed a different server: {self.checks}")
        self.check(len(self.calls) == 1, "show B created another SSH operation")
        if self.delivery == "reentrant":
            self.check(self.busy_reopens == ["B"], "completion did not publish exactly one admission ACK")
            self.check(self.form().property("address") == HOST_B and self.dialog.property("visible"),
                       "late A terminal callback closed or retargeted B opened by the idle notification")
        self.check(not self.warnings, "QML warnings: " + " | ".join(self.warnings))
        self.report.update(calls=self.calls, refreshedServers=self.checks, serverRows=list(rows.values()),
                           durableRows=list(disk.values()), heartbeatTicks=self.ticks,
                           violations=self.violations)

    def close(self):
        # Release the only controlled boundary before requesting any owner
        # cleanup. This finally is registered before constructing Qt owners.
        self.release.set()
        if self.installer is not None:
            self.installer.shutdown()
            self.wait(lambda: self.installer._pool.waitForDone(0), "owned VPS task survived cleanup")
        if self.watch is not None:
            self.watch.shutdown()
            self.wait(lambda: self.watch.drained, "Watch did not physically drain")
        if self.persistence is not None:
            self.persistence.begin_shutdown()
            self.wait(lambda: self.persistence.drained, "settings writer did not physically drain")
            assert self.persistence.saved
        if self.heartbeat is not None:
            self.heartbeat.stop()
        if self.window is not None:
            self.window.close()
            self.window.deleteLater()
        if self.engine is not None:
            self.engine.deleteLater()
        if self.app is not None:
            from PySide6.QtCore import QCoreApplication, QEvent

            QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
            self.app.processEvents()
        self.report["cleanup"] = {"heldBoundaryReleased": True, "installerPoolIdle": True,
                                  "watchDrained": True, "settingsDrained": True}
