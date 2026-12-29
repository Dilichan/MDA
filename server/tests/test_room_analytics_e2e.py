"""Actual Qt HTTP and actual aiohttp share a blocked local analytics writer."""

# Pytest injects the imported fixture through the parameter with the same name.
# ruff: noqa: F811

from __future__ import annotations

import asyncio
import threading

import pytest

from .test_analytics_server import joined, main, server_sources  # noqa: F401 -- source fixtures


def test_real_qt_and_server_control_complete_while_summary_and_writer_remain_blocked(main, tmp_path, monkeypatch, request):
    qt = pytest.importorskip("PySide6.QtCore", reason="real desktop HTTP needs Qt")
    qtbot = request.getfixturevalue("qtbot")
    from aiohttp import web
    from app import analytics_api as api

    from mediadl.watch.room_analytics import RoomAnalytics

    loop = asyncio.new_event_loop()
    ready, summary_entered, writer_entered, release = (threading.Event() for _ in range(4))
    state, errors = {}, []
    original_summary = api.summary
    async def observed_summary(current):
        summary_entered.set()
        return await original_summary(current)
    monkeypatch.setattr(api, "summary", observed_summary)
    def held_writer():
        writer_entered.set()
        assert release.wait(10), "test did not release its writer"
    async def start():
        app = main.create_app(upload_root=tmp_path / "uploads", diagnostics_root=tmp_path / "reports",
            storage_options={"free_reserve_bytes": 1, "min_free_reserve_bytes": 0})
        runner = web.AppRunner(app)
        state["runner"] = runner
        await runner.setup()
        context, room = joined(main, app)
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        state.update(app=app, context=context, room=room, port=site._server.sockets[0].getsockname()[1])
        ready.set()
    def serve():
        asyncio.set_event_loop(loop)
        try:
            loop.run_until_complete(start())
            loop.run_forever()
        except BaseException as error:
            errors.append(error)
            ready.set()
        finally:
            loop.close()
    worker = threading.Thread(target=serve, daemon=True)
    owner = RoomAnalytics()
    completed = []
    owner.operationFinished.connect(completed.append)
    try:
        worker.start()
        assert ready.wait(3) and not errors, errors
        owner.configure(f"ws://127.0.0.1:{state['port']}/ws", state["context"].upload_token, "")
        qtbot.waitUntil(lambda: owner.available and owner._reply is None, timeout=3000)
        assert owner.operations_supported
        future = state["app"][api.ANALYTICS_KEY]._submit(held_writer)
        state["held"] = future
        assert writer_entered.wait(2)
        owner.set_consent(True)
        qtbot.waitUntil(summary_entered.is_set, timeout=3000)
        assert owner._current.endpoint == "/summary"
        assert owner.operation({"t": main.protocol.CONTROL, "action": main.protocol.PAUSE, "position": 12},
                               state["room"].source.revision)
        qtbot.waitUntil(lambda: bool(completed), timeout=1000)
        assert completed[0]["outcome"] == "accepted" and completed[0]["audit"] == "queued"
        assert state["room"].playback.paused and state["room"].playback.position == 12
        assert not release.is_set() and not future.done()
    finally:
        release.set()
        owner.reset()
        owner.deleteLater()
        if worker.is_alive() and "runner" in state:
            asyncio.run_coroutine_threadsafe(state["runner"].cleanup(), loop).result(timeout=10)
            loop.call_soon_threadsafe(loop.stop)
        worker.join(timeout=3)
        assert not worker.is_alive()
        assert not errors, errors
        qt.QCoreApplication.sendPostedEvents(None, qt.QEvent.Type.DeferredDelete)
