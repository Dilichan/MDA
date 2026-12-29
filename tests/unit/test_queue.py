"""Тесты очереди и дедупликации (раздел 43 ТЗ)."""

from __future__ import annotations

import pytest

from mediadl.core.models import DownloadMode, DownloadOptions, TaskStage, TaskStatus
from mediadl.queue.deduplication import Deduplicator, build_options_key
from mediadl.queue.task import build_options, create_task, task_to_view

pytestmark = pytest.mark.usefixtures("queue_owners")


class TestDeduplicator:
    def test_no_duplicate_initially(self, settings):
        dedup = Deduplicator()
        assert dedup.find_duplicate("https://youtu.be/a", DownloadOptions()) is None

    def test_same_url_same_options_is_duplicate(self, settings):
        dedup = Deduplicator()
        task = create_task("https://youtu.be/abc", settings)
        dedup.register(task)

        match = dedup.find_duplicate("https://youtu.be/abc", task.options)
        assert match is not None
        assert match.same_options
        assert match.task_id == task.id
        assert "уже находится в очереди" in match.message

    def test_equivalent_urls_detected(self, settings):
        """youtu.be и youtube.com/watch — одна и та же ссылка."""
        dedup = Deduplicator()
        task = create_task("https://youtu.be/abc", settings)
        dedup.register(task)

        match = dedup.find_duplicate("https://www.youtube.com/watch?v=abc", task.options)
        assert match is not None

    def test_same_url_other_format_not_blocked(self, settings):
        dedup = Deduplicator()
        task = create_task("https://youtu.be/abc", settings)
        dedup.register(task)

        other = build_options(settings, {"mode": "audio_only"})
        match = dedup.find_duplicate("https://youtu.be/abc", other)
        assert match is not None
        assert not match.same_options
        assert "другими параметрами" in match.message

    def test_unregister_frees_url(self, settings):
        dedup = Deduplicator()
        task = create_task("https://youtu.be/abc", settings)
        dedup.register(task)
        dedup.unregister(task.id)

        assert dedup.find_duplicate("https://youtu.be/abc", task.options) is None
        assert dedup.active_urls == 0

    def test_unregister_touches_only_the_tasks_url_bucket(self, settings):
        """Обратный индекс не должен терять соседние адреса и варианты."""
        dedup = Deduplicator()
        first = create_task("https://youtu.be/first", settings)
        second = create_task("https://youtu.be/second", settings)
        same_url = create_task("https://youtu.be/first", settings)
        same_url.options = build_options(settings, {"mode": "audio_only"})
        for task in (first, second, same_url):
            dedup.register(task)

        dedup.unregister(first.id)

        assert dedup.find_duplicate(first.url, same_url.options) is not None
        assert dedup.find_duplicate(second.url, second.options) is not None
        assert dedup.active_urls == 2

    def test_rapid_repeat_detected(self, settings):
        """Защита от повторного нажатия кнопки."""
        dedup = Deduplicator()
        assert not dedup.is_rapid_repeat("https://youtu.be/abc")
        dedup.note_submit("https://youtu.be/abc")
        assert dedup.is_rapid_repeat("https://youtu.be/abc")

    def test_rapid_repeat_per_url(self, settings):
        dedup = Deduplicator()
        dedup.note_submit("https://youtu.be/a")
        assert not dedup.is_rapid_repeat("https://youtu.be/b")

    def test_clear(self, settings):
        dedup = Deduplicator()
        dedup.register(create_task("https://youtu.be/abc", settings))
        dedup.clear()
        assert dedup.active_urls == 0


class TestOptionsKey:
    def test_different_modes_differ(self):
        video = DownloadOptions(mode=DownloadMode.VIDEO_AUDIO)
        audio = DownloadOptions(mode=DownloadMode.AUDIO_ONLY)
        assert build_options_key(video) != build_options_key(audio)

    def test_different_containers_differ(self):
        mp4 = DownloadOptions(container="mp4")
        mkv = DownloadOptions(container="mkv")
        assert build_options_key(mp4) != build_options_key(mkv)

    def test_same_options_match(self):
        assert build_options_key(DownloadOptions()) == build_options_key(DownloadOptions())

    def test_audio_bitrate_only_matters_for_audio(self):
        a = DownloadOptions(mode=DownloadMode.VIDEO_AUDIO, audio_bitrate="320")
        b = DownloadOptions(mode=DownloadMode.VIDEO_AUDIO, audio_bitrate="128")
        assert build_options_key(a) == build_options_key(b)

    def test_different_subtitle_choices_are_different_downloads(self):
        russian = DownloadOptions(
            subtitles_enabled=True,
            subtitle_languages=["ru"],
            subtitle_write_manual=True,
        )
        automatic_english = DownloadOptions(
            subtitles_enabled=True,
            subtitle_languages=["en"],
            subtitle_write_manual=False,
            subtitle_write_automatic=True,
        )

        assert build_options_key(russian) != build_options_key(automatic_english)

    def test_subtitle_delivery_method_is_part_of_the_result(self):
        sidecar = DownloadOptions(subtitles_enabled=True, subtitle_languages=["ru"])
        embedded = DownloadOptions(
            subtitles_enabled=True,
            subtitle_languages=["ru"],
            subtitle_embed=True,
        )

        assert build_options_key(sidecar) != build_options_key(embedded)


class TestTaskCreation:
    def test_task_fields(self, settings):
        task = create_task("https://www.youtube.com/shorts/abc?si=1", settings)
        assert task.platform == "YouTube"
        assert task.normalized_url == "https://youtube.com/watch?v=abc"
        assert task.status == TaskStatus.QUEUED
        assert task.stage == TaskStage.WAITING
        assert len(task.id) == 12

    def test_overrides_applied(self, settings):
        task = create_task(
            "https://youtu.be/abc",
            settings,
            overrides={"mode": "audio_only", "audio_format": "flac", "allow_transcode": True},
        )
        assert task.options.mode == DownloadMode.AUDIO_ONLY
        assert task.options.audio_format == "flac"
        assert task.options.allow_transcode is True

    def test_overrides_type_coercion(self, settings):
        task = create_task(
            "https://youtu.be/abc",
            settings,
            overrides={"target_height": "720", "embed_metadata": "true", "target_width": "1280"},
        )
        assert task.options.target_height == 720
        assert task.options.embed_metadata is True
        assert task.options.target_width == 1280

    def test_invalid_mode_ignored(self, settings):
        task = create_task("https://youtu.be/abc", settings, overrides={"mode": "чепуха"})
        assert task.options.mode == DownloadMode.VIDEO_AUDIO

    def test_settings_defaults_used(self, settings):
        settings.video.container = "mkv"
        task = create_task("https://youtu.be/abc", settings)
        assert task.options.container == "mkv"

    def test_unique_ids(self, settings):
        ids = {create_task("https://youtu.be/abc", settings).id for _ in range(20)}
        assert len(ids) == 20


class TestTaskView:
    def test_view_has_ui_fields(self, settings):
        task = create_task("https://youtu.be/abc", settings)
        view = task_to_view(task)

        assert view["id"] == task.id
        assert view["statusLabel"] == "В очереди"
        assert view["stageLabel"] == "Ожидание"
        assert view["speedText"] == ""  # неизвестное — пусто, а не прочерк
        assert view["canRetry"] is False
        assert view["isFinished"] is False

    def test_finished_task_view(self, settings):
        task = create_task("https://youtu.be/abc", settings)
        task.status = TaskStatus.COMPLETED
        task.stage = TaskStage.DONE
        task.progress = 100.0
        task.output_path = "C:\\видео.mp4"

        view = task_to_view(task)
        assert view["isFinished"] is True
        assert view["hasFile"] is True
        assert view["statusLabel"] == "Завершено"

    def test_failed_task_can_retry(self, settings):
        task = create_task("https://youtu.be/abc", settings)
        task.status = TaskStatus.FAILED
        task.error = "Видео удалено"

        view = task_to_view(task)
        assert view["canRetry"] is True
        assert view["error"] == "Видео удалено"

    def test_progress_formatting(self, settings):
        task = create_task("https://youtu.be/abc", settings)
        task.status = TaskStatus.RUNNING
        task.speed = 8_808_038
        task.eta = 134
        task.downloaded_bytes = 5_000_000
        task.total_bytes = 15_000_000

        view = task_to_view(task)
        assert view["speedText"] == "8,4 МБ/с"
        assert view["etaText"] == "2 минуты 14 секунд"
        assert "из" in view["sizeText"]


class TestStatusLabels:
    @pytest.mark.parametrize(
        ("status", "label"),
        [
            (TaskStatus.QUEUED, "В очереди"),
            (TaskStatus.RUNNING, "Выполняется"),
            (TaskStatus.COMPLETED, "Завершено"),
            (TaskStatus.FAILED, "Ошибка"),
            (TaskStatus.CANCELLED, "Отменено"),
        ],
    )
    def test_status_labels(self, status, label):
        assert status.label == label

    def test_final_statuses(self):
        assert TaskStatus.COMPLETED.is_final
        assert TaskStatus.FAILED.is_final
        assert TaskStatus.CANCELLED.is_final
        assert not TaskStatus.RUNNING.is_final
        assert not TaskStatus.QUEUED.is_final

    @pytest.mark.parametrize(
        ("stage", "label"),
        [
            (TaskStage.FETCHING_INFO, "Получение информации"),
            (TaskStage.DOWNLOADING_VIDEO, "Скачивание видео"),
            (TaskStage.MERGING, "Объединение"),
            (TaskStage.CONVERTING, "Преобразование"),
            (TaskStage.SAVING, "Сохранение"),
        ],
    )
    def test_stage_labels(self, stage, label):
        assert stage.label == label


def test_quality_key_rides_with_the_task(settings):
    """Ключевое требование: ключ с «Главной» доезжает до воркера как есть."""
    from mediadl.queue.task import create_task

    task = create_task("https://youtu.be/abc", settings, overrides={"quality_key": "scale:854x480"})

    assert task.options.quality_key == "scale:854x480"


class Reservation:
    def __init__(self, task):
        self.task = task
        self.suspends = 0
        self.cancels = 0
        self.result = None

    def suspend(self):
        self.suspends += 1

    def cancel(self):
        self.cancels += 1


def make_manager(settings, monkeypatch):
    from mediadl.queue.manager import QueueManager
    manager = QueueManager(settings, object(), object())
    started = []
    def reserve(task):
        started.append(task.id)
        manager._workers[task.id] = Reservation(task)
    monkeypatch.setattr(manager, "_start_worker", reserve)
    return manager, started


def accept(manager, qtbot, url):
    task_id, error = manager.add(url)
    assert task_id and not error
    qtbot.waitUntil(lambda: task_id in manager._saved, timeout=3000)
    return manager.task(task_id)


def outcome(manager, task_id, event, *args):
    from mediadl.queue.manager import _WorkerEvents
    active = manager._workers[task_id]
    receiver = _WorkerEvents(manager, active)
    getattr(receiver, event)(task_id, *args)


def test_retry_is_persisted_before_the_worker_can_start(settings, monkeypatch, qtbot):
    """Retry only reaches the physical worker after its real SQLite ACK."""
    manager, started = make_manager(settings, monkeypatch)
    task = accept(manager, qtbot, "https://youtu.be/retry")
    outcome(manager, task.id, "failed", {"code": "network_error", "message": "offline"})
    qtbot.waitUntil(lambda: task.id not in manager._state.pending_ids(), timeout=3000)
    observed = []
    def start(item):
        row = next(row for row in manager._state.load_pending() if row["task_id"] == item.id)
        observed.append(row["status"])
        manager._workers[item.id] = Reservation(item)
    monkeypatch.setattr(manager, "_start_worker", start)
    assert manager.retry(task.id)
    qtbot.waitUntil(lambda: bool(observed), timeout=3000)
    assert observed == [TaskStatus.QUEUED.value]
    assert started == [task.id]


def test_system_sleep_preserves_running_task_and_partial_then_resumes(settings, monkeypatch, tmp_path, qtbot):
    manager, started = make_manager(settings, monkeypatch)
    task = accept(manager, qtbot, "https://youtu.be/sleeping")
    old = manager._workers[task.id]
    partial = tmp_path / "download.part"
    partial.write_bytes(b"already received")
    manager.system_suspend()
    assert old.suspends == 1
    assert task.status not in {TaskStatus.RUNNING, TaskStatus.CANCELLED}
    assert task.id in manager.busy_task_ids
    assert partial.read_bytes() == b"already received"
    manager._on_started(task.id)
    assert task.status not in {TaskStatus.RUNNING, TaskStatus.CANCELLED}
    assert started == [task.id]
    outcome(manager, task.id, "suspended")
    manager.system_resume()
    qtbot.waitUntil(lambda: len(started) == 2, timeout=3000)
    assert started == [task.id, task.id]
    assert partial.read_bytes() == b"already received"


def test_cancel_during_sleep_does_not_restart_suspended_worker(settings, monkeypatch, qtbot):
    manager, started = make_manager(settings, monkeypatch)
    task = accept(manager, qtbot, "https://youtu.be/cancel-asleep")
    old = manager._workers[task.id]
    manager.system_suspend()
    assert manager.cancel(task.id)
    assert old.suspends == 1 and old.cancels == 1
    outcome(manager, task.id, "suspended")
    manager.system_resume()
    qtbot.wait(20)
    assert task.status == TaskStatus.CANCELLED
    assert started == [task.id]


def test_resume_waits_for_old_worker_to_free_its_slot(settings, monkeypatch, qtbot):
    from mediadl.queue import manager as module
    monkeypatch.setattr(module, "MAX_CONCURRENT_DOWNLOADS", 1)
    manager, started = make_manager(settings, monkeypatch)
    running = accept(manager, qtbot, "https://youtu.be/old-worker")
    waiting = accept(manager, qtbot, "https://youtu.be/waiting")
    manager.system_suspend()
    manager.system_resume()
    assert started == [running.id]
    assert waiting.status == TaskStatus.QUEUED
    outcome(manager, running.id, "suspended")
    qtbot.waitUntil(lambda: len(started) == 2, timeout=3000)
    assert started == [running.id, running.id]


def test_removing_a_running_task_starts_the_next_one(settings, monkeypatch, qtbot):
    from mediadl.queue import manager as module
    monkeypatch.setattr(module, "MAX_CONCURRENT_DOWNLOADS", 1)
    manager, started = make_manager(settings, monkeypatch)
    running = accept(manager, qtbot, "https://youtu.be/running")
    waiting = accept(manager, qtbot, "https://youtu.be/next")
    assert manager.remove(running.id)
    assert started == [running.id], "removed but live writer still owns its physical slot"
    outcome(manager, running.id, "cancelled")
    qtbot.waitUntil(lambda: len(started) == 2, timeout=3000)
    assert started == [running.id, waiting.id]


class TestQuickRepeatOfALink:
    def test_removed_link_added_again_at_once_is_queued(self, settings, monkeypatch, qtbot):
        manager, _ = make_manager(settings, monkeypatch)
        manager.pause_all()
        first = accept(manager, qtbot, "https://youtu.be/again")
        assert manager.remove(first.id)
        second, error = manager.add("https://youtu.be/again")
        assert second and second != first.id, f"removed link was swallowed ({error!r})"

    def test_double_click_adds_one_task_without_a_dialog(self, settings, monkeypatch):
        manager, _ = make_manager(settings, monkeypatch)
        dialogs = []
        manager.duplicateFound.connect(lambda *args: dialogs.append(args))
        first, _ = manager.add("https://youtu.be/twice")
        second, error = manager.add("https://youtu.be/twice")
        assert first and not second and not error
        assert dialogs == []
        assert len(manager.tasks) == 1


class TestContinuingOneTaskOnAPausedQueue:
    def test_restored_task_continued_by_hand_starts(self, settings, monkeypatch, qtbot):
        manager, started = make_manager(settings, monkeypatch)
        manager.pause_all()
        chosen = accept(manager, qtbot, "https://youtu.be/chosen")
        other = accept(manager, qtbot, "https://youtu.be/other")
        manager.pause_task(chosen.id)
        manager.pause_task(other.id)
        assert manager.resume_task(chosen.id)
        qtbot.waitUntil(lambda: bool(started), timeout=3000)
        assert started == [chosen.id]
        assert other.status == TaskStatus.PAUSED

    def test_general_pause_still_holds_the_rest(self, settings, monkeypatch, qtbot):
        manager, started = make_manager(settings, monkeypatch)
        manager.pause_all()
        accept(manager, qtbot, "https://youtu.be/waiting")
        manager._pump()
        assert started == []


class TestFailedTaskFolder:
    @staticmethod
    def failed(settings, monkeypatch, qtbot):
        from mediadl.utils import paths
        manager, _ = make_manager(settings, monkeypatch)
        task = accept(manager, qtbot, "https://youtu.be/failed")
        folder = paths.task_temp_dir(task.id)
        (folder / "media.mp4.part").write_bytes(b"x" * 100)
        outcome(manager, task.id, "failed", {"code": "network_error", "message": "offline"})
        return manager, task, folder

    def test_removing_a_failed_task_takes_its_folder(self, settings, monkeypatch, qtbot):
        manager, task, folder = self.failed(settings, monkeypatch, qtbot)
        assert manager.remove(task.id)
        qtbot.waitUntil(lambda: not folder.exists(), timeout=3000)
        assert not folder.exists(), "failed task's partial remained on disk"

    def test_clearing_finished_takes_failed_folders(self, settings, monkeypatch, qtbot):
        manager, _, folder = self.failed(settings, monkeypatch, qtbot)
        assert manager.clear_finished() == 1
        qtbot.waitUntil(lambda: not folder.exists(), timeout=3000)
        assert not folder.exists(), "cleared task's partial remained on disk"


class TestQuitAfterTheFileIsSaved:
    @staticmethod
    def setup(settings, monkeypatch, qtbot, tmp_path):
        from PySide6.QtCore import QTimer

        from mediadl.queue.manager import _WorkerEvents
        manager, _ = make_manager(settings, monkeypatch)
        task = accept(manager, qtbot, "https://youtu.be/saved")
        active = manager._workers[task.id]
        output = tmp_path / "saved.mp4"
        output.write_bytes(b"completed output")
        active.result = (str(output), [])
        receiver = _WorkerEvents(manager, active)
        # Real Qt delivery happens after shutdown request, while its owner drains.
        QTimer.singleShot(0, lambda: receiver.finished(task.id, *active.result))
        return manager, task, active

    def test_saved_file_is_not_queued_again_after_restart(self, settings, monkeypatch, qtbot, tmp_path, database):
        manager, task, _active = self.setup(settings, monkeypatch, qtbot, tmp_path)
        manager.shutdown()
        qtbot.waitUntil(lambda: manager.drained, timeout=3000)
        assert task.status == TaskStatus.COMPLETED
        assert task.id not in manager._state.pending_ids()
        assert database.query_one("SELECT COUNT(*) FROM history")[0] == 1

    def test_a_late_finished_signal_does_not_double_the_history(self, settings, monkeypatch, qtbot, tmp_path, database):
        manager, task, _active = self.setup(settings, monkeypatch, qtbot, tmp_path)
        manager.shutdown()
        qtbot.waitUntil(lambda: manager.drained, timeout=3000)
        manager._on_finished(task.id, str(tmp_path / "saved.mp4"), [])
        assert database.query_one("SELECT COUNT(*) FROM history")[0] == 1


class TestAWaitingTaskCanBeRemoved:
    def test_only_a_running_task_cannot_be_removed_from_its_card(self, settings):
        task = create_task("https://youtu.be/view", settings)
        removable = {}
        for status in TaskStatus:
            task.status = status
            removable[status] = task_to_view(task)["canRemove"]
        assert removable[TaskStatus.PAUSED] and removable[TaskStatus.QUEUED]
        assert not removable[TaskStatus.RUNNING]

    def test_removing_a_restored_paused_task_takes_its_folder(self, settings, monkeypatch, qtbot):
        from mediadl.utils import paths
        manager, _ = make_manager(settings, monkeypatch)
        manager.pause_all()
        task = accept(manager, qtbot, "https://youtu.be/unwanted")
        manager.pause_task(task.id)
        folder = paths.task_temp_dir(task.id)
        (folder / "media.mp4.part").write_bytes(b"x" * 100)
        assert manager.remove(task.id)
        qtbot.waitUntil(lambda: not folder.exists(), timeout=3000)
        assert task.id not in manager._tasks
        assert not folder.exists(), "removed task's partial remained on disk"
