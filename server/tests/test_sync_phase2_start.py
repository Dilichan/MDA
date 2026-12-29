"""The buffer barrier gives every peer one future server start timestamp."""

from __future__ import annotations

import asyncio
import time
from types import SimpleNamespace

from app import main, protocol
from app.rooms import Peer, RoomRegistry


def test_ready_barrier_broadcasts_one_bounded_future_start(monkeypatch):
    registry = RoomRegistry()
    host = Peer("abcdef12")
    registry.add_peer(host)
    room = registry.create(host)
    room.playback.position = 42.0
    room.playback.intent = 7
    room.playback.pending = True
    room.playback.auto_resume = True
    host.download_state = protocol.DOWNLOAD_READY
    host.buffer_intent = 7
    sent = []

    async def capture_broadcast(_app, _room, frame):
        sent.append(frame)

    monkeypatch.setattr(main, "broadcast", capture_broadcast)
    before = time.monotonic_ns() // 1_000_000
    assert asyncio.run(main.commit_buffer_if_ready({}, room, registry))
    after = time.monotonic_ns() // 1_000_000

    assert len(sent) == 1
    frame = sent[0]
    assert frame["t"] == protocol.PLAYBACK
    assert frame["action"] == protocol.PLAY
    assert frame["at_mono_ms"] == frame["start_at_mono_ms"]
    assert before + 150 <= frame["start_at_mono_ms"] <= after + 800
    assert frame["position"] == 42.0
    assert not frame["pending"]
    assert not room.playback.paused
    assert not asyncio.run(main.commit_buffer_if_ready({}, room, registry))
    assert len(sent) == 1


def test_state_ack_only_changes_current_start_budget_and_is_bounded(monkeypatch):
    registry = RoomRegistry()
    host = Peer("abcdef12")
    registry.add_peer(host)
    room = registry.create(host)
    room.playback.start_at_mono_ms = 123_456
    context = SimpleNamespace(app={}, registry=registry, peer=host)

    async def release(_app, _room):
        return None

    monkeypatch.setattr(main, "release_retired", release)
    report = {
        "position": 42.0, "paused": False,
        "start_lateness_ms": 100, "command_latency_ms": 300,
    }
    asyncio.run(main.handle_report_state(context, {
        **report, "start_at_mono_ms": 123_455,
    }))
    assert host.command_latency_ms == 0

    asyncio.run(main.handle_report_state(context, {
        **report, "start_at_mono_ms": 123_456,
    }))
    assert host.command_latency_ms == 300
    assert host.start_lateness_ms == 100
    assert main.scheduled_start_delay_ms([host]) >= 400

    asyncio.run(main.handle_report_state(context, {
        **report, "start_at_mono_ms": 123_456,
        "start_lateness_ms": 50_000, "command_latency_ms": 50_000,
    }))
    assert host.command_latency_ms <= 1_000
    assert host.start_lateness_ms <= 5_000
    assert main.scheduled_start_delay_ms([host]) <= 800
