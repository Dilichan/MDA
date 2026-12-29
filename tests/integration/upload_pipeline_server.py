"""Real upload server for the Qt pipeline test, using only runner-owned paths."""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import logging
import os
import sys
import time
from pathlib import Path


async def serve(root: Path) -> None:
    sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "server"))
    import aiohttp
    from aiohttp import web
    from app import main, protocol

    metrics = []

    class Metrics(logging.Handler):
        def emit(self, record):
            message = record.getMessage()
            if message.startswith("upload_patch_"):
                metrics.append(message)

    main.log.addHandler(Metrics())
    main.log.setLevel(logging.INFO)
    app = main.create_app(
        upload_root=root / "uploads", public_base="https://test.invalid/watch",
        storage_options={"free_reserve_bytes": 1},
    )
    runner = web.AppRunner(app, access_log=None)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]
    fsync_calls, fsync_seconds = 0, 0.0
    original_fsync = os.fsync

    def measured_fsync(descriptor):
        nonlocal fsync_calls, fsync_seconds
        started = time.perf_counter()
        try:
            return original_fsync(descriptor)
        finally:
            fsync_calls += 1
            fsync_seconds += time.perf_counter() - started

    os.fsync = measured_fsync
    try:
        async with aiohttp.ClientSession() as client:
            async with client.ws_connect(f"http://127.0.0.1:{port}/ws") as socket:
                async def send(kind, /, **fields):
                    await socket.send_str(protocol.encode(protocol.message(kind, **fields)))

                async def expect(kind):
                    while True:
                        received = await asyncio.wait_for(socket.receive(), 5)
                        assert received.type == aiohttp.WSMsgType.TEXT, received.type
                        frame = protocol.decode(received.data)
                        if frame["t"] == kind:
                            return frame
                        assert frame["t"] != protocol.ERROR, "local server refused setup"

                await send(protocol.HELLO, version=protocol.PROTOCOL_VERSION, name="pipeline-test")
                welcome = await expect(protocol.WELCOME)
                await send(protocol.CREATE_ROOM, private=True)
                await expect(protocol.ROOM)
                await send(protocol.QUEUE_ADD, kind=protocol.ITEM_PERSONAL, title="pipeline-test")
                queue = await expect(protocol.QUEUE)
                item = queue["added"]
                cpu_start = time.process_time()
                started = time.perf_counter()
                (root / "ready.json").write_text(json.dumps({
                    "url": f"ws://127.0.0.1:{port}/ws", "token": welcome["upload_token"],
                    "item": item,
                }), encoding="utf-8")
                while not (root / "stop").exists():
                    await asyncio.sleep(0.01)
                cpu_seconds = time.process_time() - cpu_start
                elapsed = time.perf_counter() - started
                files = list((root / "uploads").rglob("*.mp4"))
                assert len(files) == 1, "upload did not publish exactly one media file"
                with files[0].open("rb") as completed:
                    digest = hashlib.file_digest(completed, "sha256").hexdigest()
                result = {
                    "server_cpu_seconds": cpu_seconds, "server_elapsed_seconds": elapsed,
                    "server_fsync_calls": fsync_calls, "server_fsync_seconds": fsync_seconds,
                    "metrics": metrics, "size": files[0].stat().st_size,
                    "digest": digest,
                }
                (root / "metrics.json").write_text(json.dumps(result), encoding="utf-8")
    finally:
        os.fsync = original_fsync
        await runner.cleanup()


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("root", type=Path)
    asyncio.run(serve(parser.parse_args().root))
