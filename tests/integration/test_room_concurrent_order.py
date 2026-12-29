"""Two real WebSocket peers keep enough ordering data during concurrent commands."""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path
from typing import Any

import pytest

aiohttp = pytest.importorskip("aiohttp")
from aiohttp.test_utils import TestClient, TestServer  # noqa: E402

from mediadl.watch import protocol  # noqa: E402


async def _send(socket: Any, message_type: str, /, **fields: Any) -> None:
    await socket.send_str(protocol.encode(protocol.message(message_type, **fields)))


async def _until(socket: Any, kind: str) -> dict[str, Any]:
    while True:
        response = await asyncio.wait_for(socket.receive(), 3)
        assert response.type == aiohttp.WSMsgType.TEXT
        frame = protocol.decode(response.data)
        if frame["t"] == kind:
            return frame


def test_two_peers_control_while_host_switches_source(tmp_path) -> None:
    asyncio.run(_two_peers_control_while_host_switches_source(tmp_path))


async def _two_peers_control_while_host_switches_source(tmp_path) -> None:
    server_root = Path(__file__).resolve().parents[2] / "server"
    if str(server_root) not in sys.path:
        sys.path.insert(0, str(server_root))
    from app.main import create_app

    app = create_app(
        upload_root=tmp_path / "uploads",
        public_base="https://test.invalid/watch",
        storage_options={"free_reserve_bytes": 1},
    )
    async with TestClient(TestServer(app)) as network:
        async with await network.ws_connect("/ws") as host:
            async with await network.ws_connect("/ws") as guest:
                for socket, name in ((host, "Host"), (guest, "Guest")):
                    await _send(socket, protocol.HELLO,
                                version=protocol.PROTOCOL_VERSION, name=name)
                    await _until(socket, protocol.WELCOME)
                await _send(host, protocol.CREATE_ROOM, private=False)
                room = await _until(host, protocol.ROOM)
                await _send(guest, protocol.JOIN_ROOM, code=room["code"])
                joined = await _until(guest, protocol.ROOM)
                assert joined["code"] == room["code"]
                guest_id = (await _until(host, protocol.PEER_JOINED))["peer"]["id"]
                await _send(host, protocol.CONTROL_RIGHT, peer=guest_id, allowed=True)
                await _until(guest, protocol.PEERS_STATE)

                await _send(host, protocol.SET_SOURCE, kind=protocol.SOURCE_URL,
                            url="https://media.example.invalid/one.mp4", title="One")
                first = await _until(host, protocol.SOURCE)
                await _until(guest, protocol.SOURCE)
                assert first["revision"] == 1
                assert first["playback"]["revision"] > 0

                await asyncio.gather(
                    _send(host, protocol.CONTROL, action=protocol.PAUSE, position=2.0),
                    _send(guest, protocol.CONTROL, action=protocol.SEEK, position=7.0),
                )
                host_controls = [await _until(host, protocol.PLAYBACK) for _ in range(2)]
                guest_controls = [await _until(guest, protocol.PLAYBACK) for _ in range(2)]
                assert {frame["revision"] for frame in host_controls} == {
                    frame["revision"] for frame in guest_controls
                }
                assert len({frame["revision"] for frame in host_controls}) == 2
                assert all(frame["source_revision"] == 1 for frame in host_controls)

                await asyncio.gather(
                    _send(host, protocol.SET_SOURCE, kind=protocol.SOURCE_URL,
                          url="https://media.example.invalid/two.mp4", title="Two"),
                    _send(guest, protocol.CONTROL, action=protocol.PAUSE, position=9.0),
                )
                # SOURCE and PLAYBACK may reach the two sockets in either order.
                for socket in (host, guest):
                    observed: dict[str, dict[str, Any]] = {}
                    while len(observed) < 2:
                        response = await asyncio.wait_for(socket.receive(), 3)
                        assert response.type == aiohttp.WSMsgType.TEXT
                        frame = protocol.decode(response.data)
                        if frame["t"] in {protocol.SOURCE, protocol.PLAYBACK}:
                            observed[frame["t"]] = frame
                    assert observed[protocol.SOURCE]["revision"] == 2
                    assert observed[protocol.SOURCE]["playback"]["revision"] > max(
                        frame["revision"] for frame in host_controls
                    )
                    assert observed[protocol.PLAYBACK]["source_revision"] in {1, 2}
