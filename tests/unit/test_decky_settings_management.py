"""Явное управление уже установленным Decky-плагином из настроек."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from mediadl.services import decky_install, installer
from mediadl.ui.controllers.app_controller import AppController


@pytest.fixture
def installed(tmp_path, monkeypatch):
    release = tmp_path / "os-release"
    release.write_text("ID=steamos\n", encoding="utf-8")
    homebrew = tmp_path / "homebrew"
    loader = homebrew / "services" / "PluginLoader"
    loader.parent.mkdir(parents=True)
    loader.write_bytes(b"loader")
    plugin = homebrew / "plugins" / "MDA"
    plugin.mkdir(parents=True)
    (plugin / "plugin.json").write_text(json.dumps({"name": "MDA", "author": "Dilichan"}))
    (plugin / "package.json").write_text(json.dumps({"version": "0.4.0.6"}))
    archive = tmp_path / "MDA.zip"
    archive.write_bytes(b"archive")
    real_detect = decky_install.detect_offer

    def detect(**kwargs):
        return real_detect(platform="linux", os_release=release, homebrew=homebrew,
                           archive=archive, version="0.4.0.6", **kwargs)

    monkeypatch.setattr(decky_install, "detect_offer", detect)
    return homebrew, release, archive


def _controller(settings):
    return AppController(SimpleNamespace(settings=settings))


def _until(qapp, predicate):
    deadline = time.monotonic() + 3
    while not predicate() and time.monotonic() < deadline:
        qapp.processEvents()
        time.sleep(.005)
    assert predicate(), "Не получен результат фоновой операции"


def test_current_version_is_manageable_without_automatic_offer(installed, settings, qapp):
    """Равные версии скрывают авто-приглашение, но не ручное восстановление."""
    control = _controller(settings)
    requested = []
    control.deckyPluginOfferRequested.connect(lambda: requested.append(True))
    assert control.deckyPluginInstalled
    assert not control.requestDeckyPluginIfNeeded()
    control.requestDeckyPluginReinstall()
    assert requested == [True]
    assert control.deckyPluginIsReinstall


@pytest.mark.parametrize("operation", ["install", "remove"])
@pytest.mark.parametrize("fails", [False, True])
def test_management_runs_off_gui_thread_and_reports_result(installed, settings, qapp, monkeypatch, operation, fails):
    """Медленный/отказавший Decky не блокирует GUI; повторное нажатие не дублирует работу."""
    control = _controller(settings)
    entered, release = threading.Event(), threading.Event()
    calls = []
    gui_thread = threading.get_ident()

    def work(argument, *, stop=None):
        calls.append((argument, threading.get_ident()))
        entered.set()
        assert release.wait(2), "GUI был заблокирован вызовом Decky"
        if fails:
            raise decky_install.DeckyInstallError("Decky временно недоступен")

    monkeypatch.setattr(decky_install, "reinstall_plugin" if operation == "install" else "uninstall_plugin", work)
    changed = []
    control.deckyPluginStateChanged.connect(lambda: changed.append(control.deckyPluginState))
    if operation == "install":
        control.requestDeckyPluginReinstall()
        action = control.installDeckyPlugin
    else:
        action = control.uninstallDeckyPlugin
    try:
        action()
        assert entered.wait(1)
        assert control.deckyPluginBusy
        action()
        assert len(calls) == 1
        assert calls[0][1] != gui_thread
        if operation == "install":
            assert calls[0][0].archive == installed[2]
            assert calls[0][0].version == calls[0][0].installed_version
        else:
            assert calls[0][0] == installed[0]
    finally:
        release.set()
        _until(qapp, lambda: not control.deckyPluginBusy)
    assert changed
    assert control.deckyPluginDetail
    if fails:
        assert "недоступен" in control.deckyPluginDetail
        assert control.deckyPluginInstalled
    elif operation == "remove":
        assert not control.deckyPluginInstalled
    else:
        assert control.deckyPluginInstalled


@pytest.mark.parametrize("missing", ["steamos", "loader"])
def test_management_hidden_without_steamos_or_decky(installed, settings, qapp, missing):
    """Чужая система и SteamOS без загрузчика не получают действий Decky."""
    homebrew, release, _archive = installed
    if missing == "steamos":
        release.write_text("ID=ubuntu\n", encoding="utf-8")
    else:
        (homebrew / "services" / "PluginLoader").unlink()
    control = _controller(settings)
    assert not control.deckyPluginInstalled


def test_linux_settings_expose_sibling_uninstaller(tmp_path, monkeypatch, settings, qapp, settings_controller_factory):
    """Установленная AppImage с uninstall.sh видна тонкому контроллеру настроек."""
    from tests.unit.test_uninstall_button import Boot

    appimage = tmp_path / "MDA.AppImage"
    appimage.write_bytes(b"ELF")
    (tmp_path / "uninstall.sh").write_text("#!/bin/sh\n")
    monkeypatch.setattr(installer.sys, "platform", "linux")
    monkeypatch.setenv("APPIMAGE", str(appimage))
    control = settings_controller_factory(Boot())
    assert control.canUninstall


def test_reinstall_removes_current_package_before_submitting_fresh_install(installed, monkeypatch):
    """Старая package.json той же версии не может подтвердить новую установку."""
    homebrew, _release, archive = installed
    calls = []
    monkeypatch.setattr(decky_install, "uninstall_plugin", lambda path, **_kwargs: calls.append(("remove", path)))
    monkeypatch.setattr(decky_install, "install_plugin", lambda offer, **_kwargs: calls.append(("install", offer)))
    offer = decky_install.DeckyOffer(archive, homebrew, "0.4.0.6", "0.4.0.6")
    decky_install.reinstall_plugin(offer)
    assert calls[0] == ("remove", homebrew)
    assert calls[1][0] == "install"
    assert calls[1][1].archive == archive
    assert calls[1][1].installed_version == ""


def test_failed_reinstall_after_removal_can_retry_without_claiming_installed(installed, settings, qapp, monkeypatch):
    """Удаление удалось, установка отказала: осталось состояние отказа и работающий повтор."""
    control = _controller(settings)
    manifest = installed[0] / "plugins" / "MDA" / "plugin.json"
    contents = manifest.read_bytes()

    def failed(_offer, *, stop=None):
        manifest.unlink()
        raise decky_install.DeckyInstallError("повторите установку")

    monkeypatch.setattr(decky_install, "reinstall_plugin", failed)
    control.requestDeckyPluginReinstall()
    control.installDeckyPlugin()
    _until(qapp, lambda: not control.deckyPluginBusy)
    assert not control.deckyPluginInstalled
    assert control.deckyPluginState == "failed"
    offered = []

    def retry(offer, *, stop=None):
        offered.append(offer)
        manifest.write_bytes(contents)

    monkeypatch.setattr(decky_install, "install_plugin", retry)
    control.installDeckyPlugin()
    _until(qapp, lambda: not control.deckyPluginBusy)
    assert len(offered) == 1
    assert offered[0].installed_version == ""
    assert control.deckyPluginInstalled
    assert control.deckyPluginState == "installed"


def test_settings_qml_requires_confirmation_and_hides_other_groups():
    """Настоящие QML-кнопки: видимость, открытие диалога и отдельное подтверждение."""
    import mediadl

    env = {**os.environ, "QT_QPA_PLATFORM": "offscreen", "QT_QUICK_BACKEND": "software",
           "PYTHONPATH": os.pathsep.join((str(Path(mediadl.__file__).resolve().parents[1]),
                                         str(Path(__file__).resolve().parents[2])))}
    result = subprocess.run([sys.executable, str(Path(__file__).resolve()), "--qml"],
                            env=env, capture_output=True, timeout=90)
    assert result.returncode == 0, (result.stdout + result.stderr).decode(errors="replace")


def _qml_probe():
    from checks.common import Loop, start_application, walk

    offer = decky_install.DeckyOffer(Path("MDA.zip"), Path("homebrew"), "1", "1")
    decky_install.detect_offer = lambda **_kwargs: offer
    decky_install.managed_plugin = lambda _homebrew: True
    called = []
    decky_install.uninstall_plugin = lambda _homebrew, **_kwargs: called.append(True)
    stand = start_application()
    loop = Loop()
    control = stand.controllers["app"]
    control.navigateTo("settings")
    loop.pump(.15)
    page = next(item for item in walk(stand.window) if item.property("settingsGroup") == "general")

    def buttons(text):
        return [item for item in walk(stand.window) if item.property("text") == text
                and hasattr(item, "clicked") and item.property("visible")]

    assert buttons("Переустановить плагин")
    assert len(buttons("Удалить плагин")) == 1
    page.setProperty("settingsGroup", "download")
    loop.pump(.05)
    assert not buttons("Переустановить плагин")
    assert not buttons("Удалить плагин")
    page.setProperty("settingsGroup", "general")
    loop.pump(.05)
    buttons("Удалить плагин")[0].clicked.emit()
    loop.pump(.05)
    assert not called, "Первое нажатие удалило плагин без подтверждения"
    confirmation = next(item for item in walk(stand.window)
                        if item.property("title") == "Удалить плагин Decky?")
    assert loop.wait_for(lambda: confirmation.property("opened"), seconds=3)
    confirm_button = next(item for item in walk(confirmation)
                          if item.property("text") == "Удалить плагин" and hasattr(item, "clicked"))
    confirm_button.clicked.emit()
    deadline = time.monotonic() + 3
    while not called and time.monotonic() < deadline:
        loop.pump(.02)
    assert called == [True]
    assert loop.wait_for(lambda: any(item.property("message") == "Плагин MDA удалён из Decky Loader."
                                    and item.property("kind") == "success"
                                    for item in walk(stand.window)), seconds=3)
    stand.application._on_quit()


if __name__ == "__main__":
    _qml_probe()
