"""Bounded wake retry shares the real queue persistence and physical lease."""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from PySide6.QtCore import QTimer

from mediadl.core.models import TaskStatus
from tests.unit.test_queue import accept, make_manager, outcome

pytestmark = pytest.mark.usefixtures("queue_owners")


def sleeping_download(settings, monkeypatch, tmp_path, qtbot, database):
    from mediadl.queue import manager as module
    scheduled = []
    class ScheduledTimer(QTimer):
        @staticmethod
        def singleShot(delay, callback):
            scheduled.append((delay, callback))
    monkeypatch.setattr(module, "QTimer", ScheduledTimer)
    manager, started = make_manager(settings, monkeypatch)
    task = accept(manager, qtbot, "https://youtu.be/wake-network")
    old = manager._workers[task.id]
    started.clear()
    partial = tmp_path / "wake-network.part"
    partial.write_bytes(b"downloaded before sleep")
    failed = []
    manager.taskFailed.connect(lambda task_id, _error: failed.append(task_id))
    manager.system_suspend()
    outcome(manager, task.id, "suspended")
    manager.system_resume()
    qtbot.waitUntil(lambda: len(started) == 1, timeout=3000)
    assert old.suspends == 1 and started == [task.id]
    return SimpleNamespace(manager=manager, task=task, started=started, scheduled=scheduled,
                           failed=failed, partial=partial, db=database, qtbot=qtbot)


def fail(h, code):
    outcome(h.manager, h.task.id, "failed", {"code": code, "message": "offline"})


@pytest.mark.parametrize("code", ["network_error", "timeout"])
def test_wifi_returns_after_sleep_and_partial_download_retries(settings, monkeypatch, tmp_path, qtbot, database, code):
    h = sleeping_download(settings, monkeypatch, tmp_path, qtbot, database)
    fail(h, code)
    assert h.task.status == TaskStatus.QUEUED
    assert h.started == [h.task.id]
    assert h.failed == []
    assert h.db.query_one("SELECT COUNT(*) FROM history")[0] == 0
    qtbot.waitUntil(lambda: h.task.id in h.manager._saved, timeout=3000)
    row = h.manager._state.load_pending()[0]
    assert row["status"] == TaskStatus.QUEUED.value
    assert h.partial.read_bytes() == b"downloaded before sleep"
    assert len(h.scheduled) == 1 and 0 < h.scheduled[0][0] <= 32_000
    h.scheduled.pop(0)[1]()
    qtbot.waitUntil(lambda: len(h.started) == 2, timeout=3000)
    assert h.started == [h.task.id, h.task.id]
    assert h.task.status == TaskStatus.RUNNING
    assert h.partial.read_bytes() == b"downloaded before sleep"


@pytest.mark.parametrize("code", ["server_certificate", "no_space"])
def test_non_network_failure_after_sleep_is_final(settings, monkeypatch, tmp_path, qtbot, database, code):
    h = sleeping_download(settings, monkeypatch, tmp_path, qtbot, database)
    fail(h, code)
    assert h.task.status == TaskStatus.FAILED and h.task.error_code == code
    assert h.scheduled == [] and h.started == [h.task.id] and h.failed == [h.task.id]
    qtbot.waitUntil(lambda: h.db.query_one("SELECT COUNT(*) FROM history")[0] == 1, timeout=3000)


def test_sleep_network_retry_is_bounded_and_manual_cancel_wins(settings, monkeypatch, tmp_path, qtbot, database):
    h = sleeping_download(settings, monkeypatch, tmp_path, qtbot, database)
    for attempt in range(5):
        fail(h, "network_error")
        assert h.task.status == TaskStatus.QUEUED and h.failed == []
        assert len(h.scheduled) == 1
        delay, callback = h.scheduled.pop(0)
        assert 0 < delay <= 32_000
        callback()
        qtbot.waitUntil(lambda attempt=attempt: len(h.started) == attempt + 2, timeout=3000)
    fail(h, "network_error")
    assert h.task.status == TaskStatus.FAILED and h.failed == [h.task.id]
    qtbot.waitUntil(lambda: h.db.query_one("SELECT COUNT(*) FROM history")[0] == 1, timeout=3000)
    assert h.scheduled == []
    other = sleeping_download(settings, monkeypatch, tmp_path, qtbot, database)
    fail(other, "timeout")
    assert len(other.scheduled) == 1
    callback = other.scheduled.pop(0)[1]
    assert other.manager.cancel(other.task.id)
    assert other.task.status == TaskStatus.CANCELLED
    callback()
    qtbot.wait(20)
    assert other.started == [other.task.id]


def test_ordinary_network_failure_does_not_gain_wake_retry(settings, monkeypatch, qtbot, database):
    from mediadl.queue import manager as module
    scheduled = []
    class ScheduledTimer(QTimer):
        @staticmethod
        def singleShot(delay, _callback):
            scheduled.append(delay)
    monkeypatch.setattr(module, "QTimer", ScheduledTimer)
    manager, _ = make_manager(settings, monkeypatch)
    task = accept(manager, qtbot, "https://youtu.be/ordinary-offline")
    outcome(manager, task.id, "failed", {"code": "network_error", "message": "offline"})
    assert task.status == TaskStatus.FAILED and scheduled == []
