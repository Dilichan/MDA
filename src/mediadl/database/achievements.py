"""Achievement ledger shared by the two existing SQLite owners.

The caller owns the transaction. Downloads and playback have disjoint IDs;
neither snapshots nor the GUI write awards. Earned rows are immutable.
"""

from __future__ import annotations

import json
import sqlite3
from typing import Any

from mediadl.core import achievements

_COLUMNS = "id,scope,condition_version,definition,progress,earned,earned_at,evidence,inferred"
_CONFLICT = """ ON CONFLICT(id) DO UPDATE SET
    condition_version=excluded.condition_version,definition=excluded.definition,
    progress=CASE WHEN condition_version=excluded.condition_version
        THEN max(progress,excluded.progress) ELSE excluded.progress END,
    earned=excluded.earned,earned_at=excluded.earned_at,
    evidence=excluded.evidence,inferred=excluded.inferred
    WHERE earned=0 AND (condition_version!=excluded.condition_version
        OR definition!=excluded.definition OR progress<excluded.progress OR excluded.earned=1)"""
_TOTALS = """SELECT coalesce(sum(count),0) AS downloads,coalesce(sum(bytes),0) AS bytes,
    coalesce(sum(duration),0) AS duration,coalesce(sum(audio),0) AS audio
    FROM statistics_downloads"""


def create_schema(conn: sqlite3.Connection) -> None:
    conn.execute("""CREATE TABLE IF NOT EXISTS statistics_achievements(
        id TEXT PRIMARY KEY,scope TEXT NOT NULL,condition_version INTEGER NOT NULL,
        definition TEXT NOT NULL,progress REAL NOT NULL CHECK(progress>=0 AND progress<=1),
        earned INTEGER NOT NULL CHECK(earned IN (0,1)),earned_at TEXT,
        evidence TEXT NOT NULL,inferred INTEGER NOT NULL CHECK(inferred IN (0,1)))""")
    conn.execute("""CREATE TABLE IF NOT EXISTS statistics_achievement_notifications(
        id TEXT PRIMARY KEY,scope TEXT NOT NULL,acknowledged INTEGER NOT NULL DEFAULT 0,
        created TEXT NOT NULL)""")
    for action, condition in (("INSERT", "NEW.earned=1"),
                              ("UPDATE", "NEW.earned=1 AND OLD.earned=0")):
        conn.execute(f"""CREATE TRIGGER IF NOT EXISTS achievement_notice_{action.lower()}
            AFTER {action} ON statistics_achievements
            WHEN {condition} AND NEW.inferred=0
            BEGIN INSERT OR IGNORE INTO statistics_achievement_notifications(id,scope,created)
                VALUES(NEW.id,NEW.scope,strftime('%Y-%m-%dT%H:%M:%fZ','now')); END""")


def download_totals(conn: sqlite3.Connection) -> dict[str, float]:
    row = conn.execute(_TOTALS).fetchone()
    return dict(zip(("downloads", "bytes", "duration", "audio"), row, strict=True))


def sync_achievements(conn: sqlite3.Connection, scope: str, counters: dict[str, float], *,
                      event_id: str = "", inferred: bool = False) -> list[str]:
    counters = achievements.counters_with_derived(counters)
    earned_before = {row[0] for row in conn.execute(
        "SELECT id FROM statistics_achievements WHERE scope=? AND earned=1", (scope,))}
    rows = []
    for item in achievements.DEFINITIONS:
        if item.scope != scope:
            continue
        try:
            progress, values = achievements.evaluate(item, counters)
        except ValueError:
            continue
        earned = progress >= 1
        evidence = {"counters": values, "event_id": event_id}
        rows.append((item.id, scope, item.condition_version, json.dumps(item.definition(), ensure_ascii=False),
                     progress, int(earned), json.dumps(evidence), int(inferred)))
    # SQLite supplies one UTC transaction time. Historical backfill cannot
    # invent the actual moment at which an old counter crossed its threshold.
    conn.executemany(f"""INSERT INTO statistics_achievements({_COLUMNS})
        VALUES(?,?,?,?,?,?,CASE WHEN ?=1 AND ?=0 THEN strftime('%Y-%m-%dT%H:%M:%fZ','now') END,?,?)"""
        + _CONFLICT,
        [(identity, source, version, definition, progress, earned, earned, inferred, evidence, inferred)
         for identity, source, version, definition, progress, earned, evidence, inferred in rows])
    return [row[0] for row in rows if row[5] and row[0] not in earned_before and not inferred]


def pending_notifications(conn: sqlite3.Connection, limit: int = 20) -> list[dict[str, Any]]:
    """Only newly earned, unacknowledged rows. Reading never creates awards."""
    rows = conn.execute("""SELECT a.id,a.scope,a.definition,a.earned_at FROM statistics_achievements a
        JOIN statistics_achievement_notifications n ON n.id=a.id
        WHERE n.acknowledged=0 AND a.earned=1 ORDER BY n.created,n.id LIMIT ?""", (limit,))
    result = []
    for identity, scope, definition, earned_at in rows:
        item = json.loads(definition)
        result.append({"id": identity, "scope": scope, "title": item["title"],
                       "hint": item["hint"], "hidden": item["hidden"], "earned_at": earned_at})
    return result


def acknowledge_notification(conn: sqlite3.Connection, identity: str) -> None:
    conn.execute("UPDATE statistics_achievement_notifications SET acknowledged=1 WHERE id=?", (identity,))


def read_achievements(conn: sqlite3.Connection, scope: str | None = None) -> list[dict[str, Any]]:
    sql = f"SELECT {_COLUMNS} FROM statistics_achievements"
    rows = conn.execute(sql + (" WHERE scope=?" if scope else ""), (scope,) if scope else ())
    result = []
    for row in rows:
        item = dict(zip(_COLUMNS.split(","), row, strict=True))
        item["definition"] = json.loads(item["definition"])
        item["evidence"] = json.loads(item["evidence"])
        item["earned"] = bool(item["earned"])
        item["inferred"] = bool(item["inferred"])
        result.append(item)
    return result


def _literal(value: object) -> str:
    # Only versioned application definitions are embedded in trigger DDL.
    return "'" + str(value).replace("'", "''") + "'"


def install_download_triggers(conn: sqlite3.Connection) -> None:
    """Count history-trigger and raw SQL updates in their original transaction.

    A changed download condition requires a schema migration to reinstall
    these triggers. There is no Python callback/UDF tied to one connection.
    """
    statements = []
    for item in achievements.DEFINITIONS:
        if item.scope != "downloads":
            continue
        # This scope deliberately has only the four durable history totals.
        if any(key not in {"downloads", "bytes", "duration", "audio"} for key, _ in item.goals):
            raise ValueError("Unsupported download achievement counter")
        terms = [f"max(0.0,{key})/{float(threshold)!r}" for key, threshold in item.goals]
        progress = "min(1.0," + ",".join(terms) + ")"
        earned = f"({progress}>=1)"
        template = '{"counters":{' + ",".join(f'"{key}":%g' for key, _ in item.goals) + '},"event_id":"history"}'
        evidence = "printf(" + _literal(template) + "," + ",".join(key for key, _ in item.goals) + ")"
        values = [ _literal(item.id), _literal(item.scope), str(item.condition_version),
                  _literal(json.dumps(item.definition(), ensure_ascii=False)), progress, earned,
                  f"CASE WHEN {earned} THEN strftime('%Y-%m-%dT%H:%M:%fZ','now') END", evidence, "0"]
        statements.append(f"INSERT INTO statistics_achievements({_COLUMNS}) SELECT "
                          + ",".join(values) + f" FROM ({_TOTALS}) WHERE 1" + _CONFLICT + ";")
    for event in ("INSERT", "UPDATE"):
        name = "statistics_awards_" + event.lower()
        conn.execute(f"DROP TRIGGER IF EXISTS {name}")
        conn.execute(f"CREATE TRIGGER {name} AFTER {event} ON statistics_downloads BEGIN "
                     + " ".join(statements) + " END")
