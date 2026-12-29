"""Qt source preparation, byte leases and latest-intent races in one owner.

Only the child process is controlled. The two private channels, asynchronous
metadata job, FileSource, media broker/client, Qt queued delivery and source
lease owner are real. No decoder, native window or user profile is opened.
"""
from __future__ import annotations

import threading
import types

import pytest
from PySide6.QtCore import QTimer

from tests.integration.test_player_media_channel import MediaCase
from tests.unit.mpv_stream_abi import Library
from tests.unit.player_fakes import CapturedPlayerPipe, OwnedProcesses
from tests.unit.player_fakes import captured_player_pipes as captured_player_pipes


class Child(CapturedPlayerPipe):
    def __init__(self):
        self.returncode = None

    def poll(self):
        return self.returncode

    def wait(self, timeout=None):
        if self.returncode is None:
            raise AssertionError("the controlled child was not stopped before its wait")
        return self.returncode

    def terminate(self):
        self.returncode = 0

    def kill(self):
        self.returncode = -9


@pytest.fixture
def preparation(request, qtbot, monkeypatch, tmp_path):
    from mediadl.watch import player_channel, player_proxy, player_sources
    from mediadl.watch import player_ipc as ipc
    from mediadl.watch.player_media import MediaClient

    media = MediaCase(request)
    state = types.SimpleNamespace(
        player=None, media=media, gates=[], wire=[], closed=[], bytes_closed=[], close_attempts=[], opened=[],
        opened_ids={}, failures=[], client=None, ticks=[], gui=threading.get_ident(),
    )
    heartbeat = QTimer()
    heartbeat.setInterval(5)
    heartbeat.timeout.connect(lambda: state.ticks.append(1))

    def cleanup():
        heartbeat.stop()
        for gate in state.gates:
            gate.set()
        if state.player is not None:
            state.player.begin_shutdown()
        if state.client is not None:
            state.client.close()
        if state.player is not None:
            qtbot.waitUntil(lambda: state.player.drained, timeout=6000)
            state.player.deleteLater()

    request.addfinalizer(cleanup)  # before first child, channel, source or timer
    controlled = OwnedProcesses(lambda *_args, **_kwargs: Child()).install(monkeypatch, player_proxy)
    scoped = types.SimpleNamespace(**vars(player_sources))
    real_open = player_sources.open_source
    real_sidecars = player_sources.open_sidecars

    def selected(source):
        assert threading.get_ident() != state.gui, "source open blocked the Qt thread"
        state.opened.append(source)
        if getattr(state, "before_open", None) is not None:
            state.before_open(source)
        result = real_open(source)
        original_close = result.close

        def close():
            assert threading.get_ident() != state.gui, "byte source closure blocked the Qt thread"
            state.close_attempts.append(source)
            if (getattr(state, "refuse_close_once", None) == source
                    and state.close_attempts.count(source) == 1):
                raise OSError("controlled first byte-close refusal")
            original_close()
            state.bytes_closed.append(source)

        result.close = close
        result.test_logical_source = source
        return result

    def sidecars(source, stopped):
        assert threading.get_ident() != state.gui, "subtitle discovery blocked the Qt thread"
        return real_sidecars(source, stopped)

    scoped.open_source, scoped.open_sidecars = selected, sidecars
    monkeypatch.setattr(player_proxy, "player_sources", scoped)
    player = state.player = player_proxy.PlayerProcess()
    player.failed.connect(state.failures.append)

    class Lease:
        def __init__(self, source):
            self.source = source

        def close(self):
            assert state.bytes_closed.count(self.source) >= state.opened.count(self.source), (
                "folder lease closed before its byte sources", self.source, state.bytes_closed,
            )
            state.closed.append(self.source)

    player.source_leases.acquire = Lease
    original_send = player._send

    def send(kind, **fields):
        original_send(kind, **fields)
        state.wire.append({"t": kind, **fields, "n": player._commands})
        if kind == ipc.QUIT and controlled.owned:
            controlled.owned[-1].returncode = 0

    monkeypatch.setattr(player, "_send", send)
    assert player.start()
    client = state.client = MediaClient(player_channel.Duplex(controlled.owned[-1].media_channel.take()))
    media.clients.append(client)
    media.brokers.append(player._media)
    original_register = player._media.register

    def register(label, source, tail=""):
        result = original_register(label, source, tail)
        state.opened_ids[result["url"]] = getattr(source, "test_logical_source", "sidecar")
        return result

    monkeypatch.setattr(player._media, "register", register)
    library = state.library = Library()
    client.install(library, 0x123456789)
    player._handle({"t": ipc.HELLO, "token": player._token})
    player._handle({"t": ipc.READY, "window": 0})
    heartbeat.start()

    def load(path):
        old_count = len([row for row in state.wire if row["t"] == ipc.LOAD])
        player.load(str(path))
        qtbot.waitUntil(lambda: len([row for row in state.wire if row["t"] == ipc.LOAD]) > old_count)
        row = [row for row in state.wire if row["t"] == ipc.LOAD][-1]
        client.configure(row["sources"])
        return row

    def confirm(**fields):
        player._handle({"t": ipc.STATE, "applied": player._commands,
                        "ready": True, "seekable": True, "paused": True,
                        "duration": 100.0, "position": 0.0, **fields})

    state.load, state.confirm, state.ipc = load, confirm, ipc
    state.paths = [tmp_path / f"clip-{name}.mp4" for name in ("a", "b", "c")]
    for path in state.paths:
        path.write_bytes(path.stem.encode() * 100)
    return state


def test_latest_prepare_replaces_cancelled_job_without_premature_folder_release(preparation, qtbot):
    state = preparation
    a, b, c = state.paths
    row_a = state.load(a)
    state.confirm()
    state.player._release_media_leases()
    assert state.closed == []
    entered, gate = threading.Event(), threading.Event()
    state.gates.append(gate)

    def before_open(source):
        if source == str(b):
            entered.set()
            assert gate.wait(4), "test did not release its metadata gate"

    state.before_open = before_open
    state.player.load(str(b))
    assert entered.wait(2)
    state.player._release_media_leases()
    state.player._handle({"t": state.ipc.STATE, "applied": row_a["n"], "ready": True,
                          "position": 88.0, "duration": 100, "finished": True})
    assert not state.player.ready_to_play and not state.player._finished
    state.player.load(str(c))
    state.player.set_paused(False)
    assert not state.player.seek(42), "a pending source must not seek the previous video"
    state.player._release_media_leases()
    assert state.closed == [], "old confirmation released pending B or C"
    gate.set()
    qtbot.waitUntil(lambda: any(row["t"] == state.ipc.LOAD and state.opened_ids.get(row["url"]) == str(c)
                              for row in state.wire))
    loads = [row for row in state.wire if row["t"] == state.ipc.LOAD]
    assert [state.opened_ids[row["url"]] for row in loads] == [str(a), str(c)]
    assert loads[0]["url"] != loads[1]["url"] and str(c) not in repr(loads[1])
    state.client.configure(loads[-1]["sources"])
    assert state.library.open(row_a["url"])[0] < 0, "old source id was reauthorised after replacement"
    pause = [row for row in state.wire if row["t"] == state.ipc.PAUSE][-1]
    assert pause["paused"] is False and pause["n"] > loads[-1]["n"]
    state.player._release_media_leases()
    assert state.closed == [], "metadata completion alone is not native READY"
    state.confirm(paused=False)
    qtbot.waitUntil(lambda: set(state.closed) == {str(a), str(b)})
    assert str(c) not in state.closed
    code, stream = state.library.open(loads[-1]["url"])
    assert code == 0
    outcome, done = state.media.read(stream, c.stat().st_size)
    assert done.wait(2) and outcome["bytes"] == c.read_bytes()
    stream.close(stream.cookie)
    assert state.ticks, "Qt heartbeat never ran through asynchronous preparation"


def test_quit_during_source_open_waits_for_worker_then_drops_late_result(preparation, qtbot):
    state = preparation
    a, b, _c = state.paths
    state.load(a)
    state.confirm()
    entered, gate = threading.Event(), threading.Event()
    state.gates.append(gate)

    def before_open(source):
        if source == str(b):
            entered.set()
            assert gate.wait(4)

    state.before_open = before_open
    state.player.load(str(b))
    assert entered.wait(2)
    loads_before = [row for row in state.wire if row["t"] == state.ipc.LOAD]
    state.player.begin_shutdown()
    qtbot.waitUntil(lambda: state.player._retirement is not None and state.player._retirement.done.is_set())
    assert not state.player.drained and not state.closed
    gate.set()
    qtbot.waitUntil(lambda: state.player.drained, timeout=4000)
    assert [row for row in state.wire if row["t"] == state.ipc.LOAD] == loads_before
    assert set(state.closed) == {str(a), str(b)}


def test_failed_secondary_source_does_not_fill_catalogue_or_lose_reentrant_new_load(preparation, qtbot):
    state = preparation
    a, _b, c = state.paths
    for _ in range(66):
        old_count = len(state.failures)
        state.player.load(str(a), "https://example.invalid/unapproved-audio")
        qtbot.waitUntil(lambda old_count=old_count: len(state.failures) > old_count)
        qtbot.waitUntil(lambda: state.player._media.revocations_drained)
        assert not state.player._url
    state.player.failed.connect(lambda _message: state.player.load(str(c)))
    count = len(state.failures)
    state.player.load(str(a), "https://example.invalid/unapproved-audio")
    qtbot.waitUntil(lambda: len(state.failures) > count)
    qtbot.waitUntil(lambda: any(row["t"] == state.ipc.LOAD and state.opened_ids.get(row["url"]) == str(c)
                              for row in state.wire))
    assert state.player._url == str(c) and not state.player._media.failed


def test_empty_load_unloads_without_queuing_an_invalid_media_description(preparation, qtbot):
    state = preparation
    a, _b, _c = state.paths
    state.load(a)
    state.confirm()
    load_count = len([row for row in state.wire if row["t"] == state.ipc.LOAD])
    state.player.load("")
    qtbot.waitUntil(lambda: state.player._media_jobs.idle)
    qtbot.waitUntil(lambda: state.player._media.revocations_drained)
    assert state.player._url == "" and not state.player._media_loading
    assert not state.player.ready_to_play
    assert len([row for row in state.wire if row["t"] == state.ipc.LOAD]) == load_count
    assert state.wire[-1]["t"] == state.ipc.UNLOAD


def test_matching_ready_reports_do_not_retry_failed_byte_close_without_explicit_stop(preparation, qtbot):
    state = preparation
    a, b, _c = state.paths
    state.refuse_close_once = str(a)
    state.load(a)
    state.confirm()
    state.load(b)
    state.confirm()
    qtbot.waitUntil(lambda: state.close_attempts.count(str(a)) >= 1)
    assert not state.player._media.revocations_drained
    assert str(a) not in state.bytes_closed and not state.closed
    for _ in range(8):
        state.confirm()
        qtbot.wait(5)  # Deliver each real repeated STATE and allow the close worker to react.
    assert state.close_attempts.count(str(a)) == 1, "periodic READY silently retried a failed close"
    assert str(a) not in state.bytes_closed and not state.closed
    # The active replacement's normal stream close is another background
    # event, not an explicit retry of A's refused retirement.
    row_b = [row for row in state.wire if row["t"] == state.ipc.LOAD][-1]
    code, stream = state.library.open(row_b["url"])
    assert code == 0
    outcome, read = state.media.read(stream, 8)
    assert read.wait(2) and outcome["count"] == 8
    stream.close(stream.cookie)
    qtbot.waitUntil(lambda: not any(thread.is_alive() for thread, _entry in state.player._media._threads))
    qtbot.wait(10)
    assert state.close_attempts.count(str(a)) == 1, "another stream's close retried A's refused retirement"
    state.player.begin_shutdown()  # Explicit request may retry the same retained close.
    qtbot.waitUntil(lambda: state.player.drained, timeout=5000)
    assert state.close_attempts.count(str(a)) == 2
    assert set(state.bytes_closed) == {str(a), str(b)}
    assert set(state.closed) == {str(a), str(b)}

