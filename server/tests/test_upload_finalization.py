"""Real HTTP boundaries between all bytes received and SHA-256 publication.

The hash is gated, not replaced by a successful result: the real digest still
reads the uploaded part after the gate. There are no large or generated videos.
"""

from __future__ import annotations

import asyncio
import importlib.util
import subprocess
import sys
import threading
from pathlib import Path

import pytest
from aiohttp.test_utils import TestClient, TestServer
from app import main, protocol

from .test_end_to_end import Client, upload_headers

pytestmark = pytest.mark.asyncio
ASYNC = {"Upload-Finalize": "async-v1"}
BODY = b"an already prepared personal video" * 37


@pytest.fixture
def upload_server(request, tmp_path, monkeypatch):
    revision = request.config.getoption("--server-baseline-revision")
    if not revision:
        return main
    root = Path(__file__).resolve().parents[2]
    raw = subprocess.run(
        ["git", "show", f"{revision}:server/app/main.py"], cwd=root,
        capture_output=True, check=True,
    ).stdout
    path = tmp_path / "immutable_upload_main.py"
    path.write_bytes(raw)
    spec = importlib.util.spec_from_file_location("app._upload_finalization_baseline", path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, module)
    spec.loader.exec_module(module)
    # Analytics imports app.main's AppKeys. The immutable handlers must share
    # those identities, just as they do in a normal single-module application.
    for name, value in vars(main).items():
        if name.endswith("_KEY") and hasattr(module, name):
            setattr(module, name, value)
    return module


@pytest.fixture
async def upload_lab(upload_server, tmp_path):
    async with TestClient(TestServer(upload_server.create_app(
        upload_root=tmp_path / "uploads", public_base="https://test.invalid/watch",
        storage_options={"free_reserve_bytes": 1},
    ))) as client:
        socket = await client.ws_connect("/ws")
        person = Client(socket)
        await person.hello("Uploader")
        await person.create_room()
        item = await person.queue_add(protocol.ITEM_PERSONAL, title="Prepared")
        address = f"/upload?name=prepared.mp4&item={item}"
        yield client, person, item, address
        if not socket.closed:
            await socket.close()


class HashGate:
    def __init__(self, real):
        self.entered = threading.Event()
        self.release = threading.Event()
        self.real = real
        self.calls = 0
        self.path: Path | None = None

    def __call__(self, path, expected):
        self.calls += 1
        self.path = path
        self.entered.set()
        assert self.release.wait(8), "test failed to release physical digest worker"
        return self.real(path, expected)

    async def until_entered(self):
        assert await asyncio.to_thread(self.entered.wait, 2), "digest never started"


@pytest.fixture
def digest_gate(upload_server, monkeypatch):
    gate = HashGate(upload_server._has_digest)
    monkeypatch.setattr(upload_server, "_has_digest", gate)
    yield gate
    gate.release.set()


async def start(client, person, address, *, body=BODY, asynchronous=True):
    headers = upload_headers(person, body)
    if asynchronous:
        headers.update(ASYNC)
    response = await client.post(address, data=b"", headers=headers)
    assert response.status == 200, await response.text()
    return {"Authorization": f"Bearer {person.upload_token}", **(ASYNC if asynchronous else {})}


async def until_terminal(client, address, headers):
    async def wait():
        while True:
            response = await client.get(address, headers=headers)
            payload = await response.json()
            if response.status != 202:
                return response.status, payload
            await asyncio.sleep(.005)
    return await asyncio.wait_for(wait(), 2)


async def test_final_patch_and_status_are_fast_while_real_digest_is_blocked(
    upload_lab, upload_server, digest_gate,
):
    client, person, item_id, address = upload_lab
    headers = await start(client, person, address)
    pending = asyncio.create_task(client.patch(
        address, data=BODY, headers={**headers, protocol.UPLOAD_OFFSET_HEADER: "0"},
    ))
    try:
        await digest_gate.until_entered()
        response = await asyncio.wait_for(asyncio.shield(pending), .5)
        assert response.status == 202
        payload = await response.json()
        assert payload == {"state": "verifying", "offset": len(BODY), "size": len(BODY)}
        status = await asyncio.wait_for(client.get(address, headers=headers), .5)
        assert status.status == 202
        assert await status.json() == payload
        room = client.app[upload_server.REGISTRY_KEY].room_of(
            client.app[upload_server.REGISTRY_KEY].peer(person.peer_id))
        assert room.upload_item(item_id).ready is False
        assert digest_gate.path is not None and digest_gate.path.read_bytes() == BODY
        digest_gate.release.set()
        code, ready = await until_terminal(client, address, headers)
        assert code == 200 and ready["url"]
        assert ready["size"] == len(BODY)
        assert digest_gate.calls == 1
        assert room.upload_item(item_id).ready
        assert client.app[upload_server.STORAGE_KEY].root.joinpath(
            person.room_code).exists()
    finally:
        digest_gate.release.set()
        await asyncio.wait_for(pending, 3)


async def test_legacy_client_waits_for_digest_and_gets_synchronous_200(
    upload_lab, digest_gate,
):
    client, person, _item, address = upload_lab
    headers = await start(client, person, address, asynchronous=False)
    pending = asyncio.create_task(client.patch(
        address, data=BODY, headers={**headers, protocol.UPLOAD_OFFSET_HEADER: "0"},
    ))
    try:
        await digest_gate.until_entered()
        assert not pending.done(), "legacy client received an unnegotiated async response"
        digest_gate.release.set()
        response = await asyncio.wait_for(pending, 3)
        assert response.status == 200
        assert (await response.json())["url"]
    finally:
        digest_gate.release.set()
        await asyncio.wait_for(pending, 3)


async def test_digest_failure_is_observable_by_status_without_retransmission(
    upload_lab, upload_server, digest_gate,
):
    client, person, _item, address = upload_lab
    headers = await start(client, person, address)
    corrupted = bytes([BODY[0] ^ 1]) + BODY[1:]
    pending = asyncio.create_task(client.patch(
        address, data=corrupted, headers={**headers, protocol.UPLOAD_OFFSET_HEADER: "0"},
    ))
    try:
        await digest_gate.until_entered()
        response = await asyncio.wait_for(asyncio.shield(pending), .5)
        assert response.status == 202
        digest_gate.release.set()
        code, payload = await until_terminal(client, address, headers)
        assert code == 400 and payload["code"] == protocol.UPLOAD_DIGEST
        repeated = await client.get(address, headers=headers)
        assert repeated.status == 400
        assert (await repeated.json())["code"] == protocol.UPLOAD_DIGEST
        assert digest_gate.calls == 1
        assert not client.app[upload_server.UPLOAD_SESSIONS_KEY]
        assert not list(client.app[upload_server.STORAGE_KEY].root.rglob("*.part"))
        assert not list(client.app[upload_server.STORAGE_KEY].root.rglob("*.mp4"))
    finally:
        digest_gate.release.set()
        await asyncio.wait_for(pending, 3)


async def test_lost_final_ack_status_and_repeated_start_never_hash_twice(
    upload_lab, digest_gate,
):
    client, person, _item, address = upload_lab
    headers = await start(client, person, address)
    pending = asyncio.create_task(client.patch(
        address, data=BODY, headers={**headers, protocol.UPLOAD_OFFSET_HEADER: "0"},
    ))
    try:
        await digest_gate.until_entered()
        response = await asyncio.wait_for(asyncio.shield(pending), .5)
        assert response.status == 202
        response.close()  # caller deliberately never consumes the final ACK body
        digest_gate.release.set()
        code, received = await until_terminal(client, address, headers)
        assert code == 200
        again = await client.post(address, data=b"", headers={**upload_headers(person, BODY), **ASYNC})
        assert again.status == 200
        assert (await again.json())["url"] == received["url"]
        duplicate = await client.patch(
            address, data=BODY, headers={**headers, protocol.UPLOAD_OFFSET_HEADER: "0"})
        assert duplicate.status == 200
        assert (await duplicate.json())["url"] == received["url"]
        assert digest_gate.calls == 1
    finally:
        digest_gate.release.set()
        await asyncio.wait_for(pending, 3)


async def test_delete_does_not_unlink_a_part_while_digest_still_reads_it(
    upload_lab, upload_server, digest_gate, monkeypatch,
):
    client, person, item_id, address = upload_lab
    headers = await start(client, person, address)
    pending = asyncio.create_task(client.patch(
        address, data=BODY, headers={**headers, protocol.UPLOAD_OFFSET_HEADER: "0"},
    ))
    deletion = None
    delete_entered = asyncio.Event()
    abort = upload_server.abort_item_upload

    async def observed_abort(*args, **kwargs):
        delete_entered.set()
        return await abort(*args, **kwargs)

    monkeypatch.setattr(upload_server, "abort_item_upload", observed_abort)
    try:
        await digest_gate.until_entered()
        response = await asyncio.wait_for(asyncio.shield(pending), .5)
        assert response.status == 202
        deletion = asyncio.create_task(client.delete(address, headers=headers))
        await asyncio.wait_for(delete_entered.wait(), 2)
        assert digest_gate.path is not None and digest_gate.path.is_file()
        digest_gate.release.set()
        deleted = await asyncio.wait_for(deletion, 3)
        assert deleted.status == 204
        assert not client.app[upload_server.UPLOAD_SESSIONS_KEY]
        assert not list(client.app[upload_server.STORAGE_KEY].root.rglob("*.part"))
        room = client.app[upload_server.REGISTRY_KEY].room_of(
            client.app[upload_server.REGISTRY_KEY].peer(person.peer_id))
        assert room.upload_item(item_id).ready is False
        assert not list(client.app[upload_server.STORAGE_KEY].root.rglob("*.mp4"))
    finally:
        digest_gate.release.set()
        await asyncio.wait_for(pending, 3)
        if deletion is not None:
            await asyncio.wait_for(deletion, 3)


async def test_queue_remove_waits_for_physical_hash_and_never_publishes(
    upload_lab, upload_server, digest_gate, monkeypatch,
):
    client, person, item_id, address = upload_lab
    headers = await start(client, person, address)
    pending = asyncio.create_task(client.patch(
        address, data=BODY, headers={**headers, protocol.UPLOAD_OFFSET_HEADER: "0"},
    ))
    abort_entered = asyncio.Event()
    abort = upload_server.abort_item_upload

    async def observed_abort(*args, **kwargs):
        abort_entered.set()
        return await abort(*args, **kwargs)

    monkeypatch.setattr(upload_server, "abort_item_upload", observed_abort)
    try:
        await digest_gate.until_entered()
        response = await asyncio.wait_for(asyncio.shield(pending), .5)
        assert response.status == 202
        await person.send(protocol.QUEUE_REMOVE, id=item_id)
        await asyncio.wait_for(abort_entered.wait(), 2)
        assert digest_gate.path is not None and digest_gate.path.is_file()
        # The same WebSocket must process its next command while the disk
        # reader still owns the part. Cleanup is not the protocol ACK barrier.
        await asyncio.wait_for(person.settle(), .5)
        assert digest_gate.path.is_file()
        verifier = client.app[upload_server.UPLOAD_VERIFYING_KEY][
            (person.room_code, item_id)
        ].task
        assert verifier is not None
        digest_gate.release.set()
        await asyncio.wait_for(verifier, 2)
        assert not client.app[upload_server.UPLOAD_SESSIONS_KEY]
        assert not list(client.app[upload_server.STORAGE_KEY].root.rglob("*.part"))
        assert not list(client.app[upload_server.STORAGE_KEY].root.rglob("*.mp4"))
    finally:
        digest_gate.release.set()
        await asyncio.wait_for(pending, 3)


async def test_application_shutdown_drains_physical_hash_before_file_cleanup(
    upload_lab, upload_server, digest_gate,
):
    client, person, _item, address = upload_lab
    headers = await start(client, person, address)
    pending = asyncio.create_task(client.patch(
        address, data=BODY, headers={**headers, protocol.UPLOAD_OFFSET_HEADER: "0"},
    ))
    shutdown = None
    try:
        await digest_gate.until_entered()
        response = await asyncio.wait_for(asyncio.shield(pending), .5)
        assert response.status == 202
        shutdown = asyncio.create_task(client.app.shutdown())
        await asyncio.wait_for(client.app[upload_server.SHUTTING_DOWN_KEY].wait(), 2)
        assert not shutdown.done()
        assert digest_gate.path is not None and digest_gate.path.is_file()
        digest_gate.release.set()
        await asyncio.wait_for(shutdown, 3)
        assert not client.app[upload_server.UPLOAD_VERIFYING_KEY]
        assert not client.app[upload_server.UPLOAD_SESSIONS_KEY]
        assert not list(client.app[upload_server.STORAGE_KEY].root.rglob("*.part"))
        assert not list(client.app[upload_server.STORAGE_KEY].root.rglob("*.mp4"))
    finally:
        digest_gate.release.set()
        await asyncio.wait_for(pending, 3)
        if shutdown is not None:
            await asyncio.wait_for(shutdown, 3)


async def test_hash_parallelism_and_pending_are_bounded_and_full_part_recovers(
    upload_lab, upload_server, monkeypatch,
):
    client, first, _item, first_address = upload_lab
    # Exercise the production admission algorithm at a small boundary; the
    # actual semaphore remains its configured two physical readers.
    monkeypatch.setattr(upload_server, "MAX_UPLOAD_VERIFICATIONS", 3, raising=False)
    real = upload_server._has_digest
    release = threading.Event()
    two_entered = threading.Event()
    lock = threading.Lock()
    calls = active = maximum = 0

    def hash_file(path, expected):
        nonlocal calls, active, maximum
        with lock:
            calls += 1
            active += 1
            maximum = max(maximum, active)
            if active == 2:
                two_entered.set()
        try:
            assert release.wait(8)
            return real(path, expected)
        finally:
            with lock:
                active -= 1

    monkeypatch.setattr(upload_server, "_has_digest", hash_file)
    people, addresses, headers = [first], [first_address], []
    sockets = []
    try:
        for index in range(3):
            socket = await client.ws_connect("/ws")
            sockets.append(socket)
            person = Client(socket)
            await person.hello(f"Uploader {index}")
            await person.create_room()
            item = await person.queue_add(protocol.ITEM_PERSONAL, title="Prepared")
            people.append(person)
            addresses.append(f"/upload?name=prepared.mp4&item={item}")
        for index, (person, address) in enumerate(zip(people, addresses, strict=True)):
            auth = await start(client, person, address)
            headers.append(auth)
            response = await asyncio.wait_for(client.patch(
                address, data=BODY, headers={**auth, protocol.UPLOAD_OFFSET_HEADER: "0"}), .5)
            if index < 3:
                assert response.status == 202
            else:
                assert response.status == 409
                assert (await response.json())["code"] == protocol.UPLOAD_BUSY
        assert await asyncio.to_thread(two_entered.wait, 2)
        with lock:
            assert calls == maximum == active == 2
        assert len(client.app[upload_server.UPLOAD_VERIFYING_KEY]) == 3
        release.set()
        for address, auth in zip(addresses, headers, strict=True):
            status, payload = await until_terminal(client, address, auth)
            assert status == 200 and payload["url"]
        with lock:
            assert maximum == 2 and active == 0 and calls == 4
    finally:
        release.set()
        for socket in sockets:
            if not socket.closed:
                await socket.close()
