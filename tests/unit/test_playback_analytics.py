"""Playback evidence is measured once, persisted once, and never inferred from gaps.

The observer receives controlled immutable player reports. Persistence uses a
real archive worker/SQLite; backend integration uses the real accepted-state
adapters without launching a native player process.
"""

from __future__ import annotations

import importlib
import importlib.util
import json
import logging
import sqlite3
import subprocess
import sys
import threading
import time
from dataclasses import FrozenInstanceError, replace
from datetime import UTC, date, datetime
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture
def api(request, tmp_path, monkeypatch):
    revision = request.config.getoption("--player-baseline-revision")
    found = {}
    for short in ("watch.analytics", "services.statistics", "ui.controllers.statistics_controller"):
        name = "mediadl." + short
        if revision:
            result = subprocess.run(
                ["git", "show", f"{revision}:src/{name.replace('.', '/')}.py"],
                cwd=ROOT, capture_output=True,
            )
            if result.returncode:
                found[short] = None
                continue
            path = tmp_path / (short.replace(".", "_") + ".py")
            path.write_bytes(result.stdout)
            spec = importlib.util.spec_from_file_location(name, path)
            assert spec and spec.loader
            module = importlib.util.module_from_spec(spec)
            monkeypatch.setitem(sys.modules, name, module)
            parent = importlib.import_module(name.rsplit(".", 1)[0])
            monkeypatch.setattr(parent, name.rsplit(".", 1)[1], module, raising=False)
            spec.loader.exec_module(module)
        else:
            spec = importlib.util.find_spec(name)
            module = importlib.import_module(name) if spec else None
            if module is not None:
                assert Path(module.__file__).resolve() == ROOT / "src" / (name.replace(".", "/") + ".py")
        found[short] = module
    return SimpleNamespace(analytics=found["watch.analytics"], archive=found["services.statistics"],
                           controller=found["ui.controllers.statistics_controller"])


class Evidence:
    def __init__(self, api, submit=None, *, level=logging.INFO):
        assert api.analytics is not None, "published player has no structured playback observer"
        self.api = api.analytics
        self.clock = 1000.0
        self.level = level
        self.batches = []
        self.observer = self.api.PlaybackObserver(
            submit or self.accept, level=lambda: self.level, now=lambda: self.clock,
        )

    def accept(self, batch):
        self.batches.append(batch)
        return True

    def report(self, position, *, advance=1.0, context=None, **fields):
        self.clock += advance
        values = {"source": "opaque-media-one", "generation": 1, "position": float(position),
                  "duration": 100.0, "sampled_at_ms": int(self.clock * 1000),
                  "ready": True, "paused": False}
        values.update(fields)
        sample = self.api.PlaybackSample(**values)
        self.observer.observe(sample, **(context or {}))
        return sample

    def latest(self):
        assert self.observer.flush()
        assert self.batches, "confirmed movement was never submitted"
        return self.batches[-1]


def covered(batch):
    return sum(end - start for start, end in batch["intervals"])


def test_confirmed_movement_distinguishes_wall_media_and_unique_coverage(api):
    evidence = Evidence(api)
    first = evidence.report(0, speed=2.0)
    with pytest.raises(FrozenInstanceError):
        first.position = 90
    for position in (2, 4, 6, 8, 10):
        evidence.report(position, speed=2.0)
    batch = evidence.latest()
    assert batch["watched"] == pytest.approx(5)
    assert batch["media"] == pytest.approx(10)
    assert covered(batch) == pytest.approx(10)
    assert batch["started"] == 1 and batch["completed"] == 0
    assert batch["backend"] == "native"
    saved_intervals = [row[:] for row in batch["intervals"]]
    evidence.report(12, speed=2.0)
    assert batch["intervals"] == saved_intervals, "later evidence mutated an accepted batch"


@pytest.mark.parametrize("block", [
    {"paused": True}, {"buffering": True}, {"seeking": True},
    {"ready": False}, {"pending": True}, {"speed": float("nan")},
], ids=["pause", "buffer", "seek", "not-ready", "command-pending", "invalid-speed"])
def test_nonplaying_reports_break_watch_intervals(api, block):
    evidence = Evidence(api, level=logging.DEBUG)
    evidence.report(0)
    evidence.report(1)
    evidence.report(50, **block)
    evidence.report(50, **block)
    evidence.report(80)
    evidence.report(81)
    batch = evidence.latest()
    assert batch["watched"] == pytest.approx(2)
    assert batch["media"] == pytest.approx(2)
    assert covered(batch) == pytest.approx(2)
    assert batch["started"] == 1


@pytest.mark.parametrize("reason", ["sleep", "seek", "crashed", "failed", "disconnect", "shutdown"])
def test_boundaries_never_extrapolate_unobserved_watch_time(api, reason):
    evidence = Evidence(api)
    evidence.report(0)
    evidence.report(1)
    evidence.observer.boundary(reason)
    evidence.report(90, advance=3600)
    evidence.report(91)
    batch = evidence.latest()
    assert batch["watched"] == pytest.approx(2)
    assert batch["media"] == pytest.approx(2)
    assert covered(batch) == pytest.approx(2)
    assert batch["started"] == 1
    if reason in {"crashed", "failed"}:
        assert batch["failures"] == 1


@pytest.mark.parametrize("bad", ["zero", "stale", "future", "nan-position", "infinite-duration", "empty-source"])
def test_invalid_or_stale_reports_cannot_bridge_observation_gaps(api, bad):
    evidence = Evidence(api)
    evidence.report(0)
    evidence.report(1)
    values = {"sampled_at_ms": 0} if bad == "zero" else {}
    if bad == "stale":
        values["sampled_at_ms"] = int(evidence.clock * 1000 - 2000)
    elif bad == "future":
        values["sampled_at_ms"] = int((evidence.clock + 10) * 1000)
    elif bad == "nan-position":
        values["position"] = float("nan")
    elif bad == "infinite-duration":
        values["duration"] = float("inf")
    elif bad == "empty-source":
        values["source"] = ""
    position = values.pop("position", 50)
    evidence.report(position, **values)
    evidence.report(80)
    evidence.report(81)
    assert evidence.latest()["watched"] == pytest.approx(2)


def test_duplicate_and_out_of_order_reports_do_not_count_again(api):
    evidence = Evidence(api)
    evidence.report(0)
    current = evidence.report(1)
    evidence.observer.observe(current)
    evidence.observer.observe(replace(current, position=99, sampled_at_ms=current.sampled_at_ms - 500))
    evidence.report(2)
    batch = evidence.latest()
    assert batch["watched"] == 2 and batch["media"] == 2 and covered(batch) == 2
    evidence.report(50, advance=10)
    evidence.report(51)
    batch = evidence.latest()
    assert batch["watched"] == 3 and batch["media"] == 3 and covered(batch) == 3
    assert batch["unknown"] >= 10


def test_seek_jumps_are_excluded_and_rewatch_does_not_inflate_unique_coverage(api):
    evidence = Evidence(api)
    for position in range(11):
        evidence.report(position)
    evidence.report(90, seeking=True)
    evidence.report(90)
    for position in range(91, 101):
        evidence.report(position)
    batch = evidence.latest()
    assert batch["watched"] == 20 and batch["media"] == 20 and covered(batch) == 20
    evidence.report(90, seeking=True)
    evidence.report(90)
    for position in range(91, 101):
        evidence.report(position)
    batch = evidence.latest()
    assert batch["watched"] == 30 and batch["media"] == 30 and covered(batch) == 20


@pytest.mark.parametrize("coverage,expected", [(89.9, 0), (90.0, 1)])
def test_completion_requires_eof_and_real_ninety_percent_coverage(api, coverage, expected):
    evidence = Evidence(api)
    for position in range(90):
        evidence.report(position)
    evidence.report(coverage)
    assert evidence.latest()["completed"] == 0
    final = evidence.report(100, ended=True, paused=True)
    evidence.observer.observe(final)
    evidence.report(100, ended=True, paused=True)
    batch = evidence.latest()
    assert batch["completed"] == expected
    assert covered(batch) == pytest.approx(coverage)
    assert batch["started"] == 1


def test_source_generation_changes_do_not_borrow_previous_coverage(api):
    evidence = Evidence(api)
    for position in range(91):
        evidence.report(position)
    first_id = evidence.latest()["id"]
    evidence.report(90, generation=2)
    for position in range(91, 100):
        evidence.report(position, generation=2)
    evidence.report(100, generation=2, ended=True)
    batch = evidence.latest()
    assert batch["id"] != first_id
    assert batch["completed"] == 0 and covered(batch) == 9


@pytest.mark.parametrize("pending", [False, True], ids=["accepted", "pending-submit"])
def test_stop_then_same_source_generation_opens_a_new_run_without_borrowing_completion(api, pending):
    accepting = True
    submitted = []

    def submit(batch):
        submitted.append(batch)
        return accepting

    evidence = Evidence(api, submit=submit)
    for position in range(91):
        evidence.report(position)
    assert evidence.observer.flush()
    first_id = submitted[-1]["id"]
    accepting = not pending
    evidence.report(100, ended=True, paused=True)
    # PlaybackController._stop_player retires the instance here. A new native
    # or browser instance starts its generation at one again for the same URL.
    evidence.observer.boundary("stop")
    if pending:
        evidence.report(0)
        evidence.report(1)
        assert submitted[-1]["id"] == first_id
        assert submitted[-1]["watched"] == 90
        assert evidence.observer._data["watched"] == 90, "new opening mutated the pending old run"
        accepting = True
    evidence.report(0)
    evidence.report(1)
    evidence.report(100, ended=True, paused=True)
    assert evidence.observer.flush()
    second = submitted[-1]
    assert second["id"] != first_id, "retired instance reused the old completed run"
    assert second["watched"] == 1 and covered(second) == 1
    assert second["started"] == 1 and second["completed"] == 0
    old = [batch for batch in submitted if batch["id"] == first_id]
    assert old[-1]["watched"] == 90 and old[-1]["completed"] == 1


def test_backend_change_with_same_source_generation_is_a_distinct_run(api):
    evidence = Evidence(api)
    for position in range(91):
        evidence.report(position, backend="native")
    evidence.report(100, backend="native", ended=True, paused=True)
    first_id = evidence.latest()["id"]
    evidence.report(0, backend="browser")
    evidence.report(1, backend="browser")
    evidence.report(100, backend="browser", ended=True, paused=True)
    second = evidence.latest()
    assert second["id"] != first_id, "backend namespace reused the completed native run"
    assert second["backend"] == "browser"
    assert second["watched"] == 1 and covered(second) == 1 and second["completed"] == 0


def test_info_and_debug_level_changes_preserve_totals_and_exclude_disabled_gaps(api):
    evidence = Evidence(api)
    evidence.report(0)
    evidence.report(1)
    evidence.level = logging.WARNING
    evidence.report(2)
    evidence.report(50, advance=100)
    evidence.level = logging.INFO
    evidence.report(80)
    evidence.report(81)
    assert evidence.latest()["watched"] == 2
    evidence.level = logging.DEBUG
    evidence.report(82)
    evidence.report(83, buffering=True)
    evidence.report(83, buffering=True)
    debug = evidence.latest()
    assert debug["buffered"] == 1 and debug["buffer_events"] == 1
    evidence.level = logging.INFO
    evidence.report(83, buffering=True)
    evidence.report(83, buffering=True)
    info = evidence.latest()
    assert info["buffered"] == 1 and info["buffer_events"] == 1
    assert info["watched"] == 2


def test_room_viewing_is_local_evidence_and_missing_shared_evidence_stays_unknown(api):
    evidence = Evidence(api, level=logging.DEBUG)
    evidence.report(0, context={"room": True})
    evidence.report(1, context={"room": True})
    evidence.report(2, context={"room": False})
    evidence.report(3, context={"room": False})
    batch = evidence.latest()
    assert batch["watched"] == 3 and batch["room"] == 1
    assert batch["shared"] == 0 and batch["shared_observed"] == 0


def test_debug_quality_uses_observed_intervals_and_keeps_uncertainty_unknown(api):
    evidence = Evidence(api, level=logging.DEBUG)
    evidence.report(0, speed=1.1)
    evidence.report(1.1, speed=1.1, context={"drift": 0.1, "uncertainty": 0.05})
    evidence.report(2.2, speed=1.1, context={"drift": -0.5, "uncertainty": 0.05})
    evidence.report(3.3, speed=1.1, context={"drift": 0.0, "uncertainty": 1.0})
    evidence.report(4.4, speed=1.1)
    batch = evidence.latest()
    assert batch["sync_observed"] == 2 and batch["sync_good"] == 1
    assert batch["drift_work"] == pytest.approx(0.6)
    assert batch["correction_time"] == 4 and batch["correction_work"] == pytest.approx(0.4)


def test_rejected_flush_preserves_cumulative_run_until_retry_without_source_leak(api):
    received = []

    def unavailable(payload):
        received.append(payload)
        return len(received) > 1

    evidence = Evidence(api, submit=unavailable)
    source = "https://user:privatepassword@example.invalid/private-capability?token=verysecrettoken"
    evidence.report(0, source=source)
    evidence.report(1, source=source)
    assert evidence.observer.flush() is False
    assert evidence.observer.flush() is True
    assert received[0]["id"] == received[1]["id"]
    assert received[0]["watched"] == received[1]["watched"] == 1
    assert received[1]["sequence"] > received[0]["sequence"]
    assert len(received[1]["source"]) == 64
    assert not any(secret in repr(received) for secret in (source, "privatepassword", "private-capability", "verysecrettoken"))


@pytest.fixture
def archives(api, tmp_path):
    owned = []

    def create(path=None, **kwargs):
        owner = api.archive.ArchiveHandler(path or tmp_path / f"archive-{len(owned)}.sqlite",
                                          interval_seconds=0.01, track_activity=False, **kwargs)
        owned.append(owner)
        return owner

    yield create
    for owner in owned:
        owner.begin_shutdown()
    deadline = time.monotonic() + 7
    while any(not owner.drained for owner in owned) and time.monotonic() < deadline:
        time.sleep(0.01)
    for owner in owned:
        owner.close()
        assert owner.drained, "test left an owned statistics writer alive"


def payload(api, seconds=2, **kwargs):
    evidence = Evidence(api, **kwargs)
    for position in range(seconds + 1):
        evidence.report(position)
    return evidence.latest()


def test_archive_replay_reorder_reopen_and_raw_compaction_preserve_one_lifetime_run(api, archives):
    archive = archives(max_rows=2, rollup_rows=2)
    assert hasattr(archive, "record_playback"), "published archive has no typed playback persistence"
    evidence = Evidence(api)
    for position in range(3):
        evidence.report(position)
    first = evidence.latest()
    for position in (3, 4):
        evidence.report(position)
    later = evidence.latest()
    for batch in (later, first, later):
        assert archive.record_playback(batch)
    for index in range(11):
        archive.handle(logging.LogRecord("fixture.analytics", logging.INFO, "", 0, f"event {index}", (), None))
    assert archive.drain(5)
    snapshot = archive.snapshot()
    assert snapshot["playback"]["watched"] == snapshot["playback"]["covered"] == 4
    assert snapshot["playback"]["media"] == 4 and snapshot["playback"]["started"] == 1
    assert snapshot["raw_rows"] == 1 and snapshot["rolled_events"] == 10
    assert snapshot["rollup_rows"] <= 2 and snapshot["levels"]["INFO"] == 11
    archive.close()
    reopened = archives(archive.path, max_rows=2, rollup_rows=2)
    assert reopened.record_playback(later) and reopened.record_playback(first)
    assert reopened.drain(5)
    assert reopened.snapshot()["playback"] == snapshot["playback"]
    with sqlite3.connect(archive.path) as conn:
        assert conn.execute("SELECT count(*) FROM playback_runs").fetchone()[0] == 1
        rollups = conn.execute("SELECT events,levels,sources,compactions FROM log_rollups").fetchall()
    assert sum(row[0] for row in rollups) == 10
    assert sum(json.loads(row[1]).get("INFO", 0) for row in rollups) == 10
    assert sum(json.loads(row[2]).get("fixture.analytics", 0) for row in rollups) == 10
    assert sum(row[3] for row in rollups) >= 3


def test_archive_completion_is_not_reearned_after_retry_and_reopen(api, archives):
    archive = archives()
    evidence = Evidence(api)
    for position in range(91):
        evidence.report(position)
    evidence.report(100, ended=True)
    completed = evidence.latest()
    for batch in evidence.batches:
        assert archive.record_playback(batch)
    assert archive.drain(5)
    snapshot = archive.snapshot()["playback"]
    assert snapshot["completed"] == snapshot["started"] == 1
    assert snapshot["covered"] == 90 and snapshot["watched"] == 90
    archive.close()
    reopened = archives(archive.path)
    # A later sequence with unchanged cumulative counters is a real retry.
    assert reopened.record_playback({**completed, "sequence": 1000})
    assert reopened.drain(5)
    assert reopened.snapshot()["playback"]["completed"] == 1


def test_existing_v1_archive_upgrades_without_erasing_history_or_recounting(api, archives, tmp_path):
    path = tmp_path / "legacy.sqlite"
    with sqlite3.connect(path) as conn:
        conn.executescript("""
            CREATE TABLE events(id INTEGER PRIMARY KEY,created REAL NOT NULL,day TEXT NOT NULL,
                level TEXT NOT NULL,source TEXT NOT NULL,task TEXT NOT NULL,stage TEXT NOT NULL,
                message TEXT NOT NULL,size INTEGER NOT NULL);
            CREATE INDEX event_created ON events(created);
            CREATE TABLE levels(day TEXT,level TEXT,count INTEGER NOT NULL,PRIMARY KEY(day,level));
            CREATE TABLE activity(day TEXT PRIMARY KEY,uptime REAL NOT NULL DEFAULT 0,
                cpu_sum REAL NOT NULL DEFAULT 0,cpu_count INTEGER NOT NULL DEFAULT 0,
                rss_sum REAL NOT NULL DEFAULT 0,rss_count INTEGER NOT NULL DEFAULT 0);
            INSERT INTO events VALUES(1,946684800,'2000-01-01','INFO','old','-','-','old event',9);
            INSERT INTO levels VALUES('2000-01-01','INFO',1);
            INSERT INTO activity(day,uptime) VALUES('2000-01-01',123);
            PRAGMA user_version=1;
        """)
    archive = archives(path)
    batch = payload(api)
    assert archive.record_playback(batch) and archive.drain(5)
    snapshot = archive.snapshot()
    assert snapshot["levels"] == {"INFO": 1}
    assert snapshot["uptime_seconds"] == 123 and snapshot["raw_rows"] == 1
    assert snapshot["playback"]["watched"] == 2
    archive.close()
    reopened = archives(path)
    assert reopened.record_playback(batch) and reopened.drain(5)
    assert reopened.snapshot()["playback"]["watched"] == 2


@pytest.mark.parametrize("bad", ["nan", "negative", "overlap", "unknown", "oversized", "bad-id"])
def test_invalid_playback_cannot_poison_archive_or_persist_private_fields(api, archives, bad):
    archive = archives()
    good = payload(api)
    value = json.loads(json.dumps(good))
    if bad == "nan":
        value["watched"] = float("nan")
    elif bad == "negative":
        value["room"] = -1
    elif bad == "overlap":
        value["intervals"] = [[0, 2], [1, 3]]
    elif bad == "unknown":
        value["private_url"] = "https://private.invalid/?token=private"
    elif bad == "oversized":
        value["intervals"] = [[index * 2, index * 2 + 1] for index in range(513)]
    elif bad == "bad-id":
        value["id"] = "https://private.invalid/?token=private"
    assert archive.record_playback(value) is False
    assert archive.record_playback(good) and archive.drain(5)
    assert archive.snapshot()["playback"]["watched"] == 2
    assert archive.snapshot()["error"] == ""
    with sqlite3.connect(archive.path) as conn:
        assert "private" not in repr(conn.execute("SELECT * FROM playback_runs").fetchall())


def test_queue_is_bounded_nonblocking_copies_payload_and_shutdown_drains_owned_writer(api, archives, monkeypatch, qtbot):
    entered, release = threading.Event(), threading.Event()
    real_apply = api.archive.ArchiveHandler._playback

    def held(conn, item):
        entered.set()
        assert release.wait(5)
        real_apply(conn, item)

    monkeypatch.setattr(api.archive.ArchiveHandler, "_playback", staticmethod(held))
    archive = archives(queue_bytes=5000)
    batch = payload(api)
    original = json.loads(json.dumps(batch))
    try:
        assert archive.record_playback(batch)
        archive._wake.set()
        qtbot.waitUntil(entered.is_set)
        batch["watched"] = 999
        batch["intervals"][0][1] = 999
        started = time.monotonic()
        results = [archive.record_playback({**original, "sequence": index + 2}) for index in range(100)]
        assert time.monotonic() - started < 1
        assert any(results) and not all(results)
        assert archive._queued_bytes <= 5000
        assert archive._thread.name == "mda-statistics"
        from PySide6.QtCore import QTimer

        heartbeat = []
        QTimer.singleShot(0, lambda: heartbeat.append(True))
        qtbot.waitUntil(lambda: bool(heartbeat))
        assert not archive.drain(0.01)
        archive.begin_shutdown()
        assert not archive.record_playback(original)
    finally:
        release.set()
    assert archive.drain(5)
    qtbot.waitUntil(lambda: archive.drained)
    snapshot = archive.snapshot()
    assert snapshot["playback"]["watched"] == 2 and snapshot["playback"]["covered"] == 2
    assert snapshot["dropped"] == results.count(False)


def test_playback_transaction_rolls_back_partial_deltas_before_retry(api, archives, monkeypatch):
    failed = threading.Event()
    real_apply = api.archive.ArchiveHandler._playback

    def fail_once(conn, item):
        real_apply(conn, item)
        if not failed.is_set():
            failed.set()
            raise sqlite3.OperationalError("controlled failure before transaction commit")

    monkeypatch.setattr(api.archive.ArchiveHandler, "_playback", staticmethod(fail_once))
    archive = archives()
    assert archive.record_playback(payload(api))
    assert not archive.drain(0.1)
    assert failed.wait(2)
    assert archive.snapshot()["playback"] == {}, "uncommitted lifetime deltas leaked from failed batch"
    assert archive.drain(7)
    snapshot = archive.snapshot()
    assert snapshot["playback"]["watched"] == snapshot["playback"]["covered"] == 2
    assert snapshot["playback"]["started"] == 1 and snapshot["error"] == ""


def test_fragmented_coverage_stays_bounded_and_never_claims_completion(api):
    evidence = Evidence(api)
    for index in range(520):
        position = index * 3
        evidence.report(position, duration=2000, seeking=True)
        evidence.report(position, duration=2000)
        evidence.report(position + 1, duration=2000)
    evidence.report(2000, ended=True, duration=2000)
    batch = evidence.latest()
    assert batch["coverage_limited"] is True
    assert len(batch["intervals"]) <= 512 and batch["completed"] == 0
    assert batch["watched"] == batch["media"] == 520


def test_debug_denominator_excludes_info_watch_and_level_gaps(api):
    evidence = Evidence(api)
    for position in range(11):
        evidence.report(position)
    evidence.level = logging.DEBUG
    evidence.report(11)
    evidence.report(12)
    evidence.report(12, buffering=True)
    evidence.report(12, buffering=True)
    batch = evidence.latest()
    assert batch["watched"] == 11
    assert batch["debug_watched"] == 1 and batch["buffered"] == 1


@pytest.mark.parametrize("backend", ["native", "browser"])
def test_real_backend_reports_reach_one_collector_while_statistics_page_is_hidden(
    api, archives, settings, qtbot, monkeypatch, tmp_path, backend,
):
    from mediadl.services.cookies import CookieService
    from mediadl.ui.controllers import playback_controller
    from mediadl.watch import browser_player, player_proxy
    from mediadl.watch import player_ipc as ipc

    archive = archives()
    clock = SimpleNamespace(value=1000.0)
    root = logging.getLogger()
    root.addHandler(archive)
    monkeypatch.setattr(root, "level", logging.INFO)
    real_observer = api.analytics.PlaybackObserver
    monkeypatch.setattr(playback_controller, "PlaybackObserver", lambda: real_observer(now=lambda: clock.value))
    owner = playback_controller.PlaybackController(settings, CookieService(settings), SimpleNamespace())
    assert isinstance(owner._playback_analytics, real_observer)
    reads = []

    class Repository:
        def snapshot(self):
            reads.append(threading.get_ident())
            return {"downloads": 0, "bytes": 0, "duration": 0, "audio": 0, "days": []}

    page = api.controller.StatisticsController(settings, archive=archive, repository=Repository())
    module = player_proxy if backend == "native" else browser_player
    monkeypatch.setattr(module, "time", SimpleNamespace(
        monotonic=lambda: clock.value, monotonic_ns=lambda: int(clock.value * 1_000_000_000),
    ))
    player = module.PlayerProcess() if backend == "native" else module.BrowserPlayer()
    if backend == "native":
        monkeypatch.setattr(player, "start", lambda: True)
        player._authorised = True
    media = tmp_path / "private-local-video.mp4"
    media.write_bytes(b"controlled source without decoding")
    player.load(str(media))
    owner._player = player
    owner._player_events = playback_controller._PlayerEvents(owner, player)
    # Painting and window visibility are outside this accepted-state trace.
    monkeypatch.setattr(owner, "_sync_overlay", lambda: None)
    monkeypatch.setattr(owner, "_sync_pause_auto_hide", lambda: None)

    def report(position, **fields):
        clock.value += 1
        values = {"position": position, "duration": 100, "ready": True, "paused": False,
                  "buffering": False, "seeking": False, "seekable": True}
        values.update(fields)
        if backend == "native":
            player._handle({"t": ipc.STATE, ipc.APPLIED_NUMBER: player._commands,
                            "sample_mono_ms": int(clock.value * 1000), **values})
        else:
            player.accept_report({"sourceRevision": player._source_revision,
                                  "command": player._command, **values})

    try:
        for position in (0, 1, 2):
            report(position)
        report(2, paused=True)
        report(2, paused=True)
        generation = player.analytics_sample.generation
        assert player.seek(50)
        assert player.analytics_sample.generation == generation, "seek split one logical viewing into another start"
        report(50, seeking=True)
        for position in (80, 81, 82):
            report(position)
        player.crashed.emit(True)
        report(90)
        report(91)
        assert owner._playback_analytics.flush() and archive.drain(5)
        assert not reads and not page.busy, "hidden statistics page read SQL during playback"
        sample = player.analytics_sample
        assert isinstance(sample, api.analytics.PlaybackSample) and sample.backend == backend
        totals = archive.snapshot()["playback"]
        assert totals["watched"] == totals["media"] == totals["covered"] == 5
        assert totals["started"] == 1 and totals["failures"] == 1
        assert totals.get("completed", 0) == 0 and totals.get("shared_observed", 0) == 0
        page.setPresented(True)
        qtbot.waitUntil(lambda: not page.busy)
        assert reads and page.snapshot["archive"]["playback"]["watched"] == 5
        # Exact-owner relay must reject a signal queued from a retired backend.
        owner._player = None
        report(92)
        player.failed.emit("controlled retired player failure")
        assert owner._playback_analytics.flush() and archive.drain(5)
        assert archive.snapshot()["playback"] == totals
        owner._player = player
        owner.seal_shutdown()
        report(93)
        assert owner._playback_analytics.flush() and archive.drain(5)
        assert archive.snapshot()["playback"] == totals
    finally:
        page.shutdown()
        owner.begin_shutdown()
        qtbot.waitUntil(lambda: owner.drained, timeout=7000)
        root.removeHandler(archive)


def test_dashboard_groups_use_real_aggregates_and_mute_without_erasing_progress(api, archives, settings, qtbot, monkeypatch):
    monkeypatch.setattr(logging.getLogger(), "level", logging.INFO)
    archive = archives()
    evidence = Evidence(api, submit=archive.record_playback, level=logging.DEBUG)
    for position in range(91):
        evidence.report(position, context={"room": True, "drift": 0.1, "uncertainty": 0.05})
    evidence.report(100, ended=True)
    assert evidence.observer.flush() and archive.drain(5)
    assert archive.record_feature("local_resume", 1, event_id="d" * 32) and archive.drain(5)

    class Repository:
        def snapshot(self):
            return {"downloads": 0, "bytes": 0, "duration": 0, "audio": 0, "days": []}

    settings.advanced.log_level = "DEBUG"
    owner = api.controller.StatisticsController(settings, archive=archive, repository=Repository())
    try:
        owner.setPresented(True)
        qtbot.waitUntil(lambda: not owner.busy)
        snapshot = owner.snapshot
        assert [group["title"] for group in snapshot["groups"]] == ["Общее", "Загрузки", "Мой просмотр", "Комнаты", "Качество", "Кеш и возврат", "Мои серверы"]
        assert [group["id"] for group in snapshot["groups"]] == [6, 0, 1, 2, 3, 4, 5]
        assert [len(group["cards"]) for group in snapshot["groups"]] == [3, 3, 25, 14, 8, 6, 4]
        # No authenticated owner snapshot was supplied: count local server
        # receipts honestly and leave unobserved remote metrics unknown.
        assert {card["title"]: card["value"] for card in snapshot["groups"][-1]["cards"]} == {
            "Серверы под контролем": "0", "Зрительские часы": "—",
            "Вместе на моих серверах": "—", "Принято публикаций": "—",
        }
        cards = {card["title"]: card for group in snapshot["groups"] for card in group["cards"]}
        assert cards["Просмотров начато"]["value"] == cards["Досмотрено"]["value"] == "1"
        assert cards["Продолжений просмотра"]["value"] == "1"
        assert cards["Доля просмотра в комнате"]["value"] == "100.0%"
        assert cards["В выбранном допуске"]["value"] == "100.0%"
        assert cards["Доля буферизации"]["value"] == "0.0%"
        assert len(snapshot["watchDays"]) == 365 and sum(row["count"] for row in snapshot["watchDays"]) == 1.5
        goals = {goal["title"]: goal for goal in snapshot["achievements"]}
        assert goals["Начало истории"]["earned"] and goals["До титров"]["earned"]
        assert goals["Час историй"]["progress"] == pytest.approx(90 / 3600)
        assert goals["В одном ритме"]["progress"] == pytest.approx(90 / 1800)
        stored = snapshot["archive"]["playback"]
        for level in ("WARNING", "INFO", "DEBUG"):
            settings.advanced.log_level = level
            owner.refresh()
            qtbot.waitUntil(lambda: not owner.busy)
            result = owner.snapshot
            groups = {group["id"]: group for group in result["groups"]}
            assert result["archive"]["playback"] == stored
            assert all(card["enabled"] is (level in {"INFO", "DEBUG"}) for card in groups[1]["cards"])
            assert all(card["enabled"] is (level == "DEBUG") for card in groups[3]["cards"])
            for goal in result["achievements"][6:]:
                assert goal["enabled"] is (level == "DEBUG" or (level == "INFO" and goal["required"] == "INFO"))
                assert goal["required"] in {"INFO", "DEBUG"}
            assert {goal["title"]: goal["progress"] for goal in result["achievements"]} == {
                title: goal["progress"] for title, goal in goals.items()
            }
            if level == "WARNING":
                assert all("INFO" in card["hint"] for card in groups[1]["cards"])
    finally:
        owner.shutdown()


def test_rollup_failure_rolls_back_summary_and_raw_deletion_then_retries_once(api, archives, qtbot):
    previous = archives(max_rows=10)
    for index in range(4):
        previous.handle(logging.LogRecord("rollup.fixture", logging.INFO, "", 0, f"event {index}", (), None))
    assert previous.drain(5)
    previous.close()
    with sqlite3.connect(previous.path) as conn:
        conn.execute("""CREATE TRIGGER controlled_fault BEFORE DELETE ON events
            BEGIN SELECT RAISE(ABORT,'controlled rollup crash boundary'); END""")
    reopened = archives(previous.path, max_rows=4)
    reopened._wake.set()
    qtbot.waitUntil(lambda: bool(reopened.snapshot()["error"]), timeout=3000)
    with sqlite3.connect(previous.path) as conn:
        assert conn.execute("SELECT count(*) FROM events").fetchone()[0] == 4
        assert conn.execute("SELECT count(*) FROM log_rollups").fetchone()[0] == 0
        assert conn.execute("SELECT sum(count) FROM levels").fetchone()[0] == 4
        conn.execute("DROP TRIGGER controlled_fault")
    # Wake a retry without submitting an extra raw event or changing counters.
    reopened._wake.set()
    qtbot.waitUntil(lambda: reopened.snapshot()["rolled_events"] == 4, timeout=7000)
    snapshot = reopened.snapshot()
    assert snapshot["raw_rows"] == 0 and snapshot["rollup_rows"] == 1
    assert snapshot["levels"] == {"INFO": 4} and not snapshot["error"]


def test_rollup_merging_preserves_counts_bytes_extrema_and_bounds_source_cardinality(api, archives):
    archive = archives(max_rows=100, rollup_rows=1)
    expected_bytes = 0
    for index in range(300):
        record = logging.LogRecord(f"fixture.source{index}", logging.WARNING if index % 2 else logging.INFO,
                                   "", 0, "rollup payload", (), None)
        record.created = 1000000000 + (299 - index) * 10
        expected_bytes += len(("rollup payload" + record.name + "--").encode())
        archive.handle(record)
    assert archive.drain(5)
    snapshot = archive.snapshot()
    assert snapshot["raw_rows"] == 0 and snapshot["rollup_rows"] == 1
    assert snapshot["rolled_events"] == 300 and snapshot["rolled_bytes"] == expected_bytes
    assert snapshot["levels"] == {"INFO": 150, "WARNING": 150}
    with sqlite3.connect(archive.path) as conn:
        rows = conn.execute("SELECT first_created,last_created,events,bytes,levels,sources FROM log_rollups").fetchall()
    assert min(row[0] for row in rows) == 1000000000
    assert max(row[1] for row in rows) == 1000002990
    assert sum(row[2] for row in rows) == 300 and sum(row[3] for row in rows) == expected_bytes
    for row in rows:
        assert sum(json.loads(row[4]).values()) == row[2]
        assert sum(json.loads(row[5]).values()) == row[2] and len(json.loads(row[5])) <= 256
    assert json.loads(rows[0][5])["__other__"] == 45


def test_feature_events_commit_once_with_playback_and_survive_compaction_and_reopen(api, archives, monkeypatch):
    monkeypatch.setattr(logging.getLogger(), "level", logging.INFO)
    assert hasattr(api.archive.ArchiveHandler, "record_feature"), "published archive has no typed cache/recovery evidence"
    archive = archives(max_rows=2, rollup_rows=1)
    features = (("cache_hit", 1024), ("sleep_recovery", 2.5),
                ("handoff_restore", 1), ("reconnect_restore", 1), ("local_resume", 1))
    for index, (kind, value) in enumerate(features):
        identity = f"{index:032x}"
        assert archive.record_feature(kind, value, event_id=identity)
        assert archive.record_feature(kind, value, event_id=identity)
    assert archive.record_playback(payload(api))
    for index in range(6):
        archive.handle(logging.LogRecord("features.fixture", logging.INFO, "", 0, str(index), (), None))
    assert archive.drain(5)
    totals = archive.snapshot()["playback"]
    assert totals["cache_hits"] == totals["sleep_recoveries"] == 1
    assert totals["handoff_restores"] == totals["reconnect_restores"] == 1
    assert totals["local_resumes"] == 1
    assert totals["cache_reused_bytes"] == 1024 and totals["sleep_recovery_seconds"] == 2.5
    assert totals["watched"] == 2 and archive.snapshot()["rolled_events"] == 6
    archive.close()
    reopened = archives(archive.path)
    for index, (kind, value) in enumerate(features):
        assert reopened.record_feature(kind, value, event_id=f"{index:032x}")
    assert reopened.drain(5) and reopened.snapshot()["playback"] == totals
    with sqlite3.connect(archive.path) as conn:
        assert conn.execute("SELECT count(*) FROM feature_events").fetchone()[0] == len(features)


@pytest.mark.parametrize("bad", [True, -1, float("nan"), float("inf"), "private-token", 2**63])
def test_invalid_features_and_disabled_level_cannot_poison_persisted_totals(api, archives, monkeypatch, bad):
    root = logging.getLogger()
    monkeypatch.setattr(root, "level", logging.INFO)
    archive = archives()
    assert hasattr(archive, "record_feature"), "published archive has no typed cache/recovery evidence"
    assert not archive.record_feature("cache_hit", bad, event_id="1" * 32)
    assert not archive.record_feature("private-token", 1, event_id="2" * 32)
    assert not archive.record_feature("cache_hit", 1, event_id="private-token")
    monkeypatch.setattr(root, "level", logging.WARNING)
    assert not archive.record_feature("cache_hit", 1, event_id="3" * 32)
    monkeypatch.setattr(root, "level", logging.INFO)
    assert archive.record_feature("cache_hit", 0, event_id="4" * 32) and archive.drain(5)
    assert archive.snapshot()["playback"] == {"cache_hits": 1, "cache_reused_bytes": 0}
    archive.begin_shutdown()
    assert not archive.record_feature("cache_hit", 1, event_id="5" * 32)


def test_feature_failure_rolls_back_shared_transaction_before_idempotent_retry(api, archives, monkeypatch):
    monkeypatch.setattr(logging.getLogger(), "level", logging.INFO)
    failed = threading.Event()
    real_apply = api.archive.ArchiveHandler._feature

    def fail_once(conn, item):
        real_apply(conn, item)
        if not failed.is_set():
            failed.set()
            raise sqlite3.OperationalError("controlled feature commit failure")

    monkeypatch.setattr(api.archive.ArchiveHandler, "_feature", staticmethod(fail_once))
    archive = archives()
    assert archive.record_feature("cache_hit", 123, event_id="1" * 32)
    assert not archive.drain(0.1) and failed.wait(2)
    assert archive.snapshot()["playback"] == {}
    assert archive.drain(7)
    assert archive.snapshot()["playback"] == {"cache_hits": 1, "cache_reused_bytes": 123}
    with sqlite3.connect(archive.path) as conn:
        assert conn.execute("SELECT count(*) FROM feature_events").fetchone()[0] == 1


@pytest.mark.parametrize("invalidate", ["none", "source", "stop", "level"])
def test_sleep_recovery_requires_started_source_then_fresh_movement_without_sleep_watch(
    api, archives, monkeypatch, invalidate,
):
    monkeypatch.setattr(logging.getLogger(), "level", logging.INFO)
    archive = archives()
    monkeypatch.setattr(api.archive, "get_archive", lambda: archive)
    evidence = Evidence(api)
    evidence.observer.boundary("sleep")  # No playing session exists yet.
    evidence.observer.resumed()
    evidence.report(0)
    evidence.report(1)
    evidence.observer.boundary("sleep")
    evidence.clock += 3600
    evidence.observer.resumed()
    if invalidate == "stop":
        evidence.observer.boundary("stop")
    elif invalidate == "level":
        evidence.level = logging.WARNING
        evidence.report(2)
        evidence.level = logging.INFO
    fields = {"source": "another-source"} if invalidate == "source" else {}
    evidence.report(80, paused=True, **fields)
    evidence.report(80, **fields)
    evidence.report(81, **fields)
    evidence.report(82, **fields)
    assert evidence.observer.flush() and archive.drain(5)
    totals = archive.snapshot()["playback"]
    assert totals.get("sleep_recoveries", 0) == (1 if invalidate == "none" else 0)
    if invalidate == "none":
        assert totals["sleep_recovery_seconds"] == 3
    assert sum(batch["watched"] for batch in evidence.batches[-1:]) <= 3


def test_real_cache_acceptance_records_before_ready_and_cancelled_delivery_does_not_count(
    api, archives, monkeypatch, settings, qtbot, tmp_path,
):
    from mediadl.watch import local_copy

    monkeypatch.setattr(logging.getLogger(), "level", logging.INFO)
    archive = archives()
    monkeypatch.setattr(api.archive, "get_archive", lambda: archive)
    monkeypatch.setattr(local_copy, "copies_root", lambda: tmp_path / "copies")
    monkeypatch.setattr(local_copy, "partials_root", lambda: tmp_path / "partials")
    folder = local_copy.new_copy_dir()
    folder.mkdir(parents=True)
    media = folder / "private-title.mp4"
    media.write_bytes(b"already cached media" * 100)
    url = "https://example.invalid/private-capability?token=private"
    local_copy.remember_copy(folder, media, url, "private title")
    owner = local_copy.LocalCopy(settings)
    ready = []
    owner.ready.connect(lambda *_args: ready.append(archive._submitted))
    try:
        owner.fetch(url)
        qtbot.waitUntil(lambda: bool(ready), timeout=5000)
        assert ready[0] >= 1 and archive.drain(5)
        assert archive.snapshot()["playback"] == {"cache_hits": 1, "cache_reused_bytes": media.stat().st_size}
        copy = local_copy.find_copy(url)
        assert copy is not None
        owner._adopt(copy)
        owner.cancel()  # Cancels the real queued zero-delay ready delivery.
        owner._deliver_found()
        assert archive.drain(5) and archive.snapshot()["playback"]["cache_hits"] == 1
        monkeypatch.setattr(logging.getLogger(), "level", logging.WARNING)
        owner._adopt(copy)
        qtbot.waitUntil(lambda: len(ready) == 2)
        assert archive.drain(5) and archive.snapshot()["playback"]["cache_hits"] == 1
    finally:
        owner.begin_shutdown()
        qtbot.waitUntil(lambda: owner.drained, timeout=7000)


@pytest.mark.parametrize("handoff", [False, True])
@pytest.mark.parametrize("ending", ["accepted", "wrong-room", "leave-during-signal"])
def test_room_recovery_counts_only_the_once_accepted_current_membership(
    api, archives, monkeypatch, qtbot, handoff, ending,
):
    from mediadl.watch import protocol
    from mediadl.watch.room_client import RoomClient
    from tests.unit.room_client_state import awaiting_room, transport_ready

    monkeypatch.setattr(logging.getLogger(), "level", logging.INFO)
    archive = archives()
    monkeypatch.setattr(api.archive, "get_archive", lambda: archive)
    client = RoomClient()
    monkeypatch.setattr(client, "_send", lambda _frame: True)
    room = protocol.message(protocol.ROOM, code="ACD-34F", host="peer", private=False,
                            members=[], queue=[], queue_revision=1)
    try:
        if handoff:
            monkeypatch.setattr(client, "open", lambda *_args: setattr(client, "_want_connection", True))
            assert client.restore_handoff("wss://example.invalid/ws", "Tester", "", "peer", "token", "ACD-34F")
        else:
            awaiting_room(client)
            transport_ready(client)
            client._peer_id, client._resume_token = "peer", "token"
            client._handle_room(room)
            assert archive.drain(5) and not archive.snapshot()["playback"]
            client._on_disconnected()
        if ending == "leave-during-signal":
            def leave_once():
                client.roomChanged.disconnect(leave_once)
                client.leave_room()

            client.roomChanged.connect(leave_once)
        client._handle_welcome(protocol.message(protocol.WELCOME, peer_id="peer", resume_token="rotated"))
        candidate = {**room, "code": "EFG-56H"} if ending == "wrong-room" else room
        client._handle_room(candidate)
        client._handle_room(candidate)
        assert archive.drain(5)
        totals = archive.snapshot()["playback"]
        metric = "handoff_restores" if handoff else "reconnect_restores"
        assert totals.get(metric, 0) == (1 if ending == "accepted" else 0)
        assert totals.get("reconnect_restores" if handoff else "handoff_restores", 0) == 0
    finally:
        client.close()


def test_hiding_page_cancels_archive_read_queued_behind_history_snapshot(api, settings, qtbot):
    entered, release = threading.Event(), threading.Event()
    archive_reads = []

    class Repository:
        def snapshot(self):
            entered.set()
            assert release.wait(5)
            return {"downloads": 0, "bytes": 0, "duration": 0, "audio": 0, "days": []}

    class Archive:
        def snapshot(self):
            archive_reads.append(threading.get_ident())
            return {}

    page = api.controller.StatisticsController(settings, repository=Repository(), archive=Archive())
    try:
        page.setPresented(True)
        qtbot.waitUntil(entered.is_set)
        page.setPresented(False)
        release.set()
        qtbot.waitUntil(lambda: page._jobs.idle)
        assert not archive_reads, "cancelled hidden page started another SQLite read"
        assert not page.busy and not page.snapshot.get("groups")
    finally:
        release.set()
        page.shutdown()


def test_watch_calendar_uses_utc_today_when_local_date_is_already_tomorrow(
    api, archives, settings, qtbot, monkeypatch,
):
    class LocalDate(date):
        @classmethod
        def today(cls):
            return cls(2026, 10, 28)

    class UtcClock(datetime):
        @classmethod
        def now(cls, tz=None):
            assert tz is UTC
            return cls(2026, 10, 27, 22, tzinfo=UTC)

    monkeypatch.setattr(api.controller, "date", LocalDate)
    monkeypatch.setattr(api.controller, "datetime", UtcClock, raising=False)
    archive = archives()
    batch = payload(api, seconds=60)
    batch["day"] = "2026-10-27"
    assert archive.record_playback(batch) and archive.drain(5)

    class Repository:
        def snapshot(self):
            return {"downloads": 0, "bytes": 0, "duration": 0, "audio": 0, "days": []}

    page = api.controller.StatisticsController(settings, archive=archive, repository=Repository())
    try:
        page.setPresented(True)
        qtbot.waitUntil(lambda: not page.busy)
        assert len(page.snapshot["watchDays"]) == 365
        assert page.snapshot["watchDays"][-1]["day"] == "27.10", "UTC chart used the local calendar day"
        assert page.snapshot["watchDays"][-1]["count"] == 1
    finally:
        page.shutdown()

