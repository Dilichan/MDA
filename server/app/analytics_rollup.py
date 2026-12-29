"""Bounded late-arrival window and durable motion rollups (SQLite actor only)."""

from __future__ import annotations

import itertools
import math
import sqlite3
from collections import defaultdict
from typing import Any

LATE_WINDOW_MS = 120_000
COVERAGE_RESOLUTION_MS = 10
CHUNK_BITS = 8192


def create_schema(db: sqlite3.Connection) -> None:
    db.executescript("""
        CREATE TABLE IF NOT EXISTS room_watermarks(room TEXT PRIMARY KEY,cursor REAL);
        CREATE TABLE IF NOT EXISTS interval_rollups(room TEXT,peer TEXT,name TEXT,value REAL,
            PRIMARY KEY(room,peer,name));
        CREATE TABLE IF NOT EXISTS source_rollups(room TEXT,source TEXT,shared_ms REAL,
            PRIMARY KEY(room,source));
        CREATE TABLE IF NOT EXISTS item_rollups(room TEXT,item TEXT,shared_ms REAL,viewer_ms REAL,
            PRIMARY KEY(room,item));
        CREATE TABLE IF NOT EXISTS pair_rollups(room TEXT,peer TEXT,other TEXT,
            own_alias TEXT,other_alias TEXT,shared_ms REAL,
            PRIMARY KEY(room,peer,other,own_alias,other_alias));
        CREATE TABLE IF NOT EXISTS pair_source_rollups(room TEXT,source TEXT,peer TEXT,other TEXT,shared_ms REAL,
            PRIMARY KEY(room,source,peer,other));
        CREATE TABLE IF NOT EXISTS source_progress(room TEXT,peer TEXT,source TEXT,
            duration REAL,final INTEGER,covered_ms INTEGER,pseudo TEXT,
            PRIMARY KEY(room,peer,source));
        CREATE INDEX IF NOT EXISTS progress_source ON source_progress(room,source,final);
        CREATE INDEX IF NOT EXISTS pairs_other ON pair_rollups(room,other);
        CREATE INDEX IF NOT EXISTS queue_owner ON queue_items(room,owner,promoted);
        CREATE TABLE IF NOT EXISTS coverage_chunks(room TEXT,peer TEXT,source TEXT,
            chunk INTEGER,bits BLOB,PRIMARY KEY(room,peer,source,chunk));
        CREATE INDEX IF NOT EXISTS intervals_recent ON intervals(room,end,start);
        CREATE TEMP TABLE IF NOT EXISTS recent_sources(source TEXT PRIMARY KEY,shared_ms REAL);
        CREATE TEMP TABLE IF NOT EXISTS recent_items(item TEXT PRIMARY KEY,shared_ms REAL,viewer_ms REAL);
    """)
    columns = {row[1] for row in db.execute("PRAGMA table_info(intervals)")}
    if "item" not in columns:
        db.execute("ALTER TABLE intervals ADD COLUMN item TEXT NOT NULL DEFAULT ''")
    columns = {row[1] for row in db.execute("PRAGMA table_info(queue_items)")}
    for name in ("pseudo", "kind"):
        if name not in columns:
            db.execute("ALTER TABLE queue_items ADD COLUMN " + name + " TEXT NOT NULL DEFAULT ''")


def coverage(db: sqlite3.Connection, room: str, peer: str, source: str,
             pseudo: str, report: dict[str, Any]) -> None:
    """Sparse fully-covered 10ms bins, with a fixed 1KiB working chunk.

    Quantization is a conservative lower bound. Gaps are never filled by
    rounding, and unknown/seeked media is never allocated as watched space.
    """
    left = math.ceil(report["media_start"] * 1000 / COVERAGE_RESOLUTION_MS)
    right = math.floor(report["media_end"] * 1000 / COVERAGE_RESOLUTION_MS)
    added = 0
    if right > left:
        for index in range(left // CHUNK_BITS, (right - 1) // CHUNK_BITS + 1):
            row = db.execute("SELECT bits FROM coverage_chunks WHERE room=? AND peer=? AND source=? AND chunk=?",
                             (room, peer, source, index)).fetchone()
            before = int.from_bytes(row[0], "little") if row else 0
            start = max(left, index * CHUNK_BITS) - index * CHUNK_BITS
            end = min(right, (index + 1) * CHUNK_BITS) - index * CHUNK_BITS
            after = before | (((1 << (end - start)) - 1) << start)
            added += (after ^ before).bit_count() * COVERAGE_RESOLUTION_MS
            if after != before:
                db.execute("INSERT OR REPLACE INTO coverage_chunks VALUES(?,?,?,?,?)",
                    (room, peer, source, index, after.to_bytes(CHUNK_BITS // 8, "little")))
    db.execute("""INSERT INTO source_progress VALUES(?,?,?,?,?,?,?)
        ON CONFLICT(room,peer,source) DO UPDATE SET
        duration=max(coalesce(duration,0),coalesce(excluded.duration,0)),
        final=max(final,excluded.final),covered_ms=covered_ms+excluded.covered_ms,
        pseudo=CASE WHEN excluded.pseudo!='' THEN excluded.pseudo ELSE pseudo END""",
        (room, peer, source, report["duration_seconds"], int(report["final"]), added, pseudo))
    db.execute("""INSERT INTO member_totals VALUES(?,?,'reports',1)
        ON CONFLICT(room,peer,name) DO UPDATE SET value=value+1""", (room, peer))


def sweep(rows: list[sqlite3.Row], after: float, before: float = math.inf) -> tuple:
    totals: dict[tuple[str, str], float] = defaultdict(float)
    sources: dict[str, float] = defaultdict(float)
    items: dict[str, list[float]] = defaultdict(lambda: [0.0, 0.0])
    pairs: dict[tuple[str, str, str, str], float] = defaultdict(float)
    pair_sources: dict[tuple[str, str, str], float] = defaultdict(float)
    groups: dict[tuple, list] = defaultdict(list)
    for row in rows:
        start, end = max(after, row["start"]), min(before, row["end"])
        if end <= start:
            continue
        elapsed = end - start
        fraction = elapsed / (row["end"] - row["start"])
        totals[(row["peer"], "active_ms")] += elapsed
        totals[("", "viewer_ms")] += elapsed
        for name, column in (("sync_observed_ms", "observed"), ("sync_in_budget_ms", "in_budget"),
                             ("rebuffer_ms", "rebuffer")):
            totals[(row["peer"], name)] += row[column] * fraction
        totals[(row["peer"], "clock_unknown_ms")] += 2 * row["uncertainty"] * fraction
        groups[(row["source"], row["revision"], row["playback"], row["item"])].append((start, end, row["peer"], row["pseudo"]))
    for (source, _revision, _playback, item), spans in groups.items():
        points: dict[float, list] = defaultdict(list)
        for start, end, peer, pseudo in spans:
            points[start].append((peer, pseudo, 1))
            points[end].append((peer, pseudo, -1))
        active: dict[str, tuple[str, int]] = {}
        previous = None
        for at, changes in sorted(points.items()):
            playing = {peer: alias for peer, (alias, count) in active.items() if count > 0}
            if previous is not None and at > previous and playing:
                elapsed = at - previous
                number = len(playing)
                totals[("", "population:" + str(number))] += elapsed
                if item:
                    items[item][1] += number * elapsed
                for member in playing:
                    totals[(member, "population:" + str(number))] += elapsed
                if number >= 2:
                    totals[("", "shared_ms")] += elapsed
                    sources[source] += elapsed
                    if item:
                        items[item][0] += elapsed
                    for member in playing:
                        totals[(member, "together_ms")] += elapsed
                    for first, second in itertools.combinations(sorted(playing), 2):
                        pair_sources[(source, first, second)] += elapsed
                        if playing[first] and playing[second] and playing[first] != playing[second]:
                            pairs[(first, second, playing[first], playing[second])] += elapsed
            for member, alias, change in changes:
                current = active.get(member, (alias, 0))
                active[member] = (alias, current[1] + change)
            previous = at
    return totals, sources, items, pairs, pair_sources


def fold(db: sqlite3.Connection, room: str, cutoff: float) -> None:
    row = db.execute("SELECT cursor FROM room_watermarks WHERE room=?", (room,)).fetchone()
    previous = row[0] if row else 0
    if cutoff <= previous:
        return
    rows = list(db.execute("SELECT * FROM intervals WHERE room=? AND start<? AND end>?",
                           (room, cutoff, previous)))
    totals, sources, items, pairs, pair_sources = sweep(rows, previous, cutoff)
    for (peer, name), value in totals.items():
        db.execute("""INSERT INTO interval_rollups VALUES(?,?,?,?)
            ON CONFLICT(room,peer,name) DO UPDATE SET value=value+excluded.value""", (room, peer, name, value))
    for source, value in sources.items():
        db.execute("""INSERT INTO source_rollups VALUES(?,?,?)
            ON CONFLICT(room,source) DO UPDATE SET shared_ms=shared_ms+excluded.shared_ms""", (room, source, value))
    for item, (shared, viewer) in items.items():
        db.execute("""INSERT INTO item_rollups VALUES(?,?,?,?)
            ON CONFLICT(room,item) DO UPDATE SET shared_ms=shared_ms+excluded.shared_ms,
            viewer_ms=viewer_ms+excluded.viewer_ms""", (room, item, shared, viewer))
    for (peer, other, alias, other_alias), value in pairs.items():
        db.execute("""INSERT INTO pair_rollups VALUES(?,?,?,?,?,?)
            ON CONFLICT(room,peer,other,own_alias,other_alias)
            DO UPDATE SET shared_ms=shared_ms+excluded.shared_ms""", (room, peer, other, alias, other_alias, value))
    for (source, peer, other), value in pair_sources.items():
        db.execute("""INSERT INTO pair_source_rollups VALUES(?,?,?,?,?)
            ON CONFLICT(room,source,peer,other) DO UPDATE SET shared_ms=shared_ms+excluded.shared_ms""",
            (room, source, peer, other, value))
    db.execute("DELETE FROM intervals WHERE room=? AND end<=?", (room, cutoff))
    db.execute("INSERT OR REPLACE INTO room_watermarks VALUES(?,?)", (room, cutoff))


def summary(db: sqlite3.Connection, room: str, peer: str, opaque: Any) -> dict[str, Any]:
    cursor_row = db.execute("SELECT cursor FROM room_watermarks WHERE room=?", (room,)).fetchone()
    cursor = cursor_row[0] if cursor_row else 0
    rows = list(db.execute("SELECT * FROM intervals WHERE room=?", (room,)))
    totals, sources, items, pairs, pair_sources = sweep(rows, cursor)
    for row in db.execute("SELECT peer,name,value FROM interval_rollups WHERE room=? AND peer IN ('',?)", (room, peer)):
        totals[(row["peer"], row["name"])] += row["value"]
    db.execute("DELETE FROM recent_sources")
    db.executemany("INSERT INTO recent_sources VALUES(?,?)", sources.items())
    db.execute("DELETE FROM recent_items")
    db.executemany("INSERT INTO recent_items VALUES(?,?,?)", [(item, values[0], values[1]) for item, values in items.items()])
    db.execute("CREATE TEMP TABLE IF NOT EXISTS recent_pair_sources(source TEXT,peer TEXT,other TEXT,shared_ms REAL,PRIMARY KEY(source,peer,other))")
    db.execute("DELETE FROM recent_pair_sources")
    db.executemany("INSERT INTO recent_pair_sources VALUES(?,?,?,?)", [(*key, value) for key, value in pair_sources.items()])
    finals = db.execute("""SELECT count(*) FROM source_progress p
        WHERE p.room=? AND p.peer=? AND p.duration>0 AND p.final=1 AND p.covered_ms>=p.duration*900
        AND EXISTS(SELECT 1 FROM source_progress q
            LEFT JOIN pair_source_rollups s ON s.room=p.room AND s.source=p.source
                AND s.peer=min(p.peer,q.peer) AND s.other=max(p.peer,q.peer)
            LEFT JOIN recent_pair_sources r ON r.source=p.source
                AND r.peer=min(p.peer,q.peer) AND r.other=max(p.peer,q.peer)
            WHERE q.room=p.room AND q.source=p.source AND q.peer!=p.peer
                AND q.duration>0 AND q.final=1 AND q.covered_ms>=q.duration*900
                AND coalesce(s.shared_ms,0)+coalesce(r.shared_ms,0)>=60000)""", (room, peer)).fetchone()[0]
    queue = db.execute("""SELECT count(*) AS accepted,
        sum(CASE WHEN coalesce(i.viewer_ms,0)+coalesce(r.viewer_ms,0)>0 THEN 1 ELSE 0 END) AS played,
        sum(CASE WHEN coalesce(i.shared_ms,0)+coalesce(r.shared_ms,0)>=300000 THEN 1 ELSE 0 END) AS substantial,
        sum(CASE WHEN q.terminal IS NULL AND coalesce(i.viewer_ms,0)+coalesce(r.viewer_ms,0)=0 THEN 1 ELSE 0 END) AS pending,
        sum(CASE WHEN q.terminal IS NOT NULL THEN 1 ELSE 0 END) AS terminal,
        sum(CASE WHEN q.kind='personal' AND coalesce(i.shared_ms,0)+coalesce(r.shared_ms,0)>=300000 THEN 1 ELSE 0 END) AS publications
        FROM queue_items q LEFT JOIN item_rollups i ON i.room=q.room AND i.item=q.id
        LEFT JOIN recent_items r ON r.item=q.id WHERE q.room=? AND q.owner=?""", (room, peer)).fetchone()
    contribution_query = """SELECT q.pseudo,sum(coalesce(i.shared_ms,0)+coalesce(r.shared_ms,0)) AS ms
        FROM queue_items q LEFT JOIN item_rollups i ON i.room=q.room AND i.item=q.id
        LEFT JOIN recent_items r ON r.item=q.id WHERE q.room=? AND q.pseudo!=''
        GROUP BY q.pseudo HAVING ms>0"""
    contributor_count = db.execute("SELECT count(*) FROM (" + contribution_query + ")", (room,)).fetchone()[0]
    contributions = list(db.execute(contribution_query + " ORDER BY ms DESC LIMIT 128", (room,)))
    # Recent memory is bounded by the lateness window. Historical pairs are
    # combined and grouped by SQLite, so years of aliases never enter Python.
    db.execute("CREATE TEMP TABLE IF NOT EXISTS recent_pairs(peer TEXT,other TEXT,own_alias TEXT,other_alias TEXT,shared_ms REAL)")
    db.execute("DELETE FROM recent_pairs")
    db.executemany("INSERT INTO recent_pairs VALUES(?,?,?,?,?)", [(*key, value)
        for key, value in pairs.items() if peer in key[:2]])
    qualifying = """SELECT min(own_alias,other_alias) AS first,max(own_alias,other_alias) AS second FROM (
        SELECT own_alias,other_alias,shared_ms FROM pair_rollups WHERE room=? AND (peer=? OR other=?)
        UNION ALL SELECT own_alias,other_alias,shared_ms FROM recent_pairs)
        GROUP BY first,second HAVING sum(shared_ms)>=60000"""
    pair_count = db.execute("SELECT count(*) FROM (" + qualifying + ")", (room, peer, peer)).fetchone()[0]
    aliases = sorted(opaque("pair:" + ":".join(sorted((row[0], row[1]))))
        for row in db.execute(qualifying + " ORDER BY first,second LIMIT 128", (room, peer, peer)))
    reports = db.execute("SELECT value FROM member_totals WHERE room=? AND peer=? AND name='reports'", (room, peer)).fetchone()
    metadata = db.execute("SELECT host FROM rooms WHERE id=?", (room,)).fetchone()
    return {"active_ms": round(totals[(peer, "active_ms")]),
        "together_ms": round(totals[(peer, "together_ms")]), "viewer_ms": round(totals[("", "viewer_ms")]),
        "room_shared_ms": round(totals[("", "shared_ms")]),
        "population_ms": {name.split(":")[1]: round(value) for (member, name), value in totals.items()
                          if member == "" and name.startswith("population:")},
        "own_population_ms": {name.split(":")[1]: round(value) for (member, name), value in totals.items()
                              if member == peer and name.startswith("population:")},
        "shared_sessions": int(totals[(peer, "together_ms")] >= 60_000), "group_finals": finals,
        "hosted_shared_ms": round(totals[("", "shared_ms")]) if metadata and metadata[0] == peer else 0,
        "queue_accepted": queue["accepted"] or 0, "queue_played": queue["played"] or 0,
        "queue_substantial": queue["substantial"] or 0, "queue_pending": queue["pending"] or 0,
        "queue_terminal": queue["terminal"] or 0, "publications_substantial": queue["publications"] or 0,
        "contributors": contributor_count, "contributor_play_ms": [round(row["ms"]) for row in contributions],
        "pseudonym_group": aliases[0] if len(aliases) == 1 else "", "pseudonym_groups": aliases[:128],
        "pseudonym_groups_total": pair_count,
        "sync_observed_ms": round(totals[(peer, "sync_observed_ms")]),
        "sync_in_budget_ms": round(totals[(peer, "sync_in_budget_ms")]),
        "rebuffer_ms": round(totals[(peer, "rebuffer_ms")]),
        "coverage": {"basis": "consented_motion_intervals", "unknown_peers": "not_inferred",
            "clock_trimmed": True, "clock_unknown_ms": round(totals[(peer, "clock_unknown_ms")]),
            "reports": int(reports[0]) if reports else 0, "coverage_resolution_ms": COVERAGE_RESOLUTION_MS,
            "coverage_lower_bound": True}}
