"""Content history survives openings and never invents identity from old paths."""

from __future__ import annotations

import importlib
import importlib.util
import io
import logging
import sqlite3
import subprocess
import sys
import tarfile
import threading
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from tests.unit import test_playback_analytics as playback_contract
from tests.unit.test_local_progress import _loaded, _series
from tests.unit.test_local_progress import players as players
from tests.unit.test_playback_analytics import Evidence, payload
from tests.unit.test_playback_analytics import archives as archives

playback_api = playback_contract.api


@pytest.fixture
def api(request, tmp_path, monkeypatch, playback_api):
    revision = request.config.getoption("--player-baseline-revision")
    if not revision:
        return playback_api
    root = Path(__file__).resolve().parents[2]
    packed = subprocess.run(["git", "archive", revision, "src"], cwd=root,
                            check=True, capture_output=True).stdout
    baseline = tmp_path / "content-baseline"
    baseline.mkdir()
    with tarfile.open(fileobj=io.BytesIO(packed)) as archive:
        archive.extractall(baseline, filter="data")
    loaded = {}
    for short in ("core.achievements", "database.achievements", "services.statistics",
                  "watch.analytics", "ui.controllers.statistics_controller"):
        name = "mediadl." + short
        path = baseline / "src" / (name.replace(".", "/") + ".py")
        spec = importlib.util.spec_from_file_location(name, path)
        assert spec and spec.loader
        module = importlib.util.module_from_spec(spec)
        monkeypatch.setitem(sys.modules, name, module)
        parent = importlib.import_module(name.rsplit(".", 1)[0])
        monkeypatch.setattr(parent, name.rsplit(".", 1)[1], module, raising=False)
        spec.loader.exec_module(module)
        loaded[short] = module
    return SimpleNamespace(analytics=loaded["watch.analytics"], archive=loaded["services.statistics"],
                           controller=loaded["ui.controllers.statistics_controller"])


def _batch(api, number, intervals, *, content="a" * 64, duration=100, final=False,
           watched=None, media=None, sequence=1, limited=False, schema=2):
    item = payload(api, seconds=1)
    covered = sum(right - left for left, right in intervals)
    item.update(id=f"{number:032x}", sequence=sequence, schema=schema, duration=duration,
                intervals=intervals, coverage_limited=limited,
                media=covered if media is None else media,
                watched=covered if watched is None else watched,
                started=int((covered if media is None else media) > 0), completed=0)
    if schema == 2:
        item.update(content_id=content, final=final)
    else:
        item.pop("content_id", None)
        item.pop("final", None)
    return item


def _content(archive):
    snapshot = archive.snapshot()
    assert "content" in snapshot, "accepted openings have no durable content history"
    return snapshot["content"]


def _awards(archive):
    return {row["id"]: row for row in archive.snapshot()["achievements"]}


def test_real_observer_emits_bound_content_and_independent_final(api, request):
    evidence = Evidence(api)
    context = {} if request.config.getoption("--player-baseline-revision") else {"content_id": "a" * 64}
    evidence.report(40, context=context)
    evidence.report(41, context=context)
    evidence.report(100, ended=True, context=context)
    batch = evidence.latest()
    assert batch["schema"] == 2, "observer still emits physical-source-only schema1"
    assert batch["content_id"] == "a" * 64
    assert batch["final"] is True and batch["completed"] == 0
    # Final is an observed EOF near duration, not a seek or opening-completion inference.
    other = Evidence(api)
    other.report(0, context=context)
    other.report(1, context=context)
    other.report(10, ended=True, context=context)
    assert other.latest()["final"] is False


def test_schema1_remains_unknown_without_migrating_temporary_source_identity(api, archives):
    archive = archives()
    old = _batch(api, 1, [[0, 25]], schema=1)
    assert archive.record_playback(old) and archive.drain(5)
    result = _content(archive)
    assert result == {"sources": 0, "covered": 0, "repeated": 0, "completions": 0,
                      "returned": 0, "unknown_media": 25, "limited_sources": 0}
    archive.close()
    reopened = archives(archive.path)
    assert reopened.record_playback(old) and reopened.drain(5)
    assert _content(reopened) == result


def test_real_controller_exposes_content_cards_and_four_new_awards(api, archives, settings, qtbot):
    archive = archives()
    assert archive.record_playback(_batch(api, 1, [[0, 1]], schema=1)) and archive.drain(5)
    controller = api.controller.StatisticsController(settings, archive=archive, repository=object())
    try:
        view = controller._view({"downloads": 0, "bytes": 0, "duration": 0, "audio": 0,
                                 "days": [], "archive": archive.snapshot()})
        personal = next(row for row in view["groups"] if row.get("id") == 1)
        cards = {row["title"]: row for row in personal["cards"]}
        assert {"Уникальное покрытие", "Разных досмотров", "Повторно открыто",
                "Без точного учёта повторов", "Неполное покрытие"} <= cards.keys()
        assert len(view["achievements"]) == 54
        assert {"A01", "A04", "A06", "A07"} <= {row["id"] for row in view["achievements"]}
    finally:
        controller.shutdown()


def test_cross_opening_union_replay_reorder_reopen_and_rollup(api, archives):
    archive = archives(max_rows=2, rollup_rows=1)
    first = _batch(api, 1, [[0, 60]])
    second = _batch(api, 2, [[40, 95]], final=True)
    later = _batch(api, 2, [[40, 100]], final=True, sequence=2)
    for item in (first, later, second, later):
        assert archive.record_playback(item)
    for index in range(6):
        archive.handle(logging.LogRecord("content.fixture", logging.INFO, "", 0, str(index), (), None))
    assert archive.drain(5)
    expected = {"sources": 1, "covered": 100, "repeated": 20, "completions": 1,
                "returned": 1, "unknown_media": 0, "limited_sources": 0}
    assert _content(archive) == expected
    assert _awards(archive)["A05"]["earned"], "first unique source final remains locked across split openings"
    totals = archive.snapshot()["playback"]
    assert totals["started"] == 2 and totals["covered"] == 120 and totals["media"] == 120
    assert archive.snapshot()["rolled_events"] == 6
    archive.close()
    reopened = archives(archive.path)
    for item in (second, first, later):
        assert reopened.record_playback(item)
    assert reopened.drain(5) and _content(reopened) == expected
    with sqlite3.connect(archive.path) as connection:
        assert connection.execute("PRAGMA user_version").fetchone()[0] == 9
        tables = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        assert {"room_statistics_totals", "owner_statistics_lifetime"} <= tables
        assert connection.execute("PRAGMA integrity_check").fetchone()[0] == "ok"


def test_run_identity_cannot_mutate_content_source_backend_or_shrink_intervals(api, archives):
    archive = archives()
    first = _batch(api, 1, [[0, 30]])
    assert archive.record_playback(first) and archive.drain(5)
    original = archive.snapshot()
    for change in ({"content_id": "b" * 64}, {"source": "c" * 64}, {"backend": "browser"},
                   {"intervals": [[10, 40]]}):
        bad = {**first, "sequence": 2, **change}
        assert archive.record_playback(bad)
    assert archive.drain(5)
    assert _content(archive) == original["content"]
    assert archive.snapshot()["playback"] == original["playback"]
    with sqlite3.connect(archive.path) as connection:
        assert connection.execute("SELECT sequence FROM playback_runs").fetchone()[0] == 1


def test_union_requires_final_and_ninety_percent_and_counts_distinct_content(api, archives):
    archive = archives()
    assert archive.record_playback(_batch(api, 1, [[0, 89]], final=True))
    assert archive.record_playback(_batch(api, 2, [[0, 95]], content="b" * 64))
    assert archive.drain(5)
    assert _content(archive)["completions"] == 0
    assert archive.record_playback(_batch(api, 3, [[89, 95]], final=True))
    assert archive.record_playback(_batch(api, 4, [[95, 100]], content="b" * 64, final=True))
    assert archive.drain(5)
    result = _content(archive)
    assert result["sources"] == result["completions"] == result["returned"] == 2
    assert result["covered"] == 195 and result["repeated"] == 0


def test_ten_split_opening_finals_unlock_first_and_tenth_distinct_awards(api, archives):
    archive = archives()
    for number in range(10):
        identity = f"{number + 1:064x}"
        assert archive.record_playback(_batch(api, 100 + number * 2, [[0, 60]], content=identity))
        assert archive.record_playback(_batch(api, 101 + number * 2, [[60, 95]], content=identity, final=True))
    assert archive.drain(5)
    snapshot = archive.snapshot()
    assert snapshot["playback"].get("completed", 0) == 0
    assert snapshot["content"]["completions"] == 10
    rows = _awards(archive)
    assert rows["A05"]["earned"] and rows["A05"]["condition_version"] == 2
    assert rows["A05"]["evidence"]["counters"]["any_completed"] >= 1
    assert rows["A06"]["earned"] and not rows["A07"]["earned"]
    archive.close()
    reopened = archives(archive.path)
    assert _awards(reopened)["A05"] == rows["A05"]
    assert _awards(reopened)["A06"] == rows["A06"]


def test_earned_a05_v1_definition_and_evidence_survive_schema5_and_new_union(
        api, archives, tmp_path, monkeypatch):
    from mediadl.core import achievements as definitions
    from mediadl.database import achievements as ledger
    from tests.unit.test_achievement_lifecycle import _legacy_archive

    path = tmp_path / "earned-a05-v1.sqlite"
    _legacy_archive(path, totals={"completed": 1})
    current = definitions.DEFINITIONS
    legacy = replace(next(row for row in current if row.id == "A05"),
                     condition_version=1, goals=(("completed", 1),))
    with sqlite3.connect(path) as connection:
        ledger.create_schema(connection)
        with monkeypatch.context() as previous:
            previous.setattr(definitions, "DEFINITIONS", (legacy,))
            ledger.sync_achievements(connection, "playback", {"completed": 1}, event_id="accepted-v1-final")
        before = ledger.read_achievements(connection)[0]
        assert before["earned"] and before["condition_version"] == 1
        assert before["evidence"] == {"counters": {"completed": 1}, "event_id": "accepted-v1-final"}
        connection.execute("PRAGMA user_version=4")
    archive = archives(path, max_rows=2, rollup_rows=1)
    assert archive.record_playback(_batch(api, 1, [[0, 60]]))
    assert archive.record_playback(_batch(api, 2, [[60, 95]], final=True))
    for number in range(6):
        archive.handle(logging.LogRecord("fixture.a05", logging.INFO, "", 0, str(number), (), None))
    assert archive.drain(5)
    assert _awards(archive)["A05"] == before
    assert _content(archive)["completions"] == 1
    for level in ("INFO", "WARNING", "DEBUG"):
        public = {row["id"]: row for row in definitions.achievement_views(
            archive.snapshot()["achievements"], level)}["A05"]
        assert public["earned"] and public["condition_version"] == 1
        assert public["hint"] == before["definition"]["hint"]
    archive.close()
    reopened = archives(path)
    assert _awards(reopened)["A05"] == before
    with sqlite3.connect(path) as connection:
        assert connection.execute("PRAGMA user_version").fetchone()[0] == 9
        assert connection.execute("PRAGMA integrity_check").fetchone()[0] == "ok"


def test_observation_limit_never_converts_missing_union_into_false_repeated(api, archives):
    archive = archives()
    assert archive.record_playback(_batch(api, 1, [[0, 10]], media=100, limited=True))
    assert archive.record_playback(_batch(api, 2, [[0, 10]], media=10))
    assert archive.drain(5)
    result = _content(archive)
    assert result["limited_sources"] == 1 and result["repeated"] == 0
    assert result["covered"] <= 10 and result["unknown_media"] >= 100
    assert result["completions"] == 0


def test_durable_union_cap_is_bounded_and_conservatively_marks_new_media_unknown(api, archives):
    archive = archives()
    for group in range(9):
        intervals = [[2 * (group * 512 + index), 2 * (group * 512 + index) + 1]
                     for index in range(512)]
        assert archive.record_playback(_batch(api, group + 1, intervals, duration=10000))
    assert archive.drain(7)
    result = _content(archive)
    assert result["sources"] == result["limited_sources"] == 1
    assert result["covered"] <= 4096 and result["repeated"] == 0
    assert result["unknown_media"] >= 512 and result["completions"] == 0


def test_content_and_opening_ledger_roll_back_together_before_retry(api, archives, monkeypatch):
    archive = archives()
    first = _batch(api, 1, [[0, 60]])
    assert archive.record_playback(first) and archive.drain(5)
    before = archive.snapshot()
    entered = threading.Event()
    allow_retry = threading.Event()
    original = api.archive.ArchiveHandler._playback

    def fail_once(connection, item):
        original(connection, item)
        if item["id"] == f"{2:032x}" and not allow_retry.is_set():
            entered.set()
            raise sqlite3.OperationalError("controlled content transaction rollback")

    monkeypatch.setattr(api.archive.ArchiveHandler, "_playback", staticmethod(fail_once))
    try:
        assert archive.record_playback(_batch(api, 2, [[40, 100]], final=True))
        assert entered.wait(2) and not archive.drain(.05)
        assert _content(archive) == before["content"]
        assert archive.snapshot()["playback"] == before["playback"]
    finally:
        allow_retry.set()
    assert archive.drain(7)
    assert _content(archive)["covered"] == 100 and _content(archive)["completions"] == 1
    assert archive.snapshot()["playback"]["started"] == 2


def test_two_archive_owners_share_content_ledger_while_download_history_is_cleared(
        api, archives, database, tmp_path):
    from mediadl.database.history_repository import HistoryRepository

    first = archives(tmp_path / "shared-content.sqlite")
    second = archives(first.path)
    history = HistoryRepository(database)
    record = history.add({"source_url": "https://example.invalid/retained", "status": "completed"})
    barrier = threading.Barrier(3)
    errors = []

    def write(owner, item):
        try:
            barrier.wait(3)
            for _ in range(10):
                assert owner.record_playback(item)
        except BaseException as error:
            errors.append(error)

    jobs = [threading.Thread(target=write, args=(first, _batch(api, 1, [[0, 60]]))),
            threading.Thread(target=write, args=(second, _batch(api, 2, [[40, 100]], final=True)))]
    for job in jobs:
        job.start()
    try:
        barrier.wait(3)
        history.delete(record)
    finally:
        for job in jobs:
            job.join(5)
            assert not job.is_alive()
    assert not errors and history.count() == 0
    assert first.drain(7) and second.drain(7)
    assert _content(first) == _content(second) == {
        "sources": 1, "covered": 100, "repeated": 20, "completions": 1,
        "returned": 1, "unknown_media": 0, "limited_sources": 0,
    }
    assert first.snapshot()["playback"]["started"] == 2


def test_one_minute_award_requires_one_opening_and_unique_final_awards_do_not_recount(api, archives):
    archive = archives()
    for number in range(1, 61):
        assert archive.record_playback(_batch(api, number, [[0, 1]], content=""))
    assert archive.drain(5)
    awards = _awards(archive)
    assert {"A01", "A04", "A06", "A07"} <= awards.keys(), "four content awards are unavailable"
    assert not awards["A01"]["earned"] and awards["watch.minute"]["earned"]
    assert archive.record_playback(_batch(api, 61, [[0, 59]], content=""))
    assert archive.drain(5) and not _awards(archive)["A01"]["earned"]
    assert archive.record_playback(_batch(api, 61, [[0, 60]], content="", sequence=2))
    assert archive.drain(5) and _awards(archive)["A01"]["earned"]
    for number in range(1, 51):
        identity = f"{number:064x}"
        item = _batch(api, 100 + number, [[0, 95]], content=identity, final=True)
        assert archive.record_playback(item)
        assert archive.record_playback(item)
        if number in (9, 10, 49, 50):
            assert archive.drain(5)
            rows = _awards(archive)
            assert rows["A06"]["earned"] is (number >= 10)
            assert rows["A07"]["earned"] is (number >= 50)
    assert _content(archive)["completions"] == 50
    remaining = 360000 - archive.snapshot()["playback"]["watched"]
    assert archive.record_playback(_batch(api, 1000, [[0, remaining - 1]], content="", duration=360000))
    assert archive.drain(5) and not _awards(archive)["A04"]["earned"]
    assert archive.record_playback(_batch(api, 1000, [[0, remaining]], content="", duration=360000, sequence=2))
    assert archive.drain(5) and _awards(archive)["A04"]["earned"]
    assert len(_awards(archive)) == 48  # Playback scope; 6 download awards live in the main database.


def test_load_binding_ignores_future_playlist_and_requires_exact_player_epoch(
        players, api, tmp_path, qtbot):
    folder, files = _series(tmp_path)
    owner = players()
    observed = []

    class Observer:
        def observe(self, sample, **context):
            observed.append((sample, context))

        def boundary(self, reason):
            pass

        def flush(self):
            return True

    owner._playback_analytics = Observer()
    owner.addFolder(folder.as_uri())
    process = _loaded(qtbot, owner, files[0])
    first = api.analytics.content_identity("local", owner._bookmark.entry.file_id)
    owner._playlist.current_id = owner.playlist[1]["id"]
    process.report(1)
    assert observed[-1][1]["content_id"] == first
    accepted = process.analytics_sample
    for changed in ({"source": str(files[1])}, {"generation": accepted.generation + 1},
                    {"backend": "browser"}):
        process._sample = replace(accepted, **changed)
        owner._observe_playback()
        assert observed[-1][1]["content_id"] == "", "foreign epoch inherited the old content binding"
    process._sample = accepted
    owner._player = SimpleNamespace(analytics_sample=accepted)
    owner._observe_playback()
    assert observed[-1][1]["content_id"] == "", "another player instance inherited a matching source epoch"
    owner._player = process
    owner._observe_playback()
    assert observed[-1][1]["content_id"] == first
    owner.stop()
    before = len(observed)
    process.stateChanged.emit()
    assert len(observed) == before, "retired player delivery reached the live observer"


def test_reentrant_same_path_load_and_synchronous_reports_cannot_publish_outer_binding(
        players, api, tmp_path, qtbot, monkeypatch):
    folder, files = _series(tmp_path)
    owner = players()
    owner.addFolder(folder.as_uri())
    process = _loaded(qtbot, owner, files[0])
    original = process.load
    reports = []

    class Observer:
        def observe(self, sample, **context):
            reports.append(context["content_id"])

        def boundary(self, reason):
            pass

        def flush(self):
            return True

    owner._playback_analytics = Observer()
    nested = [False]

    def load(path, audio=""):
        original(path, audio)
        process.report(1)
        assert not reports, "a synchronous LOAD report ran before its content binding was accepted"
        if not nested[0]:
            nested[0] = True
            assert owner._load_analytics_media(path, content_id="b" * 64)

    monkeypatch.setattr(process, "load", load)
    assert not owner._load_analytics_media(str(files[0]), content_id="a" * 64)
    process.report(2)
    assert reports == ["b" * 64]


def test_original_normalized_url_survives_new_temporary_files_and_future_selection(
        players, api, tmp_path, qtbot):
    owner = players()
    reports = []

    class Observer:
        def observe(self, sample, **context):
            reports.append(context["content_id"])

        def boundary(self, reason):
            pass

        def flush(self):
            return True

    owner._playback_analytics = Observer()
    first = "https://youtu.be/SameVideo?t=20"
    second = "https://www.youtube.com/watch?v=SameVideo&feature=share"
    expected = api.analytics.content_identity("url", first)
    assert expected == api.analytics.content_identity("url", second)
    assert api.analytics.content_identity("url", "https://example.invalid/video?token=one") != api.analytics.content_identity(
        "url", "https://example.invalid/video?token=two")
    assert api.analytics.content_identity("local", "SameVideo") != expected
    one, two = tmp_path / "temporary-one.mp4", tmp_path / "temporary-two.mp4"
    one.write_bytes(b"one")
    two.write_bytes(b"two")
    owner.addLink(first)
    owner._copy.finish(str(one), "first")
    process = _loaded(qtbot, owner, one)
    process.report(1)
    assert reports[-1] == expected
    owner.addLink("https://example.invalid/future?private=secret")
    process.report(2)
    assert reports[-1] == expected
    owner.stop()
    owner.clearPlaylist()
    owner.addLink(second)
    owner._copy.finish(str(two), "second")
    process = _loaded(qtbot, owner, two)
    process.report(1)
    assert reports[-1] == expected
    assert len(expected) == 64 and "private" not in repr(reports)


def test_room_download_selection_cannot_rebind_previous_physical_load(api, settings, tmp_path, monkeypatch, qtbot):
    from mediadl.ui.controllers import playback_controller
    from tests.unit.test_local_progress import ReportedProcess
    from tests.unit.test_watch_controller_lifecycle import make_controller

    owner = make_controller(monkeypatch, settings)
    monkeypatch.setattr(playback_controller, "PlayerProcess", ReportedProcess)
    receipts = []

    class Observer:
        def observe(self, sample, **context):
            receipts.append(context["content_id"])

        def boundary(self, reason):
            pass

        def flush(self):
            return True

    owner._playback_analytics = Observer()
    try:
        assert owner._ensure_ready()
        first, second = "https://example.invalid/first", "https://example.invalid/second"
        one, two = tmp_path / "room-first.mp4", tmp_path / "room-second.mp4"
        one.write_bytes(b"one")
        two.write_bytes(b"two")
        owner._on_open_requested(first, "first")
        owner._copy.finish(str(one), "first")
        process = _loaded(qtbot, owner, one)
        process.report(1)
        expected = api.analytics.content_identity("url", first)
        assert receipts[-1] == expected
        owner._on_open_requested(second, "second")
        process.report(2)
        assert receipts[-1] == expected
        owner._copy.finish(str(two), "second")
        process = _loaded(qtbot, owner, two)
        process.report(1)
        assert receipts[-1] == api.analytics.content_identity("url", second)
    finally:
        owner.shutdown()
        qtbot.waitUntil(lambda: owner.drained, timeout=5000)


@pytest.mark.parametrize("change", [{"content_id": "private-token"}, {"content_id": "g" * 64},
                                   {"final": 1}, {"final": "true"}])
def test_invalid_schema2_identity_or_final_is_not_admitted(api, archives, change):
    archive = archives()
    assert archive.record_playback(_batch(api, 100, [], schema=1)) and archive.drain(5)
    assert not archive.record_playback({**_batch(api, 1, [[0, 1]]), **change})
    assert archive.drain(5)
    assert _content(archive)["sources"] == 0
