"""Server admission, resource ownership and shutdown under concurrent failures.

Run the same scenarios on the historical sources without changing the tree:
MDA_TEST_SERVER_REVISION=32580c1. All extracted files and services belong to
the platform runner's temporary directory/container.
"""

from __future__ import annotations

import asyncio
import contextlib
import importlib
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest
from aiohttp import ClientSession, WSMsgType, web
from aiohttp.test_utils import TestClient, TestServer


@pytest.fixture(scope="module")
def server_sources(tmp_path_factory, request):
    """Use complete baseline modules, never a monkeypatched implementation."""
    revision = request.config.getoption("--server-baseline-revision") or os.environ.get(
        "MDA_TEST_SERVER_REVISION", "",
    )
    root = Path(__file__).resolve().parents[2]
    if not revision:
        yield root / "server"
        return
    assert re.fullmatch(r"[0-9a-f]{7,40}", revision), "expected immutable revision"
    staged = tmp_path_factory.mktemp("server-baseline")
    listing = subprocess.run(
        ["git", "ls-tree", "-r", "--name-only", revision, "server/app", "server/deploy"],
        cwd=root, check=True, capture_output=True, text=True,
    ).stdout.splitlines()
    assert listing
    for name in listing:
        target = staged / name
        target.parent.mkdir(parents=True, exist_ok=True)
        content = subprocess.run(
            ["git", "show", f"{revision}:{name}"], cwd=root,
            check=True, capture_output=True,
        ).stdout
        target.write_bytes(content)
    previous = {key: value for key, value in sys.modules.items()
                if key == "app" or key.startswith("app.")}
    for key in previous:
        del sys.modules[key]
    sys.path.insert(0, str(staged / "server"))
    try:
        yield staged / "server"
    finally:
        for key in list(sys.modules):
            if key == "app" or key.startswith("app."):
                del sys.modules[key]
        sys.modules.update(previous)
        sys.path.remove(str(staged / "server"))


@pytest.fixture
def main(server_sources):  # noqa: ARG001 -- selects baseline imports before loading app.main
    return importlib.import_module("app.main")


@pytest.fixture
def app(main, tmp_path):
    return main.create_app(
        upload_root=tmp_path / "uploads", diagnostics_root=tmp_path / "reports",
        public_base="https://test.invalid/watch",
        storage_options={"free_reserve_bytes": 1, "min_free_reserve_bytes": 0},
    )


class Transport:
    def __init__(self, size=0):
        self.size = size
        self.aborted = False

    def get_write_buffer_size(self):
        return self.size

    def abort(self):
        self.aborted = True

    def close(self):
        self.aborted = True


class Socket:
    """A live writer can stop draining without its PID/socket disappearing."""

    def __init__(self, *, blocked=False, failure=None, buffer=0, close_blocked=False):
        self.closed = False
        self.frames = []
        self.entered = asyncio.Event()
        self.release = asyncio.Event()
        if not blocked:
            self.release.set()
        self.failure = failure
        self.active = 0
        self.maximum_active = 0
        self.close_blocked = close_blocked
        self.transport = Transport(buffer)
        self._writer = SimpleNamespace(transport=self.transport)
        self._req = SimpleNamespace(transport=self.transport)

    async def send_str(self, frame):
        if self.closed or self.transport.aborted:
            raise ConnectionResetError("writer no longer owns a connection")
        self.active += 1
        self.maximum_active = max(self.maximum_active, self.active)
        self.frames.append(frame)
        self.entered.set()
        try:
            if self.failure:
                raise self.failure
            await self.release.wait()
        finally:
            self.active -= 1

    async def close(self, **_kwargs):
        self.closed = True
        if self.close_blocked:
            await asyncio.Event().wait()
        return True


def add_peer(main, app, name="peer", ip="203.0.113.7"):
    context = main.Connection(app, Socket(), remote_ip=ip)
    context.peer.name = name
    app[main.REGISTRY_KEY].add_peer(context.peer)
    app[main.SOCKETS_KEY][context.peer.id] = context.socket
    app[main.TOKENS_KEY][context.upload_token] = context.peer.id
    return context


def report(main, report_id="report-1"):
    return json.dumps({
        "id": report_id, "protocol": main.protocol.PROTOCOL_VERSION,
        "app_version": "1.30.1", "build": "127", "platform": "test",
        "error": "test marker", "traceback": "", "log_tail": "", "actions": [],
    }).encode()


class Body:
    def __init__(self, data=b"", *, gate=None, delay=0, repeat=False):
        self.data = data
        self.gate = gate
        self.delay = delay
        self.repeat = repeat
        self.entered = asyncio.Event()
        self.reads = 0

    async def read(self, size):
        self.reads += 1
        self.entered.set()
        if self.gate is not None:
            await self.gate.wait()
        if self.delay:
            await asyncio.sleep(self.delay)
        if self.repeat:
            return b" "
        chunk, self.data = self.data[:size], self.data[size:]
        return chunk

    async def iter_chunked(self, size):
        while chunk := await self.read(size):
            yield chunk


def request(app, context, body):
    return SimpleNamespace(
        app=app, headers={"Authorization": f"Bearer {context.upload_token}"},
        content_type="application/json", content_length=None, content=body,
    )


@pytest.mark.asyncio
async def test_join_exhaustion_blocks_even_correct_code_then_recovers(main, app, monkeypatch):
    host = add_peer(main, app, "host")
    room = host.registry.create(host.peer, private=True)
    guest = add_peer(main, app, "guest")
    for _ in range(main.MAX_FAILED_JOINS):
        with pytest.raises(main.RoomError):
            await main.handle_join_room(guest, {"code": "ZZZ-ZZZ"})
    with pytest.raises(main.RoomError) as refused:
        await main.handle_join_room(guest, {"code": room.code})
    assert refused.value.code == main.protocol.ERR_RATE_LIMIT
    assert guest.registry.room_of(guest.peer) is None

    real_time = main.time
    clock = SimpleNamespace(
        monotonic=lambda: real_time.monotonic() + main.ABUSE_WINDOW_SECONDS + 1,
        monotonic_ns=real_time.monotonic_ns, time=real_time.time,
    )
    monkeypatch.setattr(main, "time", clock)
    await main.handle_join_room(guest, {"code": room.code})
    assert guest.registry.room_of(guest.peer) is room


@pytest.mark.asyncio
async def test_ip_join_budget_survives_reconnect_and_refusal_does_not_extend_it(
    main, app, monkeypatch,
):
    monkeypatch.setattr(main, "MAX_FAILED_JOINS_PER_IP_WINDOW", 3)
    host = add_peer(main, app, "host", "203.0.113.8")
    room = host.registry.create(host.peer, private=True)
    original_time = main.time
    moment = [original_time.monotonic()]
    monkeypatch.setattr(main, "time", SimpleNamespace(
        monotonic=lambda: moment[0], monotonic_ns=original_time.monotonic_ns,
        time=original_time.time,
    ))
    for index in range(3):
        context = add_peer(main, app, f"wrong-{index}")
        with pytest.raises(main.RoomError):
            await main.handle_join_room(context, {"code": "ZZZ-ZZZ"})
    replacement = add_peer(main, app, "replacement")
    for _ in range(4):
        moment[0] += 1
        with pytest.raises(main.RoomError) as refused:
            await main.handle_join_room(replacement, {"code": room.code})
        assert refused.value.code == main.protocol.ERR_RATE_LIMIT
    moment[0] += main.ABUSE_WINDOW_SECONDS - 3
    await main.handle_join_room(replacement, {"code": room.code})
    assert replacement.registry.room_of(replacement.peer) is room


@pytest.mark.asyncio
@pytest.mark.parametrize("scope", ["peer", "global"])
async def test_diagnostic_rate_gate_rejects_without_reading_body(main, app, monkeypatch, scope):
    context = add_peer(main, app)
    if scope == "peer":
        monkeypatch.setattr(main, "MAX_DIAGNOSTICS_PER_PEER", 1)
    else:
        monkeypatch.setattr(main, "MAX_DIAGNOSTICS_GLOBAL", 1)
    accepted = await main.diagnostics_handler(request(app, context, Body(report(main))))
    assert accepted.status == 201
    if scope == "global":
        context = add_peer(main, app, "second")
    body = Body(report(main, "extra"))
    rejected = await main.diagnostics_handler(request(app, context, body))
    assert rejected.status == 429
    assert body.reads == 0, "rate-limited body was consumed before admission"
    assert sorted(json.loads(p.read_bytes())["id"] for p in app[main.DIAGNOSTICS_KEY].root.glob("*.json")) == [
        "report-1",
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["idle", "total"])
async def test_diagnostic_body_deadlines_are_finite(main, app, monkeypatch, kind):
    monkeypatch.setattr(main, "DIAGNOSTIC_IDLE_TIMEOUT_SECONDS", 0.04, raising=False)
    monkeypatch.setattr(main, "DIAGNOSTIC_TOTAL_TIMEOUT_SECONDS", 0.09, raising=False)
    context = add_peer(main, app)
    if kind == "idle":
        body = Body(report(main), gate=asyncio.Event())
    else:
        body = Body(delay=0.015, repeat=True)
    response = await asyncio.wait_for(
        main.diagnostics_handler(request(app, context, body)), 0.5,
    )
    assert response.status == 408
    assert not list(app[main.DIAGNOSTICS_KEY].root.glob("*.json"))
    # Expiry released admission: an ordinary report can still be accepted.
    response = await main.diagnostics_handler(
        request(app, context, Body(report(main, f"after-{kind}"))),
    )
    assert response.status == 201


@pytest.mark.asyncio
async def test_concurrent_diagnostic_admission_and_cancel_release(main, app, monkeypatch):
    monkeypatch.setattr(main, "MAX_DIAGNOSTIC_READERS", 2, raising=False)
    monkeypatch.setattr(main, "MAX_DIAGNOSTIC_READERS_PER_PEER", 1, raising=False)
    contexts = [add_peer(main, app, f"reader-{index}") for index in range(3)]
    blocked = [Body(report(main, f"held-{index}"), gate=asyncio.Event()) for index in range(2)]
    tasks = []
    try:
        tasks.append(asyncio.create_task(main.diagnostics_handler(
            request(app, contexts[0], blocked[0]),
        )))
        await asyncio.wait_for(blocked[0].entered.wait(), 0.5)
        duplicate = Body(report(main, "duplicate"))
        response = await main.diagnostics_handler(request(app, contexts[0], duplicate))
        assert response.status == 429
        assert duplicate.reads == 0
        tasks.append(asyncio.create_task(main.diagnostics_handler(
            request(app, contexts[1], blocked[1]),
        )))
        await asyncio.wait_for(blocked[1].entered.wait(), 0.5)
        overflow = Body(report(main, "overflow"))
        response = await main.diagnostics_handler(request(app, contexts[2], overflow))
        assert response.status == 429
        assert overflow.reads == 0
        tasks[0].cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await tasks[0]
        response = await main.diagnostics_handler(
            request(app, contexts[2], Body(report(main, "after-cancel"))),
        )
        assert response.status == 201
        blocked[1].gate.set()
        assert (await tasks[1]).status == 201
    finally:
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


@pytest.mark.asyncio
async def test_yielded_media_is_retried_after_transient_disk_failure(main, app, monkeypatch):
    host = add_peer(main, app)
    room = host.registry.create(host.peer)
    store = app[main.STORAGE_KEY]
    current = store.reserve(room.code, "current.mp4", 4)
    current.part_path.write_bytes(b"film")
    store.commit(current)
    incoming = room.add_item(host.peer.id, main.protocol.ITEM_PERSONAL, "incoming")
    victim = room.add_item(host.peer.id, main.protocol.ITEM_PERSONAL, "later")
    reservation = store.reserve(room.code, "later.mp4", 4)
    reservation.part_path.write_bytes(b"late")
    path, victim.url = store.commit(reservation)
    victim.media_id, victim.size, victim.state = reservation.media_id, 4, main.protocol.ITEM_READY
    real_release = store.release_media
    failures = [True]

    def transient_failure(code, media_id):
        if media_id == reservation.media_id and failures.pop():
            raise PermissionError("disk temporarily unavailable")
        return real_release(code, media_id)

    monkeypatch.setattr(store, "release_media", transient_failure)
    # Returning an error to the first uploader is acceptable; losing ownership is not.
    with contextlib.suppress(OSError):
        await main.make_place_for(app, room, incoming)
    assert path.exists()
    assert reservation.media_id in room.retiring, "failed unlink lost its retry owner"
    monkeypatch.setattr(store, "release_media", real_release)
    await main.release_retired(app, room)
    assert not path.exists()
    assert reservation.media_id not in room.retiring
    assert incoming in room.queue and victim in room.queue
    assert victim.state == main.protocol.ITEM_WAITS_TURN


@pytest.mark.asyncio
@pytest.mark.parametrize("origin", ["yield", "remove", "retired", "drop_queue"])
async def test_cancelled_disk_release_keeps_all_retry_owners(main, app, monkeypatch, origin):
    host = add_peer(main, app)
    room = host.registry.create(host.peer)
    store = app[main.STORAGE_KEY]
    incoming = room.add_item(host.peer.id, main.protocol.ITEM_PERSONAL, "incoming")
    records = []
    for index in range(2):
        reservation = store.reserve(room.code, f"film-{index}.mp4", 4)
        reservation.part_path.write_bytes(b"film")
        path, url = store.commit(reservation)
        item = room.add_item(host.peer.id, main.protocol.ITEM_PERSONAL, f"film-{index}")
        item.url, item.media_id, item.state = url, reservation.media_id, main.protocol.ITEM_READY
        records.append((item, path))
    victim, _path = records[-1]
    if origin == "yield":
        expected = {victim.media_id}
        operation = main.make_place_for(app, room, incoming)
    elif origin == "remove":
        room.queue.remove(victim)
        expected = {victim.media_id}
        operation = main.release_item_media(app, room, victim)
    elif origin == "retired":
        expected = {entry.media_id for entry, _path in records}
        for entry, _path in records:
            room.queue.remove(entry)
            room.retire_again(entry.media_id)
        operation = main.release_retired(app, room)
    else:
        expected = {entry.media_id for entry, _path in records}
        operation = main.drop_queue_of(app, room, host.peer.id)
    loop = asyncio.get_running_loop()
    entered, finished = asyncio.Event(), asyncio.Event()
    release = threading.Event()
    original = store.release_media

    def held_then_failed(_code, _media_id):
        loop.call_soon_threadsafe(entered.set)
        try:
            assert release.wait(2), "test did not release its disk worker"
            raise PermissionError("disk failed after request cancellation")
        finally:
            loop.call_soon_threadsafe(finished.set)

    monkeypatch.setattr(store, "release_media", held_then_failed)
    task = asyncio.create_task(operation)
    try:
        await asyncio.wait_for(entered.wait(), 0.5)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert expected <= set(room.retiring), "cancellation lost a disk retry owner"
    finally:
        release.set()
        await asyncio.wait_for(finished.wait(), 0.5)
        await asyncio.gather(task, return_exceptions=True)
    monkeypatch.setattr(store, "release_media", original)
    await main.release_retired(app, room)
    assert not (expected & set(room.retiring))
    assert all(not path.exists() for _entry, path in records if path.stem in expected)


@pytest.mark.asyncio
async def test_cancelled_report_keeps_admission_until_actual_disk_completion(
    main, app, monkeypatch,
):
    monkeypatch.setattr(main, "MAX_DIAGNOSTIC_READERS", 1, raising=False)
    context = add_peer(main, app)
    reports = app[main.DIAGNOSTICS_KEY]
    original = reports.store
    loop = asyncio.get_running_loop()
    entered, finished = asyncio.Event(), asyncio.Event()
    release = threading.Event()

    def held_store(raw, report_id, *, sender=""):
        if report_id == "held":
            loop.call_soon_threadsafe(entered.set)
            try:
                assert release.wait(2), "test did not release its diagnostic writer"
                original(raw, report_id, sender=sender)
            finally:
                loop.call_soon_threadsafe(finished.set)
        else:
            original(raw, report_id, sender=sender)

    monkeypatch.setattr(reports, "store", held_store)
    task = asyncio.create_task(main.diagnostics_handler(
        request(app, context, Body(report(main, "held"))),
    ))
    try:
        await asyncio.wait_for(entered.wait(), 0.5)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        body = Body(report(main, "cannot-overtake-disk"))
        response = await main.diagnostics_handler(request(app, context, body))
        assert response.status == 429
        assert body.reads == 0
    finally:
        release.set()
        await asyncio.wait_for(finished.wait(), 0.5)
        await asyncio.gather(task, return_exceptions=True)
    # The worker's completion callback is the release event, not handler.cancel().
    readers_key = getattr(main, "DIAGNOSTIC_READERS_KEY", None)
    if readers_key is not None:
        async def released():
            while app[readers_key]:
                await asyncio.sleep(0)
        await asyncio.wait_for(released(), 0.5)
    response = await main.diagnostics_handler(
        request(app, context, Body(report(main, "after-disk"))),
    )
    assert response.status == 201
    assert sorted(json.loads(path.read_bytes())["id"] for path in reports.root.glob("*.json")) == [
        "after-disk", "held",
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["timeout", "reset", "backlog"])
async def test_failed_writer_is_evicted_and_other_peer_keeps_receiving(
    main, app, monkeypatch, failure,
):
    monkeypatch.setattr(main, "SEND_TIMEOUT_SECONDS", 0.03)
    monkeypatch.setattr(main, "MAX_SEND_BUFFER_BYTES", 128, raising=False)
    host, guest = add_peer(main, app, "host"), add_peer(main, app, "guest")
    room = host.registry.create(host.peer)
    host.registry.join(room.code, guest.peer)
    bad = Socket(
        blocked=failure == "timeout", failure=ConnectionResetError("network")
        if failure == "reset" else None, buffer=129 if failure == "backlog" else 0,
    )
    good = Socket()
    app[main.SOCKETS_KEY].update({host.peer.id: bad, guest.peer.id: good})
    payload = main.protocol.message(main.protocol.PONG, seq=1)
    await asyncio.wait_for(main.broadcast(app, room, payload), 0.5)
    assert good.frames == [main.protocol.encode(payload)]
    assert bad.closed or bad.transport.aborted, "failed writer remains live for future broadcasts"
    before = len(bad.frames)
    await asyncio.wait_for(main.broadcast(app, room, payload), 0.5)
    assert len(bad.frames) == before, "another frame was queued to a failed transport"
    assert len(good.frames) == 2


@pytest.mark.asyncio
async def test_same_socket_serializes_overlapping_broadcasts(main, monkeypatch):
    monkeypatch.setattr(main, "SEND_TIMEOUT_SECONDS", 0.2)
    peer = Socket(blocked=True)
    first = asyncio.create_task(main.send_to(peer, {"t": "first"}))
    second = None
    try:
        await asyncio.wait_for(peer.entered.wait(), 0.5)
        second = asyncio.create_task(main.send_to(peer, {"t": "second"}))
        # An event-loop checkpoint makes both callers runnable; no elapsed-time assumption.
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        peer.release.set()
        await asyncio.gather(first, second)
        assert peer.maximum_active == 1, "two writes owned the same socket concurrently"
        assert [json.loads(frame)["t"] for frame in peer.frames] == ["first", "second"]
    finally:
        peer.release.set()
        await asyncio.gather(*[task for task in (first, second) if task], return_exceptions=True)


@pytest.mark.asyncio
async def test_shutdown_event_closes_writers_before_cleanup(main, app, monkeypatch):
    monkeypatch.setattr(main, "SEND_TIMEOUT_SECONDS", 0.03)
    healthy, stuck = Socket(), Socket(close_blocked=True)
    app[main.SOCKETS_KEY].update({"healthy": healthy, "stuck": stuck})
    app.freeze()
    await asyncio.wait_for(app.shutdown(), 0.5)
    assert healthy.closed
    assert stuck.closed or stuck.transport.aborted
    # Fake sockets have no handler.finally to remove their lease. The live
    # integration below verifies the connection map after handlers exit.


@pytest.mark.asyncio
async def test_corrupt_partial_returns_error_releases_lock_and_allows_new_upload(main, app):
    context = add_peer(main, app)
    room = context.registry.create(context.peer)
    item = room.add_item(context.peer.id, main.protocol.ITEM_PERSONAL, "personal")
    store = app[main.STORAGE_KEY]
    reservation = store.reserve(room.code, "personal.mp4", 4, digest="a" * 64)
    reservation.part_path.write_bytes(b"corruption-longer-than-declared-size")
    app[main.UPLOAD_SESSIONS_KEY][(room.code, item.id)] = reservation
    req = request(app, context, Body())
    req.query = {"item": item.id}
    response = await asyncio.wait_for(main.upload_status_handler(req), 0.5)
    assert response.status == 409
    assert json.loads(response.body)["code"] == main.protocol.UPLOAD_REFUSED
    assert not reservation.part_path.exists()
    assert (room.code, item.id) not in app[main.UPLOAD_SESSIONS_KEY]
    lock = app[main.UPLOAD_LOCKS_KEY].get((room.code, item.id))
    assert lock is None or not lock.locked()
    fresh = store.reserve(room.code, "again.mp4", 4)
    store.abort(fresh)


def test_nginx_health_overwrites_client_real_ip(server_sources):
    fragment = (server_sources / "deploy/nginx-watchsync.conf").read_text(encoding="utf-8")
    location = re.search(r"location\s*=\s*/watch/healthz\s*\{([^}]+)\}", fragment)
    assert location
    assert re.search(r"proxy_set_header\s+X-Real-IP\s+\$remote_addr\s*;", location[1])


@pytest.mark.asyncio
async def test_real_nginx_separates_clients_and_ignores_forged_real_ip(
    main, server_sources, tmp_path, monkeypatch,
):
    nginx = shutil.which("nginx")
    if nginx is None:
        pytest.skip("real nginx scenario runs in the Linux platform runner")
    monkeypatch.setattr(main, "MAX_HEALTH_REQUESTS_PER_IP", 2)
    guard = main.AbuseGuard()

    async def health(req):
        address = main._remote_ip(req)
        return web.json_response({"client": address, "allowed": guard.health_allowed(address)})

    backend = web.Application()
    backend.router.add_get("/healthz", health)
    async with TestServer(backend) as server:
        fragment = (server_sources / "deploy/nginx-watchsync.conf").read_text(encoding="utf-8")
        fragment = fragment.replace("127.0.0.1:8123", f"127.0.0.1:{server.port}")
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            port = probe.getsockname()[1]
        config = tmp_path / "nginx.conf"
        config.write_text(
            "daemon off; master_process off;\n"
            f'pid "{tmp_path}/nginx.pid";\n'
            f'error_log "{tmp_path}/nginx-error.log" warn;\n'
            "events { worker_connections 64; }\nhttp { access_log off;\n"
            f'client_body_temp_path "{tmp_path}/body"; proxy_temp_path "{tmp_path}/proxy";\n'
            f"server {{ listen 127.0.0.1:{port};\n"
            "set_real_ip_from 127.0.0.1; real_ip_header X-MDA-Test-Remote;\n"
            + fragment + "\n} }\n", encoding="utf-8",
        )
        process = subprocess.Popen([nginx, "-p", str(tmp_path), "-c", str(config)])
        try:
            async with ClientSession() as client:
                async def ready():
                    while process.poll() is None:
                        try:
                            response = await client.get(f"http://127.0.0.1:{port}/watch/healthz")
                            await response.read()
                            return
                        except OSError:
                            await asyncio.sleep(0.01)
                    raise AssertionError((tmp_path / "nginx-error.log").read_text())

                await asyncio.wait_for(ready(), 3)
                for address in ("203.0.113.10", "203.0.113.11", "203.0.113.10"):
                    async with client.get(
                        f"http://127.0.0.1:{port}/watch/healthz",
                        headers={"X-MDA-Test-Remote": address, "X-Real-IP": "198.51.100.99"},
                    ) as response:
                        assert response.status == 200
                        payload = await response.json()
                        assert payload["client"] == address
                        assert payload["allowed"] is True
                for address, expected in (("203.0.113.10", False), ("203.0.113.11", True)):
                    async with client.get(
                        f"http://127.0.0.1:{port}/watch/healthz",
                        headers={"X-MDA-Test-Remote": address, "X-Real-IP": "198.51.100.98"},
                    ) as response:
                        assert (await response.json())["allowed"] is expected
                assert set(guard.health_requests_by_ip) >= {"203.0.113.10", "203.0.113.11"}
                assert "198.51.100.99" not in guard.health_requests_by_ip
        finally:
            process.terminate()
            try:
                process.wait(timeout=3)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=3)


@pytest.mark.asyncio
async def test_live_room_upload_and_shutdown_share_one_environment(main, app, monkeypatch):
    """A stalled report must not block room commands or final socket cleanup."""
    monkeypatch.setattr(main, "DIAGNOSTIC_IDLE_TIMEOUT_SECONDS", 0.04, raising=False)
    monkeypatch.setattr(main, "DIAGNOSTIC_TOTAL_TIMEOUT_SECONDS", 0.09, raising=False)
    async with TestClient(TestServer(app, shutdown_timeout=0.15)) as client:
        protocol = main.protocol

        async def frame(ws, kind):
            while True:
                message = await ws.receive(timeout=1)
                assert message.type == WSMsgType.TEXT
                payload = protocol.decode(message.data)
                if payload["t"] == kind:
                    return payload

        host, guest = await client.ws_connect("/ws"), await client.ws_connect("/ws")
        for index, ws in enumerate((host, guest)):
            await ws.send_str(protocol.encode(protocol.message(
                protocol.HELLO, version=protocol.PROTOCOL_VERSION, name=f"member-{index}",
            )))
            welcome = await frame(ws, protocol.WELCOME)
            if ws is host:
                host_welcome = welcome
                await ws.send_str(protocol.encode(protocol.message(protocol.CREATE_ROOM, private=False)))
                room = await frame(ws, protocol.ROOM)
            else:
                await ws.send_str(protocol.encode(protocol.message(protocol.JOIN_ROOM, code=room["code"])))
                await frame(ws, protocol.ROOM)
        blocked = Body(report(main), gate=asyncio.Event())
        context = SimpleNamespace(upload_token=host_welcome["upload_token"])
        diagnostic = asyncio.create_task(main.diagnostics_handler(request(app, context, blocked)))
        try:
            await asyncio.wait_for(blocked.entered.wait(), 0.5)
            await guest.send_str(protocol.encode(protocol.message(protocol.PING, seq=9, t1=1)))
            assert (await frame(guest, protocol.PONG))["seq"] == 9
            # Concurrent corrupt upload uses the same live owner and server storage.
            peer = app[main.REGISTRY_KEY].peer(host_welcome["peer_id"])
            active_room = app[main.REGISTRY_KEY].room_of(peer)
            item = active_room.add_item(peer.id, protocol.ITEM_PERSONAL, "corrupt")
            reservation = app[main.STORAGE_KEY].reserve(active_room.code, "film.mp4", 4)
            reservation.part_path.write_bytes(b"oversized")
            app[main.UPLOAD_SESSIONS_KEY][(active_room.code, item.id)] = reservation
            response = await asyncio.wait_for(client.get(
                "/upload", params={"item": item.id},
                headers={"Authorization": f"Bearer {host_welcome['upload_token']}"},
            ), 0.5)
            assert response.status == 409
            assert (await asyncio.wait_for(diagnostic, 0.5)).status == 408
        finally:
            diagnostic.cancel()
            await asyncio.gather(diagnostic, return_exceptions=True)
            await host.close()
            await guest.close()
    assert not app[main.SOCKETS_KEY]
    assert all(task.done() for task in app[main.TASKS_KEY])
    assert not app[main.MEMBER_PROGRESS_KEY].tasks


@pytest.mark.asyncio
async def test_live_shutdown_closes_greeted_and_prehello_connections(main, app):
    async with TestClient(TestServer(app, shutdown_timeout=0.15)) as client:
        greeted = await client.ws_connect("/ws")
        pending = await client.ws_connect("/ws")
        try:
            await greeted.send_str(main.protocol.encode(main.protocol.message(
                main.protocol.HELLO, version=main.protocol.PROTOCOL_VERSION, name="shutdown",
            )))
            welcome = await greeted.receive(timeout=1)
            assert welcome.type == WSMsgType.TEXT
            assert main.protocol.decode(welcome.data)["t"] == main.protocol.WELCOME
            await asyncio.wait_for(app.shutdown(), 0.5)
            for ws in (greeted, pending):
                message = await ws.receive(timeout=0.5)
                assert message.type in (WSMsgType.CLOSE, WSMsgType.CLOSED)

            async def handlers_released():
                while (app[main.SOCKETS_KEY] or app[main.TOKENS_KEY]
                       or app[main.ABUSE_KEY].pending_total):
                    await asyncio.sleep(0)

            await asyncio.wait_for(handlers_released(), 0.5)
            # No late handshake may register a new owner after shutdown.
            async with client.get("/ws") as response:
                assert response.status == 503
        finally:
            await greeted.close()
            await pending.close()
