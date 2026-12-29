"""Independent cumulative SSH owner ledger and common writer contract."""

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
from pathlib import Path
from types import SimpleNamespace

import pytest

from tests.unit.test_owner_statistics import measurement, owner_history

ROOT = Path(__file__).resolve().parents[2]
OWNER_AWARDS = {"A65", "A66", "A67", "A68", "A69", "A71", "A72"}


@pytest.fixture
def ledger_api(tmp_path, monkeypatch):
    revision = os.environ.get("MDA_TEST_OWNER_STATISTICS_REVISION", "")
    assert not revision or re.fullmatch(r"[0-9a-f]{7,40}", revision)
    loaded = {}
    for short in ("core.owner_statistics", "database.owner_statistics", "services.statistics"):
        name = "mediadl." + short
        if revision:
            source = subprocess.run(["git", "show", f"{revision}:src/{name.replace('.', '/')}.py"],
                                    cwd=ROOT, capture_output=True, check=False)
            if source.returncode:
                loaded[short] = None
                continue
            target = tmp_path / (short.replace(".", "_") + ".py")
            target.write_bytes(source.stdout)
            temporary_name = "mediadl._owner_storage_baseline_" + short.replace(".", "_")
            spec = importlib.util.spec_from_file_location(temporary_name, target)
            assert spec and spec.loader
            module = importlib.util.module_from_spec(spec)
            monkeypatch.setitem(sys.modules, temporary_name, module)
            spec.loader.exec_module(module)
        else:
            module = importlib.import_module(name)
            assert Path(module.__file__).resolve() == ROOT / "src" / (name.replace(".", "/") + ".py")
        loaded[short] = module
    return SimpleNamespace(core=loaded["core.owner_statistics"], db=loaded["database.owner_statistics"],
                           archive=loaded["services.statistics"])


@pytest.fixture
def owner_archives(ledger_api, tmp_path, monkeypatch):
    monkeypatch.setattr(logging.getLogger(), "level", logging.INFO)
    owners = []

    def create(path=None, **kwargs):
        instance = ledger_api.archive.ArchiveHandler(path or tmp_path / f"owner-{len(owners)}.sqlite",
            interval_seconds=.01, track_activity=False, **kwargs)
        owners.append(instance)
        return instance

    yield create
    for instance in reversed(owners):
        instance.close()
        assert instance.drained and not instance._thread.is_alive(), "owner writer survived cleanup"


def owner_snapshot(*, sequence=7, epoch="b" * 32, server="a" * 32,
                   viewer_ms=0, shared_ms=0, rooms=0, rows=None, **changes):
    history = owner_history(sequence=sequence, epoch=epoch, server_id=server,
                            viewer_ms=viewer_ms, shared_ms=shared_ms, rooms_with_shared_play=rooms,
                            period_viewer_ms=viewer_ms, period_shared_ms=shared_ms,
                            daily_dimensions=rows if rows is not None else [], daily=[], metrics=[])
    value = {"schema": 1, "owner_identity": "d" * 32, "captured_utc": "2026-10-29T12:00:01+00:00",
             "active_state": "active", "load_state": "loaded", "sub_state": "running", "pid": 12,
             "debug_enabled": True, "process_rss_bytes": 1024, "disk_free_bytes": 0, "analytics": history}
    value.update(copy.deepcopy(changes))
    return value


def daily(*, day="2026-10-29", metric="uploads_committed", count=1, value=None, **changes):
    return measurement(day=day, metric=metric, label="", count=count,
                       value=count if value is None else value, minimum=1, maximum=1,
                       p50_upper_ms=None, p95_upper_ms=None, **changes) | {"histogram": None}


def dimension(**changes):
    row = daily(**changes)
    row.pop("histogram")
    return row


def accept(archive, *snapshots):
    assert hasattr(archive, "record_owner_snapshot"), "baseline root archive never ingests SSH snapshots"
    for value in snapshots:
        assert archive.record_owner_snapshot(value), "valid locally authenticated DTO was not admitted"
    assert archive.drain(5), "common archive writer failed to drain"
    result = archive.snapshot()
    assert not result["error"]
    assert "owner_statistics" in result
    return result["owner_statistics"]


def awards(archive):
    return {row["id"]: row for row in archive.snapshot()["achievements"] if row["id"] in OWNER_AWARDS}


@pytest.mark.parametrize("field,value", [
    ("schema", True), ("owner_identity", "private-host.invalid"), ("owner_identity", "a" * 31),
    ("captured_utc", "2026-10-29T12:00:00+03:00"), ("captured_utc", "invalid-private-stamp"),
])
def test_durable_owner_envelope_requires_local_provenance(ledger_api, field, value):
    assert ledger_api.core is not None, "baseline has no root owner admission validator"
    with pytest.raises(ValueError):
        ledger_api.core.clean_owner_snapshot(owner_snapshot(**{field: value}))


@pytest.mark.parametrize("field,value", [
    ("server_id", ""), ("epoch", ""), ("sequence", None), ("sequence", True),
    ("viewer_ms", None), ("shared_ms", None), ("rooms_with_shared_play", None),
    ("captured_utc", None), ("first_observed_utc", None), ("period_start_day", None),
    ("period_end_day", None), ("coverage", {"invalid_fields": True}),
])
def test_legacy_presentation_does_not_become_durable_owner_evidence(ledger_api, field, value):
    assert ledger_api.core is not None
    raw = owner_snapshot()
    raw["analytics"][field] = value
    with pytest.raises(ValueError):
        ledger_api.core.clean_owner_snapshot(raw)


def test_owner_admission_freezes_and_scrubs_private_text(ledger_api):
    assert ledger_api.core is not None
    raw = owner_snapshot(host="private-owner.invalid", rows=[{"secret": "movie-title"}],
                         url="https://private.invalid/secret", password="password-never-store")
    raw["analytics"]["host"] = "private-owner.invalid"
    clean = ledger_api.core.clean_owner_snapshot(raw)
    assert "private" not in json.dumps(clean) and "movie-title" not in repr(clean)
    assert "password-never-store" not in repr(clean) and "rows" not in clean
    raw["analytics"]["coverage"]["motion"] = "changed"
    assert clean["analytics"]["coverage"]["motion"] == "consented_intervals_only"
    assert ledger_api.core.clean_owner_snapshot(clean) == clean


def test_replay_rolling_reads_positive_extensions_and_late_callbacks(owner_archives):
    archive = owner_archives()
    first = owner_snapshot(sequence=10, viewer_ms=1000, rows=[dimension(count=4)])
    once = accept(archive, first)
    repeated = accept(archive, first, first)
    assert repeated == once, "same rolling read was added more than once"
    next_read = owner_snapshot(sequence=11, viewer_ms=2000, rows=[dimension(count=6)])
    result = accept(archive, next_read, first)
    server = result["servers"][0]
    assert result["counters"]["viewer_ms"] == 2000
    assert server["snapshot"]["analytics"]["sequence"] == 11
    assert server["metrics"][0]["value"] == server["metrics"][0]["count"] == 6
    assert result["counters"]["uploads_committed"] == 6
    assert "daily" not in server["snapshot"]["analytics"]
    assert "daily_dimensions" not in server["snapshot"]["analytics"]


@pytest.mark.parametrize("change", ["same_sequence", "decrease"])
def test_same_epoch_inconsistent_lifetime_is_rejected_as_one_observation(owner_archives, change):
    archive = owner_archives()
    before = accept(archive, owner_snapshot(sequence=10, viewer_ms=1000, rows=[dimension(count=3)]))
    bad = owner_snapshot(sequence=10 if change == "same_sequence" else 11,
                         viewer_ms=1100 if change == "same_sequence" else 999, rows=[dimension(count=99)])
    assert accept(archive, bad) == before


def test_restore_preserves_observed_totals_and_discards_known_old_epoch(owner_archives):
    archive = owner_archives()
    accept(archive, owner_snapshot(sequence=20, viewer_ms=10000, rows=[dimension(count=5)]))
    restored = owner_snapshot(sequence=1, epoch="c" * 32, viewer_ms=100, rows=[dimension(count=2)])
    state = accept(archive, restored)
    assert state["counters"]["viewer_ms"] == 10000 and state["counters"]["uploads_committed"] == 5
    assert state["servers"][0]["coverage"]["restore_gaps"] == 1
    assert accept(archive, owner_snapshot(sequence=100, viewer_ms=99999, rows=[dimension(count=99)])) == state
    state = accept(archive, owner_snapshot(sequence=2, epoch="c" * 32, viewer_ms=20000,
                                          rows=[dimension(count=7)]))
    assert state["counters"]["viewer_ms"] == 20000 and state["counters"]["uploads_committed"] == 7


def test_separate_servers_sum_dashboard_but_single_server_watch_awards_use_max(owner_archives):
    archive = owner_archives()
    result = accept(archive, owner_snapshot(server="a" * 32, viewer_ms=1_800_000, shared_ms=300_000,
                                           rows=[dimension(count=5)]),
                    owner_snapshot(server="f" * 32, viewer_ms=1_800_000, shared_ms=300_000,
                                   rows=[dimension(count=5)]))
    assert result["counters"]["viewer_ms"] == 3_600_000
    assert result["counters"]["uploads_committed"] == 10 and len(result["servers"]) == 2
    earned = awards(archive)
    assert not earned["A66"]["earned"] and not earned["A67"]["earned"]
    assert earned["A71"]["earned"] and earned["A72"]["earned"]


def probe(**changes):
    return {"schema": 1, "id": "1" * 32, "server_id": "a" * 32, "external": True,
            "captured_utc": "2026-10-29T12:00:00+00:00", "outcome": "success", "elapsed_ms": 4,
            "local_ready": True, **changes}


@pytest.mark.parametrize("changes", [{"external": False}, {"local_ready": False},
                                     {"outcome": "failed"}, {"server_id": "f" * 32}])
def test_readiness_award_needs_matching_external_success(owner_archives, changes):
    archive = owner_archives()
    accept(archive, owner_snapshot(external_probe=probe(**changes)))
    assert not awards(archive)["A65"]["earned"]


def test_fresh_probe_on_same_sequence_updates_gauges_and_award_without_readding_days(owner_archives):
    archive = owner_archives()
    raw = owner_snapshot(rows=[dimension(count=3)])
    accept(archive, raw)
    assert not awards(archive)["A65"]["earned"]
    raw.update(captured_utc="2026-10-29T12:00:02+00:00", process_rss_bytes=4096, external_probe=probe())
    # Same server sequence is an identical history read, while outer probe/gauges are fresh.
    raw["analytics"]["daily_dimensions"] = [dimension(count=500)]
    state = accept(archive, raw)
    assert state["counters"]["uploads_committed"] == 3
    assert state["servers"][0]["snapshot"]["process_rss_bytes"] == 4096
    assert awards(archive)["A65"]["earned"]
    assert state["servers"][0]["snapshot"]["external_probe"]["continuous_availability"] is None
    stale = copy.deepcopy(raw)
    stale.update(captured_utc="2026-10-29T12:00:01+00:00", process_rss_bytes=1)
    assert accept(archive, stale) == state


def test_durable_all_owner_awards_and_notifications_survive_reopen(owner_archives, tmp_path):
    path = tmp_path / "durable.sqlite"
    archive = owner_archives(path)
    payload = owner_snapshot(viewer_ms=360_000_000, shared_ms=600_000,
                             rows=[dimension(count=10)], external_probe=probe())
    accept(archive, payload)
    before = awards(archive)
    assert set(before) == OWNER_AWARDS and all(row["earned"] for row in before.values())
    assert all(row["earned_at"] and not row["inferred"] and row["evidence"]["event_id"] for row in before.values())
    notifications = {row["id"] for row in archive.pending_notifications()}
    assert notifications >= OWNER_AWARDS
    archive.close()
    reopened = owner_archives(path)
    assert awards(reopened) == before
    accept(reopened, payload, owner_snapshot(sequence=1, epoch="c" * 32))
    assert awards(reopened) == before
    assert {row["id"] for row in reopened.pending_notifications()} == notifications


def test_integer_overflow_rejects_entire_multiday_batch_before_any_mutation(ledger_api):
    assert ledger_api.db is not None and ledger_api.core is not None
    with sqlite3.connect(":memory:") as conn:
        ledger_api.db.create_owner_schema(conn)
        first = owner_snapshot(sequence=1, rows=[dimension(count=2**63 - 2)])
        assert ledger_api.db.apply_owner_snapshot(conn, ledger_api.core.clean_owner_snapshot(first))
        before = list(conn.iterdump())
        overflow = owner_snapshot(sequence=2, viewer_ms=50, rows=[
            dimension(day="2026-10-28", count=1), dimension(day="2026-10-29", count=2**63 - 1),
            dimension(day="2026-10-27", count=1)])
        assert not ledger_api.db.apply_owner_snapshot(conn, ledger_api.core.clean_owner_snapshot(overflow))
        assert list(conn.iterdump()) == before, "part of rejected owner batch mutated lifetime/day/receipt"


def test_writer_transaction_retries_owner_lifetime_and_award_together(owner_archives, ledger_api):
    archive = owner_archives()
    assert archive.drain(5)
    with sqlite3.connect(archive.path) as conn:
        assert ledger_api.db is not None, "baseline has no durable owner schema"
        ledger_api.db.create_owner_schema(conn)
        conn.execute("""CREATE TRIGGER controlled_owner_failure BEFORE INSERT ON owner_statistics_sources
                      BEGIN SELECT RAISE(ABORT,'controlled owner transaction refusal'); END""")
    assert hasattr(archive, "record_owner_snapshot"), "baseline root writer has no owner ingestion"
    assert archive.record_owner_snapshot(owner_snapshot(viewer_ms=3_600_000, rows=[dimension(count=1)]))
    assert not archive.drain(.3)
    with sqlite3.connect(archive.path) as conn:
        for table in ("owner_statistics_lifetime", "owner_statistics_days", "owner_statistics_metrics",
                      "owner_statistics_receipts", "statistics_achievement_notifications"):
            assert conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0] == 0
        conn.execute("DROP TRIGGER controlled_owner_failure")
    archive._wake.set()
    assert archive.drain(5)
    state = archive.snapshot()
    assert state["owner_statistics"]["counters"]["viewer_ms"] == 3_600_000
    assert awards(archive)["A67"]["earned"]
    assert archive._submitted == archive._written == 1


def test_queue_budget_is_shared_and_caller_never_waits_for_sql(owner_archives):
    archive = owner_archives(queue_bytes=1200)
    assert archive.drain(5)
    assert hasattr(archive, "record_owner_snapshot"), "baseline root writer has no owner ingestion"
    assert not archive.record_owner_snapshot(owner_snapshot())
    assert archive.snapshot()["dropped"] == 1
    assert archive.record_feature("owner_verified", event_id="f" * 32)
    assert archive.drain(5)
    assert archive.snapshot()["playback"]["owner_servers"] == 1


@pytest.mark.parametrize("level,expected", [(logging.INFO, True), (logging.DEBUG, True), (logging.WARNING, False)])
def test_owner_storage_obeys_log_level_and_close_guard(owner_archives, monkeypatch, level, expected):
    archive = owner_archives()
    monkeypatch.setattr(logging.getLogger(), "level", level)
    assert hasattr(archive, "record_owner_snapshot"), "baseline root writer has no owner ingestion"
    assert archive.record_owner_snapshot(owner_snapshot()) is expected
    assert archive.drain(5)
    archive.begin_shutdown()
    assert not archive.record_owner_snapshot(owner_snapshot(sequence=8))


def test_owner_rows_cannot_smuggle_secret_or_alias_remote_identity_into_storage(owner_archives):
    archive = owner_archives()
    raw = owner_snapshot(host="private-owner.invalid", source_url="https://private.invalid/movie",
                         password="temporary-secret", owner_name="private-owner-name",
                         rows=[{"title": "private-movie-title"}])
    state = accept(archive, raw)
    assert not any(secret in repr(state) for secret in (
        "private-owner", "private.invalid", "temporary-secret", "private-movie-title"))
    archive.close()
    assert not any(secret in archive.path.read_bytes() for secret in (
        b"private-owner", b"private.invalid", b"temporary-secret", b"private-movie-title"))


def test_dashboard_uses_latest_period_ratios_separate_transport_and_physical_bytes(
    owner_archives, settings, qtbot,
):
    from mediadl.ui.controllers.statistics_controller import StatisticsController

    archive = owner_archives()
    raw = owner_snapshot(rooms=2, uptime_seconds=65, process_rss_bytes=None, restarts=2,
        media={"bytes": 2048, "partial_bytes": 1024, "incomplete": True})

    def gauge(metric, value, count=1):
        return {"metric": metric, "label": "", "value": value, "count": count,
                "minimum": value / count, "maximum": value / count}

    raw["analytics"]["metrics"] = [gauge("uptime_seconds", 10), gauge("cpu_seconds", 5),
        gauge("socket_seconds", 25), gauge("reserved_peer_seconds", 5), gauge("rss_bytes", 8192, 4),
        gauge("system_available_bytes", 16384, 2),
        gauge("upload_unique_bytes", 1024), gauge("upload_transport_bytes", 3072),
        measurement(metric="loop_lag_ms", label="")]
    raw["analytics"]["cost"] = {"available": True, "currency": "USD", "direction": "egress",
                                  "estimated_cost": 1.25, "period_days": 30}
    # A previous epoch can sort first after a wall-clock step. Readiness must
    # be selected by current epoch identity, not by presentation row order.
    raw["analytics"]["epochs"].insert(0, {"id": "f" * 32, "started": "2026-10-28T00:00:00+00:00",
        "ended": None, "clean": 0, "build": "c" * 16, "ready": None})
    accept(archive, raw)
    second = owner_snapshot(server="f" * 32)
    second["analytics"]["epochs"] = []
    second["analytics"]["cost"] = {"available": True, "currency": "EUR", "direction": "ingress",
                                     "estimated_cost": 2.5, "period_days": 30}
    accept(archive, second)
    controller = StatisticsController(settings, archive=archive)
    try:
        data = {"downloads": 0, "bytes": 0, "duration": 0, "audio": 0, "days": [], "archive": archive.snapshot()}
        settings.advanced.log_level = "DEBUG"
        view = controller._view(data)
        first, missing = (next(server for server in view["ownerServers"] if server["id"] == identity)
                          for identity in ("a" * 32, "f" * 32))
        rows = {row["title"]: row for row in first["rows"]}
        assert rows["CPU службы · среднее"]["value"] == "50.0%"
        assert rows["Активных соединений · среднее"]["value"] == "2.50"
        assert rows["Резерв участников · среднее"]["value"] == "0.50"
        assert rows["Средняя RSS процесса"]["value"] == "2,00 КБ"
        assert rows["Доступная память системы · среднее"]["value"] == "8,00 КБ"
        assert rows["Готовность текущего запуска"]["value"] == "Подтверждена"
        assert rows["Перезапуски службы"]["value"] == "2"
        assert rows["Пропуски наблюдения"]["value"] == "00:00"
        assert "systemd" in rows["Перезапуски службы"]["hint"] and "не число всех аварий" in rows["Перезапуски службы"]["hint"]
        assert rows["Комнат с совместным просмотром"]["value"] == "2"
        assert rows["Время работы процесса"]["value"] == "01:05"
        assert rows["Медиа на диске"]["value"] == "Не менее 2,00 КБ"
        assert rows["Принятые уникальные байты"]["value"] == "1,00 КБ"
        assert rows["Получено при отправке"]["value"] == "3,00 КБ"
        assert rows["Расчёт по тарифу"]["value"] == "1.25 USD"
        assert all("30 дней" in rows[title]["hint"] for title in (
            "CPU службы · среднее", "Активных соединений · среднее", "Принятые уникальные байты"))
        assert rows["Цикл событий · p95"]["value"] == "≤ 10 мс"
        assert rows["Цикл событий · p50"]["value"] == "≤ 5 мс"
        missing_rows = {row["title"]: row for row in missing["rows"]}
        assert missing_rows["CPU службы · среднее"]["value"] == "—"
        assert missing_rows["Активных соединений · среднее"]["value"] == "—"
        assert missing_rows["Доступная память системы · среднее"]["value"] == "—"
        assert missing_rows["Готовность текущего запуска"]["value"] == "—"
        assert missing_rows["Перезапуски службы"]["value"] == "—"
        assert missing_rows["Расчёт по тарифу"]["value"] == "2.50 EUR"
        summary = next(group for group in view["groups"] if group["id"] == 5)
        assert not any("USD" in row["value"] or "EUR" in row["value"] for row in summary["cards"])
        # New period gauges must replace old gauges; cumulative archive rows
        # deliberately contain an incompatible histogram and cannot supply p95.
        raw["analytics"]["sequence"] = 8
        raw["analytics"]["metrics"] = [gauge("uptime_seconds", 100), gauge("cpu_seconds", 1)]
        accept(archive, raw)
        data["archive"] = archive.snapshot()
        updated = controller._view(data)
        rows = {row["title"]: row for row in next(server for server in updated["ownerServers"]
                if server["id"] == "a" * 32)["rows"]}
        assert rows["CPU службы · среднее"]["value"] == "1.0%"
        assert rows["Цикл событий · p95"]["value"] == "—", "old percentile survived into a missing new histogram"
        assert rows["Цикл событий · p50"]["value"] == "—"
        assert rows["Доступная память системы · среднее"]["value"] == "—"
        assert rows["Активных соединений · среднее"]["value"] == "—"
        settings.advanced.log_level = "WARNING"
        assert all(not server["enabled"] and all(not row["enabled"] for row in server["rows"])
                   for server in controller._view(data)["ownerServers"])
    finally:
        controller.shutdown()
        qtbot.waitUntil(lambda: controller._jobs.idle, timeout=5000)


@pytest.mark.parametrize("paired", [False, True])
def test_owner_ratios_never_treat_loop_observation_gap_as_zero(owner_archives, settings, qtbot, paired):
    from mediadl.ui.controllers.statistics_controller import StatisticsController

    archive = owner_archives()
    raw = owner_snapshot()
    values = {"uptime_seconds": 20, "cpu_seconds": 31, "socket_seconds": 10,
              "reserved_peer_seconds": 5}
    if paired:
        values.update(eligible_sample_seconds=5, eligible_cpu_seconds=1,
                      eligible_socket_seconds=10, eligible_reserved_peer_seconds=5)
    raw["analytics"]["metrics"] = [{"metric": key, "label": "", "value": value, "count": 1,
        "minimum": value, "maximum": value} for key, value in values.items()]
    raw["analytics"]["coverage"]["observation_gap_seconds"] = 30
    accept(archive, raw)
    settings.advanced.log_level = "DEBUG"
    controller = StatisticsController(settings, archive=archive)
    try:
        view = controller._view({"downloads": 0, "bytes": 0, "duration": 0, "audio": 0, "days": [],
                                 "archive": archive.snapshot()})
        rows = {row["title"]: row for row in view["ownerServers"][0]["rows"]}
        assert rows["CPU службы · среднее"]["value"] == ("20.0%" if paired else "—")
        assert rows["Активных соединений · среднее"]["value"] == ("2.00" if paired else "—")
        assert rows["Резерв участников · среднее"]["value"] == ("1.00" if paired else "—")
        assert rows["Пропуски наблюдения"]["value"] == "00:30"
    finally:
        controller.shutdown()
        qtbot.waitUntil(lambda: controller._jobs.idle, timeout=5000)


@pytest.mark.parametrize("matched,expected", [
    ({}, ("—", "—", "—")),
    ({"eligible_cpu_seconds": 1}, ("—", "—", "—")),
    ({"eligible_sample_seconds": 5}, ("—", "—", "—")),
    ({"eligible_sample_seconds": 5, "eligible_cpu_seconds": 1}, ("20.0%", "—", "—")),
])
def test_missing_or_partial_paired_samples_never_mix_legacy_denominators(
    owner_archives, settings, qtbot, matched, expected,
):
    from mediadl.ui.controllers.statistics_controller import StatisticsController

    archive = owner_archives()
    raw = owner_snapshot()
    raw["analytics"]["coverage"].pop("observation_gap_seconds")
    values = {"uptime_seconds": 20, "cpu_seconds": 31, "socket_seconds": 10, "reserved_peer_seconds": 5, **matched}
    raw["analytics"]["metrics"] = [{"metric": key, "label": "", "value": value, "count": 1,
        "minimum": value, "maximum": value} for key, value in values.items()]
    accept(archive, raw)
    settings.advanced.log_level = "DEBUG"
    controller = StatisticsController(settings, archive=archive)
    try:
        view = controller._view({"downloads": 0, "bytes": 0, "duration": 0, "audio": 0, "days": [],
                                 "archive": archive.snapshot()})
        rows = {row["title"]: row["value"] for row in view["ownerServers"][0]["rows"]}
        assert tuple(rows[title] for title in ("CPU службы · среднее", "Активных соединений · среднее",
                                              "Резерв участников · среднее")) == expected
    finally:
        controller.shutdown()
        qtbot.waitUntil(lambda: controller._jobs.idle, timeout=5000)


def test_owner_and_feature_producers_share_exact_bounded_queue(owner_archives, ledger_api):
    assert ledger_api.core is not None
    raw = owner_snapshot()
    clean = ledger_api.core.clean_owner_snapshot(raw)
    size = len(json.dumps({"owner_snapshot": clean, "id": "0" * 32},
                          separators=(",", ":"), allow_nan=False).encode("utf-8"))
    archive = owner_archives(queue_bytes=size * 2)
    # Hold only the writer's extraction boundary, so both producer APIs must
    # account for one shared queue without waiting on a database lock.
    with archive._guard:
        assert archive.record_owner_snapshot(raw)
        assert archive.record_owner_snapshot(raw)
        assert archive._queued_bytes == size * 2
        assert not archive.record_owner_snapshot(raw)
        assert not archive.record_feature("owner_verified", event_id="f" * 32)
        assert archive._dropped == 2
    assert archive.drain(5)
    assert archive._queued_bytes == 0
    assert archive.record_feature("owner_verified", event_id="f" * 32)
    assert archive.drain(5)
    assert archive.snapshot()["playback"]["owner_servers"] == 1


def test_per_snapshot_body_budget_is_independent_of_row_limits(owner_archives, ledger_api):
    assert ledger_api.core is not None
    raw = owner_snapshot()
    raw["analytics"]["metrics"] = [measurement(metric="m" + str(index).zfill(63), label="l" * 64)
                                      for index in range(512)]
    raw["analytics"]["daily_dimensions"] = [measurement(day="2026-10-29",
        metric="m" + str(index).zfill(63), label="l" * 64) for index in range(4096)]
    clean = ledger_api.core.clean_owner_snapshot(raw)
    assert not any(clean["analytics"]["coverage"]["truncated"].values())
    assert len(json.dumps(clean, separators=(",", ":")).encode()) > 1024 * 1024
    archive = owner_archives()
    assert not archive.record_owner_snapshot(raw), "valid per-section rows bypassed the total 1 MiB envelope"
    assert archive._submitted == 0
