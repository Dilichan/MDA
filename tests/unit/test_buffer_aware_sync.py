"""A room must not empty a measured media buffer while correcting its clock.

The virtual pipe accounts in media seconds, independent of container bitrate.
It tests starvation and room error together; it is not a throughput benchmark.
"""

from __future__ import annotations

import importlib.util
import os
import subprocess
import sys
from itertools import pairwise
from pathlib import Path
from types import SimpleNamespace

import pytest
from PySide6.QtCore import QCoreApplication

from mediadl.watch import protocol
from mediadl.watch import session as session_module
from mediadl.watch import sync as sync_module
from tests.unit.test_watch_session import FakePlayer, FakeRoom


def sample(ahead: float, measured_at: float):
    # Reverse checks load the former module in an isolated runner. Its absent
    # input must expose the old behaviour, not fail only on a missing import.
    sample_type = getattr(sync_module, "BufferSample", SimpleNamespace)
    return sample_type(ahead_seconds=ahead, measured_at=measured_at)


@pytest.fixture
def engines(tmp_path, monkeypatch):
    revision = os.environ.get("MDA_TEST_BUFFER_REVISION")
    if not revision:
        return sync_module, session_module
    modules = []
    for filename in ("sync", "session"):
        source = subprocess.run(
            ["git", "show", f"{revision}:src/mediadl/watch/{filename}.py"],
            cwd=Path(__file__).resolve().parents[2], check=True, capture_output=True,
        ).stdout
        path = tmp_path / f"buffer_baseline_{filename}.py"
        path.write_bytes(source)
        name = f"mediadl.watch.buffer_baseline_{filename}"
        spec = importlib.util.spec_from_file_location(name, path)
        assert spec is not None and spec.loader is not None
        module = importlib.util.module_from_spec(spec)
        monkeypatch.setitem(sys.modules, name, module)
        spec.loader.exec_module(module)
        modules.append(module)
    modules[1].AdaptiveSpeed = modules[0].AdaptiveSpeed
    return tuple(modules)


def running_session(engines):
    room, player = FakeRoom(), FakePlayer()
    session = engines[1].WatchSession(room, player)
    room.playbackReceived.emit(protocol.message(
        protocol.PLAYBACK, action=protocol.PLAY, position=100.0,
        paused=False, at_ms=room.now,
    ))
    player._paused = False
    return room, player, session


@pytest.fixture
def clock(monkeypatch, engines):
    QCoreApplication.instance() or QCoreApplication([])
    now = [1_000.0]
    monkeypatch.setattr(
        engines[1], "time",
        SimpleNamespace(
            monotonic=lambda: now[0],
            monotonic_ns=lambda: int(now[0] * 1_000_000_000),
        ),
    )
    return now


def complete_media(session, complete: bool) -> None:
    setter = getattr(session, "set_media_complete", None)
    if setter is not None:
        setter(complete)


def assert_slew(speeds: list[float], step: float = 0.5) -> None:
    maximum = sync_module.SPEED_SLEW_PER_SECOND * step
    assert all(abs(after - before) <= maximum + 1e-9
               for before, after in pairwise(speeds)), speeds


def test_catchup_does_not_starve_a_pipe_that_sustains_normal_playback(clock, engines):
    """1.01 media s/s can sustain 1x, but cannot sustain 1.025x indefinitely."""
    room, player, session = running_session(engines)
    complete_media(session, False)
    player.drift_to(session.room_position - 0.5)
    ahead = 0.10
    stalls = 0
    speeds = [1.0]
    errors = []
    recovery_speeds = []
    try:
        for index in range(80):
            player.buffer_sample = sample(ahead, clock[0])
            player.cache_duration = ahead
            player.position_age_ms = 0.0
            session.tick()
            speeds.append(player.speed)
            incoming = 1.01 if index < 40 else 1.5
            if index >= 40:
                recovery_speeds.append(player.speed)
            available = ahead + incoming * 0.5
            wanted = player.speed * 0.5
            moved = min(wanted, available)
            stalls += int(moved + 1e-9 < wanted)
            ahead = max(0.0, available - moved)
            player.drift_to(player.position + moved)
            clock[0] += 0.5
            room.now += 500
            errors.append(session.room_position - player.position)
        assert stalls == 0, f"catch-up emptied a sustainable pipe {stalls} times"
        assert max(errors) <= 0.5 + 1e-6, errors
        assert errors[-1] < 0.5, "protection never resumed correction"
        assert max(recovery_speeds) > 1.01, "restored buffer never allows catch-up"
        assert_slew(speeds)
    finally:
        session.stop()


@pytest.mark.parametrize("complete", [False, True])
def test_full_local_copy_bypasses_a_small_demux_cache(clock, engines, complete):
    room, player, session = running_session(engines)
    complete_media(session, complete)
    speeds = [1.0]
    try:
        for _ in range(8):
            player.buffer_sample = sample(0.0, clock[0])
            player.cache_duration = 0.0
            player.position_age_ms = 0.0
            player.drift_to(session.room_position - 0.5)
            session.tick()
            speeds.append(player.speed)
            clock[0] += 0.5
            room.now += 500
        if complete:
            assert speeds[-1] >= 1.015, "finished file was treated as a starved network"
        else:
            assert max(speeds) <= 1.0, "zero measured network buffer still accelerates"
        assert_slew(speeds)
    finally:
        session.stop()


@pytest.mark.parametrize("telemetry", ["missing", "stale", "future", "nan", "negative"])
def test_unknown_or_invalid_buffer_does_not_disable_existing_correction(clock, engines, telemetry):
    room, player, session = running_session(engines)
    complete_media(session, False)
    try:
        for _ in range(8):
            player.buffer_sample = {
                "missing": None,
                "stale": sample(0.0, clock[0] - 5.0),
                "future": sample(0.0, clock[0] + 5.0),
                "nan": sample(float("nan"), clock[0]),
                "negative": sample(-1.0, clock[0]),
            }[telemetry]
            player.drift_to(session.room_position - 0.5)
            session.tick()
            clock[0] += 0.5
            room.now += 500
        assert player.speed >= 1.015
    finally:
        session.stop()


def test_falling_buffer_relaxes_an_existing_ramp_without_a_speed_jump(clock, engines):
    room, player, session = running_session(engines)
    complete_media(session, False)
    speeds = [1.0]
    try:
        for ahead in [20.0] * 8 + [0.01] * 8 + [20.0] * 8:
            player.buffer_sample = sample(ahead, clock[0])
            player.position_age_ms = 0.0
            player.drift_to(session.room_position - 0.5)
            session.tick()
            speeds.append(player.speed)
            clock[0] += 0.5
            room.now += 500
        assert speeds[8] > 1.015
        assert speeds[16] <= 1.0, "falling stock never constrained existing catch-up"
        assert speeds[24] > 1.015, "a replenished stock left correction disabled"
        assert_slew(speeds)
    finally:
        session.stop()


def test_vbr_totals_do_not_turn_byte_fraction_into_playable_seconds(clock, engines):
    room, player, session = running_session(engines)
    complete_media(session, False)
    # Most bytes can belong to scenes far away from the playhead. Only the
    # demuxer's continuous 0 s is a known reserve here, not 90% * duration.
    player.duration = 600.0
    player.downloaded_bytes = 900_000_000
    player.total_bytes = 1_000_000_000
    player.cache_speed = 40_000_000
    try:
        for _ in range(8):
            player.buffer_sample = sample(0.0, clock[0])
            player.drift_to(session.room_position - 0.5)
            session.tick()
            clock[0] += 0.5
            room.now += 500
        assert player.speed <= 1.0
    finally:
        session.stop()


@pytest.mark.parametrize("latency", [0.0, 0.5, 2.0])
def test_command_delay_never_makes_the_buffer_limit_more_aggressive(latency):
    regulator = sync_module.AdaptiveSpeed()
    reference = sync_module.AdaptiveSpeed()
    times = [1_000.0 + index * 0.5 for index in range(16)]
    limited, undelayed = [], []
    for now in times:
        measured = sample(0.10, now)
        limited.append(regulator.advance(
            0.5, 0.0, now, buffer=measured, command_latency=latency,
        ))
        undelayed.append(reference.advance(
            0.5, 0.0, now, buffer=measured, command_latency=0.0,
        ))
    assert all(delayed <= immediate + 1e-9
               for delayed, immediate in zip(limited, undelayed, strict=True))
    if latency > 0:
        assert any(delayed + 1e-6 < immediate
                   for delayed, immediate in zip(limited, undelayed, strict=True))
    assert_slew([1.0, *limited])


def test_bad_clock_confidence_still_relaxes_a_buffer_limited_ramp(clock, engines):
    room, player, session = running_session(engines)
    complete_media(session, False)
    speeds = [1.0]
    try:
        for uncertainty in [0.0] * 8 + [0.5] * 8:
            player.buffer_sample = sample(20.0, clock[0])
            player.drift_to(session.room_position - 0.5)
            session._set_nudge_speed(0.5, uncertainty=uncertainty)
            speeds.append(player.speed)
            clock[0] += 0.5
            room.now += 500
        assert speeds[8] > 1.015
        assert speeds[-1] == pytest.approx(1.0)
        assert_slew(speeds)
    finally:
        session.stop()


def test_runtime_buffering_requests_one_room_barrier_per_source_and_intent(clock, engines):
    room, player, session = running_session(engines)
    complete_media(session, False)
    player.buffering = True
    session._source_revision = 7
    session._anchor.intent = 3
    try:
        for _ in range(20):
            session.tick()
            clock[0] += 0.5
            room.now += 500
        assert room.buffer_requests == [3], "runtime shortage was lost or became polling"
        session._anchor.intent = 4
        session.tick()
        assert room.buffer_requests == [3, 4]
        assert room.sent == [], "guest shortage was sent as a user CONTROL command"
    finally:
        session.stop()


@pytest.mark.parametrize("reason", [
    "complete", "paused", "sleep", "seeking", "pending", "unconfirmed-start",
])
def test_no_runtime_request_for_non_network_wait_or_during_lifecycle(clock, engines, reason):
    room, player, session = running_session(engines)
    player.buffering = True
    session._source_revision = 7
    session._anchor.intent = 3
    complete_media(session, reason == "complete")
    if reason == "paused":
        session._anchor.paused = True
    elif reason == "sleep":
        session.system_suspend()
    elif reason == "seeking":
        player.seeking = True
    elif reason == "pending":
        session._anchor.pending = True
    elif reason == "unconfirmed-start":
        player.play_confirmation_pending = True
    try:
        session.tick()  # Includes an event already queued when sleep was received.
        assert room.buffer_requests == []
    finally:
        session.stop()


def test_failed_barrier_send_is_retried_after_transport_returns(clock, engines):
    room, player, session = running_session(engines)
    player.buffering = True
    accepted = [False]
    attempts = []

    def request(intent):
        attempts.append(intent)
        return accepted[0]

    room.request_buffer = request
    try:
        session.tick()
        accepted[0] = True
        session.tick()
        session.tick()
        assert len(attempts) == 2, "a failed write was remembered as server acceptance"
    finally:
        session.stop()


def test_real_runtime_buffering_completes_authoritative_barrier(clock, engines):
    """A sustainable 1x pipe limits catch-up; an actual stall requests a barrier.

    The reply is delivered after request_buffer returns, as a real server
    reply would be. The server chooses the position; the client cannot do so.
    """
    room, player, session = running_session(engines)
    complete_media(session, False)
    session._source_revision = 7
    session._anchor.intent = 3
    player.drift_to(session.room_position - 0.5)
    player.seeks.clear()
    player.exact_seeks.clear()
    windows = []
    session.bufferRequested.connect(windows.append)
    other_room, other_player, other = running_session(engines)
    other_room.peer_id = "another-guest"
    other._source_revision = 7
    other._anchor.intent = 3
    try:
        # Constant ahead means arrival == playback == 1 media second/s.
        # This is valid, current telemetry, not a first unknown estimate.
        for _ in range(20):
            player.buffer_sample = sample(0.03, clock[0])
            session.tick()
            assert player.speed == pytest.approx(1.0)
            player.drift_to(player.position + 0.5)
            clock[0] += 0.5
            room.now += 500
        assert room.buffer_requests == [], "a speed cap alone paused sustainable playback"
        player.buffering = True
        session.tick()
        player.buffering = False
        assert room.buffer_requests == [3], (
            "an actual runtime stall did not produce one "
            f"barrier event: {room.buffer_requests}"
        )
        assert session.room_position - player.position == pytest.approx(0.5)
        authoritative = session.room_position
        # The person can press Pause after BUFFER_NEEDED was written but
        # before the server's system PAUSE reply comes back on the socket.
        session.host_pause()
        pending_manual = list(session._local_controls)
        assert len(pending_manual) == 1
        assert pending_manual[0][0] == protocol.PAUSE
        other_room.now = room.now
        other_player.drift_to(authoritative - 0.5)
        other_player.seeks.clear()
        pause = protocol.message(
            protocol.PLAYBACK, action=protocol.PAUSE, by=room.peer_id,
            source_revision=7, revision=10, intent=4, position=authoritative,
            paused=True, pending=True, auto_resume=True, at_ms=room.now,
        )
        room.playbackReceived.emit(pause)
        other_room.playbackReceived.emit(pause)
        assert player.paused
        assert player.seeks == [authoritative], "own buffer barrier kept subsecond drift"
        assert player.exact_seeks == [True]
        assert windows == [authoritative]
        assert other_player.seeks == [], "another guest was forced to seek a small offset"
        assert list(session._local_controls) == pending_manual, (
            "system buffer PAUSE consumed an outstanding manual PAUSE acknowledgement"
        )

        room.playbackReceived.emit({
            **pause, "revision": 11, "auto_resume": False,
        })
        assert not session._local_controls
        assert not session.anchor.auto_resume

        # Ready data alone cannot resume while the authoritative barrier is
        # pending. READY/PLAYABLE -> PLAY itself belongs to server coverage.
        for _ in range(4):
            player.buffer_sample = sample(4.0, clock[0])
            session.tick()
            assert player.paused
            clock[0] += 0.5
            room.now += 500
        assert room.sent == [(protocol.PAUSE, authoritative - 0.5)]
        session.host_play()  # Only a new explicit action may resume this pause.
        room.playbackReceived.emit(protocol.message(
            protocol.PLAYBACK, action=protocol.PLAY, by=room.peer_id,
            source_revision=7, revision=12, intent=4, position=authoritative,
            paused=False, pending=False, auto_resume=False, at_ms=room.now,
        ))
        assert not player.paused
        for _ in range(8):
            player.buffer_sample = sample(4.0, clock[0])
            session.tick()
            assert session.room_position - player.position == pytest.approx(0.0)
            assert player.speed == pytest.approx(1.0)
            player.drift_to(player.position + 0.5)
            clock[0] += 0.5
            room.now += 500
        assert room.buffer_requests == [3], "the completed barrier became a request loop"

        # A normal manual pause, even by this peer, does not gain the own
        # buffer-barrier seek rule.
        player.seeks.clear()
        player.drift_to(session.room_position - 0.5)
        room.playbackReceived.emit(protocol.message(
            protocol.PLAYBACK, action=protocol.PAUSE, by=room.peer_id,
            source_revision=7, revision=13, intent=4, position=session.room_position,
            paused=True, pending=False, auto_resume=False, at_ms=room.now,
        ))
        assert player.seeks == []
    finally:
        session.stop()
        other.stop()
