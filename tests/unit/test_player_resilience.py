"""Player socket ownership, stalled IPC, window units and playlist identity.

The private channel (pipe/socketpair), its Qt sockets and the event loop are
real; the controlled child speaks through the actual channel end it got as
stdin. Only the media subprocess and screen inventory are controlled; this
does not prove KWin/Deck rendering. ``--player-baseline-revision`` still runs
the former TCP transport through the same scenarios.
"""

from __future__ import annotations

import importlib
import importlib.util
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
import shiboken6
from PySide6.QtCore import QCoreApplication, QEvent, QRect
from PySide6.QtNetwork import QHostAddress, QLocalServer, QLocalSocket, QTcpServer, QTcpSocket

from tests.unit.player_channel_probe import foreign_open_refused
from tests.unit.player_fakes import CapturedPlayerPipe, OwnedProcesses


@pytest.fixture
def engines(request, tmp_path, monkeypatch):
    revision = request.config.getoption("--player-baseline-revision")
    modules = []
    for filename in ("player_proxy", "overlay", "playlist"):
        name = f"mediadl.watch.{filename}"
        if not revision:
            modules.append(importlib.import_module(name))
            continue
        source = subprocess.run(
            ["git", "show", f"{revision}:src/mediadl/watch/{filename}.py"],
            cwd=Path(__file__).resolve().parents[2], check=True, capture_output=True,
        ).stdout
        path = tmp_path / f"baseline_{filename}.py"
        path.write_bytes(source)
        spec = importlib.util.spec_from_file_location(name, path)
        assert spec is not None and spec.loader is not None
        module = importlib.util.module_from_spec(spec)
        monkeypatch.setitem(sys.modules, name, module)
        parent = importlib.import_module("mediadl.watch")
        monkeypatch.setattr(parent, filename, module, raising=False)
        spec.loader.exec_module(module)
        modules.append(module)
    return SimpleNamespace(proxy=modules[0], overlay=modules[1], playlist=modules[2])


class Child(CapturedPlayerPipe):
    def __init__(self):
        self.returncode = None
        self.terminated = 0
        self.killed = 0
        self.ignore_terminate = False

    def poll(self):
        return self.returncode

    def terminate(self):
        self.terminated += 1
        if not self.ignore_terminate:
            self.returncode = -15

    def kill(self):
        self.killed += 1
        self.returncode = -9

    def wait(self, timeout=None):
        if self.returncode is None:
            raise subprocess.TimeoutExpired("owned fake media child", timeout)
        return self.returncode


@pytest.fixture
def harness(engines, qapp, qtbot, monkeypatch):
    module = engines.proxy
    now = [1000.0]
    monkeypatch.setattr(module, "time", SimpleNamespace(
        monotonic=lambda: now[0], monotonic_ns=lambda: int(now[0] * 1_000_000_000),
    ))
    children, peers = [], []

    def spawn(*_args, **_kwargs):
        child = Child()
        children.append(child)
        return child

    monkeypatch.setattr(module.subprocess, "Popen", spawn)
    owner = OwnedProcesses(spawn).install(monkeypatch, module)
    player = module.PlayerProcess()
    assert player.start()

    def connect(*, authorised=True, ready=True):
        if hasattr(player, "_server"):  # immutable TCP baseline
            peer = QTcpSocket()
            peers.append(peer)
            previous = player._socket
            peer.connectToHost(QHostAddress.LocalHost, player._server.serverPort())
            qtbot.waitUntil(lambda: player._socket is not None and player._socket is not previous)
        else:
            # The child speaks over the channel end it got as stdin; the parent
            # adopted its own end at start(), before this child said anything.
            assert player._socket is not None and not player._authorised
            peer = children[-1].channel.socket()
            peers.append(peer)
        accepted = player._socket
        token = player._token if authorised else "wrong-owned-test-token"
        peer.write(module.ipc.encode_line(module.ipc.HELLO, token=token))
        peer.flush()
        if authorised:
            qtbot.waitUntil(lambda: player._authorised)
            if ready:
                peer.write(module.ipc.encode_line(module.ipc.READY, window=0))
                peer.flush()
                qtbot.waitUntil(lambda: player._process_ready)
        else:
            qtbot.waitUntil(lambda: unconnected(peer))
        return peer, accepted

    def state(peer, *, position=42.0, paused=True, applied=None):
        # A deliberately old ACK still reports a heartbeat, but correctly does
        # not advance the position sample. Observe frame delivery instead.
        with qtbot.waitSignal(player.stateChanged, timeout=1000):
            peer.write(module.ipc.encode_line(
                module.ipc.STATE, position=position, duration=200.0, paused=paused,
                ready=True, seekable=True, buffering=False,
                sample_mono_ms=int(now[0] * 1000),
                **{module.ipc.APPLIED_NUMBER: player._commands if applied is None else applied},
            ))
            peer.flush()

    def restart():
        child = children[-1]
        if child.poll() is None:
            assert player._termination_timer.isActive()
            player._termination_timer.timeout.emit()
        player._check_alive()
        assert player._restart_timer.isActive()
        player._restart_timer.stop()
        player._restart_timer.timeout.emit()
        # A replacement starts only after the owner's tree-exit ACK.
        qtbot.waitUntil(lambda: children[-1] is not child)

    try:
        yield SimpleNamespace(
            player=player, now=now, children=children, peers=peers,
            connect=connect, state=state, restart=restart,
        )
    finally:
        for child in children:
            child.returncode = 0
        player.stop()
        # Teardown only: the frozen monotonic clock above is never a deadline.
        qtbot.waitUntil(lambda: getattr(player, "_retirement", None) is None and player._release_jobs.idle,
                        timeout=3000)
        assert owner.qt_thread_calls() == []
        for peer in peers:
            peer.abort()
            peer.deleteLater()
        QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
        player.deleteLater()
        QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)


def deferred_delete():
    QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)


def unconnected(peer) -> bool:
    if isinstance(peer, QTcpSocket):
        return peer.state() == QTcpSocket.UnconnectedState
    return peer.state() == QLocalSocket.LocalSocketState.UnconnectedState


@pytest.mark.parametrize("cycle", ["bad-auth", "extra-peer", "disconnect-restart"])
def test_tcp_cycles_release_native_socket_qobjects(engines, harness, qtbot, cycle):
    h = harness
    current = _accepted = None
    if cycle == "extra-peer":
        current, _accepted = h.connect()
    owned = []
    tcp = hasattr(h.player, "_server")  # immutable TCP baseline
    for _ in range(3 if cycle == "disconnect-restart" else 8):
        if cycle == "extra-peer":
            if tcp:
                peer = QTcpSocket()
                h.peers.append(peer)
                peer.connectToHost(QHostAddress.LocalHost, h.player._server.serverPort())
                qtbot.waitUntil(lambda peer=peer: peer.state() == QTcpSocket.UnconnectedState)
            else:
                # Replaces the TCP extra peer: nothing listens, so another
                # opener cannot even attach to the current channel.
                assert foreign_open_refused(h.player), "a foreign opener attached to the channel"
                assert h.player._socket is _accepted and h.player._authorised
        else:
            peer, accepted = h.connect(authorised=cycle != "bad-auth", ready=False)
            owned.append(accepted)
            if cycle == "disconnect-restart":
                peer.abort()
                qtbot.waitUntil(lambda: h.player._socket is None)
                h.restart()
            elif not tcp:
                # A private channel cannot be reconnected: a bad HELLO ends
                # this child and the common restart brings a new channel.
                assert h.player._socket is None and h.children[-1].terminated == 1
                if h.player._restarts < engines.proxy.MAX_RESTARTS:
                    h.restart()
                else:
                    # Restart budget spent (each bad HELLO is a failed child):
                    # the person's next request starts a fresh generation.
                    child = h.children[-1]
                    h.player._check_alive()
                    assert not h.player._restart_timer.isActive()
                    qtbot.waitUntil(lambda: h.player._retirement is None and h.player._release_jobs.idle)
                    assert h.player.start()
                    qtbot.waitUntil(lambda child=child: h.children[-1] is not child)
        deferred_delete()
    if tcp:
        assert len(h.player._server.findChildren(QTcpSocket)) == int(current is not None)
    else:
        assert h.player.findChildren(QTcpServer) == [] and h.player.findChildren(QLocalServer) == []
        # Exactly the current generation's own end; every retired one is gone.
        assert h.player.findChildren(QLocalSocket) == [h.player._socket]
        assert current is None or h.player._socket is _accepted
    assert all(not shiboken6.isValid(socket) for socket in owned)


@pytest.mark.parametrize("stalled", ["state", "ack"])
def test_ready_alive_child_with_stalled_ipc_recovers_position(harness, qtbot, stalled):
    h = harness
    peer, _accepted = h.connect()
    h.state(peer, position=42.0, paused=False)
    acknowledged = h.player._commands
    h.children[-1].ignore_terminate = True
    if stalled == "ack":
        h.player.set_volume(77)
    h.now[0] += 120
    if stalled == "ack":
        h.state(peer, position=42.0, paused=False, applied=acknowledged)
    h.player._check_alive()
    assert h.children[-1].terminated == 1, "live PID concealed stalled IPC after READY"
    assert not h.player.ready_to_play
    h.restart()
    replacement, _accepted = h.connect()
    qtbot.waitUntil(lambda: replacement.bytesAvailable() > 0)
    # Decode at the wire boundary; restoration must carry the confirmed place.
    from mediadl.watch import player_ipc as ipc

    messages, _tail, broken = ipc.read_messages(b"", bytes(replacement.readAll()), sender="test peer")
    assert not broken
    loads = [message for message in messages if message["t"] == ipc.LOAD]
    # Set a source before failure through a real load in the combined scenario;
    # this source-free control still requires its measured position to survive.
    assert h.player.position == 42.0
    assert h.children[-2].killed == 1
    assert not loads


def test_paused_heartbeats_and_suspend_are_not_hangs(harness):
    h = harness
    peer, _accepted = h.connect()
    for _ in range(5):
        h.now[0] += 120
        h.state(peer, position=42.0, paused=True)
        h.player._check_alive()
        assert h.children[-1].terminated == 0
    h.player.system_suspend()
    h.now[0] += 1200
    h.player._check_alive()
    assert h.children[-1].terminated == 0
    h.player.system_resume()
    assert h.children[0].terminated == 1


def test_command_flood_restart_stale_callback_and_playlist_reorder_share_state(
    engines, harness, qtbot, tmp_path, monkeypatch,
):
    from mediadl.watch import player_ipc as ipc

    path = tmp_path / "video.mp4"
    path.write_bytes(b"owned fixture; media subprocess is controlled")
    playlist = engines.playlist.Playlist()
    first = playlist.add_file(path)
    second = playlist.add_file(path)
    playlist.start(first.id)
    h = harness
    h.player.load(str(path))
    peer, old = h.connect()
    h.state(peer, position=55.0, paused=False)
    h.player.set_paused(True)
    playlist.reorder(engines.playlist.ORDER_NAME)
    before = h.player._commands
    # Restore the wrapper method before Qt processes deleteLater on this socket.
    # Undoing an instance patch after native QObject deletion can crash PySide.
    with monkeypatch.context() as queue:
        queue.setattr(old, "bytesToWrite", lambda: 1 << 30)
        for number in range(100):
            h.player.set_volume(number % 101)
    assert h.player._commands == before, "a full Qt queue accepted more commands"
    assert h.children[-1].terminated == 1
    h.restart()
    replacement, active = h.connect()
    qtbot.waitUntil(lambda: replacement.bytesAvailable() > 0)
    messages, _tail, broken = ipc.read_messages(b"", bytes(replacement.readAll()), sender="test peer")
    assert not broken
    loads = [message for message in messages if message["t"] == ipc.LOAD]
    assert loads and loads[-1]["start"] == 55.0
    pauses = [message for message in messages if message["t"] == ipc.PAUSE]
    assert pauses and pauses[-1]["paused"] is True
    # The old sender cannot close the replacement after identity changes.
    if shiboken6.isValid(old):
        old.disconnected.emit()
        old.readyRead.emit()
    h.player._on_socket_closed(old)
    h.player._on_ready_read(old)
    assert h.player._socket is active and h.player._authorised
    assert {item.id for item in playlist.items} == {first.id, second.id}
    assert playlist.current_id == first.id


@pytest.mark.parametrize("ratio", [1.5, 2.0])
@pytest.mark.parametrize("backend", ["linux", "win32"])
def test_geometry_uses_backend_units_for_multiscreen_default_fullscreen_and_restore(
    engines, monkeypatch, settings, ratio, backend,
):
    overlay = engines.overlay
    scale = ratio if backend == "win32" else 1
    # Place the secondary screen immediately to the left in physical Windows
    # coordinates (logical coordinates on Linux), without overlapping primary.
    secondary_origin = -round(1024 * scale)
    primary = SimpleNamespace(
        geometry=lambda: QRect(0, 0, 1280, 800),
        availableGeometry=lambda: QRect(0, 0, 1280, 760), devicePixelRatio=lambda: ratio,
    )
    secondary = SimpleNamespace(
        geometry=lambda: QRect(secondary_origin, 0, 1024, 768),
        availableGeometry=lambda: QRect(secondary_origin, 0, 1024, 728),
        devicePixelRatio=lambda: ratio,
    )
    monkeypatch.setattr(overlay, "QGuiApplication", SimpleNamespace(
        primaryScreen=lambda: primary, screens=lambda: [primary, secondary],
    ))
    monkeypatch.setattr(overlay, "sys", SimpleNamespace(platform=backend), raising=False)
    assert overlay.screen_area() == QRect(0, 0, round(1280 * scale), round(760 * scale))
    # Qt keeps the Windows screen origin in physical desktop coordinates.
    # Only the screen size and offsets inside the screen are logical.
    secondary_area = QRect(secondary_origin, 0, round(1024 * scale), round(728 * scale))
    assert overlay.screen_areas()[1] == secondary_area
    initial = overlay.saved_geometry(settings.watch)
    assert overlay.screen_area().contains(initial)
    moved = QRect(secondary_area.x() + 100, 40, 400, 240)
    overlay.remember_geometry(settings.watch, moved)
    assert overlay.saved_geometry(settings.watch) == moved
    whole = overlay.full_screen_rect(moved)
    assert whole == QRect(secondary_origin, 0, round(1024 * scale), round(768 * scale))
    assert overlay.is_full_screen(whole)
    assert overlay.saved_geometry(settings.watch) == moved, "fullscreen replaced saved windowed size"


@pytest.mark.parametrize("order", ["name", "size", "date"])
def test_reorder_preserves_duplicate_file_ids_and_current_entry(engines, tmp_path, order):
    playlist = engines.playlist.Playlist()
    path = tmp_path / "episode.mp4"
    path.write_bytes(b"fixture")
    link = playlist.add_link("https://example.invalid/video", "Link")
    first = playlist.add_file(path)
    second = playlist.add_file(path)
    playlist.start(first.id)
    playlist.reorder(order)
    assert [item.id for item in playlist.items] == [link.id, first.id, second.id]
    assert playlist.current is first
    assert playlist.advance() is second
