"""Logical playback evidence survives physical reload, rollback and raw compaction.

These tests use the real observer and archive writer, with deterministic player
reports and wall clocks. No GUI or native player is needed for this contract.
"""

from __future__ import annotations

import copy
import inspect
import io
import logging
import os
import sqlite3
import subprocess
import sys
import tarfile
import threading
from datetime import UTC, datetime
from pathlib import Path

import pytest

from tests.unit.test_playback_analytics import api as api
from tests.unit.test_playback_analytics import archives as archives
from tests.unit.test_playback_analytics import payload

START = datetime(2026, 6, 1, 12, tzinfo=UTC).timestamp()


def _row(start=START, seconds=60, media=0, *, offset=0, audio="", subtitle="", explicit=False, room=False):
    return [start, start + seconds, media, media + seconds, offset, audio, subtitle,
            bool(explicit and audio), bool(explicit and subtitle and subtitle != "off"), room]


def _batch(api, number=1, rows=None, *, session=1, visit=1, content=1, kind="local",
           duration=100, final=False, sequence=1, collection="", unknown=0):
    rows = copy.deepcopy(rows if rows is not None else [_row()])
    item = payload(api)
    item.update(schema=3, id=f"{number:032x}", sequence=sequence, duration=duration,
                content_id=f"{content:064x}" if content else "", final=final,
                intervals=[[row[2], row[3]] for row in rows],
                watched=sum(row[1] - row[0] for row in rows) + unknown,
                media=sum(row[3] - row[2] for row in rows) + unknown,
                room=sum(row[1] - row[0] for row in rows if row[9]),
                started=int(bool(rows or unknown)), completed=0,
                history={"session": f"{session:032x}", "visit": f"{visit:032x}",
                         "kind": kind, "title": f"Movie {content}", "collection": collection,
                         "segments": rows, "limited": False, "unknown": unknown})
    # The cumulative coverage field is a union, independently of wall time.
    from mediadl.core.coverage import union_intervals

    item["intervals"] = union_intervals([], item["intervals"])
    return item


def _history(archive):
    snapshot = archive.snapshot()
    assert "viewing_history" in snapshot, "accepted playback has no durable logical history"
    return snapshot["viewing_history"]


def _accept(archive, *items):
    for item in items:
        assert archive.record_playback(item), "archive rejected valid logical playback evidence"
    assert archive.drain(5)
    return _history(archive)


class LogicalEvidence:
    def __init__(self, api, *, context=None):
        from mediadl.core.viewing_history import ViewingContext

        self.api = api.analytics
        self.clock, self.wall = 1000.0, START
        self.context = context or ViewingContext("1" * 32, "2" * 32, "url", "A film")
        self.batches = []
        args = {"level": lambda: logging.INFO, "now": lambda: self.clock}
        if "wall" in inspect.signature(self.api.PlaybackObserver).parameters:
            args["wall"] = lambda: self.wall
        self.observer = self.api.PlaybackObserver(lambda item: self.batches.append(item) or True, **args)

    def report(self, position, *, elapsed=1, wall_elapsed=None, **fields):
        self.clock += elapsed
        self.wall += elapsed if wall_elapsed is None else wall_elapsed
        values = {"source": "opaque-one", "generation": 1, "position": float(position),
                  "duration": 1000.0, "sampled_at_ms": int(self.clock * 1000), "ready": True,
                  "paused": False}
        supported = self.api.PlaybackSample.__dataclass_fields__
        values.update({key: value for key, value in fields.items() if key in supported})
        sample = self.api.PlaybackSample(**values)
        args = {"content_id": "a" * 64}
        if "history" in inspect.signature(self.observer.observe).parameters:
            args["history"] = self.context
        self.observer.observe(sample, **args)
        return sample

    def latest(self):
        assert self.observer.flush()
        assert self.batches
        return self.batches[-1]


def test_real_observer_emits_logical_context_calendar_and_actual_track_intervals(api):
    evidence = LogicalEvidence(api)
    fields = {"audio_language": "eng", "subtitle_language": "rus", "audio_explicit": True,
              "subtitle_explicit": True}
    for position in range(4):
        evidence.report(position, **fields)
    item = evidence.latest()
    assert item["schema"] == 3, "observer has no logical history, source kind, calendar or tracks"
    history = item["history"]
    assert history["session"] == "1" * 32 and history["visit"] == "2" * 32
    assert history["kind"] == "url" and history["title"] == "A film"
    assert history["unknown"] == 0 and not history["limited"]
    assert sum(row[1] - row[0] for row in history["segments"]) == 3
    assert all(row[5:9] == ["eng", "rus", True, True] for row in history["segments"])
    frozen = copy.deepcopy(item)
    evidence.report(4, **fields)
    assert item == frozen, "later reports changed already admitted history evidence"


def test_logical_history_is_written_without_gui_and_survives_restart(api, archives):
    archive = archives()
    first = _accept(archive, _batch(api))
    assert first["sessions"] == 1 and first["session_p50"] == first["session_p95"] == 60
    assert first["history"][0]["watched"] == 60 and first["history"][0]["title"] == "Movie 1"
    archive.close()
    reopened = archives(archive.path)
    assert _history(reopened) == first
    with sqlite3.connect(archive.path) as conn:
        assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"


def test_explicit_collections_are_written_by_a_real_cli_child_without_gui(api, request, tmp_path):
    source = Path(api.archive.__file__).resolve().parents[2]
    revision = request.config.getoption("--player-baseline-revision")
    if revision:
        root = Path(__file__).resolve().parents[2]
        packed = subprocess.run(["git", "archive", revision, "src"], cwd=root,
                                check=True, capture_output=True).stdout
        baseline = tmp_path / "cli-baseline"
        baseline.mkdir()
        with tarfile.open(fileobj=io.BytesIO(packed)) as archive:
            archive.extractall(baseline, filter="data")
        source = baseline / "src"
    destination = tmp_path / "cli-archive.sqlite"
    script = '''import logging,sys
from pathlib import Path
sys.path.insert(0,sys.argv[1])
from mediadl.services.statistics import ArchiveHandler
logging.getLogger().setLevel(logging.WARNING)
owner=ArchiveHandler(Path(sys.argv[2]),interval_seconds=.01,track_activity=False)
try:
    assert hasattr(owner,"record_history_action"), "no explicit history action API below GUI"
    assert owner.record_history_action("collection", {"id":"c"*32,"name":"Cinema","members":["a"*64]},event_id="d"*32)
    assert owner.drain(5)
    assert "PySide6.QtWidgets" not in sys.modules
finally:
    owner.close()
    assert owner.drained
'''
    result = subprocess.run([sys.executable, "-c", script, str(source), str(destination)],
                            capture_output=True, text=True, timeout=15, env=dict(os.environ))
    assert result.returncode == 0, result.stdout + result.stderr
    with sqlite3.connect(destination) as conn:
        assert conn.execute("SELECT name FROM viewing_collections").fetchall() == [("Cinema",)]
        assert conn.execute("SELECT count(*) FROM viewing_collection_members").fetchone()[0] == 1


def test_physical_reload_and_overlapping_receipts_share_one_logical_visit(api, archives):
    archive = archives()
    first = _batch(api, rows=[_row(seconds=60)], duration=120)
    replacement = _batch(api, 2, [_row(START + 30, 60, 30)], duration=120)
    result = _accept(archive, first, replacement, first, replacement)
    source = result["history"][0]
    assert result["sessions"] == 1 and result["session_p50"] == 90
    assert source["visits"] == 1 and source["watched"] == source["covered"] == 90
    assert not source["continued"] and not source["repeated"]
    assert result["counters"]["known_calendar_seconds"] == 90
    assert sum(day["seconds"] for day in result["days"]) == 90


def test_two_live_archive_owners_share_logical_union_during_download_history_cleanup(api, archives, database, tmp_path):
    from mediadl.database.history_repository import HistoryRepository

    first = archives(tmp_path / "shared-logical-history.sqlite")
    second = archives(first.path)
    downloads = HistoryRepository(database)
    entry = downloads.add({"source_url": "https://example.invalid/owned", "status": "completed"})
    barrier = threading.Barrier(3)
    failures = []

    def write(owner, item):
        try:
            barrier.wait(3)
            for _ in range(20):
                assert owner.record_playback(item)
        except BaseException as error:
            failures.append(error)

    jobs = [threading.Thread(target=write, args=(first, _batch(api, 1, [_row(seconds=60)]))),
            threading.Thread(target=write, args=(second, _batch(api, 2, [_row(START + 30, 60, 30)])))]
    for job in jobs:
        job.start()
    try:
        barrier.wait(3)
        downloads.delete(entry)
    finally:
        for job in jobs:
            job.join(5)
            assert not job.is_alive()
    assert not failures and downloads.count() == 0
    assert first.drain(7) and second.drain(7)
    result = _history(first)
    assert _history(second) == result
    assert result["sessions"] == 1 and result["session_p50"] == 90
    assert result["history"][0]["watched"] == 90 and result["history"][0]["visits"] == 1
    assert result["counters"]["known_calendar_seconds"] == 90


@pytest.mark.parametrize("collision", ["content", "session", "kind", "collection"])
def test_conflicting_logical_visit_is_rejected_before_any_aggregate_changes(api, archives, collision):
    archive = archives()
    original = _batch(api)
    _accept(archive, original)
    before = archive.snapshot()
    other = _batch(api, 2, [_row(START + 100, 60)])
    if collision == "content":
        other["content_id"] = "b" * 64
    else:
        other["history"][collision] = "url" if collision == "kind" else "b" * 32
    assert archive.record_playback(other) and archive.drain(5)
    after = archive.snapshot()
    for key in ("playback", "content", "viewing_history", "achievements"):
        assert after[key] == before[key], f"conflicting {collision} changed {key}"


def test_stale_sequences_and_backwards_context_do_not_add_time_or_replace_receipt(api, archives):
    archive = archives()
    first = _batch(api, rows=[_row(seconds=30)], sequence=1)
    later = _batch(api, rows=[_row(seconds=60)], sequence=2)
    expected = _accept(archive, later, first, later)
    bad = copy.deepcopy(later)
    bad["sequence"] = 3
    bad["history"]["segments"][0][0] -= 1
    bad["history"]["segments"][0][1] -= 1
    assert archive.record_playback(bad) and archive.drain(5)
    assert _history(archive) == expected
    with sqlite3.connect(archive.path) as conn:
        assert conn.execute("SELECT sequence FROM playback_runs").fetchone()[0] == 2


def test_late_distinct_visit_does_not_rewind_latest_source_date(api, archives):
    archive = archives()
    old = _batch(api, 1, [_row(START, 60)], visit=1, session=1)
    recent = _batch(api, 2, [_row(START + 1000, 60)], visit=2, session=2)
    result = _accept(archive, recent, old)
    assert result["history"][0]["last"] == START + 1060, "late receipt rewound latest watched date"
    assert result["history"][0]["visits"] == 2
    assert result["history"][0]["watched"] == 120


def test_out_of_order_distinct_visit_receipts_preserve_confirmed_continuation(api, archives):
    first = _batch(api, 1, [_row(START, 40)], visit=1, session=1)
    resumed = _batch(api, 2, [_row(START + 1000, 60, 40)], visit=2, session=2, final=True)
    chronological = _accept(archives(), first, resumed)
    late_first = _accept(archives(), resumed, first)
    assert chronological["counters"]["resumed_completed"] == 1
    assert late_first["counters"].get("resumed_completed", 0) == 1, "receipt order lost a confirmed continuation"
    assert late_first["history"] == chronological["history"]


def test_local_midnight_dst_fold_and_selected_track_dimensions_use_observed_offsets(api, archives):
    archive = archives()
    before_midnight = datetime(2026, 6, 1, 20, 59, 30, tzinfo=UTC).timestamp()
    autumn = datetime(2026, 11, 1, 5, 30, tzinfo=UTC).timestamp()
    rows = [_row(before_midnight, 60, offset=180, audio="eng", subtitle="off"),
            _row(autumn, 60, 60, offset=-240, audio="eng", subtitle="rus", explicit=True, room=True),
            _row(autumn + 3600, 60, 120, offset=-300, audio="fra", subtitle="rus", explicit=True)]
    result = _accept(archive, _batch(api, rows=rows, duration=1000))
    assert result["active_days"] == 3
    days = {row["day"]: row["seconds"] for row in result["days"]}
    assert days == {"2026-06-01": 30, "2026-06-02": 30, "2026-11-01": 120}
    fold = {(row["hour"], row["offset"]): row["seconds"] for row in result["hours"]}
    assert fold[(1, -240)] == fold[(1, -300)] == 60
    tracks = {(row["channel"], row["language"], row["explicit"]): row["seconds"] for row in result["tracks"]}
    assert tracks[("audio", "eng", False)] == 60 and tracks[("audio", "eng", True)] == 60
    assert tracks[("audio", "fra", True)] == 60 and tracks[("subtitles", "rus", True)] == 120
    assert tracks[("subtitles", "off", False)] == 60
    assert result["counters"]["explicit_audio_seconds"] == result["counters"]["explicit_subtitles_seconds"] == 120


def test_real_observer_clock_jump_seek_sleep_and_stale_reports_do_not_invent_calendar(api):
    evidence = LogicalEvidence(api)
    evidence.report(0)
    evidence.report(1)
    evidence.report(2, wall_elapsed=3601)
    duplicate = evidence.report(3)
    args = {"history": evidence.context, "content_id": "a" * 64}
    evidence.observer.observe(duplicate, **args)
    evidence.report(80, seeking=True)
    evidence.report(80)
    evidence.report(81)
    evidence.observer.boundary("sleep")
    evidence.report(82, elapsed=3600)
    evidence.report(83)
    result = evidence.latest()
    assert result["watched"] == 5
    assert result["history"]["unknown"] == 1
    assert sum(row[1] - row[0] for row in result["history"]["segments"]) == 4
    assert sum(row[3] - row[2] for row in result["history"]["segments"]) == 4


def test_clock_unknown_calendar_preserves_confirmed_logical_session_length(api, archives):
    evidence = LogicalEvidence(api)
    evidence.report(0)
    for position in range(1, 61):
        evidence.report(position, wall_elapsed=3601)
    item = evidence.latest()
    assert item["watched"] == item["history"]["unknown"] == 60
    assert not item["history"]["segments"]
    result = _accept(archives(), item)
    assert result["sessions"] == 1, "unknown calendar discarded a confirmed logical session"
    assert result["session_p50"] == result["session_p95"] == 60
    assert result["history"][0]["watched"] == 60
    assert result["history"][0]["covered"] == 60
    assert not result["days"] and result["active_days"] == 0
    assert result["counters"]["calendar_unknown_seconds"] == 60


def test_actual_unknown_calendar_motion_is_deduplicated_across_same_boot_physical_reload(api, archives):
    first = LogicalEvidence(api)
    replacement = LogicalEvidence(api)
    for evidence in (first, replacement):
        evidence.report(0)
        for position in range(1, 61):
            evidence.report(position, wall_elapsed=3601)
    original, replay = first.latest(), replacement.latest()
    assert original["id"] != replay["id"] and original["history"]["visit"] == replay["history"]["visit"]
    assert original["watched"] == replay["watched"] == 60
    assert not original["history"]["segments"] and not replay["history"]["segments"]
    result = _accept(archives(), original, replay)
    assert result["sessions"] == 1 and result["session_p50"] == 60
    assert result["history"][0]["visits"] == 1 and result["history"][0]["watched"] == 60
    assert result["counters"]["calendar_unknown_seconds"] == 60, "same visit duplicated unknown calendar time"
    assert not result["days"]


def test_clock_rollback_cannot_poison_following_valid_cumulative_receipts(api, archives):
    evidence = LogicalEvidence(api)
    evidence.report(0)
    evidence.report(1)
    evidence.report(2, wall_elapsed=-3600)
    evidence.report(3)
    evidence.report(4)
    item = evidence.latest()
    assert item["watched"] == 4
    result = _accept(archives(), item)
    assert result["sessions"] == 1 and result["session_p50"] == 4
    assert result["history"][0]["watched"] == 4
    counters = result["counters"]
    assert counters.get("known_calendar_seconds", 0) + counters.get("calendar_unknown_seconds", 0) == 4


def test_meaningful_source_requires_one_real_minute_visit_and_percentiles_use_sessions(api, archives):
    archive = archives()
    tiny = [_batch(api, index, [_row(START + index * 100, 10)], visit=index, session=index)
            for index in range(1, 7)]
    first = _accept(archive, *tiny)
    assert first["history"][0]["watched"] == 60
    assert first["counters"].get("meaningful_sources", 0) == 0
    assert first["counters"].get("substantial_local", 0) == 0
    substantial = _batch(api, 7, [_row(START + 1000, 60)], visit=7, session=7)
    result = _accept(archive, substantial)
    assert result["counters"]["meaningful_sources"] == 1
    assert result["counters"]["substantial_local"] == 60
    assert result["session_p50"] == 10 and result["session_p95"] == 60


def test_many_distinct_track_segments_are_bounded_and_unknown_is_preserved(api, archives):
    evidence = LogicalEvidence(api)
    evidence.report(0, audio_language="eng")
    for index in range(1, 701):
        evidence.report(index, audio_language="eng" if index % 2 else "rus")
    # Track transitions produce unknown language intervals, so use explicit
    # seek boundaries to force disjoint confirmed media intervals as well.
    for index in range(270):
        evidence.observer.boundary("seek")
        evidence.report(1000 + index * 2)
        evidence.report(1001 + index * 2)
    item = evidence.latest()
    assert len(item["history"]["segments"]) <= 256
    assert item["history"]["limited"] and item["history"]["unknown"] > 0
    result = _accept(archives(), item)
    assert result["counters"]["calendar_unknown_seconds"] == item["history"]["unknown"]
    assert result["counters"]["known_calendar_seconds"] + result["counters"]["calendar_unknown_seconds"] == item["watched"]


def test_history_transaction_rolls_back_every_delta_before_retry_and_survives_raw_rollup(api, archives, monkeypatch):
    archive = archives(max_rows=2, rollup_rows=2)
    entered, release = threading.Event(), threading.Event()
    original = api.archive.apply_history

    def fail_until_released(conn, item, previous):
        original(conn, item, previous)
        entered.set()
        if not release.is_set():
            raise sqlite3.OperationalError("controlled failure after logical history writes")

    monkeypatch.setattr(api.archive, "apply_history", fail_until_released)
    item = _batch(api)
    try:
        assert archive.record_playback(item) and not archive.drain(.1)
        assert entered.wait(2)
        before = _history(archive)
        assert before["sessions"] == 0 and not before["history"] and not before["counters"]
        assert not archive.snapshot()["playback"]
    finally:
        release.set()
    assert archive.drain(5)
    expected = _history(archive)
    assert expected["history"][0]["watched"] == 60
    for index in range(9):
        archive.handle(logging.LogRecord("history-fixture", logging.INFO, "", 0, f"event {index}", (), None))
    assert archive.drain(5) and archive.snapshot()["rolled_events"] > 0
    archive.close()
    reopened = archives(archive.path)
    assert _accept(reopened, item) == expected


def test_two_substantial_visits_are_rewatch_and_five_distinct_continuations_complete_once(api, archives):
    archive = archives()
    items = []
    for source in range(1, 6):
        items.append(_batch(api, source * 2, [_row(START + source * 1000, 50)],
                            content=source, visit=source * 2, session=source * 2))
        items.append(_batch(api, source * 2 + 1, [_row(START + source * 1000 + 100, 50, 50)],
                            content=source, visit=source * 2 + 1, session=source * 2 + 1, final=True))
    result = _accept(archive, *items, *reversed(items))
    assert result["counters"]["resumed_completed"] == 5
    assert result["counters"]["rewatched_sources"] == 5
    assert all(row["continued"] and row["completed"] and row["repeated"] and row["visits"] == 2
               for row in result["history"])
    assert result["sessions"] == 10 and result["session_p50"] == result["session_p95"] == 50


def test_unknown_duration_final_is_not_invented_completion_or_known_coverage_percent(api, archives):
    result = _accept(archives(), _batch(api, duration=0, final=True))
    row = result["history"][0]
    assert row["unknown_final"] and not row["completed"] and row["duration"] == 0
    assert result["counters"]["unknown_duration_finals"] == 1


def test_collections_removal_favorite_and_recap_are_explicit_idempotent_actions(api, archives):
    archive = archives()
    assert hasattr(archive, "record_history_action"), "history has no explicit action owner"
    collection = {"id": "c" * 32, "name": "Cinema", "members": [f"{index:064x}" for index in range(1, 7)]}
    assert archive.record_history_action("collection", collection, event_id="c" * 32)
    rows = [_batch(api, index, [_row(START + index * 200, 100)], content=index, visit=index,
                   duration=100, final=index <= 3, collection="c" * 32) for index in range(1, 6)]
    result = _accept(archive, *rows)
    saved = result["collections"][0]
    assert saved["size"] == 6 and saved["completed"] == 3 and saved["pending"] == 2
    assert result["counters"].get("recap_sources", 0) == 0
    assert not any(row["favorite"] for row in result["history"])
    for _ in range(3):
        assert _history(archive)["counters"].get("recap_sources", 0) == 0
    actions = [("favorite", {"id": f"{1:064x}", "value": True}, "a" * 32),
               ("remove_member", {"id": "c" * 32, "content": f"{4:064x}"}, "b" * 32),
               ("recap", {"month": "2026-06"}, "d" * 32)]
    for kind, data, identity in [*actions, *actions]:
        assert archive.record_history_action(kind, data, event_id=identity)
    assert archive.drain(5)
    result = _history(archive)
    assert result["counters"]["recap_sources"] == 5
    assert result["counters"]["collection_completed_max"] == 3
    assert result["collections"][0]["pending"] == 1 and result["collections"][0]["size"] == 5
    assert next(row for row in result["history"] if row["id"] == f"{1:064x}")["favorite"]
    assert archive.record_history_action("remove_collection", {"id": "c" * 32}, event_id="e" * 32)
    assert archive.drain(5)
    assert not _history(archive)["collections"]
    assert _history(archive)["history"] == result["history"]


def test_action_ack_is_after_commit_and_rollback_publishes_no_success(api, archives, monkeypatch, qtbot):
    archive = archives()
    assert hasattr(archive, "add_history_listener"), "no durable acknowledgement for history actions"
    receipts = []

    def committed(identity):
        with sqlite3.connect(archive.path) as conn:
            receipts.append((identity, conn.execute("SELECT count(*) FROM viewing_collections").fetchone()[0]))

    unsubscribe = archive.add_history_listener(committed)
    original = api.archive.apply_action
    entered, release = threading.Event(), threading.Event()

    def fail_before_commit(conn, item):
        original(conn, item)
        entered.set()
        if not release.is_set():
            raise sqlite3.OperationalError("controlled action rollback")

    monkeypatch.setattr(api.archive, "apply_action", fail_before_commit)
    try:
        assert archive.record_history_action("collection", {"id": "c" * 32, "name": "Cinema", "members": ["a" * 64]}, event_id="d" * 32)
        assert not archive.drain(.1) and entered.wait(2)
        assert not receipts and not _history(archive)["collections"]
    finally:
        release.set()
    assert archive.drain(5)
    qtbot.waitUntil(lambda: bool(receipts))
    assert receipts == [("d" * 32, 1)]
    unsubscribe()


@pytest.mark.parametrize("mutation", ["negative", "nan", "unordered", "too-many", "private-title",
                                     "bad-language", "bad-flag", "impossible-total", "impossible-media-total",
                                     "missing-calendar-total"])
def test_invalid_history_dto_cannot_change_persistent_evidence(api, archives, mutation):
    archive = archives()
    archive.handle(logging.LogRecord("history-fixture", logging.INFO, "", 0, "initialize empty archive", (), None))
    assert archive.drain(5)
    item = _batch(api)
    if mutation == "negative":
        item["history"]["segments"][0][0] = -1
    elif mutation == "nan":
        item["history"]["unknown"] = float("nan")
    elif mutation == "unordered":
        item["history"]["segments"] *= 2
    elif mutation == "too-many":
        item["history"]["segments"] *= 257
    elif mutation == "private-title":
        item["history"]["title"] = "https://example.invalid/path?private=secret"
    elif mutation == "bad-language":
        item["history"]["segments"][0][5] = "English"
    elif mutation == "bad-flag":
        item["history"]["segments"][0][7] = 1
    elif mutation == "impossible-total":
        item["watched"] = item["media"] = 1
    elif mutation == "impossible-media-total":
        item["media"] = 1
    else:
        item["watched"] += 1
    assert not archive.record_playback(item), f"admitted invalid {mutation} history"
    assert archive.drain(5)
    assert not _history(archive)["history"]
