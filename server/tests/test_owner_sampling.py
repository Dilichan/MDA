"""Owner ratios use one shared eligibility window across delayed loop ticks."""

from __future__ import annotations

import asyncio
import importlib.util
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from app import analytics, analytics_api, main


@pytest.mark.asyncio
async def test_delayed_sampler_keeps_cpu_and_socket_denominators_paired(tmp_path, monkeypatch):
    api = analytics_api
    revision = os.environ.get("MDA_TEST_OWNER_SAMPLING_REVISION", "")
    if revision:
        root = Path(__file__).resolve().parents[2]
        raw = subprocess.run(["git", "show", f"{revision}:server/app/analytics_api.py"],
                             cwd=root, capture_output=True, check=True).stdout
        source = tmp_path / "baseline_sampling.py"
        source.write_bytes(raw)
        spec = importlib.util.spec_from_file_location("app._owner_sampling_baseline", source)
        assert spec and spec.loader
        api = importlib.util.module_from_spec(spec)
        monkeypatch.setitem(sys.modules, spec.name, api)
        spec.loader.exec_module(api)
    store = analytics.AnalyticsStore(tmp_path / "sampling.sqlite")
    # A normal five-second window consumes one CPU second with two sockets
    # and one reserved peer. A later 30-second stall is explicitly unknown.
    monotonic = iter([100, 105, 135])
    cpu = iter([10, 11, 41])
    ticks = 0

    async def sleep(_seconds):
        nonlocal ticks
        ticks += 1
        if ticks > 2:
            raise asyncio.CancelledError

    monkeypatch.setattr(api, "time", SimpleNamespace(
        monotonic=lambda: next(monotonic), process_time=lambda: next(cpu)))
    async_api = SimpleNamespace(**{name: getattr(asyncio, name) for name in dir(asyncio) if not name.startswith("__")})
    async_api.sleep = sleep
    monkeypatch.setattr(api, "asyncio", async_api)
    app = {api.ANALYTICS_KEY: store,
           main.REGISTRY_KEY: SimpleNamespace(rooms=lambda: [], peer_count=3),
           main.SOCKETS_KEY: {"one": object(), "two": object()},
           main.STORAGE_KEY: SimpleNamespace(
               usage_snapshot=lambda: SimpleNamespace(total=0, outstanding=0, items=[]),
               space=lambda **_kw: SimpleNamespace(disk_free=100, disk_total=200, room_share=50)),
           api.CONSENTS_KEY: {}, api.CONSENT_VERSIONS_KEY: {}}
    try:
        with pytest.raises(asyncio.CancelledError):
            await api.sampler(app)
        history = await store.call(analytics.read_owner, store.db)
        values = {row["metric"]: row["value"] for row in history["metrics"] if not row["label"]}
        assert values["observation_gap_seconds"] == 30
        assert values.get("eligible_sample_seconds") == 5, "owner ratios have no matched observed denominator"
        assert values.get("eligible_cpu_seconds") == 1, "CPU includes the unobserved 30-second stall"
        assert values.get("eligible_socket_seconds") == 10
        assert values.get("eligible_reserved_peer_seconds") == 5
        assert values["eligible_cpu_seconds"] / values["eligible_sample_seconds"] * 100 == 20
        assert values["eligible_socket_seconds"] / values["eligible_sample_seconds"] == 2
    finally:
        await store.close()
