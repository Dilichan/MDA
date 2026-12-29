"""The room changes playback rate gradually as confidence and drift change."""

from __future__ import annotations

from itertools import pairwise
from types import SimpleNamespace

import pytest
from PySide6.QtCore import QCoreApplication

from mediadl.watch import browser_player, protocol
from mediadl.watch import player as mpv_player
from mediadl.watch import session as session_module
from mediadl.watch.session import WatchSession
from mediadl.watch.sync import ServerClock
from tests.unit.test_watch_session import FakePlayer, FakeRoom


def running_session(*, monotonic_anchor: bool = False):
    QCoreApplication.instance() or QCoreApplication([])
    room = FakeRoom()
    player = FakePlayer()
    session = WatchSession(room, player)
    frame = protocol.message(
        protocol.PLAYBACK, action=protocol.PLAY, position=100.0,
        paused=False, at_ms=room.now,
    )
    if monotonic_anchor:
        frame["at_mono_ms"] = room.now
    room.playbackReceived.emit(frame)
    player._paused = False
    return room, player, session


def fake_monotonic(monkeypatch):
    clock = [1_000.0]
    monkeypatch.setattr(
        session_module, "time",
        SimpleNamespace(
            monotonic=lambda: clock[0],
            monotonic_ns=lambda: int(clock[0] * 1_000_000_000),
        ),
    )
    return clock


def tick_with_drift(room, player, session, drift, clock):
    clock[0] += 0.5
    room.now += 500
    player.drift_to(session.room_position - drift)
    session.tick()
    return player.speed


def assert_smooth(speeds, *, maximum_change=0.0101):
    assert all(abs(later - earlier) <= maximum_change
               for earlier, later in pairwise(speeds))


def test_normal_catchup_ramps_and_returns_to_unity_without_jump(monkeypatch):
    clock = fake_monotonic(monkeypatch)
    room, player, session = running_session()
    initial_seeks = len(player.seeks)
    speeds = [1.0]
    for _ in range(6):
        speeds.append(tick_with_drift(room, player, session, 0.5, clock))

    assert 1.015 <= speeds[-1] <= 1.03
    assert all(1.0 <= speed <= 1.03 for speed in speeds)
    assert_smooth(speeds)

    for _ in range(6):
        speeds.append(tick_with_drift(room, player, session, 0.0, clock))
    assert_smooth(speeds)
    assert speeds[-1] == pytest.approx(1.0)
    assert len(player.seeks) == initial_seeks


def test_uncertain_clock_relaxes_existing_correction_gradually(monkeypatch):
    clock = fake_monotonic(monkeypatch)
    uncertainty = [10]
    monkeypatch.setattr(
        ServerClock, "uncertainty_ms",
        lambda _clock, _now: uncertainty[0], raising=False,
    )
    room, player, session = running_session(monotonic_anchor=True)
    speeds = [1.0]
    for _ in range(5):
        speeds.append(tick_with_drift(room, player, session, 0.5, clock))
    assert speeds[-1] > 1.0

    uncertainty[0] = 300
    before_relax = speeds[-1]
    for _ in range(5):
        speeds.append(tick_with_drift(room, player, session, 0.2, clock))
    assert_smooth(speeds)
    assert 1.0 <= speeds[-1] < before_relax
    assert speeds[-1] == pytest.approx(1.0)


def test_small_alternating_noise_does_not_pump_playback_rate(monkeypatch):
    clock = fake_monotonic(monkeypatch)
    room, player, session = running_session()
    speeds = [tick_with_drift(room, player, session, drift, clock)
              for drift in (0.18, -0.18) * 5]
    assert all(abs(speed - 1.0) <= 0.005 for speed in speeds)


@pytest.mark.parametrize("limited_by", ["unseekable", "cooldown"])
def test_emergency_catchup_can_exceed_normal_cap_but_still_slews(monkeypatch, limited_by):
    clock = fake_monotonic(monkeypatch)
    room, player, session = running_session()
    if limited_by == "unseekable":
        player.seekable = False
    else:
        session._last_seek_at = clock[0]
    initial_seeks = len(player.seeks)
    speeds = [1.0]
    for _ in range(8):
        speeds.append(tick_with_drift(room, player, session, 4.0, clock))

    assert 1.03 < speeds[-1] <= 1.10
    assert_smooth(speeds)
    assert len(player.seeks) == initial_seeks


def test_player_backends_preserve_audio_pitch_during_rate_adjustment():
    assert mpv_player.BASE_OPTIONS["audio-pitch-correction"] == "yes"
    html = browser_player._PLAYER_HTML
    assert b"v.playbackRate=s.speed" in html
    assert b"v.preservesPitch=true" in html
