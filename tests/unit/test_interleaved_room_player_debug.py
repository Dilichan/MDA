"""A real player shares one room session with downloads and DEBUG traffic."""

from __future__ import annotations

import json
import os
import random
import sys
import time
import traceback
from collections.abc import Callable
from pathlib import Path
from typing import ClassVar

import pytest
from PySide6.QtCore import QCoreApplication, QTimer
from PySide6.QtGui import QGuiApplication

from mediadl.app.application import Application
from mediadl.app.bootstrap import BootstrapResult
from mediadl.config.settings import ServerEntry
from mediadl.queue import manager as manager_module
from mediadl.services import components
from mediadl.watch import player_ipc as ipc
from mediadl.watch import protocol
from mediadl.watch.local_copy import LocalCopy
from mediadl.watch.player_proxy import PlayerProcess
from mediadl.watch.room_client import RoomClient
from mediadl.watch.session import WatchSession
from tests.unit.isolated_child import run_isolated_child
from tests.unit.test_interleaved_room_download_debug import (
    SLOW_SAVE_SECONDS,
    HeldWorker,
    LocalWatchServer,
    SnapshotLedger,
    _wait_for,
    pending_ids,
    real_player_off_windows,
)

pytest.importorskip("aiohttp")

pytestmark = real_player_off_windows

SAMPLE = Path(__file__).resolve().parents[1] / "media" / "mda_room_sample.mp4"

# The room's resume after a SEEK reaches the client this much later than the
# moment the player has applied the SEEK (the "late resume" variant).
LATE_RESUME_SECONDS = 0.5
# Upper bound for the room's resume after the SEEK barrier. The wait ends on
# the resume itself; reaching the bound is a failure with the trace.
RESUME_BOUND_SECONDS = 8.0


class HeldPlayerWorker(HeldWorker):
    """The held worker with an instance list of its own."""

    instances: ClassVar[list[HeldWorker]] = []


class LateResume:
    """The room's resume after a SEEK arrives late, by the WebSocket contract.

    A playing room is resumed by the server after the SEEK barrier with
    ``PLAYBACK action=play by=""``. Once armed, that frame and every room
    frame after it are held and handed to the client unchanged and in order,
    only after the player has applied the SEEK and ``LATE_RESUME_SECONDS``
    more: a slow network or a busy server, nothing the protocol forbids.
    """

    def __init__(self, trace: list[str], deliver: Callable[[object, str], None]) -> None:
        self.room: object | None = None
        self._trace = trace
        self._deliver = deliver
        self._applied: Callable[[], bool] | None = None
        self._held: list[str] = []
        self._poll = QTimer()
        self._poll.setInterval(10)
        self._poll.timeout.connect(self._check_applied)
        self._release = QTimer()
        self._release.setSingleShot(True)
        self._release.setInterval(int(LATE_RESUME_SECONDS * 1000))
        self._release.timeout.connect(self._deliver_held)

    def arm(self, applied: Callable[[], bool]) -> None:
        self._applied = applied

    def receive(self, client: object, raw: str) -> None:
        if client is not self.room or (self._applied is None and not self._held):
            self._deliver(client, raw)
            return
        if not self._held:
            try:
                frame = json.loads(raw)
            except ValueError:
                frame = {}
            if not (
                isinstance(frame, dict) and frame.get("t") == protocol.PLAYBACK
                and frame.get("action") == protocol.PLAY and not frame.get("by")
            ):
                self._deliver(client, raw)
                return
            self._trace.append("late resume: room PLAY held until the SEEK is applied")
            self._poll.start()
        self._held.append(raw)

    def _check_applied(self) -> None:
        if self._applied is not None and self._applied():
            self._poll.stop()
            self._applied = None
            self._release.start()

    def _deliver_held(self) -> None:
        held, self._held = self._held, []
        self._trace.append(f"late resume: {len(held)} held room frame(s) delivered")
        for raw in held:
            self._deliver(self.room, raw)

    def close(self) -> None:
        self._poll.stop()
        self._release.stop()


@pytest.mark.parametrize(("seed", "save_delay", "late_resume"), [
    pytest.param(17, 0.0, False, id="17"),
    pytest.param(43, 0.0, False, id="43"),
    # 17 orders DEBUG before PAUSE and SEEK, 43 after them; slow saves
    # overlap the player commands or the WebSocket loss.
    pytest.param(17, SLOW_SAVE_SECONDS, False, id="17-slow-save"),
    pytest.param(43, SLOW_SAVE_SECONDS, False, id="43-slow-save"),
    # 43 seeks while the room plays: the resume after the SEEK barrier comes
    # only after the player has applied the SEEK.
    pytest.param(43, 0.0, True, id="43-late-resume"),
])
def test_room_player_download_and_debug_interleave(
    seed, save_delay, late_resume, database, settings, tmp_path, monkeypatch, request,
) -> None:
    if os.environ.get("MDA_INTERLEAVED_PLAYER_CHILD") != "1":
        env = {**os.environ, "MDA_INTERLEAVED_PLAYER_CHILD": "1"}
        if sys.platform.startswith("linux") and os.environ.get("DISPLAY"):
            env["QT_QPA_PLATFORM"] = "xcb"
        run_isolated_child(__file__, request.node.name, tmp_path, timeout=60, env=env)
        return

    assert QCoreApplication.instance() is None
    qt = QGuiApplication([])
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "appdata"))
    assert SAMPLE.is_file()
    if components.mpv_library_path() is None:
        pytest.skip("real libmpv is unavailable")

    trace = [f"seed={seed} save_delay={save_delay} late_resume={late_resume}"]
    ledger = SnapshotLedger(trace)
    ledger.install(monkeypatch, save_delay)
    HeldPlayerWorker.instances.clear()
    server = LocalWatchServer(tmp_path / "server")
    server.start()
    room_url = f"ws://127.0.0.1:{server.port}/ws"
    diagnostic_url = f"wss://127.0.0.1:{server.port}/ws"
    settings.watch.servers = [
        ServerEntry(id="room", name="Local room", url=room_url),
        ServerEntry(id="debug", name="Local reports", url=diagnostic_url,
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
        # The protocol rejects localhost media URLs; only external media
        # acquisition is replaced. Room messages, IPC and libmpv stay live.
        del pin
        self.cancel()
        self.release()
        self._url = url
        QTimer.singleShot(0, lambda: self._on_ready(str(SAMPLE), SAMPLE.stem))

    monkeypatch.setattr(RoomClient, "open", open_loopback)
    monkeypatch.setattr(LocalCopy, "fetch", fetch_sample)
    monkeypatch.setattr(manager_module, "DownloadWorker", HeldPlayerWorker)
    ipc_trace: list[str] = []
    original_send = PlayerProcess._send
    original_handle = PlayerProcess._handle

    def trace_send(self, kind, **fields):
        if kind in {ipc.PAUSE, ipc.SEEK}:
            ipc_trace.append(f"send {kind} {fields}")
            if kind == ipc.SEEK:
                ipc_trace.extend(traceback.format_stack(limit=5))
        return original_send(self, kind, **fields)

    def trace_handle(self, message):
        if message.get("t") == ipc.STATE and any("send seek" in item for item in ipc_trace):
            ipc_trace.append(
                f"state pos={message.get('position')} applied={message.get(ipc.APPLIED_NUMBER)} "
                f"seeking={message.get('seeking')} paused={message.get('paused')}"
            )
            del ipc_trace[:-25]
        return original_handle(self, message)

    monkeypatch.setattr(PlayerProcess, "_send", trace_send)
    monkeypatch.setattr(PlayerProcess, "_handle", trace_handle)
    original_playback = WatchSession._on_playback
    # Every PLAYBACK frame of the server, untrimmed: the resume diagnosis.
    playback_frames: list[str] = []

    def trace_playback(self, frame):
        line = (
            f"playback action={frame.get('action')} pos={frame.get('position')} "
            f"intent={frame.get('intent')} by={frame.get('by')} "
            f"paused={frame.get('paused')} pending={frame.get('pending')} "
            f"auto_resume={frame.get('auto_resume')} start_at={frame.get('start_at_mono_ms')}"
        )
        ipc_trace.append(line)
        playback_frames.append(line)
        return original_playback(self, frame)

    monkeypatch.setattr(WatchSession, "_on_playback", trace_playback)
    original_message = RoomClient._on_message
    late = LateResume(trace, original_message) if late_resume else None
    if late is not None:
        def receive_message(self, raw):
            late.receive(self, raw)

        monkeypatch.setattr(RoomClient, "_on_message", receive_message)
    boot = BootstrapResult(
        settings=settings, database=database, log_path=tmp_path / "mda.log",
        ffmpeg_path=None, ffprobe_path=None,
    )
    application = Application(boot)
    watch = None
    queue = None
    player_process = None
    try:
        controllers = application.build_controllers()
        watch = controllers["watch"]
        if late is not None:
            # Only the room's WebSocket; the DEBUG client is not delayed.
            late.room = watch._room
        queue = application._services["queue_manager"]
        reporter = application._services["diagnostics"]
        sent: list[str] = []

        def post(_url, _fingerprint, _token, payload, _stopped=None):
            sent.append(payload["id"])
            trace.append("POST:" + payload["id"])
            return payload["id"]

        reporter.sender.post = post
        _wait_for(qt, lambda: application._diagnostic_client.upload_token, trace)
        assert watch.createRoom(), trace
        _wait_for(qt, lambda: watch.inRoom, trace)
        assert watch.setSource("https://example.org/mda_room_sample.mp4"), trace
        _wait_for(qt, lambda: watch._player is not None and
                  watch._player.ready_to_play, trace, timeout=12)
        player_process = watch._player._process
        assert player_process is not None and player_process.poll() is None, trace
        assert watch.duration > 210, (watch.duration, trace)
        # SET_SOURCE leaves the room paused. The user explicitly starts it.
        watch.togglePlayback()
        trace.append("user requested PLAY")
        try:
            _wait_for(
                qt,
                lambda: not watch._player.paused
                and watch._player.play_confirmed_at_mono_ms > 0,
                trace,
                timeout=8,
            )
        except AssertionError:
            trace.append(
                f"player paused={watch._player.paused} "
                f"confirmed={watch._player.play_confirmed_at_mono_ms} "
                f"room running={watch._session.room_running} "
                f"anchor={watch._session.anchor} "
                f"waiting={watch.waitText}"
            )
            raise AssertionError("room did not play:\n" + "\n".join(trace)) from None
        trace.append("real libmpv ready for sample")

        task_id, error = queue.add(room_url + "/slow-video")
        assert task_id and not error, (error, trace)
        _wait_for(qt, lambda: queue.running_count == 1, trace)
        trace.append("download worker waiting")

        actions = random.Random(seed).sample(("seek", "pause", "debug"), 3)
        manual_ids: list[str] = []
        # The user started the room above; only the scenario's PAUSE stops it.
        # The session's anchor is no witness: right after a local PAUSE it
        # still shows the room playing until the server's echo arrives.
        room_playing = True
        for action in actions:
            if action == "seek":
                prior_sample = watch._player._position_sample_mono_ms
                # host_seek() pauses the player itself. A playing room is
                # resumed by the server after the SEEK barrier, not by the seek.
                resume_expected = room_playing
                prior_intent = watch._session.anchor.intent
                prior_confirmed = watch._player.play_confirmed_at_mono_ms
                trace.append(
                    f"before seek pos={watch.position:.3f} "
                    f"canControl={watch.canControl} seekable={watch.seekable} "
                    f"sample={prior_sample} resume_expected={resume_expected} "
                    f"room_running={watch._session.room_running} "
                    f"intent={prior_intent} confirmed={prior_confirmed}"
                )

                def seek_applied(prior_sample=prior_sample):
                    return (
                        watch._player._position_sample_mono_ms > prior_sample
                        and not watch._player.seeking and 28 <= watch.position <= 34
                    )

                if late is not None:
                    late.arm(seek_applied)
                watch.seekTo(31.0)
                try:
                    _wait_for(qt, seek_applied, trace, timeout=6)
                except AssertionError:
                    trace.append(
                        f"after seek pos={watch.position:.3f} "
                        f"sample={watch._player._position_sample_mono_ms} "
                        f"seeking={watch._player.seeking} paused={watch._player.paused} "
                        f"anchor={watch._session.anchor}"
                    )
                    trace.extend(ipc_trace)
                    trace.extend(["server PLAYBACK frames:", *playback_frames])
                    raise AssertionError("seek not applied:\n" + "\n".join(trace)) from None
                if resume_expected:
                    # The resume is an event of the room: the server's frame of
                    # this SEEK barrier (a newer intent) without pause, and the
                    # player confirming playback after it.
                    def room_resumed(prior_intent=prior_intent, prior_confirmed=prior_confirmed):
                        anchor = watch._session.anchor
                        return (
                            anchor.intent > prior_intent
                            and not anchor.paused and not anchor.pending
                            and not watch._player.paused
                            and watch._player.play_confirmed_at_mono_ms > prior_confirmed
                        )

                    try:
                        _wait_for(qt, room_resumed, trace, timeout=RESUME_BOUND_SECONDS)
                    except AssertionError:
                        trace.append(
                            f"no resume after seek: pos={watch.position:.3f} "
                            f"paused={watch._player.paused} "
                            f"confirmed={watch._player.play_confirmed_at_mono_ms} "
                            f"seeking={watch._player.seeking} "
                            f"buffering={watch._player.buffering} "
                            f"room running={watch._session.room_running} "
                            f"anchor={watch._session.anchor} waiting={watch.waitText}"
                        )
                        trace.extend(ipc_trace)
                        trace.extend(["server PLAYBACK frames:", *playback_frames])
                        raise AssertionError(
                            "room did not resume after SEEK:\n" + "\n".join(trace)
                        ) from None
                    trace.append("room resumed after the SEEK barrier")
            elif action == "pause":
                assert not watch._player.paused, trace
                watch.togglePlayback()
                _wait_for(qt, lambda: watch._player.paused, trace)
                room_playing = False
            else:
                # The write may still run during the next player command.
                manual_ids.append(ledger.order_manual(watch, trace))
            trace.append(action)
            assert queue.running_count == 1, trace
            assert not sent, trace
        # The reserved id is not a write; the save confirmation is.
        ledger.wait_saved(qt, trace)
        assert ledger.results[manual_ids[0]], trace
        assert manual_ids[0] in pending_ids(reporter), trace
        assert queue.running_count == 1, trace
        assert not sent, trace

        watch._room._socket.abort()
        _wait_for(qt, lambda: not watch.inRoom and watch.roomReserved, trace)
        watch._room._reconnect_timer.stop()
        trace.append("WebSocket lost; room reserved with player")
        HeldPlayerWorker.instances[-1].release.set()
        _wait_for(qt, lambda: queue.running_count == 0, trace)
        manual_ids.append(ledger.order_manual(watch, trace))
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
        _wait_for(qt, lambda: watch._player is None and not watch.roomReserved, trace)
        application._diagnostic_idle_timer.timeout.emit()
        _wait_for(qt, lambda: ledger.settled()
                  and not reporter.outbox.pending(reporter._destination), trace)
        assert sorted(sent) == sorted(queued_ids), trace
        assert len(sent) == len(set(sent)), trace
    finally:
        (tmp_path / "interleaved_player_trace.txt").write_text(
            "\n".join(trace) + "\n", encoding="utf-8",
        )
        if late is not None:
            late.close()
        for worker in HeldPlayerWorker.instances:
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
        # shutdown starts asynchronous retirement; the application's barrier
        # pumps Qt until the actual child/pools and accepted packets drain.
        assert application.shutdown(), trace
        server.stop()
        if player_process is not None:
            assert player_process.poll() is not None, trace
