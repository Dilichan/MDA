"""Historical motion admission and control share one local room and writer.

Use --server-baseline-revision=f0fa179 for the complete reverse regression.
"""

# Pytest injects the imported fixtures through parameters with the same names.
# ruff: noqa: F811

from __future__ import annotations

import asyncio
import dataclasses
import json
import threading
import time
from types import SimpleNamespace

import pytest
from aiohttp import web

from .test_analytics_server import (  # noqa: F401 -- shared pytest fixtures
    consent,
    headers,
    joined,
    main,
    motion_clock,
    operation_payload,
    report,
    running,
    server_sources,
)
from .test_server_module_resilience import Socket, add_peer


def lease_for(app, context):
    from app import analytics_api as api
    return api.capture(SimpleNamespace(app=app, headers=headers(context)))


def motion(room, start, end, identity="observed", uncertainty=0):
    return report(identity, start, end, revision=room.source.revision,
                  playback=room.playback.revision, uncertainty=uncertainty)


async def post(client, context, reports):
    response = await client.post("/analytics/v1/intervals", headers=headers(context),
                                 json={"schema": 1, "intervals": reports})
    return response.status, await response.json()


@pytest.mark.asyncio
@pytest.mark.parametrize("transition", ["pause", "source", "mixed_sources"])
async def test_delayed_batch_retains_each_source_item_and_retry_after_transition(
        running, motion_clock, transition):
    from app import analytics_api as api
    from app.rooms import QueueItem
    main, app, client = running
    context, room = joined(main, app)
    await consent(client, context)
    # Publish through the same room owner used for a real queue promotion.
    first = QueueItem(id="first-item", owner_id=context.peer.id, kind="personal",
                      url="https://media.invalid/first", title="", media_id="first-media")
    room.start_source(first)
    room.playback.schedule_start(main.server_time_ms(), 0)
    old_source_key = room.source.kind + ":" + room.source.media_id
    start = motion_clock.advance(100)
    end = motion_clock.advance(1000)
    previous = motion(room, start, end, "before-change")
    motion_clock.advance(100)
    room.playback.freeze(main.server_time_ms())
    reports = [previous]
    if transition != "pause":
        second = QueueItem(id="second-item", owner_id=context.peer.id, kind="personal",
                           url="https://media.invalid/second", title="", media_id="second-media")
        room.start_source(second)
        room.playback.schedule_start(main.server_time_ms(), 0)
        if transition == "mixed_sources":
            start = motion_clock.advance(100)
            end = motion_clock.advance(1000)
            reports.append(motion(room, start, end, "after-change"))
    motion_clock.advance(100)
    status, first_result = await post(client, context, reports)
    assert status == 200, first_result
    assert first_result["active_ms"] == len(reports) * 1000
    status, repeat = await post(client, context, reports)
    assert status == 200, repeat
    assert repeat["active_ms"] == first_result["active_ms"]
    assert repeat["coverage"]["reports"] == len(reports)
    store = app[api.ANALYTICS_KEY]
    rows = await store.call(lambda: [dict(row) for row in store.db.execute(
        "SELECT id,source,item,revision AS source_revision,playback AS playback_revision FROM intervals ORDER BY start")])
    assert rows[0] == {"id": "before-change", "source": store.opaque(old_source_key),
        "item": "first-item", "source_revision": previous["source_revision"],
        "playback_revision": previous["playback_revision"]}
    if len(reports) == 2:
        assert rows[1]["source"] == store.opaque(room.source.kind + ":second-media")
        assert rows[1]["item"] == "second-item"
        assert rows[1]["source"] != rows[0]["source"]


@pytest.mark.asyncio
async def test_scheduled_future_and_stopped_window_use_conservative_interior(running, motion_clock):
    from app import analytics_api as api
    main, app, _client = running
    context, room = joined(main, app)
    room.playback.schedule_start(main.server_time_ms(), 1000)
    start = room.playback.start_at_mono_ms
    motion_clock.advance(3000)
    lease = lease_for(app, context)
    valid = motion(room, start - 100, start + 900, uncertainty=100)
    cleaned = api.clean_interval(valid, lease, motion_clock.ms)
    assert cleaned["media_start"] == pytest.approx(.1)
    assert cleaned["media_end"] == pytest.approx(.9)
    too_early = {**valid, "start_ms": valid["start_ms"] - 1}
    with pytest.raises(ValueError, match="before_playback_revision"):
        api.clean_interval(too_early, lease, motion_clock.ms)
    end = motion_clock.ms
    room.playback.freeze(main.server_time_ms())
    valid = {**valid, "start_ms": end - 900, "end_ms": end + 100}
    assert api.clean_interval(valid, lease, motion_clock.ms)["playback_revision"] == valid["playback_revision"]
    with pytest.raises(ValueError):
        api.clean_interval({**valid, "end_ms": end + 101}, lease, motion_clock.advance(1))


@pytest.mark.asyncio
@pytest.mark.parametrize("boundary", ["join", "same_socket_rejoin", "new_socket"])
async def test_membership_and_current_socket_cannot_claim_previous_motion(running, motion_clock, boundary):
    from app import analytics_api as api
    main, app, _client = running
    host, room = joined(main, app)
    before = motion_clock.advance(100)
    stale = motion(room, before, before + 1000)
    motion_clock.advance(2000)
    guest = add_peer(main, app, "guest")
    guest.registry.join(room.code, guest.peer)
    if boundary == "same_socket_rejoin":
        stale = motion(room, motion_clock.ms, motion_clock.ms + 1000)
        motion_clock.advance(2000)
        guest.registry.leave(guest.peer)
        guest.registry.join(room.code, guest.peer)
    elif boundary == "new_socket":
        stale = motion(room, motion_clock.ms, motion_clock.ms + 1000)
        motion_clock.advance(2000)
        replacement = add_peer(main, app, "replacement")
        assert replacement.rebind_peer(guest.peer) is guest.socket
        guest = replacement
    lower = motion_clock.ms
    motion_clock.advance(2000)
    lease = lease_for(app, guest)
    with pytest.raises(ValueError, match="before_membership"):
        api.clean_interval(stale, lease, motion_clock.ms)
    valid = motion(room, lower - 100, lower + 900, uncertainty=100)
    assert api.clean_interval(valid, lease, motion_clock.ms)["media_start"] == pytest.approx(.1)
    # The host's earlier evidence is still eligible: boundaries are per member.
    assert api.clean_interval(stale, lease_for(app, host), motion_clock.ms)


@pytest.mark.asyncio
@pytest.mark.parametrize("state", ["handoff", "disconnect", "sleep", "paused_revision"])
async def test_delayed_motion_requires_live_presence_and_playing_revision(running, motion_clock, state):
    from app import analytics_api as api
    main, app, _client = running
    context, room = joined(main, app)
    start = motion_clock.advance(100)
    old = motion(room, start, motion_clock.advance(1000))
    if state == "handoff":
        assert context.registry.prepare_handoff(context.peer)
    elif state == "disconnect":
        context.registry.detach(context.peer.id)
    else:
        room.playback.freeze(main.server_time_ms())
        old["playback_revision"] = room.playback.revision
        if state == "sleep":
            context.registry.prepare_handoff(context.peer)
    with pytest.raises(ValueError):
        api.clean_interval(old, lease_for(app, context), motion_clock.ms)


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["consent", "membership", "socket", "token"])
async def test_pending_interval_body_rechecks_consent_and_exact_lease(running, motion_clock, change):
    from app import analytics_api as api
    main, app, client = running
    context, room = joined(main, app)
    await consent(client, context)
    start = motion_clock.advance(100)
    payload = {"schema": 1, "intervals": [motion(room, start, motion_clock.advance(1000))]}
    entered, release = asyncio.Event(), asyncio.Event()
    class Body:
        async def iter_chunked(self, _size):
            entered.set()
            await release.wait()
            yield json.dumps(payload).encode()
    request = SimpleNamespace(app=app, headers=headers(context), content_length=None, content=Body())
    task = asyncio.create_task(api.intervals(request))
    await entered.wait()
    if change == "consent":
        await consent(client, context, False, 2)
    elif change == "membership":
        context.peer.membership_epoch += 1
    elif change == "socket":
        app[main.SOCKETS_KEY][context.peer.id] = Socket()
    else:
        app[main.TOKENS_KEY].pop(context.upload_token)
    release.set()
    with pytest.raises(web.HTTPException) as error:
        await task
    assert error.value.status == (403 if change == "consent" else 409)
    store = app[api.ANALYTICS_KEY]
    assert await store.call(lambda: store.db.execute("SELECT count(*) FROM intervals").fetchone()[0]) == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["consent", "membership", "socket", "token"])
async def test_interval_writer_completion_cannot_deliver_through_revoked_lease(
        running, motion_clock, monkeypatch, change):
    from app import analytics_api as api
    main, app, client = running
    context, room = joined(main, app)
    await consent(client, context)
    start = motion_clock.advance(100)
    observed = motion(room, start, motion_clock.advance(1000))
    store = app[api.ANALYTICS_KEY]
    original = store.call
    entered, release = asyncio.Event(), asyncio.Event()
    async def held(method, *args):
        result = await original(method, *args)
        if method == store.record_intervals:
            entered.set()
            await release.wait()
        return result
    monkeypatch.setattr(store, "call", held)
    task = asyncio.create_task(client.post("/analytics/v1/intervals", headers=headers(context),
                                          json={"schema": 1, "intervals": [observed]}))
    try:
        await asyncio.wait_for(entered.wait(), 2)
        if change == "consent":
            await consent(client, context, False, 2)
        elif change == "membership":
            context.peer.membership_epoch += 1
        elif change == "socket":
            app[main.SOCKETS_KEY][context.peer.id] = Socket()
        else:
            app[main.TOKENS_KEY].pop(context.upload_token)
    finally:
        release.set()
    response = await task
    assert response.status == (403 if change == "consent" else 409)
    assert "active_ms" not in await response.json()


@pytest.mark.asyncio
async def test_history_is_immutable_bounded_and_full_gap_is_explicit(running, motion_clock):
    from app import analytics_api as api
    from app.rooms import MAX_MOTION_WINDOWS, MOTION_LATE_WINDOW_MS
    main, app, client = running
    context, room = joined(main, app)
    await consent(client, context)
    assert (MAX_MOTION_WINDOWS, MOTION_LATE_WINDOW_MS) == (256, 120_000)
    first = room._motion_windows[-1]
    with pytest.raises((dataclasses.FrozenInstanceError, AttributeError)):
        first.source_key = "current-source-is-not-evidence"
    start = motion_clock.ms
    old = motion(room, start, start + 300)
    motion_clock.advance(400)
    for _ in range(MAX_MOTION_WINDOWS):
        room.playback.schedule_start(main.server_time_ms(), 0)
        motion_clock.advance(1)
    assert len(room._motion_windows) == MAX_MOTION_WINDOWS
    assert room.motion_admission_gaps >= 1
    assert api.clean_interval(old, lease_for(app, context), motion_clock.ms)
    lost = motion(room, motion_clock.ms, motion_clock.ms + 300, "not-retained")
    motion_clock.advance(400)
    status, value = await post(client, context, [lost])
    assert status == 400 and value["error"] == "motion_history_full"
    response = await client.get("/analytics/v1/summary", headers=headers(context))
    assert (await response.json())["coverage"]["admission_gap_revisions"] >= 1
    motion_clock.advance(MOTION_LATE_WINDOW_MS + 1)
    with pytest.raises(ValueError, match="clock_window"):
        api.clean_interval(old, lease_for(app, context), motion_clock.ms)
    room.playback.schedule_start(main.server_time_ms(), 0)
    assert len(room._motion_windows) == 1
    fresh = motion(room, motion_clock.ms, motion_clock.ms + 300, "after-expiry")
    motion_clock.advance(400)
    status, value = await post(client, context, [fresh])
    assert status == 200, value
    assert value["coverage"]["admission_gap_revisions"] >= 1


@pytest.mark.asyncio
async def test_overflowed_current_play_recovers_capacity_without_backfilling_gap(running, motion_clock):
    from app import analytics_api as api
    from app.rooms import MAX_MOTION_WINDOWS, MOTION_LATE_WINDOW_MS
    main, app, client = running
    context, room = joined(main, app)
    await consent(client, context)
    for _ in range(MAX_MOTION_WINDOWS):
        motion_clock.advance(1)
        room.playback.schedule_start(main.server_time_ms(), 0)
    revision = room.playback.revision
    recovery = motion_clock.advance(MOTION_LATE_WINDOW_MS + 1)
    previous = motion(room, recovery - 1000, recovery - 100, "unknown-before-recovery")
    with pytest.raises(ValueError):
        api.clean_interval(previous, lease_for(app, context), motion_clock.ms)
    start = motion_clock.advance(100)
    fresh = motion(room, start, motion_clock.advance(400), "observed-after-recovery")
    status, value = await post(client, context, [fresh])
    assert status == 200, value
    assert room.playback.revision == revision
    assert value["active_ms"] == 400 and value["coverage"]["reports"] == 1
    assert value["coverage"]["admission_gap_revisions"] >= 1
    assert room._motion_windows[-1].start_ms == recovery


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["core", "optional"])
async def test_control_advances_before_unrelated_analytics_writer_releases(running, path):
    from app import analytics_api as api
    main, app, client = running
    context, room = joined(main, app)
    store = app[api.ANALYTICS_KEY]
    command = {"t": main.protocol.CONTROL, "action": main.protocol.PAUSE, "position": 10}
    envelope = await operation_payload(client, context, room, "control-under-writer-pressure", command)
    entered, release = threading.Event(), threading.Event()
    def held():
        entered.set()
        assert release.wait(5), "test did not release its analytics writer"
    future = store._submit(held)
    task = None
    try:
        assert await asyncio.to_thread(entered.wait, 2)
        if path == "core":
            task = asyncio.create_task(main.handle_control(context, command))
        else:
            task = asyncio.create_task(client.post("/analytics/v1/operation", headers=headers(context), json=envelope))
        async def changed():
            while not room.playback.paused:
                await asyncio.sleep(.001)
        try:
            await asyncio.wait_for(changed(), .5)
        except asyncio.TimeoutError:
            pytest.fail("CONTROL waited for unrelated analytics disk work before changing the room")
    finally:
        release.set()
        await asyncio.wrap_future(future)
        if task is not None:
            await task


@pytest.mark.asyncio
async def test_optional_control_is_not_queued_behind_ordinary_telemetry_backlog(running):
    from app import analytics_api as api
    main, app, client = running
    context, room = joined(main, app)
    store = app[api.ANALYTICS_KEY]
    command = {"t": main.protocol.CONTROL, "action": main.protocol.PAUSE, "position": 10}
    envelope = await operation_payload(client, context, room, "control-under-event-backlog", command)
    completed, futures = [], []
    def telemetry(index):
        # A local disk with 10 ms event latency; every queued item is a real
        # normal event, through the production writer and SQLite schema.
        time.sleep(.01)
        store.event(f"queued-{index}", "control", room.analytics_id, "", {"action": "pause"})
        completed.append(index)
    for index in range(24):
        futures.append(store._submit(telemetry, index))
    task = asyncio.create_task(client.post("/analytics/v1/operation", headers=headers(context),
                                          json=envelope))
    try:
        while not room.playback.paused and not task.done():
            await asyncio.sleep(.001)
        assert room.playback.paused
        assert len(completed) < 24, "CONTROL waited for the entire unrelated telemetry FIFO to drain"
    finally:
        await asyncio.gather(*(asyncio.wrap_future(future) for future in futures))
        await task
