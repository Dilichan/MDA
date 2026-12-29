"""A failed queue save must remain the visible notice after adding downloads."""

from __future__ import annotations

import sqlite3

import pytest

from mediadl.queue.manager import QueueManager
from mediadl.ui.controllers.queue_controller import QueueController

pytestmark = pytest.mark.usefixtures("queue_owners")


@pytest.mark.parametrize("entry", ["addUrl", "addFromAnalysis", "addMany", "addManyMixed"])
def test_unsaved_download_warning_is_the_last_notice(
    settings, database, monkeypatch, qtbot, entry
):
    manager = QueueManager(settings, object(), object())
    monkeypatch.setattr(manager, "_start_worker", lambda _task: None)

    def full_disk(*_args, **_kwargs):
        raise sqlite3.OperationalError("database or disk is full")

    monkeypatch.setattr(manager._state, "save_task", full_disk)
    controller = QueueController(manager, settings)
    notices = []
    controller.queueNotice.connect(lambda message, kind: notices.append((message, kind)))

    if entry == "addUrl":
        result = controller.addUrl("https://youtu.be/sqlite-add-url")
        assert result
        expected_tasks = 1
    elif entry == "addFromAnalysis":
        result = controller.addFromAnalysis({"url": "https://youtu.be/sqlite-analysis"})
        assert result
        expected_tasks = 1
    elif entry == "addMany":
        result = controller.addMany(
            ["https://youtu.be/sqlite-batch-one", "https://youtu.be/sqlite-batch-two"]
        )
        assert result == 2
        expected_tasks = 2
    else:
        result = controller.addMany(
            ["https://youtu.be/sqlite-batch-one", "https://youtu.be/sqlite-batch-one"]
        )
        assert result == 1
        expected_tasks = 1

    qtbot.waitUntil(lambda: len([1 for _message, kind in notices if kind == "warning"]) == expected_tasks, timeout=3000)
    assert len(manager.tasks) == expected_tasks
    assert len(notices) >= expected_tasks
    assert any("перезапуск" in message.lower() for message, kind in notices if kind == "warning")
    first_warning = next(index for index, (_message, kind) in enumerate(notices) if kind == "warning")
    assert all(kind == "warning" for _message, kind in notices[first_warning:]), notices
    assert notices[-1][1] == "warning", "a later success notice hides the failed-save warning"


@pytest.mark.parametrize("entry", ["addUrl", "addFromAnalysis", "addMany"])
def test_successful_save_still_gets_an_add_notice(settings, database, monkeypatch, qtbot, entry):
    manager = QueueManager(settings, object(), object())
    monkeypatch.setattr(manager, "_start_worker", lambda _task: None)
    controller = QueueController(manager, settings)
    notices = []
    controller.queueNotice.connect(lambda message, kind: notices.append((message, kind)))

    if entry == "addUrl":
        assert controller.addUrl("https://youtu.be/saved-url")
    elif entry == "addFromAnalysis":
        assert controller.addFromAnalysis({"url": "https://youtu.be/saved-analysis"})
    else:
        assert controller.addMany(["https://youtu.be/saved-one", "https://youtu.be/saved-two"]) == 2

    assert notices[-1][1] == "success"
    assert all(kind != "warning" for _message, kind in notices)
