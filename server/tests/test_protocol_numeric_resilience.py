"""Admitted individual reports must remain valid when combined for ten peers."""

from __future__ import annotations

import asyncio

import pytest
import pytest_asyncio
from aiohttp import WSMsgType
from aiohttp.test_utils import TestClient, TestServer
from app import main, protocol
from app.rooms import RoomError

pytestmark = pytest.mark.asyncio


class Socket:
    def __init__(self):
        self.closed = False
        self.frames = []

    async def send_str(self, raw):
        self.frames.append(raw)

    async def close(self, **_kwargs):
        self.closed = True


@pytest_asyncio.fixture
async def crowded_room(tmp_path):
    app = main.create_app(
        upload_root=tmp_path / "uploads", public_base="https://example.invalid",
        storage_options={"free_reserve_bytes": 1},
    )
    registry = app[main.REGISTRY_KEY]
    contexts = [main.Connection(app, Socket()) for _ in range(protocol.MAX_ROOM_MEMBERS)]
    for context in contexts:
        registry.add_peer(context.peer)
        app[main.SOCKETS_KEY][context.peer.id] = context.socket
    room = registry.create(contexts[0].peer)
    for context in contexts[1:]:
        registry.join(room.code, context.peer)
    room.set_source(protocol.SOURCE_URL, "https://example.invalid/clip.mp4", "Clip")
    try:
        yield app, registry, room, contexts
    finally:
        await main.close_sockets(app)
        await main.stop_background(app)


async def test_ten_admissible_reports_cannot_create_an_oversized_peers_frame(crowded_room):
    _app, registry, room, contexts = crowded_room
    enormous = int("9" * 3000)
    for context in contexts:
        frame = protocol.message(
            protocol.DOWNLOAD_REPORT, revision=room.source.revision,
            state=protocol.DOWNLOAD_RUNNING, share=0.25,
            bytes=enormous, total=enormous, speed=enormous,
        )
        assert len(protocol.encode(frame).encode("utf-8")) < protocol.MAX_MESSAGE_BYTES
        try:
            await main.handle_download_report(context, frame)
        except RoomError as error:
            assert error.code == protocol.ERR_BAD_MESSAGE
    combined = protocol.encode(main.peers_state_message(room, registry.peers_of(room)))
    assert len(combined.encode("utf-8")) <= protocol.MAX_MESSAGE_BYTES
    assert protocol.decode(combined)["t"] == protocol.PEERS_STATE
    assert all(
        0 <= count <= (1 << 63) - 1
        for context in contexts
        for count in (context.peer.download_bytes, context.peer.download_total,
                      context.peer.download_speed)
    )


async def expect(socket, kind):
    async def receive():
        while True:
            frame = await socket.receive()
            assert frame.type == WSMsgType.TEXT, f"server closed instead of rejecting: {frame.type}"
            data = protocol.decode(frame.data)
            if data["t"] == kind:
                return data
    return await asyncio.wait_for(receive(), 3)


async def test_nonfinite_queue_position_is_rejected_without_breaking_real_websocket(tmp_path):
    app = main.create_app(upload_root=tmp_path / "uploads", public_base="https://example.invalid")
    async with TestClient(TestServer(app)) as client, client.ws_connect("/ws") as socket:
        await socket.send_str(protocol.encode(protocol.message(
            protocol.HELLO, name="Host", version=protocol.PROTOCOL_VERSION,
        )))
        await expect(socket, protocol.WELCOME)
        await socket.send_str(protocol.encode(protocol.message(protocol.CREATE_ROOM, private=False)))
        await expect(socket, protocol.ROOM)
        # Valid JSON exponent becomes infinity in Python's JSON decoder.
        await socket.send_str('{"t":"queue_move","id":"abcdef","to":1e400}')
        rejected = await expect(socket, protocol.ERROR)
        assert rejected["code"] == protocol.ERR_BAD_MESSAGE
        await socket.send_str(protocol.encode(protocol.message(protocol.PING, seq=1, t1=1000)))
        assert (await expect(socket, protocol.PONG))["seq"] == 1
