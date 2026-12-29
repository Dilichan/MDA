"""Durable awards share the real history/archive transactions and remain private.

Definitions supply conditions; assertions exercise SQLite, migration, event
delivery and the public dashboard. No additional sampling loop is introduced.
"""

from __future__ import annotations

import json
import logging
import sqlite3
import threading
from dataclasses import replace

import pytest

from tests.unit.test_playback_analytics import Evidence, payload
from tests.unit.test_playback_analytics import api as api
from tests.unit.test_playback_analytics import archives as archives
from tests.unit.test_statistics import modules as modules

DOWNLOAD_IDS = {
    "download.first", "download.collection", "download.library", "download.gigabyte",
    "download.audio", "download.keeper",
}
PLAYBACK_IDS = {
    "watch.minute", "A02", "A03", "A05", "watch.ten_final_openings", "watch.repeated",
    "room.ten_minutes", "room.hour", "sync.half_hour", "A53", "A54", "recovery.sleep",
    "recovery.reconnect", "recovery.handoff", "owner.checked",
}
SECRET_IDS = {"secret.watch.encore", "secret.cache.return"}
CONTENT_IDS = {"A01", "A04", "A06", "A07"}
HISTORY_IDS = {f"A{number:02d}" for number in range(8, 17)}
ROOM_IDS = {f"A{number}" for number in (*range(17, 24), *range(25, 29))}
OWNER_IDS = {"A65", "A66", "A67", "A68", "A69", "A71", "A72"}


def _rows(snapshot):
    assert "achievements" in snapshot, "accepted totals have no durable achievement ledger"
    rows = snapshot["achievements"]
    assert isinstance(rows, list)
    assert len({row["id"] for row in rows}) == len(rows)
    return {row["id"]: row for row in rows}


@pytest.fixture
def history_store(modules, tmp_path):
    from mediadl.database.history_repository import HistoryRepository

    database = modules.connection.Database(tmp_path / "history.sqlite")
    database.open()
    try:
        yield database, HistoryRepository(database), modules.repository.StatisticsRepository(database)
    finally:
        database.close()


def _legacy_history(path, migrations, count=100):
    with sqlite3.connect(path) as conn:
        for migration in migrations.MIGRATIONS[:4]:
            migration(conn)
        conn.execute("PRAGMA user_version=4")
        for index in range(count):
            conn.execute(
                "INSERT INTO history(source_url,status,file_size,duration,media_type,completed_at) "
                "VALUES(?,?,?,?,?,?)",
                ("https://example.invalid/migrated", "completed", 1024**3, 120,
                 "audio_only" if index < 10 else "video_audio", "2026-10-27 12:00:00"),
            )


def _legacy_archive(path, totals=None):
    # Published schema3 file, deliberately without any achievement records.
    with sqlite3.connect(path) as conn:
        conn.executescript("""
            CREATE TABLE events(id INTEGER PRIMARY KEY,created REAL NOT NULL,day TEXT NOT NULL,
                level TEXT NOT NULL,source TEXT NOT NULL,task TEXT NOT NULL,stage TEXT NOT NULL,
                message TEXT NOT NULL,size INTEGER NOT NULL);
            CREATE INDEX event_metadata ON events(id,size);
            CREATE TABLE levels(day TEXT,level TEXT,count INTEGER NOT NULL,PRIMARY KEY(day,level));
            CREATE TABLE activity(day TEXT PRIMARY KEY,uptime REAL NOT NULL DEFAULT 0,
                cpu_sum REAL NOT NULL DEFAULT 0,cpu_count INTEGER NOT NULL DEFAULT 0,
                rss_sum REAL NOT NULL DEFAULT 0,rss_count INTEGER NOT NULL DEFAULT 0);
            CREATE TABLE playback_runs(id TEXT PRIMARY KEY,sequence INTEGER NOT NULL,data TEXT NOT NULL);
            CREATE TABLE playback_days(day TEXT NOT NULL,metric TEXT NOT NULL,value REAL NOT NULL,
                PRIMARY KEY(day,metric));
            CREATE TABLE feature_events(id TEXT PRIMARY KEY,kind TEXT NOT NULL,value REAL NOT NULL,day TEXT NOT NULL);
            CREATE TABLE log_rollups(id INTEGER PRIMARY KEY,first_created REAL NOT NULL,last_created REAL NOT NULL,
                events INTEGER NOT NULL,bytes INTEGER NOT NULL,levels TEXT NOT NULL,sources TEXT NOT NULL,compactions INTEGER NOT NULL);
            CREATE INDEX rollup_metadata ON log_rollups(events,bytes);
            INSERT INTO events VALUES(1,946684800,'2000-01-01','INFO','fixture','-','-','legacy',6);
            INSERT INTO levels VALUES('2000-01-01','INFO',1);
            PRAGMA user_version=3;
        """)
        totals = totals if totals is not None else {
            "watched": 36000, "media": 36300, "covered": 36000, "room": 3600,
            "completed": 10, "started": 10, "sync_good": 1800, "sync_observed": 1800,
            "cache_hits": 1, "cache_reused_bytes": 1024**3, "sleep_recoveries": 1,
            "reconnect_restores": 1, "handoff_restores": 1, "owner_servers": 1,
        }
        conn.executemany("INSERT INTO playback_days VALUES('2026-10-27',?,?)", totals.items())


def test_download_awards_are_saved_without_opening_a_dashboard(history_store):
    database, history, statistics = history_store
    identity = history.add({"source_url": "https://example.invalid/one", "status": "completed"})
    rows = _rows(statistics.snapshot())
    assert set(rows) == DOWNLOAD_IDS
    first = rows["download.first"]
    assert first["earned"] and first["progress"] == 1
    assert first["condition_version"] == 1 and first["earned_at"] and not first["inferred"]
    assert first["evidence"]["counters"] == {"downloads": 1}
    history.update_status(identity, "failed")
    history.update_status(identity, "completed", file_size=999)
    history.delete(identity)
    database.close()
    database.open()
    assert _rows(statistics.snapshot())["download.first"] == first
    assert statistics.snapshot()["downloads"] == 1


def test_archive_awards_are_saved_by_confirmed_events_while_dashboard_is_absent(api, archives, monkeypatch):
    monkeypatch.setattr(logging.getLogger(), "level", logging.INFO)
    archive = archives()
    assert archive.record_feature("cache_hit", 123, event_id="1" * 32)
    assert archive.drain(5)
    rows = _rows(archive.snapshot())
    assert set(rows) == PLAYBACK_IDS | SECRET_IDS | CONTENT_IDS | HISTORY_IDS | ROOM_IDS | OWNER_IDS
    assert all(not rows[identity]["earned"] for identity in HISTORY_IDS | ROOM_IDS | OWNER_IDS)
    assert rows["A53"]["earned"]
    assert rows["A53"]["evidence"]["event_id"] == "1" * 32
    assert not rows["secret.cache.return"]["earned"]
    assert rows["secret.cache.return"]["progress"] == 0


def test_locked_hidden_awards_omit_hint_goal_progress_and_evidence_in_public_view(
    api, archives, history_store, settings, qtbot,
):
    _database, _history, repository = history_store
    archive = archives()
    settings.advanced.log_level = "INFO"
    owner = api.controller.StatisticsController(settings, archive=archive, repository=repository)
    try:
        owner.setPresented(True)
        qtbot.waitUntil(lambda: not owner.busy)
        secrets = {row["id"]: row for row in owner.snapshot["achievements"] if row.get("hidden")}
        assert set(secrets) == SECRET_IDS, "two named hidden awards are missing"
        assert {row["title"] for row in secrets.values()} == {"Ещё один кадр", "Невидимая страховка"}
        for row in secrets.values():
            assert row["hint"] == "Условие скрыто" and row["progress"] is None
            assert not row["earned"] and row["concealed"]
            assert not {"goals", "condition", "threshold", "evidence", "definition"} & row.keys()
        assert "900" not in json.dumps(secrets["secret.watch.encore"], ensure_ascii=False)
        assert "achievements" not in owner.snapshot.get("archive", {}), "raw hidden rules leaked through nested archive"
    finally:
        owner.shutdown()
        qtbot.waitUntil(lambda: owner._jobs.idle)


def test_migrate_all_21_existing_conditions_without_inventing_earned_times(
    modules, api, archives, tmp_path,
):
    history_path, archive_path = tmp_path / "published-history.sqlite", tmp_path / "published-archive.sqlite"
    _legacy_history(history_path, modules.migrations)
    _legacy_archive(archive_path)
    database = modules.connection.Database(history_path)
    try:
        database.open()
        repository = modules.repository.StatisticsRepository(database)
        archive = archives(archive_path)
        # One ordinary accepted log makes migration completion observable.
        archive.handle(logging.LogRecord("fixture.upgrade", logging.INFO, "", 0, "after upgrade", (), None))
        assert archive.drain(5)
        download = _rows(repository.snapshot())
        playback = _rows(archive.snapshot())
        assert set(download) == DOWNLOAD_IDS and set(playback) == PLAYBACK_IDS | SECRET_IDS | CONTENT_IDS | HISTORY_IDS | ROOM_IDS | OWNER_IDS
        assert all(not playback[identity]["earned"] for identity in CONTENT_IDS | HISTORY_IDS | ROOM_IDS | OWNER_IDS)
        for identity in DOWNLOAD_IDS | PLAYBACK_IDS:
            row = (download | playback)[identity]
            assert row["earned"] and row["progress"] == 1
            # A schema3 file has no earned ledger row to preserve. Its legacy
            # completion counter is inferred using the current A05 v2 rule.
            assert row["condition_version"] == (2 if identity == "A05" else 1)
            assert row["earned_at"] is None and row["inferred"] is True
            assert row["evidence"]["counters"], identity
        assert repository.snapshot()["downloads"] == 100
        assert archive.snapshot()["playback"]["watched"] == 36000
        before = download | playback
        database.close()
        database.open()
        archive.close()
        reopened = archives(archive_path)
        reopened.handle(logging.LogRecord("fixture.upgrade", logging.INFO, "", 0, "after reopen", (), None))
        assert reopened.drain(5)
        assert _rows(repository.snapshot()) | _rows(reopened.snapshot()) == before
        assert database.query_one("PRAGMA user_version")[0] == 7
        with sqlite3.connect(archive_path) as conn:
            assert conn.execute("PRAGMA user_version").fetchone()[0] == 9
            assert conn.execute("SELECT count(*) FROM events WHERE created=946684800").fetchone()[0] == 1
    finally:
        database.close()


def test_history_and_award_failure_roll_back_together_and_retry_once(history_store):
    database, history, statistics = history_store
    before = statistics.snapshot()
    with database.transaction() as conn:
        for action in ("INSERT", "UPDATE"):
            conn.execute(f"""CREATE TRIGGER refuse_award_{action.lower()} BEFORE {action}
                ON statistics_achievements WHEN new.earned=1
                BEGIN SELECT RAISE(ABORT,'controlled award failure'); END""")
    item = {"source_url": "https://example.invalid/transaction", "status": "completed", "file_size": 42}
    with pytest.raises(sqlite3.IntegrityError, match="controlled award"):
        with database.transaction() as conn:
            history.add(item, conn)
    assert history.count() == 0 and statistics.snapshot() == before
    with database.transaction() as conn:
        for action in ("insert", "update"):
            conn.execute(f"DROP TRIGGER refuse_award_{action}")
        identity = history.add(item, conn)
    history.update_status(identity, "completed")
    assert statistics.snapshot()["downloads"] == 1
    assert _rows(statistics.snapshot())["download.first"]["earned"]


def test_raw_sql_progress_is_atomic_and_snapshot_only_reads(history_store):
    database, _history, statistics = history_store
    with database.transaction() as conn:
        conn.execute("INSERT INTO history(source_url,status) VALUES('https://example.invalid/sql','completed')")
    first = _rows(statistics.snapshot())["download.first"]
    assert first["earned"] and first["evidence"]["counters"] == {"downloads": 1}
    statements = []
    with database.transaction() as conn:
        conn.set_trace_callback(statements.append)
    try:
        for _ in range(3):
            assert _rows(statistics.snapshot())["download.first"] == first
    finally:
        with database.transaction() as conn:
            conn.set_trace_callback(None)
    assert not any(sql.lstrip().upper().startswith(("INSERT", "UPDATE", "DELETE", "REPLACE", "CREATE", "ALTER"))
                   for sql in statements), statements


def test_earned_condition_and_evidence_survive_rename_new_formula_and_retirement(monkeypatch):
    from mediadl.core import achievements as definitions
    from mediadl.database import achievements as ledger

    with sqlite3.connect(":memory:") as conn:
        ledger.create_schema(conn)
        ledger.sync_achievements(conn, "playback", {"watched": 60}, event_id="accepted-first-minute")
        first = {row["id"]: row for row in ledger.read_achievements(conn)}["watch.minute"]
        original = definitions.DEFINITIONS
        replacement = tuple(
            replace(item, condition_version=2, title="Renamed", hint="new strict rule", goals=(("watched", 999999),))
            if item.id == "watch.minute" else item for item in original
        )
        monkeypatch.setattr(definitions, "DEFINITIONS", replacement)
        ledger.sync_achievements(conn, "playback", {"watched": 0}, event_id="late-reordered")
        assert {row["id"]: row for row in ledger.read_achievements(conn)}["watch.minute"] == first
        monkeypatch.setattr(definitions, "DEFINITIONS", tuple(item for item in replacement if item.id != "watch.minute"))
        ledger.sync_achievements(conn, "playback", {"watched": 0})
        records = ledger.read_achievements(conn)
        public = {row["id"]: row for row in definitions.achievement_views(records, "WARNING")}
        assert public["watch.minute"]["earned"] and public["watch.minute"]["title"] == first["definition"]["title"]
        assert public["watch.minute"]["hint"] == first["definition"]["hint"]


def test_hidden_rule_requires_both_confirmed_milestones_and_survives_replay_rollup_reopen(
    api, archives, history_store, settings, qtbot, monkeypatch,
):
    monkeypatch.setattr(logging.getLogger(), "level", logging.INFO)
    _database, _history, repository = history_store
    archive = archives(max_rows=2, rollup_rows=1)
    owner = api.controller.StatisticsController(settings, archive=archive, repository=repository)
    try:
        assert not owner.busy and not owner._timer.isActive()
        assert archive.record_feature("cache_hit", 1000, event_id="1" * 32)
        assert archive.drain(5)
        assert not _rows(archive.snapshot())["secret.cache.return"]["earned"]
        assert archive.record_feature("sleep_recovery", 2.5, event_id="2" * 32)
        assert archive.drain(5)
        stored = _rows(archive.snapshot())["secret.cache.return"]
        assert stored["earned"] and stored["earned_at"] and not stored["inferred"]
        assert stored["evidence"]["counters"] == {"cache_hits": 1, "sleep_recoveries": 1}
        for _ in range(2):
            assert archive.record_feature("cache_hit", 1000, event_id="1" * 32)
            assert archive.record_feature("sleep_recovery", 2.5, event_id="2" * 32)
        for index in range(8):
            archive.handle(logging.LogRecord("fixture.awards", logging.INFO, "", 0, str(index), (), None))
        assert archive.drain(5)
        assert _rows(archive.snapshot())["secret.cache.return"] == stored
        assert archive.snapshot()["rolled_events"] == 8
        archive.close()
        reopened = archives(archive.path)
        owner._archive = reopened
        assert reopened.record_feature("cache_hit", 1000, event_id="1" * 32)
        assert reopened.drain(5)
        for level in ("WARNING", "INFO", "DEBUG"):
            settings.advanced.log_level = level
            owner.setPresented(True)
            owner.refresh()
            qtbot.waitUntil(lambda: not owner.busy)
            public = {row["id"]: row for row in owner.snapshot["achievements"]}["secret.cache.return"]
            assert public["earned"] and public["hidden"] and not public["concealed"]
            assert public["progress"] == 1 and public["hint"] == stored["definition"]["hint"]
            assert _rows(reopened.snapshot())["secret.cache.return"] == stored
            owner.setPresented(False)
    finally:
        owner.shutdown()
        qtbot.waitUntil(lambda: owner._jobs.idle)


def test_archive_award_sql_failure_rolls_back_feature_totals_before_retry(api, archives, monkeypatch):
    monkeypatch.setattr(logging.getLogger(), "level", logging.INFO)
    archive = archives()
    assert archive.record_playback(payload(api)) and archive.drain(5)
    before = archive.snapshot()
    with sqlite3.connect(archive.path) as conn:
        for action in ("INSERT", "UPDATE"):
            conn.execute(f"""CREATE TRIGGER refuse_award_{action.lower()} BEFORE {action}
                ON statistics_achievements WHEN new.id='A53' AND new.earned=1
                BEGIN SELECT RAISE(ABORT,'controlled archive award failure'); END""")
    assert archive.record_feature("cache_hit", 123, event_id="1" * 32)
    assert not archive.drain(0.2)
    failed = archive.snapshot()
    assert failed["playback"] == before["playback"]
    assert _rows(failed) == _rows(before)
    with sqlite3.connect(archive.path) as conn:
        assert conn.execute("SELECT count(*) FROM feature_events").fetchone()[0] == 0
        for action in ("insert", "update"):
            conn.execute(f"DROP TRIGGER refuse_award_{action}")
    assert archive.drain(7)
    after = archive.snapshot()
    assert after["playback"]["cache_hits"] == 1
    assert _rows(after)["A53"]["earned"]


def test_repeated_view_secret_uses_observed_repeated_media_not_seek_jumps(api, archives):
    archive = archives()
    evidence = Evidence(api, submit=archive.record_playback)
    for position in range(901):
        evidence.report(position, duration=1000)
    evidence.report(0, duration=1000, seeking=True)
    evidence.report(0, duration=1000)
    for position in range(1, 901):
        evidence.report(position, duration=1000)
    assert evidence.observer.flush() and archive.drain(5)
    totals = archive.snapshot()["playback"]
    assert totals["media"] - totals["covered"] == 900
    assert _rows(archive.snapshot())["secret.watch.encore"]["earned"]


def test_download_migration_failure_leaves_version4_data_and_retry_can_seed(modules, tmp_path):
    path = tmp_path / "migration-failure.sqlite"
    _legacy_history(path, modules.migrations)

    class FailedAwardSchema(sqlite3.Connection):
        def execute(self, sql, *args, **kwargs):
            if "CREATE TABLE" in sql.upper() and "statistics_achievements" in sql:
                raise sqlite3.OperationalError("controlled award migration failure")
            return super().execute(sql, *args, **kwargs)

    with sqlite3.connect(path, isolation_level=None, factory=FailedAwardSchema) as conn:
        with pytest.raises(sqlite3.OperationalError, match="controlled award migration"):
            modules.migrations.apply_migrations(conn)
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 4
        assert conn.execute("SELECT sum(count) FROM statistics_downloads").fetchone()[0] == 100
        assert not conn.execute("SELECT name FROM sqlite_master WHERE name='statistics_achievements'").fetchall()
    database = modules.connection.Database(path)
    try:
        database.open()
        assert all(row["earned"] for row in _rows(modules.repository.StatisticsRepository(database).snapshot()).values())
    finally:
        database.close()


def test_legacy_partial_progress_survives_upgrade_reopen_and_zero_later_counters(
    modules, archives, tmp_path,
):
    from mediadl.database.achievements import read_achievements, sync_achievements

    history_path, archive_path = tmp_path / "partial-history.sqlite", tmp_path / "partial-archive.sqlite"
    _legacy_history(history_path, modules.migrations, count=9)
    _legacy_archive(archive_path, totals={"watched": 30, "media": 30, "covered": 30})
    database = modules.connection.Database(history_path)
    try:
        database.open()
        repository = modules.repository.StatisticsRepository(database)
        archive = archives(archive_path)
        archive.handle(logging.LogRecord("fixture.partial", logging.INFO, "", 0, "migration barrier", (), None))
        assert archive.drain(5)
        download = _rows(repository.snapshot())
        playback = _rows(archive.snapshot())
        assert download["download.collection"]["progress"] == download["download.audio"]["progress"] == 0.9
        assert not download["download.collection"]["earned"] and not download["download.audio"]["earned"]
        minute = playback["watch.minute"]
        assert minute["progress"] == 0.5 and not minute["earned"] and minute["earned_at"] is None
        archive.close()
        with sqlite3.connect(archive_path) as conn:
            sync_achievements(conn, "playback", {"watched": 0}, event_id="late-zero")
            assert {row["id"]: row for row in read_achievements(conn)}["watch.minute"] == minute
        database.close()
        database.open()
        assert _rows(repository.snapshot())["download.collection"] == download["download.collection"]
        reopened = archives(archive_path)
        assert _rows(reopened.snapshot())["watch.minute"] == minute
    finally:
        database.close()


def test_archive_migration_failure_keeps_schema3_and_legacy_data_before_retry(
    api, archives, history_store, settings, qtbot, tmp_path, monkeypatch,
):
    path = tmp_path / "archive-migration-failure.sqlite"
    _legacy_archive(path)
    failed = threading.Event()
    real_schema = api.archive.create_schema

    def refuse_schema(conn):
        real_schema(conn)
        failed.set()
        raise sqlite3.OperationalError("controlled archive migration failure")

    monkeypatch.setattr(api.archive, "create_schema", refuse_schema)
    archive = archives(path)
    _database, _history, repository = history_store
    owner = api.controller.StatisticsController(settings, archive=archive, repository=repository)
    try:
        archive.handle(logging.LogRecord("fixture.migration", logging.INFO, "", 0, "accepted", (), None))
        assert failed.wait(2) and not archive.drain(0.1)
        with sqlite3.connect(path) as conn:
            assert conn.execute("PRAGMA user_version").fetchone()[0] == 3
            assert conn.execute("SELECT count(*) FROM events").fetchone()[0] == 1
            assert not conn.execute("SELECT name FROM sqlite_master WHERE name='statistics_achievements'").fetchall()
        owner.setPresented(True)
        qtbot.waitUntil(lambda: not owner.busy)
        public = {row["id"]: row for row in owner.snapshot["achievements"]}
        assert owner.snapshot["archiveError"]
        assert not public["secret.cache.return"]["earned"], "a failed migration disclosed an award before durable commit"
        assert public["secret.cache.return"]["concealed"] and public["secret.cache.return"]["hint"] == "Условие скрыто"
        monkeypatch.setattr(api.archive, "create_schema", real_schema)
        assert archive.drain(7)
        assert all(_rows(archive.snapshot())[identity]["earned"] for identity in PLAYBACK_IDS)
        with sqlite3.connect(path) as conn:
            assert conn.execute("PRAGMA user_version").fetchone()[0] == 9
        owner.refresh()
        qtbot.waitUntil(lambda: not owner.busy)
        public = {row["id"]: row for row in owner.snapshot["achievements"]}
        assert public["secret.cache.return"]["earned"] and not public["secret.cache.return"]["concealed"]
    finally:
        owner.shutdown()
        qtbot.waitUntil(lambda: owner._jobs.idle)


def test_simultaneous_history_archive_hidden_dashboard_and_pending_read_share_one_environment(
    api, archives, history_store, settings, qtbot, monkeypatch,
):
    monkeypatch.setattr(logging.getLogger(), "level", logging.INFO)
    _database, history, repository = history_store
    archive = archives()
    entered, released, written = threading.Event(), threading.Event(), threading.Event()
    reads = {"history": 0, "archive": 0}
    errors = []

    class HeldHistory:
        def snapshot(self):
            reads["history"] += 1
            entered.set()
            assert released.wait(5), "held dashboard read was not released"
            return repository.snapshot()

    class ArchiveRead:
        def snapshot(self):
            reads["archive"] += 1
            return archive.snapshot()

    owner = api.controller.StatisticsController(settings, archive=ArchiveRead(), repository=HeldHistory())

    def complete_downloads():
        try:
            for index in range(10):
                history.add({"source_url": f"https://example.invalid/concurrent/{index}", "status": "completed"})
        except BaseException as error:
            errors.append(error)
        finally:
            written.set()

    writer = threading.Thread(target=complete_downloads, name="test-confirmed-history")
    try:
        owner.setPresented(True)
        assert entered.wait(2)
        initial = owner.snapshot
        writer.start()
        for advanced in (True, False, True):
            settings.general.show_advanced_settings = advanced
            owner.refresh()
        owner.setPresented(False)
        assert archive.record_feature("cache_hit", 1000, event_id="1" * 32)
        assert archive.record_feature("sleep_recovery", 3, event_id="2" * 32)
        assert archive.drain(5) and written.wait(3)
        assert not errors
        released.set()
        qtbot.waitUntil(lambda: owner._jobs.idle)
        assert reads == {"history": 1, "archive": 0}
        assert owner.snapshot == initial and not owner.busy and not owner._timer.isActive()
        assert _rows(repository.snapshot())["download.collection"]["earned"]
        assert _rows(archive.snapshot())["secret.cache.return"]["earned"]
        settings.advanced.log_level = "WARNING"
        owner.setPresented(True)
        qtbot.waitUntil(lambda: not owner.busy)
        public = {row["id"]: row for row in owner.snapshot["achievements"]}
        assert len(public) == 54
        assert public["download.collection"]["earned"] and public["secret.cache.return"]["earned"]
        assert not public["secret.cache.return"]["enabled"]
        assert not public["secret.cache.return"]["concealed"]
    finally:
        released.set()
        if writer.ident is not None:
            writer.join(5)
            assert not writer.is_alive()
        owner.shutdown()
        qtbot.waitUntil(lambda: owner._jobs.idle)
