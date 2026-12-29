"""The Windows launch owner selects the libmpv path before opening private pipes."""

from __future__ import annotations

import logging
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from mediadl.app import hardening
from mediadl.services import components
from mediadl.watch import player, player_host, player_proxy

pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="Windows player runtime contract")


@pytest.mark.parametrize("frozen", [False, True], ids=["source", "installed"])
def test_windows_command_passes_parent_selected_library(tmp_path, monkeypatch, frozen):
    selected = tmp_path / "Russian имя с пробелом.dll"
    selected.touch()
    resolve = Mock(return_value=selected)
    monkeypatch.setattr(components, "mpv_library_path", resolve)
    monkeypatch.setattr(sys, "frozen", frozen, raising=False)

    argv = player_proxy.PlayerProcess._build_command("private-token")

    assert argv[0] == sys.executable
    assert argv[1 if frozen else 2:] == ["--player-host", "stdio", "private-token", str(selected)]
    if not frozen:
        assert Path(argv[1]).is_file() and Path(argv[1]).name == "main.py"
    resolve.assert_called_once_with()


@pytest.mark.parametrize("selection", ["missing", "relative", "absent", "directory"])
def test_windows_rejects_unusable_library_before_channel_creation(qapp, tmp_path, monkeypatch, selection):
    monkeypatch.chdir(tmp_path)
    relative = Path("relative.dll")
    relative.touch()  # Existence in cwd cannot authorise a relative selection.
    chosen = {"missing": None, "relative": relative, "absent": tmp_path / "gone.dll",
              "directory": tmp_path}[selection]
    monkeypatch.setattr(components, "mpv_library_path", lambda: chosen)
    open_channel = Mock(side_effect=OSError("channel probe unexpectedly reached"))
    spawn = Mock(side_effect=AssertionError("invalid library attempted to launch a child"))
    monkeypatch.setattr(player_proxy.player_channel, "create_pair", open_channel)
    monkeypatch.setattr(player_proxy.processes, "popen_owned", spawn)
    owner = player_proxy.PlayerProcess()
    try:
        assert owner.start() is False
        open_channel.assert_not_called()
        spawn.assert_not_called()
        with pytest.raises(OSError):
            owner._build_command("private-token")
    finally:
        owner.begin_shutdown()


@pytest.mark.parametrize("parent_selected", [True, False], ids=["child-path", "legacy-direct"])
def test_host_passes_selected_library_to_native_loader(qapp, tmp_path, monkeypatch, parent_selected):
    selected = tmp_path / "selected libmpv.dll"
    lookup = tmp_path / "lookup libmpv.dll"
    selected.touch()
    lookup.touch()
    resolve = Mock(return_value=lookup)
    monkeypatch.setattr(components, "mpv_library_path", resolve)

    native = Mock()
    native.mpv_create.return_value = 71
    native.mpv_request_log_messages.return_value = 0
    native.mpv_set_option_string.return_value = 0
    native.mpv_initialize.return_value = 0
    native.mpv_client_api_version.return_value = (2 << 16) | 5
    load_dll = Mock(return_value=native)
    monkeypatch.setattr(player.ctypes, "CDLL", load_dll)
    monkeypatch.setattr(hardening, "block_foreign_injections", lambda **_kwargs: True)
    monkeypatch.setattr(hardening, "log_report", lambda _logger: None)
    monkeypatch.setattr(player_host, "setup_player_logging", logging.NullHandler)
    monkeypatch.setattr(player_host.player_channel, "take_child_channel", lambda stdio=0: 71 + stdio)
    monkeypatch.setattr(player_host.player_channel, "Duplex", lambda descriptor: descriptor)
    monkeypatch.setattr(player_host.QLocalSocket, "setSocketDescriptor", lambda _socket, _desc: True)

    media = Mock()
    monkeypatch.setattr(player_host, "MediaClient", lambda _channel: media)
    messages = []
    monkeypatch.setattr(player_host.PlayerHost, "_send", lambda _host, name, **_fields: messages.append(name))
    scheduled = []
    monkeypatch.setattr(player_host.QTimer, "singleShot", lambda _delay, callback: scheduled.append(callback))

    class FakeApplication:
        def __init__(self, _arguments):
            self._shutdown = []
            self.aboutToQuit = SimpleNamespace(connect=self._shutdown.append)

        def setQuitOnLastWindowClosed(self, enabled):
            assert enabled is False

        def exec(self):
            try:
                for callback in scheduled:
                    callback()
                return 23
            finally:
                for shutdown in self._shutdown:
                    shutdown()

    monkeypatch.setattr(player_host, "QGuiApplication", FakeApplication)
    args = ["stdio", "private-token", *([str(selected)] if parent_selected else [])]

    assert player_host.main(args) == 23
    assert messages[:2] == ["hello", "ready"]
    load_dll.assert_called_once_with(str(selected if parent_selected else lookup))
    if parent_selected:
        resolve.assert_not_called()
    else:
        resolve.assert_called_once_with()
    native.mpv_terminate_destroy.assert_called_once_with(71)
    media.install.assert_called_once_with(native, 71)
    media.close.assert_called_with()
