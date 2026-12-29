"""Execute complete Decky components after moving polling into one store."""

from __future__ import annotations

import pytest

from tests.unit.test_decky_resilience import run_frontend


@pytest.mark.parametrize("mode", ["reader", "status", "action", "poll"])
def test_decky_panel_handles_rerender_and_service_failures(mode: str) -> None:
    # Cross actual mounts, effects, callable promises and rendered JSX.
    # No source slicing and no private polling callback.
    run_frontend({"reader": "sharing", "status": "offline", "action": "action", "poll": "poll-panel"}[mode])
