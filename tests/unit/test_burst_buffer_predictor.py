"""Browser fetch bursts must not turn a healthy reserve into room pause loops.

Real AdaptiveSpeed and WatchSession consume measured media seconds. The pipe
has a continuous playhead, instantaneous refill batches and delayed samples;
the room replies only after an actual request, through normal PLAYBACK frames.
"""

from __future__ import annotations

from bisect import bisect_right
from types import SimpleNamespace

import pytest
from PySide6.QtCore import QCoreApplication

from mediadl.watch import protocol
from mediadl.watch import session as session_module
from mediadl.watch.sync import BufferSample
from tests.unit.test_watch_session import FakePlayer, FakeRoom


@pytest.fixture
def scene(monkeypatch):
    QCoreApplication.instance() or QCoreApplication([])
    clock = [1000.0]
    monkeypatch.setattr(session_module, "time", SimpleNamespace(
        monotonic=lambda: clock[0], monotonic_ns=lambda: round(clock[0] * 1_000_000_000),
    ))
    room, player = FakeRoom(), FakePlayer()
    session = session_module.WatchSession(room, player)
    session._source_revision = 7
    session._command_latency = 0.5
    revision = [1]

    def playback(*, paused=False, pending=False, intent=3, position=None):
        revision[0] += 1
        room.playbackReceived.emit(protocol.message(
            protocol.PLAYBACK, action=protocol.PAUSE if paused else protocol.PLAY,
            by=room.peer_id, source_revision=session._source_revision,
            revision=revision[0], intent=intent,
            position=session.room_position if position is None else position,
            paused=paused, pending=pending, auto_resume=pending, at_ms=round(room.now),
        ))

    playback(position=100.0)
    session.set_media_complete(False)
    player.pauses.clear()
    player.seeks.clear()
    yield SimpleNamespace(clock=clock, room=room, player=player, session=session, playback=playback)
    session.stop()
    session.deleteLater()
    room.deleteLater()
    QCoreApplication.processEvents()


class _Pipe:
    def __init__(self, scene, *, ahead=7.7, period=3.5, batch=3.8):
        self.scene = scene
        self.start = self.now = scene.clock[0]
        self.end = scene.player.position + ahead
        self.period, self.batch = period, batch
        self.next_burst = self.now + period
        self.history = []
        self.stalls = 0
        self.minimum = ahead
        self.record()

    @property
    def ahead(self):
        return max(0.0, self.end - self.scene.player.position)

    def record(self):
        player = self.scene.player
        self.history.append((self.now, player.position, self.end, 0.0 if player.paused else player.speed))
        self.minimum = min(self.minimum, self.ahead)

    def move(self, seconds):
        target = self.now + seconds
        player = self.scene.player
        while self.now < target - 1e-9:
            until = min(target, self.next_burst)
            wanted = 0.0 if player.paused else player.speed * (until - self.now)
            available = self.ahead
            self.stalls += int(wanted > available + 1e-9)
            player.drift_to(player.position + min(wanted, available))
            self.now = until
            self.scene.clock[0] = until
            self.scene.room.now = 100_000 + round((until - self.start) * 1000)
            self.record()
            if abs(until - self.next_burst) < 1e-8:
                self.end += self.batch
                self.next_burst += self.period
                self.record()

    def sample(self, age=0.3):
        measured = self.now - age
        index = max(0, bisect_right([row[0] for row in self.history], measured) - 1)
        at, position, end, speed = self.history[index]
        position += min(max(0.0, end - position), max(0.0, measured - at) * speed)
        return BufferSample(max(0.0, end - position), measured)


@pytest.mark.parametrize("drift", [0.0, 0.5], ids=["in-sync", "catch-up"])
def test_burst_refill_with_medium_reserve_does_not_create_room_pause_play_cycles(scene, drift):
    scene.player.drift_to(scene.session.room_position - drift)
    pipe = _Pipe(scene)
    replied = 0
    speeds = []
    steps = (0.2, 0.6, 0.4, 0.5, 0.3)
    for index in range(140):  #56 seconds, matching the observed live episode.
        pipe.move(steps[index % len(steps)])
        scene.player.buffer_sample = pipe.sample()
        scene.player.position_age_ms = 0.0
        scene.session.tick()
        speeds.append(scene.player.speed)
        # Ordinary server processing happens after request_buffer returned.
        # Existing buffered data permits an immediate authoritative PLAY;
        # repeated requests therefore produce the observed intent loop.
        if len(scene.room.buffer_requests) > replied:
            replied = len(scene.room.buffer_requests)
            target, intent = scene.session.room_position, scene.session.anchor.intent + 1
            scene.playback(paused=True, pending=True, intent=intent, position=target)
            scene.playback(intent=intent, position=target)
        pipe.record()
    assert pipe.minimum > 3.0 and pipe.stalls == 0, (pipe.minimum, pipe.stalls)
    assert scene.room.sent == [], "predictor gained manual room control"
    assert not scene.room.buffer_requests, (
        f"healthy burst pipe generated {len(scene.room.buffer_requests)} barriers; "
        f"minimum stock={pipe.minimum:.3f}s, starvation={pipe.stalls}"
    )
    assert scene.player.pauses == [], "healthy buffered playback was paused by prediction"
    assert all(0.975 - 1e-9 <= speed <= 1.025 + 1e-9 for speed in speeds)
    if drift:
        assert max(speeds) > 1.01, "avoiding pauses disabled ordinary speed correction"


@pytest.mark.parametrize("latency", [0.0, 1.2])
def test_a_really_stopped_input_requests_one_barrier_before_positive_reserve_is_exhausted(scene, latency):
    scene.session._command_latency = latency
    pipe = _Pipe(scene, ahead=7.0, period=1000.0, batch=0.0)
    first_request_ahead = None
    for _ in range(14):
        pipe.move(0.5)
        scene.player.buffer_sample = pipe.sample()
        scene.session.tick()
        if scene.room.buffer_requests and first_request_ahead is None:
            first_request_ahead = pipe.ahead
        pipe.record()
    assert first_request_ahead is not None and first_request_ahead > 0.0
    assert scene.room.buffer_requests == [3], "one real shortage became per-tick buffer polling"
    assert scene.room.sent == []


@pytest.mark.parametrize("guard", ["complete", "stale", "future", "nan", "manual-pause"])
def test_non_network_or_invalid_samples_do_not_invent_buffer_requests(scene, guard):
    if guard == "complete":
        scene.session.set_media_complete(True)
    if guard == "manual-pause":
        scene.playback(paused=True)
        scene.player.buffering = True
    for _ in range(8):
        now = scene.clock[0]
        measured = now - 5 if guard == "stale" else now + 5 if guard == "future" else now
        ahead = float("nan") if guard == "nan" else 0.0
        scene.player.buffer_sample = BufferSample(ahead, measured)
        scene.session.tick()
        scene.clock[0] += 0.5
        scene.room.now += 500
    assert scene.room.buffer_requests == []


def test_real_buffering_guard_still_follows_new_authoritative_source_and_intent(scene):
    scene.player.buffering = True
    for _ in range(8):
        scene.session.tick()
    assert scene.room.buffer_requests == [3]
    scene.playback(paused=True, pending=True, intent=4)
    for _ in range(8):
        scene.session.tick()
    assert scene.room.buffer_requests == [3]
    scene.player.buffering = False
    scene.player.buffer_sample = BufferSample(8.0, scene.clock[0])
    scene.playback(intent=4)
    scene.session.tick()
    assert scene.room.buffer_requests == [3]
    scene.room.sourceReceived.emit(protocol.message(
        protocol.SOURCE, kind=protocol.SOURCE_URL, url="https://example.invalid/test",
        title="", revision=8,
        playback={"position": scene.player.position, "paused": False,
                  "intent": 5, "at_ms": scene.room.now},
    ))
    scene.player.buffering = True
    for _ in range(8):
        scene.session.tick()
    assert scene.room.buffer_requests == [3, 5], "old shortage latch hid the new source's real buffering"
    assert scene.room.sent == []
