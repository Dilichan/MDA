"""Exact lease command sequencing without a telemetry storage dependency."""

# Pytest injects the imported fixtures through parameters with the same names.
# ruff: noqa: F811

from __future__ import annotations

import asyncio
import json
import sqlite3
import threading
from types import SimpleNamespace

import pytest

from .test_analytics_server import (  # noqa: F401 -- shared independent fixtures
    headers,
    joined,
    ledger,
    main,
    motion_clock,
    operation_payload,
    running,
    server_sources,
)
from .test_server_module_resilience import add_peer


async def send(client, context, payload):
    response = await client.post("/analytics/v1/operation", headers=headers(context), json=payload)
    return response.status, await response.json()


@pytest.mark.asyncio
async def test_capability_scope_requires_exact_authentication_and_legacy_commands_fail_explicitly(running):
    main, app, client = running
    context, room = joined(main, app)
    response = await client.get("/analytics/v1")
    anonymous = await response.json()
    assert response.status == 200 and "operation_scope" not in anonymous
    assert anonymous["delivery"] == "lease_at_most_once" and anonymous["receipt_cache"] == 128
    payload = await operation_payload(client, context, room, "first-command",
        {"t": main.protocol.CONTROL, "action": main.protocol.PAUSE, "position": 1})
    assert len(payload["scope"]) == 32 and payload["scope"] != "0" * 32
    response = await client.get("/analytics/v1", headers={"Authorization": "Bearer invalid-local-token"})
    assert response.status == 401
    legacy = {key: value for key, value in payload.items() if key not in {"scope", "stream", "sequence"}}
    status, result = await send(client, context, legacy)
    assert status == 426 and result["reason"] == "client_upgrade_required"
    assert not room.playback.paused
    status, result = await send(client, context, payload)
    assert status == 200 and result["outcome"] == "accepted"
    assert result["next_sequence"] == 2 and result["delivery"] == "lease_at_most_once"


@pytest.mark.asyncio
async def test_exact_retry_collision_and_reused_id_in_a_new_sequence_are_distinct(running):
    from app import analytics_api as api
    main, app, client = running
    context, room = joined(main, app)
    payload = await operation_payload(client, context, room, "stable-command-id",
        {"t": main.protocol.CONTROL, "action": main.protocol.PAUSE, "position": 1})
    status, accepted = await send(client, context, payload)
    assert status == 200 and accepted["outcome"] == "accepted"
    revision = room.playback.revision
    status, repeat = await send(client, context, payload)
    assert status == 200 and repeat == accepted and room.playback.revision == revision
    status, conflict = await send(client, context, {**payload, "command": {**payload["command"], "position": 20}})
    assert status == 409 and conflict["outcome"] == "conflict"
    assert room.playback.revision == revision
    status, second = await send(client, context, {**payload, "sequence": 2})
    assert status == 200 and second["outcome"] == "accepted" and second["next_sequence"] == 3
    assert room.playback.revision == revision + 1
    store = app[api.ANALYTICS_KEY]
    receipts = await store.call(lambda: store.db.execute("SELECT count(*) FROM receipts").fetchone()[0])
    assert receipts == 2


@pytest.mark.asyncio
async def test_gap_stream_and_stale_source_rejections_have_explicit_sequence_ownership(running):
    main, app, client = running
    context, room = joined(main, app)
    payload = await operation_payload(client, context, room, "sequence-one",
        {"t": main.protocol.CONTROL, "action": main.protocol.PAUSE, "position": 1})
    status, gap = await send(client, context, {**payload, "sequence": 2})
    assert status == 409 and gap["reason"] == "sequence_gap" and gap["next_sequence"] == 1
    assert (await send(client, context, payload))[0] == 200
    status, conflict = await send(client, context, {**payload, "sequence": 2, "stream": "2" * 32})
    assert status == 409 and conflict["reason"] == "stream_conflict" and conflict["next_sequence"] == 2
    status, stale = await send(client, context, {**payload, "sequence": 2, "source_revision": 0})
    assert status == 200 and stale["reason"] == "stale_revision" and stale["next_sequence"] == 3
    status, accepted = await send(client, context, {**payload, "sequence": 3})
    assert status == 200 and accepted["next_sequence"] == 4


@pytest.mark.asyncio
async def test_evicted_sequence_is_indeterminate_and_never_reexecutes_next(running, monkeypatch):
    main, app, client = running
    context, room = joined(main, app)
    async def admitted(_context):
        return True
    monkeypatch.setattr(main.Connection, "admit_message", admitted)
    payload = await operation_payload(client, context, room, "oldest-next", {"t": main.protocol.NEXT})
    status, first = await send(client, context, payload)
    assert status == 200 and first["next_sequence"] == 2
    command = {"t": main.protocol.CONTROL, "action": main.protocol.PAUSE, "position": 1}
    for sequence in range(2, 131):
        status, result = await send(client, context, {**payload, "sequence": sequence,
            "id": f"later-{sequence}", "source_revision": room.source.revision, "command": command})
        assert status == 200 and result["next_sequence"] == sequence + 1
    assert len(context.operation_stream.receipts) == 128
    before = room.playback.revision, room.source.revision
    status, expired = await send(client, context, payload)
    assert status == 200 and expired["outcome"] == "indeterminate" and expired["reason"] == "receipt_expired"
    assert (room.playback.revision, room.source.revision) == before


@pytest.mark.asyncio
@pytest.mark.parametrize("replacement", ["same_socket_membership", "new_socket"])
async def test_old_scope_cannot_be_used_by_a_new_membership_or_transport(running, replacement):
    main, app, client = running
    context, room = joined(main, app)
    payload = await operation_payload(client, context, room, "previous-scope",
        {"t": main.protocol.CONTROL, "action": main.protocol.PAUSE, "position": 1})
    if replacement == "same_socket_membership":
        context.registry.leave(context.peer)
        context.registry.join(room.code, context.peer)
    else:
        current = add_peer(main, app, "new-socket")
        assert current.rebind_peer(context.peer) is context.socket
        context = current
    revision = room.playback.revision
    status, rejected = await send(client, context, payload)
    assert status == 409 and rejected["reason"] == "stale_operation_scope"
    assert room.playback.revision == revision
    current = await operation_payload(client, context, room, "current-scope", payload["command"])
    assert current["scope"] != payload["scope"]
    status, accepted = await send(client, context, current)
    assert status == 200 and accepted["outcome"] == "accepted"


@pytest.mark.asyncio
@pytest.mark.parametrize("actor", ["full", "closed"])
async def test_full_or_closed_telemetry_actor_does_not_own_control_admission(running, actor):
    from app import analytics_api as api
    from app.analytics import MAX_PENDING
    main, app, client = running
    context, room = joined(main, app)
    payload = await operation_payload(client, context, room, "control-without-audit",
        {"t": main.protocol.CONTROL, "action": main.protocol.PAUSE, "position": 1})
    store = app[api.ANALYTICS_KEY]
    entered, release = threading.Event(), threading.Event()
    futures = []
    def held():
        entered.set()
        assert release.wait(5)
    try:
        if actor == "closed":
            await store.close()
        else:
            futures.append(store._submit(held))
            assert await asyncio.to_thread(entered.wait, 2)
            for index in range(MAX_PENDING - 1):
                futures.append(store._submit(store.event, f"full-{index}", "control", room.analytics_id, "", {}))
        status, result = await asyncio.wait_for(send(client, context, payload), .5)
        assert status == 200 and result["outcome"] == "accepted"
        assert result["audit"] == "unavailable" and room.playback.paused
        revision = room.playback.revision
        assert await send(client, context, payload) == (status, result)
        assert room.playback.revision == revision
    finally:
        release.set()
        await asyncio.gather(*(asyncio.wrap_future(future) for future in futures))


@pytest.mark.asyncio
async def test_cancelled_admission_is_consumed_as_indeterminate_without_reexecution(running, monkeypatch):
    from app import analytics_api as api
    main, app, client = running
    context, room = joined(main, app)
    payload = await operation_payload(client, context, room, "cancelled-once",
        {"t": main.protocol.CONTROL, "action": main.protocol.PAUSE, "position": 1})
    entered = asyncio.Event()
    async def blocked(_context):
        entered.set()
        await asyncio.Event().wait()
    monkeypatch.setattr(main.Connection, "admit_message", blocked)
    raw = json.dumps(payload).encode()
    class Body:
        async def iter_chunked(self, _size):
            yield raw
    request = SimpleNamespace(app=app, headers=headers(context), content_length=len(raw), content=Body())
    task = asyncio.create_task(api.operation(request))
    await asyncio.wait_for(entered.wait(), 2)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    revision = room.playback.revision
    status, result = await asyncio.wait_for(send(client, context, payload), .5)
    assert status == 200 and result["outcome"] == "indeterminate"
    assert result["next_sequence"] == 2 and room.playback.revision == revision


@pytest.mark.asyncio
@pytest.mark.parametrize("first_path", ["http", "websocket"])
async def test_http_and_websocket_share_one_handler_owner(running, monkeypatch, first_path):
    main, app, client = running
    context, room = joined(main, app)
    context.greeted = True
    command = {"t": main.protocol.CONTROL, "action": main.protocol.PAUSE, "position": 1}
    payload = await operation_payload(client, context, room, "serialized-owner", command)
    entered, release = asyncio.Event(), asyncio.Event()
    calls, active, maximum = [], 0, 0
    original = main.HANDLERS[main.protocol.CONTROL]
    async def observed(current, data):
        nonlocal active, maximum
        active += 1
        maximum = max(maximum, active)
        calls.append(data["position"])
        try:
            await original(current, data)
            if data["position"] == 1:
                entered.set()
                await release.wait()
        finally:
            active -= 1
    monkeypatch.setitem(main.HANDLERS, main.protocol.CONTROL, observed)
    first = asyncio.create_task(send(client, context, payload) if first_path == "http"
                                else context.dispatch_decoded(command))
    second = None
    try:
        await asyncio.wait_for(entered.wait(), 2)
        if first_path == "http":
            second = asyncio.create_task(context.dispatch_decoded({**command, "position": 2}))
            await asyncio.sleep(0)
            assert calls == [1]
        else:
            status, busy = await send(client, context, {**payload, "command": {**command, "position": 2}})
            assert status == 429 and busy["reason"] == "command_busy" and busy["next_sequence"] == 1
        release.set()
        await first
        if second is not None:
            await second
        else:
            status, accepted = await send(client, context, {**payload, "command": {**command, "position": 2}})
            assert status == 200 and accepted["outcome"] == "accepted"
        assert calls == [1, 2] and maximum == 1
    finally:
        release.set()
        await first
        if second is not None:
            await second


def test_concurrent_and_cancelled_close_share_one_terminal_write(ledger):
    entered, release = threading.Event(), threading.Event()
    def held():
        entered.set()
        assert release.wait(5)
    future = ledger._submit(held)
    async def scenario():
        assert await asyncio.to_thread(entered.wait, 2)
        first, second = asyncio.create_task(ledger.close()), asyncio.create_task(ledger.close())
        await asyncio.sleep(0)
        first.cancel()
        with pytest.raises(asyncio.CancelledError):
            await first
        assert not second.done()
        release.set()
        await second
        await ledger.close()
    try:
        asyncio.run(scenario())
    finally:
        release.set()
        future.result(timeout=5)
    connection = sqlite3.connect(ledger.path)
    try:
        assert connection.execute("SELECT clean FROM epochs WHERE id=?", (ledger.epoch,)).fetchone() == (1,)
    finally:
        connection.close()


def test_failed_terminal_flush_closes_sqlite_and_keeps_failure_for_repeat(ledger, monkeypatch):
    original = ledger.db
    closes = []
    class ConnectionProbe:
        def __getattr__(self, name):
            return getattr(original, name)
        def close(self):
            original.close()
            closes.append(True)
    monkeypatch.setattr(ledger, "_db", ConnectionProbe())
    def failed():
        raise sqlite3.OperationalError("controlled final write failure")
    monkeypatch.setattr(ledger, "_flush_measurements", failed)
    for _ in range(2):
        with pytest.raises(sqlite3.OperationalError, match="controlled final write failure"):
            asyncio.run(ledger.close())
    assert closes == [True]
