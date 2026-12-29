"""Every saved daily aggregate remains available to cached period selection."""

from __future__ import annotations

import importlib
import importlib.util
import io
import logging
import subprocess
import sys
import tarfile
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

from tests.unit.test_playback_analytics import payload

ROOT = Path(__file__).resolve().parents[2]
OFFSETS = (0, 6, 7, 29, 30, 89, 90, 179, 180, 364, 365, 729, 1095)
PERIOD_COUNTS = {7: 2, 30: 4, 90: 6, 180: 8, 365: 10, 0: 13}


@pytest.fixture
def period_api(request, tmp_path, monkeypatch):
    """The reverse check uses a coherent set of the published storage sources."""
    revision = request.config.getoption("--statistics-ui-baseline-revision")
    baseline = None
    if revision:
        packed = subprocess.run(["git", "archive", revision, "src"], cwd=ROOT,
                                capture_output=True, check=True).stdout
        baseline = tmp_path / "period-baseline"
        baseline.mkdir()
        with tarfile.open(fileobj=io.BytesIO(packed)) as archive:
            archive.extractall(baseline, filter="data")
    loaded = {}
    for short in ("core.achievements", "database.achievements", "database.migrations",
                  "database.viewing", "services.statistics", "watch.analytics",
                  "database.statistics_repository", "ui.controllers.statistics_controller"):
        name = "mediadl." + short
        if baseline is None:
            module = importlib.import_module(name)
        else:
            path = baseline / "src" / (name.replace(".", "/") + ".py")
            spec = importlib.util.spec_from_file_location(name, path)
            assert spec and spec.loader
            module = importlib.util.module_from_spec(spec)
            monkeypatch.setitem(sys.modules, name, module)
            parent = importlib.import_module(name.rsplit(".", 1)[0])
            monkeypatch.setattr(parent, name.rsplit(".", 1)[1], module, raising=False)
            spec.loader.exec_module(module)
        loaded[short] = module
    connection = importlib.import_module("mediadl.database.connection")
    monkeypatch.setattr(connection, "apply_migrations", loaded["database.migrations"].apply_migrations)
    return SimpleNamespace(
        source_root=(baseline / "src") if baseline is not None else (ROOT / "src"),
        analytics=loaded["watch.analytics"], archive=loaded["services.statistics"],
        repository=loaded["database.statistics_repository"],
        ledger=loaded["database.achievements"],
        controller=loaded["ui.controllers.statistics_controller"], connection=connection,
    )


def _daily(today):
    return [(today - timedelta(days=offset)).isoformat() for offset in OFFSETS]


def test_download_snapshot_retains_every_saved_year_and_survives_history_cleanup(period_api, tmp_path):
    database = period_api.connection.Database(tmp_path / "history.sqlite")
    database.open()
    expected = set(_daily(date.today()))
    try:
        # These are genuine persisted daily totals, independent of raw history.
        with database.transaction() as conn:
            conn.executemany("INSERT INTO statistics_downloads(day,count,bytes,duration,audio) VALUES(?,1,1024,60,0)",
                             [(day,) for day in expected])
            conn.execute("DELETE FROM history")
        repository = period_api.repository.StatisticsRepository(database)
        first = repository.snapshot()
        assert {row["day"] for row in first["days"]} == expected, "reader truncated saved daily download history"
        assert first["downloads"] == len(OFFSETS) and first["bytes"] == 1024 * len(OFFSETS)
        database.close()
        database.open()
        assert repository.snapshot() == first
    finally:
        database.close()


def test_archive_snapshot_retains_every_saved_year_after_raw_compaction_and_reopen(period_api, tmp_path):
    owner = period_api.archive.ArchiveHandler(tmp_path / "archive.sqlite", interval_seconds=.01,
                                            track_activity=False, max_rows=2, rollup_rows=2)
    expected = set(_daily(datetime.now(UTC).date()))
    expected.update((datetime.now(UTC).date() - timedelta(days=offset)).isoformat()
                    for offset in range(1096, 1136))
    try:
        original = payload(period_api)
        for index, day in enumerate(sorted(expected)):
            assert owner.record_playback({**original, "id": f"{index + 1:032x}", "day": day})
        for index in range(8):
            owner.handle(logging.LogRecord("period-fixture", logging.INFO, "", 0, f"event {index}", (), None))
        assert owner.drain(5)
        first = owner.snapshot()
        assert {row["day"] for row in first["playback_days"]} == expected, "reader truncated saved daily watch history"
        assert first["playback"]["watched"] == 2 * len(expected)
        assert first["rolled_events"] > 0
    finally:
        owner.close()
        assert owner.drained
    reopened = period_api.archive.ArchiveHandler(owner.path, interval_seconds=.01, track_activity=False)
    try:
        after = reopened.snapshot()
        assert after["playback_days"] == first["playback_days"]
        assert after["playback"] == first["playback"]
    finally:
        reopened.close()
        assert reopened.drained


def test_projection_supplies_six_exact_calendar_periods_and_sparse_all_time(period_api, settings, qtbot):
    today, utc_today = date.today(), datetime.now(UTC).date()
    data = {"downloads": 13, "bytes": 13 * 1024, "duration": 13 * 60, "audio": 0,
            "days": [{"day": day, "count": 1, "bytes": 1024} for day in _daily(today)],
            "archive": {"playback_days": [{"day": day, "seconds": 60} for day in _daily(utc_today)]}}
    owner = period_api.controller.StatisticsController(settings, archive=object(), repository=object())
    try:
        view = owner._view(data)
        assert set(view["downloadTotals"]) == set(view["watchTotals"]) == {str(period) for period in PERIOD_COUNTS}
        for name, anchor, value_field in (("days", today, "count"), ("watchDays", utc_today, "seconds")):
            rows = view[name]
            keys = [row["key"] for row in rows]
            assert keys == sorted(set(keys))
            assert keys[0] == (anchor - timedelta(days=1095)).isoformat()
            assert keys[-365:] == [(anchor - timedelta(days=offset)).isoformat()
                                  for offset in reversed(range(365))]
            assert len(rows) == 368, "ancient gaps were expanded into empty daily objects"
            for period, expected_count in PERIOD_COUNTS.items():
                cutoff = (anchor - timedelta(days=period - 1)).isoformat() if period else ""
                selected = [row for row in rows if row["key"] >= cutoff]
                assert sum(row[value_field] for row in selected) == expected_count * (60 if value_field == "seconds" else 1)
        for period, expected_count in PERIOD_COUNTS.items():
            noun = "загрузки" if expected_count in {2, 4} else "загрузок"
            size = {2: "2,00", 4: "4,00", 6: "6,00", 8: "8,00", 10: "10,0", 13: "13,0"}[expected_count]
            assert view["downloadTotals"][str(period)] == f"За период: {expected_count} {noun} · {size} КБ"
            assert f"{expected_count:02d}:00" in view["watchTotals"][str(period)]
    finally:
        owner.shutdown()
