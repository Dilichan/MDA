"""Exercise sleep and clean restart with one live room, player and queue."""

from __future__ import annotations

import os
import random
import sys
import threading
import time
from pathlib import Path
from typing import ClassVar

import pytest
from PySide6.QtCore import QCoreApplication, QRunnable, QTimer
from PySide6.QtGui import QGuiApplication

from mediadl.app.application import Application
from mediadl.app.bootstrap import BootstrapResult
from mediadl.config.settings import AppSettings, ServerEntry
from mediadl.core.models import TaskStatus
from mediadl.database.connection import Database, set_database
from mediadl.downloader.download_worker import WorkerSignals
from mediadl.queue import manager as manager_module
from mediadl.services import cleanup, components
from mediadl.watch.local_copy import LocalCopy
from mediadl.watch.room_client import RoomClient
from tests.unit.isolated_child import run_isolated_child
from tests.unit.test_interleaved_room_download_debug import (
    LocalWatchServer,
    SnapshotLedger,
    _wait_for,
    real_player_off_windows,
)

pytest.importorskip("aiohttp")

pytestmark = real_player_off_windows

SAMPLE = Path(__file__).resolve().parents[1] / "media" / "mda_room_sample.mp4"


class SleepWorker(QRunnable):
    """Controlled QThreadPool worker that preserves its real partial on sleep."""

    instances: ClassVar[list[SleepWorker]] = []

    def __init__(self, task, _settings, _cookies, _ffmpeg, _ffprobe) -> None:
        super().__init__()
        self.task = task
        self.signals = WorkerSignals()
        self.result: tuple[str, list[str]] | None = None
        self.release = threading.Event()
        self.mode = "suspend"
        self.saw_partial = False
        type(self).instances.append(self)

    def run(self) -> None:
        part = cleanup.prepare_task_dir(self.task.id) / "stream.part"
        self.saw_partial = part.exists()
        part.write_bytes(part.read_bytes() + b"piece" if part.exists() else b"piece")
        self.signals.started.emit(self.task.id)
        if not self.release.wait(8):
            self.signals.failed.emit(self.task.id, {"code": "timeout", "message": "test worker stuck"})
            return
        if self.mode == "finish":
            output = Path(self.task.options.output_directory) / f"{self.task.id}.mp4"
            output.parent.mkdir(parents=True, exist_ok=True)
            output.write_bytes(b"completed once")
            self.result = (str(output), [])
            cleanup.cleanup_task(self.task.id)
            self.signals.finished.emit(self.task.id, str(output), [])
        else:
            self.signals.suspended.emit(self.task.id)

    def suspend(self) -> None:
        self.mode = "suspend"
        self.release.set()

    def cancel(self) -> None:
        self.suspend()

    def complete(self) -> None:
        self.mode = "finish"
        self.release.set()


@pytest.mark.parametrize("seed", [7, 23])
def test_live_sleep_resume_then_clean_restart(
    seed, database, settings, tmp_path, monkeypatch, request,
) -> None:
    if os.environ.get("MDA_INTERLEAVED_SLEEP_CHILD") != "1":
        env = {**os.environ, "MDA_INTERLEAVED_SLEEP_CHILD": "1"}
        if sys.platform.startswith("linux") and env.get("DISPLAY"):
            env["QT_QPA_PLATFORM"] = "xcb"
        # The child's skip (no libmpv) is a skip here too, not a pass.
        run_isolated_child(__file__, request.node.name, tmp_path, timeout=75, env=env)
        return

    assert QCoreApplication.instance() is None
    qt = QGuiApplication([])
    if components.mpv_library_path() is None:
        pytest.skip("real libmpv is unavailable")
    assert SAMPLE.is_file()
    trace = [f"seed={seed}"]
    ledger = SnapshotLedger(trace)
    ledger.install(monkeypatch, save_delay=0)
    SleepWorker.instances.clear()
    server = LocalWatchServer(tmp_path / "server")
    server.start()
    room_url = f"ws://127.0.0.1:{server.port}/ws"
    settings.watch.servers = [
        ServerEntry(id="room", name="Local room", url=room_url),
        ServerEntry(id="debug", name="Local reports",
                    url=room_url.replace("ws://", "wss://", 1),
                    diagnostics_consent=True),
    ]
    settings.watch.current_server = "room"
    settings.watch.diagnostics_server = "debug"
    settings.advanced.log_level = "DEBUG"
    original_open = RoomClient.open

    def open_loopback(self, url, name, fingerprint=""):
        if name == "Диагностика":
            url = url.replace("wss://", "ws://", 1)
        return original_open(self, url, name, fingerprint)

    def fetch_sample(self, url, pin=None):
        del pin
        self.cancel()
        self.release()
        self._url = url
        QTimer.singleShot(0, lambda: self._on_ready(str(SAMPLE), SAMPLE.stem))

    monkeypatch.setattr(RoomClient, "open", open_loopback)
    monkeypatch.setattr(LocalCopy, "fetch", fetch_sample)
    monkeypatch.setattr(manager_module, "DownloadWorker", SleepWorker)
    first = Application(BootstrapResult(
        settings=settings, database=database, log_path=tmp_path / "mda.log",
        ffmpeg_path=None, ffprobe_path=None,
    ))
    second = None
    first_closed = False
    sent: list[str] = []

    def post(_url, _fingerprint, _token, payload, _stopped=None):
        sent.append(payload["id"])
        return payload["id"]

    try:
        first.build_controllers()
        watch = first._controllers["watch"]
        queue = first._services["queue_manager"]
        reporter = first._services["diagnostics"]
        reporter.sender.post = post

        def snapshot(phase: str) -> None:
            player = watch._player
            pid = player._process.pid if player and player._process else None
            tasks = [(task.id, task.status.value) for task in queue.tasks]
            ids = [payload["id"] for _, payload in
                   reporter.outbox.pending(reporter._destination)]
            trace.append(
                f"{phase} pid={pid} reserved={watch.roomReserved} "
                f"inRoom={watch.inRoom} tasks={tasks} debug={ids} sent={sent!r}"
            )

        _wait_for(qt, lambda: first._diagnostic_client.upload_token, trace)
        # Startup has a legitimate idle window before any room is playing.
        # Complete its actual save/POST/ACK explicitly, so disk/startup speed
        # cannot turn that permitted packet into a busy-phase failure.
        ledger.wait_saved(qt, trace)
        first._diagnostic_idle_timer.timeout.emit()
        _wait_for(qt, lambda: not reporter.outbox.pending(reporter._destination)
                  and not reporter._busy, trace, timeout=8)
        startup_sent = sent.copy()
        assert startup_sent and set(startup_sent) == ledger.saved_ids(), trace
        snapshot("startup idle delivered")
        assert watch.createRoom(), trace
        _wait_for(qt, lambda: watch.inRoom, trace)
        assert watch.setSource("https://example.org/mda_room_sample.mp4"), trace
        _wait_for(qt, lambda: watch._player is not None and
                  watch._player.ready_to_play and watch.duration > 210, trace, timeout=12)
        old_pid = watch._player._process.pid
        watch.togglePlayback()
        _wait_for(qt, lambda: watch._player.play_confirmed_at_mono_ms > 0, trace,
                  timeout=8)
        snapshot("playing")

        actions = random.Random(seed).sample(("download", "debug"), 2)
        for action in actions:
            if action == "download":
                task_id, error = queue.add(room_url + "/unfinished-video")
                assert task_id and not error, (error, trace)
                _wait_for(qt, lambda: queue.running_count == 1, trace)
            else:
                manual_id = ledger.order_manual(watch, trace)
                ledger.wait_saved(qt, trace)
                assert manual_id in [payload["id"] for _, payload in
                                     reporter.outbox.pending(reporter._destination)], trace
            snapshot(action)
        assert sent == startup_sent, trace
        old_worker = SleepWorker.instances[-1]
        first._on_system_suspend()
        snapshot("suspended immediately")
        assert queue.task(task_id).status == TaskStatus.PAUSED, trace
        _wait_for(qt, lambda: old_worker not in queue._workers.values(), trace)
        assert (cleanup.prepare_task_dir(task_id) / "stream.part").exists(), trace
        assert not reporter._send_allowed(), trace
        first._diagnostic_idle_timer.timeout.emit()
        assert sent == startup_sent, trace
        snapshot("suspended settled")

        first._on_system_resume()
        snapshot("resumed immediately")
        _wait_for(qt, lambda: watch.inRoom and watch._player is not None and
                  watch._player.ready_to_play and watch._player._process is not None
                  and watch._player._process.pid != old_pid, trace, timeout=15)
        _wait_for(qt, lambda: len(SleepWorker.instances) >= 2 and
                  queue.running_count == 1, trace)
        resumed_worker = SleepWorker.instances[-1]
        assert resumed_worker.task.id == task_id and resumed_worker.saw_partial, trace
        assert not reporter._send_allowed() and sent == startup_sent, trace
        snapshot("room and worker restored")

        finished: list[str] = []
        queue.taskFinished.connect(finished.append)
        resumed_worker.complete()
        _wait_for(qt, lambda: queue.task(task_id).status == TaskStatus.COMPLETED, trace)
        assert finished == [task_id], (finished, trace)
        assert not (cleanup.prepare_task_dir(task_id) / "stream.part").exists(), trace
        snapshot("first task completed once")

        pending_id, error = queue.add(room_url + "/still-unfinished")
        assert pending_id and not error, (error, trace)
        _wait_for(qt, lambda: queue.running_count == 1, trace)
        _wait_for(qt, lambda: (cleanup.prepare_task_dir(pending_id) /
                              "stream.part").exists(), trace)
        watch.sendDiagnosticNow()
        accepted_manual_id = watch._manual_diagnostic_id
        assert accepted_manual_id, trace
        queued_ids = [payload["id"] for _, payload in
                      reporter.outbox.pending(reporter._destination)]
        assert queued_ids and sent == startup_sent, trace
        snapshot("before clean quit")
        settings.advanced.log_level = "INFO"  # Stored DEBUG packets still require delivery.
        first._on_quit()
        first_closed = True
        _wait_for(qt, lambda: watch._player is None or
                  watch._player._process is None or
                  watch._player._process.poll() is not None, trace, timeout=8)
        assert (cleanup.prepare_task_dir(pending_id) / "stream.part").exists(), trace
        snapshot("after clean quit")
        # capture now reserves an ID; normal quit finishes accepted local
        # work. Read the persisted queue after that boundary, not before it.
        settled_ids = [payload["id"] for _, payload in
                       reporter.outbox.pending(reporter._destination)]
        assert accepted_manual_id in settled_ids, trace
        assert set(queued_ids) <= set(settled_ids), trace
        queued_ids = settled_ids

        reopened = Database(tmp_path / "test.db")
        reopened.open()
        set_database(reopened)
        persisted = AppSettings.load()
        assert persisted.advanced.log_level == "INFO", trace
        second = Application(BootstrapResult(
            settings=persisted, database=reopened, log_path=tmp_path / "mda2.log",
            ffmpeg_path=None, ffprobe_path=None,
        ))
        second.build_controllers()
        watch2 = second._controllers["watch"]
        queue2 = second._services["queue_manager"]
        reporter2 = second._services["diagnostics"]
        reporter2.sender.post = post
        restored_counts: list[int] = []
        queue2.restoreFinished.connect(restored_counts.append)
        second._controllers["queue"].restorePending()
        _wait_for(qt, lambda: bool(restored_counts), trace)
        assert restored_counts == [1], trace
        assert not watch2.inRoom and not watch2.roomReserved and watch2._player is None, trace
        assert queue2.task(pending_id).status == TaskStatus.PAUSED, trace
        assert (cleanup.prepare_task_dir(pending_id) / "stream.part").exists(), trace
        assert queue2.running_count == 0, trace
        restored_ids = [payload["id"] for _, payload in
                        reporter2.outbox.pending(reporter2._destination)]
        trace.append(
            f"restarted pid=None reserved={watch2.roomReserved} inRoom={watch2.inRoom} "
            f"tasks={[(task.id, task.status.value) for task in queue2.tasks]} "
            f"debug={restored_ids} sent={sent!r}"
        )
        assert restored_ids == queued_ids, trace
        _wait_for(qt, lambda: second._diagnostic_client.upload_token, trace)
        second._diagnostic_idle_timer.timeout.emit()
        _wait_for(qt, lambda: not reporter2.outbox.pending(reporter2._destination), trace)
        assert sorted(sent) == sorted(startup_sent + queued_ids), trace
        assert len(sent) == len(set(sent)), trace
    finally:
        (tmp_path / "interleaved_sleep_trace.txt").write_text(
            "\n".join(trace) + "\n", encoding="utf-8",
        )
        for worker in SleepWorker.instances:
            worker.release.set()
        if second is not None:
            second._on_quit()
        elif not first_closed:
            first._on_quit()
        for _ in range(20):
            qt.processEvents()
            time.sleep(0.01)
        server.stop()
