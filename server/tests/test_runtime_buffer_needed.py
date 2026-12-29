"""An underbuffered member requests a shared barrier, never a new playback position."""

from __future__ import annotations

import asyncio

import pytest
from app import protocol

from .test_download_report_coalescing import room_factory, target, wire_client  # noqa: F401

pytestmark = pytest.mark.asyncio

BUFFER_NEEDED = "buffer_needed"


def playing(room_factory, monkeypatch, count=3):  # noqa: F811
    h = room_factory(count)
    h.room.playback.position = 10.0
    h.room.playback.at_ms = 1000
    h.room.playback.at_mono_ms = 0
    h.room.playback.paused = False
    h.room.playback.pending = False
    h.room.playback.auto_resume = False
    for index, context in enumerate(h.contexts):
        context.peer.download_state = protocol.DOWNLOAD_READY if index == 0 else protocol.DOWNLOAD_PLAYABLE
        context.peer.buffer_intent = h.room.playback.intent
        context.peer.position = 5000.0
    monkeypatch.setattr(h.target, "server_time_ms", lambda: 2000)
    return h


def request(h, **extra):
    return protocol.message(
        BUFFER_NEEDED,
        **{"revision": h.room.source.revision, "intent": h.room.playback.intent, **extra},
    )


async def test_guest_requests_immediate_shared_hold_at_authoritative_position(
    room_factory, monkeypatch,  # noqa: F811
):
    h = playing(room_factory, monkeypatch)
    previous = h.room.playback.intent
    assert not h.room.can_control(h.contexts[1].peer)
    await asyncio.wait_for(h.contexts[1].dispatch_decoded(request(h, position=999999.0)), 0.2)
    assert h.room.playback.pending and h.room.playback.paused, "playing peers must wait together"
    assert h.room.playback.auto_resume and h.room.playback.intent == previous + 1
    assert h.room.playback.position == pytest.approx(11.0), "use elapsed authoritative anchor, never guest position"
    for socket in h.sockets:
        pauses = socket.decoded(protocol.PLAYBACK)
        assert len(pauses) == 1 and pauses[0]["action"] == protocol.PAUSE
        assert pauses[0]["intent"] == previous + 1 and pauses[0]["position"] == pytest.approx(11.0)
        assert pauses[0]["source_revision"] == h.room.source.revision
        assert socket.decoded(protocol.ERROR) == []
    assert h.contexts[0].peer.download_state == protocol.DOWNLOAD_READY
    assert h.contexts[0].peer.buffer_intent == previous + 1
    assert all(context.peer.download_state == protocol.DOWNLOAD_RUNNING for context in h.contexts[1:])
    assert {p.id for p in h.room.waiting_for_buffer(h.registry.peers_of(h.room))} == {
        context.peer.id for context in h.contexts[1:]
    }


async def test_old_window_does_not_release_new_hold_but_current_windows_restart_once(
    room_factory, monkeypatch,  # noqa: F811
):
    h = playing(room_factory, monkeypatch)
    old_intent = h.room.playback.intent
    await h.contexts[1].dispatch_decoded(request(h))
    current = h.room.playback.intent
    assert current == old_intent + 1
    for index in (1, 2):
        await h.send(index, 40, state=protocol.DOWNLOAD_PLAYABLE, intent=old_intent)
    assert h.room.playback.pending
    assert not [frame for frame in h.sockets[0].decoded(protocol.PLAYBACK) if frame["action"] == protocol.PLAY]
    await h.send(1, 41, state=protocol.DOWNLOAD_PLAYABLE)
    assert h.room.playback.pending
    await h.send(2, 42, state=protocol.DOWNLOAD_PLAYABLE)
    await h.send(2, 42, state=protocol.DOWNLOAD_PLAYABLE)
    assert not h.room.playback.pending and not h.room.playback.paused
    for socket in h.sockets:
        starts = [frame for frame in socket.decoded(protocol.PLAYBACK) if frame["action"] == protocol.PLAY]
        assert len(starts) == 1 and starts[0]["by"] == ""
        assert starts[0]["intent"] == current and starts[0]["position"] == pytest.approx(11.0)


@pytest.mark.parametrize("reason", ["empty", "paused", "pending", "old_source", "old_intent", "skipped", "ready"])
async def test_inapplicable_buffer_request_does_not_change_room_or_emit_frames(
    room_factory, monkeypatch, reason,  # noqa: F811
):
    h = playing(room_factory, monkeypatch)
    fields = {}
    if reason == "empty":
        h.room.clear_source()
    elif reason == "paused":
        h.room.playback.paused = True
    elif reason == "pending":
        h.room.playback.pending = True
    elif reason == "old_source":
        fields["revision"] = h.room.source.revision - 1
    elif reason == "old_intent":
        fields["intent"] = h.room.playback.intent - 1
    elif reason == "skipped":
        h.room.buffer_skipped.add(h.contexts[1].peer.id)
    else:
        h.contexts[1].peer.download_state = protocol.DOWNLOAD_READY
    before = h.room.playback.payload()
    peers = [(c.peer.download_state, c.peer.buffer_intent) for c in h.contexts]
    await h.contexts[1].dispatch_decoded(request(h, **fields))
    assert h.room.playback.payload() == before
    assert [(c.peer.download_state, c.peer.buffer_intent) for c in h.contexts] == peers
    assert all(socket.frames == [] for socket in h.sockets)


async def test_guest_cannot_seek_and_user_pause_cancels_runtime_auto_restart(
    room_factory, monkeypatch,  # noqa: F811
):
    h = playing(room_factory, monkeypatch)
    guest = h.contexts[1]
    await guest.dispatch_decoded(protocol.message(protocol.CONTROL, action=protocol.SEEK, position=9999.0))
    assert h.sockets[1].decoded(protocol.ERROR)[-1]["code"] == protocol.ERR_NOT_HOST
    assert not h.room.playback.pending and h.room.playback.position == 10.0
    # Numeric progress is already dirty when the urgent request arrives.
    old_intent = h.room.playback.intent
    await h.send(1, 3, state=protocol.DOWNLOAD_PLAYABLE)
    await guest.dispatch_decoded(request(h))
    assert h.room.playback.pending
    current = h.room.playback.intent
    assert current == old_intent + 1
    await guest.dispatch_decoded(request(h, intent=old_intent))
    await guest.dispatch_decoded(request(h))
    assert h.room.playback.intent == current
    await h.contexts[0].dispatch_decoded(protocol.message(protocol.CONTROL, action=protocol.PAUSE, position=9999.0))
    assert not h.room.playback.auto_resume and h.room.playback.position == pytest.approx(11.0)
    for index in (1, 2):
        await h.send(index, 4, state=protocol.DOWNLOAD_PLAYABLE)
    assert h.room.playback.pending and h.room.playback.paused
    assert not [frame for frame in h.sockets[0].decoded(protocol.PLAYBACK) if frame["action"] == protocol.PLAY]
    await h.contexts[0].dispatch_decoded(protocol.message(protocol.CONTROL, action=protocol.PLAY, position=9999.0))
    assert not h.room.playback.pending and not h.room.playback.paused
    assert h.room.playback.position == pytest.approx(11.0)
    await asyncio.sleep(0.58)
    latest = h.sockets[0].decoded()[-1]
    assert all(p["bufferIntent"] == current for p in latest["peers"])
    assert all(p["downloadBytes"] != 3 for p in latest["peers"]), "superseded numeric snapshot returned"


async def test_new_source_rejects_late_buffer_request_and_old_full_ready(
    room_factory, monkeypatch,  # noqa: F811
):
    h = playing(room_factory, monkeypatch)
    old_revision = h.room.source.revision
    await h.contexts[1].dispatch_decoded(request(h))
    old_intent = h.room.playback.intent
    await h.contexts[0].dispatch_decoded(protocol.message(
        protocol.SET_SOURCE, kind=protocol.SOURCE_URL, url="https://example.invalid/new.mp4",
    ))
    assert h.room.source.revision > old_revision
    before = h.room.playback.payload()
    for context in h.contexts:
        await context.dispatch_decoded(protocol.message(
            BUFFER_NEEDED, revision=old_revision, intent=old_intent,
        ))
        await context.dispatch_decoded(protocol.message(
            protocol.DOWNLOAD_REPORT, state=protocol.DOWNLOAD_READY, share=1.0,
            revision=old_revision, intent=old_intent,
        ))
    assert h.room.playback.payload() == before
    assert h.room.playback.paused and not h.room.playback.auto_resume
    assert all(c.peer.download_state == protocol.DOWNLOAD_IDLE for c in h.contexts)


async def test_live_runtime_hold_with_numeric_progress_user_pause_disconnect_and_new_source(
    target, wire_client, tmp_path, monkeypatch,  # noqa: F811
):
    from aiohttp import web
    from aiohttp.test_utils import TestClient, TestServer

    wire = []
    original = web.WebSocketResponse.send_str

    async def observe(socket, raw, compress=None):
        wire.append(protocol.decode(raw))
        return await original(socket, raw, compress=compress)

    monkeypatch.setattr(web.WebSocketResponse, "send_str", observe)
    monkeypatch.setattr(target, "STATE_BROADCAST_SECONDS", 10)
    app = target.create_app(upload_root=tmp_path / "uploads", storage_options={"free_reserve_bytes": 1})
    before = set(asyncio.all_tasks())
    async with TestClient(TestServer(app)) as client:
        people = []
        try:
            for name in ("Host", "Underbuffered", "Watching"):
                person = wire_client(await client.ws_connect("/ws"))
                people.append(person)
                await person.hello(name)
            host, guest, watcher = people
            code = await host.create_room()
            await guest.join_room(code)
            await watcher.join_room(code)
            await host.send(protocol.SET_SOURCE, kind=protocol.SOURCE_URL,
                            url="https://example.invalid/runtime.mp4")
            source = await host.expect(protocol.SOURCE)
            registry = app[target.REGISTRY_KEY]
            room = registry.room_of(registry.peer(host.peer_id))
            assert room is not None
            first_intent = room.playback.intent

            async def report(person, state, intent, revision=None, count=100):
                await person.send(
                    protocol.DOWNLOAD_REPORT, state=state, share=0.3,
                    bytes=count, total=1000, speed=20,
                    revision=source["revision"] if revision is None else revision, intent=intent,
                )
                await person.settle()

            await report(host, protocol.DOWNLOAD_READY, first_intent)
            await report(guest, protocol.DOWNLOAD_PLAYABLE, first_intent)
            await report(watcher, protocol.DOWNLOAD_PLAYABLE, first_intent)
            await host.send(protocol.CONTROL, action=protocol.PLAY, position=0.0)
            await host.settle()
            assert not room.playback.pending and not room.playback.paused
            # Same canonical state creates only dirty numeric progress.
            await report(guest, protocol.DOWNLOAD_PLAYABLE, first_intent, count=101)
            checkpoint = len(wire)
            await guest.send(BUFFER_NEEDED, revision=source["revision"], intent=first_intent, position=999999.0)
            await guest.settle()
            current = room.playback.intent
            assert room.playback.pending and current == first_intent + 1
            assert 0.0 <= room.playback.position < 10.0
            assert not room.can_control(registry.peer(guest.peer_id))
            await host.send(protocol.CONTROL, action=protocol.PAUSE, position=999999.0)
            await host.settle()
            assert not room.playback.auto_resume
            old_id, token = guest.peer_id, guest.resume_token
            await guest.socket.close()

            async def disconnected():
                while registry.peer(old_id).disconnected_at is None:
                    await asyncio.sleep(0.005)

            await asyncio.wait_for(disconnected(), 2)
            await report(watcher, protocol.DOWNLOAD_PLAYABLE, current)
            assert room.playback.pending
            returning = wire_client(await client.ws_connect("/ws"))
            people.append(returning)
            await returning.hello("Underbuffered", resume_token=token)
            restored = await returning.expect(protocol.ROOM)
            assert returning.peer_id == old_id and restored["playback"]["intent"] == current
            await report(returning, protocol.DOWNLOAD_PLAYABLE, first_intent)
            assert room.playback.pending
            await report(returning, protocol.DOWNLOAD_PLAYABLE, current, count=102)
            assert room.playback.pending and room.playback.paused
            assert not [frame for frame in wire[checkpoint:] if frame["t"] == protocol.PLAYBACK
                        and frame.get("action") == protocol.PLAY]
            await host.send(protocol.CONTROL, action=protocol.PLAY, position=999999.0)
            await host.settle()
            assert not room.playback.pending and not room.playback.paused
            await asyncio.sleep(0.58)
            starts = [frame for frame in wire[checkpoint:] if frame["t"] == protocol.PLAYBACK
                      and frame.get("action") == protocol.PLAY and frame.get("by") == ""]
            assert len(starts) == 3 and {frame["intent"] for frame in starts} == {current}
            latest = next(frame for frame in reversed(wire) if frame["t"] == protocol.PEERS_STATE)
            assert all(peer["bufferIntent"] == current for peer in latest["peers"])
            await host.send(protocol.SET_SOURCE, kind=protocol.SOURCE_URL,
                            url="https://example.invalid/replacement.mp4")
            replacement = await host.expect(protocol.SOURCE)
            assert replacement["revision"] > source["revision"]
            state = room.playback.payload()
            await returning.send(BUFFER_NEEDED, revision=source["revision"], intent=current)
            await report(returning, protocol.DOWNLOAD_READY, current, revision=source["revision"])
            assert room.playback.payload() == state and not room.playback.auto_resume
            assert all(peer.download_state == protocol.DOWNLOAD_IDLE for peer in registry.peers_of(room))
        finally:
            await asyncio.gather(*(person.socket.close() for person in people))
    await asyncio.sleep(0)
    assert not [task for task in asyncio.all_tasks() - before if not task.done()]
