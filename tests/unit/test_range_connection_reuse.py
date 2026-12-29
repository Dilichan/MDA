"""Worker-owned HTTP/1.1 ranges reuse verified transports and release them."""

from __future__ import annotations

import contextlib
import http.server
import importlib.util
import io
import json
import os
import socket
import ssl
import subprocess
import sys
import threading
import time
import traceback
from pathlib import Path
from types import SimpleNamespace

import pytest

from mediadl.downloader.exceptions import DownloadError, ErrorCode
from mediadl.watch import fragmented, pinned_http
from tests.unit.test_pinned_http import certificate

CONTENT = bytes(range(256)) * 4096
ETAG = '"range-reuse-v1"'
CHUNK = 64 * 1024


class RangeServer(http.server.ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, *, setup_delay=0.0, tls=None, mode="normal"):
        self.setup_delay = setup_delay
        self.mode = mode
        self.hold = threading.Event()
        self.context = None
        self.fingerprint = ""
        self.changed = threading.Condition()
        self.connections = 0
        self.holding_headers = 0
        self.holding_body = 0
        self.live: set[socket.socket] = set()
        self.requests: list[tuple[int, str, str, str]] = []
        super().__init__(("127.0.0.1", 0), RangeHandler)
        if tls is not None:
            cert, key, self.fingerprint = tls
            self.context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            self.context.load_cert_chain(cert, key)

    def get_request(self):
        transport, address = super().get_request()
        transport.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        with self.changed:
            self.connections += 1
            self.live.add(transport)
            self.changed.notify_all()
        if self.context is not None:
            raw = transport
            try:
                transport = self.context.wrap_socket(raw, server_side=True)
            except OSError:
                with self.changed:
                    self.live.discard(raw)
                    self.changed.notify_all()
                raw.close()
                raise
            with self.changed:
                self.live.discard(raw)
                self.live.add(transport)
                self.changed.notify_all()
        return transport, address

    def shutdown_request(self, request):
        try:
            super().shutdown_request(request)
        finally:
            with self.changed:
                self.live.discard(request)
                self.changed.notify_all()

    @property
    def url(self):
        scheme = "https" if self.context is not None else "http"
        return f"{scheme}://127.0.0.1:{self.server_port}/clip.mp4"

    def until(self, condition, timeout=5):
        with self.changed:
            assert self.changed.wait_for(condition, timeout), "server checkpoint timed out"

    def handle_error(self, *_args):
        pass  # Deliberately aborted client sockets are part of these scenarios.


class RangeHandler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def setup(self):
        super().setup()
        # A repeatable connection setup cost, not a claim about Internet throughput.
        if self.server.setup_delay:
            time.sleep(self.server.setup_delay)

    def do_GET(self):
        wanted = self.headers.get("Range", "")
        first, last = wanted.removeprefix("bytes=").split("-")
        start, end = int(first), int(last)
        with self.server.changed:
            self.server.requests.append((
                self.client_address[1], wanted, self.headers.get("If-Match", ""),
                self.headers.get("Accept-Encoding", ""),
            ))
            self.server.changed.notify_all()
        time.sleep(0.003)
        body = CONTENT[start:end + 1]
        mode = self.server.mode
        if mode == "stall_headers":
            with self.server.changed:
                self.server.holding_headers += 1
                self.server.changed.notify_all()
            self.server.hold.wait(5)
            self.close_connection = True
            return
        self.send_response(206)
        self.send_header("Content-Length", str(len(body)))
        actual_start = start + 1 if mode == "wrong_range" else start
        total = len(CONTENT) + 1 if mode == "wrong_size" else len(CONTENT)
        self.send_header("Content-Range", f"bytes {actual_start}-{end}/{total}")
        self.send_header("ETag", '"other"' if mode == "wrong_etag" else ETAG)
        if mode in {"close", "truncated", "stall_close"}:
            self.send_header("Connection", "close")
            self.close_connection = True
        self.end_headers()
        if mode in {"stall", "stall_close"}:
            self.wfile.write(body[:1])
            self.wfile.flush()
            with self.server.changed:
                self.server.holding_body += 1
                self.server.changed.notify_all()
            self.server.hold.wait(5)
            return
        self.wfile.write(body[:len(body) // 2] if mode == "truncated" else body)
        self.wfile.flush()

    def log_message(self, *_args):
        pass


@pytest.fixture
def range_server():
    # Register cleanup before a listener, connection or worker is created.
    instances = []
    try:
        def create(**options):
            server = RangeServer(**options)
            thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
            instances.append((server, thread))
            thread.start()
            return server
        yield create
    finally:
        for server, thread in instances:
            server.hold.set()
            server.shutdown()
            with server.changed:
                transports = list(server.live)
            for transport in transports:
                with contextlib.suppress(OSError):
                    transport.shutdown(socket.SHUT_RDWR)
                transport.close()
            server.server_close()
            thread.join(timeout=3)
            assert not thread.is_alive()
            server.until(lambda owner=server: not owner.live)


@pytest.fixture
def engines(tmp_path, monkeypatch):
    """Optional reverse check copies both old owners under the runner's temporary root."""
    revision = os.environ.get("MDA_TEST_RANGE_REVISION")
    if not revision:
        return fragmented, pinned_http
    modules = []
    for filename in ("pinned_http", "fragmented"):
        source = subprocess.run(
            ["git", "show", f"{revision}:src/mediadl/watch/{filename}.py"],
            cwd=Path(__file__).resolve().parents[2], check=True, capture_output=True,
        ).stdout
        path = tmp_path / f"baseline_{filename}.py"
        path.write_bytes(source)
        name = f"mediadl.watch.range_baseline_{filename}"
        spec = importlib.util.spec_from_file_location(name, path)
        assert spec is not None and spec.loader is not None
        module = importlib.util.module_from_spec(spec)
        monkeypatch.setitem(sys.modules, name, module)
        spec.loader.exec_module(module)
        modules.append(module)
    old_http, old_fragmented = modules
    old_fragmented.pinned_http = old_http
    return old_fragmented, old_http


def _download(server, tmp_path, engines=(fragmented, pinned_http)):
    engine, http = engines
    remote = http.RemoteFile(len(CONTENT), ETAG, "video/mp4")
    store = engine.ChunkStore(tmp_path / "fragments", server.url, remote, chunk_size=CHUNK)
    complete = threading.Event()
    scheduler = engine.ChunkScheduler(
        store, server.fingerprint, lambda: False,
        lambda state: complete.set() if state.complete else None, None,
    )
    started, cpu_started = time.perf_counter(), time.process_time()
    try:
        scheduler.start()
        assert complete.wait(8), "scheduler did not complete the real ranged download"
        scheduler.wait_complete()
        assert store.data.read_bytes() == CONTENT
    finally:
        scheduler.stop()
        for worker in scheduler._workers:
            worker.join(timeout=3)
            assert not worker.is_alive()
    return time.perf_counter() - started, time.process_time() - cpu_started


@pytest.mark.parametrize("setup_delay", [0.0, 0.04], ids=["local", "setup-rtt-40ms"])
@pytest.mark.parametrize("encrypted", [False, True], ids=["tcp", "tls"])
def test_scheduler_reuses_at_most_two_connections_for_sixteen_ranges(
    range_server, tmp_path, capsys, setup_delay, encrypted, certificate, engines,
):
    server = range_server(setup_delay=setup_delay, tls=certificate if encrypted else None)
    elapsed, cpu = _download(server, tmp_path, engines)
    server.until(lambda: not server.live)
    assert len(server.requests) == 16
    assert {wanted for _port, wanted, _etag, _encoding in server.requests} == {
        f"bytes={index * CHUNK}-{(index + 1) * CHUNK - 1}" for index in range(16)
    }
    assert all(etag == ETAG and encoding == "identity" for _port, _wanted, etag, encoding in server.requests)
    with capsys.disabled():
        print("RANGE_REUSE_COST " + json.dumps({
            "setup_delay_ms": setup_delay * 1000, "ranges": len(server.requests),
            "transport": "tls" if encrypted else "tcp",
            "revision": os.environ.get("MDA_TEST_RANGE_REVISION", "working"),
            "connections": server.connections, "bytes": len(CONTENT),
            "wall_seconds": elapsed, "process_cpu_seconds": cpu,
        }, sort_keys=True))
    assert server.connections <= 2, f"16 ranges opened {server.connections} TCP connections instead of <=2"
    assert len({port for port, _wanted, _etag, _encoding in server.requests}) <= 2


def test_direct_read_range_without_session_remains_one_shot(range_server):
    server = range_server()
    for start in (0, 32):
        assert pinned_http.read_range(
            server.url, "", start, start + 31,
            expected_size=len(CONTENT), expected_etag=ETAG,
        ) == CONTENT[start:start + 32]
    server.until(lambda: not server.live)
    assert server.connections == 2


@pytest.fixture
def sessions():
    owned = []
    try:
        def create():
            session = pinned_http.RangeSession()
            owned.append(session)
            return session
        yield create
    finally:
        for session in owned:
            session.close()


def _read(server, session, start=0, **kwargs):
    return pinned_http.read_range(
        kwargs.pop("url", server.url), kwargs.pop("fingerprint", server.fingerprint),
        start, start + 31,
        expected_size=kwargs.pop("expected_size", len(CONTENT)),
        expected_etag=kwargs.pop("expected_etag", ETAG), session=session, **kwargs,
    )


@pytest.mark.parametrize("mode,code", [
    ("wrong_range", ErrorCode.NETWORK_ERROR),
    ("wrong_size", ErrorCode.ROOM_CLIP_GONE),
    ("wrong_etag", ErrorCode.ROOM_CLIP_GONE),
    ("truncated", ErrorCode.NETWORK_ERROR),
])
def test_invalid_or_incomplete_response_discards_session_without_hidden_retry(
    range_server, sessions, mode, code,
):
    server, session = range_server(), sessions()
    assert _read(server, session) == CONTENT[:32]
    server.mode = mode
    with pytest.raises(DownloadError) as failure:
        _read(server, session, 32)
    assert failure.value.code is code
    assert len(server.requests) == 2, "the range layer must not silently retry a failed response"
    server.mode = "normal"
    assert _read(server, session, 64) == CONTENT[64:96]
    assert server.connections == 2
    ports = [request[0] for request in server.requests]
    assert ports[0] == ports[1] and ports[2] != ports[1]


def test_reset_sleep_gap_and_source_identity_reconnect(range_server, sessions, monkeypatch):
    server, session = range_server(), sessions()
    clock = [time.monotonic()]
    monkeypatch.setattr(pinned_http, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    assert _read(server, session) == CONTENT[:32]
    assert _read(server, session, 32) == CONTENT[32:64]
    assert server.connections == 1
    clock[0] += 31
    assert _read(server, session, 64) == CONTENT[64:96]
    assert server.connections == 2, "a sleep-length gap must discard the old transport"
    session.reset()
    assert _read(server, session, 96) == CONTENT[96:128]
    assert server.connections == 3
    assert _read(server, session, 128, url=server.url + "?token=another-source") == CONTENT[128:160]
    assert server.connections == 4, "access context must not reuse another URL's transport"
    other = range_server()
    assert _read(other, session) == CONTENT[:32]
    assert other.connections == 1
    session.close()
    with pytest.raises(pinned_http.Stopped):
        _read(other, session, 32)
    assert len(other.requests) == 1, "closed owners must not reconnect"


def test_pin_change_cannot_borrow_the_previous_verified_transport(range_server, sessions, certificate):
    server, session = range_server(tls=certificate), sessions()
    assert _read(server, session) == CONTENT[:32]
    with pytest.raises(DownloadError) as failure:
        _read(server, session, 32, fingerprint="sha256:" + "ab" * 32)
    assert failure.value.code is ErrorCode.SERVER_CERTIFICATE
    assert len(server.requests) == 1, "the wrong pin must be refused before HTTP GET"
    assert _read(server, session, 64) == CONTENT[64:96]
    assert server.connections == 3


@pytest.fixture
def second_certificate(tmp_path_factory):
    # The existing TLS tests own certificate generation; do not duplicate it.
    return certificate.__wrapped__(tmp_path_factory)


def test_connection_close_requires_the_new_tls_socket_to_pass_pin(
    range_server, sessions, certificate, second_certificate,
):
    server, session = range_server(tls=certificate, mode="close"), sessions()
    assert _read(server, session) == CONTENT[:32]
    server.until(lambda: not server.live)
    new_cert, new_key, _new_pin = second_certificate
    server.context.load_cert_chain(new_cert, new_key)
    with pytest.raises(DownloadError) as failure:
        _read(server, session, 32)
    assert failure.value.code is ErrorCode.SERVER_CERTIFICATE
    assert server.connections == 2, "a fresh TLS handshake was required"
    assert len(server.requests) == 1, "CERT_NONE auto reconnect must never send an unverified GET"


def test_socket_lost_between_session_check_and_request_cannot_auto_reconnect(
    range_server, sessions, certificate, second_certificate, monkeypatch,
):
    server, session = range_server(tls=certificate), sessions()
    assert _read(server, session) == CONTENT[:32]
    new_cert, new_key, _new_pin = second_certificate
    server.context.load_cert_chain(new_cert, new_key)
    original = pinned_http.http.client.HTTPSConnection.request
    triggered = []

    def lose_socket(connection, *args, **kwargs):
        if not triggered:
            triggered.append(True)
            connection.close()  # actual http.client sock=None auto-open trigger
        return original(connection, *args, **kwargs)

    monkeypatch.setattr(pinned_http.http.client.HTTPSConnection, "request", lose_socket)
    with pytest.raises(DownloadError) as lost:
        _read(server, session, 32)
    assert lost.value.code is ErrorCode.NETWORK_ERROR
    assert triggered and server.connections == 1 and len(server.requests) == 1
    # The caller's next explicit attempt reconnects through the pin owner.
    with pytest.raises(DownloadError) as replaced:
        _read(server, session, 64)
    assert replaced.value.code is ErrorCode.SERVER_CERTIFICATE
    assert server.connections == 2 and len(server.requests) == 1


@pytest.mark.parametrize("mode", ["stall_headers", "stall", "stall_close"])
@pytest.mark.parametrize("encrypted", [False, True], ids=["tcp", "tls"])
def test_stop_and_source_change_abort_blocked_workers_without_false_eof(
    range_server, tmp_path, mode, encrypted, certificate,
):
    server = range_server(mode=mode, tls=certificate if encrypted else None)
    remote = pinned_http.RemoteFile(len(CONTENT), ETAG, "video/mp4")
    store = fragmented.ChunkStore(tmp_path / "old", server.url, remote, chunk_size=CHUNK)
    scheduler = fragmented.ChunkScheduler(store, server.fingerprint, lambda: False, None, None)
    outcome, sink = [], io.BytesIO()

    def reader():
        try:
            store.read(0, 32, sink)
            outcome.append("eof")
        except fragmented._StoppedError:
            outcome.append("stopped")

    waiting = threading.Thread(target=reader, daemon=True)
    main_thread = threading.get_ident()
    blocked = []

    def diagnose():
        frames = sys._current_frames()
        for identity in [main_thread, *(worker.ident for worker in scheduler._workers)]:
            if identity in frames:
                blocked.append("".join(traceback.format_stack(frames[identity], limit=8)))

    watchdog = threading.Timer(0.4, diagnose)
    try:
        scheduler.start()
        server.until(lambda: server.holding_headers == 2 if mode == "stall_headers" else server.holding_body == 2)
        waiting.start()
        started = time.perf_counter()
        watchdog.start()
        scheduler.stop()
        watchdog.cancel()
        watchdog.join(timeout=1)
        assert time.perf_counter() - started < 0.3, "stop waited for a silent response:\n" + "\n".join(blocked)
        waiting.join(timeout=1)
        assert not waiting.is_alive() and outcome == ["stopped"] and sink.getvalue() == b""
        for worker in scheduler._workers:
            worker.join(timeout=1)
            if worker.is_alive():
                diagnose()
            assert not worker.is_alive(), "cancel retained a range worker:\n" + "\n".join(blocked)
        assert not store.complete() and not store.completed_indices()
        assert not scheduler._attempts, "explicit cancellation must not become a retry/failure"
        # Selecting another source succeeds while the old server is still silent.
        fresh = range_server(tls=certificate if encrypted else None)
        _download(fresh, tmp_path / "new")
        fresh.until(lambda: not fresh.live)
        assert fresh.connections <= 2
    finally:
        scheduler.stop()
        watchdog.cancel()
        if watchdog.ident is not None:
            watchdog.join(timeout=1)
        server.hold.set()
        if waiting.ident is not None:
            waiting.join(timeout=3)
        for worker in scheduler._workers:
            worker.join(timeout=3)
            assert not worker.is_alive()
