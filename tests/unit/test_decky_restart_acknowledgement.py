"""Disk installation has a durable, explicit Steam restart acknowledgement.

The complete application/QML and real AppController run in one isolated GUI
child per user journey. Only the external installer is held at its boundary;
the native Qt worker, queued result, Main dialog and Settings bindings are real.
An optional immutable source archive supplies the reverse check without vendor
links, an installed application or the user's profile.
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import re
import shutil
import subprocess
import tarfile
import threading
import time
from pathlib import Path

import pytest

from tests.unit.isolated_child import run_isolated_child

ROOT = Path(__file__).resolve().parents[2]
SOURCE_FILES = (
    "src/mediadl/ui/controllers/app_controller.py",
    "src/mediadl/ui/qml/Main.qml",
    "src/mediadl/ui/qml/dialogs/DeckyInstallDialog.qml",
    "src/mediadl/ui/qml/pages/SettingsPage.qml",
)
CASES = ("install", "update", "reinstall", "failure", "cancel")


@pytest.fixture(scope="module")
def restart_sources(tmp_path_factory):
    revision = os.environ.get("MDA_DECKY_RESTART_BASELINE_REVISION", "")
    if not revision:
        return ROOT
    assert re.fullmatch(r"[0-9a-f]{40}", revision), "baseline must be an immutable full git SHA"
    source = subprocess.check_output([
        "git", "archive", revision, "src", "pyproject.toml", "tests/conftest.py",
        "tests/__init__.py", "tests/real_player_guard.py", "tests/unit/__init__.py",
        "tests/unit/isolated_child.py", "tests/unit/test_server_buttons_qml.py",
    ], cwd=ROOT)
    target = tmp_path_factory.mktemp("decky-restart-red")
    with tarfile.open(fileobj=io.BytesIO(source)) as archive:
        archive.extractall(target, filter="data")
    shutil.copyfile(__file__, target / "tests/unit" / Path(__file__).name)
    print("IMMUTABLE_DECKY_UI", revision, hashlib.sha256(source).hexdigest(), flush=True)
    return target


@pytest.mark.parametrize("case", CASES)
def test_restart_acknowledgement_journey(case, restart_sources, request, tmp_path, monkeypatch,
                                       settings, database):
    if os.environ.get("MDA_DECKY_RESTART_GUI_CHILD") != case:
        environment = {
            key: value for key, value in os.environ.items()
            if key != "MDA_DECKY_RESTART_BASELINE_REVISION"
        }
        environment.update({
            "MDA_DECKY_RESTART_GUI_CHILD": case, "QT_QPA_PLATFORM": "offscreen",
            "QT_QUICK_BACKEND": "software", "QSG_RHI_BACKEND": "software",
        })
        run_isolated_child(
            restart_sources / "tests/unit" / Path(__file__).name, request.node.name,
            tmp_path, timeout=75, env=environment,
            pytest_args=("-c", str(restart_sources / "pyproject.toml")), cwd=restart_sources,
        )
        return
    _gui_journey(case, tmp_path, monkeypatch, settings, database)


def _gui_journey(case, tmp_path, monkeypatch, settings, database):
    from PySide6.QtCore import QCoreApplication, QMetaObject, QTimer
    from PySide6.QtGui import QGuiApplication

    from mediadl.app import application as app_module
    from mediadl.app.bootstrap import BootstrapResult
    from mediadl.services import decky_install
    from mediadl.ui.controllers import app_controller as controller_module
    from mediadl.utils import paths
    from tests.unit.test_server_buttons_qml import _find, _press

    assert QCoreApplication.instance() is None, "GUI must be the first Qt application in its child"
    assert Path(controller_module.__file__).resolve() == ROOT / SOURCE_FILES[0]
    assert paths.qml_root().resolve() == ROOT / "src/mediadl/ui/qml"
    print("DECKY_UI_SOURCES", json.dumps({
        name: hashlib.sha256((ROOT / name).read_bytes()).hexdigest() for name in SOURCE_FILES
    }), flush=True)
    settings.general.theme = "dark"
    homebrew = tmp_path / "homebrew"
    plugin = homebrew / "plugins/MDA"
    archive = tmp_path / "MDA.zip"
    archive.write_bytes(b"fixture archive; only the external installer is replaced")
    old_version = "2" if case == "reinstall" else ("1" if case == "update" else "")

    def publish_disk():
        plugin.mkdir(parents=True, exist_ok=True)
        (plugin / "plugin.json").write_text(json.dumps({"name": "MDA", "author": "Dilichan"}))
        (plugin / "package.json").write_text(json.dumps({"version": "2"}))

    if old_version:
        publish_disk()
        (plugin / "package.json").write_text(json.dumps({"version": old_version}))
    offer = decky_install.DeckyOffer(archive, homebrew, "2", old_version)
    monkeypatch.setattr(decky_install, "detect_offer", lambda **_kwargs: offer)
    entered, release, returned = threading.Event(), threading.Event(), threading.Event()
    calls = []
    gui_thread = threading.get_ident()

    def install(argument, *, stop=None):
        calls.append((argument, threading.get_ident()))
        entered.set()
        try:
            assert release.wait(5), "external installer waited while the GUI was blocked"
            if case == "failure":
                raise decky_install.DeckyInstallError("Fixture Decky unavailable")
            # A late external effect may complete despite cancellation. The real
            # controller must still reject its queued success after shutdown.
            publish_disk()
        finally:
            returned.set()

    monkeypatch.setattr(decky_install, "install_plugin", install)
    monkeypatch.setattr(decky_install, "reinstall_plugin", install)
    owner = app_module.Application(BootstrapResult(settings, database, tmp_path / "mda.log", None, None))
    heartbeat = []
    timer = None

    def pump_until(predicate, message, seconds=5):
        deadline = time.monotonic() + seconds
        while not predicate() and time.monotonic() < deadline:
            owner.qt_app.processEvents()
            time.sleep(0.005)
        assert predicate(), message

    def pump_turns():
        count = len(heartbeat)
        pump_until(lambda: len(heartbeat) >= count + 3, "Qt heartbeat stopped")

    try:
        app = owner.create(["mda-decky-restart-test"])
        assert isinstance(app, QGuiApplication)
        controls = owner.build_controllers()
        engine = owner.load_qml()
        window = engine.rootObjects()[0]
        control = controls["app"]
        timer = QTimer(app)
        timer.setInterval(5)
        timer.timeout.connect(lambda: heartbeat.append(1))
        timer.start()
        dialogs = _find(window, "DeckyInstallDialog")
        assert len(dialogs) == 1
        dialog = dialogs[0]
        if case == "reinstall":
            assert not control.requestDeckyPluginIfNeeded()
            control.requestDeckyPluginReinstall()
        else:
            assert control.requestDeckyPluginIfNeeded()
        pump_until(lambda: dialog.property("opened"), "Decky offer dialog never opened")
        initial_title = dialog.property("title")
        label = "Переустановить" if case == "reinstall" else ("Обновить" if case == "update" else "Установить")
        button = _find(dialog, "AppButton", label)
        assert len(button) == 1
        _press(button[0])
        pump_until(entered.is_set, "real background installer never entered")
        assert control.deckyPluginBusy and calls[0][1] != gui_thread
        _press(button[0])
        control.installDeckyPlugin()
        pump_turns()
        assert len(calls) == 1, "a double click admitted a duplicate installer"
        assert not _find(dialog, "AppButton", "Понятно"), "success acknowledgement appeared before disk success"

        if case == "cancel":
            changes = []
            control.deckyPluginStateChanged.connect(lambda: changes.append(control.deckyPluginState))
            control.shutdown()
            before = list(changes)
            release.set()
            pump_until(lambda: returned.is_set() and control._decky_jobs.idle, "cancelled installer did not drain")
            pump_turns()
            assert changes == before and control.deckyPluginState != "installed"
            assert not _find(dialog, "AppButton", "Понятно")
            assert not any(item.property("kind") == "success" for item in _find(window, ""))
            return

        release.set()
        pump_until(lambda: not control.deckyPluginBusy and control._decky_jobs.idle, "Decky result never drained")
        pump_turns()
        if case == "failure":
            assert control.deckyPluginState == "failed" and dialog.property("opened")
            assert "Fixture Decky unavailable" in control.deckyPluginDetail
            assert not _find(dialog, "AppButton", "Понятно")
            assert len(_find(dialog, "AppButton", "Повторить")) == 1
            assert not any(item.property("kind") == "success" for item in _find(window, ""))
            return

        assert control.deckyPluginState == "installed" and control.deckyPluginInstalled
        assert decky_install.installed_plugin_version(homebrew) == "2"
        detail = control.deckyPluginDetail
        violations = []
        if "steam" not in detail.casefold() or "перезапуст" not in detail.casefold():
            violations.append(f"confirmed disk success lacks an explicit Steam restart instruction: {detail!r}")
        if not dialog.property("opened"):
            violations.append("Main closed the success dialog before user acknowledgement")
            # Preserve this independent failure, then inspect the success-state
            # controls themselves instead of masking their second defect.
            QMetaObject.invokeMethod(dialog, "open")
            pump_until(lambda: dialog.property("opened"), "could not inspect success dialog")
        title = str(dialog.property("title"))
        if title == initial_title or not any(word in title.casefold() for word in ("установлен", "готов")):
            violations.append(f"success dialog still presents an installation offer title: {title!r}")
        buttons = [item for item in _find(dialog, "AppButton") if item.property("visible")]
        labels = [item.property("text") for item in buttons]
        if labels != ["Понятно"]:
            violations.append(f"success needs exactly one acknowledgement, not another installation action: {labels!r}")
        success_toasts = [item for item in _find(window, "")
                          if item.property("kind") == "success" and item.property("message") == detail]
        if success_toasts:
            violations.append("Main duplicates durable success with an expiring success toast")
        pump_turns()
        assert dialog.property("opened"), "success disappeared without acknowledgement"
        acknowledge = _find(dialog, "AppButton", "Понятно")
        if acknowledge:
            _press(acknowledge[0])
        else:
            QMetaObject.invokeMethod(dialog, "close")
        pump_until(lambda: not dialog.property("opened"), "acknowledgement did not close the dialog")
        pump_turns()
        assert len(calls) == 1, "acknowledgement started a second installer"
        assert control.deckyPluginState == "installed" and control.deckyPluginDetail == detail
        control.navigateTo("settings")
        pump_turns()
        pages = _find(window, "SettingsPage")
        assert len(pages) == 1
        page = pages[0]
        page.setProperty("settingsGroup", "general")
        pump_turns()
        messages = [item for item in _find(page, "", detail) if item.property("visible")]
        if not messages:
            violations.append("Settings hides the restart instruction after the dialog is acknowledged")
        assert not violations, "\n".join(violations)
    finally:
        release.set()
        if owner.qt_app is not None:
            if timer is not None:
                timer.stop()
            owner._on_quit()
            assert owner._shutdown_complete, "application did not physically drain its owned resources"
