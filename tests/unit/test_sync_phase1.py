"""Monotonic clock exchange and measured player samples for room sync."""

from __future__ import annotations

import importlib.util
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from PySide6.QtCore import QCoreApplication

from mediadl.watch import player_ipc as ipc
from mediadl.watch import protocol, room_client
from mediadl.watch.player_host import PlayerHost
from mediadl.watch.player_proxy import PlayerProcess
from mediadl.watch.room_client import RoomClient
from mediadl.watch.sync import ServerClock
from tests.unit.player_fakes import detached_host


def test_four_timestamps_remove_server_processing_from_network_delay():
    clock = ServerClock()
    # 20 ms each way, 200 ms processing, server clock 5000 ms ahead.
    clock.observe_four(1_000, 6_020, 6_220, 1_240)
    assert clock.ready
    assert clock.offset_ms == pytest.approx(5_000)
    assert clock.round_trip_ms == pytest.approx(40)
    assert clock.to_server(1_300) == pytest.approx(6_300)


def test_best_four_timestamp_sample_uses_network_delay_not_total_elapsed():
    clock = ServerClock()
    # Biased, slow network: 200 ms; then 20 ms network and 500 ms at server.
    clock.observe_four(1_000, 6_200, 6_200, 1_200)
    clock.observe_four(2_000, 7_010, 7_510, 2_520)
    assert clock.offset_ms == pytest.approx(5_000)
    assert clock.round_trip_ms == pytest.approx(20)


def _room_client() -> tuple[RoomClient, list[dict]]:
    QCoreApplication.instance() or QCoreApplication([])
    client = RoomClient()
    client._want_connection = True
    sent: list[dict] = []
    client._send = sent.append
    return client, sent


def test_ping_uses_monotonic_four_timestamps_and_ignores_wall_clock_jump(monkeypatch):
    client, sent = _room_client()
    now = [1_000]
    monkeypatch.setattr(room_client, "monotonic_ms", lambda: now[0], raising=False)
    monkeypatch.setattr(room_client.time, "time", lambda: 1_700_000_000.0)
    client._send_ping()
    ping = sent[-1]
    assert ping["t"] == protocol.PING
    assert ping["t1"] == 1_000
    assert type(ping["seq"]) is int

    monkeypatch.setattr(room_client.time, "time", lambda: 2_700_000_000.0)
    now[0] = 1_240
    client._handle_pong({"t": protocol.PONG, "seq": ping["seq"], "t1": ping["t1"],
                         "t2": 6_020, "t3": 6_220})
    assert client.clock.ready
    assert client.clock.offset_ms == pytest.approx(5_000)
    assert client.clock.round_trip_ms == pytest.approx(40)
    assert client.server_now_ms() == pytest.approx(6_240)


def test_old_duplicate_and_mismatched_pongs_cannot_change_clock(monkeypatch):
    client, sent = _room_client()
    now = [1_000]
    monkeypatch.setattr(room_client, "monotonic_ms", lambda: now[0], raising=False)
    client._send_ping()
    first = sent[-1]
    now[0] = 2_000
    client._send_ping()
    assert sent == [first]
    # A slow but valid reply may take >1 second; replace only after timeout.
    now[0] = first["t1"] + room_client.PING_TIMEOUT_MS + 100
    client._send_ping()
    second = sent[-1]
    assert second["seq"] != first["seq"]
    assert second["t1"] != first["t1"]

    now[0] += 40
    client._handle_pong({"seq": first["seq"], "t1": first["t1"],
                         "t2": 6_010, "t3": 6_010})
    client._handle_pong({"seq": second["seq"], "t1": first["t1"],
                         "t2": 8_110, "t3": 8_110})
    assert not client.clock.ready

    reply = {"seq": second["seq"], "t1": second["t1"], "t2": 8_110, "t3": 8_110}
    client._handle_pong(reply)
    assert client.clock.ready
    assert len(client.clock.samples) == 1
    client._handle_pong(reply)
    assert len(client.clock.samples) == 1

    client._on_connected()
    assert not client.clock.ready
    client._handle_pong(reply)
    assert not client.clock.ready


@pytest.mark.usefixtures("player_host_owners")
def test_player_host_sends_libmpv_sample_time_and_effective_speed(monkeypatch):
    QCoreApplication.instance() or QCoreApplication([])
    host = detached_host("test-token", PlayerHost)
    host._player = SimpleNamespace(
        position=100.0, duration=200.0, paused=False, ready=True, finished=False,
        buffering=False, seeking=False, seekable=True, cache_duration=5.0,
        cache_speed=1_000.0, text_subtitles=0, loading=False,
        sample_mono_ms=12_345, effective_speed=1.25,
        shutdown=lambda: None,
    )
    sent: list[dict] = []
    monkeypatch.setattr(host, "_send", lambda kind, **fields: sent.append({"t": kind, **fields}))
    monkeypatch.setattr(host, "_hide_if_not_wanted", lambda: None)
    monkeypatch.setattr(host, "_refresh_aspect", lambda: None)
    monkeypatch.setattr(host, "_keep_window_in_place", lambda: None)

    host._send_state()
    assert sent[0]["t"] == ipc.STATE
    assert sent[0]["position"] == 100.0
    assert sent[0]["sample_mono_ms"] == 12_345
    assert sent[0]["effective_speed"] == pytest.approx(1.25)


def test_player_process_exposes_age_of_accepted_position_sample():
    QCoreApplication.instance() or QCoreApplication([])
    player = PlayerProcess()
    player._authorised = True
    sample_ms = int(time.monotonic() * 1000) - 350
    player._handle({
        "t": ipc.STATE, ipc.APPLIED_NUMBER: 0,
        "position": 100.0, "ready": True, "paused": False,
        "sample_mono_ms": sample_ms, "effective_speed": 1.25,
    })
    assert player.position == pytest.approx(100.0)
    assert 300 <= player.position_age_ms <= 500
    assert player.effective_speed == pytest.approx(1.25)


def test_desktop_and_server_share_protocol_23():
    desktop = protocol.PROTOCOL_VERSION
    assert desktop == 23
    root = Path(__file__).resolve().parents[2]
    spec = importlib.util.spec_from_file_location(
        "sync_phase1_server_protocol", root / "server" / "app" / "protocol.py"
    )
    assert spec and spec.loader
    server = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(server)
    assert desktop == server.PROTOCOL_VERSION
