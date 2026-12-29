"""A real Linux libmpv/IPC source confirms its bookmark after a new controller."""

from __future__ import annotations

import logging
import os
import shutil
import sys
import time
from pathlib import Path
from xml.etree import ElementTree

import pytest

from tests.unit.isolated_child import run_isolated_child
from tests.unit.test_interleaved_room_download_debug import _wait_for, real_player_off_windows


@real_player_off_windows
def test_real_player_source_save_reopen_seek_ack(
        database, settings, tmp_path, monkeypatch, request, record_property):
    if os.environ.get("MDA_LOCAL_PROGRESS_REAL_CHILD") != "1":
        env = {**os.environ, "MDA_LOCAL_PROGRESS_REAL_CHILD": "1"}
        if sys.platform.startswith("linux") and env.get("DISPLAY"):
            env["QT_QPA_PLATFORM"] = "xcb"
        run_isolated_child(__file__, request.node.name, tmp_path, timeout=55, env=env)
        report = ElementTree.parse(tmp_path / "isolated-child.xml")
        for item in report.findall(".//testcase/properties/property"):
            record_property(item.attrib["name"], item.attrib["value"])
        return

    from PySide6.QtCore import QCoreApplication
    from PySide6.QtGui import QGuiApplication

    from mediadl.services import components, statistics
    from mediadl.services.cookies import CookieService
    from mediadl.ui.controllers.player_controller import PlayerController
    from mediadl.watch.player_proxy import PlayerProcess
    from tests.unit.test_watch_controller_lifecycle import InstantLooker

    assert QCoreApplication.instance() is None
    qt = QGuiApplication([])
    if components.mpv_library_path() is None:
        pytest.skip("real libmpv is unavailable")
    source = tmp_path / "local-real.mp4"
    shutil.copy2(Path(__file__).resolve().parents[1] / "media" / "mda_room_sample.mp4", source)
    owners, seeks, trace = [], [], []
    archive = statistics.ArchiveHandler(tmp_path / "real-archive.sqlite")
    monkeypatch.setattr(statistics, "get_archive", lambda: archive)
    monkeypatch.setattr(logging.getLogger(), "level", logging.INFO)
    original_seek = PlayerProcess.seek

    def seek(player, position, *, exact=False):
        seeks.append((position, exact, player.analytics_sample.generation))
        return original_seek(player, position, exact=exact)

    monkeypatch.setattr(PlayerProcess, "seek", seek)

    def construct():
        owner = PlayerController(settings, CookieService(settings), object())
        owners.append(owner)
        owner.notice.connect(lambda text, kind: trace.append(f"notice {kind}: {text}"))
        def state():
            player = owner._player
            row = repr(player.analytics_sample) if player is not None else "none"
            if not trace or trace[-1] != row:
                trace.append(row)
        owner.playbackChanged.connect(state)
        owner._looker = InstantLooker()
        owner._looker.ready.connect(owner._on_clips_looked_at)
        monkeypatch.setattr(owner, "_install_hotkeys", lambda: None)
        return owner

    def saved():
        return database.query_one("SELECT position FROM local_progress_files")

    try:
        first = construct()
        first.addFile(source.as_uri())
        _wait_for(qt, lambda: first._player is not None and first._player.position > 1.2,
                  trace, timeout=12)
        first.togglePlayback()
        _wait_for(qt, lambda: first._player.analytics_sample.paused and saved() is not None
                  and saved()[0] >= 1, trace, timeout=6)
        first.shutdown()
        _wait_for(qt, lambda: first.drained, trace, timeout=6)
        position = saved()[0]
        second = construct()
        assert second._player is None and second.playlistCount == 0
        second.addFile(source.as_uri())
        _wait_for(qt, lambda: bool(seeks), trace, timeout=12)
        assert seeks[0][1] is True and abs(seeks[0][0] - position) < .01
        _wait_for(qt, lambda: second._player is not None
                  and second._player.analytics_sample.sampled_at_ms > 0
                  and second._player.position >= position + .2, trace, timeout=6)
        sample = second._player.analytics_sample
        assert sample.source == str(source.resolve()) and sample.generation > 0
        assert sample.backend == "native" and not sample.pending and not sample.seeking
        assert 0 <= time.monotonic_ns() // 1_000_000 - sample.sampled_at_ms <= 1000
        # A successful restore must continue past the five-second refusal
        # boundary; that boundary cannot pause already confirmed playback.
        _wait_for(qt, lambda: second._player.position >= position + 5.3, trace, timeout=8)
        assert not second._player.paused
        assert archive.drain(5) and archive.snapshot()["playback"].get("local_resumes") == 1
        second.togglePlayback()
        _wait_for(qt, lambda: saved()[0] >= position + 5.3, trace, timeout=6)
        record_property("real_source", "tests/media/mda_room_sample.mp4")
        record_property("restored_seconds", position)
        record_property("accepted_seconds", sample.position)
        record_property("backend", sample.backend)
        record_property("continued_seconds", second._player.position - position)
        record_property("local_resumes", 1)
    finally:
        for owner in owners:
            owner.shutdown()
        for owner in owners:
            _wait_for(qt, lambda owner=owner: owner.drained, trace, timeout=6)
        archive.close()
        assert archive.drained
