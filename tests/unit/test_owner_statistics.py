"""One pure owner DTO for SSH presentation and durable archive admission."""

from __future__ import annotations

import copy
import importlib
import importlib.util
import os
import re
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture
def owner_api(tmp_path, monkeypatch):
    revision = os.environ.get("MDA_TEST_OWNER_STATISTICS_REVISION", "")
    assert not revision or re.fullmatch(r"[0-9a-f]{7,40}", revision)
    loaded = {}
    for short in ("core.owner_statistics", "services.server_owner"):
        name = "mediadl." + short
        if revision:
            source = subprocess.run(["git", "show", f"{revision}:src/{name.replace('.', '/')}.py"],
                                    cwd=ROOT, capture_output=True, check=False)
            if source.returncode:
                loaded[short] = None
                continue
            target = tmp_path / (short.replace(".", "_") + ".py")
            target.write_bytes(source.stdout)
            temporary_name = "mediadl._owner_baseline_" + short.replace(".", "_")
            spec = importlib.util.spec_from_file_location(temporary_name, target)
            assert spec and spec.loader
            module = importlib.util.module_from_spec(spec)
            monkeypatch.setitem(sys.modules, temporary_name, module)
            spec.loader.exec_module(module)
        else:
            module = importlib.import_module(name)
            assert Path(module.__file__).resolve() == ROOT / "src" / (name.replace(".", "/") + ".py")
        loaded[short] = module
    return SimpleNamespace(core=loaded["core.owner_statistics"], ssh=loaded["services.server_owner"],
                           clean=loaded["services.server_owner"].parse_owner_history)


def measurement(**changes):
    value = {"metric": "http_request_ms", "label": "/ws", "value": 12, "count": 4,
             "minimum": .5, "maximum": 7, "p50_upper_ms": 5, "p95_upper_ms": 10,
             "histogram": {"upper_bounds_ms": [1, 5, 10], "counts": [1, 2, 1, 0], "clipped_count": 0}}
    value.update(copy.deepcopy(changes))
    return value


def owner_history(**changes):
    value = {"schema": 1, "available": True, "server_id": "a" * 32, "epoch": "b" * 32, "sequence": 7,
             "captured_utc": "2026-10-29T12:00:00.000+00:00", "first_observed_utc": "2026-09-01T00:00:00+00:00",
             "period_days": 30, "period_start_day": "2026-09-30", "period_end_day": "2026-10-29",
             "period_basis": "accepted_evidence_utc", "viewer_ms": 3_600_000, "shared_ms": 1_200_000,
             "period_viewer_ms": 1_800_000, "period_shared_ms": 600_000, "rooms_with_shared_play": 2,
             "observed_days": 30, "recap_available": True,
             "metrics": [measurement()],
             "daily": [{"day": "2026-10-29", "metric": "http_request_ms", "value": 12, "count": 4}],
             "daily_dimensions": [measurement(day="2026-10-29")],
             "epochs": [{"id": "b" * 32, "started": "2026-10-01T00:00:00+00:00", "ended": None,
                         "clean": 0, "build": "c" * 16, "ready": "2026-10-01T00:00:01+00:00"}],
             "capacity_profiles": [{"rooms": 1, "sockets": 2, "count": 4, "cpu_mean_percent": 10,
                                    "cpu_max_percent": 20, "loop_mean_ms": .5, "loop_max_ms": 2}],
             "coverage": {"motion": "consented_intervals_only", "unknown_is_zero": False,
                          "raw_late_window_ms": 120_000, "dropped_observations": 0,
                          "observation_gap_seconds": 0, "truncated": {}, "invalid_rows": {}},
             "cost": {"available": False, "reason": "owner_tariff_required"}}
    value.update(copy.deepcopy(changes))
    return value


def test_owner_history_has_one_shared_pure_validator(owner_api):
    assert owner_api.core is not None, "baseline owner presentation has no common storage-independent DTO validator"
    assert owner_api.ssh.parse_owner_history is owner_api.core.clean_owner_history


def test_utc_epoch_daily_dimensions_and_histograms_survive_owner_cleaning(owner_api):
    raw = owner_history(private_password="never-copy", source_url="https://private.invalid/movie")
    cleaned = owner_api.clean(raw)
    assert cleaned.get("captured_utc") == raw["captured_utc"], "baseline discards capture UTC provenance"
    assert cleaned.get("first_observed_utc") == raw["first_observed_utc"]
    assert cleaned.get("epoch") == raw["epoch"] and cleaned["epochs"][0].get("id") == raw["epoch"]
    assert cleaned.get("daily_dimensions") == raw["daily_dimensions"]
    assert cleaned["metrics"][0].get("histogram") == raw["metrics"][0]["histogram"]
    assert cleaned["period_start_day"] == raw["period_start_day"] and cleaned["period_end_day"] == raw["period_end_day"]
    assert cleaned["coverage"]["invalid_fields"] is False
    assert not any(cleaned["coverage"]["invalid_rows"].values())
    assert "never-copy" not in repr(cleaned) and "private.invalid" not in repr(cleaned)
    raw["metrics"][0]["histogram"]["counts"][0] = 999
    assert cleaned["metrics"][0]["histogram"]["counts"][0] == 1
    assert owner_api.clean(cleaned) == cleaned, "archive revalidation changed a clean SSH DTO"


@pytest.mark.parametrize("changes", [
    {"count": True}, {"count": 4.0}, {"count": -1}, {"count": 2**63},
    {"value": True}, {"value": -1}, {"value": float("nan")}, {"value": float("inf")},
    {"value": 2**63}, {"minimum": 8, "maximum": 7}, {"p50_upper_ms": 10, "p95_upper_ms": 5},
    {"label": "private name"}, {"metric": "bad\nmetric"},
    {"histogram": {"upper_bounds_ms": [1, 5, 10], "counts": [1, 2, 1], "clipped_count": 0}},
    {"histogram": {"upper_bounds_ms": [1, 1, 10], "counts": [1, 2, 1, 0], "clipped_count": 0}},
    {"histogram": {"upper_bounds_ms": [1, float("nan"), 10], "counts": [1, 2, 1, 0], "clipped_count": 0}},
    {"histogram": {"upper_bounds_ms": [0, 5, 10], "counts": [1, 2, 1, 0], "clipped_count": 0}},
    {"histogram": {"upper_bounds_ms": [1, 5, 10], "counts": [True, 2, 1, 0], "clipped_count": 0}},
    {"histogram": {"upper_bounds_ms": [1, 5, 10], "counts": [1, 1, 1, 0], "clipped_count": 0}},
    {"histogram": {"upper_bounds_ms": [1, 5, 10], "counts": [1, 2, 1, 0], "clipped_count": 1}},
    {"p95_upper_ms": 5},
])
def test_malformed_measurements_are_removed_and_remain_explicitly_invalid(owner_api, changes):
    cleaned = owner_api.clean(owner_history(metrics=[measurement(**changes)]))
    assert cleaned["metrics"] == []
    assert cleaned["coverage"]["invalid_rows"]["metrics"] is True
    assert cleaned["available"] is True and cleaned["viewer_ms"] == 3_600_000
    assert owner_api.clean(cleaned)["coverage"]["invalid_rows"]["metrics"] is True


@pytest.mark.parametrize("section", ["metrics", "daily", "daily_dimensions", "epochs", "capacity_profiles"])
def test_duplicate_rows_never_inflate_owner_evidence(owner_api, section):
    raw = owner_history()
    raw[section].append(copy.deepcopy(raw[section][0]))
    cleaned = owner_api.clean(raw)
    assert len(cleaned[section]) == 1, f"duplicate {section} remained countable owner evidence"
    assert cleaned["coverage"]["invalid_rows"][section] is True


@pytest.mark.parametrize("field,value", [
    ("schema", True), ("sequence", True), ("epoch", "bad"),
    ("captured_utc", "2026-10-29T12:00:00+03:00"),
    ("captured_utc", "2026-02-31T12:00:00+00:00"),
    ("first_observed_utc", "2026-10-30T00:00:00+00:00"),
    ("period_start_day", "2026-02-31"), ("period_end_day", "2026-10-30"),
    ("period_days", 0), ("period_days", 367), ("period_days", True),
    ("shared_ms", 9_000_000),
])
def test_bad_owner_provenance_is_not_silently_promoted_to_trusted_data(owner_api, field, value):
    cleaned = owner_api.clean(owner_history(**{field: value}))
    assert cleaned.get("available") is False or cleaned["coverage"]["invalid_fields"] is True


@pytest.mark.parametrize("changes", [
    {"ready": "2026-10-02T00:00:00+00:00", "ended": "2026-10-01T00:00:10+00:00"},
    {"started": "2026-10-01T00:00:00+03:00"}, {"clean": "1"}, {"build": "private-build-name"},
])
def test_invalid_epoch_chronology_cannot_count_as_ready_or_clean_service(owner_api, changes):
    raw = owner_history()
    raw["epochs"][0].update(changes)
    cleaned = owner_api.clean(raw)
    assert cleaned["epochs"] == [] and cleaned["coverage"]["invalid_rows"]["epochs"] is True


@pytest.mark.parametrize("section,limit", [("metrics", 512), ("daily", 4096), ("daily_dimensions", 4096),
                                          ("epochs", 64), ("capacity_profiles", 128)])
def test_section_limits_preserve_honest_truncation(owner_api, section, limit):
    raw = owner_history()
    rows = []
    for index in range(limit + 1):
        row = copy.deepcopy(raw[section][0])
        if section in {"metrics", "daily", "daily_dimensions"}:
            row["metric"] = f"metric{index}"
        elif section == "epochs":
            row["id"] = f"{index:032x}"
        else:
            row["rooms"] = index
        rows.append(row)
    raw[section] = rows
    cleaned = owner_api.clean(raw)
    assert len(cleaned[section]) == limit
    assert cleaned["coverage"]["truncated"][section] is True
    assert owner_api.clean(cleaned)["coverage"]["truncated"][section] is True


@pytest.mark.parametrize("coverage", [
    {"truncated": {"metrics": "true"}}, {"invalid_rows": {"metrics": "true"}},
    {"invalid_fields": "true"}, {"motion": "all_connected"}, {"unknown_is_zero": True},
    {"truncated": []}, {"invalid_rows": []},
])
def test_malformed_coverage_flags_cannot_claim_a_complete_valid_snapshot(owner_api, coverage):
    cleaned = owner_api.clean(owner_history(coverage=coverage))
    flags = cleaned["coverage"]
    assert flags["invalid_fields"] or any(flags["invalid_rows"].values())


def test_clipped_histogram_recomputes_quantiles_without_inventing_an_upper_bound(owner_api):
    row = measurement(count=4, p50_upper_ms=1, p95_upper_ms=None,
                      histogram={"upper_bounds_ms": [1, 5, 10], "counts": [2, 0, 1, 1], "clipped_count": 1})
    cleaned = owner_api.clean(owner_history(metrics=[row]))
    assert cleaned["metrics"][0]["p50_upper_ms"] == 1
    assert cleaned["metrics"][0]["p95_upper_ms"] is None
    assert cleaned["metrics"][0]["histogram"]["clipped_count"] == 1


def test_owner_validator_imports_without_qt_widgets_or_archive(tmp_path):
    result = subprocess.run([sys.executable, "-c", "import sys; import mediadl.core.owner_statistics; "
                             "assert 'PySide6.QtWidgets' not in sys.modules; "
                             "assert 'mediadl.services.statistics' not in sys.modules"],
                            cwd=ROOT, capture_output=True, text=True, timeout=10, env=dict(os.environ))
    assert result.returncode == 0, result.stdout + result.stderr
