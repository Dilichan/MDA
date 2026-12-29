"""Own-server evidence in the archive writer's existing transaction.

Rolling SSH reads are observations of cumulative daily rows, not new events.
Only positive extensions of a retained row contribute to its cached aggregate.
Restore cannot erase already observed data; an incomparable row leaves a gap.
"""

from __future__ import annotations

import json
import math
import sqlite3
from typing import Any

_LIFETIME = ("viewer_ms", "shared_ms", "rooms_with_shared_play")


def create_owner_schema(conn: sqlite3.Connection) -> None:
    conn.execute("""CREATE TABLE IF NOT EXISTS owner_statistics_sources(
        server TEXT PRIMARY KEY,owner TEXT NOT NULL,epoch TEXT NOT NULL,sequence INTEGER NOT NULL,
        captured TEXT NOT NULL,data TEXT NOT NULL,restore_gaps INTEGER NOT NULL DEFAULT 0)""")
    conn.execute("""CREATE TABLE IF NOT EXISTS owner_statistics_receipts(
        id INTEGER PRIMARY KEY,server TEXT NOT NULL,epoch TEXT NOT NULL,sequence INTEGER NOT NULL,
        UNIQUE(server,epoch))""")
    conn.execute("""CREATE TABLE IF NOT EXISTS owner_statistics_lifetime(
        server TEXT NOT NULL,metric TEXT NOT NULL,value INTEGER NOT NULL,PRIMARY KEY(server,metric))""")
    conn.execute("""CREATE TABLE IF NOT EXISTS owner_statistics_days(
        server TEXT NOT NULL,day TEXT NOT NULL,metric TEXT NOT NULL,label TEXT NOT NULL,
        value REAL NOT NULL,count INTEGER NOT NULL,minimum REAL,maximum REAL,histogram TEXT,
        PRIMARY KEY(server,day,metric,label))""")
    conn.execute("""CREATE TABLE IF NOT EXISTS owner_statistics_metrics(
        server TEXT NOT NULL,metric TEXT NOT NULL,label TEXT NOT NULL,value REAL NOT NULL,
        count INTEGER NOT NULL,minimum REAL,maximum REAL,PRIMARY KEY(server,metric,label))""")


def _max(conn: sqlite3.Connection, server: str, metric: str, value: int) -> None:
    conn.execute("""INSERT INTO owner_statistics_lifetime VALUES(?,?,?)
        ON CONFLICT(server,metric) DO UPDATE SET value=max(value,excluded.value)""", (server, metric, value))


def apply_owner_snapshot(conn: sqlite3.Connection, snapshot: dict[str, Any]) -> bool:
    """A validated, locally SSH-authenticated snapshot; caller owns COMMIT."""
    history = snapshot["analytics"]
    server, epoch, sequence = (history[key] for key in ("server_id", "epoch", "sequence"))
    receipt = conn.execute("""SELECT id,sequence FROM owner_statistics_receipts
        WHERE server=? AND epoch=?""", (server, epoch)).fetchone()
    latest = conn.execute("""SELECT epoch,sequence,captured,data FROM owner_statistics_sources
        WHERE server=?""", (server,)).fetchone()
    if receipt and sequence < receipt[1]:
        return False
    if latest and latest[0] != epoch and receipt:
        newer = conn.execute("SELECT id FROM owner_statistics_receipts WHERE server=? AND epoch=?",
                             (server, latest[0])).fetchone()
        if newer and receipt[0] < newer[0]:
            return False  # An already known previous epoch is a delayed callback.
    duplicate = bool(receipt and sequence == receipt[1])
    if duplicate and latest and snapshot["captured_utc"] < latest[2]:
        return False
    if latest and latest[0] == epoch:
        previous = json.loads(latest[3])["analytics"]
        if any(history[key] < previous[key] or (duplicate and history[key] != previous[key])
               for key in _LIFETIME):
            return False
    changes: list[tuple[dict[str, Any], float, int]] = []
    projected: dict[tuple[str, str], tuple[float, int]] = {}
    gap = int(bool(latest and latest[0] != epoch and sequence < latest[1]))
    if not duplicate:
        for row in history["daily_dimensions"]:
            old = conn.execute("""SELECT value,count FROM owner_statistics_days
                WHERE server=? AND day=? AND metric=? AND label=?""",
                (server, row["day"], row["metric"], row["label"])).fetchone()
            if old and (row["value"] < old[0] or row["count"] < old[1]):
                gap = 1
                continue
            difference = row["value"] - (old[0] if old else 0)
            count = row["count"] - (old[1] if old else 0)
            key = row["metric"], row["label"]
            if key not in projected:
                aggregate = conn.execute("""SELECT value,count FROM owner_statistics_metrics
                    WHERE server=? AND metric=? AND label=?""", (server, *key)).fetchone()
                projected[key] = (aggregate[0], aggregate[1]) if aggregate else (0.0, 0)
            value, samples = projected[key]
            # Reject the complete observation before any related mutation.
            # SQLite INTEGER must not turn exact sample counts into REAL.
            if samples + count >= 2**63 or not math.isfinite(value + difference):
                return False
            projected[key] = value + difference, samples + count
            changes.append((row, difference, count))
    for row, difference, count in changes:
        conn.execute("""INSERT INTO owner_statistics_days VALUES(?,?,?,?,?,?,?,?,?)
            ON CONFLICT(server,day,metric,label) DO UPDATE SET value=excluded.value,
            count=excluded.count,minimum=excluded.minimum,maximum=excluded.maximum,histogram=excluded.histogram""",
            (server, row["day"], row["metric"], row["label"], row["value"], row["count"],
             row["minimum"], row["maximum"], json.dumps(row.get("histogram"), separators=(",", ":"))))
        conn.execute("""INSERT INTO owner_statistics_metrics VALUES(?,?,?,?,?,?,?)
            ON CONFLICT(server,metric,label) DO UPDATE SET value=value+excluded.value,
            count=count+excluded.count,
            minimum=CASE WHEN minimum IS NULL THEN excluded.minimum
                         WHEN excluded.minimum IS NULL THEN minimum ELSE min(minimum,excluded.minimum) END,
            maximum=CASE WHEN maximum IS NULL THEN excluded.maximum
                         WHEN excluded.maximum IS NULL THEN maximum ELSE max(maximum,excluded.maximum) END""",
            (server, row["metric"], row["label"], difference, count, row["minimum"], row["maximum"]))
    for metric in _LIFETIME:
        _max(conn, server, metric, history[metric])
    uploads = conn.execute("""SELECT value,count FROM owner_statistics_metrics
        WHERE server=? AND metric='uploads_committed' AND label=''""", (server,)).fetchone()
    if uploads and uploads[0] == uploads[1] and uploads[0] == int(uploads[0]):
        _max(conn, server, "uploads_committed", int(uploads[0]))
    probe = snapshot.get("external_probe", {})
    if (snapshot["active_state"] == "active" and snapshot.get("pid")
            and probe.get("outcome") == "success" and probe.get("local_ready") is True
            and probe.get("server_id") == server):
        _max(conn, server, "external_ready", 1)
    conn.execute("""INSERT INTO owner_statistics_receipts(server,epoch,sequence) VALUES(?,?,?)
        ON CONFLICT(server,epoch) DO UPDATE SET sequence=excluded.sequence""", (server, epoch, sequence))
    # Daily rows have their own durable store; do not duplicate them in the
    # latest gauge snapshot. Lifetime counters above are never read as gauges.
    stored = {**snapshot, "analytics": {key: value for key, value in history.items()
                                       if key not in {"daily", "daily_dimensions"}}}
    conn.execute("""INSERT INTO owner_statistics_sources VALUES(?,?,?,?,?,?,?)
        ON CONFLICT(server) DO UPDATE SET owner=excluded.owner,epoch=excluded.epoch,
        sequence=excluded.sequence,captured=excluded.captured,data=excluded.data,
        restore_gaps=restore_gaps+excluded.restore_gaps""",
        (server, snapshot["owner_identity"], epoch, sequence, snapshot["captured_utc"],
         json.dumps(stored, separators=(",", ":"), allow_nan=False), gap))
    return True


def owner_achievement_counters(conn: sqlite3.Connection) -> dict[str, int]:
    result: dict[str, int] = {}
    for metric, value in conn.execute("SELECT metric,value FROM owner_statistics_lifetime"):
        name = "owner_" + metric
        if metric in {"viewer_ms", "shared_ms"}:
            result[name] = max(result.get(name, 0), value)
        else:
            result[name] = result.get(name, 0) + value
    return result


def owner_statistics_snapshot(conn: sqlite3.Connection) -> dict[str, Any]:
    """Bounded gauge details and cached aggregates, only in dashboard workers."""
    counters: dict[str, int] = {}
    for metric, value in conn.execute("SELECT metric,value FROM owner_statistics_lifetime"):
        counters[metric] = counters.get(metric, 0) + value
    result: dict[str, Any] = {"servers": [], "counters": counters, "servers_truncated": False}
    used = 0
    for server, owner, captured, raw, gaps, ordinal in conn.execute("""SELECT server,owner,captured,data,restore_gaps,rowid
            FROM owner_statistics_sources ORDER BY captured DESC LIMIT 101"""):
        size = len(raw.encode("utf-8"))
        if len(result["servers"]) >= 100 or (used and used + size > 1024 * 1024):
            result["servers_truncated"] = True
            break
        used += size
        metrics = [{"metric": row[0], "label": row[1], "value": row[2], "count": row[3],
                    "minimum": row[4], "maximum": row[5]} for row in conn.execute("""SELECT
            metric,label,value,count,minimum,maximum FROM owner_statistics_metrics
            WHERE server=? ORDER BY metric,label LIMIT 512""", (server,))]
        result["servers"].append({"id": server, "label": "Сохранённый сервер " + str(ordinal),
            "owner_identity": owner, "captured_utc": captured,
            "snapshot": json.loads(raw), "lifetime": dict(conn.execute(
                "SELECT metric,value FROM owner_statistics_lifetime WHERE server=?", (server,))),
            "metrics": metrics, "observed_days": conn.execute("""SELECT count(*) FROM
                owner_statistics_days WHERE server=? AND metric='uptime_seconds' AND label=''""", (server,)).fetchone()[0],
            "coverage": {"restore_gaps": gaps, "unknown_is_zero": False}})
    return result
