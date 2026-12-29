"""Progress bursts share work; urgent room changes retain their wire semantics.

MDA_TEST_MAIN_REVISION loads only main.py from that git revision into an
independent module under pytest's owned temporary directory. It permits the
same observable scenarios against the old implementation without a checkout.
"""

from __future__ import annotations

import asyncio
import importlib.util
import json
import os
import subprocess
import sys
import time
from dataclasses import dataclass
from itertools import pairwise
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest
import pytest_asyncio

pytest.importorskip("aiohttp")

from app import main, protocol

pytestmark = pytest.mark.asyncio


@pytest.fixture
def target(tmp_path, monkeypatch):
    revision = os.environ.get("MDA_TEST_MAIN_REVISION")
    if not revision:
        return main
    source = subprocess.run(
        ["git", "show", f"{revision}:server/app/main.py"],
        cwd=Path(__file__).resolve().parents[2],
        check=True, capture_output=True,
    ).stdout
    path = tmp_path / "baseline_main.py"
    path.write_bytes(source)
    name = "app.coalescing_contract_baseline"
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, name, module)
    spec.loader.exec_module(module)
    return module


@pytest.fixture(params=["repository", "server"], ids=["root-cwd", "server-cwd"])
def wire_client(request, monkeypatch):
    """Reuse the existing wire helper without depending on pytest's `tests` package name."""
    path = Path(__file__).with_name("test_end_to_end.py").resolve()
    monkeypatch.chdir(path.parents[2] if request.param == "repository" else path.parents[1])
    name = "mda_coalescing_existing_wire_client"
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, name, module)
    spec.loader.exec_module(module)
    return module.Client


class Socket:
    """Capture complete UTF-8 frames at the socket boundary, with real backpressure."""

    def __init__(self):
        self.closed = False
        self.frames: list[tuple[float, str]] = []
        self.changed = asyncio.Event()
        self.block: asyncio.Event | None = None
        self.entered = asyncio.Event()

    async def send_str(self, raw):
        self.entered.set()
        if self.block is not None:
            await self.block.wait()
        self.frames.append((time.monotonic(), raw))
        self.changed.set()

    async def close(self, **_kwargs):
        self.closed = True
        if self.block is not None:
            self.block.set()

    def decoded(self, kind=protocol.PEERS_STATE):
        return [protocol.decode(raw) for _at, raw in self.frames if protocol.decode(raw)["t"] == kind]

    async def until(self, predicate, timeout=1.5):
        async def wait():
            while not predicate():
                self.changed.clear()
                if predicate():
                    return
                await self.changed.wait()
        await asyncio.wait_for(wait(), timeout)


@dataclass
class RoomHarness:
    target: ModuleType
    app: Any
    registry: Any
    room: Any
    contexts: list[Any]
    sockets: list[Socket]

    def report(self, number, *, state=protocol.DOWNLOAD_RUNNING, intent=None):
        return protocol.message(
            protocol.DOWNLOAD_REPORT, state=state,
            share=number / 10_000, bytes=number, total=10_000, speed=number * 2,
            revision=self.room.source.revision,
            intent=self.room.playback.intent if intent is None else intent,
        )

    async def send(self, index, number, **fields):
        await self.target.handle_download_report(self.contexts[index], self.report(number, **fields))


@pytest_asyncio.fixture
async def room_factory(target, tmp_path):
    apps = []

    def create(count=10):
        app = target.create_app(
            upload_root=tmp_path / str(len(apps)) / "uploads",
            public_base="https://test.invalid/watch",
            storage_options={"free_reserve_bytes": 1},
        )
        apps.append(app)
        registry = app[target.REGISTRY_KEY]
        sockets = [Socket() for _ in range(count)]
        contexts = [target.Connection(app, socket) for socket in sockets]
        for index, context in enumerate(contexts):
            context.greeted = True
            context.peer.name = f"Участник {index} 😀"
            registry.add_peer(context.peer)
            app[target.SOCKETS_KEY][context.peer.id] = context.socket
        room = registry.create(contexts[0].peer)
        for context in contexts[1:]:
            registry.join(room.code, context.peer)
        room.set_source(protocol.SOURCE_URL, "https://example.invalid/first.mp4", "Первый")
        room.restart_playback(target.server_time_ms())
        for context in contexts:
            context.peer.download_state = protocol.DOWNLOAD_RUNNING
        return RoomHarness(target, app, registry, room, contexts, sockets)

    try:
        yield create
    finally:
        for app in apps:
            await target.close_sockets(app)
            await target.stop_background(app)


def _count_encodes(monkeypatch, kind):
    encoded = []
    original = protocol.encode

    def observe(payload):
        raw = original(payload)
        if payload["t"] == kind:
            encoded.append(raw)
        return raw

    monkeypatch.setattr(protocol, "encode", observe)
    return encoded


async def test_one_broadcast_encodes_once_and_sends_identical_bytes(room_factory, monkeypatch):
    h = room_factory()
    encoded = _count_encodes(monkeypatch, protocol.PEERS_STATE)
    payload = h.target.peers_state_message(h.room, h.registry.peers_of(h.room))
    original = json.dumps(payload, ensure_ascii=False, sort_keys=True)
    await h.target.broadcast(h.app, h.room, payload)
    assert len(encoded) == 1, f"one unchanged broadcast was encoded {len(encoded)} times for 10 peers"
    assert [socket.frames[0][1] for socket in h.sockets] == encoded * 10
    assert json.dumps(payload, ensure_ascii=False, sort_keys=True) == original


async def test_ten_peers_numeric_burst_has_two_room_frames_and_latest_values(
    room_factory, monkeypatch, capsys,
):
    h = room_factory()
    encoded = _count_encodes(monkeypatch, protocol.PEERS_STATE)
    for round_number in range(12):
        for index in range(10):
            await h.send(index, round_number * 10 + index + 1)
            assert h.contexts[index].peer.download_bytes == round_number * 10 + index + 1
    wanted = {context.peer.id: 111 + index for index, context in enumerate(h.contexts)}

    def latest():
        states = h.sockets[0].decoded()
        return bool(states) and {p["id"]: p["downloadBytes"] for p in states[-1]["peers"]} == wanted

    await h.sockets[0].until(latest)
    deliveries = sum(len(socket.frames) for socket in h.sockets)
    byte_count = sum(len(raw.encode("utf-8")) for socket in h.sockets for _at, raw in socket.frames)
    with capsys.disabled():
        print("COALESCING_COST " + json.dumps({
            "revision": os.environ.get("MDA_TEST_MAIN_REVISION", "working"),
            "peers": 10, "reports": 120, "encodes": len(encoded),
            "frames": deliveries, "json_bytes": byte_count,
        }, sort_keys=True))
    assert len(h.sockets[0].frames) <= 2, "numeric reports must coalesce per room, not per peer"
    assert deliveries <= 20
    assert len(encoded) == len(h.sockets[0].frames)
    # A completed burst has no periodic empty repeats.
    before = [len(socket.frames) for socket in h.sockets]
    await asyncio.sleep(0.58)
    assert [len(socket.frames) for socket in h.sockets] == before


async def _prime_numeric(h):
    await h.send(0, 1)
    await h.sockets[0].until(lambda: bool(h.sockets[0].decoded()))
    for socket in h.sockets:
        socket.frames.clear()
    await h.send(0, 2)


@pytest.mark.parametrize("state", [
    protocol.DOWNLOAD_IDLE, protocol.DOWNLOAD_PLAYABLE,
    protocol.DOWNLOAD_READY, protocol.DOWNLOAD_FAILED,
])
async def test_state_change_overtakes_pending_numeric_progress(room_factory, state):
    h = room_factory(2)
    await _prime_numeric(h)
    await asyncio.wait_for(h.send(0, 37, state=state), 0.2)
    frames = h.sockets[1].decoded()
    assert frames and frames[-1]["peers"][0]["download"] == state
    assert frames[-1]["peers"][0]["downloadBytes"] == 37
    assert frames[-1]["peers"][0]["downloadShare"] == (1.0 if state == protocol.DOWNLOAD_READY else 0.0037)
    # An already queued snapshot must not reappear after this newer state.
    before = len(frames)
    await asyncio.sleep(0.58)
    assert len(h.sockets[1].decoded()) == before


async def test_same_playable_state_for_new_intent_commits_before_numeric_timer(room_factory):
    h = room_factory(2)
    await _prime_numeric(h)
    current = h.room.playback.intent + 1
    h.room.playback.intent = current
    h.room.playback.pending = True
    h.room.playback.auto_resume = True
    h.contexts[0].peer.download_state = protocol.DOWNLOAD_PLAYABLE
    h.contexts[0].peer.buffer_intent = current - 1
    h.contexts[1].peer.download_state = protocol.DOWNLOAD_READY
    h.contexts[1].peer.buffer_intent = current
    await asyncio.wait_for(h.send(0, 40, state=protocol.DOWNLOAD_PLAYABLE), 0.2)
    assert not h.room.playback.pending and not h.room.playback.auto_resume
    states = h.sockets[1].decoded()
    assert states[-1]["peers"][0]["bufferIntent"] == current
    starts = h.sockets[1].decoded(protocol.PLAYBACK)
    assert len(starts) == 1 and starts[0]["action"] == protocol.PLAY
    assert starts[0]["by"] == "" and starts[0]["intent"] == current
    assert not starts[0]["pending"]


async def test_rights_errors_control_and_membership_remain_immediate(room_factory):
    h = room_factory(3)
    await _prime_numeric(h)
    host, guest, other = h.contexts
    await asyncio.wait_for(host.dispatch_decoded(protocol.message(
        protocol.CONTROL_RIGHT, peer=guest.peer.id, allowed=True,
    )), 0.2)
    states = h.sockets[2].decoded()
    assert next(p for p in states[-1]["peers"] if p["id"] == guest.peer.id)["canControl"]
    await asyncio.wait_for(guest.dispatch_decoded(protocol.message(
        protocol.CONTROL, action=protocol.SEEK, position=13.0,
    )), 0.2)
    assert h.sockets[2].decoded(protocol.PLAYBACK)[-1]["position"] == 13.0
    await asyncio.wait_for(other.dispatch_decoded(protocol.message(
        protocol.CONTROL, action=protocol.PAUSE, position=13.0,
    )), 0.2)
    assert h.sockets[2].decoded(protocol.ERROR)[-1]["code"] == protocol.ERR_NOT_HOST
    assert h.sockets[0].decoded(protocol.ERROR) == h.sockets[1].decoded(protocol.ERROR) == []
    await asyncio.wait_for(guest.dispatch_decoded(protocol.message(protocol.LEAVE_ROOM)), 0.2)
    assert h.sockets[0].decoded(protocol.PEER_LEFT)[-1]["peer_id"] == guest.peer.id
    await asyncio.wait_for(guest.dispatch_decoded(protocol.message(
        protocol.JOIN_ROOM, code=h.room.code,
    )), 0.2)
    assert h.sockets[1].decoded(protocol.ROOM)[-1]["code"] == h.room.code
    assert h.sockets[0].decoded(protocol.PEER_JOINED)[-1]["peer"]["id"] == guest.peer.id


async def test_pending_snapshot_cannot_restore_previous_source_or_departed_peer(room_factory):
    h = room_factory(3)
    await _prime_numeric(h)
    old_revision = h.room.source.revision
    await h.contexts[0].dispatch_decoded(protocol.message(
        protocol.SET_SOURCE, kind=protocol.SOURCE_URL,
        url="https://example.invalid/second.mp4", title="Второй",
    ))
    assert h.room.source.revision > old_revision
    await h.contexts[1].dispatch_decoded(protocol.message(protocol.LEAVE_ROOM))
    checkpoint = len(h.sockets[0].frames)
    # New progress leaves a dirty snapshot after the immediate departure.
    await h.send(2, 17)
    await h.sockets[0].until(lambda: any(
        any(p["id"] == h.contexts[2].peer.id and p["downloadBytes"] == 17 for p in state["peers"])
        for state in h.sockets[0].decoded()
    ))
    await asyncio.sleep(0.58)
    states = [protocol.decode(raw) for _at, raw in h.sockets[0].frames[checkpoint:]
              if protocol.decode(raw)["t"] == protocol.PEERS_STATE]
    assert states
    for state in states:
        by_id = {peer["id"]: peer for peer in state["peers"]}
        assert set(by_id) == {h.contexts[0].peer.id, h.contexts[2].peer.id}
        assert by_id[h.contexts[0].peer.id]["downloadBytes"] == 0
        assert by_id[h.contexts[2].peer.id]["downloadBytes"] == 17


@pytest.mark.parametrize("operation", ["room_removal", "shutdown"])
async def test_pending_room_work_is_bounded_and_cleaned(room_factory, operation):
    h = room_factory(2)
    before = set(asyncio.all_tasks())
    await _prime_numeric(h)
    for number in range(3, 103):
        await h.send(number % 2, number)
    pending = set(asyncio.all_tasks()) - before
    assert len(pending) <= 1, "a burst must not create one waiting task per report or peer"
    if operation == "room_removal":
        await h.target.remove_room_resources(h.app, [h.room.code])
    else:
        await h.target.stop_background(h.app)
    after = [len(socket.frames) for socket in h.sockets]
    await asyncio.sleep(0.58)
    assert [len(socket.frames) for socket in h.sockets] == after
    assert not [task for task in asyncio.all_tasks() - before if not task.done()]


async def test_slow_numeric_delivery_is_parallel_and_cannot_follow_a_newer_state(room_factory):
    h = room_factory(2)
    await _prime_numeric(h)
    slow, fast = h.sockets
    slow.block = asyncio.Event()
    slow.entered.clear()
    await h.send(0, 3)
    await asyncio.wait_for(slow.entered.wait(), 1.5)
    await fast.until(lambda: any(
        frame["peers"][0]["downloadBytes"] == 3 for frame in fast.decoded()
    ))
    assert not slow.frames
    urgent = asyncio.create_task(h.send(0, 91, state=protocol.DOWNLOAD_READY))
    try:
        await fast.until(lambda: any(
            frame["peers"][0]["download"] == protocol.DOWNLOAD_READY for frame in fast.decoded()
        ), timeout=0.2)
    finally:
        slow.block.set()
        await asyncio.wait_for(urgent, 1)
    assert slow.decoded()[-1]["peers"][0]["download"] == protocol.DOWNLOAD_READY
    assert not any(frame["peers"][0]["downloadBytes"] in (2, 3) for frame in slow.decoded())


async def test_continuous_numeric_updates_are_limited_to_two_per_second(room_factory):
    h = room_factory(2)
    for number in range(1, 23):
        await h.send(number % 2, number)
        await asyncio.sleep(0.06)
    await h.sockets[0].until(lambda: any(
        {p["downloadBytes"] for p in state["peers"]} == {21, 22}
        for state in h.sockets[0].decoded()
    ))
    moments = [at for at, raw in h.sockets[0].frames if protocol.decode(raw)["t"] == protocol.PEERS_STATE]
    assert 2 <= len(moments) <= 4
    assert all(new - old >= 0.47 for old, new in pairwise(moments)), moments


async def test_no_changes_and_no_recipients_do_not_encode_or_schedule(room_factory, monkeypatch):
    h = room_factory(2)
    await _prime_numeric(h)
    await h.sockets[0].until(lambda: any(
        state["peers"][0]["downloadBytes"] == 2 for state in h.sockets[0].decoded()
    ))
    encoded = _count_encodes(monkeypatch, protocol.PEERS_STATE)
    before = set(asyncio.all_tasks())
    await h.send(0, 2)
    assert not (set(asyncio.all_tasks()) - before)
    assert encoded == []
    for socket in h.sockets:
        socket.closed = True
    await h.target.broadcast_members(h.app, h.room, h.registry)
    assert encoded == []


async def test_numeric_report_commits_ready_barrier_while_members_socket_is_slow(room_factory):
    h = room_factory(2)
    current = h.room.playback.intent
    for context in h.contexts:
        context.peer.download_state = protocol.DOWNLOAD_READY
        context.peer.buffer_intent = current
    slow, fast = h.sockets
    slow.block = asyncio.Event()
    h.room.playback.pending = True
    h.room.playback.auto_resume = True
    report = asyncio.create_task(h.send(0, 3, state=protocol.DOWNLOAD_READY))
    try:
        await fast.until(lambda: bool(fast.decoded(protocol.PLAYBACK)), timeout=0.2)
        assert not h.room.playback.pending
        assert fast.decoded(protocol.PLAYBACK)[-1]["by"] == ""
        assert slow.frames == []
    finally:
        slow.block.set()
        await asyncio.wait_for(report, 1)


@pytest.mark.parametrize("seed", [31, 97, 211])
async def test_live_room_concurrent_reports_seek_source_leave_and_rejoin(
    target, tmp_path, monkeypatch, wire_client, seed,
):
    """One actual server, interleaved clients and a stale report after source replacement."""
    import random

    from aiohttp import web
    from aiohttp.test_utils import TestClient, TestServer

    wire = []
    original_send = web.WebSocketResponse.send_str

    async def observe(socket, raw, compress=None):
        wire.append((time.monotonic(), protocol.decode(raw)))
        return await original_send(socket, raw, compress=compress)

    monkeypatch.setattr(web.WebSocketResponse, "send_str", observe)
    monkeypatch.setattr(target, "STATE_BROADCAST_SECONDS", 10)
    app = target.create_app(
        upload_root=tmp_path / "uploads", public_base="https://test.invalid/watch",
        storage_options={"free_reserve_bytes": 1},
    )
    before = set(asyncio.all_tasks())
    async with TestClient(TestServer(app)) as client:
        people = []
        try:
            for index in range(3):
                person = wire_client(await client.ws_connect("/ws"))
                people.append(person)
                await person.hello(f"Seed {seed} peer {index}")
            host, leaving, guest = people
            code = await host.create_room()
            await leaving.join_room(code)
            await guest.join_room(code)
            await host.send(protocol.SET_SOURCE, kind=protocol.SOURCE_URL,
                            url="https://example.invalid/before.mp4")
            first = await host.expect(protocol.SOURCE)
            old_revision = first["revision"]
            room = app[target.REGISTRY_KEY].room_of(app[target.REGISTRY_KEY].peer(host.peer_id))
            assert room is not None

            async def reports(person, index):
                numbers = list(range(10))
                random.Random(seed + index).shuffle(numbers)
                for number in numbers:
                    await person.send(
                        protocol.DOWNLOAD_REPORT, state=protocol.DOWNLOAD_RUNNING,
                        share=0.9, bytes=9000 + number, total=10_000, speed=120,
                        revision=old_revision, intent=first["playback"]["intent"],
                    )
                    await asyncio.sleep(0)

            await asyncio.gather(
                reports(host, 0), reports(guest, 1),
                host.send(protocol.CONTROL, action=protocol.SEEK, position=37.0),
                leaving.send(protocol.LEAVE_ROOM),
            )
            await asyncio.gather(*(person.settle() for person in people))
            assert leaving.peer_id not in room.member_ids
            await host.send(protocol.SET_SOURCE, kind=protocol.SOURCE_URL,
                            url="https://example.invalid/after.mp4")
            second = await host.expect(protocol.SOURCE)
            assert second["revision"] > old_revision
            # Windows' monotonic clock can give successive sends the same
            # timestamp. The wire checkpoint is an exact source boundary.
            changed_index = len(wire)
            await leaving.join_room(code)
            await leaving.settle()
            await host.send(protocol.CONTROL, action=protocol.PLAY, position=0.0)
            await host.settle()
            assert room.playback.pending

            for person in people:
                # A late READY for the previous source must not satisfy the new barrier.
                await person.send(
                    protocol.DOWNLOAD_REPORT, state=protocol.DOWNLOAD_READY, share=1.0,
                    bytes=9999, total=10_000, revision=old_revision,
                    intent=first["playback"]["intent"],
                )
                await person.settle()
            assert room.playback.pending
            for index, person in enumerate(people):
                await person.send(
                    protocol.DOWNLOAD_REPORT, state=protocol.DOWNLOAD_READY, share=1.0,
                    bytes=100 + index, total=10_000, revision=second["revision"],
                    intent=room.playback.intent,
                )
            await asyncio.gather(*(person.settle() for person in people))
            assert not room.playback.pending and not room.playback.paused
            await asyncio.sleep(0.58)
            await host.settle()
            states = [frame for _at, frame in wire[changed_index:] if frame["t"] == protocol.PEERS_STATE]
            assert states
            assert all(peer["downloadBytes"] < 9000 for state in states for peer in state["peers"]), {
                "old_revision": old_revision, "new_revision": second["revision"],
                "actual_revision": room.source.revision,
                "states": [[(p["id"], p["downloadBytes"], p["download"]) for p in state["peers"]]
                           for state in states],
            }
            latest = states[-1]
            assert {peer["id"] for peer in latest["peers"]} == {person.peer_id for person in people}
            assert {peer["downloadBytes"] for peer in latest["peers"]} == {100, 101, 102}
            starts = [frame for _at, frame in wire[changed_index:] if frame["t"] == protocol.PLAYBACK
                      and frame.get("by") == "" and frame.get("action") == protocol.PLAY]
            assert len(starts) == 3, "one committed PLAY delivered once to each of three peers"
        finally:
            await asyncio.gather(*(person.socket.close() for person in people))
    # Closing TestServer executes production cleanup; no per-room timer survives it.
    await asyncio.sleep(0)
    assert not [task for task in asyncio.all_tasks() - before if not task.done()]


