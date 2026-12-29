"""Interleave a live room, a stalled download and queued DEBUG reports."""

from __future__ import annotations

import asyncio
import os
import random
import sys
import threading
import time
from pathlib import Path
from typing import ClassVar, cast

import pytest
from PySide6.QtCore import QCoreApplication, QRunnable
from PySide6.QtGui import QGuiApplication

from mediadl.app.application import Application
from mediadl.app.bootstrap import BootstrapResult
from mediadl.config.settings import ServerEntry
from mediadl.core.models import TaskStatus
from mediadl.downloader.download_worker import WorkerSignals
from mediadl.queue import manager as manager_module
from mediadl.services import components
from mediadl.services.diagnostics import DiagnosticOutbox, DiagnosticReporter
from mediadl.watch.room_client import RoomClient
from tests.unit.isolated_child import run_isolated_child

pytest.importorskip("aiohttp")

# On Windows the real player is a separate `--player-host` process with mpv's
# own native window. mpv creates it visible and minimised (a taskbar button)
# before the application can hide it, and the offscreen Qt platform does not
# touch it: an ordinary test run showed the person one window per seed. The
# interleaving with real libmpv runs in Linux Docker under Xvfb
# (`scripts/test_linux.ps1`); the hidden Windows player is the live check
# `checks.player_hidden`.
real_player_off_windows = pytest.mark.skipif(
    sys.platform == "win32",
    reason="the real player opens a native mpv window on Windows; "
    "this scenario runs real libmpv in Linux Docker under Xvfb (scripts/test_linux.ps1)",
)

# A slow disk or a descheduled snapshot thread: every outbox write starts
# this much later than ordered. Far longer than one Qt step of the scenario.
SLOW_SAVE_SECONDS = 0.3
# Upper bound for the save confirmation of all ordered snapshots; the wait
# ends on the event, the bound only turns a lost event into a failure.
SAVE_EVENT_TIMEOUT = 8.0


class SnapshotLedger:
    """Reserved DEBUG snapshot ids and their confirmed save results.

    ``snapshot_if_due`` (and ``capture``) return an id reserved before the
    write. Only the save callback, which the application forwards as
    ``WatchController.diagnosticReportSaved``, confirms publication in the
    outbox after fsync. The application's callback is wrapped, not replaced.
    """

    def __init__(self, trace: list[str]) -> None:
        self._lock = threading.Lock()
        self._trace = trace
        self.reserved: list[tuple[str, bool]] = []
        self.results: dict[str, bool] = {}
        self.repeated: list[str] = []
        self.save_callbacks = 0

    def install(self, monkeypatch: pytest.MonkeyPatch, save_delay: float) -> None:
        ledger = self
        snapshot_if_due = DiagnosticReporter.snapshot_if_due
        capture = DiagnosticReporter.capture
        set_save_callback = DiagnosticReporter.set_save_callback

        def reserve_snapshot(reporter, now=None, *, force=False, manual=False):
            return ledger._reserve(
                snapshot_if_due(reporter, now, force=force, manual=manual), manual,
            )

        def reserve_capture(reporter, error, traceback=""):
            return ledger._reserve(capture(reporter, error, traceback), False)

        def observe_save_callback(reporter, callback):
            def observed(report_id, saved):
                ledger._settle(report_id, saved)
                callback(report_id, saved)

            with ledger._lock:
                ledger.save_callbacks += 1
            set_save_callback(reporter, observed)

        monkeypatch.setattr(DiagnosticReporter, "snapshot_if_due", reserve_snapshot)
        monkeypatch.setattr(DiagnosticReporter, "capture", reserve_capture)
        monkeypatch.setattr(DiagnosticReporter, "set_save_callback", observe_save_callback)
        if save_delay:
            enqueue = DiagnosticOutbox.enqueue

            def slow_enqueue(outbox, *args, **kwargs):
                # The real write follows unchanged: cancellation, fsync,
                # atomic publication and trimming keep their contract.
                time.sleep(save_delay)
                return enqueue(outbox, *args, **kwargs)

            monkeypatch.setattr(DiagnosticOutbox, "enqueue", slow_enqueue)

    def _reserve(self, report_id: str, manual: bool) -> str:
        if report_id:
            with self._lock:
                self.reserved.append((report_id, manual))
            self._trace.append(f"reserved {report_id[:8]} manual={manual}")
        return report_id

    def _settle(self, report_id: str, saved: bool) -> None:
        with self._lock:
            if report_id in self.results:
                self.repeated.append(report_id)
            self.results[report_id] = bool(saved)
        self._trace.append(f"save result {report_id[:8]} saved={bool(saved)}")

    def settled(self) -> bool:
        with self._lock:
            return all(report_id in self.results for report_id, _ in self.reserved)

    def saved_ids(self) -> set[str]:
        with self._lock:
            return {report_id for report_id, saved in self.results.items() if saved}

    def order_manual(self, watch, trace: list[str]) -> str:
        """Press «send now» and return the id the application reserved for it."""
        with self._lock:
            before = len(self.reserved)
        watch.sendDiagnosticNow()
        with self._lock:
            manual = [report_id for report_id, is_manual in self.reserved[before:] if is_manual]
        assert len(manual) == 1, ("manual DEBUG was not reserved", trace)
        return manual[0]

    def wait_saved(self, qt: QCoreApplication, trace: list[str]) -> None:
        """Wait for the save result of every snapshot ordered so far."""
        with self._lock:
            installed = self.save_callbacks
        assert installed == 1, ("application save callbacks", installed, trace)
        _wait_for(qt, self.settled, trace, timeout=SAVE_EVENT_TIMEOUT)
        with self._lock:
            assert not self.repeated, ("repeated save result", self.repeated, trace)


def pending_ids(reporter) -> list[str]:
    return [payload["id"] for _, payload in reporter.outbox.pending(reporter._destination)]


class LocalWatchServer:
    """Real aiohttp watch server with all files under one temporary root."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.ready = threading.Event()
        self.loop = asyncio.new_event_loop()
        self.port = 0
        self.failure: BaseException | None = None
        self.thread = threading.Thread(target=self._run, daemon=True)

    def start(self) -> None:
        self.thread.start()
        assert self.ready.wait(5), "local server did not start"
        if self.failure is not None:
            raise self.failure

    def _run(self) -> None:
        from aiohttp import web

        server_root = Path(__file__).resolve().parents[2] / "server"
        if str(server_root) not in sys.path:
            sys.path.insert(0, str(server_root))
        from app.main import create_app

        asyncio.set_event_loop(self.loop)

        async def start():
            runner = web.AppRunner(create_app(
                upload_root=self.root / "uploads",
                diagnostics_root=self.root / "reports",
                public_base="http://127.0.0.1/watch",
                storage_options={"free_reserve_bytes": 1},
            ), shutdown_timeout=0.2)
            await runner.setup()
            site = web.TCPSite(runner, "127.0.0.1", 0)
            await site.start()
            listener = cast(asyncio.Server, site._server)
            assert listener.sockets
            self.port = listener.sockets[0].getsockname()[1]
            return runner

        try:
            runner = self.loop.run_until_complete(start())
            self.ready.set()
            self.loop.run_forever()
            self.loop.run_until_complete(runner.cleanup())
        except BaseException as exc:
            self.failure = exc
            self.ready.set()
        finally:
            self.loop.close()

    def stop(self) -> None:
        self.loop.call_soon_threadsafe(self.loop.stop)
        self.thread.join(timeout=5)
        assert not self.thread.is_alive(), "local server thread survived teardown"
        if self.failure is not None:
            raise self.failure


class HeldWorker(QRunnable):
    """Real QThreadPool scheduling with a controlled unfinished worker."""

    instances: ClassVar[list[HeldWorker]] = []

    def __init__(self, task, _settings, _cookies, _ffmpeg, _ffprobe) -> None:
        super().__init__()
        self.task = task
        self.signals = WorkerSignals()
        self.release = threading.Event()
        # QueueManager.shutdown reads the worker's result contract even when
        # a failed scenario leaves the worker unfinished.
        self.result = None
        type(self).instances.append(self)

    def run(self) -> None:
        self.signals.started.emit(self.task.id)
        if self.release.wait(5):
            self.signals.finished.emit(self.task.id, self.task.options.output_directory,
                                       [])

    def cancel(self) -> None:
        self.release.set()

    def suspend(self) -> None:
        self.release.set()


def _wait_for(qt: QCoreApplication, predicate, trace: list[str], *, timeout=3) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        qt.processEvents()
        if predicate():
            return
        time.sleep(0.01)
    assert predicate(), "timeout; trace:\n" + "\n".join(trace)


@pytest.mark.parametrize(("seed", "save_delay"), [
    *(pytest.param(seed, 0.0, id=str(seed)) for seed in (11, 29, 47, 71, 101)),
    # Both action orders (11: download first, 29: DEBUG first) with slow saves.
    pytest.param(11, SLOW_SAVE_SECONDS, id="11-slow-save"),
    pytest.param(29, SLOW_SAVE_SECONDS, id="29-slow-save"),
])
def test_interleaved_room_download_and_debug(
    seed, save_delay, database, settings, tmp_path, monkeypatch, request,
) -> None:
    if os.environ.get("MDA_INTERLEAVED_CHILD") != "1":
        run_isolated_child(__file__, request.node.name, tmp_path, timeout=40,
                           env={**os.environ, "MDA_INTERLEAVED_CHILD": "1"})
        return

    # A full suite may already own QCoreApplication. Font registration in
    # ThemeController needs a fresh QGuiApplication, so each seed is isolated.
    assert QCoreApplication.instance() is None
    qt = QGuiApplication([])
    trace = [f"seed={seed} save_delay={save_delay}"]
    ledger = SnapshotLedger(trace)
    ledger.install(monkeypatch, save_delay)
    HeldWorker.instances.clear()
    server = LocalWatchServer(tmp_path / "server")
    server.start()
    room_url = f"ws://127.0.0.1:{server.port}/ws"
    diagnostics_url = f"wss://127.0.0.1:{server.port}/ws"
    settings.watch.servers = [
        ServerEntry(id="room", name="Local room", url=room_url),
        ServerEntry(id="debug", name="Local reports", url=diagnostics_url,
                    diagnostics_consent=True),
    ]
    settings.watch.current_server = "room"
    settings.watch.diagnostics_server = "debug"
    settings.advanced.log_level = "DEBUG"
    monkeypatch.setattr(components, "mpv_library_path", lambda: Path("test-libmpv"))
    original_open = RoomClient.open

    def open_loopback(self, url, name, fingerprint=""):
        # Same local server. POST is intercepted at the sender boundary, so
        # no TLS or external service is needed for this scheduling test.
        if name == "Диагностика":
            url = url.replace("wss://", "ws://", 1)
        return original_open(self, url, name, fingerprint)

    monkeypatch.setattr(RoomClient, "open", open_loopback)
    monkeypatch.setattr(manager_module, "DownloadWorker", HeldWorker)
    boot = BootstrapResult(
        settings=settings, database=database, log_path=tmp_path / "mda.log",
        ffmpeg_path=None, ffprobe_path=None,
    )
    application = Application(boot)
    watch = None
    queue = None
    try:
        controllers = application.build_controllers()
        watch = controllers["watch"]
        queue = application._services["queue_manager"]
        reporter = application._services["diagnostics"]
        sent: list[str] = []

        def post(_url, _fingerprint, _token, payload, _stopped=None):
            sent.append(payload["id"])
            trace.append("POST:" + payload["id"])
            return payload["id"]

        reporter.sender.post = post
        _wait_for(qt, lambda: application._diagnostic_client.upload_token, trace)
        trace.append("diagnostics authenticated without JOIN")
        assert not application._diagnostic_client.in_room
        assert reporter._destination.ready, trace
        assert watch.createRoom(), trace
        _wait_for(qt, lambda: watch.inRoom, trace)
        trace.append("ROOM confirmed")
        assert watch.roomReserved

        rng = random.Random(seed)
        manual_ids: list[str] = []
        for action in rng.sample(("manual", "download"), 2):
            if action == "manual":
                manual_ids.append(ledger.order_manual(watch, trace))
                trace.append("manual DEBUG while room active")
            else:
                task_id, error = queue.add(room_url + "/slow-video")
                assert task_id and not error, (error, trace)
                _wait_for(qt, lambda: queue.running_count == 1, trace)
                trace.append("download worker waiting")
        # The reserved id is not a write; the save confirmation is.
        ledger.wait_saved(qt, trace)
        assert ledger.results[manual_ids[0]], trace
        assert manual_ids[0] in pending_ids(reporter), trace
        assert not sent, trace

        # Real WebSocket drops while a worker is unfinished. The room code
        # remains reserved for resume although inRoom becomes false.
        watch._room._socket.abort()
        _wait_for(qt, lambda: not watch.inRoom and watch.roomReserved, trace)
        watch._room._reconnect_timer.stop()
        trace.append("WebSocket lost; room reserved")
        assert queue.running_count == 1
        HeldWorker.instances[-1].release.set()
        _wait_for(qt, lambda: queue.task(task_id).status == TaskStatus.COMPLETED, trace)
        trace.append("download finished during reconnect")
        assert queue.running_count == 0
        manual_ids.append(ledger.order_manual(watch, trace))
        trace.append("manual DEBUG during reconnect")
        application._diagnostic_idle_timer.timeout.emit()
        qt.processEvents()
        assert not reporter._send_allowed(), "unexpected DEBUG gate opening:\n" + "\n".join(trace)
        assert not sent, trace
        ledger.wait_saved(qt, trace)
        assert not reporter._send_allowed(), "unexpected DEBUG gate opening:\n" + "\n".join(trace)
        assert not sent, trace
        queued_ids = pending_ids(reporter)
        trace.append("queued " + " ".join(item[:8] for item in queued_ids))
        # Every saved packet waits in the queue once; both manual ones too.
        assert len(queued_ids) == len(set(queued_ids)), trace
        assert set(queued_ids) == ledger.saved_ids(), trace
        assert set(manual_ids) <= set(queued_ids), trace

        watch.leaveRoom()
        trace.append("explicit leave")
        assert not watch.roomReserved, trace
        application._diagnostic_idle_timer.timeout.emit()
        _wait_for(qt, lambda: ledger.settled()
                  and not reporter.outbox.pending(reporter._destination), trace)
        assert len(sent) == len(set(sent)), trace
        assert sorted(sent) == sorted(queued_ids), trace
    finally:
        (tmp_path / "interleaved_trace.txt").write_text(
            "\n".join(trace) + "\n", encoding="utf-8",
        )
        for worker in HeldWorker.instances:
            worker.release.set()
        if queue is not None:
            queue.shutdown()
        if watch is not None:
            watch.shutdown()
        if application._diagnostic_client is not None:
            application._diagnostic_client.close()
        for _ in range(20):
            qt.processEvents()
            time.sleep(0.01)
        reporter = application._services.get("diagnostics")
        if reporter is not None:
            reporter.close()
        server.stop()
