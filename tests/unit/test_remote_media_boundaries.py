"""Untrusted room media never inherits user credentials or unsafe mpv options."""

from __future__ import annotations

import importlib.util
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from PySide6.QtCore import QCoreApplication


@pytest.fixture(autouse=True)
def hostile_revision(request, monkeypatch):
    # Reuse the project's room-input security baseline switch so Docker can
    # select an immutable source without forwarding arbitrary host variables.
    revision = request.config.getoption("--egress-baseline-revision", default="")
    if revision:
        monkeypatch.setenv("MDA_TEST_HOSTILE_MEDIA_REVISION", revision)


def immutable_module(name, relative, current, tmp_path, monkeypatch):
    revision = os.environ.get("MDA_TEST_HOSTILE_MEDIA_REVISION", "")
    if not revision:
        return current
    root = Path(__file__).resolve().parents[2]
    data = subprocess.run(["git", "show", f"{revision}:src/mediadl/{relative}"],
                          cwd=root, check=True, capture_output=True).stdout
    path = tmp_path / (name.rsplit(".", 1)[-1] + ".py")
    path.write_bytes(data)
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, name, module)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def player_module(tmp_path, monkeypatch):
    from mediadl.watch import player

    return immutable_module("mediadl.watch._hostile_baseline_player", "watch/player.py",
                            player, tmp_path, monkeypatch)


def abi(monkeypatch, module, rejected="", error=-5):
    functions = (
        "mpv_initialize", "mpv_terminate_destroy", "mpv_request_log_messages",
        "mpv_set_property_string", "mpv_get_property_string", "mpv_free",
        "mpv_set_property", "mpv_get_property", "mpv_command", "mpv_wait_event",
        "mpv_client_api_version",
    )
    library = SimpleNamespace(**{name: Mock(return_value=0) for name in functions})
    library.mpv_create = Mock(return_value=1)
    library.mpv_error_string = Mock(return_value=b"option refused")
    options = {}

    def option(_handle, name, value):
        name, value = name.decode(), value.decode()
        options[name] = value
        return error if name == rejected else 0

    library.mpv_set_option_string = Mock(side_effect=option)
    monkeypatch.setattr(module, "_load_library", lambda: library)
    return library, options


def test_security_options_cannot_be_reenabled_by_backend_overrides(player_module, monkeypatch):
    _library, options = abi(monkeypatch, player_module)
    dangerous = dict.fromkeys(("config", "load-scripts", "access-references",
                              "load-unsafe-playlists", "cookies"), "yes")
    handle = player_module.MpvHandle(**dangerous)
    try:
        assert {name: options.get(name) for name in dangerous} == dict.fromkeys(dangerous, "no")
    finally:
        handle.close()


@pytest.mark.parametrize("name", ["config", "access-references", "load-unsafe-playlists", "cookies"])
@pytest.mark.parametrize("error", [-5, -6])
def test_missing_or_rejected_required_guard_destroys_handle_before_initialize(
    player_module, monkeypatch, name, error,
):
    library, _options = abi(monkeypatch, player_module, name, error)
    with pytest.raises(player_module.MpvError):
        player_module.MpvHandle()
    library.mpv_terminate_destroy.assert_called_once_with(1)
    library.mpv_initialize.assert_not_called()


def test_no_script_engine_build_is_the_only_missing_option_exception(player_module, monkeypatch):
    library, _options = abi(monkeypatch, player_module, "load-scripts", -5)
    handle = player_module.MpvHandle()
    try:
        library.mpv_initialize.assert_called_once_with(1)
    finally:
        handle.close()


@pytest.mark.parametrize("source", ["room", "local"])
def test_actual_controller_download_argv_isolates_user_cookie_file(
    source, settings, tmp_path, monkeypatch, qtbot,
):
    from mediadl.downloader import ytdlp_cli
    from mediadl.services.cookies import CookieService
    from mediadl.ui.controllers import playback_controller, player_controller, watch_controller
    from mediadl.watch import local_copy

    QCoreApplication.instance() or QCoreApplication([])
    cookie_file = tmp_path / "synthetic.cookies.txt"
    cookie_file.write_text("# Netscape HTTP Cookie File\n.example.invalid\tTRUE\t/\tFALSE\t0\tdummy\tnot-a-secret\n")
    settings.cookies.file = str(cookie_file)
    cookies = CookieService(settings)
    monkeypatch.setattr(playback_controller.PlaybackController, "_install_hotkeys", lambda _self: None)
    watch = immutable_module("mediadl.ui.controllers._hostile_baseline_watch", "ui/controllers/watch_controller.py",
                             watch_controller, tmp_path, monkeypatch)
    controller_type = watch.WatchController if source == "room" else player_controller.PlayerController
    controller = controller_type(settings, cookies, SimpleNamespace(ffmpeg_path=None, ffprobe_path=None))
    opened, arguments = [], []
    monkeypatch.setattr(controller, "_play_local", opened.append)

    class Guard:
        proxy_url = "socks5://runner-only.invalid:1"

        def __init__(self, *_args, **_kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def environment(self):
            return {}

    monkeypatch.setattr(local_copy, "PublicEgress", Guard)

    def download(argv, **_kwargs):
        argv = list(argv)
        arguments.append(argv)
        output = Path(argv[argv.index("-o") + 1]).parent
        output.mkdir(parents=True, exist_ok=True)
        (output / "clip.mp4").write_bytes(b"runner-only prepared transport bytes")
        return ytdlp_cli.Finished(0, "", "")

    monkeypatch.setattr(ytdlp_cli, "run_download", download)
    try:
        controller._copy.fetch(f"https://{source}.example.invalid/clip")
        qtbot.waitUntil(lambda: bool(opened), timeout=5000)
        assert arguments
        if source == "room":
            assert all("--cookies" not in argv and "--cookies-from-browser" not in argv for argv in arguments)
            assert all(str(cookie_file) not in argv for argv in arguments)
        else:
            assert arguments[0][arguments[0].index("--cookies") + 1] == str(cookie_file)
        assert cookie_file.is_file()
    finally:
        controller.shutdown()
        qtbot.waitUntil(lambda: controller.drained, timeout=7000)
