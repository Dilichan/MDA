"""Bounded local log archive. One writer; producers never wait for SQLite.

Each 100,000 raw events become a durable numeric summary. Summaries have
the same row bound and merge their oldest rows without losing totals.
Compact daily counters remain. This is not a second
diagnostic sender and never uses network bandwidth. A burst may overflow the
explicit memory budget; the dashboard reports the number of lost records.
"""

from __future__ import annotations

import hashlib
import json
import logging
import math
import sqlite3
import threading
import time
import uuid
from collections import deque
from collections.abc import Callable
from contextlib import closing, suppress
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from mediadl.core.coverage import union_intervals
from mediadl.core.owner_statistics import clean_owner_snapshot
from mediadl.core.room_statistics import clean_room_summary
from mediadl.core.viewing_history import validate_history
from mediadl.database.achievements import (
    acknowledge_notification,
    create_schema,
    pending_notifications,
    read_achievements,
    sync_achievements,
)
from mediadl.database.owner_statistics import (
    apply_owner_snapshot,
    create_owner_schema,
    owner_achievement_counters,
    owner_statistics_snapshot,
)
from mediadl.database.room_statistics import (
    apply_room_summary,
    create_room_schema,
    room_achievement_counters,
    room_statistics_snapshot,
)
from mediadl.database.viewing import (
    CONTENT_METRICS,
    apply_viewing,
    create_viewing_schema,
    viewing_achievement_counters,
    viewing_snapshot,
)
from mediadl.database.viewing_history import (
    apply_action,
    apply_history,
    create_history_schema,
    history_compatible,
    history_counters,
    history_snapshot,
    validate_action,
)
from mediadl.utils.bounded_logging import BoundedFormatter
from mediadl.utils.logging import SecretFilter, sanitize

RAW_ROWS = 100_000
PLAYBACK_COUNTERS = (
    "watched", "media", "room", "shared", "shared_observed", "paused", "buffered",
    "buffer_events", "started", "completed", "sync_observed", "sync_good",
    "drift_work", "correction_work", "correction_time", "unknown", "failures", "debug_watched", "covered",
)
FEATURE_METRICS = {
    "cache_hit": ("cache_hits", "cache_reused_bytes"),
    "sleep_recovery": ("sleep_recoveries", "sleep_recovery_seconds"),
    "handoff_restore": ("handoff_restores", None),
    "reconnect_restore": ("reconnect_restores", None),
    "owner_verified": ("owner_servers", None),
    "local_resume": ("local_resumes", None),
}

log = logging.getLogger(__name__)


def feature_event(kind: str, value: float = 1.0, *, event_id: str | None = None) -> bool:
    """One typed milestone owner shared by playback, copies and server tools."""
    if logging.getLogger().getEffectiveLevel() > logging.INFO:
        return False
    archive = get_archive()
    identity = event_id if event_id is not None else uuid.uuid4().hex
    if archive is None or not archive.record_feature(kind, value, event_id=identity):
        return False
    log.info("feature_event kind=%s id=%s value=%s", kind, identity, value)
    return True


def _number(value: object) -> float | None:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        try:
            result = float(value)
        except OverflowError:
            return None
        if math.isfinite(result) and result >= 0:
            return result
    return None


class ArchiveHandler(logging.Handler):
    def __init__(self, path: Path, *, max_rows: int = RAW_ROWS, queue_bytes: int = 2 * 1024 * 1024,
                 interval_seconds: float = 1.0, track_activity: bool = True,
                 rollup_rows: int = RAW_ROWS) -> None:
        super().__init__()
        self.path = path
        self._max_rows = min(RAW_ROWS, max(1, max_rows))
        self._rollup_limit = min(RAW_ROWS, max(1, rollup_rows))
        self._queue_limit = min(2 * 1024 * 1024, max(1, queue_bytes))
        self._interval = max(0.01, min(1.0, interval_seconds))
        self._track_activity = track_activity
        self._guard = threading.Condition()
        self._queue: deque[tuple[Any, ...]] = deque()
        self._playback_queue: deque[tuple[dict[str, Any], int]] = deque()
        self._notification_acks: set[str] = set()
        self._achievement_listeners: set[Callable[[], None]] = set()
        self._history_listeners: set[Callable[[str], None]] = set()
        self._queued_bytes = 0
        self._submitted = self._written = self._dropped = 0
        self._closing = False
        self._schema_ready = False
        self._error = ""
        self._wake = threading.Event()
        self.setFormatter(BoundedFormatter("%(message)s"))
        self.addFilter(SecretFilter())
        self._thread = threading.Thread(target=self._run, name="mda-statistics", daemon=True)
        self._thread.start()

    def emit(self, record: logging.LogRecord) -> None:
        try:
            text = sanitize(self.format(record))
            source = sanitize(record.name)[:128]
            stage = sanitize(str(getattr(record, "stage", "-")))[:128]
            task = sanitize(str(getattr(record, "task", "-")))[:128]
            size = len((text + source + stage + task).encode("utf-8", errors="replace"))
            created = record.created if math.isfinite(record.created) else time.time()
            day = datetime.fromtimestamp(created, UTC).strftime("%Y-%m-%d")
            row = (created, day, record.levelname[:16], source, task, stage, text, size)
        except (ValueError, OverflowError, TypeError):
            with self._guard:
                self._dropped += 1
            return
        with self._guard:
            if self._closing:
                return
            if (self._queued_bytes + size > self._queue_limit
                    or len(self._queue) + len(self._playback_queue) >= 2048):
                self._dropped += 1
                return
            self._queue.append(row)
            self._queued_bytes += size
            self._submitted += 1

    def record_playback(self, payload: dict[str, Any]) -> bool:
        """Nonblocking typed events, sharing the existing bounded writer."""
        try:
            # Copy before admitting; callers cannot change queued evidence.
            encoded = json.dumps(payload, allow_nan=False, separators=(",", ":"))
            if len(encoded) > 64 * 1024:
                return False
            item = json.loads(encoded)
            self._validate_playback(item)
        except (ValueError, TypeError, KeyError, OverflowError):
            return False
        size = len(encoded.encode("utf-8"))
        return self._admit_statistics(item, size)

    def record_feature(self, kind: str, value: float = 1.0, *, event_id: str) -> bool:
        if (logging.getLogger().getEffectiveLevel() > logging.INFO
                or not isinstance(kind, str) or kind not in FEATURE_METRICS
                or _number(value) is None or value >= 2**63
                or not isinstance(event_id, str) or len(event_id) != 32
                or any(c not in "0123456789abcdef" for c in event_id)):
            return False
        item = {"kind": kind, "value": value, "id": event_id,
                "day": datetime.now(UTC).strftime("%Y-%m-%d")}
        return self._admit_statistics(item, 256)

    def record_history_action(self, kind: str, data: dict[str, Any], *, event_id: str) -> bool:
        """Admission is separate from the post-commit action acknowledgement."""
        try:
            raw = json.dumps({"history_action": kind, "id": event_id, "data": data},
                             separators=(",", ":"), allow_nan=False)
            size = len(raw.encode("utf-8"))
            if size > 64 * 1024:
                return False
            item = json.loads(raw)
            validate_action(item)
        except (ValueError, TypeError, KeyError, OverflowError):
            return False
        return self._admit_statistics(item, size)

    def record_room_summary(self, payload: dict[str, Any]) -> bool:
        """Persist only consent-confirmed cumulative evidence, through this writer."""
        if (not isinstance(payload, dict) or logging.getLogger().getEffectiveLevel() > logging.INFO
                or payload.get("consent") is not True or payload.get("consent_confirmed") is not True):
            return False
        try:
            summary = clean_room_summary(payload)
            identity = hashlib.sha256(json.dumps([summary[name] for name in (
                "server_id", "scope_id", "epoch", "sequence")], separators=(",", ":")).encode()).hexdigest()[:32]
            raw = json.dumps({"room_summary": summary, "id": identity}, separators=(",", ":"), allow_nan=False)
            if len(raw.encode("utf-8")) > 64 * 1024:
                return False
            item = json.loads(raw)
        except (ValueError, TypeError, KeyError, OverflowError, RecursionError):
            return False
        return self._admit_statistics(item, len(raw.encode("utf-8")))

    def record_owner_snapshot(self, payload: dict[str, Any]) -> bool:
        """Freeze one result of the trusted SSH owner, without disk on the caller."""
        if logging.getLogger().getEffectiveLevel() > logging.INFO:
            return False
        try:
            snapshot = clean_owner_snapshot(payload)
            raw = json.dumps({"owner_snapshot": snapshot, "id": uuid.uuid4().hex},
                             separators=(",", ":"), allow_nan=False)
            size = len(raw.encode("utf-8"))
            if size > 1024 * 1024:
                return False
            item = json.loads(raw)
        except (ValueError, TypeError, KeyError, OverflowError, RecursionError):
            return False
        return self._admit_statistics(item, size)

    def add_history_listener(self, callback: Callable[[str], None]) -> Callable[[], None]:
        with self._guard:
            if self._closing or len(self._history_listeners) >= 8:
                return lambda: None
            self._history_listeners.add(callback)

        def remove() -> None:
            with self._guard:
                self._history_listeners.discard(callback)
        return remove

    def _admit_statistics(self, item: dict[str, Any], size: int) -> bool:
        with self._guard:
            if self._closing:
                return False
            if (self._queued_bytes + size > self._queue_limit
                    or len(self._queue) + len(self._playback_queue) >= 2048):
                self._dropped += 1
                return False
            self._playback_queue.append((item, size))
            self._queued_bytes += size
            self._submitted += 1
        return True

    def add_achievement_listener(self, callback: Callable[[], None]) -> Callable[[], None]:
        with self._guard:
            if self._closing or len(self._achievement_listeners) >= 8:
                return lambda: None
            self._achievement_listeners.add(callback)

        def remove() -> None:
            with self._guard:
                self._achievement_listeners.discard(callback)
        return remove

    def acknowledge_notification(self, identity: str) -> bool:
        if not isinstance(identity, str) or not 0 < len(identity) <= 128:
            return False
        with self._guard:
            if self._closing or (len(self._notification_acks) >= 256 and identity not in self._notification_acks):
                return False
            if identity not in self._notification_acks:
                self._notification_acks.add(identity)
                self._submitted += 1
            self._wake.set()
        return True

    def pending_notifications(self) -> list[dict[str, Any]]:
        with self._guard:
            if not self._schema_ready:
                return []
        if not self.path.is_file():
            return []
        with closing(sqlite3.connect(self.path.resolve().as_uri() + "?mode=ro", uri=True,
                                     timeout=0.2)) as conn:
            return pending_notifications(conn)

    @staticmethod
    def _validate_playback(item: dict[str, Any]) -> None:
        if not isinstance(item, dict) or type(item.get("schema")) is not int or item["schema"] not in {1, 2, 3}:
            raise ValueError("Invalid playback schema")
        for name, length in (("id", 32), ("source", 64)):
            value = item[name]
            if not isinstance(value, str) or len(value) != length or any(c not in "0123456789abcdef" for c in value):
                raise ValueError("Invalid playback identity")
        if (type(item["sequence"]) is not int or not 0 < item["sequence"] < 2**63
                or item.get("backend") not in {"native", "browser"}):
            raise ValueError("Invalid playback sequence")
        datetime.strptime(item["day"], "%Y-%m-%d")
        for key in (*PLAYBACK_COUNTERS[:-1], "duration"):
            if _number(item[key]) is None or item[key] > 1e12:
                raise ValueError("Invalid playback counter")
        intervals = item["intervals"]
        if not isinstance(intervals, list) or len(intervals) > 512:
            raise ValueError("Invalid playback coverage")
        last = -1.0
        for row in intervals:
            if (not isinstance(row, list) or len(row) != 2
                    or any(_number(v) is None or v > 1e12 for v in row)
                    or row[0] < last or row[1] <= row[0]):
                raise ValueError("Invalid playback interval")
            last = row[1]
        if type(item.get("coverage_limited")) is not bool:
            raise ValueError("Invalid playback coverage flag")
        expected = {"schema", "id", "source", "sequence", "backend", "day", "duration",
                    "intervals", "coverage_limited", *PLAYBACK_COUNTERS[:-1]}
        if item["schema"] >= 2:
            identity = item["content_id"]
            if (not isinstance(identity, str) or (identity and (len(identity) != 64
                    or any(c not in "0123456789abcdef" for c in identity)))
                    or type(item["final"]) is not bool
                    or item["started"] not in {0, 1} or item["completed"] not in {0, 1}):
                raise ValueError("Invalid content evidence")
            expected.update({"content_id", "final"})
        if item["schema"] == 3:
            validate_history(item["history"])
            known = sum(row[1] - row[0] for row in item["history"]["segments"])
            known_media = sum(row[3] - row[2] for row in item["history"]["segments"])
            motion_seconds = sum(row[1] - row[0] for row in item["history"].get("motion", []))
            motion_media = sum(row[3] - row[2] for row in item["history"].get("motion", []))
            if (abs(known + item["history"]["unknown"] - item["watched"]) > 0.01
                    or known_media > item["media"] + 0.01
                    or motion_seconds > item["watched"] + 0.01 or motion_media > item["media"] + 0.01):
                raise ValueError("Viewing detail conflicts with observed playback totals")
            expected.add("history")
        if set(item) != expected:
            raise ValueError("Unknown playback field")

    def flush(self) -> None:
        self.drain()

    def drain(self, timeout: float = 5.0) -> bool:
        if not hasattr(self, "_guard"):
            return True
        deadline = time.monotonic() + max(0.0, timeout)
        with self._guard:
            target = self._submitted
            self._wake.set()
            while self._written < target:
                remaining = deadline - time.monotonic()
                if remaining <= 0 or not self._thread.is_alive():
                    return False
                self._guard.wait(remaining)
            return not self._error

    def begin_shutdown(self) -> None:
        with self._guard:
            self._closing = True
            self._wake.set()

    @property
    def drained(self) -> bool:
        return not self._thread.is_alive()

    def close(self) -> None:
        self.begin_shutdown()
        if threading.current_thread() is not self._thread:
            self._thread.join(timeout=3.0)
        super().close()

    def snapshot(self) -> dict[str, Any]:
        with self._guard:
            result: dict[str, Any] = {"levels": {}, "uptime_seconds": 0.0,
                "cpu_percent": None, "rss_bytes": None, "sample_count": 0,
                "raw_bytes": 0, "raw_rows": 0, "raw_limit": self._max_rows, "dropped": self._dropped,
                "error": self._error, "playback": {}, "content": dict.fromkeys(CONTENT_METRICS, 0.0),
                "achievements": [], "rollup_rows": 0,
                "rollup_limit": self._rollup_limit, "rolled_events": 0, "rolled_bytes": 0}
        if not self.path.is_file():
            return result
        try:
            return self._read_snapshot(result)
        except (sqlite3.Error, OSError):
            result["error"] = "Сбор статистики временно недоступен"
            return result

    def _read_snapshot(self, result: dict[str, Any]) -> dict[str, Any]:
        # Read connections are short-lived and used only by dashboard workers.
        with closing(sqlite3.connect(self.path.resolve().as_uri() + "?mode=ro", uri=True,
                                     timeout=0.2)) as conn:
            conn.execute("BEGIN")
            for level, count in conn.execute("SELECT level,sum(count) FROM levels GROUP BY level"):
                result["levels"][level] = count
            row = conn.execute("""SELECT coalesce(sum(uptime),0),sum(cpu_sum),sum(cpu_count),
                sum(rss_sum),sum(rss_count) FROM activity""").fetchone()
            result.update(uptime_seconds=row[0], cpu_percent=row[1] / row[2] if row[2] else None,
                          rss_bytes=row[3] / row[4] if row[4] else None,
                          sample_count=row[2] or 0)
            row = conn.execute("""SELECT count(*),coalesce(sum(size),0)
                FROM events INDEXED BY event_metadata""").fetchone()
            result.update(raw_rows=row[0], raw_bytes=row[1])
            row = conn.execute("""SELECT count(*),coalesce(sum(events),0),coalesce(sum(bytes),0)
                FROM log_rollups INDEXED BY rollup_metadata""").fetchone()
            result.update(rollup_rows=row[0], rolled_events=row[1], rolled_bytes=row[2])
            result["playback"] = dict(conn.execute(
                "SELECT metric,sum(value) FROM playback_days GROUP BY metric"
            ).fetchall())
            result["playback_days"] = [{"day": row[0], "seconds": row[1]} for row in conn.execute(
                "SELECT day,value FROM playback_days WHERE metric='watched' ORDER BY day"
            )]
            result["content"] = viewing_snapshot(conn)
            result["viewing_history"] = history_snapshot(conn)
            result["confirmed_rooms"] = room_statistics_snapshot(conn)
            result["owner_statistics"] = owner_statistics_snapshot(conn)
            result["achievements"] = read_achievements(conn, "playback")
        return result

    def _open(self) -> sqlite3.Connection:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        if self.path.is_symlink():
            raise OSError("Archive cannot be a symbolic link")
        conn = sqlite3.connect(self.path, timeout=0.2, isolation_level=None)
        try:
            conn.execute("PRAGMA journal_mode=DELETE")
            conn.execute("PRAGMA synchronous=NORMAL")
            conn.execute("""CREATE TABLE IF NOT EXISTS events(id INTEGER PRIMARY KEY,
                created REAL NOT NULL, day TEXT NOT NULL, level TEXT NOT NULL,
                source TEXT NOT NULL, task TEXT NOT NULL, stage TEXT NOT NULL,
                message TEXT NOT NULL, size INTEGER NOT NULL)""")
            # Both trimming and dashboard totals read this compact metadata,
            # without traversing arbitrarily large message overflow pages.
            conn.execute("CREATE INDEX IF NOT EXISTS event_metadata ON events(id,size)")
            conn.execute("DROP INDEX IF EXISTS event_created")
            conn.execute("DROP INDEX IF EXISTS event_sequence")
            conn.execute("""CREATE TABLE IF NOT EXISTS levels(day TEXT, level TEXT,
                count INTEGER NOT NULL, PRIMARY KEY(day,level))""")
            conn.execute("""CREATE TABLE IF NOT EXISTS activity(day TEXT PRIMARY KEY,
                uptime REAL NOT NULL DEFAULT 0,cpu_sum REAL NOT NULL DEFAULT 0,
                cpu_count INTEGER NOT NULL DEFAULT 0,rss_sum REAL NOT NULL DEFAULT 0,
                rss_count INTEGER NOT NULL DEFAULT 0)""")
            conn.execute("""CREATE TABLE IF NOT EXISTS playback_runs(
                id TEXT PRIMARY KEY,sequence INTEGER NOT NULL,data TEXT NOT NULL)""")
            conn.execute("""CREATE TABLE IF NOT EXISTS playback_days(
                day TEXT NOT NULL,metric TEXT NOT NULL,value REAL NOT NULL,
                PRIMARY KEY(day,metric))""")
            conn.execute("""CREATE TABLE IF NOT EXISTS feature_events(
                id TEXT PRIMARY KEY,kind TEXT NOT NULL,value REAL NOT NULL,day TEXT NOT NULL)""")
            conn.execute("""CREATE TABLE IF NOT EXISTS log_rollups(
                id INTEGER PRIMARY KEY,first_created REAL NOT NULL,last_created REAL NOT NULL,
                events INTEGER NOT NULL,bytes INTEGER NOT NULL,levels TEXT NOT NULL,
                sources TEXT NOT NULL,compactions INTEGER NOT NULL)""")
            conn.execute("CREATE INDEX IF NOT EXISTS rollup_metadata ON log_rollups(events,bytes)")
            conn.execute("BEGIN IMMEDIATE")
            version = conn.execute("PRAGMA user_version").fetchone()[0]
            create_schema(conn)
            create_viewing_schema(conn)
            create_history_schema(conn)
            create_room_schema(conn)
            create_owner_schema(conn)
            if version < 9:
                counters = dict(conn.execute("SELECT metric,sum(value) FROM playback_days GROUP BY metric"))
                counters.update(viewing_achievement_counters(conn))
                counters.update(history_counters(conn))
                counters.update(room_achievement_counters(conn))
                counters.update(owner_achievement_counters(conn))
                sync_achievements(conn, "playback", counters, inferred=True)
                conn.execute("PRAGMA user_version=9")
            self._trim(conn)
            conn.execute("COMMIT")
        except BaseException:
            conn.close()
            raise
        return conn

    def _trim(self, conn: sqlite3.Connection) -> None:
        # The caller owns the transaction: summary and raw deletion commit
        # together, so crash/retry cannot lose or duplicate a block.
        while True:
            row = conn.execute("""SELECT id FROM events INDEXED BY event_metadata
                ORDER BY id LIMIT 1 OFFSET ?""", (self._max_rows - 1,)).fetchone()
            if row is None:
                break
            cutoff = row[0]
            summary = conn.execute("""SELECT min(created),max(created),count(*),sum(size)
                FROM events WHERE id<=?""", (cutoff,)).fetchone()
            levels = self._counts(conn.execute(
                "SELECT level,count(*) FROM events WHERE id<=? GROUP BY level", (cutoff,)))
            sources = self._counts(conn.execute(
                "SELECT source,count(*) FROM events WHERE id<=? GROUP BY source", (cutoff,)))
            conn.execute("INSERT INTO log_rollups VALUES(NULL,?,?,?,?,?,?,0)",
                         (*summary, json.dumps(levels), json.dumps(sources)))
            conn.execute("DELETE FROM events WHERE id<=?", (cutoff,))
        while conn.execute("SELECT count(*) FROM log_rollups").fetchone()[0] > self._rollup_limit:
            self._merge_rollups(conn)

    @staticmethod
    def _counts(rows) -> dict[str, int]:
        # Known application modules fit comfortably. Unexpected high-cardinality
        # loggers coarsen into 'other'; total event counts remain exact.
        result: dict[str, int] = {}
        for name, count in rows:
            key = str(name) if name in result or len(result) < 255 else "__other__"
            result[key] = result.get(key, 0) + int(count)
        return result

    @classmethod
    def _merge_rollups(cls, conn: sqlite3.Connection) -> None:
        first, second = conn.execute("SELECT * FROM log_rollups ORDER BY id LIMIT 2").fetchall()
        levels = cls._counts([*json.loads(first[5]).items(), *json.loads(second[5]).items()])
        sources = cls._counts([*json.loads(first[6]).items(), *json.loads(second[6]).items()])
        conn.execute("DELETE FROM log_rollups WHERE id=?", (second[0],))
        conn.execute("""UPDATE log_rollups SET first_created=?,last_created=?,events=?,bytes=?,
            levels=?,sources=?,compactions=? WHERE id=?""",
                     (min(first[1], second[1]), max(first[2], second[2]),
                      first[3] + second[3], first[4] + second[4], json.dumps(levels),
                      json.dumps(sources), first[7] + second[7] + 1, first[0]))

    @staticmethod
    def _feature(conn: sqlite3.Connection, item: dict[str, Any]) -> None:
        inserted = conn.execute("INSERT OR IGNORE INTO feature_events VALUES(?,?,?,?)",
                                (item["id"], item["kind"], item["value"], item["day"])).rowcount
        if not inserted:
            return
        count, total = FEATURE_METRICS[item["kind"]]
        for key, value in ((count, 1.0), (total, item["value"])):
            if key is not None:
                conn.execute("""INSERT INTO playback_days VALUES(?,?,?)
                    ON CONFLICT(day,metric) DO UPDATE SET value=value+excluded.value""",
                             (item["day"], key, value))

    @staticmethod
    def _playback(conn: sqlite3.Connection, item: dict[str, Any]) -> None:
        old = conn.execute("SELECT sequence,data FROM playback_runs WHERE id=?", (item["id"],)).fetchone()
        if old is not None and old[0] >= item["sequence"]:
            return
        previous = json.loads(old[1]) if old is not None else {}
        item = dict(item)
        item["covered"] = sum(end - start for start, end in item["intervals"])
        if old is not None and any(item[key] < previous.get(key, 0) for key in PLAYBACK_COUNTERS):
            return  # Late/inconsistent cumulative evidence never subtracts earned work.
        if old is not None:
            if any(item.get(key) != previous.get(key) for key in ("schema", "source", "backend", "content_id")):
                return  # A receipt belongs to exactly one physical/logical opening.
            if ((previous.get("final") and not item.get("final"))
                    or (previous["coverage_limited"] and not item["coverage_limited"])
                    or item["duration"] < previous["duration"]):
                return
            combined = union_intervals(previous["intervals"], item["intervals"])
            if sum(end - start for start, end in combined) > item["covered"] + 1e-6:
                return
        if not history_compatible(conn, item, previous):
            return
        apply_viewing(conn, item, previous)
        apply_history(conn, item, previous)
        for key in PLAYBACK_COUNTERS:
            delta = item[key] - previous.get(key, 0)
            if delta:
                conn.execute("""INSERT INTO playback_days VALUES(?,?,?)
                    ON CONFLICT(day,metric) DO UPDATE SET value=value+excluded.value""",
                             (item["day"], key, delta))
        conn.execute("""INSERT INTO playback_runs VALUES(?,?,?) ON CONFLICT(id)
            DO UPDATE SET sequence=excluded.sequence,data=excluded.data""",
                     (item["id"], item["sequence"], json.dumps(item, separators=(",", ":"))))

    @staticmethod
    def _resource(conn: sqlite3.Connection, day: str, text: str) -> None:
        if not text.startswith("resource_sample "):
            return
        try:
            sample = json.loads(text[len("resource_sample "):])
            rows = sample["processes"]
            if not isinstance(rows, list) or len(rows) > 64:
                return
            cpus = [_number(row.get("cpu_percent")) for row in rows if isinstance(row, dict)]
            rss = [_number(row.get("rss_bytes")) for row in rows if isinstance(row, dict)]
            cpu = sum(value for value in cpus if value is not None)
            memory = sum(value for value in rss if value is not None)
            has_cpu = any(value is not None for value in cpus) and not sample.get("gap_reset", False)
            has_rss = any(value is not None for value in rss)
            conn.execute("""INSERT INTO activity(day,cpu_sum,cpu_count,rss_sum,rss_count)
                VALUES(?,?,?,?,?) ON CONFLICT(day) DO UPDATE SET
                cpu_sum=cpu_sum+excluded.cpu_sum,cpu_count=cpu_count+excluded.cpu_count,
                rss_sum=rss_sum+excluded.rss_sum,rss_count=rss_count+excluded.rss_count""",
                (day, cpu if has_cpu else 0, int(has_cpu), memory, int(has_rss)))
        except (ValueError, KeyError, TypeError):
            return

    def _run(self) -> None:
        conn = None
        last = time.monotonic()
        previous_level = logging.getLogger().getEffectiveLevel()
        try:
            while True:
                self._wake.wait(self._interval)
                self._wake.clear()
                with self._guard:
                    batch = list(self._queue)
                    playback = list(self._playback_queue)
                    acknowledgements = set(self._notification_acks)
                    closing = self._closing
                now = time.monotonic()
                if (not batch and not playback and not acknowledgements and not closing
                        and conn is not None and now - last < 30):
                    continue
                elapsed, last = now - last, now
                try:
                    if conn is None:
                        conn = self._open()
                    conn.execute("BEGIN IMMEDIATE")
                    new_awards: list[str] = []
                    for identity in acknowledgements:
                        acknowledge_notification(conn, identity)
                    for item, _size in playback:
                        if "owner_snapshot" in item:
                            apply_owner_snapshot(conn, item["owner_snapshot"])
                        elif "room_summary" in item:
                            apply_room_summary(conn, item["room_summary"])
                        elif "history_action" in item:
                            apply_action(conn, item)
                        elif "kind" in item:
                            self._feature(conn, item)
                        else:
                            self._playback(conn, item)
                    if playback:
                        counters = dict(conn.execute("SELECT metric,sum(value) FROM playback_days GROUP BY metric"))
                        counters.update(viewing_achievement_counters(conn))
                        counters.update(history_counters(conn))
                        counters.update(room_achievement_counters(conn))
                        counters.update(owner_achievement_counters(conn))
                        new_awards = sync_achievements(conn, "playback", counters, event_id=playback[-1][0]["id"])
                    for created, day, level, source, task, stage, text, size in batch:
                        conn.execute("""INSERT INTO events(created,day,level,source,task,stage,message,size)
                            VALUES(?,?,?,?,?,?,?,?)""", (created, day, level, source, task, stage, text, size))
                        conn.execute("""INSERT INTO levels VALUES(?,?,1) ON CONFLICT(day,level)
                            DO UPDATE SET count=count+1""", (day, level))
                        if level == "DEBUG" and source == "mediadl.services.resource_monitor":
                            self._resource(conn, day, text)
                    # Do not credit suspended time or time with INFO disabled.
                    level = logging.getLogger().getEffectiveLevel()
                    if (self._track_activity and level <= logging.INFO
                            and previous_level == level and 0 <= elapsed <= 60):
                        day = datetime.now(UTC).strftime("%Y-%m-%d")
                        conn.execute("""INSERT INTO activity(day,uptime) VALUES(?,?)
                            ON CONFLICT(day) DO UPDATE SET uptime=uptime+excluded.uptime""", (day, elapsed))
                    previous_level = level
                    if batch:
                        self._trim(conn)
                    conn.execute("COMMIT")
                    with self._guard:
                        # File existence is not schema readiness. Publish only
                        # after the initializer and this first write committed;
                        # wake the existing inbox even when no event was queued.
                        initialized = not self._schema_ready
                        self._schema_ready = True
                        for _ in batch:
                            self._queued_bytes -= self._queue.popleft()[-1]
                        for _ in playback:
                            self._queued_bytes -= self._playback_queue.popleft()[-1]
                        self._written += len(batch) + len(playback)
                        self._notification_acks.difference_update(acknowledgements)
                        self._written += len(acknowledgements)
                        listeners = tuple(self._achievement_listeners) if initialized or new_awards or acknowledgements else ()
                        history_listeners = tuple(self._history_listeners)
                        self._error = ""
                        self._guard.notify_all()
                    for callback in listeners:
                        try:
                            callback()
                        except Exception:
                            log.debug("Achievement listener is no longer available", exc_info=True)
                    for item, _size in playback:
                        if "history_action" not in item:
                            continue
                        for action_callback in history_listeners:
                            try:
                                action_callback(item["id"])
                            except Exception:
                                log.debug("History action listener is no longer available", exc_info=True)
                except (sqlite3.Error, OSError):
                    if conn is not None:
                        with suppress(sqlite3.Error):
                            conn.close()
                        conn = None
                    with self._guard:
                        self._error = "Сбор статистики временно недоступен"
                        self._guard.notify_all()
                    if not closing:
                        self._wake.wait(5.0)
                if closing:
                    return
        finally:
            if conn is not None:
                conn.close()
            with self._guard:
                self._guard.notify_all()


def get_archive() -> ArchiveHandler | None:
    return next((handler for handler in logging.getLogger().handlers
                 if isinstance(handler, ArchiveHandler)), None)


def close_archive() -> bool:
    """Also used when bootstrap failed before there was a BootstrapResult."""
    archive = get_archive()
    if archive is None:
        return True
    archive.drain(timeout=3.0)
    archive.close()
    return archive.drained
