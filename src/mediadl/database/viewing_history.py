"""Logical visits, calendar and explicit collections in the archive transaction.

Physical player restarts reuse a visit. Only previously unseen wall intervals
of that visit contribute to its totals. Old counter-only logs are not expanded
into invented titles, sessions, tracks or dates.
"""

from __future__ import annotations

import json
import math
import sqlite3
from datetime import UTC, datetime
from typing import Any

from mediadl.core.coverage import union_intervals
from mediadl.core.viewing_history import hexadecimal, history_title

_MAX_VISIT_INTERVALS = 8192


def create_history_schema(conn: sqlite3.Connection) -> None:
    conn.execute("""CREATE TABLE IF NOT EXISTS viewing_visits(
        id TEXT PRIMARY KEY,session TEXT NOT NULL,content TEXT NOT NULL,kind TEXT NOT NULL,
        collection TEXT NOT NULL,first REAL NOT NULL,last REAL NOT NULL,
        watched REAL NOT NULL,media REAL NOT NULL,wall TEXT NOT NULL,coverage TEXT NOT NULL,
        limited INTEGER NOT NULL,final INTEGER NOT NULL,continued INTEGER NOT NULL,
        meaningful INTEGER NOT NULL,half INTEGER NOT NULL,completed INTEGER NOT NULL,
        motion TEXT NOT NULL)""")
    conn.execute("CREATE INDEX IF NOT EXISTS viewing_visit_source ON viewing_visits(content,last)")
    conn.execute("""CREATE TABLE IF NOT EXISTS viewing_sessions(
        id TEXT PRIMARY KEY,first REAL NOT NULL,last REAL NOT NULL,watched REAL NOT NULL,
        visits INTEGER NOT NULL,limited INTEGER NOT NULL)""")
    conn.execute("CREATE INDEX IF NOT EXISTS viewing_session_length ON viewing_sessions(watched)")
    conn.execute("""CREATE TABLE IF NOT EXISTS viewing_source_details(
        id TEXT PRIMARY KEY,title TEXT NOT NULL,first REAL NOT NULL,last REAL NOT NULL,
        visits INTEGER NOT NULL,watched REAL NOT NULL,meaningful INTEGER NOT NULL,
        halves INTEGER NOT NULL,continued INTEGER NOT NULL,resumed_complete INTEGER NOT NULL,
        repeated INTEGER NOT NULL,unknown_final INTEGER NOT NULL,favorite INTEGER NOT NULL,
        completed INTEGER NOT NULL)""")
    conn.execute("CREATE INDEX IF NOT EXISTS viewing_source_last ON viewing_source_details(last DESC)")
    conn.execute("""CREATE TABLE IF NOT EXISTS viewing_calendar(
        day TEXT NOT NULL,hour INTEGER NOT NULL,offset INTEGER NOT NULL,kind TEXT NOT NULL,
        seconds REAL NOT NULL,room REAL NOT NULL,PRIMARY KEY(day,hour,offset,kind))""")
    conn.execute("""CREATE TABLE IF NOT EXISTS viewing_day_sources(
        day TEXT NOT NULL,content TEXT NOT NULL,seconds REAL NOT NULL,PRIMARY KEY(day,content))""")
    conn.execute("""CREATE TABLE IF NOT EXISTS viewing_tracks(
        channel TEXT NOT NULL,language TEXT NOT NULL,explicit INTEGER NOT NULL,
        seconds REAL NOT NULL,PRIMARY KEY(channel,language,explicit))""")
    conn.execute("""CREATE TABLE IF NOT EXISTS viewing_history_totals(
        metric TEXT PRIMARY KEY,value REAL NOT NULL)""")
    conn.execute("""CREATE TABLE IF NOT EXISTS viewing_collections(
        id TEXT PRIMARY KEY,name TEXT NOT NULL,removed INTEGER NOT NULL DEFAULT 0)""")
    conn.execute("""CREATE TABLE IF NOT EXISTS viewing_collection_members(
        collection TEXT NOT NULL,content TEXT NOT NULL,removed INTEGER NOT NULL DEFAULT 0,
        completed INTEGER NOT NULL DEFAULT 0,PRIMARY KEY(collection,content))""")
    conn.execute("""CREATE TABLE IF NOT EXISTS viewing_history_actions(
        id TEXT PRIMARY KEY,kind TEXT NOT NULL,data TEXT NOT NULL)""")


def _add(conn: sqlite3.Connection, metric: str, value: float, *, maximum: bool = False) -> None:
    if not value:
        return
    expression = "max(value,excluded.value)" if maximum else "value+excluded.value"
    conn.execute("INSERT INTO viewing_history_totals VALUES(?,?) ON CONFLICT(metric) DO UPDATE SET value="
                 + expression, (metric, value))


def _novel(start: float, end: float, covered: list[list[float]]) -> list[tuple[float, float]]:
    result: list[tuple[float, float]] = []
    for left, right in covered:
        if right <= start:
            continue
        if left >= end:
            break
        if start < left:
            result.append((start, min(left, end)))
        start = max(start, right)
        if start >= end:
            break
    if start < end:
        result.append((start, end))
    return result


def _calendar(conn: sqlite3.Connection, start: float, end: float, offset: int,
              kind: str, content: str, room: bool) -> None:
    # At most a few hour boundaries per compressed segment. A changed UTC
    # offset is a separate key, including the repeated hour at autumn DST.
    while start < end:
        local = datetime.fromtimestamp(start + offset * 60, UTC)
        boundary = min(end, (math.floor((start + offset * 60) / 3600) + 1) * 3600 - offset * 60)
        seconds = boundary - start
        conn.execute("""INSERT INTO viewing_calendar VALUES(?,?,?,?,?,?)
            ON CONFLICT(day,hour,offset,kind) DO UPDATE SET
            seconds=seconds+excluded.seconds,room=room+excluded.room""",
                     (local.strftime("%Y-%m-%d"), local.hour, offset, kind, seconds, seconds if room else 0))
        if content:
            conn.execute("""INSERT INTO viewing_day_sources VALUES(?,?,?)
                ON CONFLICT(day,content) DO UPDATE SET seconds=seconds+excluded.seconds""",
                         (local.strftime("%Y-%m-%d"), content, seconds))
        start = boundary


def history_compatible(conn: sqlite3.Connection, item: dict[str, Any], previous: dict[str, Any]) -> bool:
    """Reject conflicting receipts before changing any related aggregates."""
    history, prior = item.get("history"), previous.get("history")
    if history is None:
        return prior is None
    if prior is not None:
        if (any(history[key] != prior[key] for key in ("session", "visit", "kind", "collection", "title"))
                or history["unknown"] < prior["unknown"] or (prior["limited"] and not history["limited"])
                or len(history["segments"]) < len(prior["segments"])):
            return False
        if ("motion" in history) != ("motion" in prior):
            return False
        for key in ("segments", "motion"):
            if len(history.get(key, [])) < len(prior.get(key, [])):
                return False
            for index, row in enumerate(prior.get(key, [])):
                current = history[key][index]
                if index + 1 < len(prior[key]):
                    if current != row:
                        return False
                elif (current[0] != row[0] or current[2] != row[2] or current[4:] != row[4:]
                      or current[1] < row[1] or current[3] < row[3]):
                    return False
    visit = conn.execute("SELECT session,content,kind,collection FROM viewing_visits WHERE id=?",
                         (history["visit"],)).fetchone()
    return visit is None or visit == (history["session"], item["content_id"], history["kind"], history["collection"])


def apply_history(conn: sqlite3.Connection, item: dict[str, Any], previous: dict[str, Any]) -> None:
    history = item.get("history")
    if history is None or not item["started"]:
        return
    identity, content = history["visit"], item["content_id"]
    old = conn.execute("SELECT * FROM viewing_visits WHERE id=?", (identity,)).fetchone()
    source = conn.execute("SELECT * FROM viewing_source_details WHERE id=?", (content,)).fetchone() if content else None
    complete_row = conn.execute("SELECT completed,duration FROM viewing_content WHERE id=?", (content,)).fetchone()
    completed, duration = bool(complete_row and complete_row[0]), complete_row[1] if complete_row else 0
    # apply_viewing has already merged this batch. A new visit is a continuation
    # only when an earlier logical visit exists and had not reached completion.
    continued = bool(old[13]) if old else bool(source and not source[13])
    wall, coverage = (json.loads(old[9]), json.loads(old[10])) if old else ([], [])
    watched = media = calendar_watched = calendar_media = 0.0
    motion = json.loads(old[17]) if old else []
    has_motion = "motion" in history
    first, last = old[5:7] if old else (0.0, 0.0)
    limited = bool(history["limited"] or (old and old[11]))
    prior_history = previous.get("history", {})
    unknown_delta = max(0, history["unknown"] - prior_history.get("unknown", 0))
    calendar_events: list[tuple[list[Any], float, float]] = []
    for row in history["segments"]:
        for left, right in _novel(row[0], row[1], wall):
            updated = union_intervals(wall, [[left, right]])
            if len(updated) > _MAX_VISIT_INTERVALS:
                limited = True
                continue
            wall = updated
            seconds = right - left
            ratio = (row[3] - row[2]) / (row[1] - row[0])
            media_left = row[2] + (left - row[0]) * ratio
            media_right = row[2] + (right - row[0]) * ratio
            if not has_motion:
                combined = union_intervals(coverage, [[media_left, media_right]])
                if len(combined) <= _MAX_VISIT_INTERVALS:
                    coverage = combined
                else:
                    limited = True
            calendar_watched += seconds
            calendar_media += media_right - media_left
            first = min(first, left) if first else left
            last = max(last, right)
            calendar_events.append((row, left, right))
    if has_motion:
        for row in history["motion"]:
            for left, right in _novel(row[0], row[1], motion):
                updated = union_intervals(motion, [[left, right]])
                if len(updated) > _MAX_VISIT_INTERVALS:
                    limited = True
                    continue
                motion = updated
                ratio = (row[3] - row[2]) / (row[1] - row[0])
                media_left = row[2] + (left - row[0]) * ratio
                media_right = row[2] + (right - row[0]) * ratio
                combined = union_intervals(coverage, [[media_left, media_right]])
                if len(combined) <= _MAX_VISIT_INTERVALS:
                    coverage = combined
                else:
                    limited = True
                watched += right - left
                media += media_right - media_left
        represented = sum(row[1] - row[0] for row in history["motion"])
        prior_represented = sum(row[1] - row[0] for row in prior_history.get("motion", []))
        missing = max(0, item["watched"] - previous.get("watched", 0) - represented + prior_represented)
        represented_media = sum(row[3] - row[2] for row in history["motion"])
        prior_media = sum(row[3] - row[2] for row in prior_history.get("motion", []))
    else:
        watched, media = calendar_watched, calendar_media
        missing = unknown_delta
        represented_media = sum(row[3] - row[2] for row in history["segments"])
        prior_media = sum(row[3] - row[2] for row in prior_history.get("segments", []))
    if missing > 0.000001:
        watched += missing
        media += max(0, item["media"] - previous.get("media", 0) - represented_media + prior_media)
        limited = True
    if not old and watched <= 0:
        return
    if has_motion and calendar_watched > watched + 0.01:
        # Two physical owners may have different wall-clock mappings for the
        # same monotonic motion. Preserve logical time; do not invent a date
        # for the part whose calendar attribution cannot be proven.
        calendar_events = []
        calendar_watched = 0.0
        limited = True
    for row, left, right in calendar_events:
        _calendar(conn, left, right, row[4], history["kind"], content, row[9])
        for channel, lang, explicit in (("audio", row[5], row[7]), ("subtitles", row[6], row[8])):
            conn.execute("""INSERT INTO viewing_tracks VALUES(?,?,?,?)
                ON CONFLICT(channel,language,explicit) DO UPDATE SET seconds=seconds+excluded.seconds""",
                         (channel, lang or "unknown", int(explicit), right - left))
            if explicit and lang and lang != "off":
                _add(conn, "explicit_" + channel + "_seconds", right - left)
    total_watched = (old[7] if old else 0) + watched
    total_media = (old[8] if old else 0) + media
    meaningful = total_watched >= 60
    half = duration > 0 and not limited and sum(b - a for a, b in coverage) >= duration * 0.5
    final = bool(item["final"] or (old and old[12]))
    visit_completed = bool(final and completed)
    conn.execute("""INSERT INTO viewing_visits VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
        ON CONFLICT(id) DO UPDATE SET last=excluded.last,watched=excluded.watched,media=excluded.media,
        wall=excluded.wall,coverage=excluded.coverage,limited=excluded.limited,final=excluded.final,
        meaningful=excluded.meaningful,half=excluded.half,completed=excluded.completed,motion=excluded.motion""",
                 (identity, history["session"], content, history["kind"], history["collection"], first, last,
                  total_watched, total_media, json.dumps(wall), json.dumps(coverage), int(limited), int(final),
                  int(continued), int(meaningful), int(half), int(visit_completed), json.dumps(motion)))
    conn.execute("""INSERT INTO viewing_sessions VALUES(?,?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET
        first=min(first,excluded.first),last=max(last,excluded.last),watched=watched+excluded.watched,
        visits=visits+excluded.visits,limited=max(limited,excluded.limited)""",
                 (history["session"], first, last, watched, int(old is None), int(limited)))
    _add(conn, "known_calendar_seconds", calendar_watched)
    _add(conn, "calendar_unknown_seconds", max(0, watched - calendar_watched))
    _add(conn, "logical_watched", watched)
    _add(conn, "logical_media", media)
    _add(conn, "kind_" + history["kind"], watched)
    if history["kind"] in {"local", "url"}:
        # Thresholds refer to a substantial visit, not accumulated tiny opens.
        _add(conn, "substantial_" + history["kind"], total_watched if meaningful else 0, maximum=True)
    if content:
        if completed:
            # A late earlier span can complete the source union after the
            # later visit's EOF receipt. Re-evaluate its proven final too.
            conn.execute("UPDATE viewing_visits SET completed=1 WHERE content=? AND final=1", (content,))
            conn.execute("""UPDATE viewing_collection_members AS member SET completed=1
                WHERE member.content=? AND member.removed=0 AND EXISTS(
                    SELECT 1 FROM viewing_collections c WHERE c.id=member.collection AND c.removed=0)
                AND EXISTS(SELECT 1 FROM viewing_visits v WHERE v.content=member.content
                    AND v.collection=member.collection AND v.final=1)""", (content,))
            maximum = conn.execute("""SELECT coalesce(max(total),0) FROM(
                SELECT count(*) total FROM viewing_collection_members
                WHERE completed=1 AND removed=0 GROUP BY collection)""").fetchone()[0]
            _add(conn, "collection_completed_max", maximum, maximum=True)
        if old is None:
            # Independent physical writers can deliver older logical visits
            # after their continuation. Reconcile by observed chronology.
            conn.execute("""UPDATE viewing_visits AS current SET continued=1
                WHERE current.content=? AND current.continued=0 AND current.first>0 AND EXISTS(
                    SELECT 1 FROM viewing_visits AS prior WHERE prior.content=current.content
                    AND prior.id!=current.id AND prior.last>0 AND prior.last<=current.first
                    AND prior.watched>0 AND prior.completed=0)""", (content,))
            continued = bool(conn.execute("SELECT max(continued) FROM viewing_visits WHERE content=?", (content,)).fetchone()[0])
        halves = (source[7] if source else 0) + int(half and not (old and old[15]))
        source_meaningful = bool((source and source[6]) or meaningful)
        resumed_complete = bool((source and source[9]) or conn.execute(
            "SELECT 1 FROM viewing_visits WHERE content=? AND continued=1 AND completed=1 LIMIT 1", (content,)
        ).fetchone())
        repeated = bool((source and source[10]) or halves >= 2)
        unknown_final = bool((source and source[11]) or (final and duration <= 0))
        for metric, achieved, prior in (
            ("meaningful_sources", source_meaningful, source[6] if source else False),
            ("resumed_completed", resumed_complete, source[9] if source else False),
            ("rewatched_sources", repeated, source[10] if source else False),
            ("unknown_duration_finals", unknown_final, source[11] if source else False),
            ("continued_sources", bool((source and source[8]) or continued), source[8] if source else False),
        ):
            _add(conn, metric, int(achieved and not prior))
        conn.execute("""INSERT INTO viewing_source_details VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)
            ON CONFLICT(id) DO UPDATE SET title=CASE WHEN excluded.title='' OR (last>excluded.last AND title!='')
                THEN title ELSE excluded.title END,
            first=CASE WHEN first=0 THEN excluded.first WHEN excluded.first=0 THEN first ELSE min(first,excluded.first) END,
            last=max(last,excluded.last),visits=excluded.visits,watched=excluded.watched,meaningful=excluded.meaningful,
            halves=excluded.halves,continued=excluded.continued,resumed_complete=excluded.resumed_complete,
            repeated=excluded.repeated,unknown_final=excluded.unknown_final,completed=excluded.completed""",
                     (content, history["title"], first, last,
                      (source[4] if source else 0) + int(old is None), (source[5] if source else 0) + watched,
                      int(source_meaningful), halves, int(bool((source and source[8]) or continued)),
                      int(resumed_complete), int(repeated), int(unknown_final), source[12] if source else 0,
                      int(bool(completed or (source and source[13])))))


def history_counters(conn: sqlite3.Connection) -> dict[str, float]:
    return dict(conn.execute("SELECT metric,value FROM viewing_history_totals"))


def history_snapshot(conn: sqlite3.Connection) -> dict[str, Any]:
    counters = history_counters(conn)
    count = conn.execute("SELECT count(*) FROM viewing_sessions WHERE watched>0").fetchone()[0]

    def percentile(fraction: float) -> float | None:
        if not count:
            return None
        return conn.execute("SELECT watched FROM viewing_sessions WHERE watched>0 ORDER BY watched LIMIT 1 OFFSET ?",
                            (max(0, math.ceil(fraction * count) - 1),)).fetchone()[0]

    return {
        "counters": counters, "sessions": count, "session_p50": percentile(0.5), "session_p95": percentile(0.95),
        "active_days": conn.execute("SELECT count(DISTINCT day) FROM viewing_calendar WHERE seconds>0").fetchone()[0],
        "days": [{"day": row[0], "seconds": row[1], "room": row[2]} for row in conn.execute(
            "SELECT day,sum(seconds),sum(room) FROM viewing_calendar GROUP BY day ORDER BY day")],
        "hours": [{"hour": row[0], "offset": row[1], "seconds": row[2]} for row in conn.execute(
            "SELECT hour,offset,sum(seconds) FROM viewing_calendar GROUP BY hour,offset ORDER BY hour,offset")],
        "tracks": [{"channel": row[0], "language": row[1], "explicit": bool(row[2]), "seconds": row[3]}
                   for row in conn.execute("SELECT * FROM viewing_tracks ORDER BY seconds DESC LIMIT 40")],
        "months": [{"month": row[0], "seconds": row[1], "active_days": row[2], "sources": row[3]}
                   for row in conn.execute("""SELECT substr(day,1,7) month,sum(seconds),count(DISTINCT day),(
                SELECT count(*) FROM(SELECT content FROM viewing_day_sources s
                    WHERE substr(s.day,1,7)=substr(c.day,1,7) GROUP BY content HAVING sum(seconds)>=60))
                FROM viewing_calendar c GROUP BY month ORDER BY month DESC""")],
        "history": [{"id": row[0], "title": row[1], "last": row[2], "watched": row[3], "visits": row[4],
                     "favorite": bool(row[5]), "duration": row[6], "covered": row[7], "limited": bool(row[8]),
                     "completed": bool(row[9]), "continued": bool(row[10]), "repeated": bool(row[11]),
                     "unknown_final": bool(row[12]), "history_limited": bool(row[13])} for row in conn.execute("""SELECT s.id,s.title,s.last,
                s.watched,s.visits,s.favorite,c.duration,c.covered,c.limited,c.completed,
                s.continued,s.repeated,s.unknown_final,EXISTS(
                    SELECT 1 FROM viewing_visits h WHERE h.content=s.id AND h.limited=1)
                FROM viewing_source_details s
                LEFT JOIN viewing_content c ON c.id=s.id ORDER BY s.last DESC LIMIT 100""")],
        "collections": [{"id": row[0], "name": row[1], "size": row[2], "completed": row[3], "pending": row[4]}
                        for row in conn.execute("""SELECT c.id,c.name,count(m.content),sum(m.completed),
                sum(CASE WHEN v.started=1 AND m.completed=0 THEN 1 ELSE 0 END)
                FROM viewing_collections c LEFT JOIN viewing_collection_members m
                ON m.collection=c.id AND m.removed=0 LEFT JOIN (
                    SELECT content,1 AS started FROM viewing_visits GROUP BY content) v ON v.content=m.content
                WHERE c.removed=0 GROUP BY c.id ORDER BY c.name LIMIT 100""")],
    }


def validate_action(item: dict[str, Any]) -> None:
    if (set(item) != {"history_action", "id", "data"} or not hexadecimal(item["id"], 32)
            or item["history_action"] not in {"collection", "remove_collection", "remove_member", "favorite", "recap"}
            or not isinstance(item["data"], dict)):
        raise ValueError("Invalid history action")
    kind, data = item["history_action"], item["data"]
    if kind == "collection":
        if (set(data) != {"id", "name", "members"} or not hexadecimal(data["id"], 32)
                or not isinstance(data["name"], str) or not data["name"] or len(data["name"]) > 80
                or data["name"] != history_title(data["name"])
                or not isinstance(data["members"], list) or not 0 < len(data["members"]) <= 2000
                or any(not hexadecimal(value, 64) for value in data["members"])
                or len(set(data["members"])) != len(data["members"])):
            raise ValueError("Invalid explicit collection")
    elif kind == "recap":
        if set(data) != {"month"} or not isinstance(data["month"], str) or len(data["month"]) != 7:
            raise ValueError("Invalid recap month")
        datetime.strptime(data["month"], "%Y-%m")
    else:
        expected = {"id", "value"} if kind == "favorite" else {"id", "content"} if kind == "remove_member" else {"id"}
        if set(data) != expected or not hexadecimal(data["id"], 64 if kind == "favorite" else 32):
            raise ValueError("Invalid history action identity")
        if kind == "favorite" and type(data["value"]) is not bool:
            raise ValueError("Invalid favorite state")
        if kind == "remove_member" and not hexadecimal(data["content"], 64):
            raise ValueError("Invalid collection member")


def apply_action(conn: sqlite3.Connection, item: dict[str, Any]) -> None:
    kind, data = item["history_action"], item["data"]
    if not conn.execute("INSERT OR IGNORE INTO viewing_history_actions VALUES(?,?,?)",
                        (item["id"], kind, json.dumps(data, sort_keys=True))).rowcount:
        return
    if kind == "collection":
        conn.execute("INSERT OR IGNORE INTO viewing_collections(id,name) VALUES(?,?)", (data["id"], data["name"]))
        conn.executemany("INSERT OR IGNORE INTO viewing_collection_members(collection,content) VALUES(?,?)",
                         [(data["id"], content) for content in data["members"]])
    elif kind == "remove_collection":
        conn.execute("UPDATE viewing_collections SET removed=1 WHERE id=?", (data["id"],))
    elif kind == "remove_member":
        conn.execute("UPDATE viewing_collection_members SET removed=1 WHERE collection=? AND content=?",
                     (data["id"], data["content"]))
    elif kind == "favorite":
        conn.execute("UPDATE viewing_source_details SET favorite=? WHERE id=?", (int(data["value"]), data["id"]))
    elif kind == "recap":
        # Explicitly opened month, >=5 sources each with a minute of observed
        # movement. Re-reading a snapshot never grants this achievement.
        count = conn.execute("""SELECT count(*) FROM(
            SELECT content FROM viewing_day_sources WHERE substr(day,1,7)=?
            GROUP BY content HAVING sum(seconds)>=60)""", (data["month"],)).fetchone()[0]
        _add(conn, "recap_sources", count, maximum=True)
