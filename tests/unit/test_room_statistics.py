"""Independent own-room evidence, durable awards and consent migration contract.

MDA_TEST_ROOM_STATISTICS_REVISION loads immutable baseline owners for absence
evidence. SQLite, the archive thread and achievement transactions stay real.
"""

from __future__ import annotations

import copy
import importlib
import importlib.util
import json
import logging
import os
import re
import sqlite3
import subprocess
import sys
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[2]
ROOM_AWARDS = {f"A{number}" for number in (*range(17, 24), *range(25, 29))}


@pytest.fixture
def room_api(tmp_path, monkeypatch):
    revision = os.environ.get("MDA_TEST_ROOM_STATISTICS_REVISION", "")
    assert not revision or re.fullmatch(r"[0-9a-f]{7,40}", revision)
    loaded = {}
    for short in ("core.room_statistics", "database.room_statistics", "core.achievements",
                  "services.statistics", "config.settings", "ui.controllers.statistics_controller",
                  "ui.controllers.watch_controller"):
        name = "mediadl." + short
        if revision:
            source = subprocess.run(["git", "show", f"{revision}:src/{name.replace('.', '/')}.py"],
                                    cwd=ROOT, capture_output=True, check=False)
            if source.returncode:
                loaded[short] = None
                continue
            target = tmp_path / (short.replace(".", "_") + ".py")
            target.write_bytes(source.stdout)
            baseline_name = "mediadl._room_baseline_" + short.replace(".", "_")
            spec = importlib.util.spec_from_file_location(baseline_name, target)
            assert spec and spec.loader
            module = importlib.util.module_from_spec(spec)
            monkeypatch.setitem(sys.modules, baseline_name, module)
            spec.loader.exec_module(module)
        else:
            module = importlib.import_module(name)
            assert Path(module.__file__).resolve() == ROOT / "src" / (name.replace(".", "/") + ".py")
        loaded[short] = module
    return SimpleNamespace(core=loaded["core.room_statistics"], database=loaded["database.room_statistics"],
                           awards=loaded["core.achievements"], archive=loaded["services.statistics"],
                           settings=loaded["config.settings"], dashboard=loaded["ui.controllers.statistics_controller"],
                           root_owner=loaded["ui.controllers.watch_controller"])


@pytest.fixture
def room_archives(room_api, tmp_path, monkeypatch):
    monkeypatch.setattr(logging.getLogger(), "level", logging.INFO)
    owners = []

    def create(path=None, **kwargs):
        owner = room_api.archive.ArchiveHandler(path or tmp_path / f"rooms-{len(owners)}.sqlite",
                                               interval_seconds=.01, track_activity=False, **kwargs)
        owners.append(owner)
        return owner

    yield create
    for owner in reversed(owners):
        owner.close()
        assert owner.drained, "own-room archive writer survived cleanup"


def room_summary(*, scope="room-one", sequence=1, epoch="e" * 32, **changes):
    value = {"schema": 1, "state": "available", "server_id": "a" * 32,
             "scope_id": scope, "epoch": epoch, "sequence": sequence,
             "consent": True, "consent_confirmed": True,
             "active_ms": 0, "together_ms": 0, "shared_sessions": 0, "group_finals": 0,
             "hosted_shared_ms": 0, "queue_accepted": 0, "queue_played": 0,
             "queue_substantial": 0, "queue_terminal": 0, "publications_substantial": 0,
             "sync_observed_ms": 0, "sync_in_budget_ms": 0, "rebuffer_ms": 0, "wait_person_ms": 0,
             "viewer_ms": 0, "room_shared_ms": 0, "queue_pending": 0, "contributors": 0,
             "pseudonym_groups_total": 0, "population_ms": {}, "own_population_ms": {},
             "role_ms": {}, "commands": {}, "pause_reasons": {}, "events": {},
             "pseudonym_groups": [], "contributor_play_ms": [],
             "coverage": {"clock_unknown_ms": 0, "reports": 0, "coverage_resolution_ms": 10,
                          "admission_gap_revisions": 0},
             "queue_wait_ms": {"count": 0, "min": None, "max": None, "p50": None, "p95": None}}
    value.update(copy.deepcopy(changes))
    return value


def accept_room(archive, *values):
    assert hasattr(archive, "record_room_summary"), "baseline has no durable own-room ingestion"
    for value in values:
        assert archive.record_room_summary(value), "archive refused a valid consent-confirmed room summary"
    assert archive.drain(5), "a bounded room summary blocked the existing archive writer"
    result = archive.snapshot()
    assert not result["error"]
    assert "confirmed_rooms" in result, "dashboard has no durable confirmed-room snapshot"
    return result["confirmed_rooms"]


def award(archive, identity):
    rows = {row["id"]: row for row in archive.snapshot()["achievements"]}
    assert identity in rows, f"full catalog condition {identity} has no durable definition"
    return rows[identity]


def test_new_room_validator_exists_below_storage_and_gui(room_api):
    assert room_api.core is not None, "baseline has no bounded shared room-summary validator"
    value = room_summary(active_ms=1000, together_ms=500, private_name="Secret movie",
                         media_url="https://private.invalid/secret", password="never-retain")
    cleaned = room_api.core.clean_room_summary(value)
    assert "state" not in cleaned and "consent" not in cleaned and "password" not in cleaned
    assert "Secret movie" not in repr(cleaned) and "private.invalid" not in repr(cleaned)
    value["coverage"]["reports"] = 999
    assert cleaned["coverage"]["reports"] == 0
    assert room_api.core.valid_room_summary(room_summary())


def test_root_owner_connects_room_motion_to_exact_physical_load_and_durable_summary(room_api, qtbot):
    from mediadl.services.cookies import CookieService

    settings = room_api.settings.AppSettings()
    owner = room_api.root_owner.WatchController(settings, CookieService(settings), SimpleNamespace())
    try:
        assert hasattr(owner, "_room_motion"), "baseline never feeds physical playback into room evidence"
        assert hasattr(owner, "_room_motion_load"), "baseline has no exact physical LOAD proof for room reports"
        assert hasattr(owner, "_on_room_analytics"), "baseline never ingests confirmed summaries into the archive"
    finally:
        owner.shutdown()
        qtbot.waitUntil(lambda: owner.drained, timeout=5000)


def test_dashboard_projects_confirmed_own_evidence_instead_of_room_wide_time(room_api, qtbot):
    owner = room_api.dashboard.StatisticsController(room_api.settings.AppSettings(),
                                                  archive=SimpleNamespace(), repository=SimpleNamespace())
    try:
        view = owner._view({"downloads": 0, "bytes": 0, "duration": 0, "audio": 0, "days": [],
                            "archive": {"confirmed_rooms": {"scopes": 1, "counters": {"together_ms": 60_000}}}})
        cards = {row["title"]: row for group in view["groups"] if group["id"] == 2 for row in group["cards"]}
        assert "Подтверждено вместе" in cards, "baseline has no confirmed own-room dashboard cards"
        assert cards["Подтверждено вместе"]["value"] != "—"
    finally:
        owner.shutdown()
        qtbot.waitUntil(lambda: owner._jobs.idle, timeout=5000)


@pytest.mark.parametrize("field,value", [
    ("schema", True), ("sequence", True), ("sequence", -1), ("sequence", 2**63),
    ("server_id", "private-server"), ("epoch", "e" * 31), ("scope_id", "bad\nroom"),
    ("active_ms", True), ("active_ms", -1), ("active_ms", 2**63),
    ("together_ms", 1), ("sync_observed_ms", 1), ("sync_in_budget_ms", 1),
    ("role_ms", {"host": True}), ("own_population_ms", {"3": -1}),
    ("commands", {str(index): 1 for index in range(129)}),
    ("pseudonym_groups", ["b" * 32, "b" * 32]),
    ("contributor_play_ms", [True]), ("queue_wait_ms", {"count": True}),
    ("queue_wait_ms", {"count": 1, "p95": float("nan")}),
    ("queue_wait_ms", {"count": 1, "p95": float("inf")}),
])
def test_untrusted_invalid_room_evidence_is_refused_before_storage(room_api, field, value):
    assert room_api.core is not None
    assert not room_api.core.valid_room_summary(room_summary(**{field: value}))


@pytest.mark.parametrize("changes", [
    {"queue_accepted": 1, "queue_played": 2},
    {"queue_accepted": 1, "queue_substantial": 1},
    {"queue_accepted": 1, "queue_played": 1, "publications_substantial": 1},
    {"queue_accepted": 1, "queue_pending": 1, "queue_terminal": 1},
    {"queue_wait_ms": {"count": 1}}, {"shared_sessions": 2},
    {"pseudonym_groups": ["b" * 32], "pseudonym_groups_total": 0},
    {"contributor_play_ms": [1000], "contributors": 0},
    {"active_ms": 1000, "own_population_ms": {"2": 1000, "3": 1000}},
    {"queue_accepted": 1, "queue_wait_ms": {"count": 1, "min": 10, "p50": 5, "p95": 20, "max": 30}},
])
def test_contradictory_queue_population_and_percentiles_cannot_forge_room_awards(room_api, changes):
    assert room_api.core is not None
    assert not room_api.core.valid_room_summary(room_summary(**changes))


@pytest.mark.parametrize("value", [None, False, 1, "true", "1", "false", [], {}])
def test_scoped_analytics_requires_literal_true_independently_of_diagnostics(room_api, value):
    fields = room_api.settings.ServerEntry.model_fields
    assert "analytics_consent" in fields, "baseline has no independent scoped analytics opt-in"
    server = room_api.settings.ServerEntry(diagnostics_consent=True, analytics_consent=value)
    assert server.analytics_consent is False
    assert room_api.settings.ServerEntry().analytics_consent is False
    assert room_api.settings.ServerEntry(analytics_consent=True).analytics_consent is True


@pytest.mark.parametrize("version", [1, 10, 16])
def test_upgrade_never_invents_analytics_consent(room_api, tmp_path, version):
    target = tmp_path / "settings.json"
    target.write_text(json.dumps({"version": version, "watch": {"current_server": "one", "servers": [{
        "id": "one", "url": "wss://offline.invalid/ws", "diagnostics_consent": True,
        "analytics_consent": True, "analytics_pseudonym": "Old name", "analytics_destination": "d" * 64,
    }]}}), encoding="utf-8")
    settings = room_api.settings.AppSettings.load(target)
    server = settings.watch.servers[0]
    assert hasattr(server, "analytics_consent"), "baseline has no scoped consent migration"
    assert settings.version >= 17
    assert server.analytics_consent is False and server.analytics_pseudonym == ""
    assert server.analytics_destination == "" and server.diagnostics_consent is True
    saved = json.loads(target.read_text(encoding="utf-8"))
    assert saved["watch"]["servers"][0]["analytics_consent"] is False


@pytest.mark.parametrize("level,consent,confirmed,expected", [
    (logging.DEBUG, True, True, True), (logging.INFO, True, True, True),
    (logging.WARNING, True, True, False), (logging.ERROR, True, True, False),
    (logging.INFO, False, True, False), (logging.INFO, True, False, False),
    (logging.INFO, 1, True, False), (logging.INFO, True, 1, False),
])
def test_archive_gate_requires_both_consent_flags_and_info_level(
    room_archives, monkeypatch, level, consent, confirmed, expected,
):
    archive = room_archives()
    assert hasattr(archive, "record_room_summary"), "baseline has no consent-confirmed durable room ingestion"
    monkeypatch.setattr(logging.getLogger(), "level", level)
    assert archive.record_room_summary(room_summary(consent=consent, consent_confirmed=confirmed)) is expected
    assert archive.drain(5)
    assert archive.snapshot().get("confirmed_rooms", {}).get("scopes", 0) == int(expected)


def test_cumulative_epoch_reorder_reopen_and_rollup_keep_only_own_time(room_archives):
    archive = room_archives(max_rows=2, rollup_rows=2)
    first = room_summary(active_ms=1000, together_ms=500, role_ms={"member": 1000},
                         own_population_ms={"2": 500}, population_ms={"10": 9000},
                         viewer_ms=9000, room_shared_ms=8000, queue_pending=20, queue_accepted=30,
                         queue_wait_ms={"count": 20, "min": 1, "max": 99, "p50": 30, "p95": 90})
    latest = room_summary(sequence=3, active_ms=3000, together_ms=1500,
                          role_ms={"member": 3000}, own_population_ms={"2": 1500},
                          viewer_ms=999_000, room_shared_ms=888_000, queue_pending=2, queue_accepted=30,
                          queue_wait_ms={"count": 30, "min": 1, "max": 200, "p50": 40, "p95": 120})
    result = accept_room(archive, first, latest, first, latest,
                         room_summary(sequence=2, active_ms=2000, together_ms=1000),
                         room_summary(epoch="f" * 32, active_ms=1000, together_ms=500),
                         room_summary(epoch="f" * 32, sequence=2, active_ms=4000, together_ms=2000),
                         room_summary(scope="room-two", active_ms=500, together_ms=200))
    assert result["counters"]["active_ms"] == 4500
    assert result["counters"]["together_ms"] == 2200 and result["scopes"] == 2
    assert result["counters"]["role_ms:member"] == 3000
    assert result["counters"].get("population_ge_10_max_ms", 0) == 0
    assert all(key not in result["counters"] for key in ("viewer_ms", "room_shared_ms", "queue_pending", "p95"))
    assert result["unknown_is_zero"] is False
    for index in range(11):
        archive.handle(logging.LogRecord("room-statistics-fixture", logging.INFO, "", 0, f"event {index}", (), None))
    assert archive.drain(5) and archive.snapshot()["rolled_events"] > 0
    archive.close()
    reopened = room_archives(archive.path, max_rows=2, rollup_rows=2)
    assert accept_room(reopened, first, latest) == result
    with sqlite3.connect(reopened.path) as conn:
        assert conn.execute("PRAGMA user_version").fetchone()[0] >= 8
        stored = json.loads(conn.execute("SELECT data FROM room_summary_receipts WHERE epoch=?", ("e" * 32,)).fetchone()[0])
        assert stored["queue_wait_ms"]["p95"] == 120 and stored["queue_pending"] == 2


def test_room_awards_have_all_eleven_exact_catalog_definitions(room_api):
    definitions = {item.id: item for item in room_api.awards.DEFINITIONS}
    assert definitions.keys() >= ROOM_AWARDS, "baseline has no confirmed room catalog awards"
    assert not ({"A24", "A29", "A30"} & definitions.keys()), "unproved cross-room conditions were promised"
    assert all(definitions[key].required == "INFO" for key in ROOM_AWARDS)


@pytest.mark.parametrize("identity,metric,threshold", [
    ("A17", "together_ms", 600_000), ("A18", "together_ms", 3_600_000),
    ("A19", "together_ms", 36_000_000), ("A23", "group_finals", 1),
    ("A25", "hosted_shared_ms", 1_200_000), ("A27", "queue_substantial", 1),
    ("A28", "queue_substantial", 10),
])
def test_exact_room_award_thresholds_are_durable(room_archives, identity, metric, threshold):
    archive = room_archives()
    unrelated = room_summary(viewer_ms=99_000_000, room_shared_ms=99_000_000,
                              queue_accepted=100, queue_played=100,
                              queue_terminal=100, shared_sessions=1)
    unrelated[metric] = threshold - 1
    unrelated["active_ms"] = max(unrelated["together_ms"], unrelated["hosted_shared_ms"])
    accept_room(archive, unrelated)
    assert not award(archive, identity)["earned"]
    enough = copy.deepcopy(unrelated)
    enough.update(sequence=2, **{metric: threshold})
    enough["active_ms"] = max(enough["together_ms"], enough["hosted_shared_ms"])
    accept_room(archive, enough, enough)
    record = copy.deepcopy(award(archive, identity))
    assert record["earned"] and not record["inferred"] and record["earned_at"]
    archive.close()
    reopened = room_archives(archive.path)
    accept_room(reopened, unrelated, enough)
    assert award(reopened, identity) == record
    assert sum(row["id"] == identity for row in reopened.pending_notifications()) == 1


@pytest.mark.parametrize("identity,size,threshold", [("A20", 3, 600_000), ("A21", 5, 600_000), ("A22", 10, 300_000)])
def test_population_awards_require_own_simultaneous_play_in_one_session(room_archives, identity, size, threshold):
    archive = room_archives()
    short = room_summary(active_ms=threshold - 1, together_ms=threshold - 1,
                         population_ms={str(size): threshold * 100}, own_population_ms={str(size): threshold - 1})
    accept_room(archive, short, room_summary(scope="another-session", active_ms=threshold - 1,
                                             together_ms=threshold - 1, own_population_ms={str(size): threshold - 1}))
    assert not award(archive, identity)["earned"], "short separate sessions were combined into one population interval"
    enough = copy.deepcopy(short)
    enough.update(sequence=2, active_ms=threshold, together_ms=threshold)
    enough["own_population_ms"][str(size)] = threshold
    accept_room(archive, enough)
    assert award(archive, identity)["earned"]


def test_a26_requires_five_distinct_own_twenty_minute_hosted_sessions(room_archives):
    archive = room_archives()
    for index in range(4):
        value = room_summary(scope=f"hosted-{index}", active_ms=1_200_000, together_ms=1_200_000,
                             hosted_shared_ms=1_200_000)
        accept_room(archive, value, value)
    short = room_summary(scope="hosted-4", active_ms=1_200_000, together_ms=1_200_000,
                         hosted_shared_ms=1_199_999, shared_sessions=1)
    accept_room(archive, short)
    assert not award(archive, "A26")["earned"]
    accept_room(archive, {**short, "sequence": 2, "hosted_shared_ms": 1_200_000})
    assert award(archive, "A26")["earned"]
    assert archive.snapshot()["confirmed_rooms"]["counters"]["hosted_sessions"] == 5


def test_rejected_overflow_and_valid_successor_never_kill_archive_writer(room_archives):
    archive = room_archives()
    huge = room_summary(scope="overflow-derived", active_ms=2**63 - 1,
                        own_population_ms={str(number): 2**62 for number in range(3, 11)})
    assert hasattr(archive, "record_room_summary")
    archive.record_room_summary(huge)
    accept_room(archive, room_summary(scope="healthy", active_ms=1000, together_ms=500))
    assert archive._thread.is_alive(), "malicious bounded numbers killed the shared writer"
    counters = archive.snapshot()["confirmed_rooms"]["counters"]
    assert counters["active_ms"] == 1000, "a contradictory overflow payload changed durable totals"


def test_total_overflow_is_rejected_atomically_without_loss_of_next_room(room_archives):
    archive = room_archives()
    accept_room(archive, room_summary(scope="large", active_ms=2**63 - 2))
    result = accept_room(archive, room_summary(scope="overflow", active_ms=10, group_finals=1),
                         room_summary(scope="healthy", active_ms=1))
    assert result["counters"]["active_ms"] == 2**63 - 1
    assert result["scopes"] == 2
    assert not award(archive, "A23")["earned"], "overflow rejection partially committed an award"


def test_summary_receipt_award_and_notice_roll_back_in_one_transaction(room_api, room_archives, monkeypatch):
    archive = room_archives()
    accept_room(archive, room_summary())
    failed, release = threading.Event(), threading.Event()
    original = room_api.archive.sync_achievements

    def fail_award(conn, scope, counters, **kwargs):
        if counters.get("confirmed_together_ms", 0) >= 600_000 and not release.is_set():
            failed.set()
            raise sqlite3.OperationalError("independent transaction interruption")
        return original(conn, scope, counters, **kwargs)

    monkeypatch.setattr(room_api.archive, "sync_achievements", fail_award)
    try:
        assert archive.record_room_summary(room_summary(sequence=2, active_ms=600_000, together_ms=600_000))
        archive._wake.set()
        assert failed.wait(3)
        with sqlite3.connect(archive.path) as conn:
            assert conn.execute("SELECT sequence FROM room_summary_receipts").fetchone()[0] == 1
            assert conn.execute("SELECT count(*) FROM statistics_achievement_notifications WHERE id='A17'").fetchone()[0] == 0
            assert conn.execute("SELECT earned FROM statistics_achievements WHERE id='A17'").fetchone()[0] == 0
    finally:
        release.set()
        archive._wake.set()
    assert archive.drain(5) and award(archive, "A17")["earned"]
    assert sum(row["id"] == "A17" for row in archive.pending_notifications()) == 1
