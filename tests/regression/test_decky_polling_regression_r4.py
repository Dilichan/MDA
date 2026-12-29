"""A mounted QAM or persistent host never queues requests behind a hung service."""

from __future__ import annotations

import json

import pytest

from tests.unit.test_decky_resilience import run_frontend


@pytest.mark.parametrize("consumer", ["panel", "host"], ids=["панель", "окно комнаты"])
def test_questions_to_a_hung_service_do_not_pile_up(consumer):
    # Polling is owned by status.ts. Mount each real consumer; extracting an
    # index/RoomWindowHost effect would recreate the removed architecture.
    result = json.loads(run_frontend("poll-" + consumer).stdout)
    assert result["intervals"] == [1000]
    assert result["whileHung"] == {"calls": 1, "maxInFlight": 1}
    assert result["afterAnswer"] == 2
    assert result["afterFailure"] == 3
    assert result["maxInFlight"] == 1
    assert result["afterCleanup"] == 0
    assert result["unhandled"] == []
