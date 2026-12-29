"""New award notices share the accepted ledger transaction and survive restart."""

from __future__ import annotations

import importlib
import importlib.util
import io
import logging
import sqlite3
import subprocess
import sys
import tarfile
import threading
from pathlib import Path

import pytest

from tests.unit.test_statistics_periods import period_api as period_api

ROOT = Path(__file__).resolve().parents[2]


def _controller(period_api):
    path = period_api.source_root / "mediadl/ui/controllers/achievement_controller.py"
    assert path.is_file(), "the application has no independent earned-achievement notification owner"
    spec = importlib.util.find_spec("mediadl.ui.controllers.achievement_controller")
    assert spec is not None, "the application has no independent earned-achievement notification owner"
    return importlib.import_module("mediadl.ui.controllers.achievement_controller").AchievementController


def _notices(connection):
    assert connection.execute("SELECT name FROM sqlite_master WHERE name='statistics_achievement_notifications'").fetchone(), "durable achievement notification inbox is absent"
    return [dict(zip(("id", "scope", "acknowledged", "created"), row, strict=True))
            for row in connection.execute("SELECT id,scope,acknowledged,created FROM statistics_achievement_notifications ORDER BY created,id")]


def test_download_award_inbox_is_atomic_with_history_and_ack_persists(period_api, tmp_path):
    from mediadl.database.history_repository import HistoryRepository

    database = period_api.connection.Database(tmp_path / "history.sqlite")
    database.open()
    try:
        history = HistoryRepository(database)
        with database.transaction() as conn:
            assert not _notices(conn)
        with pytest.raises(RuntimeError, match="controlled rollback"):
            with database.transaction() as conn:
                history.add({"source_url": "https://example.invalid/rollback", "status": "completed"}, conn=conn)
                assert {row["id"] for row in _notices(conn)} == {"download.first"}
                raise RuntimeError("controlled rollback")
        assert history.count() == 0
        with database.transaction() as conn:
            assert not _notices(conn)
        identity = history.add({"source_url": "https://example.invalid/accepted", "status": "completed"})
        with database.transaction() as conn:
            rows = _notices(conn)
            assert len(rows) == 1 and rows[0]["id"] == "download.first"
            assert rows[0]["scope"] == "downloads" and rows[0]["acknowledged"] == 0 and rows[0]["created"]
            pending = period_api.ledger.pending_notifications(conn)
            assert [row["id"] for row in pending] == ["download.first"]
            assert pending[0]["title"] and pending[0]["hint"] and not pending[0]["hidden"]
            assert not {"definition", "goals", "condition", "evidence"} & pending[0].keys()
            period_api.ledger.acknowledge_notification(conn, "download.first")
        history.update_status(identity, "failed")
        history.update_status(identity, "completed")
        history.delete(identity)
        database.close()
        database.open()
        with database.transaction() as conn:
            after = _notices(conn)
            assert len(after) == 1 and after[0]["id"] == rows[0]["id"] and after[0]["acknowledged"] == 1
            assert not period_api.ledger.pending_notifications(conn)
    finally:
        database.close()


def test_archive_award_inbox_rolls_back_with_event_and_retry_notifies_once(period_api, tmp_path, monkeypatch, qtbot):
    monkeypatch.setattr(logging.getLogger(), "level", logging.INFO)
    startup_allowed = threading.Event()
    startup_observed = threading.Event()

    class SubscribedStartupArchive(period_api.archive.ArchiveHandler):
        def _run(self):
            assert startup_allowed.wait(5), "test did not release the subscribed archive startup"
            super()._run()

    owner = SubscribedStartupArchive(tmp_path / "archive.sqlite", interval_seconds=.01, track_activity=False)
    arrivals = []

    def committed():
        with sqlite3.connect(owner.path) as conn:
            arrivals.append({row["id"] for row in _notices(conn)})
        startup_observed.set()

    unsubscribe = owner.add_achievement_listener(committed) if hasattr(owner, "add_achievement_listener") else lambda: None
    try:
        owner.handle(logging.LogRecord("notification-fixture", logging.INFO, "", 0, "ready", (), None))
        startup_allowed.set()
        assert owner.drain(5)
        # Startup reconciles an existing inbox even when no award exists.
        # drain() guarantees the commit, not completion of its listeners.
        assert startup_observed.wait(5), "committed startup did not reconcile the inbox"
        assert arrivals == [set()]
        arrivals.clear()
        with sqlite3.connect(owner.path) as conn:
            assert not _notices(conn)
        original = period_api.ledger.sync_achievements

        def fail_after_ledger(*args, **kwargs):
            original(*args, **kwargs)
            raise sqlite3.OperationalError("controlled transaction failure")

        # Fail after the trigger has inserted a notice, before the worker's
        # transaction can commit either the event, the ledger or the notice.
        with monkeypatch.context() as patch:
            patch.setattr(period_api.archive, "sync_achievements", fail_after_ledger)
            assert owner.record_feature("cache_hit", 123, event_id="a" * 32)
            assert not owner.drain(.2)
        with sqlite3.connect(owner.path) as conn:
            assert not _notices(conn)
            assert conn.execute("SELECT count(*) FROM feature_events").fetchone()[0] == 0
        assert not arrivals, "rollback published an earned-achievement arrival"
        assert owner.record_feature("cache_hit", 123, event_id="a" * 32) and owner.drain(5)
        assert owner.record_feature("sleep_recovery", 2, event_id="b" * 32) and owner.drain(5)
        qtbot.waitUntil(lambda: any("secret.cache.return" in batch for batch in arrivals))
        with sqlite3.connect(owner.path) as conn:
            notices = _notices(conn)
            ids = {row["id"] for row in notices}
            assert {"A53", "secret.cache.return", "recovery.sleep"} <= ids
            assert len(ids) == len(notices)
            pending = period_api.ledger.pending_notifications(conn)
            special = next(row for row in pending if row["id"] == "secret.cache.return")
            assert special["hidden"] and special["hint"] == "Используйте готовую копию и восстановите видео после сна"
            for row in pending:
                period_api.ledger.acknowledge_notification(conn, row["id"])
        assert owner.record_feature("cache_hit", 123, event_id="a" * 32) and owner.drain(5)
        with sqlite3.connect(owner.path) as conn:
            after = _notices(conn)
            assert {row["id"] for row in after} == ids and all(row["acknowledged"] for row in after)
    finally:
        startup_allowed.set()
        unsubscribe()
        owner.close()
        assert owner.drained


def test_published_database_upgrade_does_not_announce_previously_earned_awards(period_api, tmp_path):
    packed = subprocess.run(["git", "archive", "3d70b64", "src"], cwd=ROOT, capture_output=True, check=True).stdout
    baseline = tmp_path / "published"
    baseline.mkdir()
    with tarfile.open(fileobj=io.BytesIO(packed)) as archive:
        archive.extractall(baseline, filter="data")
    path = tmp_path / "published-history.sqlite"
    archive_path = tmp_path / "published-archive.sqlite"
    script = '''import sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from mediadl.database.connection import Database
from mediadl.database.history_repository import HistoryRepository
from mediadl.services.statistics import ArchiveHandler
import logging
database = Database(Path(sys.argv[2]))
database.open()
HistoryRepository(database).add({"source_url":"https://example.invalid/published", "status":"completed"})
database.close()
logging.getLogger().setLevel(logging.INFO)
archive = ArchiveHandler(Path(sys.argv[3]), interval_seconds=.01, track_activity=False)
assert archive.record_feature("cache_hit", 123, event_id="a" * 32)
assert archive.record_feature("sleep_recovery", 2, event_id="b" * 32)
assert archive.drain(5)
archive.close()
'''
    subprocess.run([sys.executable, "-c", script, str(baseline / "src"), str(path), str(archive_path)],
                   check=True, capture_output=True, text=True, timeout=15)
    database = period_api.connection.Database(path)
    database.open()
    try:
        with database.transaction() as conn:
            assert conn.execute("SELECT earned FROM statistics_achievements WHERE id='download.first'").fetchone()[0] == 1
            assert not _notices(conn), "an update re-announced a preexisting earned award"
    finally:
        database.close()
    with sqlite3.connect(archive_path) as conn:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 5
        assert conn.execute("SELECT earned FROM statistics_achievements WHERE id='secret.cache.return'").fetchone()[0] == 1
    archive = period_api.archive.ArchiveHandler(archive_path, interval_seconds=.01, track_activity=False)
    try:
        archive.handle(logging.LogRecord("notification-upgrade", logging.INFO, "", 0, "after upgrade", (), None))
        assert archive.drain(5)
        with sqlite3.connect(archive_path) as conn:
            assert not _notices(conn), "an archive update announced previously earned awards"
        assert not archive.pending_notifications()
    finally:
        archive.close()
        assert archive.drained


def test_controller_serializes_new_awards_wrong_ack_hide_and_restart_without_dashboard_reads(
    period_api, tmp_path, settings, qtbot, monkeypatch,
):
    from mediadl.database.history_repository import HistoryRepository

    cls = _controller(period_api)
    database = period_api.connection.Database(tmp_path / "history.sqlite")
    database.open()
    repository = period_api.repository.StatisticsRepository(database)
    history = HistoryRepository(database)
    reads = []
    original = repository.pending_notifications

    def measured(*args, **kwargs):
        reads.append(threading.get_ident())
        return original(*args, **kwargs)

    def no_dashboard():
        pytest.fail("achievement notifications read the full statistics dashboard")

    monkeypatch.setattr(repository, "pending_notifications", measured)
    monkeypatch.setattr(repository, "snapshot", no_dashboard)
    owner = cls(settings, archive=None, repository=repository)
    try:
        history.add({"source_url": "https://example.invalid/first", "status": "completed"})
        owner.check()
        qtbot.wait(30)
        assert not owner.pending and not reads and not owner.canPresent
        owner.modalOpened()
        owner.setPresented(True)
        owner.check()
        qtbot.waitUntil(lambda: owner.pending.get("id") == "download.first")
        assert not owner.canPresent
        owner.modalClosed()
        qtbot.waitUntil(lambda: owner.canPresent)
        initial = dict(owner.pending)
        owner.acknowledge("stale-or-unknown")
        assert owner.pending == initial
        with database.transaction() as conn:
            assert _notices(conn)[0]["acknowledged"] == 0
        history.add({"source_url": "https://example.invalid/large", "status": "completed", "file_size": 1024**3})
        owner.check()
        qtbot.waitUntil(lambda: not owner._scheduled and owner._jobs.idle)
        assert owner.pending == initial, "a newer award replaced the notice that is already being presented"
        owner.acknowledge(initial["id"])
        qtbot.waitUntil(lambda: owner.pending.get("id") == "download.gigabyte")
        assert owner.canPresent
        with database.transaction() as conn:
            assert next(row for row in _notices(conn) if row["id"] == "download.first")["acknowledged"] == 1
        owner.acknowledge("download.gigabyte")
        owner.setPresented(False)
        owner.shutdown()
        qtbot.waitUntil(lambda: owner._jobs.idle)
        with database.transaction() as conn:
            assert all(row["acknowledged"] for row in _notices(conn)), "hiding or shutdown cancelled an accepted ACK"
        assert reads and all(identity != threading.get_ident() for identity in reads)
        database.close()
        database.open()
        reopened = cls(settings, archive=None, repository=repository)
        try:
            reopened.setPresented(True)
            reopened.check()
            qtbot.waitUntil(lambda: not reopened._scheduled and reopened._jobs.idle)
            assert not reopened.pending and not reopened.canPresent, "an acknowledged award reappeared after restart"
        finally:
            reopened.shutdown()
            qtbot.waitUntil(lambda: reopened._jobs.idle)
    finally:
        owner.shutdown()
        qtbot.waitUntil(lambda: owner._jobs.idle)
        database.close()


def test_hidden_archive_awards_notify_after_commit_when_gui_returns_and_ack_survives_shutdown(
    period_api, tmp_path, settings, qtbot, monkeypatch,
):
    cls = _controller(period_api)
    monkeypatch.setattr(logging.getLogger(), "level", logging.INFO)
    database = period_api.connection.Database(tmp_path / "history.sqlite")
    database.open()
    repository = period_api.repository.StatisticsRepository(database)
    archive = period_api.archive.ArchiveHandler(tmp_path / "archive.sqlite", interval_seconds=.01, track_activity=False)
    reads = []
    original = archive.pending_notifications

    def measured():
        reads.append(True)
        return original()

    monkeypatch.setattr(archive, "pending_notifications", measured)
    owner = cls(settings, archive=archive, repository=repository)
    expected = {"A53", "secret.cache.return", "recovery.sleep"}
    try:
        assert archive.record_feature("cache_hit", 123, event_id="a" * 32)
        assert archive.record_feature("sleep_recovery", 2, event_id="b" * 32)
        assert archive.drain(5)
        qtbot.wait(30)
        assert not owner.pending and not reads
        owner.setPresented(True)
        qtbot.waitUntil(lambda: bool(owner.pending))
        notices = []
        while len(notices) < len(expected):
            identity = owner.pending["id"]
            assert identity not in notices
            notices.append(identity)
            if identity == "secret.cache.return":
                assert owner.pending["hidden"] and owner.pending["hint"]
            owner.acknowledge(identity)
            if len(notices) < len(expected):
                qtbot.waitUntil(lambda previous=identity: bool(owner.pending) and owner.pending["id"] != previous)
        assert set(notices) == expected
        owner.setPresented(False)
        owner.shutdown()
        assert archive.drain(5)
        qtbot.waitUntil(lambda: owner._jobs.idle)
        with sqlite3.connect(archive.path) as conn:
            rows = _notices(conn)
            assert {row["id"] for row in rows} == expected and all(row["acknowledged"] for row in rows)
        hidden_reads = len(reads)
        owner.check()
        qtbot.wait(30)
        assert len(reads) == hidden_reads
    finally:
        owner.shutdown()
        qtbot.waitUntil(lambda: owner._jobs.idle)
        archive.close()
        assert archive.drained
        database.close()


def test_accepted_main_ack_retries_transient_sql_failure_after_hide_and_shutdown(
    period_api, tmp_path, settings, qtbot, monkeypatch,
):
    from mediadl.database.history_repository import HistoryRepository

    cls = _controller(period_api)
    database = period_api.connection.Database(tmp_path / "history.sqlite")
    database.open()
    repository = period_api.repository.StatisticsRepository(database)
    owner = cls(settings, archive=None, repository=repository)
    try:
        HistoryRepository(database).add({"source_url": "https://example.invalid/first", "status": "completed"})
        owner.setPresented(True)
        qtbot.waitUntil(lambda: owner.pending.get("id") == "download.first")
        original = repository.pending_notifications
        failures = []

        def fail_two_writes(acknowledge=()):
            if acknowledge and len(failures) < 2:
                failures.append(tuple(acknowledge))
                raise sqlite3.OperationalError("controlled temporary lock")
            return original(acknowledge)

        monkeypatch.setattr(repository, "pending_notifications", fail_two_writes)
        assert owner.acknowledge("download.first")
        owner.setPresented(False)
        owner.shutdown()
        qtbot.waitUntil(lambda: owner.drained, timeout=5000)
        assert len(failures) == 2
        with database.transaction() as conn:
            assert _notices(conn)[0]["acknowledged"] == 1
    finally:
        owner.shutdown()
        qtbot.waitUntil(lambda: owner.drained, timeout=5000)
        database.close()
