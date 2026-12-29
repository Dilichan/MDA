"""SQLite failures keep truthful admission and recoverable terminal ordering."""

from __future__ import annotations

import sqlite3

import pytest

from mediadl.core.models import TaskStatus
from tests.unit.test_queue import accept, make_manager, outcome

pytestmark = pytest.mark.usefixtures("queue_owners")


def fail_one_terminal(monkeypatch, manager, task_id):
    original = manager._state.finish_task
    attempts = []
    def finish(candidate, row=None):
        attempts.append(candidate)
        if candidate == task_id and attempts.count(candidate) == 1:
            raise sqlite3.OperationalError("database is locked")
        return original(candidate, row)
    monkeypatch.setattr(manager._state, "finish_task", finish)
    return attempts


@pytest.mark.parametrize("result", ["completed", "failed", "cancelled"])
def test_delete_failure_still_emits_terminal_state_and_starts_next_task(settings, monkeypatch, database, qtbot, result):
    from mediadl.queue import manager as module
    monkeypatch.setattr(module, "MAX_CONCURRENT_DOWNLOADS", 1)
    manager, started = make_manager(settings, monkeypatch)
    first = accept(manager, qtbot, "https://youtu.be/sqlite-first")
    second = accept(manager, qtbot, "https://youtu.be/sqlite-second")
    assert started == [first.id]
    assert second.status == TaskStatus.QUEUED
    attempts = fail_one_terminal(monkeypatch, manager, first.id)
    events = []
    warnings = []
    reserve = manager._start_worker
    def start_next(task):
        events.append(("start", task.id))
        reserve(task)
    monkeypatch.setattr(manager, "_start_worker", start_next)
    manager.taskUpdated.connect(lambda task_id: events.append(("updated", task_id)))
    manager.taskFinished.connect(lambda task_id: events.append(("finished", task_id)))
    manager.taskFailed.connect(lambda task_id, _error: events.append(("failed", task_id)))
    manager.queueChanged.connect(lambda: events.append(("changed", first.id)))
    manager.warningRaised.connect(lambda *args: warnings.append(args))
    if result == "completed":
        outcome(manager, first.id, "finished", "", [])
    elif result == "failed":
        outcome(manager, first.id, "failed", {"code": "network_error", "message": "offline"})
    else:
        outcome(manager, first.id, "cancelled")
    assert first.status == TaskStatus(result)
    terminal = [("finished", first.id)] if result == "completed" else ([("failed", first.id)] if result == "failed" else [])
    assert events[:2+len(terminal)] == [("updated", first.id), *terminal, ("changed", first.id)]
    qtbot.waitUntil(lambda: bool(warnings), timeout=3000)
    qtbot.waitUntil(lambda: started == [first.id, second.id], timeout=3000)
    assert second.status == TaskStatus.RUNNING
    assert first.id not in manager._workers
    assert attempts.count(first.id) == 1
    assert first.id in manager._state.pending_ids()
    assert database.query_one("SELECT COUNT(*) FROM history")[0] == 0
    assert events == [("updated", first.id), *terminal, ("changed", first.id), ("start", second.id)]


def test_failed_save_warns_once_and_later_save_restores_restart_state(settings, monkeypatch, database, qtbot):
    manager, started = make_manager(settings, monkeypatch)
    original = manager._state.save_task
    attempts = []
    def save(*args, **kwargs):
        attempts.append(True)
        if len(attempts) <= 2:
            raise sqlite3.OperationalError("database or disk is full")
        return original(*args, **kwargs)
    monkeypatch.setattr(manager._state, "save_task", save)
    warnings = []
    manager.warningRaised.connect(lambda *args: warnings.append(args))
    task_id, error = manager.add("https://youtu.be/unsaved")
    assert task_id and not error
    qtbot.waitUntil(lambda: bool(warnings), timeout=3000)
    task = manager.task(task_id)
    assert started == [], "unpersisted task must not enter a worker"
    assert task.status == TaskStatus.PAUSED
    assert task_id not in manager._state.pending_ids()
    assert len(warnings) == 1 and warnings[0][0] == task_id
    assert "перезапуск" in warnings[0][1].lower()
    assert manager.resume_task(task_id)
    qtbot.waitUntil(lambda: len(attempts) == 2 and task.status == TaskStatus.PAUSED, timeout=3000)
    assert len(warnings) == 1
    assert manager.resume_task(task_id)
    qtbot.waitUntil(lambda: started == [task_id], timeout=3000)
    assert len(attempts) == 3 and task_id in manager._state.pending_ids()
    assert len(warnings) == 1


@pytest.mark.parametrize("retry_at", ["next_save", "shutdown"])
def test_stale_completed_row_is_removed_after_sqlite_recovers(settings, monkeypatch, database, qtbot, retry_at):
    manager, started = make_manager(settings, monkeypatch)
    task = accept(manager, qtbot, "https://youtu.be/finished-before-lock")
    attempts = fail_one_terminal(monkeypatch, manager, task.id)
    warnings = []
    manager.warningRaised.connect(lambda *args: warnings.append(args))
    outcome(manager, task.id, "finished", "", [])
    qtbot.waitUntil(lambda: bool(warnings), timeout=3000)
    assert task.status == TaskStatus.COMPLETED
    assert task.id in manager._state.pending_ids()
    if retry_at == "next_save":
        # Same-ID state may only commit after its retained old outcome.
        assert manager.retry(task.id)
        qtbot.waitUntil(lambda: len(started) == 2, timeout=3000)
        assert database.query_one("SELECT COUNT(*) FROM history")[0] == 1
        assert task.id in manager._state.pending_ids()
    else:
        manager.shutdown()
        qtbot.waitUntil(lambda: manager.drained, timeout=3000)
        assert task.id not in manager._state.pending_ids()
    assert attempts.count(task.id) >= 2


def test_failed_save_tracking_does_not_grow_after_tasks_are_cleared(settings, monkeypatch, database, qtbot):
    manager, started = make_manager(settings, monkeypatch)
    def full_disk(*_args, **_kwargs):
        raise sqlite3.OperationalError("database or disk is full")
    monkeypatch.setattr(manager._state, "save_task", full_disk)
    warnings = []
    manager.warningRaised.connect(lambda *args: warnings.append(args))
    ids = []
    for number in range(30):
        task_id, error = manager.add(f"https://youtu.be/full-disk-{number}")
        assert task_id and not error
        ids.append(task_id)
        qtbot.waitUntil(lambda task_id=task_id: manager.task(task_id).status == TaskStatus.PAUSED, timeout=3000)
        assert manager.cancel(task_id)
    assert started == []
    assert len(warnings) == len(ids)
    assert {task_id for task_id, _text in warnings} == set(ids)
    assert manager.clear_finished() == len(ids)
    assert manager.tasks == []
    qtbot.waitUntil(lambda: not manager._state.pending_ids(), timeout=3000)
    assert not manager._unsaved, "cleared tasks still hold unsaved warning state"
