"""Real Linux libmpv reports the playing language after an explicit choice."""

from __future__ import annotations

import ctypes
import ctypes.util
import shutil
import subprocess
import sys
import time

import pytest


@pytest.mark.integration
@pytest.mark.ffmpeg
def test_actual_libmpv_default_explicit_audio_subtitles_and_load_reset(tmp_path, monkeypatch):
    if not sys.platform.startswith("linux"):
        pytest.skip("Real libmpv runs in the Linux canonical runner")
    library, ffmpeg = ctypes.util.find_library("mpv"), shutil.which("ffmpeg")
    if not library or not ffmpeg:
        pytest.skip("Linux libmpv and FFmpeg are required")
    from PySide6.QtCore import QCoreApplication

    from mediadl.watch import player

    subtitle = tmp_path / "rus.srt"
    subtitle.write_text("1\n00:00:00,000 --> 00:00:11,000\nObserved subtitle\n", encoding="utf-8")
    movie = tmp_path / "tracks.mkv"
    subprocess.run([ffmpeg, "-hide_banner", "-loglevel", "error", "-f", "lavfi", "-i",
                    "color=c=black:s=160x90:r=10", "-f", "lavfi", "-i", "sine=frequency=440",
                    "-f", "lavfi", "-i", "sine=frequency=880", "-i", str(subtitle),
                    "-map", "0:v", "-map", "1:a", "-map", "2:a", "-map", "3:s",
                    "-t", "12", "-c:v", "libx264", "-preset", "ultrafast", "-c:a", "aac", "-c:s", "srt",
                    "-metadata:s:a:0", "language=jpn", "-metadata:s:a:1", "language=eng",
                    "-metadata:s:s:0", "language=rus", str(movie)],
                   check=True, capture_output=True, timeout=30)
    monkeypatch.setattr(player, "_load_library", lambda: ctypes.CDLL(library))
    app = QCoreApplication.instance() or QCoreApplication([])
    native = player.MpvPlayer(vo="null", ao="null", hwdec="no")

    def wait(predicate):
        deadline = time.monotonic() + 6
        while time.monotonic() < deadline:
            app.processEvents()
            if predicate():
                return
            time.sleep(.01)
        assert predicate(), native.observed_tracks

    try:
        native.load(str(movie))
        native.set_paused(False)
        wait(lambda: bool(native.observed_tracks))
        selected = native._mpv.integer("aid", -1)
        assert native.observed_tracks["audio"] == {1: "jpn", 2: "eng"}[selected]
        assert not native.observed_tracks["audio_explicit"]
        native.set_audio_track(1)
        native.set_subtitle_track(0)
        wait(lambda: native.observed_tracks.get("audio_explicit") is True
             and native.observed_tracks.get("subtitle_explicit") is True)
        assert native.observed_tracks["audio"] == "eng"
        assert native.observed_tracks["subtitle"] == "rus"
        native.set_subtitle_track(None)
        wait(lambda: native.observed_tracks.get("subtitle") == "off")
        assert not native.observed_tracks["subtitle_explicit"]
        native.load(str(movie))
        assert not native.observed_tracks
        native.set_paused(False)
        wait(lambda: bool(native.observed_tracks))
        assert not native.observed_tracks["audio_explicit"] and not native.observed_tracks["subtitle_explicit"]
    finally:
        native.shutdown()
