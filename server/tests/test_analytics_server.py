"""Independent K2/K3/K9/K10 checks; all services and databases are local.

The capability check also runs against --server-baseline-revision=249d852.
It must fail there because the optional HTTP extension did not exist.
"""

from __future__ import annotations

import asyncio
import importlib
import itertools
import json
import random
import sqlite3
import threading
import time
from types import SimpleNamespace

import pytest
import pytest_asyncio
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from .test_server_module_resilience import Socket, add_peer, server_sources  # noqa: F401


@pytest.fixture
def main(server_sources):  # noqa: ARG001,F811 -- immutable fixture selects imports first
    return importlib.import_module("app.main")


class MotionClock:
    """Only server owners see this clock; asyncio keeps its real deadline clock."""

    def __init__(self):
        self.ms = 1_000_000.0

    def advance(self, milliseconds):
        self.ms += milliseconds
        return self.ms

    def monotonic(self):
        return self.ms / 1000

    def monotonic_ns(self):
        return int(self.ms * 1_000_000)


@pytest.fixture
def motion_clock(main, monkeypatch):
    clock = MotionClock()
    controlled = SimpleNamespace(**{name: getattr(time, name) for name in dir(time)
                                    if not name.startswith("__")})
    controlled.monotonic = clock.monotonic
    controlled.monotonic_ns = clock.monotonic_ns
    for module in (main, importlib.import_module("app.rooms"),
                   importlib.import_module("app.analytics_api")):
        monkeypatch.setattr(module, "time", controlled)
    return clock


@pytest_asyncio.fixture
async def running(main, tmp_path, motion_clock):  # noqa: ARG001 -- clock precedes room creation
    app = main.create_app(upload_root=tmp_path / "uploads", diagnostics_root=tmp_path / "reports",
        storage_options={"free_reserve_bytes": 1, "min_free_reserve_bytes": 0})
    async with TestClient(TestServer(app)) as client:
        yield main, app, client


@pytest.fixture
def ledger(tmp_path):
    from app.analytics import AnalyticsStore
    store = AnalyticsStore(tmp_path / "analytics.sqlite3")
    yield store
    if not store.closed:
        asyncio.run(store.close())


def call(store, method, *args):
    return store._submit(method, *args).result(timeout=10)


def report(identity="r1", start=1_000_000, end=1_010_000, *, media=0, duration=100,
           revision=1, playback=1, uncertainty=0, final=False):
    return {"id": identity, "start_ms": start, "end_ms": end,
        "uncertainty_ms": uncertainty, "source_revision": revision,
        "playback_revision": playback, "media_start": media,
        "media_end": media + (end - start) / 1000,
        "duration_seconds": duration, "final": final,
        "sync_observed_ms": end - start, "sync_in_budget_ms": (end - start) * .9,
        "rebuffer_ms": 0}


def record(store, peer, values, source="source", pseudo="", observed=None, item=""):
    return call(store, store.record_intervals, "room", peer, source, pseudo, values,
                observed if observed is not None else max(value["end_ms"] for value in values), item)


def chunks(prefix, start, seconds, *, media=0, final=False, duration=100):
    return [report(f"{prefix}-{offset}", start + offset * 1000,
        start + min(offset + 15, seconds) * 1000, media=media + offset,
        duration=duration, final=final and offset + 15 >= seconds)
        for offset in range(0, seconds, 15)]


def joined(main, app):
    context = add_peer(main, app, "host")
    room = context.registry.create(context.peer, private=True)
    room.set_source("external", "https://video.invalid/private?token=never-copy", "")
    room.playback.schedule_start(main.server_time_ms(), 0)
    context.peer.download_state = main.protocol.DOWNLOAD_READY
    return context, room


def headers(context):
    return {"Authorization": "Bearer " + context.upload_token}


async def consent(client, context, enabled=True, generation=1):
    response = await client.post("/analytics/v1/consent", headers=headers(context),
        json={"schema": 1, "enabled": enabled, "generation": generation, "pseudonym": ""})
    assert response.status == 200
    return await response.json()


async def operation_payload(client, context, room, identity, command, *, sequence=1, stream="1" * 32, **changes):
    response = await client.get("/analytics/v1", headers=headers(context))
    assert response.status == 200
    capability = await response.json()
    return {"schema": 1, "id": identity, "source_revision": room.source.revision,
            "scope": capability.get("operation_scope", "0" * 32), "stream": stream,
            "sequence": sequence, "command": command, **changes}


@pytest.mark.asyncio
async def test_capability_is_real_optional_http_extension_and_core23_unchanged(running):
    main, _app, client = running
    response = await client.get("/analytics/v1")
    assert response.status == 200, "baseline lacks required analytics/v1 capability"
    value = await response.json()
    assert value["core_protocol"] == main.protocol.PROTOCOL_VERSION == 23
    assert value["consent_required"] is True
    assert value["delivery"] == "lease_at_most_once"
    assert value["operation_schema"] == "sequenced/v1" and value["receipt_cache"] == 128
    assert "operation_scope" not in value
    assert value["crash_outcome"] == "indeterminate"
    assert value["max_batch"] == 16


@pytest.mark.asyncio
async def test_http_peer_authorization_consent_defaults_and_no_owner_routes(running):
    main, app, client = running
    for path in ("/analytics/v1/summary", "/analytics/v1/owner", "/analytics/v1/admin"):
        response = await client.get(path)
        assert response.status == (401 if path.endswith("summary") else 404)
    context, room = joined(main, app)
    response = await client.get("/analytics/v1/summary", headers=headers(context))
    assert response.status == 403
    await consent(client, context)
    response = await client.get("/analytics/v1/summary", headers=headers(context))
    assert response.status == 200
    value = await response.json()
    assert value["active_ms"] == value["together_ms"] == value["viewer_ms"] == 0
    assert value["scope_id"] == room.analytics_id + ":" + context.peer.id + ":1"
    assert value["coverage"]["unknown_peers"] == "not_inferred"
    assert "video.invalid" not in json.dumps(value)
    assert (await consent(client, context, False, 10))["enabled"] is False
    # An old opt-in cannot overwrite a later opt-out.
    assert (await consent(client, context, True, 9))["enabled"] is False
    assert (await client.get("/analytics/v1/summary", headers=headers(context))).status == 403


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["membership", "socket", "peer", "room", "token"])
async def test_body_await_rechecks_exact_membership_transport_and_room(running, change):
    from app import analytics_api as api
    main, app, _client = running
    context, room = joined(main, app)
    entered, release = asyncio.Event(), asyncio.Event()
    class Body:
        async def iter_chunked(self, _size):
            entered.set()
            await release.wait()
            yield b'{"schema":1,"enabled":true,"generation":1}'
    request = SimpleNamespace(app=app, headers=headers(context), content_length=None, content=Body())
    task = asyncio.create_task(api.consent(request))
    await entered.wait()
    if change == "membership":
        context.peer.membership_epoch += 1
    elif change == "socket":
        app[main.SOCKETS_KEY][context.peer.id] = Socket()
    elif change == "peer":
        from app.rooms import Peer
        context.registry._peers[context.peer.id] = Peer(id=context.peer.id)
    elif change == "room":
        context.registry._rooms.pop(room.code)
    else:
        app[main.TOKENS_KEY].pop(context.upload_token)
    release.set()
    with pytest.raises(web.HTTPConflict, match="Conflict"):
        await task
    assert not app[api.CONSENTS_KEY]


@pytest.mark.asyncio
@pytest.mark.parametrize("state", ["paused", "pending", "handoff", "disconnected", "source", "playback", "old", "seek"])
async def test_interval_ineligible_or_stale_motion_is_rejected(running, motion_clock, state):
    from app import analytics_api as api
    main, app, _client = running
    context, room = joined(main, app)
    lease = api.Lease(context.upload_token, context.peer, room, context.socket, context.peer.membership_epoch)
    value = report(start=motion_clock.ms, end=motion_clock.ms + 10_000,
                   playback=room.playback.revision)
    now = motion_clock.advance(10_100)
    if state == "paused":
        room.playback.freeze(main.server_time_ms())
        value["playback_revision"] = room.playback.revision
    elif state == "pending":
        room.begin_seek(10, main.server_time_ms())
        value["playback_revision"] = room.playback.revision
    elif state == "handoff":
        context.peer.handoff_away = True
    elif state == "disconnected":
        context.peer.disconnected_at = 1
    elif state == "source":
        value["source_revision"] = 0
    elif state == "playback":
        value["playback_revision"] = 0
    elif state == "old":
        now += 120_001
    else:
        value["media_end"] = 100
    with pytest.raises(ValueError):
        api.clean_interval(value, lease, now)


def test_lost_ack_stable_report_dedup_collision_and_new_id_overlap_rejected(ledger):
    original = report()
    first = record(ledger, "a", [original])
    repeat = record(ledger, "a", [original])
    assert first["active_ms"] == repeat["active_ms"] == 10_000
    assert first["coverage"]["reports"] == repeat["coverage"]["reports"] == 1
    with pytest.raises(ValueError, match="interval_id_conflict"):
        record(ledger, "a", [{**original, "media_end": 9}])
    with pytest.raises(ValueError, match="overlapping_interval"):
        record(ledger, "a", [{**original, "id": "fresh-retry-id"}])
    assert call(ledger, ledger.room_summary, "room", "a")["active_ms"] == 10_000


@pytest.mark.parametrize("peers", [2, 3, 10])
def test_jittered_peers_match_independent_sweep_without_inferring_idle_members(ledger, peers):
    rng = random.Random(20261029 + peers)
    spans = {f"p{index}": (1_000_000 + rng.randrange(0, 1000), 1_070_000 + rng.randrange(0, 1000))
             for index in range(peers)}
    for peer, (start, end) in spans.items():
        values = []
        for offset in range(0, end - start, 15_000):
            finish = min(end, start + offset + 15_000)
            values.append(report(f"{peer}-{offset}", start + offset, finish, media=offset / 1000))
        record(ledger, peer, values, pseudo=ledger.opaque(peer))
    points = sorted({point for span in spans.values() for point in span})
    population = {}
    shared = 0
    for start, end in itertools.pairwise(points):
        count = sum(left <= start and right >= end for left, right in spans.values())
        population[str(count)] = population.get(str(count), 0) + end - start
        shared += end - start if count >= 2 else 0
    result = call(ledger, ledger.room_summary, "room", "p0")
    assert result["viewer_ms"] == sum(end - start for start, end in spans.values())
    assert result["room_shared_ms"] == shared
    assert result["population_ms"] == population
    assert result["active_ms"] == spans["p0"][1] - spans["p0"][0]
    idle = call(ledger, ledger.room_summary, "room", "reserved-with-no-motion")
    assert idle["active_ms"] == idle["together_ms"] == idle["group_finals"] == 0
    assert idle["own_population_ms"] == {}
    assert idle["viewer_ms"] == result["viewer_ms"]


def test_different_source_or_revisions_never_make_shared_time(ledger):
    record(ledger, "a", [report("a")])
    record(ledger, "b", [report("b", revision=2)])
    record(ledger, "c", [report("c", playback=2)])
    result = record(ledger, "d", [report("d")], source="different-source")
    assert result["viewer_ms"] == 40_000
    assert result["room_shared_ms"] == result["together_ms"] == 0


@pytest.mark.parametrize("other_optin", [False, True])
def test_pseudonym_pair_requires_two_hashed_optins_and_sixty_seconds(ledger, other_optin):
    record(ledger, "a", chunks("a", 1_000_000, 75), pseudo=ledger.opaque("Alice"))
    result = record(ledger, "b", chunks("b", 1_000_000, 75),
        pseudo=ledger.opaque("Bob") if other_optin else "")
    assert result["pseudonym_groups_total"] == int(other_optin)
    assert len(result["pseudonym_groups"]) == int(other_optin)
    assert "Alice" not in json.dumps(result) and "Bob" not in json.dumps(result)


@pytest.mark.parametrize("coverage_seconds,other_final,expected", [(89, True, 0), (90, False, 0), (90, True, 1)])
def test_group_final_needs_both_90_percent_eof_and_pair_overlap(ledger, coverage_seconds, other_final, expected):
    record(ledger, "a", chunks("a", 1_000_000, 90, media=10, final=True))
    result = record(ledger, "b", chunks("b", 1_000_000, coverage_seconds,
        media=100-coverage_seconds, final=other_final))
    assert result["group_finals"] == expected
    record(ledger, "observer", [report("force-fold", 1_300_000, 1_301_000)], source="new-source")
    assert call(ledger, ledger.room_summary, "room", "b")["group_finals"] == expected


def test_group_final_cannot_borrow_overlap_from_other_source_or_other_pairs(ledger):
    record(ledger, "a", chunks("a", 1_000_000, 90, media=10, final=True))
    record(ledger, "c", chunks("c", 1_000_000, 90, media=10, final=True))
    # Same source completed, but only 15s overlap with a.
    record(ledger, "b", chunks("b", 1_075_000, 90, media=10, final=True))
    # a and b have enough overlap on a separate source without completing it.
    record(ledger, "a", chunks("a-other", 1_200_000, 75), source="other")
    result = record(ledger, "b", chunks("b-other", 1_200_000, 75), source="other")
    assert result["group_finals"] == 0
    assert call(ledger, ledger.room_summary, "room", "a")["group_finals"] == 1


def test_coverage_conservative_10ms_union_survives_fold_and_reopen(ledger):
    values = [report("part1", 1_000_000, 1_010_000, media=.001),
              report("repeat", 1_010_000, 1_020_000, media=.001)]
    record(ledger, "a", values)
    def covered():
        return ledger.db.execute("SELECT covered_ms FROM source_progress WHERE room='room' AND peer='a'").fetchone()[0]
    assert call(ledger, covered) == 9_990
    # Fold before a later accepted report: raw old rows disappear, totals remain.
    value = record(ledger, "a", [report("later", 1_200_000, 1_201_000, media=50)])
    assert value["active_ms"] == 21_000
    assert call(ledger, lambda: ledger.db.execute("SELECT count(*) FROM intervals").fetchone()[0]) == 1
    identity, epoch, path = ledger.identity, ledger.epoch, ledger.path
    asyncio.run(ledger.close())
    from app.analytics import AnalyticsStore
    restored = AnalyticsStore(path)
    try:
        value = call(restored, restored.room_summary, "room", "a")
        assert value["active_ms"] == 21_000
        assert value["coverage"]["reports"] == 3
        assert restored.identity == identity and restored.epoch != epoch
        assert call(restored, restored.owner_summary)["viewer_ms"] == 21_000
    finally:
        asyncio.run(restored.close())


def test_fold_and_raw_admission_are_one_sql_transaction_with_rollback(ledger):
    record(ledger, "a", chunks("a", 1_000_000, 75))
    before = record(ledger, "b", chunks("b", 1_000_000, 75))
    def fail_fold():
        ledger.db.execute("CREATE TRIGGER fail_fold BEFORE INSERT ON source_rollups BEGIN SELECT RAISE(ABORT,'disk-failure'); END")
    call(ledger, fail_fold)
    later = report("later", 1_300_000, 1_301_000, media=0)
    with pytest.raises(sqlite3.IntegrityError, match="disk-failure"):
        record(ledger, "a", [later])
    after = call(ledger, ledger.room_summary, "room", "a")
    assert after["viewer_ms"] == before["viewer_ms"] == 150_000
    assert after["room_shared_ms"] == 75_000
    assert call(ledger, lambda: ledger.db.execute("SELECT count(*) FROM intervals").fetchone()[0]) == 10
    assert call(ledger, lambda: ledger.db.execute("SELECT count(*) FROM interval_rollups").fetchone()[0]) == 0
    call(ledger, lambda: ledger.db.execute("DROP TRIGGER fail_fold"))
    after = record(ledger, "a", [later])
    assert after["viewer_ms"] == 151_000 and after["room_shared_ms"] == 75_000
    assert call(ledger, lambda: ledger.db.execute("SELECT count(*) FROM intervals").fetchone()[0]) == 1
    with pytest.raises(ValueError, match="expired_interval"):
        record(ledger, "a", [report("old-new-id")], observed=1_301_000)


def test_partial_fold_and_late_retry_keep_population_pair_and_sync_conservation(ledger):
    original = report("a", 1_000_000, 1_015_000)
    record(ledger, "a", [original], pseudo=ledger.opaque("a"))
    record(ledger, "b", [report("b", 1_000_000, 1_015_000)], pseudo=ledger.opaque("b"))
    # The 120s watermark splits both retained intervals, then a retry overlaps
    # that cursor using its original ID. Neither the fold nor retry doubles it.
    record(ledger, "c", [report("c", 1_127_000, 1_128_000)], source="next")
    after = record(ledger, "a", [original], pseudo=ledger.opaque("a"), observed=1_128_000)
    assert after["active_ms"] == after["together_ms"] == 15_000
    assert after["viewer_ms"] == 31_000 and after["room_shared_ms"] == 15_000
    assert after["population_ms"] == {"1": 1000, "2": 15_000}
    assert after["sync_observed_ms"] == 15_000 and after["sync_in_budget_ms"] == 13_500
    assert after["coverage"]["reports"] == 1
    with pytest.raises(ValueError, match="expired_interval"):
        record(ledger, "late-peer", [report("too-late", 1_007_000, 1_010_000)], observed=1_128_000)


def test_receipts_durable_reserve_collision_finish_and_restart_never_reexecute(ledger):
    assert call(ledger, ledger.reserve, "scope", "pending", "hash")["outcome"] == "reserved"
    assert call(ledger, ledger.reserve, "scope", "pending", "hash")["outcome"] == "indeterminate"
    assert call(ledger, ledger.reserve, "scope", "pending", "other")["outcome"] == "conflict"
    call(ledger, ledger.reserve, "scope", "done", "hash")
    payload = {"id": "done", "outcome": "accepted", "action": "pause", "changed": True}
    call(ledger, ledger.finish, "scope", "done", payload)
    path = ledger.path
    asyncio.run(ledger.close())
    from app.analytics import AnalyticsStore
    restored = AnalyticsStore(path)
    try:
        assert call(restored, restored.reserve, "scope", "pending", "hash")["outcome"] == "indeterminate"
        assert call(restored, restored.reserve, "scope", "done", "hash") == payload
    finally:
        asyncio.run(restored.close())


@pytest.mark.asyncio
async def test_real_http_operation_uses_core_handler_dedups_and_rejects_collision(running):
    main, app, client = running
    context, room = joined(main, app)
    value = await operation_payload(client, context, room, "pause-once",
        {"t": main.protocol.CONTROL, "action": main.protocol.PAUSE, "position": 12}, origin="keyboard")
    response = await client.post("/analytics/v1/operation", headers=headers(context), json=value)
    assert response.status == 200
    first = await response.json()
    assert first["outcome"] == "accepted" and first["origin"] == "keyboard"
    assert room.playback.paused and room.playback.position == 12
    revision = room.playback.revision
    response = await client.post("/analytics/v1/operation", headers=headers(context), json=value)
    assert response.status == 200 and await response.json() == first
    assert room.playback.revision == revision
    response = await client.post("/analytics/v1/operation", headers=headers(context),
        json={**value, "command": {**value["command"], "position": 30}})
    assert response.status == 409 and (await response.json())["outcome"] == "conflict"
    assert room.playback.revision == revision


@pytest.mark.asyncio
async def test_http_actual_motion_retry_and_duplicate_json_are_not_inferred(running, motion_clock):
    main, app, client = running
    context, room = joined(main, app)
    await consent(client, context)
    start = motion_clock.advance(100)
    end = motion_clock.advance(10_000)
    motion_clock.advance(100)
    interval = report(start=start, end=end, uncertainty=100, playback=room.playback.revision)
    payload = {"schema": 1, "intervals": [interval]}
    response = await client.post("/analytics/v1/intervals", headers=headers(context), json=payload)
    assert response.status == 200
    first = await response.json()
    assert first["active_ms"] == 9_800 and first["coverage"]["clock_unknown_ms"] == 200
    assert first["coverage"]["reports"] == 1
    response = await client.post("/analytics/v1/intervals", headers=headers(context), json=payload)
    assert response.status == 200
    repeat = await response.json()
    assert repeat["active_ms"] == first["active_ms"] and repeat["coverage"]["reports"] == 1
    response = await client.post("/analytics/v1/consent", headers=headers(context),
        data=b'{"schema":1,"enabled":false,"enabled":true}')
    assert response.status == 400
    assert (await response.json())["error"] == "invalid_json"


@pytest.mark.asyncio
async def test_media_bytes_count_completed_writes_after_partial_transfer_failure(running, tmp_path, monkeypatch):
    import io

    from app import analytics_api as api
    main, app, _client = running
    class Writer:
        def __init__(self):
            self.writes = 0
        async def write(self, _data):
            self.writes += 1
            if self.writes == 2:
                raise ConnectionResetError("test disconnected while writing")
        async def drain(self):
            pass
    writer = Writer()
    async def real_fallback(response, _request, file, offset, count):
        return await response._sendfile_fallback(writer, file, offset, count)
    monkeypatch.setattr(web.FileResponse, "_sendfile", real_fallback)
    response = main._BoundedFileResponse(tmp_path / "unused.mp4", main.HttpAdmission(), "test")
    response._chunk_size = 8
    with pytest.raises(ConnectionResetError):
        await response._sendfile(SimpleNamespace(app=app), io.BytesIO(b"a" * 24), 0, 24)
    store = app[api.ANALYTICS_KEY]
    history = await store.call(store.owner_summary)
    metric = next(row for row in history["metrics"] if row["metric"] == "media_response_bytes")
    assert metric["value"] == 8 and metric["label"] == "writer"


def test_worker_cancellation_keeps_admission_until_disk_finishes(ledger):
    entered, release = threading.Event(), threading.Event()
    def blocked():
        entered.set()
        assert release.wait(5)
    async def scenario():
        task = asyncio.create_task(ledger.call(blocked))
        await asyncio.to_thread(entered.wait, 2)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert ledger._pending == 1
        release.set()
        await ledger.call(ledger.room_summary, "room", "a")
        assert ledger._pending == 0
    try:
        asyncio.run(scenario())
    finally:
        release.set()
    assert ledger.errors == 0


def test_recent_window_cap_is_8192_and_fold_releases_it_atomically(ledger):
    from app.analytics import MAX_RECENT_INTERVALS, AnalyticsBusyError
    assert MAX_RECENT_INTERVALS == 8192
    base = report()
    record(ledger, "a", [base])
    def fill():
        row = tuple(ledger.db.execute("SELECT * FROM intervals").fetchone())
        with ledger.db:
            ledger.db.executemany("INSERT INTO intervals VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                [(f"cap-{index}", *row[1:3], f"peer-{index}", f"source-{index}", *row[5:]) for index in range(8191)])
    call(ledger, fill)
    with pytest.raises(AnalyticsBusyError, match="analytics_recent_window_full"):
        record(ledger, "a", [report("new", 1_010_000, 1_011_000)])
    assert call(ledger, lambda: ledger.db.execute("SELECT count(*) FROM intervals").fetchone()[0]) == 8192
    result = record(ledger, "a", [report("new", 1_200_000, 1_201_000)])
    assert result["viewer_ms"] == 8192 * 10_000 + 1000
    assert result["room_shared_ms"] == 0
    assert call(ledger, lambda: ledger.db.execute("SELECT count(*) FROM intervals").fetchone()[0]) == 1


@pytest.mark.asyncio
async def test_revoke_during_summary_await_hides_returning_dto(running, monkeypatch):
    from app import analytics_api as api
    main, app, client = running
    context, _room = joined(main, app)
    await consent(client, context)
    store = app[api.ANALYTICS_KEY]
    entered, release = asyncio.Event(), asyncio.Event()
    original = store.call
    async def held(method, *args):
        result = await original(method, *args)
        if method == store.room_summary:
            entered.set()
            await release.wait()
        return result
    monkeypatch.setattr(store, "call", held)
    response = asyncio.create_task(client.get("/analytics/v1/summary", headers=headers(context)))
    await entered.wait()
    await consent(client, context, False, 2)
    release.set()
    assert (await response).status == 403


@pytest.mark.asyncio
async def test_operation_rate_admission_await_cannot_cross_membership_lease(running, monkeypatch):
    from app import analytics_api as api
    main, app, client = running
    context, room = joined(main, app)
    revision = room.playback.revision
    entered, release = asyncio.Event(), asyncio.Event()
    async def admit(_context):
        entered.set()
        await release.wait()
        return True
    monkeypatch.setattr(main.Connection, "admit_message", admit)
    operation = await operation_payload(client, context, room, "stale-during-admission",
        {"t": main.protocol.CONTROL, "action": main.protocol.PAUSE, "position": 10})
    task = asyncio.create_task(client.post("/analytics/v1/operation", headers=headers(context), json=operation))
    await entered.wait()
    context.peer.membership_epoch += 1
    release.set()
    assert (await task).status == 409
    assert room.playback.revision == revision and room.playback.paused is False
    store = app[api.ANALYTICS_KEY]
    rows = await store.call(lambda: [dict(row) for row in store.db.execute("SELECT state,payload FROM receipts")])
    # Sequenced admission is confined to this exact socket/membership lease;
    # it no longer promises a durable disk receipt before room control.
    assert len(rows) == 1 and rows[0]["state"] == "indeterminate"
    assert json.loads(rows[0]["payload"])["reason"] == "handler_interrupted"


def test_queue_pending_terminal_and_play_attribution_are_separate(ledger):
    call(ledger, ledger.remember_queue, "room", [
        {"id": "played", "owner": "a", "kind": "personal", "promoted": True, "source": "source"},
        {"id": "waiting", "owner": "a", "kind": "personal"},
        {"id": "cancelled", "owner": "a", "kind": "personal", "terminal": "cancelled"}])
    before = call(ledger, ledger.room_summary, "room", "a")
    assert (before["queue_accepted"], before["queue_pending"], before["queue_played"], before["queue_terminal"]) == (3, 2, 0, 1)
    record(ledger, "a", chunks("a", 1_000_000, 75), item="played")
    after = record(ledger, "b", chunks("b", 1_000_000, 75), item="played")
    own = call(ledger, ledger.room_summary, "room", "a")
    assert (own["queue_played"], own["queue_pending"], own["queue_substantial"]) == (1, 1, 0)
    assert after["queue_played"] == 0


def test_service_deploy_analytics_storage_is_private_and_proxy_does_not_create_admin_route():
    from pathlib import Path
    deploy = Path(__file__).resolve().parents[1] / "deploy"
    unit = (deploy / "watchsync.service").read_text(encoding="utf-8")
    nginx = (deploy / "nginx-watchsync.conf").read_text(encoding="utf-8")
    installer = (deploy / "install.sh").read_text(encoding="utf-8")
    runtime = (deploy / "runtime.py").read_text(encoding="utf-8")
    compose = (deploy / "compose.yaml").read_text(encoding="utf-8")
    assert "UMask=0077" in unit
    assert 'WATCHSYNC_ANALYTICS_DB=str(DATA / "analytics/analytics.sqlite3")' in runtime
    assert 'write_env(CONFIG / "server.env", old)' in runtime
    assert "- path: /etc/watchsync/server.env\n        format: raw" in compose
    assert "- /var/lib/watchsync/analytics:/var/lib/watchsync/analytics\n" in compose
    assert "user: ${MDA_UID:?}:${MDA_GID:?}" in compose and "read_only: true" in compose
    assert any(line.startswith("chmod 0700 ") and '"$DATA_DIR/analytics"' in line for line in installer.splitlines())
    assert 'chown -R watchsync:watchsync "$DATA_DIR" "$TLS_DIR/tls"' in installer
    assert 'find "$DATA_DIR" -type f -exec chmod 0600 {} +' in installer
    assert "location /watch/analytics/v1" in nginx and "client_max_body_size 32k" in nginx
    assert "/owner" not in nginx and "/admin" not in nginx


def test_analytics_sources_parse_as_python310_without_bare_timeout_handlers():
    import ast
    from pathlib import Path
    directory = Path(__file__).resolve().parents[1] / "app"
    for name in ("analytics.py", "analytics_api.py", "analytics_rollup.py", "analytics_admin.py"):
        tree = ast.parse((directory / name).read_text(encoding="utf-8"), feature_version=(3, 10))
        assert not any(isinstance(node, ast.ExceptHandler) and isinstance(node.type, ast.Name)
            and node.type.id == "TimeoutError" for node in ast.walk(tree)), name


def test_owner_backup_isolated_restore_revocation_tariff_capacity_and_no_payload(ledger, tmp_path):
    from app import analytics_admin as admin
    from app.analytics import measured_capacity
    record(ledger, "private-peer", [report()], source="private-source")
    call(ledger, ledger.event, "event-private", "control", "room", "private-peer", {"action": "pause"})
    call(ledger, ledger.measure, "media_response_bytes", 2**30)
    call(ledger, ledger.measure, "http_response_bytes", 123)
    call(ledger, ledger.measure, "http_response_body_bytes", 999999)  # must not be charged twice
    tariff = {"currency": "USD", "period_days": 30, "fixed_cost": 30,
              "included_bytes": 0, "cost_per_gib": 2, "direction": "egress"}
    assert admin.set_tariff(ledger.path, tariff)["outcome"] == "success"
    history = call(ledger, ledger.owner_summary, 30)
    assert history["cost"]["measured_bytes"] == 2**30 + 123
    assert history["cost"]["estimated_cost"] == pytest.approx(32 + 246 / 2**30)
    assert history["recap_available"] is False
    assert not any(secret in json.dumps(history) for secret in ("private-peer", "private-source", "event-private"))
    backup = tmp_path / "backup.sqlite3"
    assert admin.create_backup(ledger.path, backup)["outcome"] == "success"
    before = backup.read_bytes()
    result = admin.verify_restore(ledger.path, backup)
    assert result["isolated"] and result["aggregate_compared"] and result["live_service_replaced"] is False
    assert admin.verify_restore(ledger.path, backup) == result
    assert backup.read_bytes() == before
    assert admin.verify_access_revocation(ledger.path)["fresh_read_denied_after"] is True
    with pytest.raises(PermissionError):
        admin.read_scoped(ledger.path, "x" * 43)
    assert measured_capacity({"capacity_profiles": [{"rooms": 2, "sockets": 10, "count": 3}]}, 2, 10)["available"]
    assert not measured_capacity(history, 500, 5000)["available"]


@pytest.mark.parametrize("invalid", [True, float("nan"), -1, 2**53])
def test_owner_tariff_rejects_invalid_numeric_inputs(ledger, invalid):
    from app.analytics_admin import set_tariff
    with pytest.raises(ValueError, match="tariff_amount_invalid"):
        set_tariff(ledger.path, {"currency": "USD", "period_days": 30, "fixed_cost": invalid,
            "included_bytes": 0, "cost_per_gib": 1})


def test_owner_recap_requires_thirty_distinct_observed_days(ledger):
    from datetime import datetime, timedelta, timezone
    today = datetime.now(timezone.utc).date()
    def observed(days):
        with ledger.db:
            for offset in days:
                ledger._measure("uptime_seconds", 5, day=(today - timedelta(days=offset)).isoformat())
    call(ledger, observed, range(29))
    assert call(ledger, ledger.owner_summary)["recap_available"] is False
    call(ledger, observed, [0, 0, 0])
    assert call(ledger, ledger.owner_summary)["observed_days"] == 29
    call(ledger, observed, [29])
    result = call(ledger, ledger.owner_summary)
    assert result["observed_days"] == 30 and result["recap_available"] is True


@pytest.mark.parametrize("failure", ["source_connect", "target_connect", "backup", "fsync", "directory_fsync"])
def test_owner_backup_failure_closes_connections_and_removes_owned_partial(ledger, tmp_path, monkeypatch, failure):
    import os
    from pathlib import Path

    from app import analytics_admin as admin
    destination = tmp_path / "failed-backup.sqlite3"
    sources, targets = [], []
    if failure == "directory_fsync" and not hasattr(os, "O_DIRECTORY"):
        pytest.skip("directory fsync belongs to Linux backup publication")
    original_connect, original_sqlite_connect = admin.connect, admin.sqlite3.connect
    class Source:
        def __init__(self, inner):
            self.inner, self.closed = inner, False
        def backup(self, target, **kwargs):
            if failure == "backup":
                raise sqlite3.OperationalError("injected_backup_failure")
            return self.inner.backup(target, **kwargs)
        def close(self):
            self.closed = True
            self.inner.close()
    def connect(path, *, readonly=False):
        if readonly and failure == "source_connect":
            raise sqlite3.OperationalError("injected_source_failure")
        db = original_connect(path, readonly=readonly)
        if readonly:
            result = Source(db)
            sources.append(result)
            return result
        return db
    def sqlite_connect(path, *args, **kwargs):
        if isinstance(path, Path):
            if failure == "target_connect":
                raise sqlite3.OperationalError("injected_target_failure")
            target = original_sqlite_connect(path, *args, **kwargs)
            targets.append(target)
            return target
        return original_sqlite_connect(path, *args, **kwargs)
    monkeypatch.setattr(admin, "connect", connect)
    monkeypatch.setattr(admin.sqlite3, "connect", sqlite_connect)
    if failure in {"fsync", "directory_fsync"}:
        original_fsync = admin.os.fsync
        sync_calls = 0
        def failed_fsync(_descriptor):
            nonlocal sync_calls
            sync_calls += 1
            if failure == "directory_fsync" and sync_calls == 1:
                return original_fsync(_descriptor)
            raise OSError("injected_fsync_failure")
        monkeypatch.setattr(admin.os, "fsync", failed_fsync)
    try:
        with pytest.raises((sqlite3.Error, OSError)):
            admin.create_backup(ledger.path, destination)
        assert all(source.closed for source in sources), "source connection leaked"
        for target in targets:
            with pytest.raises(sqlite3.ProgrammingError, match="closed"):
                target.execute("SELECT 1")
        assert not destination.exists(), "owned unsuccessful backup left behind"
        assert not list(tmp_path.glob(".mda-backup-*")), "private staging directory left behind"
    finally:
        for source in sources:
            source.close()
        for target in targets:
            target.close()


def test_owner_backup_never_overwrites_a_replacement_between_reservation_and_connect(ledger, tmp_path, monkeypatch):

    from app import analytics_admin as admin
    destination = tmp_path / "reserved-backup.sqlite3"
    other = tmp_path / "another-owner.sqlite3"
    db = sqlite3.connect(other)
    try:
        with db:
            db.execute("CREATE TABLE private_sentinel(value TEXT)")
            db.execute("INSERT INTO private_sentinel VALUES('other-owner-data')")
    finally:
        db.close()
    before = other.read_bytes()
    original = admin.connect
    def replacement(path, *, readonly=False):
        source = original(path, readonly=readonly)
        if readonly:
            other.replace(destination)
        return source
    monkeypatch.setattr(admin, "connect", replacement)
    with pytest.raises((ValueError, FileExistsError)):
        admin.create_backup(ledger.path, destination)
    assert destination.read_bytes() == before, "backup changed an inode it did not reserve"


def test_owner_backup_receipt_failure_retains_integrity_checked_completed_backup(ledger, tmp_path, monkeypatch):
    from app import analytics_admin as admin
    destination = tmp_path / "complete-backup.sqlite3"
    def receipt_failure(*_args, **_kwargs):
        raise sqlite3.OperationalError("injected_receipt_failure")
    monkeypatch.setattr(admin, "receipt", receipt_failure)
    with pytest.raises(sqlite3.OperationalError, match="injected_receipt_failure"):
        admin.create_backup(ledger.path, destination)
    db = admin.connect(destination, readonly=True)
    try:
        assert db.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert db.execute("SELECT value FROM meta WHERE key='identity'").fetchone()[0] == ledger.identity
    finally:
        db.close()
