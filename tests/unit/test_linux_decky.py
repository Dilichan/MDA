"""Контракт AppImage и плагина Decky."""

from __future__ import annotations

import json
from pathlib import Path

from mediadl.services import linux_integration
from mediadl.ui.bridge import API_VERSION

ROOT = Path(__file__).resolve().parents[2]


def test_plugin_and_service_use_one_api_version():
    backend = (ROOT / "linux" / "decky" / "main.py").read_text(encoding="utf-8")
    assert f"API_VERSION = {API_VERSION}" in backend


def test_gaming_mode_can_forget_an_unreachable_server_locally():
    """Карточка сервера даёт локальное удаление без SSH-полей и пароля."""
    frontend = (ROOT / "linux" / "decky" / "src" / "index.tsx").read_text(
        encoding="utf-8"
    )

    assert 'act("server.remove", { id: server.id })' in frontend
    assert "Убрать из приложения" in frontend


def test_plugin_reload_does_not_quit_the_shared_mda_service():
    backend = (ROOT / "linux" / "decky" / "main.py").read_text(encoding="utf-8")
    unload = backend.split("async def _unload", 1)[1].split("async def status", 1)[0]
    assert "app.quit" not in unload


def test_room_browser_supports_current_decky_contract_and_releases_cef():
    frontend = (ROOT / "linux" / "decky" / "src" / "roomWindow.tsx").read_text(
        encoding="utf-8"
    )
    index = (ROOT / "linux" / "decky" / "src" / "index.tsx").read_text(encoding="utf-8")
    assert "BrowserContainer" in frontend
    assert "internal.LoadURL" in frontend
    assert "internal?.Destroy?.()" in frontend
    assert "addGlobalComponent" in index
    assert "removeGlobalComponent" in index


def test_decky_manifest_is_current_loader_format():
    manifest = json.loads((ROOT / "linux" / "decky" / "plugin.json").read_text(encoding="utf-8"))
    assert manifest["name"] == "MDA"
    assert manifest["api_version"] == 1
    assert "_root" not in manifest["flags"]


def test_plugin_is_built_before_and_embedded_into_appimage():
    builder = (ROOT / "scripts" / "build_linux.ps1").read_text(encoding="utf-8")
    spec = (ROOT / "linux" / "build" / "mda_linux.spec").read_text(encoding="utf-8")

    assert builder.index("build_decky.ps1") < builder.index("docker run")
    assert 'ROOT / "linux" / "builds" / "MDA.zip"' in spec
    assert 'datas.append((str(DECKY_ARCHIVE), "mediadl"))' in spec


def test_player_bundle_cannot_mix_ubuntu_pipewire_with_steamos_modules():
    dockerfile = (ROOT / "linux" / "build" / "Dockerfile").read_text(encoding="utf-8")
    spec = (ROOT / "linux" / "build" / "mda_linux.spec").read_text(encoding="utf-8")

    assert "libpipewire-0.3-dev" not in dockerfile
    assert "-Dpipewire=disabled" in dockerfile
    assert '"libpipewire-0.3.so"' in spec
    assert '"libspa-"' in spec


def test_appimage_installs_launcher_and_user_service(tmp_path, monkeypatch):
    appimage = tmp_path / "MDA.AppImage"
    appimage.write_bytes(b"app")
    data = tmp_path / "data"
    config = tmp_path / "config"
    monkeypatch.setattr(linux_integration.sys, "platform", "linux")
    monkeypatch.setenv("APPIMAGE", str(appimage))
    monkeypatch.setattr(linux_integration.paths, "app_data_dir", lambda: data)
    monkeypatch.setattr(linux_integration.paths, "xdg_config_dir", lambda: config)
    monkeypatch.setattr(linux_integration.subprocess, "run", lambda *_a, **_k: None)

    descriptor = linux_integration.remember_launcher()

    assert descriptor == data / "launcher.json"
    saved = json.loads(descriptor.read_text(encoding="utf-8"))
    assert saved["appimage"] == str(appimage.resolve())
    unit = (config / "systemd" / "user" / "mda.service").read_text(encoding="utf-8")
    assert f"ExecStart={linux_integration._quote_systemd(appimage.resolve())} --service" in unit
    assert "MDA_BROWSER_PLAYER=1" in unit
