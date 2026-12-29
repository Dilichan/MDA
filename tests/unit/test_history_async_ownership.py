"""History read/write ownership with real Qt, SQLite WAL and filesystem calls."""

from __future__ import annotations

import hashlib
import importlib
import importlib.util
import io
import sys
import tarfile
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest
from PySide6.QtCore import QTimer

ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture(scope="session", autouse=True)
def history_sources(request, tmp_path_factory):
    revision = request.config.getoption("--history-baseline-revision")
    if not revision:
        yield
        return
    archive = ROOT / "tests/.pytest_cache" / f"startup-baseline-{revision}.tar"
    payload = archive.read_bytes()
    assert hashlib.sha256(payload).hexdigest() == archive.with_suffix(".sha256").read_text().strip()
    exported = tmp_path_factory.mktemp("history-baseline")
    saved = []
    names = ("mediadl.database.history_repository", "mediadl.ui.controllers.history_controller")
    originals = {name: importlib.import_module(name) for name in names}
    with tarfile.open(fileobj=io.BytesIO(payload)) as source:
        assert source.pax_headers.get("comment", "").startswith(revision)
        for name in names:
            original = originals[name]
            parent_name, attribute = name.rsplit(".", 1)
            parent = importlib.import_module(parent_name)
            saved.append((name, original, parent, attribute))
            relative = "src/" + name.replace(".", "/") + ".py"
            stream = source.extractfile(relative)
            assert stream is not None
            target = exported / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(stream.read())
            spec = importlib.util.spec_from_file_location(name, target)
            assert spec and spec.loader
            module = importlib.util.module_from_spec(spec)
            sys.modules[name] = module
            setattr(parent, attribute, module)
            spec.loader.exec_module(module)
    try:
        yield
    finally:
        for name, original, parent, attribute in reversed(saved):
            sys.modules[name] = original
            setattr(parent, attribute, original)


@pytest.fixture
def h(history_sources, database, settings, qapp, qtbot):
    from mediadl.database import history_repository as repository
    from mediadl.ui.controllers import history_controller as controller

    controls = []

    def create():
        owner = controller.HistoryController(settings)
        controls.append(owner)
        return owner

    yield SimpleNamespace(repo=repository.HistoryRepository(database), repository=repository,
                          controller=controller, create=create, db=database, gui=threading.get_ident())
    for owner in controls:
        close(owner)
        for name in ("_reads", "_actions"):
            jobs = getattr(owner, name, None)
            if jobs is not None:
                assert jobs._pool.waitForDone(4000)
    qtbot.wait(10)


def close(owner):
    shutdown = getattr(owner, "shutdown", None)
    if shutdown is not None:
        shutdown()


def add(h, title="alpha", **values):
    return h.repo.add({"title": title, "source_url": f"https://example.invalid/{title}",
                       "media_type": "video_audio", "platform": values.pop("platform", "A"),
                       "file_size": values.pop("file_size", 10), **values})


def ready(owner, qtbot, count):
    qtbot.waitUntil(lambda: owner.totalCount == count, timeout=3000)


def test_real_history_write_read_and_file_removal_are_a_positive_control(h, tmp_path):
    media = tmp_path / "positive.mp4"
    media.write_bytes(b"complete")
    identity = add(h, file_path=str(media))
    assert h.repo.get(identity).file_exists
    assert h.repo.delete_with_file(identity) == (True, "")
    assert h.repo.get(identity) is None and not media.exists()


def test_sql_read_is_owned_by_a_worker_while_qt_heartbeat_continues(h, monkeypatch, qtbot):
    add(h)
    entered, release = threading.Event(), threading.Event()
    observed, beats = [], []
    original = h.repository.HistoryRepository._find_rows

    def rows(repository, *args, **kwargs):
        observed.append(threading.get_ident())
        entered.set()
        if threading.get_ident() != h.gui:
            assert release.wait(3)
        return original(repository, *args, **kwargs)

    monkeypatch.setattr(h.repository.HistoryRepository, "_find_rows", rows)
    timer = QTimer()
    timer.setInterval(1)
    timer.timeout.connect(lambda: beats.append(True))
    timer.start()
    try:
        owner = h.create()
        qtbot.waitUntil(entered.is_set, timeout=2000)
        qtbot.wait(30)
        assert observed and all(identity != h.gui for identity in observed)
        assert beats and owner.visibleCount == 0
    finally:
        release.set()
        timer.stop()
    ready(owner, qtbot, 1)
    assert owner.visibleCount == 1


def test_burst_filters_cancel_one_active_read_and_only_the_latest_criteria_run(h, monkeypatch, qtbot):
    add(h)
    beta = add(h, "beta", platform="B")
    entered, release = threading.Event(), threading.Event()
    calls = []
    original = h.repository.HistoryRepository._find_rows

    def rows(repository, criteria, *args, **kwargs):
        calls.append((criteria.search, criteria.platform, threading.get_ident()))
        if len(calls) == 1:
            entered.set()
            if threading.get_ident() != h.gui:
                assert release.wait(3)
        return original(repository, criteria, *args, **kwargs)

    monkeypatch.setattr(h.repository.HistoryRepository, "_find_rows", rows)
    try:
        owner = h.create()
        qtbot.waitUntil(entered.is_set, timeout=2000)
        owner.search = "alpha"
        owner.search = "beta"
        owner.platformFilter = "B"
        qtbot.wait(20)
        assert len(calls) == 1, "a pending filter ran before the active read exited"
    finally:
        release.set()
    qtbot.waitUntil(lambda: owner.visibleCount == 1 and owner.model.get(0)["id"] == beta, timeout=3000)
    assert [(search, platform) for search, platform, _identity in calls] == [("", ""), ("beta", "B")]
    assert all(identity != h.gui for _search, _platform, identity in calls)
    assert owner.totalCount == 2 and owner.platforms == ["A", "B"]


def test_cached_row_url_and_platform_properties_perform_no_sql_or_stat_on_gui(h, monkeypatch, qtbot, tmp_path):
    media = tmp_path / "alpha.mp4"
    media.write_bytes(b"complete")
    identity = add(h, file_path=str(media))
    owner = h.create()
    ready(owner, qtbot, 1)

    def forbidden(*_args, **_kwargs):
        raise AssertionError("a cached GUI property performed storage I/O")

    for name in ("get", "count", "total_size", "platforms"):
        monkeypatch.setattr(owner._repository, name, forbidden)
    original = Path.stat

    def stat(path, *args, **kwargs):
        if path == media and threading.get_ident() == h.gui:
            forbidden()
        return original(path, *args, **kwargs)

    monkeypatch.setattr(Path, "stat", stat)
    for _read in range(8):
        assert owner.totalCount == 1 and owner.visibleCount == 1 and owner.platforms == ["A"]
        assert owner.sourceUrl(identity) == "https://example.invalid/alpha"
        assert owner.record(identity)["fileExists"] is True


def test_reentrant_filter_signal_cannot_publish_an_already_queued_stale_read(h, qtbot, qapp):
    alpha, beta = add(h), add(h, "beta")
    owner = h.create()
    ready(owner, qtbot, 2)
    owner.search = "alpha"
    jobs = getattr(owner, "_reads", None)
    assert jobs is not None, "history reads need an independently cancellable owner"
    # Wait for physical work without delivering its queued Qt reply.
    assert jobs._pool.waitForDone(2000)
    published = []
    owner.model.modelReset.connect(
        lambda: published.append([owner.model.get(row)["id"] for row in range(owner.visibleCount)]),
    )
    owner.filtersChanged.connect(qapp.processEvents)
    owner.search = "beta"
    qtbot.waitUntil(lambda: owner.visibleCount == 1 and owner.model.get(0)["id"] == beta, timeout=3000)
    assert [alpha] not in published and published[-1] == [beta]


def test_shutdown_during_real_file_stat_stops_remaining_rows_and_discards_reply(h, monkeypatch, qtbot, tmp_path):
    files = [tmp_path / f"row-{number}.mp4" for number in range(3)]
    for number, media in enumerate(files):
        media.write_bytes(b"complete")
        add(h, f"row{number}", file_path=str(media))
    entered, release = threading.Event(), threading.Event()
    probes, notices = [], []
    original = Path.stat

    def stat(path, *args, **kwargs):
        if path in files:
            probes.append((str(path), threading.get_ident()))
            if len(probes) == 1:
                entered.set()
                if threading.get_ident() != h.gui:
                    assert release.wait(3)
        return original(path, *args, **kwargs)

    monkeypatch.setattr(Path, "stat", stat)
    try:
        owner = h.create()
        owner.notice.connect(lambda *args: notices.append(args))
        qtbot.waitUntil(entered.is_set, timeout=2000)
        close(owner)
        assert probes[0][1] != h.gui
    finally:
        release.set()
    jobs = getattr(owner, "_reads", None)
    if jobs is not None:
        assert jobs._pool.waitForDone(3000)
    qtbot.wait(20)
    assert len(probes) == 1 and owner.visibleCount == 0 and notices == []


def test_snapshot_rows_totals_and_platforms_survive_a_real_concurrent_wal_commit(h, monkeypatch):
    from mediadl.database.connection import Database

    add(h)
    writer_db = Database(h.db.path)
    writer_db.open()
    writer_repo = h.repository.HistoryRepository(writer_db)
    entered, committed = threading.Event(), threading.Event()
    errors = []
    original = h.repo._find_rows

    def rows(*args, **kwargs):
        result = original(*args, **kwargs)
        entered.set()
        assert committed.wait(3), errors
        return result

    monkeypatch.setattr(h.repo, "_find_rows", rows)

    def write():
        try:
            assert entered.wait(3)
            writer_repo.add({"title": "beta", "platform": "B", "file_size": 20})
        except BaseException as error:
            errors.append(error)
        finally:
            committed.set()

    worker = threading.Thread(target=write, name="history-test-writer", daemon=True)
    worker.start()
    try:
        criteria = h.repository.HistoryFilter()
        snapshot = getattr(h.repo, "snapshot", None)
        if snapshot is None:
            # Exactly the old controller's separate reads, with a real writer
            # committing between rows and totals rather than a fake count.
            result = (h.repo.find_all(criteria), h.repo.count(), h.repo.total_size(), h.repo.platforms())
        else:
            result = snapshot(criteria)
        records, count, size, platforms = result
        assert errors == []
        assert ([record.title for record in records], count, size, platforms) == (["alpha"], 1, 10, ["A"])
    finally:
        entered.set()
        worker.join(4)
        writer_db.close()
        assert not worker.is_alive()


@pytest.mark.parametrize("action", ["delete", "delete_file", "clear"])
def test_one_accepted_mutation_keeps_busy_until_sql_ack_and_refreshes_latest_filter(
    h, monkeypatch, qtbot, tmp_path, action,
):
    alpha, beta = tmp_path / "alpha.mp4", tmp_path / "beta.mp4"
    alpha.write_bytes(b"alpha")
    beta.write_bytes(b"beta")
    first, second = add(h, file_path=str(alpha)), add(h, "beta", file_path=str(beta))
    owner = h.create()
    ready(owner, qtbot, 2)
    entered, release = threading.Event(), threading.Event()
    observed, notices, beats = [], [], []
    owner.notice.connect(lambda *args: notices.append(args))
    original = h.db.execute

    def execute(sql, *args, **kwargs):
        if sql.startswith("DELETE FROM history"):
            observed.append(threading.get_ident())
            entered.set()
            if threading.get_ident() != h.gui:
                assert release.wait(3)
        return original(sql, *args, **kwargs)

    monkeypatch.setattr(h.db, "execute", execute)
    timer = QTimer()
    timer.setInterval(1)
    timer.timeout.connect(lambda: beats.append(True))
    timer.start()
    try:
        if action == "clear":
            owner.clearHistory()
        elif action == "delete_file":
            owner.deleteRecordWithFile(first)
        else:
            owner.deleteRecord(first)
        qtbot.waitUntil(entered.is_set, timeout=2000)
        assert notices == [] and observed == [observed[0]] and observed[0] != h.gui
        assert owner.actionBusy
        owner.deleteRecord(second)
        owner.clearHistory()
        owner.search = "beta"
        owner.refresh()
        qtbot.wait(25)
        assert beats and notices == [] and len(observed) == 1
        assert h.repo.get(first) is not None
    finally:
        release.set()
        timer.stop()
    expected = 0 if action == "clear" else 1
    qtbot.waitUntil(lambda: not owner.actionBusy and owner.totalCount == expected, timeout=3000)
    assert len(observed) == 1 and notices and notices[-1][1] == "info"
    assert h.repo.get(first) is None and beta.is_file()
    assert alpha.is_file() == (action != "delete_file")
    if expected:
        assert h.repo.get(second) is not None
        assert owner.visibleCount == 1 and owner.model.get(0)["id"] == second


def test_failed_sql_mutation_releases_busy_and_reports_error_without_success(h, monkeypatch, qtbot):
    identity = add(h)
    owner = h.create()
    ready(owner, qtbot, 1)
    entered, release = threading.Event(), threading.Event()
    notices = []
    owner.notice.connect(lambda *args: notices.append(args))
    original = h.db.execute

    def execute(sql, *args, **kwargs):
        if sql.startswith("DELETE FROM history"):
            entered.set()
            if threading.get_ident() != h.gui:
                assert release.wait(3)
            raise OSError("controlled SQL refusal")
        return original(sql, *args, **kwargs)

    monkeypatch.setattr(h.db, "execute", execute)
    try:
        owner.deleteRecord(identity)
        qtbot.waitUntil(entered.is_set, timeout=2000)
        assert notices == [] and owner.actionBusy
    finally:
        release.set()
    qtbot.waitUntil(lambda: bool(notices), timeout=3000)
    assert not owner.actionBusy and [level for _text, level in notices] == ["error"]
    assert h.repo.get(identity) is not None


def test_shutdown_during_accepted_write_allows_commit_but_no_reply_or_new_command(h, monkeypatch, qtbot):
    first, second = add(h), add(h, "beta")
    owner = h.create()
    ready(owner, qtbot, 2)
    entered, release, done = threading.Event(), threading.Event(), threading.Event()
    calls, notices = [], []
    original = h.db.execute
    owner.notice.connect(lambda *args: notices.append(args))

    def execute(sql, *args, **kwargs):
        if not sql.startswith("DELETE FROM history"):
            return original(sql, *args, **kwargs)
        calls.append(threading.get_ident())
        entered.set()
        try:
            if threading.get_ident() != h.gui:
                assert release.wait(3)
            return original(sql, *args, **kwargs)
        finally:
            done.set()

    monkeypatch.setattr(h.db, "execute", execute)
    try:
        owner.deleteRecord(first)
        qtbot.waitUntil(entered.is_set, timeout=2000)
        assert calls == [calls[0]] and calls[0] != h.gui
        close(owner)
        owner.clearHistory()
        owner.deleteRecord(second)
    finally:
        release.set()
    qtbot.waitUntil(done.is_set, timeout=3000)
    qtbot.wait(20)
    assert len(calls) == 1 and notices == []
    assert h.repo.get(first) is None and h.repo.get(second) is not None
