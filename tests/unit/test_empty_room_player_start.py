"""A room without a video must not create mpv's forced black window."""

from __future__ import annotations

from pathlib import Path

from PySide6.QtCore import QCoreApplication

from mediadl.services.cookies import CookieService
from mediadl.ui.controllers import playback_controller as playback_module
from mediadl.ui.controllers.watch_controller import WatchController
from mediadl.watch import player as player_module
from mediadl.watch import player_ipc as ipc
from mediadl.watch.player_proxy import PlayerProcess
from tests.unit.player_fakes import equip_media, wait_for_media_load


def test_empty_room_waits_for_real_load_before_native_player_starts(monkeypatch, settings):
    QCoreApplication.instance() or QCoreApplication([])
    monkeypatch.setattr(playback_module.components, "mpv_library_path", lambda: Path("mpv.dll"))
    monkeypatch.setattr(WatchController, "_install_hotkeys", lambda _self: None)
    starts: list[bool] = []
    sent: list[tuple[str, dict]] = []
    monkeypatch.setattr(PlayerProcess, "start", lambda _self: starts.append(True) or True)
    monkeypatch.setattr(
        PlayerProcess, "_send", lambda _self, kind, **fields: sent.append((kind, fields)),
    )
    controller = WatchController(settings, CookieService(settings), object())
    try:
        assert controller._ensure_ready()
        assert isinstance(controller._player, PlayerProcess)
        assert starts == [], "empty ROOM must not create the force-window mpv process"
        assert not any(kind == ipc.LOAD for kind, _fields in sent)

        controller._player.load("C:/video/first.mp4", "")
        assert starts == [True]
        assert not any(kind == ipc.LOAD for kind, _fields in sent), "wait for IPC READY"

        source_owner = equip_media(controller._player, monkeypatch)
        controller._player._restore()  # Child connected and authenticated.
        wait_for_media_load(controller._player)
        loads = [fields for kind, fields in sent if kind == ipc.LOAD]
        assert len(loads) == 1 and loads[0]["url"].startswith("mda://")
        assert loads[0]["audio"] == "" and loads[0]["start"] == 0.0
        assert loads[0]["sources"] == [{"url": loads[0]["url"], "size": 128}]
        assert [source for source, _bytes in source_owner.sources] == ["C:/video/first.mp4"]
    finally:
        controller.shutdown()


class PathListMpv:
    """Model mpv's path-list: setting an empty string creates an empty filename."""

    alive = True

    def __init__(self, *_args, **_kwargs) -> None:
        self.audio_files: list[str] = []
        self.audio_at_load: list[list[str]] = []

    def api_version(self) -> tuple[int, int]:
        return 2, 3

    def set_text(self, name: str, value: str) -> None:
        if name == "audio-files":
            self.audio_files = [value]

    def set_flag(self, _name: str, _value: bool) -> None:
        pass

    def command(self, name: str, *args: str) -> bool:
        if name == "change-list" and args[0] == "audio-files":
            if args[1] == "clr":
                self.audio_files.clear()
            elif args[1] == "append":
                self.audio_files.append(args[2])
        elif name == "loadfile":
            self.audio_at_load.append(list(self.audio_files))
        return True

    def close(self) -> None:
        pass


def test_audio_files_are_cleared_between_real_loads_without_empty_filename(monkeypatch):
    QCoreApplication.instance() or QCoreApplication([])
    monkeypatch.setattr(player_module, "MpvHandle", PathListMpv)
    player = player_module.MpvPlayer()
    try:
        player.load("C:/video/with-audio.mp4", "C:/audio/track,one.m4a")
        player.load("C:/video/muxed.mp4", "")
        assert player._mpv.audio_at_load == [["C:/audio/track,one.m4a"], []]
    finally:
        player.shutdown()
