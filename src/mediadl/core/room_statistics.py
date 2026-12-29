"""Validated optional room evidence, independent of Qt and storage."""

from __future__ import annotations

import math
from typing import Any

from mediadl.core.viewing_history import hexadecimal

ROOM_COUNTERS = (
    "active_ms", "together_ms", "shared_sessions", "group_finals", "hosted_shared_ms",
    "queue_accepted", "queue_played", "queue_substantial", "queue_terminal",
    "publications_substantial", "sync_observed_ms", "sync_in_budget_ms", "rebuffer_ms",
    "wait_person_ms",
)
_WIRE_COUNTERS = (*ROOM_COUNTERS, "viewer_ms", "room_shared_ms", "queue_pending",
                  "contributors", "pseudonym_groups_total")
_MAPS = ("population_ms", "own_population_ms", "role_ms", "commands", "pause_reasons", "events")


def _uint(value: Any) -> bool:
    return type(value) is int and 0 <= value < 2**63


def _number(value: Any) -> bool:
    return type(value) in {int, float} and math.isfinite(value) and 0 <= value < 2**63


def clean_room_summary(value: Any) -> dict[str, Any]:
    """Copy known bounded aggregate fields; never admit names or source URLs."""
    if (not isinstance(value, dict) or type(value.get("schema")) is not int
            or value["schema"] != 1 or value.get("state") != "available"
            or not hexadecimal(value.get("server_id"), 32) or not hexadecimal(value.get("epoch"), 32)
            or not isinstance(value.get("scope_id"), str) or not 1 <= len(value["scope_id"]) <= 192
            or not value["scope_id"].isprintable() or not _uint(value.get("sequence"))
            or any(not _uint(value.get(key)) for key in _WIRE_COUNTERS)):
        raise ValueError("invalid_room_summary")
    result = {key: value[key] for key in ("schema", "server_id", "scope_id", "epoch", "sequence", *_WIRE_COUNTERS)}
    for name in _MAPS:
        rows = value.get(name)
        if (not isinstance(rows, dict) or len(rows) > 128 or any(
                not isinstance(key, str) or not 1 <= len(key) <= 64 or not key.isprintable()
                or not _uint(number) for key, number in rows.items())):
            raise ValueError("invalid_room_dimensions")
        result[name] = dict(rows)
    groups, contributions = value.get("pseudonym_groups"), value.get("contributor_play_ms")
    if (not isinstance(groups, list) or len(groups) > 128
            or any(not hexadecimal(item, 32) for item in groups)
            or len(set(groups)) != len(groups) or not isinstance(contributions, list)
            or len(contributions) > 128 or any(not _uint(item) for item in contributions)):
        raise ValueError("invalid_room_groups")
    result.update(pseudonym_groups=list(groups), contributor_play_ms=list(contributions))
    coverage, wait = value.get("coverage"), value.get("queue_wait_ms")
    if not isinstance(coverage, dict) or not isinstance(wait, dict) or not _uint(wait.get("count")):
        raise ValueError("invalid_room_coverage")
    result["coverage"] = {key: coverage[key] for key in (
        "clock_unknown_ms", "reports", "coverage_resolution_ms", "admission_gap_revisions"
    ) if key in coverage and _uint(coverage[key])}
    result["queue_wait_ms"] = {"count": wait["count"]}
    for name in ("min", "max", "p50", "p95"):
        number = wait.get(name)
        if number is not None and not _number(number):
            raise ValueError("invalid_room_wait")
        result["queue_wait_ms"][name] = number
    if (value["together_ms"] > value["active_ms"]
            or value["sync_in_budget_ms"] > value["sync_observed_ms"]
            or value["sync_observed_ms"] > value["active_ms"]
            or value["shared_sessions"] > 1
            or not value["publications_substantial"] <= value["queue_substantial"] <= value["queue_played"] <= value["queue_accepted"]
            or value["queue_pending"] + value["queue_terminal"] > value["queue_accepted"]
            or wait["count"] > value["queue_accepted"]
            or len(groups) > value["pseudonym_groups_total"]
            or len(contributions) > value["contributors"]
            # The server rounds each disjoint population bucket separately.
            # Permit that small rounding error, never contradictory durations
            # or an overflowing derived company-size achievement.
            or sum(result["own_population_ms"].values()) > value["active_ms"] + len(result["own_population_ms"])):
        raise ValueError("contradictory_room_evidence")
    known_wait = [result["queue_wait_ms"][name] for name in ("min", "p50", "p95", "max")
                  if result["queue_wait_ms"][name] is not None]
    if known_wait != sorted(known_wait):
        raise ValueError("contradictory_room_wait")
    return result


def valid_room_summary(value: Any) -> bool:
    try:
        clean_room_summary(value)
    except (ValueError, TypeError, KeyError, OverflowError):
        return False
    return True
