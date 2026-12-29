"""Idempotent own-room aggregates in the existing archive transaction."""

from __future__ import annotations

import json
import sqlite3
from typing import Any

from mediadl.core.room_statistics import ROOM_COUNTERS

_DIMENSIONS = {
    "role_ms": frozenset({"host", "controller", "member"}),
    "commands": frozenset({"play", "pause", "seek", "NEXT", "BUFFER_OVERRIDE"}),
    "events": frozenset({"create", "join", "leave", "disconnect", "control", "next",
                          "queue_add", "continue", "role_transfer", "pause", "barrier_start"}),
    "pause_reasons": frozenset({"manual", "newcomer", "seek", "buffer", "disconnect", "sleep", "handoff"}),
    "own_population_ms": frozenset(str(number) for number in range(1, 11)),
}


def create_room_schema(conn: sqlite3.Connection) -> None:
    conn.execute("""CREATE TABLE IF NOT EXISTS room_summary_receipts(
        server TEXT NOT NULL,scope TEXT NOT NULL,epoch TEXT NOT NULL,sequence INTEGER NOT NULL,
        data TEXT NOT NULL,PRIMARY KEY(server,scope,epoch))""")
    conn.execute("""CREATE TABLE IF NOT EXISTS room_scope_counters(
        server TEXT NOT NULL,scope TEXT NOT NULL,metric TEXT NOT NULL,value INTEGER NOT NULL,
        PRIMARY KEY(server,scope,metric))""")
    conn.execute("""CREATE TABLE IF NOT EXISTS room_statistics_totals(
        metric TEXT PRIMARY KEY,value INTEGER NOT NULL)""")


def _set_max(conn: sqlite3.Connection, server: str, scope: str, metric: str, value: int) -> None:
    old = conn.execute("SELECT value FROM room_scope_counters WHERE server=? AND scope=? AND metric=?",
                       (server, scope, metric)).fetchone()
    difference = max(0, value - (old[0] if old else 0))
    if not difference and old is not None:
        return
    conn.execute("""INSERT INTO room_scope_counters VALUES(?,?,?,?) ON CONFLICT(server,scope,metric)
        DO UPDATE SET value=excluded.value""", (server, scope, metric, value))
    conn.execute("""INSERT INTO room_statistics_totals VALUES(?,?) ON CONFLICT(metric)
        DO UPDATE SET value=value+excluded.value""", (metric, difference))


def _maximum(conn: sqlite3.Connection, metric: str, value: int) -> None:
    conn.execute("""INSERT INTO room_statistics_totals VALUES(?,?) ON CONFLICT(metric)
        DO UPDATE SET value=max(value,excluded.value)""", (metric, value))


def apply_room_summary(conn: sqlite3.Connection, summary: dict[str, Any]) -> bool:
    """A cumulative scope is never added again after retry, reorder or epoch change.

    Epoch distinguishes sequence resets. Scope counters retain their maximum
    across epochs, so restoring an older server database cannot erase or replay
    already earned time. Gauges and percentile distributions are stored in the
    receipt, never summed. Room-wide counters deliberately do not enter own totals.
    """
    server, scope, epoch = (summary[name] for name in ("server_id", "scope_id", "epoch"))
    prior = conn.execute("""SELECT sequence,data FROM room_summary_receipts
        WHERE server=? AND scope=? AND epoch=?""", (server, scope, epoch)).fetchone()
    if prior and prior[0] >= summary["sequence"]:
        return False
    if prior:
        previous = json.loads(prior[1])
        if any(summary[name] < previous[name] for name in ROOM_COUNTERS):
            return False
        for name, labels in _DIMENSIONS.items():
            if any(summary[name].get(key, 0) < number for key, number in previous[name].items() if key in labels):
                return False
    candidates = {name: summary[name] for name in ROOM_COUNTERS}
    for dimension, labels in _DIMENSIONS.items():
        candidates.update({dimension + ":" + label: value for label, value in summary[dimension].items() if label in labels})
    candidates["hosted_sessions"] = int(summary["hosted_shared_ms"] >= 20 * 60_000)
    maxima = {"population_ge_" + str(size) + "_max_ms": sum(
        summary["own_population_ms"].get(str(number), 0) for number in range(size, 11)
    ) for size in (3, 5, 10)}
    maxima["hosted_shared_max_ms"] = summary["hosted_shared_ms"]
    if any(type(value) is not int or not 0 <= value < 2**63
           for value in (*candidates.values(), *maxima.values())):
        return False
    for metric, value in candidates.items():
        old = conn.execute("SELECT value FROM room_scope_counters WHERE server=? AND scope=? AND metric=?",
                           (server, scope, metric)).fetchone()
        total = conn.execute("SELECT value FROM room_statistics_totals WHERE metric=?", (metric,)).fetchone()
        if max(0, value - (old[0] if old else 0)) > (2**63 - 1) - (total[0] if total else 0):
            return False  # Reject before related writes; never promote exact totals to a lossy SQLite REAL.
    for name in ROOM_COUNTERS:
        _set_max(conn, server, scope, name, summary[name])
    for dimension, labels in _DIMENSIONS.items():
        for label, value in summary[dimension].items():
            # Unexpected future labels remain in the bounded raw receipt;
            # they cannot create an unbounded aggregate metric namespace.
            if label in labels:
                _set_max(conn, server, scope, dimension + ":" + label, value)
    for metric, value in maxima.items():
        _maximum(conn, metric, value)
    _set_max(conn, server, scope, "hosted_sessions", int(summary["hosted_shared_ms"] >= 20 * 60_000))
    conn.execute("""INSERT INTO room_summary_receipts VALUES(?,?,?,?,?)
        ON CONFLICT(server,scope,epoch) DO UPDATE SET sequence=excluded.sequence,data=excluded.data""",
                 (server, scope, epoch, summary["sequence"], json.dumps(summary, separators=(",", ":"))))
    return True


def room_achievement_counters(conn: sqlite3.Connection) -> dict[str, int]:
    return {"confirmed_" + name: value for name, value in conn.execute(
        "SELECT metric,value FROM room_statistics_totals")}


def room_statistics_snapshot(conn: sqlite3.Connection) -> dict[str, Any]:
    """Small aggregates only; history stays on disk and reads stay in its owner."""
    return {
        "counters": dict(conn.execute("SELECT metric,value FROM room_statistics_totals")),
        "scopes": conn.execute("SELECT count(*) FROM (SELECT server,scope FROM room_summary_receipts GROUP BY server,scope)").fetchone()[0],
        "coverage": "consented_confirmed_intervals_only",
        "unknown_is_zero": False,
    }
