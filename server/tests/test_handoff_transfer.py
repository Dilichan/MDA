"""Independent checks for a room moved between Desktop and Gaming processes."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

aiohttp = pytest.importorskip("aiohttp")
from aiohttp.test_utils import TestClient, TestServer  # noqa: E402
from app import protocol  # noqa: E402
from app.main import REGISTRY_KEY, create_app, expire_disconnected  # noqa: E402

pytestmark = pytest.mark.asyncio


async def _send(socket: Any, frame_type: str, **fields: Any) -> None:
    await socket.send_str(protocol.encode(protocol.message(frame_type, **fields)))


async def _expect(socket: Any, kind: str) -> dict[str, Any]:
    while True:
        message = await asyncio.wait_for(socket.receive(), 2)
        assert message.type == aiohttp.WSMsgType.TEXT, message.type
        frame = protocol.decode(message.data)
        if frame["t"] == kind:
            return frame


async def _join(client: TestClient, name: str, code: str = "") -> tuple[Any, dict, dict]:
    socket = await client.ws_connect("/ws")
    await _send(socket, protocol.HELLO, version=protocol.PROTOCOL_VERSION, name=name)
    welcome = await _expect(socket, protocol.WELCOME)
    if code:
        await _send(socket, protocol.JOIN_ROOM, code=code)
    else:
        await _send(socket, protocol.CREATE_ROOM, private=False)
    room = await _expect(socket, protocol.ROOM)
    return socket, welcome, room


async def test_acknowledged_delayed_handoff_keeps_host_source_and_pause(tmp_path):
    app = create_app(
        upload_root=tmp_path / "uploads", public_base="https://test.invalid/watch",
        storage_options={"free_reserve_bytes": 1},
    )
    async with TestClient(TestServer(app)) as client:
        old, welcome, room = await _join(client, "Хозяин")
        guest, _, _ = await _join(client, "Гость", room["code"])
        await _expect(old, protocol.PEER_JOINED)
        await _send(
            old, protocol.SET_SOURCE, kind=protocol.SOURCE_URL,
            url="https://example.invalid/film.mp4", title="Фильм",
        )
        await _expect(old, protocol.SOURCE)
        registry = app[REGISTRY_KEY]
        original = registry.peer(welcome["peer_id"])
        assert original is not None
        active_room = registry.room_of(original)
        assert active_room is not None
        active_room.playback.position = 47.25
        active_room.playback.paused = True
        original.download_state = protocol.DOWNLOAD_PLAYABLE
        original.buffer_intent = active_room.playback.intent

        await _send(old, protocol.HANDOFF_PREPARE)
        assert (await _expect(old, protocol.HANDOFF_READY))["t"] == protocol.HANDOFF_READY
        await old.close()
        await _send(guest, protocol.PING, seq=1, t1=1)
        await _expect(guest, protocol.PONG)
        assert original.disconnected_at is not None
        assert await expire_disconnected(
            app, now=original.disconnected_at + 40, grace_seconds=20
        ) == 0

        moved = await client.ws_connect("/ws")
        await _send(
            moved, protocol.HELLO, version=protocol.PROTOCOL_VERSION,
            name="Хозяин", resume_token=welcome["resume_token"], handoff=True,
        )
        replacement = await _expect(moved, protocol.WELCOME)
        restored = await _expect(moved, protocol.ROOM)
        assert replacement["peer_id"] == welcome["peer_id"]
        assert replacement["resume_token"] != welcome["resume_token"]
        assert restored["code"] == room["code"]
        assert restored["host"] == welcome["peer_id"]
        assert restored["source"]["url"] == "https://example.invalid/film.mp4"
        assert restored["playback"]["paused"] is True
        assert restored["playback"]["position"] == pytest.approx(47.25)
        assert registry.room_of(original) is active_room
        assert original.download_state == protocol.DOWNLOAD_IDLE
        await _send(moved, protocol.CLEAR_SOURCE)
        await _expect(moved, protocol.SOURCE)
        await moved.close()
        await guest.close()


async def test_cancelled_handoff_uses_normal_grace_and_promotes_guest(tmp_path):
    app = create_app(
        upload_root=tmp_path / "uploads", public_base="https://test.invalid/watch",
        storage_options={"free_reserve_bytes": 1},
    )
    async with TestClient(TestServer(app)) as client:
        old, welcome, room = await _join(client, "Хозяин")
        guest, guest_welcome, _ = await _join(client, "Гость", room["code"])
        await _expect(old, protocol.PEER_JOINED)
        await _send(old, protocol.HANDOFF_PREPARE)
        await _expect(old, protocol.HANDOFF_READY)
        await _send(old, protocol.HANDOFF_CANCEL)
        await _send(old, protocol.PING, seq=1, t1=1)
        await _expect(old, protocol.PONG)
        peer = app[REGISTRY_KEY].peer(welcome["peer_id"])
        assert peer is not None and peer.handoff_deadline is None
        await old.close()
        await _send(guest, protocol.PING, seq=2, t1=2)
        await _expect(guest, protocol.PONG)
        assert peer.disconnected_at is not None
        assert await expire_disconnected(
            app, now=peer.disconnected_at + 21, grace_seconds=20
        ) == 1
        left = await _expect(guest, protocol.PEER_LEFT)
        assert left["host"] == guest_welcome["peer_id"]
        await guest.close()


async def test_process_dies_after_welcome_before_room_can_retry_ticket(tmp_path):
    """A handoff ticket must survive a crash before the new process has ROOM."""
    app = create_app(
        upload_root=tmp_path / "uploads", public_base="https://test.invalid/watch",
        storage_options={"free_reserve_bytes": 1},
    )
    async with TestClient(TestServer(app)) as client:
        old, welcome, room = await _join(client, "Хозяин")
        guest, _, _ = await _join(client, "Гость", room["code"])
        await _expect(old, protocol.PEER_JOINED)
        await _send(old, protocol.HANDOFF_PREPARE)
        await _expect(old, protocol.HANDOFF_READY)
        await old.close()
        await _send(guest, protocol.PING, seq=4, t1=4)
        await _expect(guest, protocol.PONG)

        first_attempt = await client.ws_connect("/ws")
        await _send(
            first_attempt, protocol.HELLO, version=protocol.PROTOCOL_VERSION,
            name="Хозяин", resume_token=welcome["resume_token"], handoff=True,
        )
        assert (await _expect(first_attempt, protocol.WELCOME))["peer_id"] == welcome["peer_id"]
        # The process dies before it has processed ROOM or replaced its
        # durable ticket. Its next launch has only the original token.
        await first_attempt.close()
        await _send(guest, protocol.PING, seq=5, t1=5)
        await _expect(guest, protocol.PONG)

        retry = await client.ws_connect("/ws")
        await _send(
            retry, protocol.HELLO, version=protocol.PROTOCOL_VERSION,
            name="Хозяин", resume_token=welcome["resume_token"], handoff=True,
        )
        retried = await _expect(retry, protocol.WELCOME)
        assert retried["peer_id"] == welcome["peer_id"]
        assert (await _expect(retry, protocol.ROOM))["host"] == welcome["peer_id"]
        await retry.close()
        await guest.close()


async def test_network_reconnect_during_handoff_keeps_current_download_readiness(tmp_path):
    """Only a new process invalidates its previous player's READY report."""
    app = create_app(
        upload_root=tmp_path / "uploads", public_base="https://test.invalid/watch",
        storage_options={"free_reserve_bytes": 1},
    )
    async with TestClient(TestServer(app)) as client:
        old, welcome, _ = await _join(client, "Хозяин")
        await _send(old, protocol.HANDOFF_PREPARE)
        await _expect(old, protocol.HANDOFF_READY)
        await old.close()

        moved = await client.ws_connect("/ws")
        await _send(
            moved, protocol.HELLO, version=protocol.PROTOCOL_VERSION,
            name="Хозяин", resume_token=welcome["resume_token"], handoff=True,
        )
        rotated = await _expect(moved, protocol.WELCOME)
        await _expect(moved, protocol.ROOM)
        peer = app[REGISTRY_KEY].peer(welcome["peer_id"])
        assert peer is not None
        peer.download_state = protocol.DOWNLOAD_PLAYABLE
        peer.buffer_intent = 9
        peer.revision = 3
        await moved.close()

        connected_again = await client.ws_connect("/ws")
        await _send(
            connected_again, protocol.HELLO, version=protocol.PROTOCOL_VERSION,
            name="Хозяин", resume_token=rotated["resume_token"],
        )
        latest = await _expect(connected_again, protocol.WELCOME)
        await _expect(connected_again, protocol.ROOM)
        assert latest["peer_id"] == welcome["peer_id"]
        assert peer.download_state == protocol.DOWNLOAD_PLAYABLE
        assert peer.buffer_intent == 9
        assert peer.revision == 3
        await connected_again.close()


async def test_complete_revokes_original_ticket_after_restored_room(tmp_path):
    app = create_app(
        upload_root=tmp_path / "uploads", public_base="https://test.invalid/watch",
        storage_options={"free_reserve_bytes": 1},
    )
    async with TestClient(TestServer(app)) as client:
        old, welcome, room = await _join(client, "Хозяин")
        await _send(old, protocol.HANDOFF_PREPARE)
        await _expect(old, protocol.HANDOFF_READY)
        await old.close()

        moved = await client.ws_connect("/ws")
        await _send(
            moved, protocol.HELLO, version=protocol.PROTOCOL_VERSION,
            name="Хозяин", resume_token=welcome["resume_token"], handoff=True,
        )
        rotated = await _expect(moved, protocol.WELCOME)
        restored = await _expect(moved, protocol.ROOM)
        assert restored["code"] == room["code"]
        registry = app[REGISTRY_KEY]
        assert registry.can_handoff(welcome["resume_token"])
        assert not registry.can_resume(welcome["resume_token"])

        await _send(moved, protocol.HANDOFF_COMPLETE)
        await _send(moved, protocol.PING, seq=6, t1=6)
        await _expect(moved, protocol.PONG)
        assert not registry.can_handoff(welcome["resume_token"])
        assert registry.can_handoff(rotated["resume_token"])

        stale = await client.ws_connect("/ws")
        await _send(
            stale, protocol.HELLO, version=protocol.PROTOCOL_VERSION,
            name="Старый билет", resume_token=welcome["resume_token"],
        )
        rejected = await _expect(stale, protocol.WELCOME)
        assert rejected["peer_id"] != welcome["peer_id"]
        await stale.close()
        await moved.close()


async def test_crash_after_room_and_complete_can_resume_from_updated_ticket(tmp_path):
    """The new durable token remains usable beyond ordinary reconnect grace."""
    app = create_app(
        upload_root=tmp_path / "uploads", public_base="https://test.invalid/watch",
        storage_options={"free_reserve_bytes": 1},
    )
    async with TestClient(TestServer(app)) as client:
        old, welcome, room = await _join(client, "Хозяин")
        guest, _, _ = await _join(client, "Гость", room["code"])
        await _expect(old, protocol.PEER_JOINED)
        await _send(old, protocol.HANDOFF_PREPARE)
        await _expect(old, protocol.HANDOFF_READY)
        await old.close()

        moved = await client.ws_connect("/ws")
        await _send(
            moved, protocol.HELLO, version=protocol.PROTOCOL_VERSION,
            name="Хозяин", resume_token=welcome["resume_token"], handoff=True,
        )
        rotated = await _expect(moved, protocol.WELCOME)
        restored = await _expect(moved, protocol.ROOM)
        assert restored["host"] == welcome["peer_id"]
        # The client atomically replaces its ticket with the WELCOME token,
        # then confirms this step to the server.
        durable_token = rotated["resume_token"]
        await _send(moved, protocol.HANDOFF_COMPLETE)
        await _send(moved, protocol.PING, seq=7, t1=7)
        await _expect(moved, protocol.PONG)
        assert not app[REGISTRY_KEY].can_resume(welcome["resume_token"])
        await moved.close()
        await _send(guest, protocol.PING, seq=8, t1=8)
        await _expect(guest, protocol.PONG)
        peer = app[REGISTRY_KEY].peer(welcome["peer_id"])
        assert peer is not None and peer.disconnected_at is not None
        assert await expire_disconnected(
            app, now=peer.disconnected_at + 40, grace_seconds=20
        ) == 0

        restarted = await client.ws_connect("/ws")
        await _send(
            restarted, protocol.HELLO, version=protocol.PROTOCOL_VERSION,
            name="Хозяин", resume_token=durable_token, handoff=True,
        )
        new_welcome = await _expect(restarted, protocol.WELCOME)
        room_again = await _expect(restarted, protocol.ROOM)
        assert new_welcome["peer_id"] == welcome["peer_id"]
        assert room_again["code"] == room["code"]
        assert room_again["host"] == welcome["peer_id"]
        await restarted.close()
        await guest.close()


async def test_crash_after_saving_rotated_ticket_before_complete_can_retry(tmp_path):
    """A crash between durable save and COMPLETE can use the new token."""
    app = create_app(
        upload_root=tmp_path / "uploads", public_base="https://test.invalid/watch",
        storage_options={"free_reserve_bytes": 1},
    )
    async with TestClient(TestServer(app)) as client:
        old, welcome, room = await _join(client, "Хозяин")
        guest, _, _ = await _join(client, "Гость", room["code"])
        await _expect(old, protocol.PEER_JOINED)
        await _send(old, protocol.HANDOFF_PREPARE)
        await _expect(old, protocol.HANDOFF_READY)
        await old.close()

        moved = await client.ws_connect("/ws")
        await _send(
            moved, protocol.HELLO, version=protocol.PROTOCOL_VERSION,
            name="Хозяин", resume_token=welcome["resume_token"], handoff=True,
        )
        rotated = await _expect(moved, protocol.WELCOME)
        await _expect(moved, protocol.ROOM)
        registry = app[REGISTRY_KEY]
        assert registry.can_handoff(rotated["resume_token"])
        # The client saved the rotated token, then died before sending COMPLETE.
        await moved.close()
        await _send(guest, protocol.PING, seq=9, t1=9)
        await _expect(guest, protocol.PONG)

        retry = await client.ws_connect("/ws")
        await _send(
            retry, protocol.HELLO, version=protocol.PROTOCOL_VERSION,
            name="Хозяин", resume_token=rotated["resume_token"], handoff=True,
        )
        renewed = await _expect(retry, protocol.WELCOME)
        restored = await _expect(retry, protocol.ROOM)
        assert renewed["peer_id"] == welcome["peer_id"]
        assert restored["code"] == room["code"]
        assert restored["host"] == welcome["peer_id"]
        await _send(retry, protocol.HANDOFF_COMPLETE)
        await _send(retry, protocol.PING, seq=10, t1=10)
        await _expect(retry, protocol.PONG)
        assert not registry.can_handoff(welcome["resume_token"])
        assert not registry.can_handoff(rotated["resume_token"])
        assert registry.can_handoff(renewed["resume_token"])
        await retry.close()
        await guest.close()


async def test_pending_backup_token_expires_even_while_new_transport_is_live(tmp_path):
    app = create_app(
        upload_root=tmp_path / "uploads", public_base="https://test.invalid/watch",
        storage_options={"free_reserve_bytes": 1},
    )
    async with TestClient(TestServer(app)) as client:
        old, welcome, _ = await _join(client, "Хозяин")
        await _send(old, protocol.HANDOFF_PREPARE)
        await _expect(old, protocol.HANDOFF_READY)
        await old.close()
        moved = await client.ws_connect("/ws")
        await _send(
            moved, protocol.HELLO, version=protocol.PROTOCOL_VERSION,
            name="Хозяин", resume_token=welcome["resume_token"], handoff=True,
        )
        await _expect(moved, protocol.WELCOME)
        await _expect(moved, protocol.ROOM)
        registry = app[REGISTRY_KEY]
        peer = registry.peer(welcome["peer_id"])
        assert peer is not None and peer.handoff_deadline is not None
        assert registry.can_handoff(welcome["resume_token"])
        assert not registry.can_handoff(
            welcome["resume_token"], now=peer.handoff_deadline + 1
        )
        await moved.close()


async def test_prepare_requires_room_and_expired_token_cannot_steal_host(tmp_path):
    app = create_app(
        upload_root=tmp_path / "uploads", public_base="https://test.invalid/watch",
        storage_options={"free_reserve_bytes": 1},
    )
    async with TestClient(TestServer(app)) as client:
        stranger = await client.ws_connect("/ws")
        await _send(stranger, protocol.HELLO, version=protocol.PROTOCOL_VERSION, name="Пустой")
        await _expect(stranger, protocol.WELCOME)
        await _send(stranger, protocol.HANDOFF_PREPARE)
        assert (await _expect(stranger, protocol.ERROR))["code"] == protocol.ERR_NOT_IN_ROOM
        await stranger.close()

        old, welcome, room = await _join(client, "Хозяин")
        guest, guest_welcome, _ = await _join(client, "Гость", room["code"])
        await _expect(old, protocol.PEER_JOINED)
        await _send(old, protocol.HANDOFF_PREPARE)
        await _expect(old, protocol.HANDOFF_READY)
        await old.close()
        await _send(guest, protocol.PING, seq=3, t1=3)
        await _expect(guest, protocol.PONG)
        original = app[REGISTRY_KEY].peer(welcome["peer_id"])
        assert original is not None and original.handoff_deadline is not None
        assert await expire_disconnected(
            app, now=original.handoff_deadline + 1, grace_seconds=20
        ) == 1
        newcomer = await client.ws_connect("/ws")
        await _send(
            newcomer, protocol.HELLO, version=protocol.PROTOCOL_VERSION,
            name="Опоздавший", resume_token=welcome["resume_token"],
        )
        fresh = await _expect(newcomer, protocol.WELCOME)
        assert fresh["peer_id"] != welcome["peer_id"]
        assert app[REGISTRY_KEY].room_of(app[REGISTRY_KEY].peer(fresh["peer_id"])) is None
        assert app[REGISTRY_KEY].room_of(app[REGISTRY_KEY].peer(guest_welcome["peer_id"])).host_id == guest_welcome["peer_id"]
        await newcomer.close()
        await guest.close()
