"""Calendar selection from compact daily totals; no I/O or GUI dependencies."""

from __future__ import annotations

from datetime import date, timedelta
from typing import Any

PERIODS = (7, 30, 90, 180, 365, 0)


def daily_history(rows: list[dict[str, Any]], today: date) -> list[dict[str, Any]]:
    """Keep all saved days, padding only the recent year.

    Sparse ancient dates must not allocate every intervening empty day. Long
    charts group by calendar span; omission of an empty day cannot alter sums.
    """
    by_day: dict[str, dict[str, Any]] = {}
    for row in rows:
        try:
            key = row["day"]
            if not isinstance(key, str) or date.fromisoformat(key).isoformat() != key:
                continue
        except (ValueError, TypeError, KeyError):
            continue
        by_day[key] = dict(row)
    for offset in range(365):
        key = (today - timedelta(days=offset)).isoformat()
        by_day.setdefault(key, {"day": key})
    return [by_day[key] for key in sorted(by_day)]


def period_rows(rows: list[dict[str, Any]], period: int, today: date) -> list[dict[str, Any]]:
    if period not in PERIODS:
        raise ValueError("Unknown statistics period")
    if period == 0:
        return rows
    first = (today - timedelta(days=period - 1)).isoformat()
    last = today.isoformat()
    return [row for row in rows if first <= row["key"] <= last]
