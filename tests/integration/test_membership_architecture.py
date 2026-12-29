"""Independent A4/A5 contract: real Qt/WebSocket and HTTP races.

MDA_TEST_MEMBERSHIP_REVISION=d63e961 extracts immutable complete sources into
the platform runner's temp directory. No production function is substituted.
Gates wrap real I/O boundaries and every participant shares one local service.
"""

from __future__ import annotations

import asyncio
import hashlib
import importlib
import importlib.util
import os
import re
import subprocess
import sys
import threading
import zipfile
from pathlib import Path

import pytest
from aiohttp import WSMsgType, web
from aiohttp.test_utils import TestClient, TestServer
from PySide6.QtCore import QObject, QTimer
from PySide6.QtNetwork import QHostAddress
from PySide6.QtWebSockets import QWebSocketServer

from mediadl.watch import protocol

A, B, C = "ACD-34F", "CDE-46F", "DEF-679"


@pytest.fixture(scope="module")
def sources(tmp_path_factory, request):
    root = Path(__file__).resolve().parents[2]
    revision = request.config.getoption("--membership-baseline-revision") or os.environ.get(
        "MDA_TEST_MEMBERSHIP_REVISION", "",
    )
    if revision:
        assert re.fullmatch(r"[0-9a-f]{7,40}", revision)
        staged = tmp_path_factory.mktemp("membership-baseline")
        archive = root / ".pytest_cache" / f"membership-{revision}.zip"
        if archive.exists():
            assert revision == "d63e961"
            assert hashlib.sha256(archive.read_bytes()).hexdigest() == (
                "6f660c9cb9e5bca34ad7dedcffd5a3797c808ad58a7f86e70c636c0212e21782"
            )
            with zipfile.ZipFile(archive) as packed:
                for entry in packed.infolist():
                    assert not Path(entry.filename).is_absolute() and ".." not in Path(entry.filename).parts
                    packed.extract(entry, staged)
            paths = []
        else:
            paths = subprocess.run(
            ["git", "ls-tree", "-r", "--name-only", revision, "server/app",
             "src/mediadl/watch/room_client.py"],
            cwd=root, check=True, capture_output=True, text=True,
            ).stdout.splitlines()
            assert paths
        for name in paths:
            target = staged / name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(subprocess.run(
                ["git", "show", f"{revision}:{name}"], cwd=root,
                check=True, capture_output=True,
            ).stdout)
        root = staged
    name = "mediadl.watch.membership_contract_subject"
    spec = importlib.util.spec_from_file_location(name, root / "src/mediadl/watch/room_client.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    previous = {key: value for key, value in sys.modules.items()
                if key == "app" or key.startswith("app.")}
    for key in previous:
        del sys.modules[key]
    sys.path.insert(0, str(root / "server"))
    try:
        yield module, importlib.import_module("app.main")
    finally:
        del sys.modules[name]
        for key in list(sys.modules):
            if key == "app" or key.startswith("app."):
                del sys.modules[key]
        sys.modules.update(previous)
        sys.path.remove(str(root / "server"))


def room_frame(code=A, **fields):
    return protocol.message(
        protocol.ROOM, code=code, host="stable-peer", private=False,
        members=[{"id": "stable-peer", "name": "Host", "host": True}],
        queue=[], queue_revision=1, source={}, playback={}, **fields,
    )


class QtWire(QObject):
    def __init__(self):
        super().__init__()
        self.server = QWebSocketServer("membership-test", QWebSocketServer.NonSecureMode)
        assert self.server.listen(QHostAddress.LocalHost, 0)
        self.server.newConnection.connect(self.accept)
        self.sockets = []
        self.frames = []
        self.callback = lambda _index, _frame: None

    @property
    def url(self):
        return f"ws://127.0.0.1:{self.server.serverPort()}"

    def accept(self):
        socket = self.server.nextPendingConnection()
        index = len(self.sockets)
        self.sockets.append(socket)
        socket.textMessageReceived.connect(lambda raw: self.receive(index, raw))

    def receive(self, index, raw):
        frame = protocol.decode(raw)
        self.frames.append((index, frame))
        if frame["t"] == protocol.HELLO:
            self.send(index, protocol.message(
                protocol.WELCOME, peer_id="stable-peer", version=protocol.PROTOCOL_VERSION,
                upload_token=f"upload-{index}", resume_token=f"resume-{index}",
            ))
        self.callback(index, frame)

    def send(self, index, frame):
        self.sockets[index].sendTextMessage(protocol.encode(frame))

    def of(self, kind, index=0):
        return [f for i, f in self.frames if i == index and f["t"] == kind]

    def pong(self, ping, index=0, **changes):
        self.send(index, protocol.message(protocol.PONG, **dict(
            {"seq": ping["seq"], "t1": ping["t1"], "t2": ping["t1"] + 1,
             "t3": ping["t1"] + 2}, **changes,
        )))

    def close(self):
        for socket in self.sockets:
            socket.abort()
        self.server.close()


@pytest.fixture
def qt_room(sources, qtbot):
    wire = QtWire()
    client = sources[0].RoomClient()
    client.open(wire.url, "Host")
    qtbot.waitUntil(lambda: client.connected, timeout=3000)
    try:
        yield client, wire
    finally:
        client.close()
        wire.close()
        client.deleteLater()


def checkpoint(qtbot, wire, index=0):
    """A real WS round trip drains all previous frames in both directions."""
    received = []
    socket = wire.sockets[index]
    def pong(_elapsed, payload):
        if bytes(payload) == b"checkpoint":
            received.append(True)
    socket.pong.connect(pong)
    try:
        socket.ping(b"checkpoint")
        qtbot.waitUntil(lambda: bool(received), timeout=2000)
    finally:
        socket.pong.disconnect(pong)


@pytest.mark.parametrize("latest", [A, B])
def test_leave_held_room_ignores_frames_and_runs_only_latest_after_exact_pong(qt_room, qtbot, latest):
    client, wire = qt_room
    events = []
    client.roomEntered.connect(lambda _: events.append("room"))
    client.sourceReceived.connect(lambda _: events.append("source"))
    client.playbackReceived.connect(lambda _: events.append("playback"))
    client.itemAdded.connect(lambda _: events.append("upload"))
    client.join_room(A)
    qtbot.waitUntil(lambda: len(wire.of(protocol.JOIN_ROOM)) == 1)
    normal = wire.of(protocol.PING)[0]
    client.leave_room()
    client.join_room(C)
    client.create_room(private=True)
    client.join_room(latest)
    qtbot.waitUntil(lambda: bool(wire.of(protocol.LEAVE_ROOM)))
    wire.send(0, room_frame())
    wire.send(0, protocol.message(protocol.SOURCE, url="https://test.invalid/old", revision=1))
    wire.send(0, protocol.message(protocol.PLAYBACK, source_revision=1, revision=1))
    wire.send(0, protocol.message(protocol.QUEUE, revision=1, items=[], added="abc123def456"))
    checkpoint(qtbot, wire)
    assert events == [], "late old membership started local room/media/upload resources"
    assert not client.in_room and client.room_code == ""
    assert len(wire.of(protocol.JOIN_ROOM)) == 1, "new enter escaped the LEAVE causal fence"
    assert not wire.of(protocol.CREATE_ROOM)
    fence = wire.of(protocol.PING)[-1]
    assert fence != normal, "LEAVE must allocate its own ping"
    ping_count = len(wire.of(protocol.PING))
    client._send_ping()
    wire.pong(normal)
    wire.pong(fence, t1=fence["t1"] + 1)
    wire.pong(fence, seq=fence["seq"] + 1)
    checkpoint(qtbot, wire)
    assert len(wire.of(protocol.PING)) == ping_count
    assert len(wire.of(protocol.JOIN_ROOM)) == 1
    samples = list(client.clock.samples)
    wire.pong(fence)
    qtbot.waitUntil(lambda: len(wire.of(protocol.JOIN_ROOM)) == 2)
    assert wire.of(protocol.JOIN_ROOM)[-1]["code"] == latest
    assert client.clock.samples == samples, "fence contaminated clock estimation"
    wire.send(0, room_frame(latest))
    qtbot.waitUntil(lambda: client.in_room)
    assert client.room_code == latest and events == ["room"]


def test_lost_leave_fence_aborts_before_deferred_enter(qt_room, qtbot, monkeypatch, sources):
    client, wire = qt_room
    client.join_room(A)
    qtbot.waitUntil(lambda: bool(wire.of(protocol.JOIN_ROOM)))
    client.leave_room()
    client.join_room(B)
    qtbot.waitUntil(lambda: bool(wire.of(protocol.LEAVE_ROOM)))
    monkeypatch.setattr(sources[0], "MEMBERSHIP_FENCE_TIMEOUT_MS", 0, raising=False)
    client._check_liveness()
    qtbot.waitUntil(lambda: not client.transport_connected, timeout=2000)
    assert [f["code"] for f in wire.of(protocol.JOIN_ROOM)] == [A]
    assert not client.in_room


@pytest.mark.parametrize("action", [protocol.JOIN_ROOM, protocol.CREATE_ROOM])
@pytest.mark.parametrize("result", ["room", "none", "refused"])
def test_disconnect_before_room_resumes_without_duplicate_enter(qt_room, qtbot, action, result):
    client, wire = qt_room
    client.join_room(A) if action == protocol.JOIN_ROOM else client.create_room(private=True)
    qtbot.waitUntil(lambda: bool(wire.of(action)))
    original = wire.of(action)[0]
    wire.sockets[0].abort()
    qtbot.waitUntil(lambda: not client.transport_connected)
    client._reconnect_timer.stop()

    def resume(index, frame):
        if index != 1 or frame["t"] != protocol.HELLO:
            return
        if result == "room":
            wire.send(index, room_frame(**({"request_id": original["request_id"]}
                                          if action == protocol.CREATE_ROOM else {})))
        elif result == "none":
            wire.send(index, protocol.error_message(protocol.ERR_NOT_IN_ROOM))

    if result == "refused":
        # A server which did not recognise the token returns a new logical peer.
        original_receive = wire.receive

        def refused(index, raw):
            frame = protocol.decode(raw)
            if index == 1 and frame["t"] == protocol.HELLO:
                wire.frames.append((index, frame))
                wire.send(index, protocol.message(
                    protocol.WELCOME, peer_id="new-peer", version=protocol.PROTOCOL_VERSION,
                    upload_token="new-upload", resume_token="new-resume",
                ))
            else:
                original_receive(index, raw)
        wire.receive = refused
    wire.callback = resume
    client._reconnect()
    qtbot.waitUntil(lambda: bool(wire.of(protocol.HELLO, 1)), timeout=3000)
    checkpoint(qtbot, wire, 1)
    hello = wire.of(protocol.HELLO, 1)[0]
    assert hello.get("resume_token") == "resume-0", "unconfirmed request lost resumable identity"
    if result == "room":
        qtbot.waitUntil(lambda: client.in_room)
        assert wire.of(action, 1) == [], "HELLO autoROOM must not also send an enter"
    else:
        qtbot.waitUntil(lambda: bool(wire.of(action, 1)))
        assert wire.of(action, 1) == [original], "fallback changed request identity/private mode"


@pytest.mark.parametrize("exit_action", ["leave_room", "close"])
def test_room_signal_reentrancy_cannot_start_media_or_resurrect_membership(qt_room, qtbot, exit_action):
    client, wire = qt_room
    started = []
    client.roomEntered.connect(lambda _: started.append("room"))
    client.sourceReceived.connect(lambda _: started.append("source"))
    client.queueChanged.connect(lambda items: started.append("queue") if items else None)
    observed = []

    def leave():
        if client.in_room:
            observed.append((client.room_private, client.members[0]["id"], client.source_owner_id))
            getattr(client, exit_action)()

    client.roomChanged.connect(leave)
    client.join_room(A)
    qtbot.waitUntil(lambda: bool(wire.of(protocol.JOIN_ROOM)))
    frame = room_frame()
    frame["source"] = {"url": "https://test.invalid/film", "owner": "stable-peer", "revision": 1}
    wire.send(0, frame)
    qtbot.waitUntil(lambda: bool(observed))
    if exit_action == "close":
        qtbot.waitUntil(lambda: not client.transport_connected)
    else:
        checkpoint(qtbot, wire)
    assert observed == [(False, "stable-peer", "stable-peer")], "Qt signal observed a partial commit"
    assert not client.in_room and started == []


def test_superseded_socket_signals_do_not_mutate_new_transport(qt_room, qtbot):
    client, wire = qt_room
    old = client._socket
    # Keep QObject alive long enough to deliver queued old callbacks.
    delete_old = old.deleteLater
    old.deleteLater = lambda: None
    client.system_suspend()
    client.system_resume()
    qtbot.waitUntil(lambda: len(wire.sockets) == 2 and client.connected, timeout=3000)
    old.blockSignals(False)
    old.textMessageReceived.emit(protocol.encode(protocol.message(
        protocol.WELCOME, peer_id="stale-peer", upload_token="stale-token",
    )))
    old.disconnected.emit()
    old.errorOccurred.emit(old.error())
    old.connected.emit()
    assert client.connected and client.peer_id == "stable-peer"
    assert client.upload_token == "upload-1"
    assert len(wire.of(protocol.HELLO, 1)) == 1
    delete_old()


def test_handoff_timeout_cancel_fence_and_nested_leave(qt_room, qtbot, sources, monkeypatch):
    client, wire = qt_room
    client.join_room(A)
    qtbot.waitUntil(lambda: bool(wire.of(protocol.JOIN_ROOM)))
    wire.send(0, room_frame())
    qtbot.waitUntil(lambda: client.in_room)
    monkeypatch.setattr(sources[0], "HANDOFF_ACK_LIMIT_MS", 35)
    assert client.prepare_handoff() is None
    qtbot.waitUntil(lambda: bool(wire.of(protocol.HANDOFF_CANCEL)))
    assert client.prepare_handoff() is None
    assert len(wire.of(protocol.HANDOFF_PREPARE)) == 1
    wire.send(0, protocol.message(protocol.HANDOFF_READY))
    checkpoint(qtbot, wire)
    fence = wire.of(protocol.PING)[-1]
    wire.pong(fence)
    checkpoint(qtbot, wire)

    def cancel_during_wait(index, frame):
        if frame["t"] == protocol.HANDOFF_PREPARE:
            def leave_then_ready():
                client.leave_room()
                wire.send(index, protocol.message(protocol.HANDOFF_READY))
            QTimer.singleShot(0, leave_then_ready)

    wire.callback = cancel_during_wait
    assert client.prepare_handoff() is None, "nested loop returned another membership's ticket"
    assert not client.in_room and client.handoff_identity() is None


@pytest.mark.parametrize("identity", ["peer", "room", "transport"])
def test_handoff_ready_signal_rechecks_identity_after_nested_loop(qt_room, qtbot, identity):
    client, wire = qt_room
    client.join_room(A)
    qtbot.waitUntil(lambda: bool(wire.of(protocol.JOIN_ROOM)))
    wire.send(0, room_frame())
    qtbot.waitUntil(lambda: client.in_room)

    def replace_identity():
        # Reentrant observers execute synchronously before prepare_handoff's
        # nested event loop returns. The READY belongs to the captured lease.
        if identity == "peer":
            client._peer_id = "replacement-peer"
        elif identity == "room":
            client._room_code = B
        else:
            client._transport_generation = getattr(client, "_transport_generation", 0) + 1

    client.handoffReady.connect(replace_identity)
    wire.callback = lambda index, frame: wire.send(index, protocol.message(protocol.HANDOFF_READY)) \
        if frame["t"] == protocol.HANDOFF_PREPARE else None
    assert client.prepare_handoff() is None, "READY returned a ticket with a substituted identity"


async def send(ws, frame_type, **fields):
    await ws.send_str(protocol.encode(protocol.message(frame_type, **fields)))


async def expect(ws, kind, timeout=3):
    async def receive():
        while True:
            message = await ws.receive()
            assert message.type == WSMsgType.TEXT, message
            frame = protocol.decode(message.data)
            if frame["t"] == kind:
                return frame
    return await asyncio.wait_for(receive(), timeout)


async def until(predicate, timeout=3):
    async def observe():
        while not predicate():
            await asyncio.sleep(0.001)
    await asyncio.wait_for(observe(), timeout)


async def join(network, code="", resume=""):
    ws = await network.ws_connect("/ws")
    await send(ws, protocol.HELLO, version=protocol.PROTOCOL_VERSION, name="Host",
               **({"resume_token": resume} if resume else {}))
    welcome = await expect(ws, protocol.WELCOME)
    if resume:
        return ws, welcome, await expect(ws, protocol.ROOM)
    await send(ws, protocol.JOIN_ROOM, code=code) if code else await send(
        ws, protocol.CREATE_ROOM, private=False,
    )
    return ws, welcome, await expect(ws, protocol.ROOM)


def make_app(main, tmp_path):
    return main.create_app(
        upload_root=tmp_path / "uploads", diagnostics_root=tmp_path / "diagnostics",
        public_base="https://test.invalid/watch",
        storage_options={"free_reserve_bytes": 1, "min_free_reserve_bytes": 0},
    )


async def ping(ws, seq=12):
    await send(ws, protocol.PING, seq=seq, t1=seq)
    assert (await expect(ws, protocol.PONG))["seq"] == seq


def test_join_cleanup_resume_join_c_ready_cannot_be_reset_by_old_handler(sources, tmp_path, monkeypatch):
    async def scenario():
        main = sources[1]
        app = make_app(main, tmp_path)
        entered, release, finished = asyncio.Event(), asyncio.Event(), asyncio.Event()
        original = main.release_item_media
        target = []
        old_sockets = []
        original_close = web.WebSocketResponse.close

        async def close_after_cleanup(socket, *args, **kwargs):
            if socket in old_sockets and not release.is_set():
                await asyncio.wait_for(release.wait(), 6)
            return await original_close(socket, *args, **kwargs)

        monkeypatch.setattr(web.WebSocketResponse, "close", close_after_cleanup)

        async def held(app_, room, item):
            if item.id in target:
                entered.set()
                await asyncio.wait_for(release.wait(), 6)
                try:
                    await original(app_, room, item)
                finally:
                    finished.set()
            else:
                await original(app_, room, item)

        monkeypatch.setattr(main, "release_item_media", held)
        try:
            async with TestClient(TestServer(app)) as network:
                old, credentials, _a = await join(network)
                old_sockets.append(app[main.SOCKETS_KEY][credentials["peer_id"]])
                host_b, _, b = await join(network)
                host_c, _, c = await join(network)
                await send(old, protocol.QUEUE_ADD, kind=protocol.ITEM_PERSONAL, title="held")
                target.append((await expect(old, protocol.QUEUE))["added"])
                await send(host_b, protocol.SET_SOURCE, kind=protocol.SOURCE_URL,
                           url="https://test.invalid/b", title="B")
                await expect(host_b, protocol.SOURCE)
                await send(host_c, protocol.SET_SOURCE, kind=protocol.SOURCE_URL,
                           url="https://test.invalid/c", title="C")
                await expect(host_c, protocol.SOURCE)
                await send(old, protocol.JOIN_ROOM, code=b["code"])
                await asyncio.wait_for(entered.wait(), 3)
                peer = app[main.REGISTRY_KEY].peer(credentials["peer_id"])
                # Resume while the previous handler is still in real cleanup.
                new, _, resumed = await join(network, resume=credentials["resume_token"])
                assert resumed["code"] == b["code"]
                await send(new, protocol.JOIN_ROOM, code=c["code"])
                restored = await expect(new, protocol.ROOM)
                await send(new, protocol.DOWNLOAD_REPORT, state=protocol.DOWNLOAD_READY,
                           revision=restored["source"]["revision"], share=1.0)
                await ping(new)
                assert peer.download_state == protocol.DOWNLOAD_READY
                release.set()
                await asyncio.wait_for(finished.wait(), 3)
                await ping(new, 13)
                assert peer.room_code == c["code"]
                assert peer.download_state == protocol.DOWNLOAD_READY, "old JOIN B reset resumed READY in C"
                assert app[main.REGISTRY_KEY].room_of(peer).code == c["code"]
                await old.close()
                await host_b.close()
                await host_c.close()
                await new.close()
        finally:
            release.set()
    asyncio.run(scenario())


def test_resume_room_batch_precedes_blocked_displaced_socket_close(sources, tmp_path, monkeypatch):
    async def scenario():
        main = sources[1]
        app = make_app(main, tmp_path)
        entered, release = asyncio.Event(), asyncio.Event()
        original = web.WebSocketResponse.close
        target = []

        async def held(socket, *args, **kwargs):
            if socket in target:
                entered.set()
                await asyncio.wait_for(release.wait(), 6)
            return await original(socket, *args, **kwargs)

        monkeypatch.setattr(web.WebSocketResponse, "close", held)
        try:
            async with TestClient(TestServer(app)) as network:
                old, welcome, room = await join(network)
                target.append(app[main.SOCKETS_KEY][welcome["peer_id"]])
                new = await network.ws_connect("/ws")
                await send(new, protocol.HELLO, version=protocol.PROTOCOL_VERSION,
                           name="Host", resume_token=welcome["resume_token"])
                assert (await expect(new, protocol.WELCOME))["peer_id"] == welcome["peer_id"]
                await asyncio.wait_for(entered.wait(), 3)
                # Receive ROOM before allowing old close to finish or time out.
                reply = await expect(new, protocol.ROOM, timeout=0.15)
                assert reply["code"] == room["code"]
                release.set()
                await ping(new)
                await old.close()
                await new.close()
        finally:
            release.set()
    asyncio.run(scenario())


def test_held_writer_drops_previous_a_membership_before_same_a_rejoin(sources, tmp_path, monkeypatch):
    async def scenario():
        main = sources[1]
        app = make_app(main, tmp_path)
        entered, release, left = asyncio.Event(), asyncio.Event(), asyncio.Event()
        original_send = web.WebSocketResponse.send_str
        target = []

        async def held(socket, raw, *args, **kwargs):
            if socket in target and protocol.decode(raw).get("seq") == 9876:
                entered.set()
                await asyncio.wait_for(release.wait(), 6)
            return await original_send(socket, raw, *args, **kwargs)

        monkeypatch.setattr(web.WebSocketResponse, "send_str", held)
        deliveries = []
        try:
            async with TestClient(TestServer(app)) as network:
                host, _, snapshot = await join(network)
                guest, welcome, _ = await join(network, snapshot["code"])
                registry = app[main.REGISTRY_KEY]
                peer = registry.peer(welcome["peer_id"])
                room = registry.room_of(peer)
                socket = app[main.SOCKETS_KEY][peer.id]
                target.append(socket)
                original_leave = registry.leave

                def observed_leave(leaving):
                    result = original_leave(leaving)
                    if leaving is peer:
                        left.set()
                    return result

                monkeypatch.setattr(registry, "leave", observed_leave)
                blocker = asyncio.ensure_future(main.send_to(
                    socket, protocol.message(protocol.PONG, seq=9876, t1=0, t2=0, t3=0),
                ))
                deliveries.append(blocker)
                await asyncio.wait_for(entered.wait(), 3)
                deliveries.append(asyncio.ensure_future(main.broadcast(
                    app, room, protocol.message(protocol.SOURCE,
                        url="https://test.invalid/stale-a", revision=1),
                )))
                deliveries.append(asyncio.ensure_future(main.broadcast_queue(
                    app, room, added_for=peer.id, added="abc123def456", added_request_id="abc123",
                )))
                # A marker behind the external broadcast must already be queued.
                await asyncio.sleep(0)
                await send(guest, protocol.LEAVE_ROOM)
                await asyncio.wait_for(left.wait(), 3)
                await send(guest, protocol.JOIN_ROOM, code=room.code)
                await until(lambda: peer.room_code == room.code)
                await ping(host)
                release.set()
                observed = []
                while True:
                    message = await asyncio.wait_for(guest.receive(), 3)
                    assert message.type == WSMsgType.TEXT
                    frame = protocol.decode(message.data)
                    observed.append(frame)
                    if frame["t"] == protocol.ROOM:
                        break
                await asyncio.gather(*deliveries)
                assert not any(f["t"] == protocol.SOURCE for f in observed), observed
                assert not any(f.get("added") == "abc123def456" for f in observed), observed
                assert observed[-1]["code"] == snapshot["code"]
                await ping(guest)
                await guest.close()
                await host.close()
        finally:
            release.set()
            if deliveries:
                await asyncio.gather(*deliveries, return_exceptions=True)
    asyncio.run(scenario())


def test_queue_clear_commits_source_before_cleanup_and_keeps_new_resumed_source(sources, tmp_path, monkeypatch):
    async def scenario():
        main = sources[1]
        app = make_app(main, tmp_path)
        entered, release, finished = asyncio.Event(), asyncio.Event(), asyncio.Event()
        original = main.release_item_media
        target = []
        old_sockets = []
        original_close = web.WebSocketResponse.close

        async def close_after_cleanup(socket, *args, **kwargs):
            if socket in old_sockets and not release.is_set():
                await asyncio.wait_for(release.wait(), 6)
            return await original_close(socket, *args, **kwargs)

        monkeypatch.setattr(web.WebSocketResponse, "close", close_after_cleanup)

        async def held(app_, room, item):
            if item.id in target:
                entered.set()
                await asyncio.wait_for(release.wait(), 6)
                try:
                    await original(app_, room, item)
                finally:
                    finished.set()
            else:
                await original(app_, room, item)

        monkeypatch.setattr(main, "release_item_media", held)
        try:
            async with TestClient(TestServer(app)) as network:
                old, credentials, _snapshot = await join(network)
                old_sockets.append(app[main.SOCKETS_KEY][credentials["peer_id"]])
                peer = app[main.REGISTRY_KEY].peer(credentials["peer_id"])
                room = app[main.REGISTRY_KEY].room_of(peer)
                # A real link SOURCE plus a queued personal item with held disk cleanup.
                await send(old, protocol.QUEUE_ADD, kind=protocol.ITEM_LINK,
                           url="https://test.invalid/old", title="Old")
                await expect(old, protocol.SOURCE)
                await expect(old, protocol.QUEUE)
                await send(old, protocol.QUEUE_ADD, kind=protocol.ITEM_PERSONAL, title="held")
                target.append((await expect(old, protocol.QUEUE))["added"])
                await send(old, protocol.QUEUE_CLEAR_MINE)
                await asyncio.wait_for(entered.wait(), 3)
                committed_before_io = room.source.empty
                new, _, _ = await join(network, resume=credentials["resume_token"])
                await send(new, protocol.SET_SOURCE, kind=protocol.SOURCE_URL,
                           url="https://test.invalid/new", title="New")
                await expect(new, protocol.SOURCE)
                release.set()
                await asyncio.wait_for(finished.wait(), 3)
                await ping(new)
                assert committed_before_io, "user source mutation waited for disk cleanup"
                assert room.source.url == "https://test.invalid/new", "old cleanup erased newer SOURCE"
                await old.close()
                await new.close()
        finally:
            release.set()
    asyncio.run(scenario())


@pytest.mark.parametrize("boundary", ["usage", "sha"])
@pytest.mark.parametrize("remove", ["item", "room"])
def test_http_upload_rechecks_identity_after_real_disk_io(sources, tmp_path, monkeypatch, boundary, remove):
    async def scenario():
        main = sources[1]
        app = make_app(main, tmp_path)
        entered, release = threading.Event(), threading.Event()
        storage = app[main.STORAGE_KEY]
        original = storage.usage_snapshot if boundary == "usage" else main._has_digest

        def held(*args, **kwargs):
            result = original(*args, **kwargs)
            entered.set()
            assert release.wait(6), "disk gate cleanup failed"
            return result

        try:
            async with TestClient(TestServer(app)) as network:
                ws, welcome, _ = await join(network)
                observer = await network.ws_connect("/ws")
                await send(observer, protocol.HELLO, version=protocol.PROTOCOL_VERSION, name="Observer")
                await expect(observer, protocol.WELCOME)
                await send(ws, protocol.QUEUE_ADD, kind=protocol.ITEM_PERSONAL, title="Film")
                item_id = (await expect(ws, protocol.QUEUE))["added"]
                peer = app[main.REGISTRY_KEY].peer(welcome["peer_id"])
                room = app[main.REGISTRY_KEY].room_of(peer)
                body = b"real upload body" * 300
                url = f"/upload?item={item_id}&name=film.mp4"
                headers = {"Authorization": f"Bearer {welcome['upload_token']}",
                           protocol.UPLOAD_LENGTH_HEADER: str(len(body)),
                           protocol.UPLOAD_DIGEST_HEADER: protocol.UPLOAD_DIGEST_PREFIX + hashlib.sha256(body).hexdigest()}
                if boundary == "sha":
                    response = await network.post(url, headers=headers, data=b"")
                    assert response.status == 200, await response.text()
                    await response.read()
                    monkeypatch.setattr(main, "_has_digest", held)
                    pending = asyncio.create_task(network.patch(
                        url, headers={**headers, protocol.UPLOAD_OFFSET_HEADER: "0"}, data=body,
                    ))
                else:
                    monkeypatch.setattr(storage, "usage_snapshot", held)
                    pending = asyncio.create_task(network.post(url, headers=headers, data=b""))
                await until(entered.is_set)
                if remove == "item":
                    await send(ws, protocol.QUEUE_REMOVE, id=item_id)
                    await until(lambda: room.upload_item(item_id) is None)
                else:
                    # Actual logical room invalidation while HTTP I/O is pending.
                    app[main.REGISTRY_KEY].leave(peer)
                    app[main.REGISTRY_KEY]._rooms.pop(room.code)
                await ping(observer)
                release.set()
                response = await asyncio.wait_for(pending, 3)
                payload = await response.json()
                assert response.status == 409, payload
                assert payload["code"] == protocol.UPLOAD_GONE
                assert not app[main.UPLOAD_SESSIONS_KEY]
                assert not list(storage.root.rglob("*.mp4")), "stale upload committed orphan media"
                await ws.close()
                await observer.close()
        finally:
            release.set()
    asyncio.run(scenario())


def test_accepted_http_chunk_survives_one_resume_token_rotation(sources, tmp_path, monkeypatch):
    async def scenario():
        main = sources[1]
        app = make_app(main, tmp_path)
        entered, release = threading.Event(), threading.Event()
        original = main._has_digest

        def held(*args):
            result = original(*args)
            entered.set()
            assert release.wait(6)
            return result

        try:
            async with TestClient(TestServer(app)) as network:
                old, welcome, _ = await join(network)
                await send(old, protocol.QUEUE_ADD, kind=protocol.ITEM_PERSONAL, title="Film")
                item_id = (await expect(old, protocol.QUEUE))["added"]
                body = b"accepted chunk" * 200
                url = f"/upload?item={item_id}&name=film.mp4"
                headers = {"Authorization": f"Bearer {welcome['upload_token']}",
                           protocol.UPLOAD_LENGTH_HEADER: str(len(body)),
                           protocol.UPLOAD_DIGEST_HEADER: protocol.UPLOAD_DIGEST_PREFIX + hashlib.sha256(body).hexdigest()}
                response = await network.post(url, headers=headers, data=b"")
                assert response.status == 200
                await response.read()
                monkeypatch.setattr(main, "_has_digest", held)
                pending = asyncio.create_task(network.patch(
                    url, headers={**headers, protocol.UPLOAD_OFFSET_HEADER: "0"}, data=body,
                ))
                await until(entered.is_set)
                new, rotated, _ = await join(network, resume=welcome["resume_token"])
                assert rotated["upload_token"] != welcome["upload_token"]
                release.set()
                response = await asyncio.wait_for(pending, 3)
                assert response.status == 200, await response.text()
                result = await response.json()
                assert result["offset"] == len(body) and result["url"]
                assert not app[main.UPLOAD_SESSIONS_KEY]
                files = [p for p in app[main.STORAGE_KEY].root.rglob("*") if p.is_file()]
                assert any(p.read_bytes() == body for p in files)
                await ping(new)
                await old.close()
                await new.close()
        finally:
            release.set()
    asyncio.run(scenario())
