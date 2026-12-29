"""Local bookmarks across the real disk owner and public player actions.

Media reports are immutable backend observations. A requested seek never
manufactures a confirmed report, and every asynchronous owner is drained.
"""

from __future__ import annotations

import importlib.util
import logging
import os
import shutil
import sqlite3
import subprocess
import threading
import time
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from mediadl.database import local_progress as storage
from mediadl.services.cookies import CookieService
from mediadl.services.local_progress import LocalProgressOwner
from mediadl.ui.controllers import playback_controller as playback_module
from mediadl.ui.controllers.player_controller import PlayerController
from mediadl.watch.analytics import PlaybackSample
from tests.unit.test_watch_controller_lifecycle import FakeCopy, FakeProcess, InstantLooker


def _series(tmp_path, count=3):
    folder = tmp_path / "Сезон"
    folder.mkdir()
    files = []
    for number in range(1, count + 1):
        path = folder / f"Серия {number:03}.mkv"
        path.write_bytes(bytes([number % 251]) * (128 * 1024 + number))
        files.append(path)
    return folder, files


def _entry(repo, folder, path):
    plan = repo.resolve(folder, [path])
    assert len(plan.entries) == 1 and plan.selected_index == 0
    return plan.entries[0]


@pytest.fixture
def repository(database):
    return storage.LocalProgressRepository(database)


@pytest.fixture
def owners(qtbot):
    instances = []

    def create(repo):
        instance = LocalProgressOwner(repo)
        instances.append(instance)
        return instance

    yield create
    for instance in instances:
        instance.begin_shutdown()
    for instance in instances:
        qtbot.waitUntil(lambda instance=instance: instance.drained, timeout=5000)


class ReportedProcess(FakeProcess):
    """Same interface as IPC player; commands do not forge backend ACKs."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.generation = 0
        self.calls = []
        self._sample = PlaybackSample("", 0, 0, 0, 0, False, True)

    @property
    def analytics_sample(self):
        return self._sample

    def load(self, url, audio_url=""):
        super().load(url, audio_url)
        self.generation += 1
        self.position, self.duration, self.paused = 0., 600., True
        self._sample = PlaybackSample(url, self.generation, 0, 600, 0, True, True)
        self.calls.append(("load", url))

    def set_paused(self, value):
        self.calls.append(("pause", value))
        super().set_paused(value)

    def seek(self, position, *, exact=False):
        self.calls.append(("seek", position, exact))
        return super().seek(position, exact=exact)

    def resume_start(self):
        return self.start()

    def report(self, position, *, paused=False, ended=False, **changes):
        # Distinct backend reports have distinct real monotonic timestamps.
        # Commands and duplicate signal delivery retain the old timestamp.
        while time.monotonic_ns() // 1_000_000 <= self._sample.sampled_at_ms:
            time.sleep(.001)
        self.position, self.paused = position, paused
        self._sample = replace(
            PlaybackSample(self.source, self.generation, position, self.duration,
                           time.monotonic_ns() // 1_000_000, True, paused, ended=ended),
            **changes,
        )
        self.stateChanged.emit()
        if ended:
            self.finished.emit()


@pytest.fixture
def players(monkeypatch, settings, database, qtbot, request, tmp_path):
    monkeypatch.setattr(playback_module.components, "mpv_library_path", lambda: Path("mpv.dll"))
    monkeypatch.setattr(playback_module, "PlayerProcess", ReportedProcess)
    monkeypatch.setattr(playback_module, "LocalCopy", FakeCopy)
    cls = PlayerController
    revision = request.config.getoption("--local-progress-baseline-revision")
    if revision:
        data = subprocess.run(
            ["git", "show", f"{revision}:src/mediadl/ui/controllers/player_controller.py"],
            check=True, capture_output=True,
        ).stdout
        source = tmp_path / "baseline_player.py"
        source.write_bytes(data)
        spec = importlib.util.spec_from_file_location("local_progress_baseline_player", source)
        assert spec and spec.loader
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        cls = module.PlayerController
    instances = []

    def create():
        instance = cls(settings, CookieService(settings), object())
        instances.append(instance)
        instance._looker = InstantLooker()
        instance._looker.ready.connect(instance._on_clips_looked_at)
        monkeypatch.setattr(instance, "_install_hotkeys", lambda: None)
        return instance

    yield create
    for instance in instances:
        instance.shutdown()
    for instance in instances:
        qtbot.waitUntil(lambda instance=instance: instance.drained, timeout=5000)


def _loaded(qtbot, player, path):
    qtbot.waitUntil(lambda: player._player is not None and
                   os.path.normcase(player._player.source) == os.path.normcase(str(path.resolve())),
                   timeout=5000)
    return player._player


def _saved(qtbot, database, path, position):
    def saved():
        row = database.query_one("SELECT position FROM local_progress_files WHERE path=?",
                                 (str(path.resolve()),))
        return row is not None and row[0] == position
    qtbot.waitUntil(saved, timeout=5000)


def test_110_episodes_reopen_restores_played_series_without_startup_autoplay(
        players, repository, database, tmp_path, qtbot, record_property):
    folder, files = _series(tmp_path, 110)
    player = players()
    player.addFolder(folder.as_uri())
    process = _loaded(qtbot, player, files[0])
    qtbot.waitUntil(lambda: player.playlistCount == 110)
    player.playItem(player.playlist[86]["id"])
    process = _loaded(qtbot, player, files[86])
    process.report(136)
    process.report(137, paused=True)
    player.shutdown()
    qtbot.waitUntil(lambda: player.drained, timeout=5000)
    # A second actual controller reuses the same durable database.
    reopened = players()
    assert reopened.playlistCount == 0 and reopened._player is None
    reopened.addFolder(folder.as_uri())
    process = _loaded(qtbot, reopened, files[86])
    process.report(0, paused=True)
    seeks = [call for call in process.calls if call[0] == "seek"]
    assert seeks == [("seek", 137., True)]
    assert process.calls.index(seeks[0]) < process.calls.index(("pause", False))
    # A seek command's optimistic zero cannot overwrite the bookmark.
    reopened.stop()
    _saved(qtbot, database, files[86], 137)
    reopened.loadSavedFolder()
    assert reopened._player is None
    record_property("series", 110)
    record_property("restored_episode", 87)
    record_property("confirmed_seconds", 137)


def test_existing_position_restores_for_same_single_episode(players, repository, tmp_path, qtbot):
    folder, files = _series(tmp_path)
    repository.save(_entry(repository, folder, files[0]), 137, 600)
    player = players()
    player.addFile(files[0].as_uri())
    process = _loaded(qtbot, player, files[0])
    process.report(0, paused=True)
    assert [call for call in process.calls if call[0] == "seek"] == [("seek", 137., True)]


def test_repeated_folder_deduplicates_and_saved_folder_read_never_plays(
        players, repository, tmp_path, qtbot):
    folder, files = _series(tmp_path)
    repository.remember_folder(str(folder))
    player = players()
    player.loadSavedFolder()
    qtbot.waitUntil(lambda: bool(player.lastFolder))
    assert player.playlistCount == 0 and player._player is None
    player.addFolder(folder.as_uri())
    process = _loaded(qtbot, player, files[0])
    original = [row["id"] for row in player.playlist]
    player.stop()
    player.addFolder(folder.as_uri())
    _loaded(qtbot, player, files[0])
    assert [row["id"] for row in player.playlist] == original
    assert process.stopped


def test_resolve_read_only_bounded_sampling_and_cancellation(
        repository, database, tmp_path, monkeypatch):
    folder, files = _series(tmp_path, 110)
    original = storage._fingerprint
    reads = []

    def observe(path, identity, stopped):
        reads.append((path, threading.get_ident()))
        return original(path, identity, stopped)

    monkeypatch.setattr(storage, "_fingerprint", observe)
    before = database._require().total_changes
    plan = repository.resolve(folder, files)
    assert len(plan.entries) == 110 and plan.selected_index == 0
    assert [path for path, _ in reads] == [files[0]]
    assert sum(bool(entry.identity.fingerprint) for entry in plan.entries) == 1
    assert database._require().total_changes == before
    with pytest.raises(storage.ProgressCancelledError):
        repository.resolve(folder, files, lambda: True)
    assert database._require().total_changes == before


def test_identity_rename_move_symlink_and_temporarily_missing_folder(
        repository, database, tmp_path):
    folder, files = _series(tmp_path)
    entry = _entry(repository, folder, files[1])
    repository.save(entry, 137, 600)
    repository.remember_folder(str(folder))
    moved = folder.rename(tmp_path / "Переехавший сезон")
    renamed = (moved / files[1].name).rename(moved / "Новое имя.mkv")
    plan = repository.resolve(moved, sorted(moved.iterdir()))
    restored = next(item for item in plan.entries if item.path == str(renamed))
    assert restored.file_id == entry.file_id and restored.position == 137
    assert plan.entries[plan.selected_index].file_id == entry.file_id
    assert repository.last_folder() == ""
    assert database.query_one("SELECT value FROM local_progress_state")[0] == str(folder)
    repository.remember_folder(str(moved))
    assert repository.last_folder() == str(moved)
    alias = tmp_path / "alias.mkv"
    try:
        alias.symlink_to(renamed)
    except OSError:
        # Some Windows accounts cannot create a symlink; identity assertions
        # above still execute, and Linux exercises this same alias branch.
        return
    same = repository.resolve(moved, [renamed, alias])
    assert len(same.entries) == 1 and same.entries[0].file_id == entry.file_id


def test_copy_across_volume_is_unambiguous_and_two_copies_do_not_guess(
        repository, database, tmp_path):
    folder, files = _series(tmp_path)
    entry = _entry(repository, folder, files[0])
    repository.save(entry, 137, 600)
    copied = tmp_path / "other-volume.mkv"
    shutil.copy2(files[0], copied)
    # A missing previous device is simulated in persisted identity, keeping
    # real bounded content matching and actual destination stat/hash.
    database.execute("UPDATE local_progress_files SET device='999999',inode='999999'")
    one = _entry(repository, None, copied)
    assert one.file_id == entry.file_id and one.position == 137
    duplicate = tmp_path / "another-copy.mkv"
    shutil.copy2(copied, duplicate)
    ambiguous = repository.resolve(None, [copied, duplicate])
    assert len({item.file_id for item in ambiguous.entries}) == 2
    assert all(item.position == 0 and item.file_id != entry.file_id for item in ambiguous.entries)


def test_same_inode_replacement_outside_samples_cannot_inherit_or_overwrite(
        repository, database, tmp_path):
    folder, files = _series(tmp_path)
    path = files[0]
    entry = _entry(repository, folder, path)
    repository.save(entry, 137, 600)
    # First/middle/last samples deliberately stay equal: changed mtime is
    # still a replacement even when inode and the sampled digest match.
    with path.open("r+b") as stream:
        stream.seek(40 * 1024)
        stream.write(b"replacement")
    os.utime(path, ns=(entry.identity.mtime_ns + 2_000_000_000,
                      entry.identity.mtime_ns + 2_000_000_000))
    new = _entry(repository, folder, path)
    assert new.identity.inode == entry.identity.inode
    assert new.identity.fingerprint == entry.identity.fingerprint
    assert new.file_id != entry.file_id and new.position == 0
    with pytest.raises(storage.ProgressStaleError):
        repository.save(entry, 555, 600)
    assert database.query_one("SELECT position FROM local_progress_files WHERE id=?", (entry.file_id,))[0] == 137


def test_save_failure_rolls_back_file_and_folder_selection(repository, database, tmp_path):
    folder, files = _series(tmp_path)
    entry = _entry(repository, folder, files[0])
    repository.save(entry, 137, 600)
    before = tuple(database.query_one("SELECT * FROM local_progress_files"))
    database.execute("""CREATE TRIGGER reject_folder BEFORE UPDATE ON local_progress_folders
                        BEGIN SELECT RAISE(ABORT,'injected write failure'); END""")
    with pytest.raises(sqlite3.IntegrityError):
        repository.save(entry, 500, 600, True)
    assert tuple(database.query_one("SELECT * FROM local_progress_files")) == before
    assert database.query_one("PRAGMA integrity_check")[0] == "ok"


def test_owner_same_token_cancellation_cross_queue_and_shutdown_last_write(
        owners, repository, database, tmp_path, qtbot):
    folder, files = _series(tmp_path)
    entry = _entry(repository, folder, files[1])
    entered, release = threading.Event(), threading.Event()
    main_thread = threading.get_ident()
    threads, calls = [], []

    class ControlledRepository:
        def resolve(self, folder, paths, stopped):
            threads.append(threading.get_ident())
            calls.append(paths[0].name)
            if paths[0] == files[0]:
                entered.set()
                assert release.wait(3)
                # Deliberately emulate a completion concurrent with cancel.
                return storage.ProgressPlan("old", (), -1)
            return repository.resolve(folder, paths, stopped)

        def save(self, *args):
            threads.append(threading.get_ident())
            return repository.save(*args)

        def remember_folder(self, folder):
            return repository.remember_folder(folder)

    owner = owners(ControlledRepository())
    results = []
    owner.resolved.connect(lambda *args: results.append(args))
    assert owner.finished
    assert owner.resolve("folder", 7, folder, [files[0]])
    assert entered.wait(2)
    try:
        assert owner.resolve("file", 7, folder, [files[1]])
        assert owner.resolve("folder", 7, folder, [files[2]])
        assert owner.save(entry, 10, 600)
        assert owner.save(entry, 137, 600)
    finally:
        release.set()
    qtbot.waitUntil(lambda: len(results) == 2, timeout=5000)
    assert {kind for kind, _, _ in results} == {"folder", "file"}
    assert all(plan.folder != "old" for _, _, plan in results)
    assert all(thread != main_thread for thread in threads)
    assert owner.save(entry, 138, 600)
    owner.begin_shutdown()
    assert not owner.save(entry, 0, 600)
    qtbot.waitUntil(lambda: owner.drained, timeout=5000)
    assert database.query_one("SELECT position FROM local_progress_files")[0] == 138


def test_owner_bounded_retry_keeps_newest_checkpoint_and_sanitizes_failure(
        owners, repository, database, tmp_path, qtbot, caplog):
    folder, files = _series(tmp_path)
    entry = _entry(repository, folder, files[0])
    attempts = []

    class BusyRepository:
        def save(self, entry, position, duration, completed):
            attempts.append(position)
            if position == 1:
                error = sqlite3.OperationalError("secret path/token must not appear")
                error.sqlite_errorcode = sqlite3.SQLITE_BUSY
                raise error
            repository.save(entry, position, duration, completed)

    owner = owners(BusyRepository())
    errors = []
    owner.failed.connect(lambda *args: errors.append(args))
    assert owner.save(entry, 1, 600)
    qtbot.waitUntil(lambda: bool(attempts))
    assert owner.save(entry, 137, 600)
    owner.begin_shutdown()
    qtbot.waitUntil(lambda: owner.drained, timeout=5000)
    assert attempts == [1, 1, 1, 137]
    assert errors == [("save", 0, "database_error")]
    assert "secret path/token" not in caplog.text
    assert database.query_one("SELECT position FROM local_progress_files")[0] == 137


def test_owner_write_capacity_and_coalescing_are_bounded(owners, repository, tmp_path, qtbot):
    folder, files = _series(tmp_path)
    entry = _entry(repository, folder, files[0])
    entered, release = threading.Event(), threading.Event()
    writes = []

    class HeldRepository:
        def save(self, entry, position, duration, completed):
            if not writes:
                entered.set()
                assert release.wait(3)
            writes.append((entry.file_id, position))

    owner = owners(HeldRepository())
    assert owner.save(entry, 1, 600)
    assert entered.wait(2)
    try:
        for index in range(64):
            assert owner.save(replace(entry, file_id=str(index)), index, 600)
        assert not owner.save(replace(entry, file_id="overflow"), 999, 600)
        assert owner.save(replace(entry, file_id="63"), 137, 600)
        owner.begin_shutdown()
    finally:
        release.set()
    qtbot.waitUntil(lambda: owner.drained, timeout=5000)
    assert len(writes) == 65
    assert writes[-1] == ("63", 137)
    assert not any(file_id == "overflow" for file_id, _ in writes)
    assert owner.failures == 1


@pytest.mark.parametrize("level", [logging.INFO, logging.WARNING])
def test_resume_requires_backend_ack_then_motion_and_function_ignores_log_level(
        players, repository, database, tmp_path, qtbot, monkeypatch, level):
    from mediadl.services import statistics

    monkeypatch.setattr(logging.getLogger(), "level", level)
    folder, files = _series(tmp_path)
    repository.save(_entry(repository, folder, files[0]), 137, 600)
    feature_receipts = []

    class Archive:
        def record_playback(self, payload):
            return True

        def record_feature(self, kind, value, event_id):
            feature_receipts.append((kind, value, event_id))
            return True

    monkeypatch.setattr(statistics, "get_archive", lambda: Archive())
    player = players()
    player.addFolder(folder.as_uri())
    process = _loaded(qtbot, player, files[0])
    process.report(0, paused=True)
    assert ("seek", 137., True) in process.calls
    assert not feature_receipts
    # Optimistic command position never becomes a receipt or checkpoint.
    process.stateChanged.emit()
    assert not feature_receipts
    _saved(qtbot, database, files[0], 137)
    process.report(137)
    assert not feature_receipts
    process.report(138)
    process.report(139)
    process.report(139, paused=True)
    _saved(qtbot, database, files[0], 139)
    assert len(feature_receipts) == (1 if level == logging.INFO else 0)
    if feature_receipts:
        assert feature_receipts[0][0] == "local_resume"
        assert len(feature_receipts[0][2]) == 32


def test_stale_source_generation_flags_and_older_report_cannot_regress_checkpoint(
        players, repository, database, tmp_path, qtbot):
    folder, files = _series(tmp_path)
    player = players()
    player.addFolder(folder.as_uri())
    process = _loaded(qtbot, player, files[0])
    process.report(136)
    process.report(137, paused=True)
    accepted = process.analytics_sample
    _saved(qtbot, database, files[0], 137)
    invalid = [
        {"source": str(files[1])}, {"generation": accepted.generation - 1},
        {"backend": "foreign"}, {"pending": True}, {"buffering": True},
        {"seeking": True}, {"ready": False}, {"sampled_at_ms": 0},
        {"sampled_at_ms": time.monotonic_ns() // 1_000_000 - 2000},
        {"sampled_at_ms": time.monotonic_ns() // 1_000_000 + 2000},
        {"position": float("nan")},
    ]
    for fields in invalid:
        process._sample = replace(accepted, position=10, **fields) if "position" not in fields else replace(accepted, **fields)
        process.stateChanged.emit()
    # Same source/epoch can still deliver a previously sampled report late.
    process._sample = replace(accepted, position=11, sampled_at_ms=accepted.sampled_at_ms - 1)
    process.stateChanged.emit()
    player.stop()
    _saved(qtbot, database, files[0], 137)


def test_manual_seek_cancels_restore_only_when_accepted_and_restart_is_zero(
        players, repository, database, tmp_path, qtbot):
    folder, files = _series(tmp_path)
    repository.save(_entry(repository, folder, files[0]), 137, 600)
    player = players()
    player.addFolder(folder.as_uri())
    process = _loaded(qtbot, player, files[0])
    process.seekable = False
    player.seekTo(0)
    process.report(0, paused=True)
    assert not any(call[0] == "seek" for call in process.calls)
    process.seekable = True
    process.report(0, paused=True)
    assert ("seek", 137., True) in process.calls
    player.seekTo(0)
    assert process.calls[-1] == ("seek", 0., False)
    process.report(0)
    process.report(1, paused=True)
    _saved(qtbot, database, files[0], 1)


def test_completed_episode_selects_next_and_last_does_not_autorestart(
        players, repository, database, tmp_path, qtbot):
    folder, files = _series(tmp_path)
    repository.save(_entry(repository, folder, files[0]), 600, 600, True)
    player = players()
    player.addFolder(folder.as_uri())
    process = _loaded(qtbot, player, files[1])
    process.report(599)
    process.report(600, ended=True)
    process = _loaded(qtbot, player, files[2])
    process.report(599)
    process.report(600, ended=True)
    qtbot.waitUntil(lambda: player._player is None)
    player.shutdown()
    qtbot.waitUntil(lambda: player.drained)
    fresh = players()
    fresh.addFolder(folder.as_uri())
    qtbot.waitUntil(lambda: fresh.playlistCount == 3)
    assert fresh._player is None
    fresh.playItem(fresh.playlist[2]["id"])
    process = _loaded(qtbot, fresh, files[2])
    process.report(0, paused=True)
    assert not any(call[0] == "seek" for call in process.calls)


@pytest.mark.parametrize("command", ["stop", "clear", "other"])
@pytest.mark.parametrize("stage", ["read", "question"])
def test_user_intent_wins_over_late_track_decision(players, tmp_path, qtbot, command, stage):
    from mediadl.watch.playlist import SubtitleTrack
    from tests.unit.test_watch_controller_lifecycle import SlowLooker

    folder, files = _series(tmp_path)
    player = players()
    looker = SlowLooker()
    player._looker = looker
    looker.ready.connect(player._on_clips_looked_at)
    if stage == "question":
        looker.tracks[files[0].name] = (SubtitleTrack(ordinal=0, language="rus"),)
    player.addFolder(folder.as_uri())
    qtbot.waitUntil(lambda: bool(looker.asked))
    if stage == "question":
        looker.answer()
        assert player.trackClips
    if command == "other":
        player.addLink("https://example.invalid/chosen")
    else:
        getattr(player, "clearPlaylist" if command == "clear" else command)()
    if stage == "question":
        player.chooseTracks([-1] * 3, [0, -1, -1])
    else:
        looker.answer()
    qtbot.waitUntil(lambda: player._folder_jobs.idle)
    if command != "clear":
        qtbot.waitUntil(lambda: player.playlistCount == (4 if command == "other" else 3))
    assert player._player is None or not player._player.source
    if command == "other":
        assert player._playlist.current.source == "https://example.invalid/chosen"
    elif command == "clear":
        assert player.playlistCount == 0


@pytest.mark.parametrize("boundary", ["pause", "switch", "sleep", "stop", "closing"])
def test_ten_second_checkpoint_and_lifecycle_flush_use_last_backend_sample(
        players, database, tmp_path, qtbot, monkeypatch, boundary):
    from mediadl.ui.controllers import player_controller as module

    clock = [100.]
    monkeypatch.setattr(module, "time", SimpleNamespace(
        monotonic=lambda: clock[0], monotonic_ns=time.monotonic_ns,
    ))
    folder, files = _series(tmp_path)
    player = players()
    player.addFolder(folder.as_uri())
    process = _loaded(qtbot, player, files[0])
    checkpoints = []
    original_save = player._progress_owner.save

    def save(entry, position, duration, completed=False):
        checkpoints.append(position)
        return original_save(entry, position, duration, completed)

    monkeypatch.setattr(player._progress_owner, "save", save)
    process.report(10)
    _saved(qtbot, database, files[0], 10)
    clock[0] += 9
    process.report(11)
    assert checkpoints == [10]
    assert database.query_one("SELECT position FROM local_progress_files")[0] == 10
    clock[0] += 1
    process.report(12)
    _saved(qtbot, database, files[0], 12)
    process.report(13)
    if boundary == "pause":
        player.togglePlayback()
    elif boundary == "switch":
        player.playItem(player.playlist[1]["id"])
        _loaded(qtbot, player, files[1])
        # A retained old-source observation cannot alter the new episode.
        process.report(99, paused=True, source=str(files[0]))
    elif boundary == "sleep":
        monkeypatch.setattr(process, "system_suspend", lambda: None, raising=False)
        player.system_suspend()
    elif boundary == "stop":
        player.stop()
    else:
        player.seal_shutdown()
        process.report(99, paused=True)
    _saved(qtbot, database, files[0], 13)
    player.shutdown()
    qtbot.waitUntil(lambda: player.drained, timeout=5000)
    assert database.query_one("PRAGMA integrity_check")[0] == "ok"


def test_clear_while_file_lookup_is_held_cannot_load_old_file(
        players, repository, database, tmp_path, qtbot, monkeypatch):
    folder, files = _series(tmp_path)
    player = players()
    player.addFolder(folder.as_uri())
    process = _loaded(qtbot, player, files[0])
    process.report(136)
    process.report(137, paused=True)
    entered, release = threading.Event(), threading.Event()
    original = storage.LocalProgressRepository.resolve

    def held(repo, folder, paths, stopped=lambda: False):
        if len(paths) == 1 and Path(paths[0]).name == files[1].name:
            entered.set()
            assert release.wait(3)
        return original(repo, folder, paths, stopped)

    monkeypatch.setattr(storage.LocalProgressRepository, "resolve", held)
    player.playItem(player.playlist[1]["id"])
    assert entered.wait(2)
    try:
        player.clearPlaylist()
    finally:
        release.set()
    player.shutdown()
    qtbot.waitUntil(lambda: player.drained, timeout=5000)
    assert player.playlistCount == 0 and player._player is None
    assert not any(os.path.normcase(str(files[1])) == os.path.normcase(path) for path in process.loaded)
    _saved(qtbot, database, files[0], 137)


def test_storage_lookup_failure_keeps_tracks_accepted_files_playable(
        players, tmp_path, qtbot, monkeypatch):
    folder, files = _series(tmp_path)

    def unavailable(*args, **kwargs):
        raise sqlite3.OperationalError("deliberately unavailable")

    monkeypatch.setattr(storage.LocalProgressRepository, "resolve", unavailable)
    player = players()
    notices = []
    player.notice.connect(lambda text, kind: notices.append((text, kind)))
    player.addFolder(folder.as_uri())
    _loaded(qtbot, player, files[0])
    assert player.playlistCount == 3
    assert len([text for text, kind in notices if kind == "warning"]) == 1
    assert all(row.size == 0 for row in player._playlist.items)


def test_migration6_failure_is_atomic_and_retry_preserves_history(tmp_path):
    from mediadl.database import migrations

    path = tmp_path / "legacy.sqlite"
    with sqlite3.connect(path, isolation_level=None) as conn:
        for index, migration in enumerate(migrations.MIGRATIONS[:5], 1):
            migrations._apply_one(conn, migration, index)
        conn.execute("INSERT INTO history(source_url,status) VALUES('retained','failed')")

        def deny(action, first, second, database, trigger):
            if action == sqlite3.SQLITE_CREATE_INDEX and first == "local_progress_content":
                return sqlite3.SQLITE_DENY
            return sqlite3.SQLITE_OK

        conn.set_authorizer(deny)
        with pytest.raises(sqlite3.DatabaseError):
            migrations.apply_migrations(conn)
        conn.set_authorizer(None)
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 5
        assert not conn.execute("SELECT name FROM sqlite_master WHERE name LIKE 'local_progress_%'").fetchall()
        assert conn.execute("SELECT source_url FROM history").fetchone()[0] == "retained"
        assert migrations.apply_migrations(conn) == migrations.SCHEMA_VERSION
        assert conn.execute("SELECT source_url FROM history").fetchone()[0] == "retained"
        assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
