"""Independent queue I/O interleavings, with real SQLite and owned Qt workers.

Barriers are released in fixture teardown and have a hard deadline. The same
profile contains controller, queue, persistence, history and physical workers.
No actual network, media engine, user files or player process is involved.
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
import sqlite3
import sys
import threading
import time
import zipfile
from pathlib import Path
from types import SimpleNamespace

import pytest
from PySide6.QtCore import QRunnable, QTimer

from mediadl.core.models import TaskStatus
from mediadl.downloader.download_worker import WorkerSignals
from mediadl.queue.task import create_task, task_to_state
from mediadl.services import cleanup as cleanup_module
from mediadl.utils import paths


@pytest.fixture
def storage_sources(request, monkeypatch, tmp_path):
    from mediadl.database import history_repository, settings_repository
    from mediadl.queue import manager
    from mediadl.ui.controllers import history_controller, queue_controller

    revision = request.config.getoption("--queue-storage-baseline-revision")
    if revision:
        assert revision == "9a2bfb4"
        archive = Path(__file__).parents[1] / ".pytest_cache/queue-9a2bfb4.zip"
        assert hashlib.sha256(archive.read_bytes()).hexdigest() == (
            "b51584b03f51f64c23418ec1828791fd7f753c95207c2ccc839ea23900ea9891"
        )

        def load(relative):
            name = "mediadl." + relative.removesuffix(".py").replace("/", ".")
            with zipfile.ZipFile(archive) as zipped:
                source = zipped.read(relative)
            target = tmp_path / "baseline" / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(source)
            spec = importlib.util.spec_from_file_location(name, target)
            assert spec and spec.loader
            module = importlib.util.module_from_spec(spec)
            monkeypatch.setitem(sys.modules, name, module)
            spec.loader.exec_module(module)
            return module

        history_repository = load("database/history_repository.py")
        settings_repository = load("database/settings_repository.py")
        manager = load("queue/manager.py")
        queue_controller = load("ui/controllers/queue_controller.py")
        history_controller = load("ui/controllers/history_controller.py")
    return SimpleNamespace(
        manager=manager, state=settings_repository, history=history_repository,
        queue_ui=queue_controller, history_ui=history_controller,
    )


class Barrier:
    def __init__(self):
        self.entered = threading.Event()
        self.release = threading.Event()
        self.threads = []

    def hold(self):
        self.entered.set()
        assert self.release.wait(8), "test I/O barrier was not released"

    def release_after(self, seconds):
        def delayed():
            self.release.wait(seconds)
            self.release.set()
        thread = threading.Thread(target=delayed, name="queue-test-release", daemon=True)
        self.threads.append(thread)
        thread.start()

    def close(self):
        self.release.set()
        for thread in self.threads:
            thread.join(2)
            assert not thread.is_alive()


@pytest.fixture
def h(storage_sources, settings, database, monkeypatch, qtbot, qapp):
    sources = storage_sources
    workers = []
    errors = []
    barriers = []
    managers = []
    controllers = []

    class HeldDownload(QRunnable):
        def __init__(self, task, *_args):
            super().__init__()
            self.setAutoDelete(False)
            self.task = task.model_copy(deep=True)
            self.signals = WorkerSignals()
            self.entered = threading.Event()
            self.release = threading.Event()
            self.exited = threading.Event()
            self.cancelled = False
            self.suspended = False
            self.fail = False
            self.result = None
            workers.append(self)

        def cancel(self):
            self.cancelled = True

        def suspend(self):
            self.suspended = True

        def run(self):
            try:
                folder = paths.task_temp_dir(self.task.id)
                with (folder / "held.part").open("ab") as partial:
                    partial.write(b"owned bytes")
                    partial.flush()
                    self.entered.set()
                    assert self.release.wait(8), "test worker was not released"
                if self.cancelled:
                    def terminal():
                        self.signals.cancelled.emit(self.task.id)
                elif self.suspended:
                    def terminal():
                        self.signals.suspended.emit(self.task.id)
                elif self.fail:
                    def terminal():
                        self.signals.failed.emit(
                            self.task.id, {"code": "network_error", "message": "controlled failure"},
                        )
                else:
                    output = Path(self.task.options.output_directory) / (self.task.id + ".mp4")
                    output.parent.mkdir(parents=True, exist_ok=True)
                    output.write_bytes(b"completed owned output")
                    self.result = (str(output), [])
                    def terminal():
                        self.signals.finished.emit(self.task.id, *self.result)
                self.exited.set()
                terminal()
            except BaseException as error:
                errors.append(error)
                self.exited.set()
                self.signals.failed.emit(self.task.id, {"code": "unknown", "message": str(error)})

    monkeypatch.setattr(sources.manager, "DownloadWorker", HeldDownload)

    def manager():
        owner = sources.manager.QueueManager(
            settings, None, SimpleNamespace(ffmpeg_path=None, ffprobe_path=None),
        )
        managers.append(owner)
        return owner

    def barrier():
        item = Barrier()
        barriers.append(item)
        return item

    owner = manager()
    harness = SimpleNamespace(
        manager=owner, manager_factory=manager, workers=workers, errors=errors,
        barrier=barrier, db=database, settings=settings, sources=sources,
        controllers=controllers, qtbot=qtbot, qapp=qapp,
    )
    yield harness
    # Install cleanup before any accepted task or held SQL operation.
    for item in barriers:
        item.close()
    for worker in workers:
        worker.cancel()
        worker.release.set()
    for controller in controllers:
        if hasattr(controller, "shutdown"):
            controller.shutdown()
    for owner in managers:
        owner.shutdown()
        assert owner._pool.waitForDone(4000)
        if hasattr(owner, "drained"):
            qtbot.waitUntil(lambda owner=owner: owner.drained, timeout=4000)
        else:
            qtbot.wait(10)
    assert all(worker.exited.is_set() for worker in workers)
    assert not errors, errors


def submit(h, suffix="a"):
    task_id, error = h.manager.add("https://example.invalid/" + suffix)
    assert task_id and not error
    return task_id


def worker(h, task_id, attempt=0):
    h.qtbot.waitUntil(
        lambda: len([w for w in h.workers if w.task.id == task_id and w.entered.is_set()]) > attempt,
        timeout=3000,
    )
    return [w for w in h.workers if w.task.id == task_id][attempt]


def pending(h):
    return {row["task_id"] for row in h.manager._state.load_pending()}


def history(h):
    return h.db.query("SELECT * FROM history ORDER BY id")


def test_real_queue_worker_persistence_history_is_a_positive_control(h):
    task_id = submit(h)
    active = worker(h, task_id)
    assert task_id in pending(h)
    active.release.set()
    h.qtbot.waitUntil(lambda: len(history(h)) == 1, timeout=3000)
    h.qtbot.waitUntil(lambda: bool(h.manager.task(task_id).history_id), timeout=3000)
    assert task_id not in pending(h)
    assert Path(history(h)[0]["file_path"]).read_bytes() == b"completed owned output"


def test_real_sqlite_writer_lock_cannot_block_gui_or_admit_uncommitted_task(h):
    lock = sqlite3.connect(h.db.path, check_same_thread=False, isolation_level=None)
    lock.execute("BEGIN IMMEDIATE")
    release = threading.Event()
    def unlock():
        release.wait(0.35)
        lock.execute("COMMIT")
        lock.close()
    thread = threading.Thread(target=unlock, name="queue-test-sql-lock", daemon=True)
    thread.start()
    try:
        ticks = []
        timer = QTimer()
        timer.setInterval(5)
        timer.timeout.connect(lambda: ticks.append(True))
        timer.start()
        started = time.monotonic()
        task_id = submit(h)
        assert time.monotonic() - started < 0.15, "SQLite lock blocked queue command on GUI"
        h.qtbot.waitUntil(lambda: len(ticks) >= 4, timeout=200)
        assert not h.workers, "worker admitted before its durable state ACK"
        release.set()
        worker(h, task_id)
        timer.stop()
    finally:
        release.set()
        thread.join(2)
        assert not thread.is_alive()


def test_cancel_and_retry_during_held_save_cannot_start_stale_attempt(h, monkeypatch):
    gate = h.barrier()
    original = h.manager._state.save_task
    writes = []
    def save(*args, **kwargs):
        values = kwargs or dict(zip(
            ("task_id", "url", "normalized_url", "platform", "title", "options", "media", "status", "position"),
            args, strict=True,
        ))
        writes.append(values)
        if len(writes) == 1:
            gate.hold()
        return original(*args, **kwargs)
    monkeypatch.setattr(h.manager._state, "save_task", save)
    gate.release_after(0.35)  # Baseline may call the held I/O on the GUI itself.
    task_id = submit(h)
    assert not h.workers, "save returned no ACK but worker already exists"
    assert h.manager.cancel(task_id)
    assert h.manager.retry(task_id)
    gate.release.set()
    current = worker(h, task_id)
    assert len(h.workers) == 1
    assert current.task.retry_count == 1
    assert writes[-1]["status"] == "queued"
    assert h.manager.task(task_id).status == TaskStatus.RUNNING


def test_latest_save_ack_and_immutable_options_are_required_for_admission(h, monkeypatch):
    first = h.barrier()
    second = h.barrier()
    original = h.manager._state.save_task
    snapshots = []
    def save(*args, **kwargs):
        values = kwargs or dict(zip(
            ("task_id", "url", "normalized_url", "platform", "title", "options", "media", "status", "position"),
            args, strict=True,
        ))
        snapshots.append(json.loads(json.dumps(values)))
        (first if len(snapshots) == 1 else second).hold()
        return original(*args, **kwargs)
    monkeypatch.setattr(h.manager._state, "save_task", save)
    first.release_after(0.35)
    second.release_after(1.0)
    task_id = submit(h)
    assert not h.workers
    h.qtbot.waitUntil(first.entered.is_set, timeout=1000)
    assert h.manager.pause_task(task_id)
    assert h.manager.resume_task(task_id)
    task = h.manager.task(task_id)
    task.options.quality_label = "mutation after capture"
    first.release.set()
    h.qtbot.waitUntil(second.entered.is_set, timeout=1000)
    h.qtbot.wait(30)
    assert not h.workers, "old revision ACK admitted the newer uncaptured intention"
    second.release.set()
    worker(h, task_id)
    assert snapshots[-1]["options"]["quality_label"] != "mutation after capture"
    assert snapshots[-1]["status"] == "queued"


def test_failed_head_save_pauses_that_task_and_releases_the_next_durable_task(h, monkeypatch):
    h.manager.pause_all()
    head = submit(h, "head-save-failure")
    following = submit(h, "already-durable-next")
    if hasattr(h.manager, "_saved"):
        h.qtbot.waitUntil(lambda: {head, following} <= h.manager._saved, timeout=3000)
    gate = h.barrier()
    original = h.manager._state.save_task
    def save(*args, **kwargs):
        candidate = kwargs.get("task_id") if kwargs else args[0]
        if candidate == head:
            gate.hold()
            raise sqlite3.OperationalError("controlled head save refusal")
        return original(*args, **kwargs)
    monkeypatch.setattr(h.manager._state, "save_task", save)
    gate.release_after(0.35)
    assert h.manager.pause_task(head)
    h.manager.resume_all()
    assert not h.workers, "pending head ACK was bypassed before its failure was known"
    gate.release.set()
    h.qtbot.waitUntil(lambda: h.manager.task(head).status == TaskStatus.PAUSED, timeout=3000)
    worker(h, following)
    assert len(h.workers) == 1
    assert h.manager.task(following).status == TaskStatus.RUNNING


def test_reentrant_cancel_from_task_added_cannot_be_restarted_by_late_ack(h):
    h.manager.taskAdded.connect(h.manager.cancel)
    task_id = submit(h)
    h.qtbot.waitUntil(lambda: task_id not in pending(h), timeout=3000)
    h.qtbot.wait(30)
    assert h.manager.task(task_id).status == TaskStatus.CANCELLED
    assert not h.workers


@pytest.mark.parametrize("outcome", ["completed", "failed"])
def test_terminal_write_is_atomic_on_real_delete_failure_and_retry_is_fifo(h, outcome):
    task_id = submit(h)
    first = worker(h, task_id)
    h.db.execute(
        "CREATE TRIGGER reject_queue_delete BEFORE DELETE ON queue_state "
        "BEGIN SELECT RAISE(ABORT, 'controlled DELETE failure'); END"
    )
    warnings = []
    h.manager.warningRaised.connect(lambda *args: warnings.append(args))
    first.fail = outcome == "failed"
    first.release.set()
    h.qtbot.waitUntil(lambda: bool(warnings), timeout=3000)
    assert task_id in pending(h)
    assert not history(h), "history INSERT committed although its queue DELETE rolled back"
    assert h.manager.retry(task_id)
    h.qtbot.waitUntil(lambda: h.manager.task(task_id).status == TaskStatus.PAUSED, timeout=3000)
    assert len(h.workers) == 1, "retry passed an uncommitted old terminal"
    h.db.execute("DROP TRIGGER reject_queue_delete")
    assert h.manager.resume_task(task_id)
    current = worker(h, task_id, 1)
    assert len(history(h)) == 1
    assert history(h)[0]["status"] == outcome
    assert task_id in pending(h), "old terminal removed the new attempt's durable state"
    current.release.set()
    h.qtbot.waitUntil(lambda: len(history(h)) == 2, timeout=3000)
    assert [row["status"] for row in history(h)] == [outcome, "completed"]
    assert task_id not in pending(h)


def test_history_controller_refreshes_only_after_terminal_commit(h, monkeypatch):
    controller = h.sources.history_ui.HistoryController(h.settings)
    h.controllers.append(controller)
    controller.follow(h.manager)
    h.qtbot.waitUntil(lambda: controller._reads._active is None, timeout=3000)
    gate = h.barrier()
    original = h.sources.history.HistoryRepository.add
    def add(repository, *args, **kwargs):
        gate.hold()
        return original(repository, *args, **kwargs)
    monkeypatch.setattr(h.sources.history.HistoryRepository, "add", add)
    notices = []
    h.manager.taskFinished.connect(lambda *_: notices.append("finished"))
    task_id = submit(h)
    active = worker(h, task_id)
    gate.release_after(0.35)
    active.release.set()
    h.qtbot.waitUntil(lambda: bool(notices) and gate.entered.is_set(), timeout=1000)
    assert controller._total_count == 0
    assert controller._reads._active is None, "history was refreshed before terminal transaction ACK"
    gate.release.set()
    h.qtbot.waitUntil(lambda: controller._total_count == 1, timeout=3000)


def test_output_stat_is_off_gui_and_terminal_notice_does_not_wait_for_disk(h, monkeypatch):
    from mediadl.core.models import DownloadTask

    gate = h.barrier()
    original = DownloadTask._output_size
    callers = []
    def output_size(task):
        callers.append(threading.get_ident())
        gate.hold()
        return original(task)
    monkeypatch.setattr(DownloadTask, "_output_size", output_size)
    task_id = submit(h)
    active = worker(h, task_id)
    finished = []
    h.manager.taskFinished.connect(finished.append)
    gate.release_after(0.35)
    active.release.set()
    h.qtbot.waitUntil(gate.entered.is_set, timeout=1000)
    assert callers and all(ident != threading.get_ident() for ident in callers), "output stat ran on GUI"
    h.qtbot.waitUntil(lambda: finished == [task_id], timeout=1000)
    assert gate.release.is_set() is False, "terminal notice waited for real output stat"
    ticks = []
    timer = QTimer()
    timer.setInterval(5)
    timer.timeout.connect(lambda: ticks.append(True))
    timer.start()
    h.qtbot.waitUntil(lambda: len(ticks) >= 3, timeout=150)
    timer.stop()
    gate.release.set()
    h.qtbot.waitUntil(lambda: len(history(h)) == 1, timeout=3000)
    assert history(h)[0]["file_size"] == len(b"completed owned output")


def seed(h, count):
    tasks = [create_task(f"https://example.invalid/restored-{index}", h.settings) for index in range(count)]
    for index, task in enumerate(tasks):
        h.manager._state.save_task(**task_to_state(task, index))
    return tasks


def test_restore_is_async_reports_actual_count_and_preserves_reentrant_manual_resume(h, monkeypatch):
    tasks = seed(h, 40)
    gate = h.barrier()
    original = h.manager._state.load_pending
    def read(*args, **kwargs):
        gate.hold()
        return original(*args, **kwargs)
    monkeypatch.setattr(h.manager._state, "load_pending", read)
    ui = h.sources.queue_ui.QueueController(h.manager, h.settings)
    notices = []
    ui.queueNotice.connect(lambda message, kind: notices.append((message, kind)))
    seen = []
    def during_restore(task_id):
        seen.append(task_id)
        if len(seen) == 1:
            assert h.manager.resume_task(task_id)
    h.manager.taskAdded.connect(during_restore)
    gate.release_after(0.35)
    started = time.monotonic()
    ui.restorePending()
    assert time.monotonic() - started < 0.15, "restore SQL blocked the GUI"
    assert not notices, "restore request acceptance was shown as a restored count"
    gate.release.set()
    h.qtbot.waitUntil(lambda: bool(notices), timeout=3000)
    assert len(h.manager.tasks) == len(tasks)
    assert "40" in notices[-1][0]
    assert not h.manager.paused, "late restore auto-pause overrode a manual resume"
    worker(h, seen[0])
    assert all(task.status == TaskStatus.PAUSED for task in h.manager.tasks if task.id != seen[0])


def test_removed_restored_card_is_not_resurrected_and_cleanup_is_off_gui(h, monkeypatch):
    tasks = seed(h, 2)
    gate = h.barrier()
    original = cleanup_module.cleanup_task
    calls = []
    def cleanup(task_id, **kwargs):
        calls.append((task_id, threading.get_ident()))
        gate.hold()
        return original(task_id, **kwargs)
    monkeypatch.setattr(cleanup_module, "cleanup_task", cleanup)
    victim = tasks[0]
    folder = paths.task_temp_dir(victim.id)
    (folder / "owned.part").write_bytes(b"saved partial")
    def remove_first(task_id):
        if task_id == victim.id:
            assert h.manager.remove(task_id)
    h.manager.taskAdded.connect(remove_first)
    gate.release_after(0.35)
    started = time.monotonic()
    h.manager.restore_pending()
    assert time.monotonic() - started < 0.15
    h.qtbot.waitUntil(gate.entered.is_set, timeout=1000)
    assert h.manager.task(victim.id) is None
    assert calls[0][1] != threading.get_ident(), "task folder cleanup blocked GUI"
    gate.release.set()
    h.qtbot.waitUntil(lambda: not folder.exists(), timeout=3000)
    assert h.manager.task(victim.id) is None
    assert victim.id not in pending(h)


def test_late_restore_snapshot_does_not_resurrect_remove_or_override_new_manual_work(h, monkeypatch):
    tasks = seed(h, 2)
    h.manager.restore_pending()
    h.qtbot.waitUntil(lambda: len(h.manager.tasks) == 2, timeout=3000)
    if hasattr(h.manager, "_restoring"):
        h.qtbot.waitUntil(lambda: not h.manager._restoring, timeout=3000)
    gate = h.barrier()
    original = h.manager._state.load_pending
    def read(*args, **kwargs):
        rows = original(*args, **kwargs)
        gate.hold()
        return rows
    monkeypatch.setattr(h.manager._state, "load_pending", read)
    gate.release_after(0.35)
    started = time.monotonic()
    h.manager.restore_pending()
    assert time.monotonic() - started < 0.15
    h.qtbot.waitUntil(gate.entered.is_set, timeout=1000)
    assert h.manager.remove(tasks[0].id)
    added = submit(h, "manual-during-restore")
    assert h.manager.resume_task(tasks[1].id)
    gate.release.set()
    h.qtbot.waitUntil(lambda: not h.manager._restoring, timeout=3000)
    assert h.manager.task(tasks[0].id) is None
    assert h.manager.task(added) is not None
    worker(h, tasks[1].id)
    assert h.manager.task(tasks[1].id).status == TaskStatus.RUNNING


def test_restore_capacity_keeps_unshown_rows_and_their_real_partials(h):
    from mediadl.queue.persistence import MAX_QUEUE_LEASES

    tasks = seed(h, MAX_QUEUE_LEASES + 2)
    hidden = tasks[-2:]
    files = []
    for task in hidden:
        part = paths.task_temp_dir(task.id) / "kept.part"
        part.write_bytes(b"unshown durable partial")
        files.append(part)
    finished = []
    if hasattr(h.manager, "restoreFinished"):
        h.manager.restoreFinished.connect(finished.append)
    h.manager.restore_pending()
    if hasattr(h.manager, "_restoring"):
        h.qtbot.waitUntil(lambda: not h.manager._restoring, timeout=3000)
    assert len(h.manager.tasks) == MAX_QUEUE_LEASES, "restore exceeded the reserved live-state bound"
    assert finished == [MAX_QUEUE_LEASES]
    assert len(pending(h)) == MAX_QUEUE_LEASES + 2
    h.manager.shutdown()
    h.qtbot.waitUntil(lambda: h.manager.drained, timeout=3000)
    assert all(part.read_bytes() == b"unshown durable partial" for part in files)


def test_pending_state_and_ack_delivery_are_bounded_and_batch_backpressure_is_atomic(h):
    persistence = getattr(h.manager, "_persistence", None)
    assert persistence is not None, "queue has no owned asynchronous persistence"
    from mediadl.queue.persistence import MAX_QUEUE_LEASES
    h.manager.pause_all()
    task_id = submit(h)
    # Qt deliberately does not process ACKs during this burst.
    for index in range(2000):
        h.manager.task(task_id).options.quality_label = str(index)
        h.manager._persist(h.manager.task(task_id), 0)
    with persistence._condition:
        assert len(persistence._queue) <= 1
        assert len(persistence._results) <= 2
    reserved = persistence.reserve_many(MAX_QUEUE_LEASES - 1)
    assert reserved is not None
    before = list(h.manager.tasks)
    notices = []
    h.manager.warningRaised.connect(lambda *args: notices.append(args))
    assert h.manager.add_many(["https://example.invalid/no-room-1", "https://example.invalid/no-room-2"]) == (0, 0)
    assert h.manager.tasks == before
    assert notices
    for lease in reserved:
        persistence.release_unused(lease)
    assert h.manager.add_many(["https://example.invalid/no-room-1", "https://example.invalid/no-room-2"]) == (2, 0)


def test_shutdown_returns_before_held_worker_and_sql_exit_but_drained_waits_for_both(h, monkeypatch):
    task_id = submit(h)
    active = worker(h, task_id)
    gate = h.barrier()
    original = h.manager._state.save_task
    def save(*args, **kwargs):
        gate.hold()
        return original(*args, **kwargs)
    monkeypatch.setattr(h.manager._state, "save_task", save)
    # Baseline shutdown waits; bound its reverse-check failure without hanging.
    release_worker = threading.Thread(
        target=lambda: (time.sleep(0.35), active.release.set()),
        name="queue-test-worker-release", daemon=True,
    )
    gate.release_after(0.65)
    release_worker.start()
    try:
        started = time.monotonic()
        h.manager.shutdown()
        assert time.monotonic() - started < 0.15, "shutdown joined a physical owner on GUI"
        assert not h.manager.drained
        assert not h.manager.add("https://example.invalid/too-late")[0]
        assert not h.manager.retry(task_id)
        assert not h.manager.resume_task(task_id)
        h.qtbot.waitUntil(gate.entered.is_set, timeout=1000)
        assert not h.manager.drained
        active.release.set()
        h.qtbot.waitUntil(active.exited.is_set, timeout=1000)
        assert not h.manager.drained, "worker exit concealed a still-running persistence operation"
        gate.release.set()
        h.qtbot.waitUntil(lambda: h.manager.drained, timeout=3000)
        assert not h.manager._persistence._thread.is_alive()
    finally:
        active.release.set()
        release_worker.join(2)
        assert not release_worker.is_alive()
