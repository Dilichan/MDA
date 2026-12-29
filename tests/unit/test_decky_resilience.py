"""One Decky/API package: wire DTO, frontend lifecycle and native deadlines.

Steam and the React host are controlled by the executable TS harness. Local
Qt IPC, HTTP and WebSocket transports are real and every peer is owned.
"""

from __future__ import annotations

import base64
import contextlib
import hashlib
import importlib.util
import json
import logging
import shutil
import socket
import subprocess
import sys
import threading
import time
import types
import uuid
from pathlib import Path
from types import SimpleNamespace

import pytest
from PySide6.QtCore import QEvent
from PySide6.QtNetwork import QLocalSocket

from tests.unit.decky_frontend_test_sources import typescript_package

ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture(scope="module")
def engines(request, tmp_path_factory):
    revision = request.config.getoption("--decky-baseline-revision")
    source = ROOT
    with pytest.MonkeyPatch.context() as patch:
        if revision:
            source = tmp_path_factory.mktemp("decky-source")
            paths = ["src/mediadl/ui/bridge.py", "src/mediadl/services/decky_install.py",
                     "linux/decky/main.py", "linux/decky/src/index.tsx",
                     "linux/decky/src/roomWindow.tsx", "linux/decky/src/geometry.ts",
                     "linux/decky/src/status.ts"]
            for relative in paths:
                result = subprocess.run(["git", "show", f"{revision}:{relative}"],
                                        cwd=ROOT, capture_output=True, check=False)
                if result.returncode and relative.endswith("status.ts"):
                    continue  # Old index legitimately owns its own poll callbacks.
                assert result.returncode == 0, result.stderr.decode(errors="replace")
                target = source / relative
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(result.stdout)
        fake = types.ModuleType("decky")
        fake.logger = logging.getLogger("test.decky")
        patch.setitem(sys.modules, "decky", fake)
        modules = []
        for relative, alias in [
            ("src/mediadl/ui/bridge.py", "mediadl.ui.resilience_bridge"),
            ("src/mediadl/services/decky_install.py", "mediadl.services.resilience_decky_install"),
            ("linux/decky/main.py", "resilience_decky_backend"),
        ]:
            spec = importlib.util.spec_from_file_location(alias, source / relative)
            assert spec and spec.loader
            module = importlib.util.module_from_spec(spec)
            patch.setitem(sys.modules, alias, module)
            spec.loader.exec_module(module)
            modules.append(module)
        yield SimpleNamespace(bridge=modules[0], install=modules[1], backend=modules[2],
                              ts=source / "linux/decky/src")


@pytest.fixture
def bridge(engines, qapp):
    from tests.unit.test_local_api_bridge import Queue, Watch

    queue, watch = Queue(), Watch()
    tasks = [{"id": f"t{i}", "title": "星" * 2000, "statusLabel": "STATUS",
              "stageLabel": "STAGE", "progress": 42.6, "speedText": "SPEED", "etaText": "ETA",
              "url": "https://example.invalid/private", "outputPath": "/private/file",
              "error": {"trace": "秘密" * 2000}} for i in range(24)]
    queue.model = SimpleNamespace(items=tasks)
    watch.servers = [{"id": f"s{i}", "name": f"SERVER{i}", "current": i == 34,
                      "url": f"wss://example.invalid/{i}", "credential": "private"} for i in range(35)]
    watch.publicRooms = [{"key": f"r{i}", "name": f"ROOM{i}", "code": str(i),
                          "serverId": "s34", "privatePayload": "not a DTO"} for i in range(75)]
    api = engines.bridge.LocalApiBridge({"queue": queue, "watch": watch})
    try:
        yield SimpleNamespace(api=api, queue=queue, watch=watch)
    finally:
        api.close()
        api.deleteLater()
        qapp.sendPostedEvents(None, QEvent.DeferredDelete)


def test_hello_does_not_read_or_serialize_queue_and_state_pages_keep_selection(bridge):
    class CountingModel:
        reads = 0

        @property
        def items(self):
            self.reads += 1
            return rows

    rows = bridge.queue.model.items
    bridge.queue.model = model = CountingModel()
    hello = bridge.api.call("hello", {})
    assert model.reads == 0, "hello serialized queue before the actual state request"
    assert set(hello) == {"api", "version"}
    first = bridge.api.call("state", {})
    assert len(first["downloads"]["items"]) == 6
    assert len(first["servers"]) == 10 and len(first["rooms"]) == 20
    assert first["selectedServer"]["id"] == "s34"
    second = bridge.api.call("state", {"downloadsOffset": 6, "serversOffset": 10, "roomsOffset": 20})
    assert second["downloads"]["items"][0]["id"] == "t6"
    assert second["servers"][0]["id"] == "s10" and second["rooms"][0]["key"] == "r20"
    assert second["selectedServer"]["id"] == "s34"
    assert second["paging"]["downloads"] == {"offset": 6, "limit": 6, "total": 24}
    assert not ({"url", "error", "outputPath"} & second["downloads"]["items"][0].keys())


def test_full_wire_reply_has_finite_numbers_and_bounded_utf8(engines, bridge, qtbot, tmp_path, monkeypatch):
    module = engines.bridge
    bridge.watch.position, bridge.watch.duration = float("nan"), float("inf")
    bridge.watch.volume = 10**90
    reply = bridge.api.call("state", {})
    encoded = json.dumps(reply, ensure_ascii=False, allow_nan=False).encode()
    assert len(encoded) < 1024 * 1024
    assert abs(reply["room"]["volume"]) <= 2**53 - 1
    name = "mda-dto-" + uuid.uuid4().hex if sys.platform == "win32" else str(tmp_path / "api.sock")
    monkeypatch.setattr(module, "socket_name", lambda: name)
    assert bridge.api.start()
    client = QLocalSocket()
    received = bytearray()
    client.readyRead.connect(lambda: received.extend(bytes(client.readAll())))
    try:
        client.connectToServer(name)
        qtbot.waitUntil(lambda: client.state() == QLocalSocket.ConnectedState)
        client.write(json.dumps({"version": module.API_VERSION, "id": 9, "method": "state"}).encode() + b"\n")
        qtbot.waitUntil(lambda: received.endswith(b"\n"))
        assert len(received) <= 1024 * 1024
        assert json.loads(received)["ok"]
    finally:
        client.abort()
        client.deleteLater()


@pytest.mark.skipif(sys.platform == "win32", reason="deck_state is a Unix/getuid caller")
@pytest.mark.parametrize("caller", ["legacy", "current"])
def test_deck_state_script_uses_the_live_api_contract(
    engines, bridge, qtbot, tmp_path, monkeypatch, capsys, caller,
):
    import hashlib

    path = tmp_path / "script-control.sock"
    monkeypatch.setattr(engines.bridge, "socket_name", lambda: str(path))
    assert bridge.api.start()
    source = ROOT / "scripts/deck_state.py"
    if caller == "legacy":
        source = ROOT / "tests/.pytest_cache/deck-state-baseline-b46c31b.py"
        if not source.is_file():
            pytest.skip("optional immutable old-caller export is absent; current caller still runs")
        # The Windows-owned export crosses the read-only Linux mount; it is
        # an immutable old caller, never a second implementation of its request.
        assert hashlib.sha256(source.read_bytes()).hexdigest() == (
            "19bf8e76bdba0c11dbeff8899301a957c377624e786b7102c026143230075cc3"
        )
    spec = importlib.util.spec_from_file_location(f"deck_state_native_{caller}", source)
    assert spec is not None and spec.loader is not None
    script = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(script)
    monkeypatch.setattr(script, "Path", lambda _value: path)
    frames, results, errors = [], [], []
    original = bridge.api._send

    def record(peer, value):
        frames.append(value)
        return original(peer, value)

    monkeypatch.setattr(bridge.api, "_send", record)

    def call():
        try:
            results.append(script.main())
        except BaseException as exc:
            errors.append(exc)

    worker = threading.Thread(target=call, daemon=True)
    worker.start()
    try:
        qtbot.waitUntil(lambda: not worker.is_alive(), timeout=4500)
        worker.join(1)
        assert not errors
        output = json.loads(capsys.readouterr().out)
        assert len(frames) == 1
        if caller == "legacy":
            assert results == [1] and output["api"] == "error"
            assert frames[0]["error"] == "unsupported_api"
        else:
            assert results == [0] and output["api"] == "ready"
            assert frames[0]["ok"] is True
            assert output["activeDownloads"] == bridge.queue.activeCount
            assert script.MAX_REPLY == engines.bridge.MAX_REPLY == 1024 * 1024
    finally:
        worker.join(4)
        assert not worker.is_alive(), "native script caller outlived its test"


def test_encoded_reply_cap_includes_id_and_nested_room_not_only_task_rows(engines):
    class Sink:
        payload = b""

        def write(self, data):
            self.payload += data
            return len(data)

        def flush(self):
            return True

    peer = Sink()
    engines.bridge.LocalApiBridge._send(peer, {
        "id": "雪" * 400000, "ok": True, "result": {"room": {"unexpected": "星" * 400000}},
    })
    assert len(peer.payload) <= 1024 * 1024, "encoded UTF-8 reply exceeded the transport contract"
    assert json.loads(peer.payload)["error"] == "reply_too_large"


@pytest.mark.asyncio
async def test_backend_forwards_pages_and_rejects_missing_room(engines, monkeypatch):
    plugin = engines.backend.Plugin()
    calls, reply = [], {"room": {}, "downloads": {"items": []}}

    async def ensure():
        pass

    async def request(method, params):
        calls.append((method, params))
        return reply

    monkeypatch.setattr(plugin, "_ensure_service", ensure)
    monkeypatch.setattr(plugin, "_request", request)
    pages = {"roomsOffset": 20, "serversOffset": 10}
    assert await plugin.status(pages) == reply
    assert calls == [("state", pages)]
    reply = {"ready": True}
    assert "error" in await plugin.status()
    assert engines.backend.API_VERSION == engines.bridge.API_VERSION
    assert engines.backend.MAX_REPLY == engines.bridge.MAX_REPLY == 1024 * 1024


@pytest.mark.parametrize("mode", ["transient", "sharing", "labels"])
def test_executable_frontend_host_and_qam_share_lifecycle(engines, bridge, mode):
    run_frontend(mode, source=engines.ts, snapshot=bridge.api.call("state", {}))


def run_frontend(mode, *, source=None, snapshot=None):
    """Shared executable host for the current polling and older regressions."""
    node = shutil.which("node")
    tools = typescript_package()
    if node is None or not tools.exists():
        pytest.skip("Node.js and TypeScript needed for executable Decky/JSX render")
    result = subprocess.run(
        [node, str(Path(__file__).with_name("decky_resilience.cjs")), str(tools),
         str(source or ROOT / "linux/decky/src"), mode],
        input=json.dumps(snapshot or {"room": {}, "downloads": {"items": []}, "rooms": [], "servers": []}),
        capture_output=True, text=True, timeout=20, check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    return result


@pytest.fixture
def native_peer():
    stop = threading.Event()
    listener = socket.socket()
    # Set the advertised receive window before TCP negotiation, not after
    # accept (Windows can otherwise retain the initial large window credit).
    listener.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4096)
    listener.bind(("127.0.0.1", 0))
    listener.listen()
    listener.settimeout(0.1)
    sockets, workers = [], []

    def start(handler):
        def run():
            while not stop.is_set():
                try:
                    peer, _address = listener.accept()
                except TimeoutError:
                    continue
                sockets.append(peer)
                try:
                    handler(peer, stop)
                except OSError:
                    pass
                finally:
                    peer.close()
                return
        worker = threading.Thread(target=run, daemon=True)
        workers.append(worker)
        worker.start()
        return listener.getsockname()[1]

    def close():
        stop.set()
        for peer in sockets:
            with contextlib.suppress(OSError):
                peer.shutdown(socket.SHUT_RDWR)
            peer.close()
        for worker in workers:
            worker.join(2)
        assert not any(worker.is_alive() for worker in workers)

    start.close = close
    try:
        yield start
    finally:
        close()
        listener.close()


def upgrade(peer):
    request = bytearray()
    while b"\r\n\r\n" not in request:
        block = peer.recv(4096)
        if not block:
            raise ConnectionError("owned peer closed before upgrade")
        request.extend(block)
    key = next(line.split(b":", 1)[1].strip() for line in request.split(b"\r\n")
               if line.lower().startswith(b"sec-websocket-key:"))
    digest = base64.b64encode(hashlib.sha1(key + b"258EAFA5-E914-47DA-95CA-C5AB0DC85B11").digest())
    peer.sendall(b"HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
                 b"Sec-WebSocket-Accept: " + digest + b"\r\n\r\n")


@pytest.mark.parametrize("mode", ["ping", "partial", "send", "healthy"])
def test_websocket_deadline_includes_frames_and_send(engines, native_peer, monkeypatch, mode):
    module = engines.install

    def serve(peer, stop):
        if mode == "send":
            peer.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4096)
        upgrade(peer)
        if mode == "healthy":
            peer.sendall(b'\x81\x0b{"ok":true}')
        elif mode == "partial":
            peer.sendall(b"\x81\x7e\x00\x40")
            while not stop.wait(0.02):
                peer.sendall(b" ")
        elif mode == "ping":
            while not stop.wait(0.02):
                peer.sendall(b"\x89\x00")
        else:
            stop.wait(3)

    port = native_peer(serve)
    monkeypatch.setattr(module, "_DECKY_PORT", port)
    client = module._DeckySocket("owned-test-token")
    if mode == "send":
        client._socket.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 4096)
        # A small SO_SNDBUF alone does not prove backpressure: TCP may still
        # accept the whole frame into the peer's advertised window. Fill the
        # owned transport until its non-writable state actually persists.
        client._socket.setblocking(False)
        finish = time.monotonic() + 1
        progressed, filled = time.monotonic(), 0
        while time.monotonic() < finish:
            try:
                filled += client._socket.send(b"x" * 65536)
                progressed = time.monotonic()
                assert filled < 16 * 1024 * 1024, "owned peer did not apply receive backpressure"
            except BlockingIOError:
                if time.monotonic() - progressed > 0.05:
                    break
                time.sleep(0.005)
        else:
            pytest.fail("owned TCP peer did not remain blocked")
        client._socket.settimeout(3)
    outcomes = []

    def call():
        try:
            if mode == "send":
                client._deadline = time.monotonic() + 0.12
                client.send_json({"payload": "x" * (256 * 1024)})
            else:
                outcomes.append(client.receive_json(0.12))
        except (OSError, module.DeckyInstallError) as error:
            outcomes.append(error)

    worker = threading.Thread(target=call, daemon=True)
    worker.start()
    try:
        worker.join(0.8)
        assert not worker.is_alive(), f"{mode} traffic bypassed the absolute RPC deadline"
        if mode == "healthy":
            assert outcomes == [{"ok": True}]
        else:
            assert outcomes and isinstance(outcomes[0], BaseException)
    finally:
        with contextlib.suppress(OSError):
            client._socket.shutdown(socket.SHUT_RDWR)
        client.close()
        worker.join(2)
        assert not worker.is_alive()


@pytest.mark.parametrize("mode", ["drip", "valid", "oversize"])
def test_auth_token_uses_total_http_deadline_and_size_limit(engines, monkeypatch, native_peer, mode):
    module = engines.install

    def serve(peer, stop):
        request = bytearray()
        while b"\r\n\r\n" not in request:
            block = peer.recv(4096)
            if not block:
                raise ConnectionError("owned HTTP peer closed before headers")
            request.extend(block)
        size = 4097 if mode == "oversize" else 4096
        peer.sendall(f"HTTP/1.1 200 OK\r\nContent-Length: {size}\r\n\r\n".encode())
        if mode == "drip":
            while not stop.wait(0.02):
                peer.sendall(b"a")
        else:
            peer.sendall(b"a" * size)

    monkeypatch.setattr(module, "_DECKY_PORT", native_peer(serve))
    outcomes = []

    def read():
        try:
            outcomes.append(module._read_auth_token())
        except BaseException as error:
            outcomes.append(error)

    worker = threading.Thread(target=read, daemon=True)
    worker.start()
    try:
        worker.join(3.7)
        assert not worker.is_alive(), "a drip-fed token kept its HTTP worker beyond the total 3s deadline"
        if mode == "valid":
            assert outcomes == ["a" * 4096]
        else:
            assert outcomes and isinstance(outcomes[0], module.DeckyInstallError)
    finally:
        native_peer.close()
        worker.join(2)
        assert not worker.is_alive()
