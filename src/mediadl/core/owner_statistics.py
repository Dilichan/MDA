"""Bounded owner evidence shared by SSH presentation and archive admission."""

from __future__ import annotations

import math
from datetime import UTC, date, datetime, timedelta
from itertools import pairwise
from typing import Any

from mediadl.core.viewing_history import hexadecimal

OWNER_ROW_LIMITS = {"metrics": 512, "daily": 4096, "daily_dimensions": 4096,
                    "epochs": 64, "capacity_profiles": 128}
OWNER_NUMBERS = frozenset({
    "pid", "uptime_seconds", "restarts", "process_cpu_seconds", "process_rss_bytes",
    "service_cpu_seconds", "service_memory_bytes", "memory_limit_bytes", "tasks",
    "tasks_limit", "cpu_quota_percent", "disk_total_bytes", "disk_free_bytes",
    "disk_used_bytes", "elapsed_seconds",
})
OWNER_FRACTIONAL = frozenset({
    "uptime_seconds", "process_cpu_seconds", "service_cpu_seconds",
    "cpu_quota_percent", "elapsed_seconds",
})


def _uint(value: Any) -> bool:
    return type(value) is int and 0 <= value < 2**63


def _number(value: Any) -> bool:
    return type(value) in {int, float} and 0 <= value < 2**63 and math.isfinite(value)


def _stamp(value: Any) -> str | None:
    if (not isinstance(value, str) or not 20 <= len(value) <= 40 or value[10] != "T"
            or any(c not in "0123456789-+:TZ." for c in value)):
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return value if parsed.utcoffset() == timedelta(0) else None


def _day(value: Any) -> str | None:
    if not isinstance(value, str) or len(value) != 10:
        return None
    try:
        parsed = date.fromisoformat(value)
    except ValueError:
        return None
    return value if parsed.isoformat() == value else None


def _metric(value: Any) -> bool:
    return (isinstance(value, str) and 1 <= len(value) <= 64
            and all(c.isascii() and (c.isalnum() or c == "_") for c in value))


def _label(value: Any) -> bool:
    return (isinstance(value, str) and len(value) <= 64
            and all(c.isascii() and (c.isalnum() or c in "_:/{}-.") for c in value))


def _histogram(value: Any, sample_count: int) -> dict[str, Any] | None:
    if not isinstance(value, dict):
        return None
    bounds, counts = value.get("upper_bounds_ms"), value.get("counts")
    if (not isinstance(bounds, list) or not 1 <= len(bounds) <= 32
            or any(not _number(bound) or bound == 0 for bound in bounds)
            or any(left >= right for left, right in pairwise(bounds))
            or not isinstance(counts, list) or len(counts) != len(bounds) + 1
            or any(not _uint(count) for count in counts)
            or sum(counts) != sample_count or not _uint(value.get("clipped_count"))
            or value["clipped_count"] != counts[-1]):
        return None
    return {"upper_bounds_ms": list(bounds), "counts": list(counts), "clipped_count": counts[-1]}


def _percentile(histogram: dict[str, Any], numerator: int, denominator: int) -> float | None:
    counts, bounds = histogram["counts"], histogram["upper_bounds_ms"]
    target, total = (sum(counts) * numerator + denominator - 1) // denominator, 0
    for index, count in enumerate(counts):
        total += count
        if target > 0 and total >= target:
            return bounds[index] if index < len(bounds) else None
    return None


def _measurement(row: Any, *, daily: bool = False) -> dict[str, Any] | None:
    if (not isinstance(row, dict) or not _metric(row.get("metric"))
            or not _label(row.get("label")) or not _number(row.get("value"))
            or not _uint(row.get("count")) or (daily and _day(row.get("day")) is None)):
        return None
    result = {key: row[key] for key in ("metric", "label", "value", "count")}
    if daily:
        result["day"] = row["day"]
    for field in ("minimum", "maximum", "p50_upper_ms", "p95_upper_ms"):
        number = row.get(field)
        if number is not None and not _number(number):
            return None
        result[field] = number
    minimum, maximum = result["minimum"], result["maximum"]
    if minimum is not None and maximum is not None and minimum > maximum:
        return None
    if row["count"] == 0 and (row["value"] != 0 or minimum is not None or maximum is not None):
        return None
    if (result["p50_upper_ms"] is not None and result["p95_upper_ms"] is not None
            and result["p50_upper_ms"] > result["p95_upper_ms"]):
        return None
    if "histogram" in row:
        histogram = _histogram(row["histogram"], row["count"])
        if histogram is None:
            return None
        result["histogram"] = histogram
        for field, numerator, denominator in (("p50_upper_ms", 1, 2), ("p95_upper_ms", 95, 100)):
            expected = _percentile(histogram, numerator, denominator)
            if field in row and row[field] != expected:
                return None
            result[field] = expected
    return result


def clean_owner_history(value: Any) -> dict[str, Any]:
    """Copy known aggregate fields; reject malformed rows and expose every gap.

    Legacy schema-1 snapshots can still be displayed without new provenance.
    Durable admission additionally requires server/epoch/sequence and trusted
    local SSH identity; this cleaner never creates that local identity.
    """
    if (not isinstance(value, dict) or type(value.get("schema")) is not int
            or value["schema"] != 1 or value.get("available") is not True):
        return {"schema": 1, "available": False, "reason": "server_upgrade_required"}
    result: dict[str, Any] = {"schema": 1, "available": True}
    invalid_fields = False
    for key in ("server_id", "epoch"):
        identity = value.get(key)
        result[key] = identity if hexadecimal(identity, 32) else ""
        invalid_fields |= key in value and not result[key]
    for key in ("sequence", "period_days", "viewer_ms", "shared_ms", "rooms_with_shared_play",
                "period_viewer_ms", "period_shared_ms", "observed_days"):
        number = value.get(key)
        valid = _uint(number) and (key != "period_days" or (type(number) is int and 1 <= number <= 366))
        result[key] = number if valid else None
        invalid_fields |= key in value and not valid
    for shared, viewer in (("shared_ms", "viewer_ms"), ("period_shared_ms", "period_viewer_ms")):
        if result[shared] is not None and result[viewer] is not None and result[shared] > result[viewer]:
            invalid_fields = True
    for key in ("captured_utc", "first_observed_utc"):
        result[key] = _stamp(value.get(key))
        invalid_fields |= value.get(key) is not None and result[key] is None
    if (result["captured_utc"] and result["first_observed_utc"]
            and datetime.fromisoformat(result["first_observed_utc"].replace("Z", "+00:00"))
            > datetime.fromisoformat(result["captured_utc"].replace("Z", "+00:00"))):
        result["first_observed_utc"] = None
        invalid_fields = True
    for key in ("period_start_day", "period_end_day"):
        result[key] = _day(value.get(key))
        invalid_fields |= value.get(key) is not None and result[key] is None
    start, end = result["period_start_day"], result["period_end_day"]
    if start and end and (start > end or (result["period_days"] is not None
            and (date.fromisoformat(end) - date.fromisoformat(start)).days + 1 != result["period_days"])):
        result["period_start_day"] = result["period_end_day"] = None
        invalid_fields = True
    if result["captured_utc"] and end and result["captured_utc"][:10] != end:
        result["period_start_day"] = result["period_end_day"] = None
        invalid_fields = True
    result["recap_available"] = value.get("recap_available") is True
    result["period_basis"] = "accepted_evidence_utc"
    invalid_fields |= "period_basis" in value and value["period_basis"] != result["period_basis"]
    coverage = value.get("coverage")
    invalid_fields |= "coverage" in value and not isinstance(coverage, dict)
    coverage = coverage if isinstance(coverage, dict) else {}
    result["coverage"] = {"motion": "consented_intervals_only", "unknown_is_zero": False,
                          "truncated": {}, "invalid_rows": {}, "row_limits": dict(OWNER_ROW_LIMITS)}
    invalid_fields |= "motion" in coverage and coverage["motion"] != "consented_intervals_only"
    invalid_fields |= "unknown_is_zero" in coverage and coverage["unknown_is_zero"] is not False
    for key in ("truncated", "invalid_rows", "row_limits"):
        if key in coverage and not isinstance(coverage[key], dict):
            invalid_fields = True
    for key in ("raw_late_window_ms", "dropped_observations", "observation_gap_seconds"):
        number = coverage.get(key)
        if _number(number):
            result["coverage"][key] = number
        elif key in coverage:
            invalid_fields = True

    def rows(name: str) -> list:
        source = value.get(name, [])
        flags = coverage.get("truncated", {})
        prior_invalid = coverage.get("invalid_rows", {})
        truncated = flags.get(name) if isinstance(flags, dict) else None
        invalid = prior_invalid.get(name) if isinstance(prior_invalid, dict) else None
        result["coverage"]["truncated"][name] = truncated is True
        result["coverage"]["invalid_rows"][name] = invalid is True
        if not isinstance(source, list):
            result["coverage"]["invalid_rows"][name] = True
            return []
        if ((isinstance(flags, dict) and name in flags and type(truncated) is not bool)
                or (isinstance(prior_invalid, dict) and name in prior_invalid and type(invalid) is not bool)):
            result["coverage"]["invalid_rows"][name] = True
        if len(source) > OWNER_ROW_LIMITS[name]:
            result["coverage"]["truncated"][name] = True
        return source[:OWNER_ROW_LIMITS[name]]

    def in_period(day: str) -> bool:
        return ((result["period_start_day"] is None or day >= result["period_start_day"])
                and (result["period_end_day"] is None or day <= result["period_end_day"]))

    for name in ("metrics", "daily_dimensions"):
        result[name] = []
        seen = set()
        for row in rows(name):
            item = _measurement(row, daily=name == "daily_dimensions")
            identity_key = (item.get("day"), item["metric"], item["label"]) if item is not None else None
            if (item is None or identity_key in seen
                    or (name == "daily_dimensions" and not in_period(item["day"]))):
                result["coverage"]["invalid_rows"][name] = True
                continue
            seen.add(identity_key)
            result[name].append(item)
    result["daily"] = []
    seen_days = set()
    for row in rows("daily"):
        if (not isinstance(row, dict) or _day(row.get("day")) is None
                or not _metric(row.get("metric")) or not _number(row.get("value"))
                or not _uint(row.get("count")) or not in_period(row["day"])
                or (row["day"], row["metric"]) in seen_days):
            result["coverage"]["invalid_rows"]["daily"] = True
            continue
        seen_days.add((row["day"], row["metric"]))
        result["daily"].append({key: row[key] for key in ("day", "metric", "value", "count")})
    result["epochs"] = []
    seen_epochs = set()
    for row in rows("epochs"):
        if not isinstance(row, dict) or _stamp(row.get("started")) is None:
            result["coverage"]["invalid_rows"]["epochs"] = True
            continue
        epoch: dict[str, Any] = {"started": row["started"], "clean": row.get("clean") in (0, 1)
                                 and type(row.get("clean")) in {int, bool} and bool(row["clean"])}
        valid = True
        if "id" in row:
            valid = hexadecimal(row["id"], 32)
            epoch["id"] = row["id"] if valid else ""
        for key in ("ended", "ready"):
            epoch[key] = _stamp(row.get(key))
            valid &= row.get(key) is None or epoch[key] is not None
        epoch["build"] = row.get("build") if hexadecimal(row.get("build"), 16) else None
        valid &= row.get("build") is None or epoch["build"] is not None
        valid &= type(row.get("clean")) in {int, bool} and row["clean"] in (0, 1)
        stamps = [datetime.fromisoformat(epoch[key].replace("Z", "+00:00"))
                  for key in ("started", "ready", "ended") if epoch.get(key) is not None]
        valid &= stamps == sorted(stamps)
        epoch_key = epoch.get("id") or (epoch["started"], epoch["build"])
        if valid and epoch_key not in seen_epochs:
            seen_epochs.add(epoch_key)
            result["epochs"].append(epoch)
        else:
            result["coverage"]["invalid_rows"]["epochs"] = True
    result["capacity_profiles"] = []
    seen_profiles = set()
    fields = ("cpu_mean_percent", "cpu_max_percent", "loop_mean_ms", "loop_max_ms")
    for row in rows("capacity_profiles"):
        if (isinstance(row, dict) and all(_uint(row.get(key)) for key in ("rooms", "sockets", "count"))
                and row["count"] > 0 and (row["rooms"], row["sockets"]) not in seen_profiles
                and all(_number(row.get(key)) for key in fields)
                and (row["cpu_mean_percent"] <= row["cpu_max_percent"]
                     or math.isclose(row["cpu_mean_percent"], row["cpu_max_percent"], rel_tol=1e-12, abs_tol=1e-12))
                and (row["loop_mean_ms"] <= row["loop_max_ms"]
                     or math.isclose(row["loop_mean_ms"], row["loop_max_ms"], rel_tol=1e-12, abs_tol=1e-12))):
            seen_profiles.add((row["rooms"], row["sockets"]))
            result["capacity_profiles"].append({key: row[key] for key in ("rooms", "sockets", "count", *fields)})
        else:
            result["coverage"]["invalid_rows"]["capacity_profiles"] = True
    result["coverage"]["invalid_fields"] = (invalid_fields or coverage.get("invalid_fields") is True
        or ("invalid_fields" in coverage and type(coverage["invalid_fields"]) is not bool))
    result["cost"] = {"available": False, "reason": "owner_tariff_required"}
    cost = value.get("cost")
    if isinstance(cost, dict) and cost.get("available") is True:
        currency = cost.get("currency")
        if (isinstance(currency, str) and len(currency) == 3 and currency.isascii()
                and currency.isalpha() and currency.isupper() and cost.get("direction") in {"egress", "ingress", "both"}):
            result["cost"] = {"available": True, "currency": currency, "direction": cost["direction"],
                              "provider_invoice": False, "basis": "configured_tariff_and_service_bytes"}
            for key in ("period_days", "tariff_period_days", "measured_bytes", "included_bytes",
                        "estimated_cost", "cost_per_viewer_hour"):
                number = cost.get(key)
                result["cost"][key] = number if _number(number) else None
    return result


def clean_owner_snapshot(value: Any) -> dict[str, Any]:
    """Freeze a local SSH owner's result, never a public client/admin response.

    Legacy history remains displayable by clean_owner_history, but cannot enter
    the durable ledger without the provenance needed to reject stale receipts.
    Presentation rows, hostnames, URLs and arbitrary remote strings are omitted.
    """
    if (not isinstance(value, dict) or type(value.get("schema")) is not int
            or value["schema"] != 1 or not hexadecimal(value.get("owner_identity"), 32)
            or _stamp(value.get("captured_utc")) is None):
        raise ValueError("owner_provenance_required")
    history = clean_owner_history(value.get("analytics"))
    if (history.get("available") is not True or not hexadecimal(history.get("server_id"), 32)
            or not hexadecimal(history.get("epoch"), 32) or not _uint(history.get("sequence"))
            or history.get("captured_utc") is None or history.get("first_observed_utc") is None
            or history.get("period_start_day") is None or history.get("period_end_day") is None
            or history["coverage"]["invalid_fields"]
            or any(not _uint(history.get(key)) for key in
                   ("viewer_ms", "shared_ms", "rooms_with_shared_play"))):
        raise ValueError("owner_history_provenance_required")
    captured = datetime.fromisoformat(value["captured_utc"].replace("Z", "+00:00"))
    result: dict[str, Any] = {"schema": 1, "owner_identity": value["owner_identity"],
        "captured_utc": captured.astimezone(UTC).isoformat(timespec="milliseconds"),
        "debug_enabled": value.get("debug_enabled") is True, "analytics": history}
    for key in OWNER_NUMBERS:
        number = value.get(key)
        result[key] = number if (_number(number) and (
            key in OWNER_FRACTIONAL or type(number) is int)) else None
    for key, allowed in {
        "active_state": {"active", "inactive", "failed", "activating", "deactivating", "reloading"},
        "load_state": {"loaded", "not-found", "error", "masked"},
        "sub_state": {"running", "dead", "failed", "exited", "auto-restart", "start", "stop"},
    }.items():
        state = value.get(key)
        result[key] = state if isinstance(state, str) and state in allowed else "unknown"
    for key in ("memory_unlimited", "tasks_unlimited", "cpu_unlimited"):
        result[key] = value.get(key) is True
    for key in ("media", "diagnostics"):
        category = value.get(key)
        category = category if isinstance(category, dict) else {}
        result[key] = {name: category.get(name) if _uint(category.get(name)) else None
                       for name in ("bytes", "files", "partial_bytes", "partial_files")}
        result[key]["incomplete"] = category.get("incomplete") is True
    probe = value.get("external_probe")
    if (isinstance(probe, dict) and type(probe.get("schema")) is int and probe["schema"] == 1
            and hexadecimal(probe.get("id"), 32) and probe.get("external") is True
            and probe.get("server_id") == history["server_id"]
            and _stamp(probe.get("captured_utc")) is not None
            and probe.get("outcome") in {"success", "failed", "cancelled"}
            and _number(probe.get("elapsed_ms"))):
        result["external_probe"] = {key: probe[key] for key in
            ("schema", "id", "server_id", "captured_utc", "external", "outcome", "elapsed_ms")}
        result["external_probe"].update(local_ready=probe.get("local_ready") is True,
            observation_seconds=0, continuous_availability=None)
    return result
