"""Owner reads are one immutable SQLite snapshot, including failure boundaries."""

from __future__ import annotations

import asyncio
import importlib
import json
import sqlite3
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from .test_server_module_resilience import server_sources as server_sources


@pytest.fixture
def owner_module(server_sources):
    module = importlib.import_module("app.analytics")
    assert Path(module.__file__).resolve().is_relative_to(server_sources.resolve())
    return module


@pytest.fixture
def owner_database(owner_module, tmp_path):
    path = tmp_path / "owner-analytics.sqlite3"
    store = owner_module.AnalyticsStore(path)
    asyncio.run(store.close())
    day = datetime.now(timezone.utc).date().isoformat()
    with sqlite3.connect(path) as db:
        db.execute("INSERT INTO metrics VALUES(?,?,?,?,?,?,?)", (day, "viewer_ms", "", 10, 1, 10, 10))
        db.execute("INSERT INTO room_totals VALUES(?,?,?,?,?)", ("private-room-not-exported", 10, 5, 0, "{}"))
        db.execute("UPDATE meta SET value='1' WHERE key='sequence'")
    return path, day


def connect(path, **kwargs):
    db = sqlite3.connect(path, **kwargs)
    db.row_factory = sqlite3.Row
    return db


def test_concurrent_commit_cannot_mix_metrics_and_receipt_sequence(owner_module, owner_database):
    path, _day = owner_database
    entered, committed = threading.Event(), threading.Event()
    errors = []

    def writer():
        try:
            assert entered.wait(5), "owner never reached the receipt read boundary"
            with sqlite3.connect(path, timeout=3) as db:
                db.execute("UPDATE metrics SET value=20,count=2,maximum=10")
                db.execute("UPDATE room_totals SET viewer_ms=20,shared_ms=10")
                db.execute("UPDATE meta SET value='2' WHERE key='sequence'")
        except BaseException as error:
            errors.append(error)
        finally:
            committed.set()

    thread = threading.Thread(target=writer, name="test-owner-concurrent-commit")
    db = connect(path.resolve().as_uri() + "?mode=ro", uri=True)

    def at_sequence(sql):
        if "SELECT value FROM meta WHERE key='sequence'" in sql:
            entered.set()
            if not committed.wait(5):
                errors.append(AssertionError("WAL writer could not commit while read snapshot remained open"))

    db.set_trace_callback(at_sequence)
    thread.start()
    try:
        result = owner_module.read_owner(db)
        assert committed.wait(5) and not errors
        metric = next(row for row in result["metrics"] if row["metric"] == "viewer_ms")
        assert (metric["value"], result["sequence"], result["viewer_ms"]) == (10, 1, 10), (
            "owner mixed older metric rows with newer sequence/lifetime counters", result,
        )
        assert not db.in_transaction, "read_owner retained its read transaction"
        with sqlite3.connect(path) as observer:
            assert observer.execute("SELECT value FROM meta WHERE key='sequence'").fetchone()[0] == "2"
    finally:
        entered.set()
        thread.join(6)
        db.close()
        assert not thread.is_alive()


def test_owner_read_is_readonly_and_preserves_the_callers_pending_transaction(owner_module, owner_database):
    path, _day = owner_database
    db = connect(path)
    try:
        db.execute("BEGIN IMMEDIATE")
        db.execute("UPDATE meta SET value='91' WHERE key='sequence'")
        result = owner_module.read_owner(db)
        assert result["sequence"] == 91 and db.in_transaction
        with sqlite3.connect(path) as observer:
            assert observer.execute("SELECT value FROM meta WHERE key='sequence'").fetchone()[0] == "1"
        db.rollback()
        attempts = []
        forbidden = {sqlite3.SQLITE_INSERT, sqlite3.SQLITE_UPDATE, sqlite3.SQLITE_DELETE,
                     sqlite3.SQLITE_CREATE_TABLE, sqlite3.SQLITE_DROP_TABLE}

        def authorizer(action, arg1, arg2, _database, _source):
            if action in forbidden:
                attempts.append((action, arg1, arg2))
                return sqlite3.SQLITE_DENY
            return sqlite3.SQLITE_OK

        db.set_authorizer(authorizer)
        assert owner_module.read_owner(db)["sequence"] == 1
        assert not attempts and not db.in_transaction
    finally:
        db.close()


@pytest.mark.parametrize("caller_transaction", [False, True])
@pytest.mark.parametrize("failure", ["sql", "cancel"])
def test_sql_error_or_cancellation_ends_only_the_owned_read_transaction(
    owner_module, owner_database, caller_transaction, failure,
):
    path, _day = owner_database

    class InterruptedConnection(sqlite3.Connection):
        armed = True

        def execute(self, sql, *args, **kwargs):
            if self.armed and "FROM room_totals" in sql:
                self.armed = False
                if failure == "cancel":
                    raise KeyboardInterrupt("controlled owner cancellation")
                raise sqlite3.OperationalError("controlled owner read failure")
            return super().execute(sql, *args, **kwargs)

    db = connect(path, factory=InterruptedConnection)
    try:
        if caller_transaction:
            db.execute("BEGIN IMMEDIATE")
            db.execute("UPDATE meta SET value='92' WHERE key='sequence'")
        expected = KeyboardInterrupt if failure == "cancel" else sqlite3.OperationalError
        with pytest.raises(expected):
            owner_module.read_owner(db)
        assert db.in_transaction is caller_transaction
        result = owner_module.read_owner(db)
        assert result["sequence"] == (92 if caller_transaction else 1)
        assert db.in_transaction is caller_transaction
    finally:
        db.rollback()
        db.close()


def test_owner_period_uses_one_utc_capture_and_excludes_future_rows(owner_module, owner_database, monkeypatch):
    path, day = owner_database
    midnight = datetime.fromisoformat(day).replace(tzinfo=timezone.utc)
    tomorrow = (midnight + timedelta(days=1)).date().isoformat()
    stamps = []

    def clock():
        stamps.append(1)
        return (midnight + timedelta(days=len(stamps) - 1, hours=23, minutes=59, seconds=59)).isoformat()

    monkeypatch.setattr(owner_module, "utc", clock)
    with connect(path) as db:
        db.execute("INSERT INTO metrics VALUES(?,?,?,?,?,?,?)", (tomorrow, "viewer_ms", "", 999, 1, 999, 999))
    db = connect(path.resolve().as_uri() + "?mode=ro", uri=True)
    try:
        result = owner_module.read_owner(db, 1)
        assert result.get("period_start_day") == result.get("period_end_day") == day
        assert result["captured_utc"][:10] == day and len(stamps) == 1
        assert result["period_viewer_ms"] == 10
        assert all(row["day"] == day for row in result["daily"])
        assert result.get("epoch") == result["epochs"][0].get("id")
        assert "private-room-not-exported" not in json.dumps(result)
    finally:
        db.close()


def test_bounded_owner_sections_keep_period_totals_and_expose_truncation(
    owner_module, owner_database, monkeypatch, record_property,
):
    path, day = owner_database
    today = datetime.fromisoformat(day).replace(tzinfo=timezone.utc)
    monkeypatch.setattr(owner_module, "utc", lambda: today.isoformat())
    with connect(path) as db:
        rows = [((today - timedelta(days=offset)).date().isoformat(), f"metric{metric:03}", "route/{id}",
                 123456.78901234567, 1, 123456.78901234567, 123456.78901234567)
                for offset in range(30) for metric in range(140)]
        rows.extend([(day, f"extra{index:03}", "", 1, 1, 1, 1) for index in range(520)])
        db.executemany("INSERT INTO metrics VALUES(?,?,?,?,?,?,?)", rows)
        db.execute("UPDATE metrics SET value=12345,minimum=12345,maximum=12345 WHERE metric='viewer_ms'")
        db.executemany("INSERT INTO load_profiles VALUES(?,?,?,?,?,?,?,?)",
                       [(day, rooms, 1, 1, 10, 10, 1, 1) for rooms in range(140)])
    db = connect(path.resolve().as_uri() + "?mode=ro", uri=True)
    try:
        result = owner_module.read_owner(db, 30)
        assert result["period_viewer_ms"] == 12345, "presentation truncation changed measured period totals"
        assert result.get("daily_dimensions"), "owner does not preserve daily route dimensions"
        assert result["coverage"]["truncated"]["metrics"] is True
        assert result["coverage"]["truncated"]["daily"] is True
        assert result["coverage"]["truncated"]["daily_dimensions"] is True
        assert result["coverage"]["truncated"]["capacity_profiles"] is True
        raw = json.dumps(result, allow_nan=False).encode()
        assert len(raw) <= 1024 * 1024
        assert all(len(result[name]) <= limit for name, limit in owner_module.OWNER_ROW_LIMITS.items())
        record_property("owner_sections", json.dumps({"bytes": len(raw), "rows": {
            name: len(result[name]) for name in owner_module.OWNER_ROW_LIMITS}}))
        assert not db.in_transaction
    finally:
        db.close()


@pytest.mark.parametrize("clock_case", ["rollback", "equal"])
def test_current_owner_epoch_follows_service_insertion_even_when_utc_does_not(
    owner_module, owner_database, clock_case,
):
    path, _day = owner_database
    old_started = "2026-10-29T12:00:00+00:00"
    new_started = "2026-10-28T12:00:00+00:00" if clock_case == "rollback" else old_started
    with connect(path) as db:
        db.execute("DELETE FROM epochs")
        db.execute("INSERT INTO epochs(id,started,ended,clean,build,ready) VALUES(?,?,NULL,0,?,NULL)",
                   ("f" * 32, old_started, "c" * 16))
        db.execute("INSERT INTO epochs(id,started,ended,clean,build,ready) VALUES(?,?,NULL,0,?,NULL)",
                   ("1" * 32, new_started, "c" * 16))
    db = connect(path.resolve().as_uri() + "?mode=ro", uri=True)
    try:
        result = owner_module.read_owner(db)
        assert result.get("epoch") == "1" * 32, "owner receipt attached to an old epoch after UTC rollback/tie"
        assert result["epochs"][0]["id"] == "f" * 32, "display chronology is distinct from active service identity"
        assert not db.in_transaction
    finally:
        db.close()
