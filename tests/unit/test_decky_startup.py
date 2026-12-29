"""Decky plugin load survives a temporarily unavailable MDA service."""

from __future__ import annotations

import asyncio
import importlib.util
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace


def test_plugin_load_logs_service_refusal_and_allows_later_status_retry(monkeypatch):
    warnings = []
    notices = []
    decky = ModuleType("decky")
    decky.logger = SimpleNamespace(
        warning=lambda text, exc: warnings.append((text, str(exc))),
        info=lambda text: notices.append(text),
        error=lambda *_args: None,
    )
    monkeypatch.setitem(sys.modules, "decky", decky)
    path = Path(__file__).resolve().parents[2] / "linux" / "decky" / "main.py"
    spec = importlib.util.spec_from_file_location("_mda_decky_startup_test", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    plugin = module.Plugin()
    attempts = []

    async def ensure():
        attempts.append("ensure")
        if len(attempts) == 1:
            raise RuntimeError("desktop window owns the profile")

    async def request(_method, _params):
        return {"ready": True, "room": {}}

    monkeypatch.setattr(plugin, "_ensure_service", ensure)
    monkeypatch.setattr(plugin, "_request", request)

    async def scenario():
        await plugin._main()
        assert plugin._request_id == 0
        assert plugin._spawned is None
        assert await plugin.status() == {"ready": True, "room": {}}

    asyncio.run(scenario())
    assert attempts == ["ensure", "ensure"]
    assert warnings and "desktop window owns the profile" in warnings[0][1]
    assert notices == []
