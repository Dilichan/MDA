"""History migration, bounded search and queue persistence in one SQLite owner."""

from __future__ import annotations

import importlib
import importlib.util
import json
import sqlite3
import subprocess
import sys
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest


@pytest.fixture
def engines(request, tmp_path, monkeypatch):
    revision = request.config.getoption("--database-baseline-revision")
    names = (
        "mediadl.database.migrations", "mediadl.database.history_repository",
        "mediadl.database.settings_repository", "mediadl.queue.task",
    )
    loaded = []
    for name in names:
        if not revision:
            loaded.append(importlib.import_module(name))
            continue
        relative = "src/" + name.replace(".", "/") + ".py"
        source = subprocess.run(
            ["git", "show", f"{revision}:{relative}"], check=True, capture_output=True,
            cwd=Path(__file__).resolve().parents[2],
        ).stdout
        path = tmp_path / (name.replace(".", "_") + ".py")
        path.write_bytes(source)
        spec = importlib.util.spec_from_file_location(name, path)
        assert spec is not None and spec.loader is not None
        module = importlib.util.module_from_spec(spec)
        monkeypatch.setitem(sys.modules, name, module)
        parent = importlib.import_module(name.rsplit(".", 1)[0])
        monkeypatch.setattr(parent, name.rsplit(".", 1)[1], module, raising=False)
        spec.loader.exec_module(module)
        loaded.append(module)

    connection = importlib.import_module("mediadl.database.connection")
    manager = importlib.import_module("mediadl.queue.manager")
    if revision:
        monkeypatch.setattr(connection, "apply_migrations", loaded[0].apply_migrations)
        monkeypatch.setattr(manager, "HistoryRepository", loaded[1].HistoryRepository)
        monkeypatch.setattr(manager, "QueueStateRepository", loaded[2].QueueStateRepository)
        for name in ("build_options", "create_task", "task_from_state", "task_to_state"):
            monkeypatch.setattr(manager, name, getattr(loaded[3], name))
    return SimpleNamespace(
        migrations=loaded[0], history=loaded[1], state=loaded[2], task=loaded[3],
        connection=connection, manager=manager,
    )


def seed_legacy(path, engines, *, version=1, count=4):
    """The published v1 schema owns the fixture; only later migration is tested."""
    with sqlite3.connect(path, isolation_level=None) as connection:
        engines.migrations.MIGRATIONS[0](connection)
        connection.executemany(
            "INSERT INTO history(source_url,title,author,platform,media_type,status,created_at,file_size) "
            "VALUES (?,?,?,?,?,?,?,?)",
            [
                (f"https://example.invalid/{index}", f"archive nebula {index:03d}", "Author",
                 "A" if index % 2 == 0 else "B",
                 "audio_only" if index % 3 == 0 else "video_audio",
                 "failed" if index % 5 == 0 else "completed",
                 f"2026-10-{index % 20 + 1:02d} 12:00:00", index)
                for index in range(count)
            ],
        )
        if version == 2:
            engines.migrations.MIGRATIONS[1](connection)
            assert not connection.execute(
                "SELECT rowid FROM history_fts WHERE history_fts MATCH 'archive'"
            ).fetchall(), "legacy fixture must contain the published empty-index defect"
        connection.execute(f"PRAGMA user_version={version}")


@pytest.fixture
def opened(engines, tmp_path):
    instances = []

    def open_database(path=None):
        db = engines.connection.Database(path or tmp_path / "application.db")
        db.open()
        instances.append(db)
        engines.connection.set_database(db)
        return db

    yield open_database
    for db in instances:
        db.close()
    engines.connection.set_database(None)


@pytest.mark.parametrize("version", [1, 2], ids=["upgrade-v1", "repair-v2"])
def test_migration_indexes_existing_history_and_does_not_rebuild_again(
    engines, opened, tmp_path, monkeypatch, version,
):
    path = tmp_path / "legacy.db"
    seed_legacy(path, engines, version=version)
    trace = []
    original_connect = sqlite3.connect

    def connect(*args, **kwargs):
        connection = original_connect(*args, **kwargs)
        connection.set_trace_callback(trace.append)
        return connection

    monkeypatch.setattr(engines.connection.sqlite3, "connect", connect)
    db = opened(path)
    repo = engines.history.HistoryRepository(db)
    assert len(repo.find_all(engines.history.HistoryFilter(search="archive"))) == 4
    assert sum("rebuild" in sql.lower() for sql in trace) == 1
    repo.add({"source_url": "https://example.invalid/new", "title": "archive new"})
    assert len(repo.find_all(engines.history.HistoryFilter(search="archive"))) == 5
    db.close()
    trace.clear()
    db = opened(path)
    assert len(engines.history.HistoryRepository(db).find_all(
        engines.history.HistoryFilter(search="archive"),
    )) == 5
    assert not any("rebuild" in sql.lower() for sql in trace)


def test_failed_rebuild_keeps_schema_version_and_retries_without_losing_history(
    engines, tmp_path,
):
    path = tmp_path / "rollback.db"
    seed_legacy(path, engines, version=2)

    class BrokenRebuild(sqlite3.Connection):
        fail = True

        def execute(self, sql, *args, **kwargs):
            if self.fail and "rebuild" in sql.lower():
                raise sqlite3.OperationalError("injected disk failure during FTS rebuild")
            return super().execute(sql, *args, **kwargs)

    with sqlite3.connect(path, isolation_level=None, factory=BrokenRebuild) as connection:
        with pytest.raises(sqlite3.OperationalError):
            engines.migrations.apply_migrations(connection)
        assert connection.execute("PRAGMA user_version").fetchone()[0] == 2
        assert connection.execute("SELECT COUNT(*) FROM history").fetchone()[0] == 4
        assert not connection.in_transaction
        connection.fail = False
        engines.migrations.apply_migrations(connection)
        assert len(connection.execute(
            "SELECT rowid FROM history_fts WHERE history_fts MATCH 'archive'",
        ).fetchall()) == 4


def test_sqlite_without_fts_keeps_history_search_and_reopen_usable(
    engines, opened, tmp_path, monkeypatch,
):
    path = tmp_path / "without-fts.db"
    seed_legacy(path, engines)
    original_connect = sqlite3.connect

    class NoFTS(sqlite3.Connection):
        def execute(self, sql, *args, **kwargs):
            if "using fts5" in sql.lower():
                raise sqlite3.OperationalError("no such module: fts5")
            return super().execute(sql, *args, **kwargs)

    def connect(*args, **kwargs):
        kwargs["factory"] = NoFTS
        return original_connect(*args, **kwargs)

    monkeypatch.setattr(engines.connection.sqlite3, "connect", connect)
    for _ in range(2):
        db = opened(path)
        repo = engines.history.HistoryRepository(db)
        assert len(repo.find_all(engines.history.HistoryFilter(search="archive"))) == 4
        assert db.query_one("PRAGMA user_version")[0] == engines.migrations.SCHEMA_VERSION
        assert db.query_one("SELECT COUNT(*) FROM history")[0] == 4
        db.close()


@pytest.mark.parametrize("order,reverse", [("file_size ASC", False), ("file_size DESC", True)])
def test_large_match_uses_bounded_query_with_filters_sorting_and_page(
    engines, opened, order, reverse,
):
    db = opened()
    repo = engines.history.HistoryRepository(db)
    for index in range(160):
        record_id = repo.add({
            "source_url": f"https://example.invalid/{index}", "title": f"nebula {index:03d}",
            "platform": "A" if index % 2 == 0 else "B", "file_size": index,
            "media_type": "audio_only" if index % 3 == 0 else "video_audio",
            "status": "failed" if index % 5 == 0 else "completed",
        })
        db.execute("UPDATE history SET created_at=? WHERE id=?",
                   (f"2026-10-{index % 20 + 1:02d} 12:00:00", record_id))
    trace = []
    with db.transaction() as connection:
        connection.setlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER, 32)
        connection.set_trace_callback(trace.append)
    found = repo.find_all(engines.history.HistoryFilter(
        search="neb", platform="A", media_type="video_audio", status="completed",
        date_from="2026-10-02", date_to="2026-10-18", order=order, limit=5, offset=2,
    ))
    expected = sorted([
        index for index in range(160)
        if index % 2 == 0 and index % 3 and index % 5 and 2 <= index % 20 + 1 <= 18
    ], reverse=reverse)[2:7]
    assert [record.file_size for record in found] == expected
    selects = [sql for sql in trace if sql.upper().startswith("SELECT") and "FROM HISTORY" in sql.upper()]
    assert len(selects) == 1, "MATCH results were materialized before the page query"
    assert "MATCH" in selects[0].upper()
    assert len(selects[0]) < 2000


def media_info():
    from mediadl.core.models import MediaFormat, MediaInfo

    return MediaInfo(
        title="Known nebula", author="Known author", duration=219.0,
        thumbnail_url="https://example.invalid/preview.jpg", width=None, height=None,
        formats=[MediaFormat(format_id="expired-stream", width=480, height=360, has_video=True)],
    )


def queue_manager(engines, settings, monkeypatch):
    manager = engines.manager.QueueManager(settings, object(), object())
    monkeypatch.setattr(manager, "_pump", lambda: None)
    return manager


def test_queue_reopen_preserves_late_metadata_without_reusing_expired_formats(
    engines, opened, qapp, qtbot, settings, monkeypatch,
):
    from mediadl.core.models import TaskStatus

    db = opened()
    manager = queue_manager(engines, settings, monkeypatch)
    task_id, error = manager.add("https://example.invalid/queue")
    assert task_id and not error
    assert manager.task(task_id).media_info is None
    # Simulate metadata from an actually running attempt, followed by its
    # resource-release outcome. QUEUED tasks cannot receive worker data.
    manager.task(task_id).status = TaskStatus.RUNNING
    manager._on_info(task_id, media_info())
    manager._on_suspended(task_id)
    assert manager.pause_task(task_id)
    manager.shutdown()
    qtbot.waitUntil(lambda: manager.drained, timeout=3000)
    path = db.path
    db.close()
    reopened = opened(path)
    restored = queue_manager(engines, settings, monkeypatch)
    try:
        assert restored.restore_pending()
        qtbot.waitUntil(lambda: restored.task(task_id) is not None, timeout=3000)
        task = restored.task(task_id)
        assert task.status is TaskStatus.PAUSED
        assert task.title == "Known nebula"
        assert task.duration == 219.0
        assert task.thumbnail == "https://example.invalid/preview.jpg"
        assert task.media_info.source_resolution == (480, 360)
        assert not task.media_info.formats and not task.media_info.audio_formats
        raw = json.loads(reopened.query_one("SELECT media_json FROM queue_state")[0])
        assert not raw.get("formats") and not raw.get("audio_formats")
    finally:
        restored.shutdown()
        qtbot.waitUntil(lambda: restored.drained, timeout=3000)


@pytest.mark.parametrize("legacy_media", [None, {"invalid": "metadata"}])
def test_legacy_saved_title_survives_missing_media(engines, settings, legacy_media):
    task = engines.task.task_from_state({
        "task_id": "legacy", "url": "https://example.invalid/old", "title": "Saved title",
        "media": legacy_media, "options": {},
    }, settings)
    assert task.title == "Saved title"


def test_legacy_metadata_forces_fresh_analysis_once_before_downloading(
    engines, settings, qapp, monkeypatch, tmp_path,
):
    from mediadl.downloader.download_worker import DownloadWorker

    task = engines.task.task_from_state({
        "task_id": "legacy", "url": "https://example.invalid/old", "title": "Known nebula",
        "media": media_info().model_dump(mode="json"), "options": {},
    }, settings)
    worker = DownloadWorker(task, settings, None, tmp_path / "unused-ffmpeg", tmp_path / "unused-ffprobe")
    refreshed = media_info()
    refreshed.formats[0].format_id = "fresh-stream"
    called = []

    def fetch(url, **_kwargs):
        called.append(url)
        return refreshed

    monkeypatch.setattr(worker._metadata, "fetch", fetch)
    assert worker._ensure_info().formats[0].format_id == "fresh-stream"
    assert worker._ensure_info().formats[0].format_id == "fresh-stream"
    assert called == [task.url], "cached stream selection suppressed fresh analysis or caused repeated analysis"


def test_migration_search_and_queue_share_persistence_during_background_history_write(
    engines, opened, settings, qapp, qtbot, tmp_path, monkeypatch,
):
    from mediadl.core.models import TaskStatus

    path = tmp_path / "shared.db"
    seed_legacy(path, engines, version=1, count=48)
    db = opened(path)
    repo = engines.history.HistoryRepository(db)
    manager = queue_manager(engines, settings, monkeypatch)
    task_id, error = manager.add("https://example.invalid/shared")
    assert task_id and not error
    checkpoint, proceed = threading.Event(), threading.Event()
    errors = []

    def write_history():
        try:
            repo.add({"source_url": "https://example.invalid/background", "title": "archive background"})
            checkpoint.set()
            assert proceed.wait(3)
            repo.add({"source_url": "https://example.invalid/after", "title": "archive after"})
        except BaseException as error:
            errors.append(error)
            checkpoint.set()

    worker = threading.Thread(target=write_history, daemon=True)
    worker.start()
    try:
        assert checkpoint.wait(3)
        assert not errors
        manager.task(task_id).status = TaskStatus.RUNNING
        manager._on_info(task_id, media_info())
        manager._on_suspended(task_id)
        assert manager.pause_task(task_id)
        with db.transaction() as connection:
            connection.setlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER, 32)
        assert len(repo.find_all(engines.history.HistoryFilter(search="archive", limit=3))) == 3
        manager.shutdown()
        qtbot.waitUntil(lambda: manager.drained, timeout=3000)
    finally:
        proceed.set()
        worker.join(3)
    assert not worker.is_alive() and not errors
    db.close()
    db = opened(path)
    assert engines.history.HistoryRepository(db).count() == 50
    restored = queue_manager(engines, settings, monkeypatch)
    try:
        assert restored.restore_pending()
        qtbot.waitUntil(lambda: restored.task(task_id) is not None, timeout=3000)
        assert restored.task(task_id).title == "Known nebula"
        assert len(engines.history.HistoryRepository(db).find_all(
            engines.history.HistoryFilter(search="archive", limit=7, offset=10),
        )) == 7
    finally:
        restored.shutdown()
        qtbot.waitUntil(lambda: restored.drained, timeout=3000)
