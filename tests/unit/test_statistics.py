"""Persistent statistics preserve accepted work, privacy and GUI ownership.

The database, SQLite transactions, logging records, archive worker and Qt
delivery are real. Only deliberately stalled disk/read boundaries are held.
"""

from __future__ import annotations

import importlib
import importlib.util
import json
import logging
import sqlite3
import subprocess
import sys
import threading
import time
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

import pytest

from tests.unit.test_player_diagnostics import diagnostic_modules as diagnostic_modules
from tests.unit.test_player_diagnostics import diagnostics_lab as diagnostics_lab
from tests.unit.test_player_diagnostics import relay_children_to_archive

ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture
def modules(request, tmp_path, monkeypatch):
    revision = request.config.getoption("--database-baseline-revision")
    loaded = {}
    names = ("database.migrations", "database.statistics_repository", "services.statistics",
             "ui.controllers.statistics_controller")
    for short in names:
        name = f"mediadl.{short}"
        if revision:
            source = subprocess.run(
                ["git", "show", f"{revision}:src/{name.replace('.', '/')}.py"],
                cwd=ROOT, capture_output=True,
            )
            if source.returncode:
                loaded[short] = None
                continue
            path = tmp_path / (short.replace(".", "_") + ".py")
            path.write_bytes(source.stdout)
            spec = importlib.util.spec_from_file_location(name, path)
            assert spec and spec.loader
            module = importlib.util.module_from_spec(spec)
            monkeypatch.setitem(sys.modules, name, module)
            parent = importlib.import_module(name.rsplit(".", 1)[0])
            monkeypatch.setattr(parent, name.rsplit(".", 1)[1], module, raising=False)
            spec.loader.exec_module(module)
        else:
            spec = importlib.util.find_spec(name)
            module = importlib.import_module(name) if spec else None
        loaded[short] = module
    connection = importlib.import_module("mediadl.database.connection")
    monkeypatch.setattr(connection, "apply_migrations", loaded["database.migrations"].apply_migrations)
    return SimpleNamespace(
        migrations=loaded["database.migrations"], repository=loaded["database.statistics_repository"],
        archive=loaded["services.statistics"], controller=loaded["ui.controllers.statistics_controller"],
        connection=connection,
    )


def _legacy(path, migrations):
    with sqlite3.connect(path, isolation_level=None) as conn:
        for migration in migrations.MIGRATIONS[:3]:
            migration(conn)
        conn.execute("PRAGMA user_version=3")
        conn.executemany(
            "INSERT INTO history(source_url,status,file_size,duration,media_type,created_at,completed_at) "
            "VALUES ('https://example.invalid/fixture',?,?,?,?,?,?)",
            [("completed", 100, 10.0, "video_audio", "2026-10-25 10:00:00", "2026-10-26 11:00:00"),
             ("completed", 200, 20.0, "audio_only", "2026-10-25 10:00:00", "2026-10-26 12:00:00"),
             ("failed", 900, 90.0, "video_audio", "2026-10-25 10:00:00", None)],
        )


@pytest.fixture
def history(modules, tmp_path):
    assert modules.migrations.SCHEMA_VERSION >= 4, "published schema has no durable download statistics"
    assert modules.repository is not None, "persistent statistics reader is unavailable"
    from mediadl.database.history_repository import HistoryRepository

    path = tmp_path / "history.sqlite"
    _legacy(path, modules.migrations)
    db = modules.connection.Database(path)
    db.open()
    yield SimpleNamespace(db=db, path=path, repo=HistoryRepository(db),
                          stats=modules.repository.StatisticsRepository(db))
    db.close()


def _totals(snapshot):
    return tuple(snapshot[key] for key in ("downloads", "bytes", "duration", "audio"))


def test_upgrade_seeds_completed_history_and_reopen_does_not_recount(history, modules):
    assert _totals(history.stats.snapshot()) == (2, 300, 30.0, 1)
    assert history.stats.snapshot()["days"] == [{"day": "2026-10-26", "count": 2, "bytes": 300}]
    history.db.close()
    history.db.open()
    assert _totals(history.stats.snapshot()) == (2, 300, 30.0, 1)
    assert history.db.query_one("PRAGMA user_version")[0] >= 4


def test_completion_counts_once_even_after_retries_and_history_deletion(history):
    record = history.repo.add({"source_url": "https://example.invalid/new", "status": "failed"})
    assert _totals(history.stats.snapshot()) == (2, 300, 30.0, 1)
    history.repo.update_status(record, "completed", file_size=400)
    history.repo.update_status(record, "completed", file_size=999)
    history.repo.update_status(record, "failed")
    history.repo.update_status(record, "completed", file_size=999)
    assert _totals(history.stats.snapshot()) == (3, 700, 30.0, 1)
    history.repo.delete_many([row[0] for row in history.db.query("SELECT id FROM history")])
    assert history.repo.count() == 0
    assert _totals(history.stats.snapshot()) == (3, 700, 30.0, 1)


def test_aggregate_rolls_back_with_history_and_restarts_consistently(history):
    with pytest.raises(RuntimeError, match="rollback fixture"):
        with history.db.transaction() as conn:
            history.repo.add({"source_url": "https://example.invalid/aborted", "status": "completed",
                              "file_size": 12345, "duration": 50}, conn)
            raise RuntimeError("rollback fixture")
    assert _totals(history.stats.snapshot()) == (2, 300, 30.0, 1)
    assert history.repo.count() == 3
    history.db.close()
    history.db.open()
    assert _totals(history.stats.snapshot()) == (2, 300, 30.0, 1)


@pytest.mark.parametrize("upgraded", [False, True], ids=["fresh", "legacy-generic-fts"])
def test_counting_preserves_search_index_through_insert_edit_and_delete(modules, tmp_path, upgraded):
    assert modules.repository is not None, "persistent statistics reader is unavailable"
    from mediadl.database.history_repository import HistoryFilter, HistoryRepository

    path = tmp_path / "search.sqlite"
    if upgraded:
        _legacy(path, modules.migrations)
        with sqlite3.connect(path, isolation_level=None) as conn:
            # Published v3 used an UPDATE trigger for every column, including
            # columns that a later migration may add for internal accounting.
            conn.execute("DROP TRIGGER history_au")
            conn.execute("""CREATE TRIGGER history_au AFTER UPDATE ON history BEGIN
                INSERT INTO history_fts(history_fts,rowid,title,author,platform)
                    VALUES('delete',old.id,old.title,old.author,old.platform);
                INSERT INTO history_fts(rowid,title,author,platform)
                    VALUES(new.id,new.title,new.author,new.platform);
                END""")
    db = modules.connection.Database(path)
    try:
        db.open()
        repo = HistoryRepository(db)
        stats = modules.repository.StatisticsRepository(db)
        initial = stats.snapshot()["downloads"]
        identity = repo.add({"source_url": "https://example.invalid/search", "title": "orion",
                             "status": "completed", "file_size": 42})
        assert [row.id for row in repo.find_all(HistoryFilter(search="orion"))] == [identity]
        db.execute("UPDATE history SET title=?,author=? WHERE id=?", ("andromeda", "fixture", identity))
        assert repo.find_all(HistoryFilter(search="orion")) == []
        assert [row.id for row in repo.find_all(HistoryFilter(search="andromeda"))] == [identity]
        repo.update_status(identity, "completed", file_size=100)
        repo.delete(identity)
        assert repo.find_all(HistoryFilter(search="andromeda")) == []
        assert stats.snapshot()["downloads"] == initial + 1
        with db.transaction() as conn:
            conn.execute("INSERT INTO history_fts(history_fts,rank) VALUES('integrity-check',1)")
        assert db.query_one("PRAGMA integrity_check")[0] == "ok"
    finally:
        db.close()


def test_migration_failure_rolls_back_schema_seed_and_counted_flags(modules, tmp_path):
    assert modules.migrations.SCHEMA_VERSION >= 4, "schema has no statistics upgrade"
    path = tmp_path / "migration-failure.sqlite"
    _legacy(path, modules.migrations)

    class FailingConnection(sqlite3.Connection):
        def execute(self, sql, *args, **kwargs):
            if "CREATE TRIGGER" in sql.upper() and "statistics_downloads" in sql:
                raise sqlite3.OperationalError("simulated statistics migration write fault")
            return super().execute(sql, *args, **kwargs)

    with sqlite3.connect(path, isolation_level=None, factory=FailingConnection) as conn:
        with pytest.raises(sqlite3.OperationalError, match="simulated statistics"):
            modules.migrations.apply_migrations(conn)
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 3
        assert "statistics_counted" not in [row[1] for row in conn.execute("PRAGMA table_info(history)")]
        assert not conn.execute("SELECT name FROM sqlite_master WHERE name='statistics_downloads'").fetchall()
        assert conn.execute("SELECT count(*) FROM history").fetchone()[0] == 3
    db = modules.connection.Database(path)
    try:
        db.open()
        assert _totals(modules.repository.StatisticsRepository(db).snapshot()) == (2, 300, 30.0, 1)
    finally:
        db.close()


@pytest.fixture
def archive_factory(modules, tmp_path):
    assert modules.archive is not None, "accepted logs have no bounded persistent archive"
    owned = []

    def create(path=None, **kwargs):
        owner = modules.archive.ArchiveHandler(path or tmp_path / "events.sqlite", **kwargs)
        owned.append(owner)
        return owner

    yield create
    for owner in owned:
        owner.begin_shutdown()
    deadline = time.monotonic() + 7
    for owner in owned:
        while not owner.drained and time.monotonic() < deadline:
            time.sleep(0.001)
        assert owner.drained, "archive retained a worker or database after shutdown"
        owner.close()


def _logger(archive, level=logging.DEBUG):
    logger = logging.Logger("statistics.fixture", level)
    logger.addHandler(archive)
    logger.propagate = False
    return logger


def _record(message, *, created=None, level=logging.INFO):
    record = logging.LogRecord("statistics.fixture", level, __file__, 1, message, (), None)
    if created is not None:
        record.created = created
    return record


def _raw(path):
    with sqlite3.connect(path) as conn:
        return "\n".join(str(row[0]) for row in conn.execute("SELECT message FROM events"))


def test_journal_respects_logging_level_sanitizes_exception_and_clips(archive_factory, tmp_path):
    path = tmp_path / "privacy.sqlite"
    archive = archive_factory(path)
    logger = _logger(archive, logging.INFO)
    logger.debug("suppressed DEBUG marker")
    logger.info("accepted marker access_token=supersecret123 https://user:password@example.invalid/private/capability")
    try:
        raise RuntimeError("cookie=privatecookie password=secretpassword")
    except RuntimeError:
        logger.exception("exception marker")
    logger.warning("big record " + "Ж" * 100_000)
    assert archive.drain(5)
    snapshot = archive.snapshot()
    assert snapshot["levels"]["INFO"] == 1
    assert snapshot["levels"]["ERROR"] == 1
    assert snapshot["levels"]["WARNING"] == 1
    assert snapshot["levels"].get("DEBUG", 0) == 0
    data = _raw(path)
    for secret in ("supersecret123", "privatecookie", "secretpassword", "capability", "suppressed DEBUG marker"):
        assert secret not in data
    assert "accepted marker" in data and "exception marker" in data
    from mediadl.utils.bounded_logging import MAX_LOG_RECORD_BYTES

    assert snapshot["raw_bytes"] <= 3 * MAX_LOG_RECORD_BYTES


def test_raw_blocks_become_summaries_with_daily_counts_across_reopen(archive_factory, tmp_path):
    path = tmp_path / "retained.sqlite"
    archive = archive_factory(path, max_rows=5, interval_seconds=0.01)
    logger = _logger(archive)
    for number in range(38):
        logger.info("retention row %s %s", number, "x" * 120)
    assert archive.drain(5)
    snapshot = archive.snapshot()
    assert snapshot["raw_rows"] == 3 and snapshot["rolled_events"] == 35
    assert snapshot["levels"]["INFO"] == 38
    with sqlite3.connect(path) as conn:
        rows = conn.execute("SELECT id,message FROM events ORDER BY id").fetchall()
        assert [row[1].split()[2] for row in rows] == ["35", "36", "37"]
        # A hole and backwards wall clock cannot change the block size.
        conn.execute("DELETE FROM events WHERE id=?", (rows[-2][0],))
    for number in (38, 39, 40):
        archive.handle(_record(f"retention row {number}", created=datetime(2020, 1, 2, 12).timestamp()))
    assert archive.drain(5)
    with sqlite3.connect(path) as conn:
        assert conn.execute("SELECT count(*) FROM events").fetchone()[0] == 0
        assert conn.execute("SELECT sum(events) FROM log_rollups").fetchone()[0] == 40
        oldest = conn.execute("SELECT min(first_created) FROM log_rollups").fetchone()[0]
        assert oldest == datetime(2020, 1, 2, 12).timestamp()
    archive.begin_shutdown()
    assert archive.drain(5)
    archive.close()
    reopened = archive_factory(path, max_rows=5)
    assert reopened.drain(5)
    snapshot = reopened.snapshot()
    assert snapshot["levels"]["INFO"] == 41
    assert snapshot["raw_rows"] == 0 and snapshot["rolled_events"] == 40


def test_old_raw_rows_remain_without_expiry_across_reopen(archive_factory, tmp_path):
    path = tmp_path / "expiry.sqlite"
    archive = archive_factory(path, interval_seconds=0.01)
    old = datetime(2020, 1, 2, 12).timestamp()
    archive.handle(_record("old accepted event", created=old))
    archive.handle(_record("current accepted event"))
    assert archive.drain(5)
    snapshot = archive.snapshot()
    assert snapshot["levels"]["INFO"] == 2
    assert snapshot["raw_rows"] == 2, "age-based retention removed an accepted event"
    assert "old accepted event" in _raw(path)
    assert "current accepted event" in _raw(path)
    archive.close()
    assert archive.drained
    reopened = archive_factory(path)
    assert reopened.drain(5)
    assert reopened.snapshot()["raw_rows"] == 2
    assert "old accepted event" in _raw(path)


def test_default_archive_summarizes_100000_then_keeps_next_raw_event_with_two_owners(
    archive_factory, tmp_path, record_property,
):
    path = tmp_path / "hundred-thousand.sqlite"
    main = archive_factory(path, interval_seconds=0.01)
    player = archive_factory(path, interval_seconds=0.01, track_activity=False)
    logger = _logger(main)
    started = time.perf_counter()
    for start in range(0, 100_000, 1000):
        for number in range(start, start + 1000):
            logger.info("accepted sequence %s", number)
        assert main.drain(10), "bounded batch was not persisted"
    _logger(player).warning("accepted sequence 100000")
    assert player.drain(10) and main.drain(10)
    snapshot = main.snapshot()
    with sqlite3.connect(path) as conn:
        actual = conn.execute("SELECT count(*),min(id),max(id) FROM events").fetchone()
        first = conn.execute("SELECT message FROM events ORDER BY id LIMIT 1").fetchone()[0]
        last = conn.execute("SELECT message FROM events ORDER BY id DESC LIMIT 1").fetchone()[0]
    elapsed = time.perf_counter() - started
    record_property("row_retention", json.dumps({"accepted": 100001, "retained": actual[0],
                    "min_id": actual[1], "max_id": actual[2], "elapsed_seconds": elapsed,
                    "raw_bytes": snapshot["raw_bytes"], "dropped": snapshot["dropped"]}))
    assert actual[0] == 1, "archive did not atomically summarize the full 100000-event block"
    assert first == last == "accepted sequence 100000"
    assert snapshot["rollup_rows"] == 1 and snapshot["rolled_events"] == 100_000
    with sqlite3.connect(path) as conn:
        summary = conn.execute("SELECT events,levels,sources FROM log_rollups").fetchone()
    assert summary[0] == 100_000
    assert json.loads(summary[1]) == {"INFO": 100_000}
    assert json.loads(summary[2]) == {"statistics.fixture": 100_000}
    assert snapshot["raw_limit"] == 100_000
    assert snapshot["levels"] == {"INFO": 100_000, "WARNING": 1}
    assert snapshot["dropped"] == 0 and not snapshot["error"]
    main.close()
    player.close()
    assert main.drained and player.drained
    reopened = archive_factory(path)
    assert reopened.drain(5)
    again = reopened.snapshot()
    assert again["raw_rows"] == 1 and again["raw_limit"] == 100_000
    assert again["rolled_events"] == 100_000 and again["rollup_rows"] == 1
    assert again["levels"] == snapshot["levels"]


def test_archive_preserves_large_legacy_payload_and_can_grow_past_previous_64_mib_limit(
    modules, archive_factory, tmp_path, record_property, monkeypatch,
):
    path = tmp_path / "large-legacy.sqlite"
    previous = archive_factory(path, interval_seconds=0.01)
    _logger(previous).info("legacy anchor")
    assert previous.drain(5)
    previous.close()
    assert previous.drained

    payload = "x" * (60 * 1024)
    now = time.time()
    day = datetime.now().strftime("%Y-%m-%d")
    # A controlled, format-compatible archive near the old page budget. The
    # old cap is applied and confirmed before closing that legacy connection.
    with sqlite3.connect(path) as conn:
        conn.executemany(
            "INSERT INTO events(created,day,level,source,task,stage,message,size) VALUES(?,?,?,?,?,?,?,?)",
            ((now, day, "INFO", "legacy.fixture", "-", "-", payload, len(payload)) for _ in range(1000)),
        )
        conn.execute("INSERT INTO levels VALUES(?,?,1000) ON CONFLICT(day,level) DO UPDATE SET count=count+1000",
                     (day, "INFO"))
        conn.execute("DROP INDEX IF EXISTS event_metadata")
        conn.execute("CREATE INDEX IF NOT EXISTS event_sequence ON events(id)")
        conn.execute("CREATE INDEX IF NOT EXISTS event_created ON events(created)")
        page_size = conn.execute("PRAGMA page_size").fetchone()[0]
        legacy_pages = conn.execute(f"PRAGMA max_page_count={64 * 1024 * 1024 // page_size}").fetchone()[0]
        assert legacy_pages * page_size == 64 * 1024 * 1024
    before = path.stat().st_size
    plans, actual_queries = {}, {}
    native_connect = sqlite3.connect

    class InspectingConnection(sqlite3.Connection):
        def execute(self, sql, *args, **kwargs):
            normalized = " ".join(sql.upper().split())
            kind = ("snapshot" if "SELECT COUNT(*)" in normalized and "FROM EVENTS" in normalized else
                    "trim" if normalized.startswith("SELECT ID FROM EVENTS") and "OFFSET" in normalized else "")
            if kind and kind not in plans:
                plans[kind] = [row[3] for row in super().execute("EXPLAIN QUERY PLAN " + sql, *args, **kwargs)]
                actual_queries[kind] = sql
            return super().execute(sql, *args, **kwargs)

    def connect(*args, **kwargs):
        kwargs["factory"] = InspectingConnection
        return native_connect(*args, **kwargs)

    monkeypatch.setattr(modules.archive.sqlite3, "connect", connect)
    archive = archive_factory(path, interval_seconds=0.01)
    logger = _logger(archive)
    for start in range(0, 192, 16):
        for number in range(start, start + 16):
            logger.info("new large accepted %s %s", number, payload)
        assert archive.drain(10), "reopened writer could not accept a large bounded batch"
    snapshot = archive.snapshot()
    after = path.stat().st_size
    samples = {"payload_reference": [], "metadata": []}
    with native_connect(path.resolve().as_uri() + "?mode=ro", uri=True) as conn:
        for _ in range(5):
            for label, sql in (("payload_reference", "SELECT count(*),coalesce(sum(size),0) FROM events NOT INDEXED"),
                               ("metadata", actual_queries["snapshot"])):
                started = time.perf_counter()
                result = conn.execute(sql).fetchone()
                samples[label].append(time.perf_counter() - started)
                assert result == (snapshot["raw_rows"], snapshot["raw_bytes"])
    medians = {label: sorted(values)[2] for label, values in samples.items()}
    record_property("disk_retention", json.dumps({"legacy_rows": 1001, "new_rows": 192,
                    "raw_rows": snapshot["raw_rows"], "raw_bytes": snapshot["raw_bytes"],
                    "file_before": before, "file_after": after,
                    "legacy_limit_bytes": legacy_pages * page_size, "dropped": snapshot["dropped"],
                    "query_plans": plans, "median_read_seconds": medians}))
    for kind in ("snapshot", "trim"):
        assert "COVERING INDEX" in " ".join(plans.get(kind, [])), f"{kind} reads raw payload pages"
    assert snapshot["raw_rows"] == 1193, "retention by payload bytes removed accepted events"
    assert snapshot["levels"]["INFO"] == 1193
    assert snapshot["raw_bytes"] > 64 * 1024 * 1024
    assert after > 64 * 1024 * 1024 and after > before, "writer still has the previous disk page limit"
    assert snapshot["dropped"] == 0 and not snapshot["error"]
    archive.close()
    assert archive.drained
    reopened = archive_factory(path)
    assert reopened.drain(5)
    snapshot = reopened.snapshot()
    assert snapshot["raw_rows"] == 1193 and snapshot["raw_bytes"] > 64 * 1024 * 1024
    assert snapshot["levels"]["INFO"] == 1193


def test_broken_archive_degrades_without_recursive_logging_or_losing_worker_ownership(
    archive_factory, tmp_path,
):
    path = tmp_path / "broken.sqlite"
    path.write_bytes(b"not a sqlite database")
    archive = archive_factory(path)
    logger = _logger(archive)
    started = time.monotonic()
    for _ in range(100):
        logger.info("still responsive")
    assert time.monotonic() - started < 0.5
    archive.drain(5)
    snapshot = archive.snapshot()
    assert snapshot["error"], "an unavailable archive was reported as healthy"


def test_debug_resource_aggregates_use_sample_payloads_without_extra_sampling(archive_factory):
    archive = archive_factory()
    logger = _logger(archive)
    logger.name = "mediadl.services.resource_monitor"
    sample = {"sampled_at": "2026-10-27T00:00:00+00:00", "elapsed_seconds": 30.0,
              "gap_reset": False, "processes": [
                  {"pid": 1, "cpu_percent": 10.0, "rss_bytes": 1024},
                  {"pid": 2, "cpu_percent": 20.0, "rss_bytes": 2048},
              ]}
    for _ in range(2):
        logger.debug("resource_sample %s", json.dumps(sample))
    assert archive.drain(5)
    snapshot = archive.snapshot()
    assert snapshot["sample_count"] == 2
    assert snapshot["cpu_percent"] == pytest.approx(30.0)
    assert snapshot["rss_bytes"] == 3072


def test_archive_burst_is_nonblocking_bounded_and_reports_drops(
    modules, archive_factory, monkeypatch, record_property,
):
    entered, release = threading.Event(), threading.Event()
    original_connect = sqlite3.connect
    budget = {}

    class HeldWriter(sqlite3.Connection):
        def execute(self, sql, *args, **kwargs):
            if sql.startswith("BEGIN IMMEDIATE") and not budget:
                budget["hard_bytes"] = (
                    super().execute("PRAGMA max_page_count").fetchone()[0]
                    * super().execute("PRAGMA page_size").fetchone()[0]
                )
                budget["journal"] = super().execute("PRAGMA journal_mode").fetchone()[0]
            if "INSERT INTO events" in sql and not entered.is_set():
                entered.set()
                assert release.wait(5), "the test never released its held disk write"
            return super().execute(sql, *args, **kwargs)

    def connect(*args, **kwargs):
        kwargs["factory"] = HeldWriter
        return original_connect(*args, **kwargs)

    monkeypatch.setattr(modules.archive.sqlite3, "connect", connect)
    archive = archive_factory(queue_bytes=4096, interval_seconds=0.01)
    logger = _logger(archive)
    try:
        logger.info("held first record")
        assert entered.wait(2)
        started = time.perf_counter()
        for number in range(500):
            logger.info("bounded burst %s %s", number, "x" * 200)
        enqueue_seconds = time.perf_counter() - started
        assert enqueue_seconds < 1, "accepted logging waited for the held SQLite writer"
        assert not archive.drain(0.01), "flush acknowledged a transaction still held before writing"
        archive.begin_shutdown()
        logger.info("after shutdown admission must be closed")
    finally:
        release.set()
    assert archive.drain(5)
    snapshot = archive.snapshot()
    assert snapshot["dropped"] > 0
    assert snapshot["levels"]["INFO"] + snapshot["dropped"] == 501
    assert not snapshot["error"]
    assert budget["hard_bytes"] > 64 * 1024 * 1024, "archive connection still sets a disk page limit"
    assert budget["journal"] == "delete"
    record_property("burst", json.dumps({"records": 500, "enqueue_seconds": enqueue_seconds,
                                          "dropped": snapshot["dropped"], "sqlite": budget}))


def test_two_logging_owners_share_archive_without_lost_or_double_counted_events(
    archive_factory, tmp_path,
):
    path = tmp_path / "shared.sqlite"
    main = archive_factory(path, interval_seconds=0.01)
    player = archive_factory(path, interval_seconds=0.01, track_activity=False)
    app_logger, player_logger = _logger(main), _logger(player)
    for number in range(100):
        app_logger.info("main accepted %s", number)
        player_logger.warning("player accepted %s", number)
    assert main.drain(5) and player.drain(5)
    snapshot = main.snapshot()
    assert snapshot["levels"] == {"INFO": 100, "WARNING": 100}
    assert snapshot["raw_rows"] == 200
    assert not snapshot["error"] and snapshot["dropped"] == 0
    assert len(_raw(path).splitlines()) == 200


def test_player_logging_process_and_main_share_durable_archive_without_double_accounting(
    archive_factory, tmp_path, diagnostics_lab, qtbot, caplog,
):
    # Decoder children no longer open the shared SQLite archive. The existing
    # parent handler receives each bounded diagnostic once via PlayerProcess.
    shared = tmp_path / "process-shared.sqlite"
    archive = archive_factory(shared, interval_seconds=0.01)
    logger = _logger(archive)
    for number in range(100):
        logger.info("main process accepted %s", number)
    root = logging.getLogger()
    root.addHandler(archive)
    try:
        with caplog.at_level(logging.INFO):
            relay_children_to_archive(diagnostics_lab, archive, qtbot)
    finally:
        root.removeHandler(archive)
    assert archive.drain(5)
    with sqlite3.connect(shared) as connection:
        main_rows = connection.execute("SELECT count(*) FROM events WHERE message LIKE 'main process accepted %'").fetchone()[0]
    assert main_rows == 100
    assert not archive.snapshot()["error"] and archive.snapshot()["dropped"] == 0


def test_fatal_bootstrap_persists_last_error_and_releases_archive_worker(
    archive_factory, monkeypatch,
):
    from mediadl.app import main

    archive = archive_factory()
    root = logging.getLogger()
    root.addHandler(archive)
    monkeypatch.setattr(root, "level", logging.INFO)
    monkeypatch.setattr(main, "install_excepthook", lambda: None)
    monkeypatch.setattr(main, "block_foreign_injections", lambda: None)
    monkeypatch.setattr(main.crash_reports, "start_fault_log", lambda: None)
    monkeypatch.setattr(main, "Application", lambda: SimpleNamespace(create=lambda _: None))
    monkeypatch.setattr(main, "SingleInstance", lambda: SimpleNamespace(acquire=lambda: True))
    fatal = []
    monkeypatch.setattr(main, "_show_fatal_dialog", fatal.append)

    def fail():
        logging.getLogger("bootstrap-fixture").info("accepted before bootstrap fault")
        raise RuntimeError("controlled bootstrap statistics fault")

    monkeypatch.setattr(main, "bootstrap", fail)
    try:
        assert main.main(["mda-statistics-startup-fault"]) == 2
        assert fatal == ["controlled bootstrap statistics fault"]
        assert archive.drained, "fatal bootstrap returned with a live archive writer"
        snapshot = archive.snapshot()
        assert snapshot["levels"]["INFO"] == 1
        assert snapshot["levels"]["CRITICAL"] == 1
        assert "accepted before bootstrap fault" in _raw(archive.path)
        assert "controlled bootstrap statistics fault" in _raw(archive.path)
    finally:
        root.removeHandler(archive)


def test_uptime_ignores_sleep_gap_disabled_info_and_player_owner(
    modules, archive_factory, monkeypatch,
):
    clock = SimpleNamespace(value=1000.0)
    monkeypatch.setattr(modules.archive, "time", SimpleNamespace(
        time=time.time, monotonic=lambda: clock.value,
    ))
    monkeypatch.setattr(logging.getLogger(), "level", logging.INFO)
    archive = archive_factory(interval_seconds=0.01)
    player = archive_factory(archive.path, interval_seconds=0.01, track_activity=False)
    logger, player_logger = _logger(archive), _logger(player)
    logger.info("initial clock")
    player_logger.info("initial player clock")
    assert archive.drain(5) and player.drain(5)
    clock.value += 10
    logger.info("active interval")
    player_logger.info("same interval in player")
    assert archive.drain(5) and player.drain(5)
    assert archive.snapshot()["uptime_seconds"] == pytest.approx(10)
    clock.value += 600
    logger.info("resumed after a suspended interval")
    assert archive.drain(5)
    assert archive.snapshot()["uptime_seconds"] == pytest.approx(10)
    logging.getLogger().level = logging.ERROR
    clock.value += 10
    logger.error("INFO collection disabled")
    assert archive.drain(5)
    assert archive.snapshot()["uptime_seconds"] == pytest.approx(10)


def test_statistics_reads_stay_off_gui_and_ignore_hidden_or_shutdown_results(
    modules, settings, qtbot,
):
    assert modules.controller is not None, "settings has no asynchronous statistics controller"
    entered, release = threading.Event(), threading.Event()
    gui_thread = threading.get_ident()
    reads = []

    class Repository:
        def snapshot(self):
            reads.append(threading.get_ident())
            entered.set()
            assert release.wait(3)
            return {"downloads": 5, "bytes": 100, "duration": 20.0, "audio": 1, "days": []}

    owner = modules.controller.StatisticsController(settings, repository=Repository(), archive=None)
    changed = []
    owner.changed.connect(lambda: changed.append(dict(owner.snapshot)))
    try:
        assert not reads, "constructing a hidden statistics page started SQL work"
        owner.setPresented(True)
        qtbot.waitUntil(entered.is_set)
        owner.setPresented(False)
        release.set()
        qtbot.waitUntil(lambda: not owner.busy)
        assert reads and all(thread != gui_thread for thread in reads)
        assert not any(snapshot.get("downloads") == 5 for snapshot in changed), "late hidden-page results were published"
        owner.setPresented(True)
        qtbot.waitUntil(lambda: any(snapshot.get("downloads") == 5 for snapshot in changed))
        assert changed[-1]["downloads"] == 5
        entered.clear()
        release.clear()
        owner.refresh()
        qtbot.waitUntil(entered.is_set)
        before_shutdown = dict(owner.snapshot)
        owner.seal_shutdown()
        before = len(reads)
        owner.refresh()
        owner.setPresented(True)
        assert len(reads) == before
        release.set()
        qtbot.waitUntil(lambda: owner._jobs.idle)
        assert owner.snapshot == before_shutdown, "late shutdown result changed the dashboard"
    finally:
        release.set()
        owner.shutdown()


def test_dashboard_disables_unavailable_cards_and_presents_earned_progress_and_daily_bars(
    modules, settings, qtbot,
):
    assert modules.controller is not None
    today = datetime.now().strftime("%Y-%m-%d")

    class Repository:
        def snapshot(self):
            return {"downloads": 10, "bytes": 1024**3, "duration": 600.0, "audio": 9,
                    "days": [{"day": today, "count": 5, "bytes": 42}]}

    class Archive:
        def snapshot(self):
            return {"levels": {"INFO": 5}, "uptime_seconds": 60, "cpu_percent": 12.5,
                    "rss_bytes": 4096, "sample_count": 2, "raw_bytes": 200, "raw_rows": 5, "raw_limit": 100_000,
                    "dropped": 3, "error": ""}

    settings.advanced.log_level = "WARNING"
    owner = modules.controller.StatisticsController(settings, archive=Archive(), repository=Repository())
    try:
        owner.setPresented(True)
        qtbot.waitUntil(lambda: not owner.busy)
        snapshot = owner.snapshot
        assert all(card["enabled"] for card in snapshot["cards"][:3])
        assert all(not card["enabled"] for card in snapshot["cards"][3:])
        assert "INFO" in snapshot["cards"][3]["hint"]
        assert "DEBUG" in snapshot["cards"][4]["hint"]
        assert [goal["earned"] for goal in snapshot["achievements"][:6]] == [True, True, False, True, False, False]
        assert snapshot["achievements"][4]["progress"] == pytest.approx(0.9)
        assert len(snapshot["days"]) == 365
        assert sum(day["count"] for day in snapshot["days"]) == 5
        assert snapshot["days"][-1]["fraction"] == 1
        assert snapshot["dropped"] == 3
        storage = "".join(snapshot["storage"].split())
        assert "100000" in storage and "5" in storage
        assert "16МиБ" not in storage and "30дней" not in storage
        settings.advanced.log_level = "INFO"
        owner.refresh()
        qtbot.waitUntil(lambda: not owner.busy)
        assert owner.snapshot["cards"][3]["enabled"]
        assert not owner.snapshot["cards"][4]["enabled"]
        settings.advanced.log_level = "DEBUG"
        owner.refresh()
        qtbot.waitUntil(lambda: not owner.busy)
        assert all(card["enabled"] for card in owner.snapshot["cards"])
    finally:
        owner.shutdown()
