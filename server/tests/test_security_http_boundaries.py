"""Security package: accepted-work budgets, private media and public origins."""

# Imported fixtures intentionally share their names with pytest parameters.
# ruff: noqa: F811

from __future__ import annotations

import asyncio
import gzip
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from importlib.metadata import version
from pathlib import Path
from types import SimpleNamespace

import pytest
from aiohttp import WSMsgType
from aiohttp.test_utils import TestClient, TestServer
from packaging.requirements import Requirement
from packaging.version import Version

from .test_server_module_resilience import (
    Body,
    add_peer,
    app,  # noqa: F401 -- shared isolated server fixture
    main,  # noqa: F401 -- selects the complete immutable source snapshot
    report,
    request,
    server_sources,  # noqa: F401
)


@pytest.mark.asyncio
async def test_bad_first_frame_does_not_delay_another_clients_ping(main, app, request, tmp_path):
    if os.environ.get("MDA_SECURITY_FIRST_FRAME_CHILD") != "1":
        if importlib.util.find_spec("mediadl") is None or importlib.util.find_spec("psutil") is None:
            pytest.skip("watchdog uses the client cleanup helper in the combined Windows/Linux runner")
        helper_path = Path(__file__).resolve().parents[2] / "tests/unit/isolated_child.py"
        spec = importlib.util.spec_from_file_location("mda_security_child_runner", helper_path)
        assert spec is not None and spec.loader is not None
        helper = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(helper)
        env = dict(os.environ, MDA_SECURITY_FIRST_FRAME_CHILD="1")
        revision = request.config.getoption("--server-baseline-revision")
        args = ["--server-baseline-revision", revision] if revision else []
        helper.run_isolated_child(
            __file__, request.node.name, tmp_path, timeout=12, env=env,
            pytest_args=args, cwd=Path(__file__).resolve().parents[2],
        )
        return
    protocol = main.protocol
    async with TestClient(TestServer(app)) as client:
        good = await client.ws_connect("/ws")
        hostile = None
        try:
            await good.send_str(protocol.encode(protocol.message(
                protocol.HELLO, version=protocol.PROTOCOL_VERSION, name="healthy",
            )))
            welcome = await good.receive(timeout=2)
            assert welcome.type == WSMsgType.TEXT
            assert protocol.decode(welcome.data)["t"] == protocol.WELCOME
            hostile = await client.ws_connect("/ws")
            malformed = '{"t":"' + '\\"' * 32763
            assert len(malformed) <= protocol.MAX_MESSAGE_BYTES
            started = time.perf_counter()
            await hostile.send_str(malformed)
            await good.send_str(protocol.encode(protocol.message(protocol.PING, seq=1, t1=1000)))
            pong = await good.receive(timeout=1)
            elapsed = time.perf_counter() - started
            assert pong.type == WSMsgType.TEXT
            assert protocol.decode(pong.data)["t"] == protocol.PONG
            assert elapsed < 0.4, f"invalid first frame delayed independent PING {elapsed:.3f}s"
        finally:
            await good.close()
            if hostile is not None:
                await hostile.close()


def test_aiohttp_floor_excludes_new_parser_dos(request):
    root = Path(__file__).resolve().parents[2]
    revision = request.config.getoption("--server-baseline-revision")
    if revision:
        raw = subprocess.run(
            ["git", "show", f"{revision}:server/requirements.txt"],
            cwd=root, capture_output=True, text=True, check=True,
        ).stdout
    else:
        raw = (root / "server/requirements.txt").read_text(encoding="utf-8")
    requirement = next(Requirement(line) for line in raw.splitlines() if line.startswith("aiohttp"))
    assert Version("3.14.3") not in requirement.specifier
    # A later security patch may legitimately raise the lower bound. Require
    # the tested runtime to satisfy it rather than pinning an obsolete patch.
    assert Version(version("aiohttp")) in requirement.specifier
    assert Version("3.15.0") not in requirement.specifier


@pytest.mark.asyncio
async def test_compressed_oversize_and_malformed_http_are_bounded_and_server_recovers(main, app):
    context = add_peer(main, app)
    async with TestClient(TestServer(app)) as client:
        response = await asyncio.wait_for(client.post(
            "/diagnostics", data=gzip.compress(b" " * (main.MAX_REPORT_BYTES + 1)),
            headers={"Authorization": f"Bearer {context.upload_token}",
                     "Content-Type": "application/json", "Content-Encoding": "gzip"},
        ), 2)
        assert response.status == 413
        await response.read()
        assert not list(app[main.DIAGNOSTICS_KEY].root.glob("*.json"))
        address = client.make_url("/")
        reader, writer = await asyncio.open_connection(address.host, address.port)
        try:
            writer.write(b"G\x00ET /healthz HTTP/1.1\r\nHost: fixture\r\nConnection: close\r\n\r\n")
            await writer.drain()
            headers = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 2)
            assert headers.startswith(b"HTTP/1.0 400") or headers.startswith(b"HTTP/1.1 400")
        finally:
            writer.close()
            await writer.wait_closed()
        health = await asyncio.wait_for(client.get("/healthz"), 2)
        assert health.status == 200
        await health.read()
        accepted = await client.post(
            "/diagnostics", data=report(main, "after-compressed-refusal"),
            headers={"Authorization": f"Bearer {context.upload_token}", "Content-Type": "application/json"},
        )
        assert accepted.status == 201
        await accepted.read()


def _saved_ids(main, app):
    return {json.loads(path.read_text())["id"] for path in app[main.DIAGNOSTICS_KEY].root.glob("*.json")}


def test_upgrade_bounds_spoofed_legacy_names_once_and_preserves_modern_sources(main, tmp_path, monkeypatch):
    diagnostic_module = sys.modules[main.DiagnosticStorage.__module__]
    monkeypatch.setattr(diagnostic_module, "MAX_STORED_REPORTS", 8)
    root = tmp_path / "reports"
    root.mkdir()
    now = time.time()
    for number in range(8):
        # A legacy client could choose an id that already resembles the v2 namespace.
        path = root / f"{number:016x}-{number:032x}.json"
        path.write_text(json.dumps({"id": f"legacy-{number}"}))
        os.utime(path, (now - 20 + number, now - 20 + number))
    store = main.DiagnosticStorage(root)
    store.prepare()
    assert {json.loads(path.read_text())["id"] for path in root.glob("*.json")} == {"legacy-6", "legacy-7"}
    for source_index, source in enumerate(("203.0.113.10", "203.0.113.11")):
        for number in range(2):
            identifier = f"source-{source_index}-{number}"
            store.store(json.dumps({"id": identifier}).encode(), identifier, sender=source)
    saved = {path.name: path.read_bytes() for path in root.glob("*.json")}
    assert len(saved) == 6
    main.DiagnosticStorage(root).prepare()
    assert {path.name: path.read_bytes() for path in root.glob("*.json")} == saved


@pytest.mark.asyncio
@pytest.mark.parametrize("sources,good_source", [
    (("203.0.113.10",), "203.0.113.11"),
    (("2001:db8:1::10", "2001:db8:1::20"), "2001:db8:2::10"),
])
async def test_bad_reconnecting_sender_does_not_consume_good_sender_budget(main, app, monkeypatch, sources, good_source):
    monkeypatch.setattr(main, "MAX_DIAGNOSTICS_GLOBAL", 3)
    monkeypatch.setattr(main, "MAX_DIAGNOSTICS_PER_PEER", 3)
    monkeypatch.setattr(main, "MAX_DIAGNOSTIC_ATTEMPTS_PER_SOURCE", 3, raising=False)
    for number in range(6):
        source = sources[number % len(sources)]
        hostile = add_peer(main, app, f"reconnected-{number}", ip=source)
        req = request(app, hostile, Body(b"{bad json"))
        req.remote = source
        assert (await main.diagnostics_handler(req)).status == (400 if number < 3 else 429)
    good = add_peer(main, app, "another source", ip=good_source)
    req = request(app, good, Body(report(main, "good-after-refusals")))
    req.remote = good_source
    response = await main.diagnostics_handler(req)
    assert response.status == 201, "malformed traffic consumed accepted diagnostics budget"
    assert "good-after-refusals" in _saved_ids(main, app)


@pytest.mark.asyncio
async def test_one_sender_cannot_evict_another_senders_report(main, app, monkeypatch):
    diagnostic_module = sys.modules[main.DiagnosticStorage.__module__]
    monkeypatch.setattr(diagnostic_module, "MAX_STORED_REPORTS", 3)
    monkeypatch.setattr(main, "MAX_DIAGNOSTICS_GLOBAL", 50)
    victim = add_peer(main, app, "victim", ip="203.0.113.11")
    req = request(app, victim, Body(report(main, "victim-report")))
    req.remote = "203.0.113.11"
    assert (await main.diagnostics_handler(req)).status == 201
    for number in range(5):
        attacker = add_peer(main, app, f"hostile-{number}", ip="203.0.113.10")
        req = request(app, attacker, Body(report(main, f"hostile-{number}")))
        req.remote = "203.0.113.10"
        assert (await main.diagnostics_handler(req)).status in {201, 429, 507}
    assert "victim-report" in _saved_ids(main, app), "one IP evicted another IP's report"


@pytest.mark.asyncio
async def test_parallel_identical_limit_requests_share_disk_work(main, app, monkeypatch):
    context = add_peer(main, app)
    context.registry.create(context.peer)
    gate = threading.Event()
    started = threading.Event()
    lock = threading.Lock()
    calls = []
    store = app[main.STORAGE_KEY]
    original = store.usage_snapshot

    def held(*args, **kwargs):
        with lock:
            calls.append(1)
        started.set()
        assert gate.wait(5), "test did not release owned disk work"
        return original(*args, **kwargs)

    monkeypatch.setattr(store, "usage_snapshot", held)
    tasks = []
    entered = 0
    all_entered = asyncio.Event()
    replacement_entered = asyncio.Event()

    async def invoke():
        nonlocal entered
        entered += 1
        if entered == 24:
            all_entered.set()
        if entered == 36:
            replacement_entered.set()
        req = request(app, context, Body())
        req.query = {}
        return await main.upload_limit_handler(req)

    try:
        tasks = [asyncio.create_task(invoke()) for _ in range(24)]
        await asyncio.wait_for(all_entered.wait(), 2)
        assert await asyncio.to_thread(started.wait, 2)
        cancelled, tasks = tasks[:12], tasks[12:]
        for task in cancelled:
            task.cancel()
        assert all(isinstance(value, asyncio.CancelledError) for value in await asyncio.gather(*cancelled, return_exceptions=True))
        tasks.extend(asyncio.create_task(invoke()) for _ in range(12))
        await asyncio.wait_for(replacement_entered.wait(), 2)
        await asyncio.sleep(0.05)
        assert len(calls) == 1, f"identical authorized requests created {len(calls)} concurrent disk jobs"
    finally:
        gate.set()
        responses = await asyncio.gather(*tasks, return_exceptions=True)
    assert all(not isinstance(value, BaseException) and value.status in {200, 429, 503} for value in responses)
    assert any(value.status == 200 for value in responses)


@pytest.mark.asyncio
async def test_http_admission_rejects_excess_requests_before_disk_queue(main, app, monkeypatch):
    monkeypatch.setattr(main, "MAX_HTTP_REQUESTS", 2, raising=False)
    monkeypatch.setattr(main, "MAX_HTTP_REQUESTS_PER_SOURCE", 1, raising=False)
    context = add_peer(main, app)
    context.registry.create(context.peer)
    store = app[main.STORAGE_KEY]
    original = store.usage_snapshot
    entered = threading.Event()
    gate = threading.Event()

    def held():
        entered.set()
        assert gate.wait(5), "test did not release owned HTTP disk work"
        return original()

    monkeypatch.setattr(store, "usage_snapshot", held)
    tasks = []
    async with TestClient(TestServer(app)) as client:
        def headers(source):
            return {"Authorization": f"Bearer {context.upload_token}", "X-Real-IP": source}

        try:
            tasks.append(asyncio.create_task(client.get("/upload-limit", headers=headers("203.0.113.10"))))
            assert await asyncio.to_thread(entered.wait, 2)
            refused = await asyncio.wait_for(client.get("/upload-limit", headers=headers("203.0.113.10")), 0.5)
            assert refused.status == 429
            assert refused.headers.get("Connection", "").lower() == "close"
            await refused.read()
            address = client.make_url("/")
            reader, writer = await asyncio.open_connection(address.host, address.port)
            try:
                # Never finish this chunked body: refusal must not retain a drain task.
                writer.write((
                    "POST /diagnostics HTTP/1.1\r\nHost: fixture\r\n"
                    f"Authorization: Bearer {context.upload_token}\r\n"
                    "X-Real-IP: 203.0.113.10\r\nContent-Type: application/json\r\n"
                    "Transfer-Encoding: chunked\r\nConnection: keep-alive\r\n\r\n1\r\nx\r\n"
                ).encode())
                await writer.drain()
                refused_headers = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 1)
                assert refused_headers.startswith(b"HTTP/1.1 429")
                assert b"connection: close\r\n" in refused_headers.lower()
                await asyncio.wait_for(reader.read(), 1)
            finally:
                writer.close()
                await writer.wait_closed()
            tasks.append(asyncio.create_task(client.get("/upload-limit", headers=headers("203.0.113.11"))))

            async def admitted_two():
                while app[main.HTTP_ADMISSION_KEY].active != 2:
                    await asyncio.sleep(0.01)

            await asyncio.wait_for(admitted_two(), 1)
            refused = await asyncio.wait_for(client.get("/upload-limit", headers=headers("203.0.113.12")), 0.5)
            assert refused.status == 429
            assert refused.headers.get("Connection", "").lower() == "close"
            await refused.read()
        finally:
            gate.set()
            admitted = await asyncio.gather(*tasks, return_exceptions=True)
            for response in admitted:
                if not isinstance(response, BaseException):
                    await response.read()
        assert all(not isinstance(response, BaseException) and response.status == 200 for response in admitted)
        recovered = await client.get("/upload-limit", headers=headers("203.0.113.10"))
        assert recovered.status == 200
        await recovered.read()


@pytest.mark.asyncio
@pytest.mark.parametrize("ending", ["disconnect", "timeout"])
async def test_slow_media_reader_is_bounded_while_ping_and_health_continue(main, app, monkeypatch, ending):
    monkeypatch.setattr(main, "MAX_MEDIA_READERS", 2, raising=False)
    monkeypatch.setattr(main, "MAX_MEDIA_READERS_PER_SOURCE", 1, raising=False)
    if ending == "timeout":
        monkeypatch.setattr(main, "MEDIA_SEND_TIMEOUT_SECONDS", 1.5, raising=False)
    writer = None
    first_reply = None
    async with TestClient(TestServer(app)) as client:
        context = add_peer(main, app)
        room = context.registry.create(context.peer)
        store = app[main.STORAGE_KEY]
        reservation = store.reserve(room.code, "slow.mp4", 64 * 1024 * 1024)
        with reservation.part_path.open("wb") as stream:
            stream.truncate(reservation.size)
        _path, url = store.commit(reservation)
        route = url.removeprefix(store.public_base)
        try:
            address = client.make_url("/")
            reader, writer = await asyncio.open_connection(address.host, address.port, limit=4096)
            writer.write(f"GET {route} HTTP/1.1\r\nHost: fixture\r\nConnection: close\r\n\r\n".encode())
            await writer.drain()
            headers = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 2)
            assert headers.startswith(b"HTTP/1.1 200"), headers
            # The small StreamReader buffer stops reading; sendfile retains its lease.
            first_reply = await client.get(route, headers={"Range": "bytes=0-0"})
            assert first_reply.status == 429, "a second slow-reader source exceeded admission"
            assert first_reply.headers.get("Connection", "").lower() == "close"
            first_reply.release()
            health = await client.get("/healthz")
            assert health.status == 200
            await health.read()
            socket = await client.ws_connect("/ws")
            try:
                await socket.send_str(main.protocol.encode(main.protocol.message(
                    main.protocol.HELLO, version=main.protocol.PROTOCOL_VERSION, name="ping during transfer",
                )))
                welcome = await socket.receive(timeout=2)
                assert main.protocol.decode(welcome.data)["t"] == main.protocol.WELCOME
                await socket.send_str(main.protocol.encode(main.protocol.message(main.protocol.PING, seq=1, t1=1000)))
                pong = await socket.receive(timeout=1)
                assert main.protocol.decode(pong.data)["t"] == main.protocol.PONG
            finally:
                await socket.close()
            if ending == "disconnect":
                writer.transport.abort()
                writer = None

            async def released():
                while app[main.MEDIA_ADMISSION_KEY].active:
                    await asyncio.sleep(0.01)

            await asyncio.wait_for(released(), 3)
            resumed = await client.get(route, headers={"Range": "bytes=0-0"})
            assert resumed.status == 206 and await resumed.read() == b"\0"
        finally:
            if first_reply is not None:
                first_reply.close()
            if writer is not None:
                writer.transport.abort()


def test_empty_public_base_rejects_header_chosen_origin(main, app):
    app[main.STORAGE_KEY].public_base = ""
    req = SimpleNamespace(
        app=app, scheme="http", host="original.public.example",
        headers={"Host": "hostile.public.example", "X-Forwarded-Proto": "https",
                 "X-Forwarded-Host": "hostile.public.example", "X-Forwarded-Prefix": "/chosen"},
    )
    with pytest.raises(main.StorageError):
        main._public_base(req)
    app[main.STORAGE_KEY].public_base = "https://trusted.public.example/watch"
    assert main._public_base(req) == "https://trusted.public.example/watch"


@pytest.mark.asyncio
async def test_partial_and_committed_video_are_private_to_service_uid(main, app):
    if sys.platform != "linux" or os.geteuid() != 0:
        pytest.skip("real local UID separation requires Linux runner root")
    root = Path(tempfile.mkdtemp(prefix="mda-security-media-", dir="/tmp"))
    try:
        root.chmod(0o755)
        previous = os.umask(0o022)
        try:
            store = main.MediaStorage(
                root / "uploads", public_base="https://test.invalid/watch",
                min_free_reserve_bytes=0, free_reserve_bytes=1,
            )
            store.prepare()
            app[main.STORAGE_KEY] = store
            context = add_peer(main, app)
            room = context.registry.create(context.peer)
            item = room.add_item(context.peer.id, main.protocol.ITEM_PERSONAL, "private")
            reservation = store.reserve(room.code, "private.mp4", 4)
            app[main.UPLOAD_SESSIONS_KEY][(room.code, item.id)] = reservation
            req = request(app, context, Body(b"ab"))
            req.query = {"item": item.id}
            req.headers[main.protocol.UPLOAD_OFFSET_HEADER] = "0"
            req.content_length = 2
            response = await main.upload_patch_handler(req)
            assert response.status == 200
            assert reservation.part_path.read_bytes() == b"ab"
            for path in (store.root, reservation.part_path.parent):
                assert path.stat().st_mode & 0o077 == 0
            assert reservation.part_path.stat().st_mode & 0o077 == 0
            hostile = subprocess.run(
                ["setpriv", "--reuid=1002", "--regid=1002", "--clear-groups", "cat", str(reservation.part_path)],
                capture_output=True, timeout=3,
            )
            assert hostile.returncode != 0 and not hostile.stdout
            with reservation.part_path.open("ab") as stream:
                stream.write(b"cd")
            final, _url = store.commit(reservation)
            assert final.read_bytes() == b"abcd" and final.stat().st_mode & 0o077 == 0
            assert subprocess.run(
                ["setpriv", "--reuid=1002", "--regid=1002", "--clear-groups", "cat", str(final)],
                capture_output=True, timeout=3,
            ).returncode != 0
        finally:
            os.umask(previous)
    finally:
        assert root.parent == Path("/tmp") and root.name.startswith("mda-security-media-")
        shutil.rmtree(root)
