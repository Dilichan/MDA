"""Adaptive clock probes and browser position samples for room playback."""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from PySide6.QtCore import QCoreApplication

from mediadl.watch import browser_player, protocol, room_client
from mediadl.watch.room_client import RoomClient
from mediadl.watch.sync import ServerClock


def test_browser_report_age_speed_and_stale_report_do_not_mix(monkeypatch):
    QCoreApplication.instance() or QCoreApplication([])
    now_ns = [100_000_000_000]
    monkeypatch.setattr(
        browser_player, "time",
        SimpleNamespace(
            monotonic_ns=lambda: now_ns[0],
            monotonic=lambda: now_ns[0] / 1_000_000_000,
        ),
        raising=False,
    )
    player = browser_player.BrowserPlayer()
    state = player.web_state()
    report = {
        "sourceRevision": state["sourceRevision"], "command": state["command"],
        "position": 40.0, "duration": 100.0, "paused": False, "ready": True,
        "playbackRate": 1.25,
    }
    player.accept_report(report)
    assert player.position == pytest.approx(40.0)
    assert player.position_age_ms == pytest.approx(0)
    assert player.effective_speed == pytest.approx(1.25)

    now_ns[0] += 350_000_000
    assert player.position_age_ms == pytest.approx(350)
    player.seek(50.0)
    player.accept_report({**report, "position": 99.0, "playbackRate": 0.5})
    assert player.position == pytest.approx(50.0)
    assert player.position_age_ms == pytest.approx(350)
    assert player.effective_speed == pytest.approx(1.25)


@pytest.mark.parametrize(("reported", "expected"), [(0.01, 0.5), (8.0, 2.0)])
def test_browser_report_speed_is_bounded(monkeypatch, reported, expected):
    QCoreApplication.instance() or QCoreApplication([])
    monkeypatch.setattr(
        browser_player, "time",
        SimpleNamespace(monotonic_ns=lambda: 100_000_000_000, monotonic=lambda: 100.0),
        raising=False,
    )
    player = browser_player.BrowserPlayer()
    state = player.web_state()
    player.accept_report({
        "sourceRevision": state["sourceRevision"], "command": state["command"],
        "position": 1.0, "paused": False, "ready": True,
        "playbackRate": reported,
    })
    assert player.effective_speed == pytest.approx(expected)


def test_ping_cadence_slows_when_stable_and_quickens_on_bad_network(monkeypatch):
    QCoreApplication.instance() or QCoreApplication([])
    client = RoomClient()
    client._want_connection = True
    sent: list[dict] = []
    client._send = sent.append
    now = [100_000]
    monkeypatch.setattr(room_client, "monotonic_ms", lambda: now[0], raising=False)
    client._handle_welcome({"peer_id": "abcd", "upload_token": "token", "resume_token": "resume"})
    initial_interval = client._ping_timer.interval()
    assert 0 < initial_interval <= 1_000

    def answer(round_trip_ms: int):
        ping = sent[-1]
        assert ping["t"] == protocol.PING
        now[0] = ping["t1"] + round_trip_ms
        client._handle_pong({
            "seq": ping["seq"], "t1": ping["t1"],
            "t2": ping["t1"] + 5_000 + round_trip_ms // 2,
            "t3": ping["t1"] + 5_000 + round_trip_ms // 2,
        })
        now[0] += 1_000

    for index in range(6):
        if index:
            client._send_ping()
        answer(40)
    stable_interval = client._ping_timer.interval()
    assert stable_interval > initial_interval

    for _ in range(3):
        client._send_ping()
        answer(1_500)
    degraded_interval = client._ping_timer.interval()
    assert initial_interval <= degraded_interval < stable_interval
    assert degraded_interval <= 15_000
    client._ping_timer.stop()


def test_clock_jitter_ignores_one_queued_packet_and_drift_is_bounded():
    clock = ServerClock()
    for minute in range(4):
        t1 = 1_000_000 + minute * 60_000
        offset = 5_000 + minute * 3  # 50 ppm over each minute.
        assert clock.observe_four(t1, t1 + offset + 10, t1 + offset + 10, t1 + 20)
    # Queued packet has an asymmetric offset error and a much larger RTT.
    t1 = 1_240_000
    assert clock.observe_four(t1, t1 + 5_200, t1 + 5_200, t1 + 200)

    assert clock.jitter_ms < 10
    assert clock.drift_ppm == pytest.approx(50, abs=5)
    early = clock.uncertainty_ms(1_180_010)
    late = clock.uncertainty_ms(1_240_010)
    assert 0 < early < late < 50
    assert clock.to_server(1_240_010) == pytest.approx(1_245_022, abs=5)
