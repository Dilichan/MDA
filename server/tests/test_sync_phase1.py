"""Server side of the four-timestamp exchange and playback anchor."""

import time

import pytest
from app import protocol
from app.main import handle_ping


@pytest.mark.asyncio
async def test_pong_echoes_one_request_and_stamps_monotonic_receive_and_send():
    class Connection:
        def __init__(self):
            self.sent = []

        async def send(self, message):
            self.sent.append(message)

    connection = Connection()
    before = int(time.monotonic() * 1000) - 1
    await handle_ping(connection, {"t": protocol.PING, "seq": 7, "t1": 1_234})
    after = int(time.monotonic() * 1000) + 1
    assert len(connection.sent) == 1
    pong = connection.sent[0]
    assert pong["t"] == protocol.PONG
    assert pong["seq"] == 7
    assert pong["t1"] == 1_234
    assert before <= pong["t2"] <= pong["t3"] <= after


def test_room_playback_snapshot_carries_monotonic_anchor(registry, make_peer):
    host = make_peer()
    room = registry.create(host)
    playback = room.payload({host.id: host})["playback"]
    assert type(playback["at_mono_ms"]) is int
