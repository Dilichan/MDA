"""K1 crosses real controller, archive, native report and handoff boundaries."""

from __future__ import annotations

import copy
import importlib
import importlib.util
import os
import sqlite3
import stat
import subprocess
import sys
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

from tests.unit.test_local_progress import _loaded, _series
from tests.unit.test_local_progress import players as players
from tests.unit.test_playback_analytics import Evidence
from tests.unit.test_player_report_ownership import native_report
from tests.unit.test_player_report_ownership import report_core_app as report_core_app
from tests.unit.test_player_report_ownership import rig as rig
from tests.unit.test_room_handoff import handoff_controllers as handoff_controllers
from tests.unit.test_viewing_history import api as api
from tests.unit.test_viewing_history import archives as archives


def _product_module(request, tmp_path, monkeypatch, short):
    """The same boundary assertion can inspect immutable published sources."""
    name = "mediadl.watch." + short
    revision = request.config.getoption("--player-baseline-revision")
    if not revision:
        return importlib.import_module(name)
    root = Path(__file__).resolve().parents[2]
    result = subprocess.run(["git", "show", f"{revision}:src/mediadl/watch/{short}.py"],
                            cwd=root, capture_output=True, check=True)
    source = tmp_path / f"baseline_{short}.py"
    source.write_bytes(result.stdout)
    spec = importlib.util.spec_from_file_location(name, source)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, name, module)
    parent = importlib.import_module("mediadl.watch")
    monkeypatch.setattr(parent, short, module, raising=False)
    spec.loader.exec_module(module)
    return module


def test_repeated_real_eof_reports_do_not_write_or_count_paused_seconds(api, archives):
    archive = archives()
    received = []

    def submit(item):
        received.append(copy.deepcopy(item))
        return archive.record_playback(item)

    evidence = Evidence(api, submit=submit)
    for position in range(101):
        evidence.report(position)
    evidence.report(100, ended=True, paused=True)
    assert evidence.observer.flush() and archive.drain(5)
    count = len(received)
    before = archive.snapshot()["playback"]
    assert before["completed"] == 1
    for _ in range(100):
        evidence.report(100, ended=True, paused=True)
    assert evidence.observer.flush() and archive.drain(5)
    assert len(received) == count, "repeated EOF made an unchanged cumulative SQL receipt"
    assert archive.snapshot()["playback"] == before
    assert before.get("paused", 0) == 0


@pytest.mark.parametrize("selection_changed", [False, True])
def test_real_playlist_collection_late_commit_retry_and_binding(
        players, api, archives, tmp_path, qtbot, monkeypatch, selection_changed):
    from mediadl.ui.controllers import player_controller

    archive = archives()
    monkeypatch.setattr(player_controller, "get_archive", lambda: archive)
    folder, files = _series(tmp_path)
    owner = players()
    owner.addFolder(folder.as_uri())
    process = _loaded(qtbot, owner, files[0])
    qtbot.waitUntil(lambda: len(owner._progress_entries) == 3)
    old_context = owner._analytics_binding[5]
    entered, release = threading.Event(), threading.Event()
    original = api.archive.apply_action
    committed = []
    owner.collectionSaved.connect(lambda: committed.append(True))

    def hold(conn, item):
        entered.set()
        assert release.wait(25)
        original(conn, item)

    monkeypatch.setattr(api.archive, "apply_action", hold)
    try:
        assert owner.savePlaylistCollection("My films")
        archive._wake.set()
        qtbot.waitUntil(entered.is_set)
        pending = owner._pending_collection
        assert owner.collectionBusy and not committed and not owner._viewing_collection
        if selection_changed:
            owner.playItem(owner.playlist[1]["id"])
            _loaded(qtbot, owner, files[1])
        else:
            # Exercise the real15s Qt deadline and leave commit pending.
            assert owner._collection_timer.interval() == 15_000
            qtbot.waitUntil(lambda: not owner.collectionBusy, timeout=17_000)
            assert owner._pending_collection == pending and not owner._viewing_collection
            assert owner.savePlaylistCollection("My films")
            assert owner._pending_collection.event == pending.event
            assert owner._pending_collection.collection == pending.collection
        assert old_context.collection == "", "uncommitted choice mutated an accepted LOAD"
    finally:
        release.set()
    assert archive.drain(5)
    qtbot.waitUntil(lambda: bool(committed))
    assert committed == [True]
    with sqlite3.connect(archive.path) as conn:
        assert conn.execute("SELECT count(*) FROM viewing_collections").fetchone()[0] == 1
        assert conn.execute("SELECT count(*) FROM viewing_history_actions").fetchone()[0] == 1
    assert owner._viewing_collection == ("" if selection_changed else pending.collection)
    if not selection_changed:
        old_visit = old_context.visit
        assert owner._load_analytics_media(process.source, content_id=owner._viewing_content, kind="local")
        assert owner._analytics_binding[5].collection == pending.collection
        assert owner._analytics_binding[5].visit != old_visit


def test_collection_commit_after_player_shutdown_never_binds_or_signals_success(
        players, api, archives, tmp_path, qtbot, monkeypatch):
    from mediadl.ui.controllers import player_controller

    archive = archives()
    monkeypatch.setattr(player_controller, "get_archive", lambda: archive)
    folder, files = _series(tmp_path)
    owner = players()
    owner.addFolder(folder.as_uri())
    _loaded(qtbot, owner, files[0])
    qtbot.waitUntil(lambda: len(owner._progress_entries) == 3)
    entered, release = threading.Event(), threading.Event()
    original = api.archive.apply_action
    arrivals = []
    owner.collectionSaved.connect(lambda: arrivals.append(True))

    def hold(conn, item):
        entered.set()
        assert release.wait(5)
        original(conn, item)

    monkeypatch.setattr(api.archive, "apply_action", hold)
    try:
        assert owner.savePlaylistCollection("My films")
        archive._wake.set()
        qtbot.waitUntil(entered.is_set)
        owner.begin_shutdown()
    finally:
        release.set()
    assert archive.drain(5)
    qtbot.waitUntil(lambda: owner.drained)
    assert not arrivals and not owner._viewing_collection


def test_real_load_and_runtime_ticket_preserve_only_the_matching_logical_visit(players, tmp_path, qtbot):
    folder, files = _series(tmp_path)
    owner = players()
    owner.addFolder(folder.as_uri())
    process = _loaded(qtbot, owner, files[0])
    context = owner._analytics_binding[5]
    content = owner._viewing_content
    assert owner._load_analytics_media(process.source, content_id=content, kind="local")
    assert owner._analytics_binding[5] == context
    ticket = owner._viewing_ticket()
    assert set(ticket) == {"viewing_session", "viewing_visit", "viewing_content"}
    restored = players()
    restored.addFolder(folder.as_uri())
    replacement = _loaded(qtbot, restored, files[0])
    restored._end_viewing_session()
    restored._restore_viewing_ticket(ticket)
    assert restored._load_analytics_media(replacement.source, content_id=content, kind="local")
    assert restored._analytics_binding[5].visit == context.visit
    assert restored._analytics_binding[5].session == context.session
    restored._end_viewing_session()
    restored._restore_viewing_ticket(ticket)
    assert restored._load_analytics_media(replacement.source, content_id="b" * 64, kind="local")
    assert restored._analytics_binding[5].visit != context.visit
    assert not restored._viewing_restore
    previous_session = restored._analytics_binding[5].session
    restored.stop()
    assert restored._viewing_context is None and restored._viewing_session != previous_session


@pytest.mark.parametrize("failure", ["request", "callback", "cancel", "server-binding"])
def test_actual_watch_handoff_refusal_or_cancel_retires_pending_history_identity(
        handoff_controllers, settings, monkeypatch, failure):
    from mediadl.config.settings import ServerEntry
    from mediadl.watch import handoff

    settings.watch.servers = [ServerEntry(id="owned", url="wss://example.invalid/ws")]
    settings.watch.current_server = "owned"
    create, idle = handoff_controllers
    owner = create()
    ticket = {"server_id": "owned", "server_binding": handoff.server_binding(settings.watch.servers[0].url, ""),
              "peer_id": "owned-peer", "resume_token": "owned-resume", "room_code": "ACD-34F",
              "viewing_session": "a" * 32, "viewing_visit": "b" * 32, "viewing_content": "c" * 64}
    monkeypatch.setattr(owner._room, "restore_handoff", lambda *_args: failure != "request")
    if failure == "server-binding":
        ticket["server_binding"] = "d" * 64
        owner._restore_viewing_ticket(ticket)
    owner._on_handoff_loaded(ticket)
    if failure in {"callback", "cancel"}:
        assert owner._viewing_restore["viewing_visit"] == "b" * 32
        owner._on_handoff_failed() if failure == "callback" else owner.cancel_handoff()
    assert not owner._viewing_restore and owner._handoff_ticket is None
    idle(owner)


def test_protected_handoff_file_roundtrips_only_a_complete_valid_history_identity(request, tmp_path, monkeypatch):
    from mediadl.watch import protocol

    handoff = _product_module(request, tmp_path, monkeypatch, "handoff")

    monkeypatch.setattr(handoff, "_directory", lambda: tmp_path)
    if not hasattr(os, "getuid"):
        actual = os.fstat

        def metadata(fd):
            row = actual(fd)
            return SimpleNamespace(st_mode=stat.S_IFREG | 0o600, st_uid=1, st_size=row.st_size)

        monkeypatch.setattr(handoff, "os", SimpleNamespace(**{**vars(os), "getuid": lambda: 1, "fstat": metadata}))
    base = {"protocol": protocol.PROTOCOL_VERSION, "server_id": "owned", "server_binding": "d" * 64,
            "peer_id": "owned-peer", "resume_token": "owned-resume", "room_code": "ACD-34F"}
    identity = {"viewing_session": "a" * 32, "viewing_visit": "b" * 32, "viewing_content": "c" * 64}
    assert handoff.save({**base, **identity})
    assert all(handoff.read()[key] == value for key, value in identity.items())
    for bad in ({"viewing_visit": "url://not-an-id"}, {"viewing_content": ""}):
        assert handoff.save({**base, **identity, **bad})
        assert not set(identity).intersection(handoff.read())
    assert handoff.clear()


@pytest.mark.parametrize("case", ["valid", "behind", "malformed", "not-ready", "load-reset"])
def test_native_proxy_tracks_are_validated_for_the_current_applied_epoch(rig, case):
    from mediadl.watch import player_ipc as ipc

    process = rig.native()
    report = native_report(process)
    tracks = {"schema": 1, "audio": "eng", "subtitle": "rus", "audio_explicit": True, "subtitle_explicit": True}
    report["tracks"] = tracks
    if case == "behind":
        report[ipc.APPLIED_NUMBER] = max(0, process._opened_by - 1)
    elif case == "malformed":
        report["tracks"] = {**tracks, "audio_explicit": 1}
    elif case == "not-ready":
        report["ready"] = False
    process._handle(report)
    sample = process.analytics_sample
    if case in {"valid", "load-reset"}:
        assert sample.audio_language == "eng" and sample.subtitle_language == "rus"
        assert sample.audio_explicit and sample.subtitle_explicit
    else:
        assert sample.audio_language == sample.subtitle_language == ""
        assert not sample.audio_explicit and not sample.subtitle_explicit
    if case == "load-reset":
        process.load(str(rig.paths[1]))
        sample = process.analytics_sample
        assert sample.audio_language == sample.subtitle_language == ""
        assert not sample.audio_explicit and not sample.subtitle_explicit


def test_native_observations_use_actual_selection_and_bound_refused_or_delayed_commands(request, tmp_path, qtbot, monkeypatch):
    player = _product_module(request, tmp_path, monkeypatch, "player")

    class Handle:
        alive = True

        def __init__(self, *_args, **_kwargs):
            self.audio, self.subtitle, self.visible = 2, 1, True

        def api_version(self):
            return 2, 0

        def integer(self, key, default=0):
            return {"aid": self.audio, "sid": self.subtitle}.get(key, default)

        def flag(self, key, default=False):
            return self.visible if key == "sub-visibility" else default

        def set_text(self, *_args):
            pass  # Simulate delayed/refused selection at the native boundary.

        def set_flag(self, key, value):
            if key == "sub-visibility":
                self.visible = value

        def close(self):
            self.alive = False

    monkeypatch.setattr(player, "MpvHandle", Handle)
    native = player.MpvPlayer()
    try:
        native._file_loaded = True
        native._track_metadata = {("audio", 1): "jpn", ("audio", 2): "eng", ("sub", 1): "rus"}
        native._track_observations_left = 4
        native._observe_tracks()
        assert native.observed_tracks == {"schema": 1, "audio": "eng", "subtitle": "rus", "audio_explicit": False, "subtitle_explicit": False}
        native.set_audio_track(0)
        for _ in range(4):
            native._observe_tracks()
        assert not native.observed_tracks and native._track_observations_left == 0
        native.set_audio_track(0)
        native._observe_tracks()
        assert not native.observed_tracks
        native._mpv.audio = 1
        native._observe_tracks()
        assert native.observed_tracks["audio"] == "jpn" and native.observed_tracks["audio_explicit"]
        native.set_subtitle_track(None)
        native._observe_tracks()
        assert native.observed_tracks["subtitle"] == "off" and not native.observed_tracks["subtitle_explicit"]
    finally:
        native.shutdown()
