"""The room limit is a shared wire contract, not just a UI constant."""

import asyncio

import pytest
from app import protocol
from app.rooms import RoomError


def _full_room(registry, make_peer):
    peers = [make_peer("😀" * protocol.MAX_NAME_LENGTH) for _ in range(10)]
    room = registry.create(peers[0])
    for peer in peers[1:]:
        assert registry.join(room.code, peer) is room
    return room, peers


def test_tenth_participant_joins_and_eleventh_is_refused(registry, make_peer):
    assert protocol.MAX_ROOM_MEMBERS == 10
    room, peers = _full_room(registry, make_peer)
    assert room.full
    assert room.member_ids == [peer.id for peer in peers]

    extra = make_peer("Одиннадцатый")
    with pytest.raises(RoomError) as rejected:
        registry.join(room.code, extra)
    assert rejected.value.code == protocol.ERR_ROOM_FULL
    assert room.member_ids == [peer.id for peer in peers]
    assert extra.room_code != room.code


def test_full_room_frames_fit_and_serve_all_ten(registry, make_peer):
    assert protocol.MAX_ROOM_MEMBERS == 10
    room, peers = _full_room(registry, make_peer)
    by_id = {peer.id: peer for peer in peers}
    title = "😀" * protocol.MAX_TITLE_LENGTH
    for index in range(protocol.MAX_QUEUE_ITEMS):
        owner = peers[0] if index < protocol.MAX_QUEUE_PER_PEER else peers[1]
        room.add_item(owner.id, protocol.ITEM_LINK, title, url="https://example.invalid/v")
    room.set_source(
        protocol.ITEM_LINK,
        "https://example.invalid/" + "a" * (protocol.MAX_URL_LENGTH - 24),
        title,
    )

    frames = (
        protocol.message(protocol.ROOM, **room.payload(by_id, for_peer=peers[0].id)),
        protocol.message(protocol.QUEUE, items=room.queue_payload(by_id)),
        protocol.message(
            protocol.PEERS_STATE,
            peers=[room.peer_state(peer, set()) for peer in peers],
        ),
    )
    for frame in frames:
        raw = protocol.encode(frame).encode("utf-8")
        assert len(raw) <= protocol.MAX_MESSAGE_BYTES
        received = protocol.decode(raw)
        assert received["t"] == frame["t"]
        if frame["t"] == protocol.ROOM:
            assert [member["id"] for member in received["members"]] == [
                peer.id for peer in peers
            ]
            assert len(received["queue"]) == protocol.MAX_QUEUE_ITEMS
        elif frame["t"] == protocol.PEERS_STATE:
            assert len(received["peers"]) == 10
        else:
            assert len(received["items"]) == protocol.MAX_QUEUE_ITEMS


@pytest.mark.asyncio
async def test_public_discovery_reports_ten_of_ten_and_websocket_rejects_eleventh(
    tmp_path,
):
    aiohttp = pytest.importorskip("aiohttp")
    from aiohttp.test_utils import TestClient, TestServer
    from app.main import create_app

    async with TestClient(TestServer(create_app(
        upload_root=tmp_path / "uploads",
        public_base="https://test.invalid/watch",
        storage_options={"free_reserve_bytes": 1},
    ))) as client:
        async def enter(name, *, code=""):
            socket = await client.ws_connect("/ws")
            await socket.send_str(protocol.encode(protocol.message(
                protocol.HELLO, version=protocol.PROTOCOL_VERSION, name=name,
            )))
            welcome = protocol.decode((await socket.receive()).data)
            assert welcome["t"] == protocol.WELCOME
            await socket.send_str(protocol.encode(protocol.message(
                protocol.JOIN_ROOM if code else protocol.CREATE_ROOM,
                **({"code": code} if code else {"private": False}),
            )))
            while True:
                incoming = await asyncio.wait_for(socket.receive(), 5)
                assert incoming.type == aiohttp.WSMsgType.TEXT
                frame = protocol.decode(incoming.data)
                if frame["t"] in (protocol.ROOM, protocol.ERROR):
                    return socket, frame

        sockets = []
        host_socket, first = await enter("Host")
        sockets.append(host_socket)
        assert first["t"] == protocol.ROOM
        code = first["code"]
        for index in range(1, 10):
            socket, joined = await enter(f"Guest {index}", code=code)
            sockets.append(socket)
            assert joined["t"] == protocol.ROOM
            assert len(joined["members"]) == index + 1

        health = await (await client.get("/healthz")).json()
        assert health["public_rooms"][0]["code"] == code
        assert health["public_rooms"][0]["participants"] == 10
        assert health["public_rooms"][0]["max_participants"] == 10
        assert health["peers"] == 10

        extra_socket, rejected = await enter("Eleventh", code=code)
        sockets.append(extra_socket)
        assert rejected["t"] == protocol.ERROR
        assert rejected["code"] == protocol.ERR_ROOM_FULL
        assert (await (await client.get("/healthz")).json())["peers"] == 10
        for socket in sockets:
            await socket.close()
