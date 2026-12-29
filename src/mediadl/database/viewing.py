"""Content-level evidence in the archive writer's existing transaction.

Opening receipts remain in playback_runs. Content has one bounded union;
unknown/truncated evidence never masquerades as repeated or completed video.
No paths, original URLs or titles are persisted here.
"""

from __future__ import annotations

import json
import sqlite3
from typing import Any

from mediadl.core.coverage import union_intervals

MAX_CONTENT_INTERVALS = 4096
CONTENT_METRICS = ("sources", "covered", "repeated", "completions", "returned",
                   "unknown_media", "limited_sources")


def create_viewing_schema(conn: sqlite3.Connection) -> None:
    """Caller owns migration/rollback; no historical identity is guessed."""
    conn.execute("""CREATE TABLE IF NOT EXISTS viewing_content(
        id TEXT PRIMARY KEY,duration REAL NOT NULL,intervals TEXT NOT NULL,
        covered REAL NOT NULL,limited INTEGER NOT NULL,openings INTEGER NOT NULL,
        completed INTEGER NOT NULL,final INTEGER NOT NULL)""")
    conn.execute("""CREATE TABLE IF NOT EXISTS viewing_totals(
        metric TEXT PRIMARY KEY,value REAL NOT NULL)""")


def _increment(conn: sqlite3.Connection, metric: str, value: float) -> None:
    if value:
        conn.execute("""INSERT INTO viewing_totals VALUES(?,?)
            ON CONFLICT(metric) DO UPDATE SET value=value+excluded.value""", (metric, value))


def viewing_snapshot(conn: sqlite3.Connection) -> dict[str, float]:
    values = dict(conn.execute("SELECT metric,value FROM viewing_totals"))
    return {key: values.get(key, 0.0) for key in CONTENT_METRICS}


def viewing_achievement_counters(conn: sqlite3.Connection) -> dict[str, float]:
    """Read the compact totals, never scan every content row on a batch."""
    values = dict(conn.execute("SELECT metric,value FROM viewing_totals"))
    return {"unique_completed": values.get("completions", 0.0),
            "longest_opening": values.get("longest_opening", 0.0)}


def apply_viewing(conn: sqlite3.Connection, item: dict[str, Any], previous: dict[str, Any]) -> None:
    """Called only after the archive validates the immutable opening receipt."""
    if item["started"] and item["watched"] > 0:
        conn.execute("""INSERT INTO viewing_totals VALUES('longest_opening',?)
            ON CONFLICT(metric) DO UPDATE SET value=max(value,excluded.value)""", (item["watched"],))
    media_delta = item["media"] - previous.get("media", 0)
    content = item.get("content_id", "")
    if not content:
        _increment(conn, "unknown_media", media_delta)
        return
    if not item["started"] or item["watched"] <= 0:
        return
    row = conn.execute("SELECT * FROM viewing_content WHERE id=?", (content,)).fetchone()
    duration = max(item["duration"], row[1] if row else 0)
    prior_intervals = json.loads(row[2]) if row else []
    # At most 4096+512 intervals enter one sort; no per-tick SQL or full-file I/O.
    merged = union_intervals(prior_intervals, item["intervals"])
    limited = bool((row and row[4]) or item["coverage_limited"] or len(merged) > MAX_CONTENT_INTERVALS)
    if len(merged) > MAX_CONTENT_INTERVALS:
        merged = prior_intervals  # Retain a proven lower bound, never bridge holes.
    covered = sum(end - start for start, end in merged)
    added = max(0.0, covered - (row[3] if row else 0))
    opening_delta = int(not previous.get("started", 0))
    openings = (row[5] if row else 0) + opening_delta
    final = bool(item.get("final", False) or (row and row[7]))
    completed = bool((row and row[6]) or (
        final and not limited and duration > 0 and covered >= duration * 0.9))
    if row is None:
        _increment(conn, "sources", 1)
    if openings >= 2 and (row is None or row[5] < 2):
        _increment(conn, "returned", 1)
    if completed and (row is None or not row[6]):
        _increment(conn, "completions", 1)
    if limited and (row is None or not row[4]):
        _increment(conn, "limited_sources", 1)
    _increment(conn, "covered", added)
    if limited:
        _increment(conn, "unknown_media", media_delta)
    else:
        _increment(conn, "repeated", max(0.0, media_delta - added))
    conn.execute("""INSERT INTO viewing_content VALUES(?,?,?,?,?,?,?,?) ON CONFLICT(id)
        DO UPDATE SET duration=excluded.duration,intervals=excluded.intervals,
        covered=excluded.covered,limited=excluded.limited,openings=excluded.openings,
        completed=excluded.completed,final=excluded.final""",
                 (content, duration, json.dumps(merged, separators=(",", ":")), covered,
                  int(limited), openings, int(completed), int(final)))
