"""Explicit continuation has one barrier, scoped authority and atomic admission.

These are the same behavioral cases on immutable 73eafc1 and on the fix.
Socket gates model a writer that accepted a frame but has not drained it.
"""

from __future__ import annotations

import asyncio

import pytest
from app import protocol

from .test_download_report_coalescing import room_factory, target  # noqa: F401

pytestmark = pytest.mark.asyncio


def prepared(room_factory, *, count=3, absent=1, handoff=False):  # noqa: F811
    h = room_factory(count)
    h.room.playback.position = 123.0
    h.room.playback.pending = False
    h.room.playback.paused = False
    h.room.playback.auto_resume = False
    for context in h.contexts:
        context.peer.download_state = protocol.DOWNLOAD_READY
        context.peer.buffer_intent = h.room.playback.intent
    gone = h.contexts[absent]
    if handoff:
        assert h.registry.prepare_handoff(gone.peer)
    else:
        h.app[h.target.SOCKETS_KEY].pop(gone.peer.id)
        h.registry.detach(gone.peer.id)
    assert h.target.hold_for_return_frame(h.room, h.registry, gone.peer) is not None
    return h


def request(h, *, start=True, **changes):
    return protocol.message(protocol.BUFFER_OVERRIDE, **{
        "room": h.room.code, "source_revision": h.room.source.revision,
        "revision": h.room.playback.revision, "intent": h.room.playback.intent,
        "start": start, **changes,
    })


def starts(h, index=0):
    return [frame for frame in h.sockets[index].decoded(protocol.PLAYBACK)
            if frame["paused"] is False]


@pytest.mark.parametrize("handoff", [False, True], ids=["disconnected", "handoff"])
async def test_host_explicitly_continues_without_reclassifying_absent_download(
    room_factory, handoff,  # noqa: F811
):
    h = prepared(room_factory, handoff=handoff)
    gone = h.contexts[1].peer
    before = (gone.download_state, gone.download_bytes, gone.download_share)
    code, host_id, intent = h.room.code, h.room.host_id, h.room.playback.intent
    await h.contexts[0].dispatch_decoded(request(h))
    assert not h.room.playback.paused and not h.room.playback.pending
    assert not h.room.playback.auto_resume
    assert h.room.playback.start_at_mono_ms > 0
    assert h.room.playback.intent == intent
    assert h.room.code == code and h.room.host_id == host_id
    assert h.room.buffer_skipped == {gone.id}
    assert (gone.download_state, gone.download_bytes, gone.download_share) == before
    assert len(starts(h)) == 1


@pytest.mark.parametrize("handoff", [False, True], ids=["sleeping-host", "host-handoff"])
@pytest.mark.parametrize("ready", [protocol.DOWNLOAD_READY, protocol.DOWNLOAD_PLAYABLE])
async def test_ready_guest_can_continue_absent_host_without_acquiring_control(
    room_factory, handoff, ready,  # noqa: F811
):
    h = prepared(room_factory, absent=0, handoff=handoff)
    guest = h.contexts[1]
    guest.peer.download_state = ready
    guest.peer.buffer_intent = h.room.playback.intent
    host_id, controls = h.room.host_id, [c.peer.can_control for c in h.contexts]
    await guest.dispatch_decoded(request(h))
    assert not h.room.playback.paused, "a ready remaining guest has no way to continue"
    assert h.room.host_id == host_id and [c.peer.can_control for c in h.contexts] == controls
    assert len(starts(h, 1)) == 1
    assert h.sockets[1].decoded(protocol.ERROR) == []
    await guest.dispatch_decoded(protocol.message(protocol.CONTROL, action=protocol.SEEK, position=999))
    assert h.sockets[1].decoded(protocol.ERROR)[-1]["code"] == protocol.ERR_NOT_HOST
    assert h.room.playback.position != 999


@pytest.mark.parametrize("reason", ["host-online", "guest-running", "old-window", "guest-away", "automatic"])
async def test_fallback_is_narrow_even_for_guest_with_control_right(
    room_factory, reason,  # noqa: F811
):
    h = prepared(room_factory, absent=0)
    guest = h.contexts[1]
    guest.peer.can_control = True
    if reason == "host-online":
        h.contexts[0].peer.disconnected_at = None
    elif reason == "guest-running":
        guest.peer.download_state = protocol.DOWNLOAD_RUNNING
    elif reason == "old-window":
        guest.peer.download_state = protocol.DOWNLOAD_PLAYABLE
        guest.peer.buffer_intent = h.room.playback.intent - 1
    elif reason == "guest-away":
        guest.peer.handoff_away = True
    before = h.room.playback.payload()
    await guest.dispatch_decoded(request(h, start=reason != "automatic"))
    assert h.room.playback.payload() == before
    assert h.room.buffer_skipped == set()
    assert h.sockets[1].decoded(protocol.ERROR)[-1]["code"] == protocol.ERR_NOT_HOST


@pytest.mark.parametrize("field", ["room", "source_revision", "intent", "revision"])
@pytest.mark.parametrize("actor", [0, 2], ids=["host", "guest"])
async def test_stale_context_is_rejected_before_authority_and_mutation(
    room_factory, field, actor,  # noqa: F811
):
    h = prepared(room_factory)
    data = request(h)
    data[field] = "ZZZ-ZZZ" if field == "room" else data[field] + 1
    before = h.room.playback.payload()
    await h.contexts[actor].dispatch_decoded(data)
    assert h.room.playback.payload() == before, f"stale {field} started another context"
    assert h.room.buffer_skipped == set()
    assert h.sockets[actor].decoded(protocol.ERROR) == [], "stale intent reached the rights check"


@pytest.mark.parametrize("field", ["room", "source_revision", "intent", "revision", "start"])
async def test_incomplete_override_cannot_change_room(room_factory, field):  # noqa: F811
    h = prepared(room_factory)
    data = request(h)
    data.pop(field)
    before = h.room.playback.payload()
    await h.contexts[0].dispatch_decoded(data)
    assert h.room.playback.payload() == before
    assert not h.room.buffer_skipped


@pytest.mark.parametrize("value", [0, 1, "true", "false", None, [], {}])
async def test_start_must_be_an_actual_boolean(room_factory, value):  # noqa: F811
    h = prepared(room_factory)
    before = h.room.playback.payload()
    await h.contexts[0].dispatch_decoded(request(h, start=value))
    assert h.room.playback.payload() == before
    assert not h.room.buffer_skipped


async def test_automatic_skip_never_restarts_manual_pause(room_factory):  # noqa: F811
    h = prepared(room_factory)
    await h.contexts[0].dispatch_decoded(protocol.message(protocol.CONTROL, action=protocol.PAUSE))
    assert not h.room.playback.auto_resume
    await h.contexts[0].dispatch_decoded(request(h, start=False))
    assert h.room.playback.paused and not h.room.playback.auto_resume
    assert starts(h) == []
    assert h.room.buffer_skipped == {h.contexts[1].peer.id}


async def test_explicit_start_arms_a_manually_paused_barrier_once(room_factory):  # noqa: F811
    h = prepared(room_factory)
    await h.contexts[0].dispatch_decoded(protocol.message(protocol.CONTROL, action=protocol.PAUSE))
    data = request(h)
    await h.contexts[0].dispatch_decoded(data)
    await h.contexts[0].dispatch_decoded(data)
    assert not h.room.playback.paused and not h.room.playback.pending
    assert len(starts(h)) == 1, "manual continuation needs one atomic scheduled PLAY"


async def test_server_permission_is_consistent_across_room_joined_and_progress(room_factory):  # noqa: F811
    h = prepared(room_factory, absent=0)
    room_rows = h.room.payload(h.registry._peers)["members"]
    progress_rows = h.target.peers_state_message(h.room, h.registry.peers_of(h.room))["peers"]
    expected = {h.contexts[0].peer.id: False, **{c.peer.id: True for c in h.contexts[1:]}}
    for rows in (room_rows, progress_rows):
        assert {p["id"]: p.get("canStartAnyway") for p in rows} == expected
        assert all(type(p["canStartAnyway"]) is bool for p in rows)
    h.contexts[0].peer.disconnected_at = None
    h.contexts[2].peer.download_state = protocol.DOWNLOAD_RUNNING
    rows = h.room.payload(h.registry._peers)["members"]
    assert {p["id"]: p["canStartAnyway"] for p in rows} == {
        h.contexts[0].peer.id: True, **{c.peer.id: False for c in h.contexts[1:]},
    }
    fresh = h.target.Connection(h.app, type(h.sockets[0])())
    h.registry.add_peer(fresh.peer)
    h.app[h.target.SOCKETS_KEY][fresh.peer.id] = fresh.socket
    await h.target.handle_join_room(fresh, {"code": h.room.code})
    joined = h.sockets[2].decoded(protocol.PEER_JOINED)[-1]["peer"]
    assert joined["id"] == fresh.peer.id and joined.get("canStartAnyway") is False


@pytest.mark.parametrize("action", ["pause", "seek", "leave"])
async def test_continuation_commits_before_held_delivery_and_newer_action_wins(
    room_factory, action,  # noqa: F811
):
    h = prepared(room_factory)
    actor, other = h.contexts[0], h.contexts[2]
    other.peer.can_control = True
    gate = asyncio.Event()
    h.sockets[2].block = gate
    first = asyncio.create_task(actor.dispatch_decoded(request(h)))
    second = None
    try:
        await asyncio.wait_for(h.sockets[2].entered.wait(), 1)
        assert not h.room.playback.paused, "start was deferred until network delivery"
        assert not h.room.playback.pending
        if action == "leave":
            second = asyncio.create_task(h.target.handle_leave_room(actor, {}))
        else:
            second = asyncio.create_task(other.dispatch_decoded(protocol.message(
                protocol.CONTROL, action=protocol.PAUSE if action == "pause" else protocol.SEEK,
                position=456.0,
            )))
        await asyncio.sleep(0)  # Admit the second coroutine up to its first network wait.
        after = h.room.playback.payload()
        if action == "pause":
            assert h.room.playback.paused and not h.room.playback.auto_resume
        elif action == "seek":
            assert h.room.playback.pending and h.room.playback.position == 456.0
            assert h.room.buffer_skipped == set()
        else:
            assert actor.peer.room_code == "" and actor.peer.id not in h.room.member_ids
        gate.set()
        await asyncio.wait_for(asyncio.gather(first, second), 2)
        assert h.room.playback.payload() == after, "old completion overwrote newer intent"
        assert len(starts(h, 2)) <= 1
    finally:
        gate.set()
        for task in (first, second):
            if task is not None and not task.done():
                task.cancel()
        await asyncio.gather(*(t for t in (first, second) if t is not None), return_exceptions=True)


async def test_returning_member_does_not_pause_again_but_old_window_cannot_satisfy_seek(
    room_factory,  # noqa: F811
):
    h = prepared(room_factory)
    gone = h.contexts[1].peer
    gone.download_state = protocol.DOWNLOAD_PLAYABLE
    gone.buffer_intent = h.room.playback.intent
    old_intent = h.room.playback.intent
    await h.contexts[0].dispatch_decoded(request(h))
    mark = len(starts(h))
    replacement = h.target.Connection(h.app, h.sockets[1])
    h.registry.add_peer(replacement.peer)
    assert h.registry.resume(gone.resume_token, replacement.peer.id) is gone
    h.app[h.target.SOCKETS_KEY][gone.id] = h.sockets[1]
    assert not h.room.playback.paused and len(starts(h)) == mark
    await h.contexts[0].dispatch_decoded(protocol.message(protocol.CONTROL, action=protocol.SEEK, position=222))
    assert gone.id not in h.room.buffer_skipped and h.room.playback.pending
    await h.contexts[1].dispatch_decoded(protocol.message(
        protocol.DOWNLOAD_REPORT, revision=h.room.source.revision,
        intent=old_intent, state=protocol.DOWNLOAD_PLAYABLE,
    ))
    assert h.room.playback.pending and gone.download_state == protocol.DOWNLOAD_RUNNING
    assert h.contexts[0].peer.download_state == protocol.DOWNLOAD_READY
    await h.contexts[1].dispatch_decoded(protocol.message(
        protocol.DOWNLOAD_REPORT, revision=h.room.source.revision,
        intent=h.room.playback.intent, state=protocol.DOWNLOAD_PLAYABLE,
    ))
    assert not h.room.playback.pending and len(starts(h)) == mark + 1
    h.registry.detach(gone.id)
    assert h.target.hold_for_return_frame(h.room, h.registry, gone) is not None
    assert h.room.playback.pending and gone.id in h.room.awaited(h.registry.peers_of(h.room))


async def test_new_room_with_coincident_intent_rejects_old_continuation(room_factory):  # noqa: F811
    h = prepared(room_factory)
    stale = request(h)
    old = h.room
    h.registry.leave(h.contexts[0].peer)
    fresh = h.registry.create(h.contexts[0].peer)
    fresh.set_source(protocol.SOURCE_URL, "https://example.invalid/new.mp4", "New")
    await h.target.announce_source(h.app, fresh)
    fresh.playback.intent = stale["intent"]
    fresh.playback.revision = stale["revision"]
    fresh.source.revision = stale["source_revision"]
    assert h.contexts[0].peer.download_state == protocol.DOWNLOAD_IDLE
    assert fresh.awaited(h.registry.peers_of(fresh)) == {h.contexts[0].peer.id}
    before = fresh.playback.payload()
    await h.contexts[0].dispatch_decoded(stale)
    assert fresh is not old and fresh.playback.payload() == before
    assert fresh.buffer_skipped == set()


async def test_source_change_forgets_skip_and_old_readiness(room_factory):  # noqa: F811
    h = prepared(room_factory)
    await h.contexts[0].dispatch_decoded(request(h))
    previous = h.room.source.revision
    h.room.set_source(protocol.SOURCE_URL, "https://example.invalid/second.mp4", "Second")
    await h.target.announce_source(h.app, h.room)
    assert h.room.buffer_skipped == set() and h.room.playback.paused
    assert all(c.peer.download_state == protocol.DOWNLOAD_IDLE for c in h.contexts)
    await h.contexts[1].dispatch_decoded(protocol.message(
        protocol.DOWNLOAD_REPORT, revision=previous,
        intent=h.room.playback.intent, state=protocol.DOWNLOAD_READY,
    ))
    assert h.contexts[1].peer.download_state == protocol.DOWNLOAD_IDLE
    assert h.room.playback.paused
