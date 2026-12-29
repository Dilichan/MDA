"""Round 1 critic checks for the personal Windows player."""

from __future__ import annotations

from pathlib import Path

from PySide6.QtCore import QCoreApplication

from mediadl.services.cookies import CookieService
from mediadl.ui.controllers import playback_controller as playback_module
from mediadl.ui.controllers.player_controller import PlayerController
from tests.unit.test_watch_controller_lifecycle import FakeCopy, FakeProcess, InstantLooker


def test_play_button_retries_current_file_after_player_rejects_it(
    tmp_path, settings, monkeypatch, qtbot
):
    """Key requirement: Play must recover when mpv failed to open a file.

    ``player_proxy.py:630-637`` forgets the rejected source.  Nevertheless
    ``player_controller.py:207-215`` treats any current playlist row as a
    still-pending load.  The large Play button then only sets ``_autoplay``;
    the user sees no retry and no response until they click the row itself.
    """
    QCoreApplication.instance() or QCoreApplication([])
    FakeProcess.instances.clear()
    FakeCopy.instances.clear()
    monkeypatch.setattr(playback_module.components, "mpv_library_path", lambda: Path("mpv.dll"))
    monkeypatch.setattr(playback_module, "PlayerProcess", FakeProcess)
    monkeypatch.setattr(playback_module, "LocalCopy", FakeCopy)

    controller = PlayerController(settings, CookieService(settings), object())
    controller._looker = InstantLooker()
    controller._looker.ready.connect(controller._on_clips_looked_at)
    monkeypatch.setattr(controller, "_install_hotkeys", lambda: None)
    video = tmp_path / "damaged-on-first-open.mkv"
    video.write_bytes(b"video")

    try:
        controller.addFile(video.as_uri())
        qtbot.waitUntil(lambda: bool(FakeProcess.instances) and bool(FakeProcess.instances[-1].loaded))
        process = FakeProcess.instances[-1]
        assert process.loaded == [str(video)]

        process.unload()  # the real proxy does this before emitting FAILED
        process.failed.emit("Не удалось открыть видео")
        controller.togglePlayback()
        qtbot.waitUntil(lambda: len(process.loaded) == 2)
        assert process.loaded == [str(video), str(video)]
    finally:
        controller.shutdown()
        qtbot.waitUntil(lambda: controller.drained)
