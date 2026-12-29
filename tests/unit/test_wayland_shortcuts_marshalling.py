"""Marshal the actual BindShortcuts request with the installed dbus-next."""

from __future__ import annotations

import asyncio
import hashlib
import importlib.util
import io
import sys
import tarfile
from pathlib import Path

import pytest


def test_real_dbus_next_marshals_the_portal_run_bind_shortcuts_payload(request, tmp_path, monkeypatch):
    dbus = pytest.importorskip("dbus_next")
    real_message, real_variant, real_type = dbus.Message, dbus.Variant, dbus.MessageType
    from tests.unit.test_wayland_hotkeys import install_portal, spin_until

    module, bus = install_portal(monkeypatch)
    revision = request.config.getoption("--wayland-baseline-revision")
    if revision:
        archive = Path(__file__).resolve().parents[2] / "tests/.pytest_cache" / f"startup-baseline-{revision}.tar"
        payload = archive.read_bytes()
        assert hashlib.sha256(payload).hexdigest() == archive.with_suffix(".sha256").read_text().strip()
        with tarfile.open(fileobj=io.BytesIO(payload)) as source:
            assert source.pax_headers.get("comment", "").startswith(revision)
            stream = source.extractfile("src/mediadl/watch/wayland_hotkeys.py")
            assert stream is not None
            target = tmp_path / "wayland_hotkeys.py"
            target.write_bytes(stream.read())
        spec = importlib.util.spec_from_file_location("wayland_marshalling_baseline", target)
        assert spec and spec.loader
        module = importlib.util.module_from_spec(spec)
        monkeypatch.setitem(sys.modules, spec.name, module)
        spec.loader.exec_module(module)

    # Only the bus/portal transport is local. Request values and their wire
    # validation use the installed library, including its strict struct rule.
    fake = sys.modules["dbus_next"]
    fake.Message, fake.Variant, fake.MessageType = real_message, real_variant, real_type
    original = bus.portal.call_bind_shortcuts
    marshalled = []

    async def bind(session, shortcuts, parent, options):
        message = real_message(
            destination="org.freedesktop.portal.Desktop", path="/org/freedesktop/portal/desktop",
            interface="org.freedesktop.portal.GlobalShortcuts", member="BindShortcuts",
            signature="oa(sa{sv})sa{sv}", body=[session, shortcuts, parent, options],
        )
        message.serial = 1
        marshalled.append(message._marshall())
        return await original(session, shortcuts, parent, options)

    monkeypatch.setattr(bus.portal, "call_bind_shortcuts", bind)
    published = []
    run = module._PortalRun({"toggle": "Ctrl+Alt+P", "volume_up": "Ctrl+Shift+Up"},
                            lambda *args: published.append(args), lambda _action: None)

    async def scenario():
        task = asyncio.create_task(run._run())
        try:
            await spin_until(lambda: bool(published) or task.done())
            if task.done():
                await task
            assert len(marshalled) == 1 and len(marshalled[0]) > 64
            assert published[0] == ({"toggle": "Meta+P"}, False, "")
            bus.session.close()
            await task
        finally:
            if not task.done():
                task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    asyncio.run(scenario())
    assert bus.disconnected
