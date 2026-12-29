"""A late player failure belongs to the LOAD that caused it."""

from __future__ import annotations

import json

import pytest
from PySide6.QtCore import QCoreApplication, QObject, Signal
from PySide6.QtNetwork import QLocalSocket

from mediadl.watch import player_host
from mediadl.watch import player_ipc as ipc
from mediadl.watch.player_proxy import PlayerProcess
from tests.unit.player_fakes import detached_host, equip_media, wait_for_media_load


class Socket(QLocalSocket):
    def __init__(self) -> None:
        super().__init__()
        self.lines: list[dict] = []

    def state(self):
        return QLocalSocket.LocalSocketState.ConnectedState

    def write(self, data: bytes) -> int:
        self.lines.append(json.loads(data))
        return len(data)


def make_proxy(monkeypatch) -> PlayerProcess:
    QCoreApplication.instance() or QCoreApplication([])
    proxy = PlayerProcess()
    proxy._authorised = True
    proxy._process_ready = True
    proxy._socket = Socket()
    equip_media(proxy, monkeypatch)
    return proxy


def test_late_failed_from_old_load_cannot_discard_new_source(monkeypatch):
    proxy = make_proxy(monkeypatch)
    failed: list[str] = []
    proxy.failed.connect(failed.append)

    proxy.load("C:/season/first.mp4")
    wait_for_media_load(proxy)
    first_load = proxy._opened_by
    proxy.load("C:/season/second.mp4")
    wait_for_media_load(proxy)
    second_load = proxy._opened_by
    assert second_load > first_load

    proxy._handle({"t": ipc.FAILED, "message": "first failed", "load_n": first_load})

    assert proxy.has_source
    assert proxy._url == "C:/season/second.mp4"
    assert failed == []

    proxy._handle({"t": ipc.FAILED, "message": "second failed", "load_n": second_load})

    assert not proxy.has_source
    assert failed == ["second failed"]


def test_failed_after_unload_and_missing_load_number_do_not_raise_error(monkeypatch):
    proxy = make_proxy(monkeypatch)
    failed: list[str] = []
    proxy.failed.connect(failed.append)

    proxy.load("C:/season/first.mp4")
    wait_for_media_load(proxy)
    load_number = proxy._opened_by
    proxy.unload()
    proxy._handle({"t": ipc.FAILED, "message": "late", "load_n": load_number})
    proxy._handle({"t": ipc.FAILED, "message": "untagged"})

    assert not proxy.has_source
    assert failed == []


def test_startup_failed_without_load_number_still_reports_error(monkeypatch):
    proxy = make_proxy(monkeypatch)
    proxy._process_ready = False
    failed: list[str] = []
    proxy.failed.connect(failed.append)

    proxy._handle({"t": ipc.FAILED, "message": "mpv could not start"})

    assert failed == ["mpv could not start"]


class FakeMpvPlayer(QObject):
    failed = Signal(str)
    chaptersChanged = Signal()

    def __init__(self, *_args, **_kwargs) -> None:
        super().__init__()

    def load(self, *_args, **_kwargs) -> None:
        pass

    def unload(self) -> None:
        pass

    def shutdown(self) -> None:
        pass


@pytest.mark.usefixtures("player_host_owners")
def test_host_failed_frame_names_its_load_and_clears_it_on_unload(monkeypatch):
    QCoreApplication.instance() or QCoreApplication([])
    # The channel is the real one of this OS: create it before the platform
    # patch below (``player_host.sys`` is the global ``sys``).
    host = detached_host("test-token", player_host.PlayerHost)
    # This test covers IPC load numbers; Linux now requires a real QGuiApplication
    # and render window before starting the player.
    monkeypatch.setattr(player_host.sys, "platform", "win32")
    monkeypatch.setattr(player_host, "MpvPlayer", FakeMpvPlayer)
    sent: list[dict] = []
    monkeypatch.setattr(
        host, "_send", lambda kind, **fields: sent.append({"t": kind, **fields})
    )
    monkeypatch.setattr(host, "_restore_window_state", lambda: None)
    try:
        host._on_connected()
        assert host._player is not None

        host._handle({"t": ipc.LOAD, "url": "C:/season/first.mp4", "n": 11})
        host._player.failed.emit("first failed")
        assert sent[-1] == {"t": ipc.FAILED, "message": "first failed", "load_n": 11}

        host._handle({"t": ipc.UNLOAD, "n": 12})
        host._player.failed.emit("late")
        assert sent[-1] == {"t": ipc.FAILED, "message": "late", "load_n": 0}

        host._handle({"t": ipc.LOAD, "url": "C:/season/second.mp4", "n": 13})
        host._player.failed.emit("second failed")
        assert sent[-1] == {"t": ipc.FAILED, "message": "second failed", "load_n": 13}
    finally:
        host.shutdown()
