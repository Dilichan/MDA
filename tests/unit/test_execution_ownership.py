"""Independent live Qt scenarios for logical tasks and physical execution ownership.

The real workers, pool, files and queued connections share one isolated profile.
Network/media engines alone are controlled. Every held operation has a bounded
wait and a teardown release, including failed baseline assertions.
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from PySide6.QtCore import QObject, Qt, QThread, QTimer, Signal, Slot

from mediadl.core.conversion import ConversionStatus, ConversionTask
from mediadl.core.models import MediaInfo, TaskStage, TaskStatus
from mediadl.downloader.exceptions import DownloadError, ErrorCode
from mediadl.media.converter import ConvertResult
from mediadl.media.ffprobe_service import ProbeResult, StreamInfo


@pytest.fixture
def sources(request, tmp_path, monkeypatch):
    from mediadl.downloader import download_worker
    from mediadl.media import conversion_worker
    from mediadl.queue import manager
    from mediadl.ui.controllers import converter_controller

    revision = request.config.getoption("--execution-baseline-revision")
    if not revision:
        return SimpleNamespace(
            download=download_worker, conversion=conversion_worker,
            manager=manager, controller=converter_controller,
        )
    root = Path(__file__).resolve().parents[2]
    exported = root / "tests" / ".pytest_cache" / "execution-baselines" / revision

    def load(relative, name):
        archived = exported / relative
        if archived.is_file():
            content = archived.read_bytes()
            manifest = json.loads((exported / "manifest.json").read_text(encoding="utf-8"))
            assert hashlib.sha256(content).hexdigest() == manifest[relative]
        else:
            content = subprocess.run(
                ["git", "-c", f"safe.directory={root}", "show",
                 f"{revision}:src/mediadl/{relative}"], cwd=root,
                check=True, capture_output=True,
            ).stdout
        path = tmp_path / "baseline" / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
        spec = importlib.util.spec_from_file_location(name, path)
        assert spec and spec.loader
        module = importlib.util.module_from_spec(spec)
        monkeypatch.setitem(sys.modules, name, module)
        spec.loader.exec_module(module)
        return module

    download = load("downloader/download_worker.py", "execution_baseline_download")
    conversion = load("media/conversion_worker.py", "execution_baseline_conversion")
    queue = load("queue/manager.py", "execution_baseline_queue")
    controller = load("ui/controllers/converter_controller.py", "execution_baseline_controller")
    queue.DownloadWorker = download.DownloadWorker
    controller.ConversionWorker = conversion.ConversionWorker
    controller.ProbeWorker = conversion.ProbeWorker
    return SimpleNamespace(
        download=download, conversion=conversion, manager=queue, controller=controller,
    )


class _Delivery(QObject):
    finished = Signal()

    def __init__(self):
        super().__init__()
        self.delivered = False
        self.finished.connect(self.mark, Qt.ConnectionType.QueuedConnection)

    @Slot()
    def mark(self):
        self.delivered = True


def emit_from_foreign_thread(qtbot, action):
    """An ordered queue marker proves that queued Qt callbacks were dispatched."""
    delivery = _Delivery()
    failures = []

    def work():
        try:
            action()
        except BaseException as error:
            failures.append(error)
        finally:
            delivery.finished.emit()

    worker = threading.Thread(target=work, name="execution-test-events", daemon=True)
    worker.start()
    try:
        qtbot.waitUntil(lambda: delivery.delivered, timeout=3000)
    finally:
        worker.join(3)
    assert not worker.is_alive()
    assert not failures, failures


@pytest.fixture
def queue_harness(sources, settings, database, monkeypatch, qtbot):
    workers = []
    failures = []

    class HeldDownload(sources.download.DownloadWorker):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            self.entered = threading.Event()
            self.started_delivery = _Delivery()
            self.finish = threading.Event()
            self.exited = threading.Event()
            self.network_failure = False
            self.hold_failure = False
            self.failure_entered = threading.Event()
            self.failure_release = threading.Event()
            workers.append(self)

        def run(self):
            try:
                super().run()
            except BaseException as error:
                failures.append(error)
            finally:
                self.exited.set()

        def _ensure_info(self):
            return MediaInfo(title="current source")

        def _fail(self, error):
            if self.hold_failure:
                self.failure_entered.set()
                assert self.failure_release.wait(8), "held failure was not released"
            super()._fail(error)

        def _build_selection(self, _info):
            return object()

        def _ensure_output_dir(self):
            pass

        def _settle_conflict(self, *_args):
            pass

        def _verify_free_space(self, _selection):
            pass

        def _run_video(self, *_args):
            # This is an actual file in the real worker's task directory.
            assert self._temp_dir is not None
            with (self._temp_dir / "held.part").open("ab") as partial:
                partial.write(b"owned bytes")
                partial.flush()
                self.entered.set()
                # Posted by the same worker after its real started signal.
                # Observing this marker proves that signal reached the GUI.
                self.started_delivery.finished.emit()
                assert self.finish.wait(8), "owned download barrier was not released"
                self._check_cancel()
                if self.network_failure:
                    raise DownloadError(ErrorCode.NETWORK_ERROR, "controlled network refusal")
            output = Path(self.task.options.output_directory) / f"{self.task.id}.mp4"
            output.parent.mkdir(parents=True, exist_ok=True)
            output.write_bytes(b"completed video")
            return output, []

    monkeypatch.setattr(sources.manager, "DownloadWorker", HeldDownload)
    manager = sources.manager.QueueManager(
        settings, None, SimpleNamespace(ffmpeg_path=None, ffprobe_path=None),
    )
    yield SimpleNamespace(manager=manager, workers=workers, failures=failures)
    # Cleanup is installed before the first submission and also runs on RED.
    manager.pause_all()
    for worker in list(workers):
        worker.cancel()
        worker.finish.set()
        worker.failure_release.set()
    manager.shutdown()
    assert manager._pool.waitForDone(4000), "owned test pool survived teardown"
    if hasattr(manager, "drained"):
        qtbot.waitUntil(lambda: manager.drained, timeout=4000)
    else:
        qtbot.wait(10)
    assert all(worker.exited.is_set() for worker in workers)
    assert not failures, failures


def submit(harness, qtbot, suffix="a"):
    task_id, error = harness.manager.add(f"https://example.invalid/{suffix}")
    assert task_id and not error
    qtbot.waitUntil(
        lambda: any(worker.task.id == task_id and worker.entered.is_set()
                    for worker in harness.workers), timeout=3000,
    )
    return task_id, next(worker for worker in harness.workers if worker.task.id == task_id)


@pytest.mark.parametrize("resume", ["task", "all"])
def test_sleep_manual_resume_cannot_start_same_id_until_its_old_writer_exits(
    resume, queue_harness, qtbot,
):
    harness = queue_harness
    manager = harness.manager
    task_id, old = submit(harness, qtbot)
    manager.system_suspend()
    if resume == "task":
        manager.resume_task(task_id)
    else:
        manager.pause_all()
        manager.resume_all()
    manager.system_resume()
    # There is a second free slot, but never a second owner of this task.
    assert len(harness.workers) == 1, "manual resume admitted a second writer for the same task"
    assert not old.exited.is_set()
    old.finish.set()
    qtbot.waitUntil(lambda: len(harness.workers) == 2, timeout=3000)
    qtbot.waitUntil(lambda: harness.workers[1].entered.is_set(), timeout=3000)
    assert old.exited.is_set()
    assert harness.workers[1].task.id == task_id


def test_remove_hides_card_but_keeps_physical_slot_and_quit_drains_it(queue_harness, qtbot):
    harness = queue_harness
    manager = harness.manager
    first, old = submit(harness, qtbot, "first")
    second, other = submit(harness, qtbot, "second")
    assert manager.remove(first)
    assert manager.task(first) is None, "removing a task should hide its card immediately"
    third, error = manager.add("https://example.invalid/third")
    assert third and not error
    assert len(harness.workers) == 2, "retiring writer lost its physical slot"
    assert manager.task(third).status == TaskStatus.QUEUED
    manager.remove(second)
    manager.cancel(third)
    release_thread = threading.Thread(
        target=lambda: (time.sleep(0.2), old.finish.set(), other.finish.set()),
        name="execution-test-release", daemon=True,
    )
    release_thread.start()
    try:
        manager.shutdown()
        if hasattr(manager, "drained"):
            qtbot.waitUntil(lambda: manager.drained, timeout=3000)
        assert old.exited.is_set() and other.exited.is_set(), "quit forgot removed live writers"
    finally:
        old.finish.set()
        other.finish.set()
        release_thread.join(3)


def retry_after_failure(harness, qtbot):
    manager = harness.manager
    task_id, old = submit(harness, qtbot)
    old.network_failure = True
    old.finish.set()
    qtbot.waitUntil(lambda: manager.task(task_id).status == TaskStatus.FAILED, timeout=3000)
    assert manager.retry(task_id)
    qtbot.waitUntil(lambda: len(harness.workers) == 2, timeout=3000)
    current = harness.workers[1]
    qtbot.waitUntil(lambda: current.entered.is_set(), timeout=3000)
    qtbot.waitUntil(lambda: current.started_delivery.delivered, timeout=3000)
    assert not current.exited.is_set()
    return task_id, old, current


def test_quit_drains_workers_even_after_every_active_card_was_removed(queue_harness, qtbot):
    harness = queue_harness
    first, old = submit(harness, qtbot, "first")
    second, other = submit(harness, qtbot, "second")
    harness.manager.remove(first)
    harness.manager.remove(second)
    assert harness.manager.tasks == []
    release = threading.Thread(
        target=lambda: (time.sleep(0.2), old.finish.set(), other.finish.set()),
        name="execution-test-removed-release", daemon=True,
    )
    release.start()
    try:
        harness.manager.shutdown()
        if hasattr(harness.manager, "drained"):
            qtbot.waitUntil(lambda: harness.manager.drained, timeout=3000)
        assert old.exited.is_set() and other.exited.is_set(), "shutdown lost the removed writers"
    finally:
        old.finish.set()
        other.finish.set()
        release.join(3)


def test_current_attempt_progress_info_and_terminal_are_not_discarded(queue_harness, qtbot):
    harness = queue_harness
    manager = harness.manager
    task_id, worker = submit(harness, qtbot)
    delivery_threads = []
    manager.taskUpdated.connect(
        lambda *_args: delivery_threads.append(QThread.currentThread()),
        Qt.ConnectionType.DirectConnection,
    )

    def report():
        worker.signals.progress.emit(task_id, {"percent": 25, "downloadedBytes": 125})
        worker.signals.stageChanged.emit(task_id, TaskStage.CONVERTING.value)
        worker.signals.infoReady.emit(task_id, MediaInfo(title="live source"))

    emit_from_foreign_thread(qtbot, report)
    task = manager.task(task_id)
    assert task.progress == 25 and task.downloaded_bytes == 125
    assert task.stage == TaskStage.CONVERTING
    assert task.title == "live source"
    worker.finish.set()
    qtbot.waitUntil(lambda: manager.task(task_id).status == TaskStatus.COMPLETED, timeout=3000)
    assert Path(manager.task(task_id).output_path).read_bytes() == b"completed video"
    from mediadl.database.history_repository import HistoryRepository
    qtbot.waitUntil(lambda: HistoryRepository().count() == 1, timeout=3000)
    assert HistoryRepository().count() == 1
    assert delivery_threads and all(thread == manager.thread() for thread in delivery_threads)


@pytest.mark.parametrize("event", [
    "started", "progress", "stageChanged", "infoReady", "finished", "failed",
    "cancelled", "suspended", "warning", "conflict", "conflictSettled",
])
def test_previous_attempt_events_cannot_mutate_or_complete_current_attempt(
    event, queue_harness, qtbot,
):
    harness = queue_harness
    manager = harness.manager
    task_id, old, current = retry_after_failure(harness, qtbot)
    task = manager.task(task_id)
    before = task.model_dump(mode="json")
    notices = []
    manager.taskUpdated.connect(lambda *args: notices.append(("updated", args)))
    manager.warningRaised.connect(lambda *args: notices.append(("warning", args)))
    manager.conflictRaised.connect(lambda *args: notices.append(("conflict", args)))
    manager.conflictSettled.connect(lambda *args: notices.append(("settled", args)))
    manager.taskFinished.connect(lambda *args: notices.append(("finished", args)))
    manager.taskFailed.connect(lambda *args: notices.append(("failed", args)))
    arguments = {
        "started": (task_id,),
        "progress": (task_id, {"percent": 92, "downloadedBytes": 900, "speed": 123}),
        "stageChanged": (task_id, TaskStage.CONVERTING.value),
        "infoReady": (task_id, MediaInfo(title="obsolete source")),
        "finished": (task_id, str(Path(task.options.output_directory) / "obsolete.mp4"), []),
        "failed": (task_id, {"code": "unknown", "message": "obsolete failure"}),
        "cancelled": (task_id,), "suspended": (task_id,),
        "warning": (task_id, "obsolete warning"),
        "conflict": (task_id, "obsolete.mp4"), "conflictSettled": (task_id,),
    }
    emit_from_foreign_thread(qtbot, lambda: getattr(old.signals, event).emit(*arguments[event]))
    assert manager.task(task_id).model_dump(mode="json") == before, (
        "an obsolete execution changed the current task", event,
    )
    assert notices == [], ("an obsolete execution reached UI/history", event, notices)
    assert not current.exited.is_set()


def test_worker_input_mutation_does_not_bypass_the_manager_owner(queue_harness, qtbot):
    harness = queue_harness
    task_id, old, _current = retry_after_failure(harness, qtbot)
    before = harness.manager.task(task_id).model_dump(mode="json")

    def mutate_owned_input():
        old.task.stage = TaskStage.CONVERTING
        old.task.media_info = MediaInfo(title="late worker input mutation")
        old.task.options.quality_label = "obsolete nested options"

    emit_from_foreign_thread(qtbot, mutate_owned_input)
    assert harness.manager.task(task_id).model_dump(mode="json") == before, (
        "worker still owns the mutable UI model across execution attempts"
    )


@pytest.mark.parametrize("outcome", ["cancelled", "failed"])
def test_removed_attempt_does_not_leave_its_partial_even_when_cancel_keeps_parts(
    outcome, queue_harness, settings, qtbot,
):
    settings.download.keep_partial_on_cancel = True
    harness = queue_harness
    task_id, worker = submit(harness, qtbot)
    folder = worker._temp_dir
    assert folder.is_dir() and (folder / "held.part").is_file()
    if outcome == "failed":
        worker.network_failure = True
        worker.hold_failure = True
        worker.finish.set()
        qtbot.waitUntil(worker.failure_entered.is_set, timeout=3000)
    assert harness.manager.remove(task_id)
    assert folder.is_dir(), "remove deleted a directory still owned by its execution"
    worker.finish.set()
    worker.failure_release.set()
    qtbot.waitUntil(worker.exited.is_set, timeout=3000)
    emit_from_foreign_thread(qtbot, lambda: None)
    assert not folder.exists(), ("removed task left unowned partial files", outcome, folder)


def test_previous_wake_retry_timer_cannot_release_a_new_wake_backoff(
    queue_harness, sources, qtbot, monkeypatch,
):
    harness = queue_harness
    manager = harness.manager
    timers = []
    native_single_shot = QTimer.singleShot

    def capture_wake(delay, *args):
        if delay in (2000, 4000, 8000, 16000, 32000) and callable(args[-1]):
            timers.append(args[-1])
        else:
            native_single_shot(delay, *args)

    monkeypatch.setattr(sources.manager.QTimer, "singleShot", capture_wake)
    task_id, old = submit(harness, qtbot)

    def sleep_and_fail(worker):
        manager.system_suspend()
        worker.finish.set()
        qtbot.waitUntil(worker.exited.is_set, timeout=3000)
        qtbot.waitUntil(lambda: manager.task(task_id).status == TaskStatus.QUEUED, timeout=3000)
        count = len(harness.workers)
        manager.system_resume()
        qtbot.waitUntil(lambda: len(harness.workers) == count + 1, timeout=3000)
        resumed = harness.workers[-1]
        qtbot.waitUntil(resumed.entered.is_set, timeout=3000)
        resumed.network_failure = True
        resumed.finish.set()
        qtbot.waitUntil(lambda: len(timers) == (1 if count == 1 else 2), timeout=3000)

    sleep_and_fail(old)
    assert manager.cancel(task_id)
    assert manager.retry(task_id)
    qtbot.waitUntil(lambda: len(harness.workers) == 3, timeout=3000)
    qtbot.waitUntil(harness.workers[-1].entered.is_set, timeout=3000)
    sleep_and_fail(harness.workers[-1])
    count = len(harness.workers)
    delivered = []
    native_single_shot(0, lambda: (timers[0](), delivered.append(True)))
    qtbot.waitUntil(lambda: bool(delivered), timeout=3000)
    assert len(harness.workers) == count, "old retry timer released the new backoff"
    assert manager.task(task_id).status == TaskStatus.QUEUED
    native_single_shot(0, timers[1])
    qtbot.waitUntil(lambda: len(harness.workers) == count + 1, timeout=3000)


@pytest.fixture
def conversion_harness(sources, settings, tmp_path, monkeypatch, qtbot):
    workers = []
    calls = []
    releases = []
    modes = ["success"]
    failures = []

    class TrackedConversion(sources.conversion.ConversionWorker):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            self.run_entered = threading.Event()
            self.exited = threading.Event()
            workers.append(self)

        def run(self):
            self.run_entered.set()
            try:
                super().run()
            except BaseException as error:
                failures.append(error)
            finally:
                self.exited.set()

    def extract(_engine, _source, partial, **_kwargs):
        release = threading.Event()
        releases.append(release)
        calls.append(Path(partial))
        partial.write_bytes(f"attempt {len(calls)}".encode())
        if len(calls) == 1 and modes[0] != "success":
            if modes[0] == "cancelled":
                return ConvertResult(False, cancelled=True)
            raise DownloadError(ErrorCode.TRANSCODE_FAILED, "controlled conversion refusal")
        assert release.wait(8), "owned converter barrier was not released"
        return ConvertResult(True, partial)

    monkeypatch.setattr(sources.controller, "ConversionWorker", TrackedConversion)
    monkeypatch.setattr(sources.conversion.Converter, "extract_audio", extract)
    controller = sources.controller.ConverterController(
        settings, SimpleNamespace(ffmpeg_path=Path(sys.executable), ffprobe_path=None),
    )
    source = tmp_path / "source.mp4"
    source.write_bytes(b"input owned by test")
    controller._task = ConversionTask(
        source_path=str(source), has_audio=True, status=ConversionStatus.READY,
    )
    yield SimpleNamespace(
        controller=controller, workers=workers, calls=calls, releases=releases, modes=modes,
    )
    for worker in workers:
        worker.cancel()
    for release in releases:
        release.set()
    controller.shutdown()
    assert controller._pool.waitForDone(4000)
    assert controller._probe_jobs._pool.waitForDone(4000)
    qtbot.wait(10)
    assert all(not worker.run_entered.is_set() or worker.exited.is_set() for worker in workers)
    assert not failures, failures


@pytest.mark.parametrize("outcome", ["cancelled", "failed"])
def test_conversion_terminal_and_retry_wait_for_the_previous_partial_release(
    outcome, conversion_harness, qtbot, monkeypatch,
):
    harness = conversion_harness
    controller = harness.controller
    harness.modes[0] = outcome
    unlink_entered = threading.Event()
    unlink_release = threading.Event()
    original_unlink = Path.unlink
    held = []

    def held_unlink(path, *args, **kwargs):
        if harness.calls and path == harness.calls[0] and not held:
            held.append(True)
            unlink_entered.set()
            assert unlink_release.wait(5), "test did not release the old partial"
        return original_unlink(path, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", held_unlink)
    try:
        controller.start()
        qtbot.waitUntil(unlink_entered.is_set, timeout=3000)
        # Let queued terminal delivery run while the old unlink stays held.
        emit_from_foreign_thread(qtbot, lambda: None)
        assert not controller.canConvert, "terminal made Retry available before resource release"
        controller.start()
        assert len(harness.workers) == 1, "retry raced the previous writer's cleanup"
    finally:
        unlink_release.set()
    qtbot.waitUntil(lambda: controller.canConvert, timeout=3000)
    controller.start()
    qtbot.waitUntil(lambda: len(harness.calls) == 2, timeout=3000)
    harness.releases[1].set()
    qtbot.waitUntil(lambda: controller.completed, timeout=3000)
    assert Path(controller._task.output_path).read_bytes() == b"attempt 2"


@pytest.mark.parametrize("event", ["progress", "finished", "failed", "cancelled"])
def test_old_conversion_events_cannot_replace_a_retried_conversion(event, conversion_harness, qtbot):
    harness = conversion_harness
    controller = harness.controller
    harness.modes[0] = "cancelled"
    controller.start()
    qtbot.waitUntil(lambda: controller.canConvert, timeout=3000)
    old = harness.workers[0]
    controller.start()
    qtbot.waitUntil(lambda: len(harness.calls) == 2, timeout=3000)
    before = controller._task.model_dump(mode="json")
    notices = []
    controller.notice.connect(lambda *args: notices.append(args))
    controller.errorOccurred.connect(lambda *args: notices.append(args))
    task_id = controller._task.id
    arguments = {
        "progress": (task_id, 0.99, "obsolete stage"),
        "finished": (task_id, "obsolete.mp3", "obsolete warning"),
        "failed": (task_id, {"code": "unknown", "message": "obsolete conversion failure"}),
        "cancelled": (task_id,),
    }
    emit_from_foreign_thread(qtbot, lambda: getattr(old.signals, event).emit(*arguments[event]))
    assert controller._task.model_dump(mode="json") == before, event
    assert notices == [], notices
    harness.releases[1].set()
    qtbot.waitUntil(lambda: controller.completed, timeout=3000)
    assert Path(controller._task.output_path).read_bytes() == b"attempt 2"


def test_converter_shutdown_invalidates_late_callbacks_and_new_work(conversion_harness, qtbot):
    harness = conversion_harness
    controller = harness.controller
    controller.start()
    qtbot.waitUntil(lambda: bool(harness.calls), timeout=3000)
    notices = []
    controller.notice.connect(lambda *args: notices.append(args))
    release = threading.Thread(
        target=lambda: (time.sleep(0.15), harness.releases[0].set()),
        name="execution-test-converter-release", daemon=True,
    )
    release.start()
    try:
        controller.shutdown()
    finally:
        harness.releases[0].set()
        release.join(3)
    before = controller._task.model_dump(mode="json")
    emit_from_foreign_thread(qtbot, lambda: harness.workers[0].signals.cancelled.emit(controller._task.id))
    assert controller._task.model_dump(mode="json") == before, "callback changed a shut-down converter"
    assert notices == [], "late shutdown result reached the UI"
    controller.start()
    assert len(harness.workers) == 1, "shut-down owner accepted another conversion"


def test_current_converter_progress_and_completion_belong_to_gui_owner(conversion_harness, qtbot):
    harness = conversion_harness
    controller = harness.controller
    controller.start()
    qtbot.waitUntil(lambda: bool(harness.calls), timeout=3000)
    delivery_threads = []
    controller.taskChanged.connect(
        lambda: delivery_threads.append(QThread.currentThread()),
        Qt.ConnectionType.DirectConnection,
    )
    worker = harness.workers[0]
    emit_from_foreign_thread(
        qtbot, lambda: worker.signals.progress.emit(controller._task.id, 0.4, "live stage"),
    )
    assert controller.progress == 0.4 and controller.stage == "live stage"
    harness.releases[0].set()
    qtbot.waitUntil(lambda: controller.completed, timeout=3000)
    assert Path(controller._task.output_path).read_bytes() == b"attempt 1"
    assert delivery_threads and all(thread == controller.thread() for thread in delivery_threads)


@pytest.mark.parametrize("action", ["cancel", "shutdown"])
def test_synchronous_conversion_subscriber_can_stop_before_engine_start(
    action, conversion_harness, qtbot,
):
    harness = conversion_harness
    controller = harness.controller
    called = []

    def stop_when_announced():
        if controller.converting and not called:
            called.append(True)
            getattr(controller, action)()

    controller.taskChanged.connect(stop_when_announced)
    try:
        controller.start()
        drained = controller._pool.waitForDone(1000)
        assert called, "the synchronous UI subscriber was not reached"
        assert drained, "the stop request was lost before worker reservation"
        assert harness.calls == [], "native conversion started after synchronous stop"
    finally:
        for worker in harness.workers:
            worker.cancel()
        for release in harness.releases:
            release.set()


def test_reentrant_file_selection_never_analyzes_old_source_under_new_task_id(
    conversion_harness, sources, qtbot, tmp_path, monkeypatch,
):
    controller = conversion_harness.controller
    controller._boot.ffprobe_path = Path(sys.executable)
    first = tmp_path / "first.mp4"
    second = tmp_path / "second.mp4"
    first.write_bytes(b"first source")
    second.write_bytes(b"second source")
    admitted = []
    observed = []
    release_second = threading.Event()
    native_probe = sources.controller.ProbeWorker

    class RecordedProbe(native_probe):
        def __init__(self, task_id, source, *args, **kwargs):
            admitted.append((task_id, Path(source)))
            super().__init__(task_id, source, *args, **kwargs)

    class ControlledProbe:
        def __init__(self, _path):
            pass

        def probe(self, source, *, stop):
            source = Path(source)
            if source == second:
                assert release_second.wait(5), "second probe was not released"
            observed.append((source, stop.is_set()))
            return ProbeResult(
                path=source, duration=22 if source == second else 11,
                streams=[StreamInfo(kind="audio", codec="aac")],
            )

    monkeypatch.setattr(sources.controller, "ProbeWorker", RecordedProbe)
    monkeypatch.setattr(sources.conversion, "FFprobeService", ControlledProbe)
    replaced = []

    def select_new_source():
        if controller.sourcePath == str(first) and not replaced:
            replaced.append(True)
            assert controller.selectFile(str(second))

    controller.taskChanged.connect(select_new_source)
    try:
        controller.selectFile(str(first))
        chosen_id = controller._task.id
        assert replaced and controller.sourcePath == str(second)
        release_second.set()
        qtbot.waitUntil(lambda: not controller.analyzing, timeout=3000)
        assert controller._task.duration == 22 and controller._task.has_audio, (
            "metadata for the first file was attached to the second selection", admitted, observed,
        )
        assert (chosen_id, first) not in admitted, "outer selection reused the nested selection ID"
        assert (second, True) not in observed, "outer selection cancelled the newer probe"
    finally:
        release_second.set()


def test_cancel_wins_over_a_failure_already_selected_by_a_woken_worker(queue_harness, qtbot):
    harness = queue_harness
    manager = harness.manager
    task_id, first = submit(harness, qtbot)
    manager.system_suspend()
    first.finish.set()
    qtbot.waitUntil(lambda: manager.task(task_id).status == TaskStatus.QUEUED, timeout=3000)
    manager.system_resume()
    qtbot.waitUntil(lambda: len(harness.workers) == 2, timeout=3000)
    current = harness.workers[1]
    qtbot.waitUntil(current.entered.is_set, timeout=3000)
    current.network_failure = True
    current.hold_failure = True
    current.finish.set()
    qtbot.waitUntil(current.failure_entered.is_set, timeout=3000)
    failures = []
    manager.taskFailed.connect(lambda *args: failures.append(args))
    assert manager.cancel(task_id)
    current.failure_release.set()
    qtbot.waitUntil(current.exited.is_set, timeout=3000)
    emit_from_foreign_thread(qtbot, lambda: None)
    assert manager.task(task_id).status == TaskStatus.CANCELLED, "network failure overrode explicit cancel"
    assert failures == [], "cancelled attempt emitted an obsolete network error"
    assert len(harness.workers) == 2


def test_cancelled_manual_choice_is_not_retained_after_its_card_is_cleared(queue_harness, qtbot):
    harness = queue_harness
    manager = harness.manager
    submit(harness, qtbot, "first")
    submit(harness, qtbot, "second")
    manager.pause_all()
    chosen, error = manager.add("https://example.invalid/chosen")
    assert chosen and not error and manager.pause_task(chosen)
    assert manager.resume_task(chosen)
    assert chosen in manager._chosen, "the manual choice was never reserved"
    assert manager.cancel(chosen)
    manager.clear_finished()
    assert manager.task(chosen) is None
    assert chosen not in manager._chosen, "cleared tasks accumulated as manual execution choices"
    assert len(harness.workers) == 2
