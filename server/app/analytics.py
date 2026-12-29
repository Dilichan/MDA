"""Durable, payload-free service measurements and consented playback evidence.

All SQLite work belongs to one bounded worker. Room reports are attestations of
motion, never inferred from ROOM membership, REPORT_STATE, or target position.
The public HTTP API lives in analytics_api; this module's CLI is SSH/local only.
"""

from __future__ import annotations

import argparse
import asyncio
import concurrent.futures
import hashlib
import json
import logging
import math
import os
import secrets
import sqlite3
import threading
import time
from collections import defaultdict
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from app import analytics_rollup

log = logging.getLogger(__name__)
SCHEMA = 1
MAX_PENDING = 128
MAX_RECENT_INTERVALS = 8192
MAX_BATCH = 16
MAX_BODY = 32 * 1024
MAX_INTERVAL_MS = 15_000
LATENCY_BOUNDS_MS = (.1, .5, 1, 2, 5, 10, 20, 50, 100, 200, 500, 1000, 2000, 5000, 10000, 60000)
OWNER_ROW_LIMITS = {"metrics": 512, "daily": 4096, "daily_dimensions": 4096,
                    "epochs": 64, "capacity_profiles": 128}
_OWNER_BYTE_LIMITS = {"metrics": 128 * 1024, "daily": 160 * 1024,
                      "daily_dimensions": 384 * 1024, "epochs": 24 * 1024,
                      "capacity_profiles": 24 * 1024}


def latency_bucket(value: float) -> int:
    return next((index for index, upper in enumerate(LATENCY_BOUNDS_MS) if value <= upper), len(LATENCY_BOUNDS_MS))


def utc() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


class AnalyticsBusyError(Exception):
    pass


class AnalyticsStore:
    """One actor for measurement, receipts, and derived cumulative evidence."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.epoch = secrets.token_hex(16)
        self.started = time.monotonic()
        self._pool = concurrent.futures.ThreadPoolExecutor(
            max_workers=1, thread_name_prefix="watchsync-analytics")
        self._lock = threading.Lock()
        self._pending = 0
        self._measurements: dict[tuple[str, str], list[float]] = {}
        self._histograms: dict[tuple[str, str, int], int] = {}
        self._queued: dict[int, float] = {}
        self._ticket = 0
        self.dropped = 0
        self.errors = 0
        self.closed = False
        self._close_future: concurrent.futures.Future[None] | None = None
        self._db: sqlite3.Connection | None = None
        # Startup has no requests or event-loop work yet. Initialization still
        # runs in the same worker that owns every subsequent SQL operation.
        self._pool.submit(self._open).result()

    def _open(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        if os.name != "nt":
            self.path.parent.chmod(0o700)
        self._db = sqlite3.connect(self.path, timeout=5)
        self._db.row_factory = sqlite3.Row
        self._db.execute("PRAGMA journal_mode=WAL")
        self._db.execute("PRAGMA synchronous=FULL")
        self._db.executescript("""
            CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY,value TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS epochs(id TEXT PRIMARY KEY,started TEXT NOT NULL,
                ended TEXT,clean INTEGER NOT NULL DEFAULT 0,mono REAL,build TEXT,ready TEXT);
            CREATE TABLE IF NOT EXISTS metrics(day TEXT,metric TEXT,label TEXT,
                value REAL NOT NULL,count INTEGER NOT NULL,minimum REAL,maximum REAL,
                PRIMARY KEY(day,metric,label));
            CREATE TABLE IF NOT EXISTS events(id TEXT PRIMARY KEY,epoch TEXT,day TEXT,
                kind TEXT,room TEXT,peer TEXT,payload TEXT);
            CREATE INDEX IF NOT EXISTS events_room ON events(room,kind);
            CREATE TABLE IF NOT EXISTS histograms(day TEXT,metric TEXT,label TEXT,
                bucket INTEGER,count INTEGER,PRIMARY KEY(day,metric,label,bucket));
            CREATE TABLE IF NOT EXISTS intervals(id TEXT,epoch TEXT,room TEXT,peer TEXT,
                source TEXT,revision INTEGER,playback INTEGER,start REAL,end REAL,
                media_start REAL,media_end REAL,duration REAL,final INTEGER,
                uncertainty REAL,observed REAL,in_budget REAL,rebuffer REAL,pseudo TEXT,
                PRIMARY KEY(room,peer,id));
            CREATE INDEX IF NOT EXISTS intervals_scope ON intervals(room,source,playback);
            CREATE TABLE IF NOT EXISTS rooms(id TEXT PRIMARY KEY,epoch TEXT,created TEXT,
                host TEXT,private INTEGER);
            CREATE TABLE IF NOT EXISTS member_totals(room TEXT,peer TEXT,name TEXT,value REAL,
                PRIMARY KEY(room,peer,name));
            CREATE TABLE IF NOT EXISTS room_totals(room TEXT PRIMARY KEY,viewer_ms REAL,
                shared_ms REAL,with_play INTEGER,population TEXT);
            CREATE TABLE IF NOT EXISTS load_profiles(day TEXT,rooms INTEGER,sockets INTEGER,
                count INTEGER,cpu_sum REAL,cpu_max REAL,loop_sum REAL,loop_max REAL,
                PRIMARY KEY(day,rooms,sockets));
            CREATE TABLE IF NOT EXISTS queue_items(id TEXT,room TEXT,owner TEXT,
                accepted REAL,promoted REAL,terminal REAL,outcome TEXT,source TEXT,
                PRIMARY KEY(room,id));
            CREATE TABLE IF NOT EXISTS receipts(scope TEXT,id TEXT,hash TEXT,
                state TEXT,payload TEXT,created TEXT,PRIMARY KEY(scope,id));
        """)
        analytics_rollup.create_schema(self._db)
        columns = {row[1] for row in self._db.execute("PRAGMA table_info(epochs)")}
        for name, kind in (("mono", "REAL"), ("build", "TEXT"), ("ready", "TEXT")):
            if name not in columns:
                self._db.execute("ALTER TABLE epochs ADD COLUMN " + name + " " + kind)
        self.build = hashlib.sha256(b"".join(path.read_bytes() for path in
            sorted(Path(__file__).parent.glob("*.py")))).hexdigest()[:16]
        self._ready = False
        with self._db:
            self._db.execute("INSERT OR IGNORE INTO meta VALUES('identity',?)",
                             (secrets.token_hex(16),))
            self._db.execute("INSERT OR IGNORE INTO meta VALUES('salt',?)",
                             (secrets.token_hex(32),))
            self._db.execute("INSERT OR IGNORE INTO meta VALUES('sequence','0')")
            self._db.execute("INSERT INTO epochs(id,started,mono,build) VALUES(?,?,?,?)",
                             (self.epoch, utc(), time.monotonic() * 1000, self.build))
        self.identity = self._db.execute("SELECT value FROM meta WHERE key='identity'").fetchone()[0]
        self.salt = self._db.execute("SELECT value FROM meta WHERE key='salt'").fetchone()[0]
        self._migrate_motion()
        if os.name != "nt":
            self.path.chmod(0o600)

    def _migrate_motion(self) -> None:
        with self.db:
            migrated = self.db.execute("SELECT value FROM meta WHERE key='incremental_motion_version'").fetchone()
            if migrated is None:
                for row in self.db.execute("SELECT * FROM intervals"):
                    analytics_rollup.coverage(self.db, row["room"], row["peer"], row["source"], row["pseudo"],
                        {"media_start": row["media_start"], "media_end": row["media_end"],
                         "duration_seconds": row["duration"], "final": bool(row["final"])})
                for row in self.db.execute("SELECT room,peer,kind,count(*) AS count FROM events GROUP BY room,peer,kind"):
                    self.db.execute("""INSERT INTO member_totals VALUES(?,?,?,?)
                        ON CONFLICT(room,peer,name) DO UPDATE SET value=max(value,excluded.value)""",
                        (row["room"], row["peer"], "event:" + row["kind"], row["count"]))
                self.db.execute("INSERT INTO meta VALUES('incremental_motion_version','1')")
            # Rooms themselves are ephemeral across service restarts. Their last
            # admitted reports become durable totals before accepting new rooms.
            old_rooms = list(self.db.execute("SELECT room,max(end) FROM intervals WHERE epoch!=? GROUP BY room", (self.epoch,)))
            for room, end in old_rooms:
                analytics_rollup.fold(self.db, room, end)
                values = {row["name"]: row["value"] for row in self.db.execute(
                    "SELECT name,value FROM interval_rollups WHERE room=? AND peer=''", (room,))}
                self.db.execute("INSERT OR IGNORE INTO room_totals VALUES(?,?,?,?,?)",
                    (room, values.get("viewer_ms", 0), values.get("shared_ms", 0),
                     int(values.get("shared_ms", 0) >= 60_000), json.dumps({
                         name.split(":")[1]: value for name, value in values.items() if name.startswith("population:")})))

    @property
    def db(self) -> sqlite3.Connection:
        assert self._db is not None
        return self._db

    def opaque(self, value: str) -> str:
        return hashlib.sha256((self.salt + "\0" + value).encode()).hexdigest()[:32]

    def _submit(self, method: Callable[..., Any], *args: Any) -> concurrent.futures.Future:
        ticket = 0
        def work() -> Any:
            try:
                self._flush_measurements()
                return method(*args)
            except Exception:
                self.errors += 1
                raise
            finally:
                with self._lock:
                    self._pending -= 1
                    self._queued.pop(ticket, None)
        with self._lock:
            if self.closed or self._pending >= MAX_PENDING:
                self.dropped += 1
                raise AnalyticsBusyError("analytics_backpressure")
            self._pending += 1
            self._ticket += 1
            ticket = self._ticket
            self._queued[ticket] = time.monotonic()
            return self._pool.submit(work)

    async def call(self, method: Callable[..., Any], *args: Any) -> Any:
        # Cancelling HTTP never frees the worker's admission before disk exit.
        return await asyncio.shield(asyncio.wrap_future(self._submit(method, *args)))

    def emit(self, metric: str, value: float = 1, label: str = "") -> None:
        if not math.isfinite(value) or len(metric) > 64 or len(label) > 64:
            return
        with self._lock:
            key = (metric, label)
            if self.closed or (key not in self._measurements and len(self._measurements) >= 512):
                self.dropped += 1
                return
            sample = self._measurements.get(key)
            if sample is None:
                self._measurements[key] = [value, 1, value, value]
            else:
                sample[0] += value
                sample[1] += 1
                sample[2] = min(sample[2], value)
                sample[3] = max(sample[3], value)
            if metric.endswith("_ms"):
                bucket_key = (metric, label, latency_bucket(value))
                self._histograms[bucket_key] = self._histograms.get(bucket_key, 0) + 1

    @property
    def oldest_age_ms(self) -> float:
        with self._lock:
            return max(0, time.monotonic() - min(self._queued.values())) * 1000 if self._queued else 0

    def _flush_measurements(self) -> None:
        with self._lock:
            samples, self._measurements = self._measurements, {}
            histograms, self._histograms = self._histograms, {}
        if not samples:
            return
        with self.db:
            for (metric, label), (value, count, minimum, maximum) in samples.items():
                self.db.execute("""INSERT INTO metrics VALUES(?,?,?,?,?,?,?)
                    ON CONFLICT(day,metric,label) DO UPDATE SET value=value+excluded.value,
                    count=count+excluded.count,minimum=min(minimum,excluded.minimum),
                    maximum=max(maximum,excluded.maximum)""",
                    (utc()[:10], metric, label, value, int(count), minimum, maximum))
            for (metric, label, bucket), count in histograms.items():
                self.db.execute("""INSERT INTO histograms VALUES(?,?,?,?,?)
                    ON CONFLICT(day,metric,label,bucket) DO UPDATE SET count=count+excluded.count""",
                    (utc()[:10], metric, label, bucket, count))
            self._sequence()

    @staticmethod
    def _consume(future: concurrent.futures.Future) -> None:
        try:
            future.result()
        except Exception:
            log.error("Analytics persistence failed (%s)", type(future.exception()).__name__)

    def _sequence(self) -> None:
        self.db.execute("UPDATE meta SET value=CAST(value AS INTEGER)+1 WHERE key='sequence'")

    def _measure(self, metric: str, value: float = 1, label: str = "", day: str = "") -> None:
        self.db.execute("""INSERT INTO metrics VALUES(?,?,?,?,1,?,?)
            ON CONFLICT(day,metric,label) DO UPDATE SET
            value=value+excluded.value,count=count+1,
            minimum=min(minimum,excluded.minimum),maximum=max(maximum,excluded.maximum)""",
            (day or utc()[:10], metric, label, value, value, value))
        if metric.endswith("_ms"):
            self.db.execute("""INSERT INTO histograms VALUES(?,?,?,?,1)
                ON CONFLICT(day,metric,label,bucket) DO UPDATE SET count=count+1""",
                (day or utc()[:10], metric, label, latency_bucket(value)))

    def measure(self, metric: str, value: float = 1, label: str = "") -> None:
        with self.db:
            self._measure(metric, value, label)
            self._sequence()

    def event(self, event_id: str, kind: str, room: str, peer: str,
              payload: dict[str, Any]) -> None:
        with self.db:
            inserted = self.db.execute("INSERT OR IGNORE INTO events VALUES(?,?,?,?,?,?,?)",
                (event_id, self.epoch, utc()[:10], kind, room, peer,
                 json.dumps(payload, separators=(",", ":"), allow_nan=False))).rowcount
            if inserted:
                self._measure("event", 1, kind)
                counters = {"event:" + kind: 1}
                if kind == "control":
                    counters["command:" + str(payload.get("action", "unknown"))] = 1
                    if payload.get("reason"):
                        counters["pause:" + payload["reason"]] = 1
                for name, value in counters.items():
                    self.db.execute("""INSERT INTO member_totals VALUES(?,?,?,?)
                        ON CONFLICT(room,peer,name) DO UPDATE SET value=value+excluded.value""",
                        (room, peer, name, value))
                self._sequence()

    def observe(self, samples: list[tuple[str, float, str]],
                memberships: list[tuple[str, str, str, float, bool]]) -> None:
        """One sampler tick is one transaction, independent of room population."""
        with self.db:
            for name, value, label in samples:
                self._measure(name, value, label)
            tick = {name: value for name, value, label in samples if not label}
            if "rooms_concurrent" in tick and tick.get("uptime_seconds", 0) > 0:
                cpu = tick.get("cpu_seconds", 0) / tick["uptime_seconds"] * 100
                lag = tick.get("loop_lag_ms", 0)
                self.db.execute("""INSERT INTO load_profiles VALUES(?,?,?,1,?,?,?,?)
                    ON CONFLICT(day,rooms,sockets) DO UPDATE SET count=count+1,
                    cpu_sum=cpu_sum+excluded.cpu_sum,cpu_max=max(cpu_max,excluded.cpu_max),
                    loop_sum=loop_sum+excluded.loop_sum,loop_max=max(loop_max,excluded.loop_max)""",
                    (utc()[:10], int(tick["rooms_concurrent"]), int(tick["sockets_concurrent"]), cpu, cpu, lag, lag))
            for room, peer, role, seconds, waiting in memberships:
                for name, amount in (("role_" + role + "_ms", seconds * 1000),
                                     ("wait_person_ms", seconds * 1000 if waiting else 0)):
                    self.db.execute("""INSERT INTO member_totals VALUES(?,?,?,?)
                        ON CONFLICT(room,peer,name) DO UPDATE SET value=value+excluded.value""",
                        (room, peer, name, amount))
            self._sequence()

    def enqueue_event(self, kind: str, room: str, peer: str,
                      payload: dict[str, Any], event_id: str = "") -> None:
        try:
            future = self._submit(self.event, event_id or secrets.token_hex(16), kind,
                                  room, peer, payload)
            future.add_done_callback(self._consume)
        except AnalyticsBusyError:
            pass

    def reserve(self, scope: str, operation_id: str, command_hash: str) -> dict[str, Any]:
        row = self.db.execute("SELECT * FROM receipts WHERE scope=? AND id=?",
                              (scope, operation_id)).fetchone()
        if row:
            if row["hash"] != command_hash:
                return {"id": operation_id, "outcome": "conflict"}
            return json.loads(row["payload"]) if row["payload"] else {
                "id": operation_id, "outcome": "indeterminate"}
        result = {"id": operation_id, "outcome": "reserved"}
        with self.db:
            self.db.execute("INSERT INTO receipts VALUES(?,?,?,?,NULL,?)",
                (scope, operation_id, command_hash, "reserved", utc()))
        return result

    def finish(self, scope: str, operation_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        with self.db:
            self.db.execute("UPDATE receipts SET state=?,payload=? WHERE scope=? AND id=?",
                (payload["outcome"], json.dumps(payload, separators=(",", ":")), scope, operation_id))
            self._measure("operation", 1, str(payload.get("action", "unknown")) + ":" + payload["outcome"])
            self._sequence()
        return payload

    def audit_operation(self, scope: str, sequence: str, command_hash: str,
                        payload: dict[str, Any]) -> None:
        """Best-effort durable audit of an already consumed in-memory sequence."""
        with self.db:
            cursor = self.db.execute("INSERT OR IGNORE INTO receipts VALUES(?,?,?,?,?,?)",
                (scope, sequence, command_hash, payload["outcome"],
                 json.dumps(payload, separators=(",", ":")), utc()))
            if cursor.rowcount:
                self._measure("operation", 1,
                    str(payload.get("action", "unknown")) + ":" + payload["outcome"])
                self._sequence()

    def record_intervals(self, room: str, peer: str, source: str,
                         pseudo: str, reports: list[dict[str, Any]],
                         observed_ms: float | None = None, item: str = "") -> dict[str, Any]:
        with self.db:
            observed_ms = observed_ms if observed_ms is not None else max(report["end_ms"] for report in reports)
            analytics_rollup.fold(self.db, room, max(0, observed_ms - analytics_rollup.LATE_WINDOW_MS))
            count = self.db.execute("SELECT count(*) FROM intervals WHERE room=?", (room,)).fetchone()[0]
            watermark = self.db.execute("SELECT cursor FROM room_watermarks WHERE room=?", (room,)).fetchone()
            for report in reports:
                report_source = report.get("source_id", source)
                report_item = report.get("item_id", item)
                values = (report["id"], self.epoch, room, peer, report_source,
                    report["source_revision"], report["playback_revision"],
                    report["start_ms"] + report["uncertainty_ms"],
                    report["end_ms"] - report["uncertainty_ms"],
                    report["media_start"], report["media_end"], report["duration_seconds"],
                    int(report["final"]), report["uncertainty_ms"],
                    report["sync_observed_ms"], report["sync_in_budget_ms"],
                    report["rebuffer_ms"], pseudo, report_item)
                existing = self.db.execute("SELECT * FROM intervals WHERE room=? AND peer=? AND id=?",
                    (room, peer, report["id"])).fetchone()
                if existing and tuple(existing) != values:
                    raise ValueError("interval_id_conflict")
                if not existing and watermark and values[7] < watermark[0]:
                    raise ValueError("expired_interval")
                if not existing and count >= MAX_RECENT_INTERVALS:
                    raise AnalyticsBusyError("analytics_recent_window_full")
                if not existing and self.db.execute("""SELECT 1 FROM intervals
                        WHERE room=? AND peer=? AND start<? AND end>? LIMIT 1""",
                        (room, peer, values[8], values[7])).fetchone():
                    raise ValueError("overlapping_interval")
                self.db.execute("INSERT OR IGNORE INTO intervals VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    values)
                if not existing:
                    count += 1
                    analytics_rollup.coverage(self.db, room, peer, report_source, pseudo, report)
            result = self.room_summary(room, peer)
            previous = self.db.execute("SELECT viewer_ms,shared_ms FROM room_totals WHERE room=?", (room,)).fetchone()
            self._measure("viewer_ms", max(0, result["viewer_ms"] - (previous[0] if previous else 0)))
            self._measure("shared_ms", max(0, result["room_shared_ms"] - (previous[1] if previous else 0)))
            self.db.execute("INSERT OR REPLACE INTO room_totals VALUES(?,?,?,?,?)",
                (room, result["viewer_ms"], result["room_shared_ms"], int(result["room_shared_ms"] >= 60_000),
                 json.dumps(result["population_ms"], separators=(",", ":"))))
            self._sequence()
            result["sequence"] = int(self.db.execute("SELECT value FROM meta WHERE key='sequence'").fetchone()[0])
        return result

    def room_summary(self, room: str, peer: str) -> dict[str, Any]:
        result = analytics_rollup.summary(self.db, room, peer, self.opaque)
        counters = {row["name"]: row["value"] for row in self.db.execute(
            "SELECT name,value FROM member_totals WHERE room=? AND peer=?", (room, peer))}
        waits = self.db.execute("SELECT count(*),min(promoted-accepted),max(promoted-accepted) FROM queue_items WHERE room=? AND owner=? AND promoted IS NOT NULL", (room, peer)).fetchone()
        def quantile(fraction: float) -> float | None:
            if not waits[0]:
                return None
            row = self.db.execute("SELECT promoted-accepted FROM queue_items WHERE room=? AND owner=? AND promoted IS NOT NULL ORDER BY promoted-accepted LIMIT 1 OFFSET ?",
                (room, peer, math.ceil(waits[0] * fraction) - 1)).fetchone()
            return row[0] * 1000
        result.update(schema=SCHEMA, state="available", server_id=self.identity,
            epoch=self.epoch, scope_id=room + ":" + peer,
            sequence=int(self.db.execute("SELECT value FROM meta WHERE key='sequence'").fetchone()[0]),
            role_ms={role: round(counters.get("role_" + role + "_ms", 0)) for role in ("host", "controller", "member")},
            wait_person_ms=round(counters.get("wait_person_ms", 0)),
            commands={name[8:]: int(value) for name, value in counters.items() if name.startswith("command:")},
            pause_reasons={name[6:]: int(value) for name, value in counters.items() if name.startswith("pause:")},
            events={name[6:]: int(value) for name, value in counters.items() if name.startswith("event:")},
            queue_wait_ms={"count": waits[0], "p50": quantile(.5), "p95": quantile(.95),
                "min": waits[1] * 1000 if waits[1] is not None else None,
                "max": waits[2] * 1000 if waits[2] is not None else None})
        return result

    def remember_room(self, room: str, host: str, private: bool) -> None:
        with self.db:
            inserted = self.db.execute("INSERT OR IGNORE INTO rooms VALUES(?,?,?,?,?)",
                (room, self.epoch, utc(), host, int(private))).rowcount
            if inserted:
                self._measure("rooms_created")
                self._sequence()

    def remember_queue(self, room: str, items: list[dict[str, Any]]) -> None:
        now = time.monotonic()
        with self.db:
            for item in items:
                self.db.execute("""INSERT OR IGNORE INTO queue_items
                    (id,room,owner,accepted,promoted,terminal,outcome,source,pseudo,kind)
                    VALUES(?,?,?,?,NULL,NULL,'pending','',?,?)""",
                    (item["id"], room, item["owner"], now, item.get("pseudo", ""), item.get("kind", "")))
                if item.get("promoted"):
                    self.db.execute("""UPDATE queue_items SET terminal=coalesce(terminal,?),outcome='replaced'
                        WHERE room=? AND id!=? AND promoted IS NOT NULL AND terminal IS NULL""", (now, room, item["id"]))
                    self.db.execute("UPDATE queue_items SET promoted=coalesce(promoted,?),source=? WHERE room=? AND id=?",
                        (now, item["source"], room, item["id"]))
                elif item.get("terminal"):
                    self.db.execute("UPDATE queue_items SET terminal=coalesce(terminal,?),outcome=? WHERE room=? AND id=?",
                        (now, item["terminal"], room, item["id"]))
            if not any(item.get("promoted") for item in items):
                self.db.execute("""UPDATE queue_items SET terminal=coalesce(terminal,?),outcome='ended'
                    WHERE room=? AND promoted IS NOT NULL AND terminal IS NULL""", (now, room))
            self._sequence()

    def owner_summary(self, days: int = 30) -> dict[str, Any]:
        return read_owner(self.db, days)

    def ready(self) -> None:
        if self._ready:
            return
        with self.db:
            self.db.execute("UPDATE epochs SET ready=? WHERE id=?", (utc(), self.epoch))
            self._measure("startup_ready_ms", (time.monotonic() - self.started) * 1000)
            self._sequence()
        self._ready = True

    async def close(self) -> None:
        def finish() -> None:
            try:
                self._flush_measurements()
                with self.db:
                    self.db.execute("UPDATE epochs SET ended=?,clean=1 WHERE id=?", (utc(), self.epoch))
            finally:
                self.db.close()
        # Admission stops after queuing the terminal write, preserving all
        # already admitted evidence without shutting down an active disk job.
        with self._lock:
            if self._close_future is None:
                self.closed = True
                self._close_future = self._pool.submit(finish)
                # A cancelled caller must not leave the physical pool alive.
                self._close_future.add_done_callback(lambda _done: self._pool.shutdown(wait=False))
            future = self._close_future
        await asyncio.shield(asyncio.wrap_future(future))


def read_owner(db: sqlite3.Connection, days: int = 30) -> dict[str, Any]:
    """Aggregate-only read path; never includes room, peer, source or payload."""
    owns_transaction = not db.in_transaction
    if owns_transaction:
        db.execute("BEGIN")
    try:
        return _read_owner(db, days)
    finally:
        # End only our read transaction, including on decoding/SQL failures.
        # A caller's pending writes and transaction lifetime belong to it.
        if owns_transaction:
            db.rollback()


def _owner_histograms(db: sqlite3.Connection, start: str, end: str,
                      *, daily: bool = False) -> dict[tuple, list[int]]:
    columns = "day,metric,label" if daily else "metric,label"
    order = "day DESC,metric DESC,label DESC" if daily else "metric,label"
    join = "h.metric=s.metric AND h.label=s.label" + (" AND h.day=s.day" if daily else "")
    qualified = "h.day,h.metric,h.label" if daily else "h.metric,h.label"
    limit = OWNER_ROW_LIMITS["daily_dimensions" if daily else "metrics"]
    rows = db.execute(f"""WITH selected AS (
        SELECT {columns} FROM metrics WHERE day>=? AND day<=?
        GROUP BY {columns} ORDER BY {order} LIMIT ?)
        SELECT {qualified},h.bucket,sum(h.count) AS count FROM histograms h
        JOIN selected s ON {join} WHERE h.day>=? AND h.day<=?
        GROUP BY {qualified},h.bucket""", (start, end, limit, start, end))
    histograms: dict[tuple, list[int]] = {}
    for row in rows:
        key = tuple(row[name] for name in columns.split(","))
        counts = histograms.setdefault(key, [0] * (len(LATENCY_BOUNDS_MS) + 1))
        bucket, count = row["bucket"], row["count"]
        if type(bucket) is not int or not 0 <= bucket < len(counts) or type(count) is not int or count < 0:
            raise ValueError("invalid_owner_histogram")
        counts[bucket] += count
    return histograms


def _owner_distribution(row: dict[str, Any], counts: list[int] | None) -> None:
    if counts is None:
        return

    def percentile(numerator: int, denominator: int) -> float | None:
        target, total = (sum(counts) * numerator + denominator - 1) // denominator, 0
        for index, number in enumerate(counts):
            total += number
            if target > 0 and total >= target:
                return LATENCY_BOUNDS_MS[index] if index < len(LATENCY_BOUNDS_MS) else None
        return None

    row.update(p50_upper_ms=percentile(1, 2), p95_upper_ms=percentile(95, 100),
               histogram={"upper_bounds_ms": list(LATENCY_BOUNDS_MS), "counts": counts,
                          "clipped_count": counts[-1]})


def _read_owner(db: sqlite3.Connection, days: int) -> dict[str, Any]:
    days = max(1, min(366, days))
    captured = datetime.fromisoformat(utc())
    end = captured.date().isoformat()
    start = (captured.date() - timedelta(days=days - 1)).isoformat()
    metrics = [dict(row) for row in db.execute("""SELECT metric,label,sum(value) AS value,
        sum(count) AS count,min(minimum) AS minimum,max(maximum) AS maximum
        FROM metrics WHERE day>=? AND day<=? GROUP BY metric,label ORDER BY metric,label LIMIT ?""",
        (start, end, OWNER_ROW_LIMITS["metrics"] + 1))]
    histograms = _owner_histograms(db, start, end)
    for metric in metrics:
        _owner_distribution(metric, histograms.get((metric["metric"], metric["label"])))
    daily = [dict(row) for row in db.execute("""SELECT day,metric,sum(value) AS value,
        sum(count) AS count FROM metrics WHERE day>=? AND day<=? GROUP BY day,metric
        ORDER BY day DESC,metric DESC LIMIT ?""", (start, end, OWNER_ROW_LIMITS["daily"] + 1))]
    dimensions = [dict(row) for row in db.execute("""SELECT day,metric,label,value,count,minimum,maximum
        FROM metrics WHERE day>=? AND day<=? ORDER BY day DESC,metric DESC,label DESC LIMIT ?""",
        (start, end, OWNER_ROW_LIMITS["daily_dimensions"] + 1))]
    day_histograms = _owner_histograms(db, start, end, daily=True)
    for row in dimensions:
        _owner_distribution(row, day_histograms.get((row["day"], row["metric"], row["label"])))
    epochs = [dict(row) for row in db.execute("SELECT id,started,ended,clean,build,ready FROM epochs ORDER BY started DESC,id DESC LIMIT ?",
                                              (OWNER_ROW_LIMITS["epochs"] + 1,))]
    # Wall time can move backwards and millisecond starts can tie. Physical
    # insertion order identifies the latest service epoch, independently of
    # display sorting or clipping of its history.
    current_epoch = db.execute("SELECT id FROM epochs ORDER BY rowid DESC LIMIT 1").fetchone()
    first_started = db.execute("SELECT min(started) FROM epochs").fetchone()[0]
    identity = db.execute("SELECT value FROM meta WHERE key='identity'").fetchone()[0]
    sequence = int(db.execute("SELECT value FROM meta WHERE key='sequence'").fetchone()[0])
    totals = db.execute("SELECT coalesce(sum(viewer_ms),0),coalesce(sum(shared_ms),0),coalesce(sum(with_play),0) FROM room_totals").fetchone()
    # Period totals and tariff inputs must survive presentation truncation.
    values: dict[str, float] = defaultdict(float, {row["metric"]: row["value"] for row in db.execute("""
        SELECT metric,sum(value) AS value FROM metrics WHERE day>=? AND day<=?
        AND metric IN ('viewer_ms','shared_ms','analytics_dropped','observation_gap_seconds',
            'media_response_bytes','http_response_bytes','ws_response_bytes','upload_transport_bytes','ws_request_bytes')
        GROUP BY metric""", (start, end))})
    observed_days = db.execute("SELECT count(DISTINCT day) FROM metrics WHERE metric='uptime_seconds'").fetchone()[0]
    profiles = [dict(row) for row in db.execute("""SELECT rooms,sockets,sum(count) AS count,
        sum(cpu_sum)/sum(count) AS cpu_mean_percent,max(cpu_max) AS cpu_max_percent,
        sum(loop_sum)/sum(count) AS loop_mean_ms,max(loop_max) AS loop_max_ms
        FROM load_profiles WHERE day>=? AND day<=? GROUP BY rooms,sockets
        ORDER BY count DESC,rooms,sockets LIMIT ?""", (start, end, OWNER_ROW_LIMITS["capacity_profiles"] + 1))]
    result = {"schema": SCHEMA, "available": True, "server_id": identity,
        "epoch": current_epoch[0] if current_epoch else "",
        "sequence": sequence, "captured_utc": captured.isoformat(timespec="milliseconds"), "period_days": days,
        "period_start_day": start, "period_end_day": end,
        "metrics": metrics, "daily": daily, "daily_dimensions": dimensions, "epochs": epochs,
        "viewer_ms": round(totals[0]), "shared_ms": round(totals[1]),
        "period_viewer_ms": round(values["viewer_ms"]), "period_shared_ms": round(values["shared_ms"]),
        "period_basis": "accepted_evidence_utc", "rooms_with_shared_play": totals[2],
        "capacity_profiles": profiles, "observed_days": observed_days,
        "first_observed_utc": first_started,
        "coverage": {"motion": "consented_intervals_only", "unknown_is_zero": False,
            "raw_late_window_ms": analytics_rollup.LATE_WINDOW_MS,
            "dropped_observations": values["analytics_dropped"],
            "observation_gap_seconds": values["observation_gap_seconds"],
            "truncated": {}, "row_limits": dict(OWNER_ROW_LIMITS)},
        "recap_available": observed_days >= 30}
    tariff = db.execute("SELECT value FROM meta WHERE key='tariff'").fetchone()
    cost_history = {**result, "metrics": [{"metric": name, "value": number} for name, number in values.items()]}
    result["cost"] = cost_for_period(cost_history, json.loads(tariff[0]) if tariff else None)
    # A bounded row count alone can exceed the SSH response limit with daily
    # histograms. Per-section byte budgets keep the complete DTO below 1 MiB.
    for name, limit in OWNER_ROW_LIMITS.items():
        kept, used = [], 0
        for row in result[name][:limit]:
            size = len(json.dumps(row, separators=(",", ":"), allow_nan=False).encode("utf-8")) + 1
            if used + size > _OWNER_BYTE_LIMITS[name]:
                break
            kept.append(row)
            used += size
        result["coverage"]["truncated"][name] = len(kept) < len(result[name])
        result[name] = list(reversed(kept)) if name in {"daily", "daily_dimensions"} else kept
    return result


def cost_for_period(history: dict[str, Any], tariff: dict[str, Any] | None) -> dict[str, Any]:
    """Measured units and an explicitly supplied tariff; never an invented bill."""
    if tariff is None:
        return {"available": False, "reason": "owner_tariff_required"}
    values: dict[str, float] = defaultdict(float)
    for row in history.get("metrics", []):
        values[row["metric"]] += row["value"]
    egress = values["media_response_bytes"] + values["http_response_bytes"] + values["ws_response_bytes"]
    ingress = values["upload_transport_bytes"] + values["ws_request_bytes"]
    direction = tariff["direction"]
    measured = egress if direction == "egress" else ingress if direction == "ingress" else egress + ingress
    factor = history["period_days"] / tariff["period_days"]
    included = tariff["included_bytes"] * factor
    total = tariff["fixed_cost"] * factor + max(0, measured - included) / 2**30 * tariff["cost_per_gib"]
    viewer = history.get("period_viewer_ms")
    return {"available": True, "currency": tariff["currency"], "period_days": history["period_days"],
        "tariff_period_days": tariff["period_days"], "direction": direction,
        "measured_bytes": round(measured), "included_bytes": round(included), "estimated_cost": total,
        "cost_per_viewer_hour": total / (viewer / 3_600_000) if viewer else None,
        "basis": "configured_tariff_and_service_bytes", "provider_invoice": False,
        "traffic_coverage": "application_body_bytes_excludes_tls_tcp_headers"}


def measured_capacity(history: dict[str, Any], rooms: int, sockets: int) -> dict[str, Any]:
    """Return an observed workload only; no extrapolation beyond measurements."""
    for row in history.get("capacity_profiles", []):
        if row["rooms"] == rooms and row["sockets"] == sockets and row["count"] >= 3:
            return {"available": True, "basis": "observed_same_room_socket_counts",
                "forecast": False, **row}
    return {"available": False, "reason": "outside_measured_workload", "forecast": False}



def main() -> None:
    parser = argparse.ArgumentParser(description="Read-only owner analytics (local or trusted SSH)")
    parser.add_argument("--database", type=Path,
                        default=Path(os.environ.get("WATCHSYNC_ANALYTICS_DB", "/var/lib/watchsync/analytics/analytics.sqlite3")))
    parser.add_argument("--days", type=int, default=30)
    options = parser.parse_args()
    if not options.database.is_file():
        print(json.dumps({"schema": SCHEMA, "available": False, "reason": "server_upgrade_required"}))
        return
    db = sqlite3.connect(options.database.resolve().as_uri() + "?mode=ro", uri=True, timeout=3)
    db.row_factory = sqlite3.Row
    try:
        print(json.dumps(read_owner(db, options.days), separators=(",", ":"), allow_nan=False))
    finally:
        db.close()


if __name__ == "__main__":
    main()
