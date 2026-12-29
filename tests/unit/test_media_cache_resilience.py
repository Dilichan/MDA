"""Independent media-module scenarios with real TCP, TLS, Qt and cache files."""

from __future__ import annotations

import importlib
import importlib.util
import inspect
import json
import socket
import ssl
import subprocess
import sys
import threading
import time
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace

import psutil
import pytest
from PySide6.QtCore import QCoreApplication, QEvent
from PySide6.QtNetwork import QNetworkReply

from mediadl.queue import deduplication
from mediadl.queue import task as queue_task
from mediadl.utils import url_parser
from mediadl.watch import (
    fragmented,
    local_copy,
    loopback_http,
    personal_video,
    pinned_http,
    protocol,
    server_load,
)
from tests.unit.test_pinned_http import certificate as tls_certificate  # noqa: F401

_BASELINE_MODULES = {}


@pytest.fixture(autouse=True)
def immutable_media_sources(request, tmp_path_factory, monkeypatch):
    revision = request.config.getoption("--media-baseline-revision")
    if not revision:
        return
    root = Path(__file__).resolve().parents[2]
    sources = [
        ("utils/url_parser.py", "url_parser"), ("watch/loopback_http.py", "loopback_http"),
        ("watch/pinned_http.py", "pinned_http"), ("watch/fragmented.py", "fragmented"),
        ("watch/local_copy.py", "local_copy"), ("watch/server_load.py", "server_load"),
        ("watch/personal_video.py", "personal_video"),
        ("queue/task.py", "queue_task"), ("queue/deduplication.py", "deduplication"),
    ]
    directory = tmp_path_factory.mktemp("media-baseline") if revision not in _BASELINE_MODULES else None
    modules = _BASELINE_MODULES.setdefault(revision, {})
    for relative, variable in sources:
        name = "mediadl." + relative.removesuffix(".py").replace("/", ".")
        alias = name.rsplit(".", 1)[0] + ".media_baseline_" + variable
        module = modules.get(variable)
        if module is None:
            source = subprocess.run(
                ["git", "-c", f"safe.directory={root}", "show", f"{revision}:src/mediadl/{relative}"],
                cwd=root, check=True, capture_output=True,
            ).stdout
            file = directory / relative
            file.parent.mkdir(parents=True, exist_ok=True)
            file.write_bytes(source)
            spec = importlib.util.spec_from_file_location(alias, file)
            assert spec and spec.loader
            module = importlib.util.module_from_spec(spec)
            monkeypatch.setitem(sys.modules, alias, module)
            spec.loader.exec_module(module)
            modules[variable] = module
        monkeypatch.setitem(sys.modules, alias, module)
        monkeypatch.setitem(sys.modules, name, module)
        package, attribute = name.rsplit(".", 1)
        monkeypatch.setattr(importlib.import_module(package), attribute, module)
        monkeypatch.setitem(globals(), variable, module)


def start_thread(target):
    errors, answers = [], []

    def run():
        try:
            answers.append(target())
        except BaseException as error:
            errors.append(error)

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    return thread, answers, errors


def wait_for(predicate, timeout=2):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return bool(predicate())


def headers_of(sock):
    header = bytearray()
    while not header.endswith(b"\r\n\r\n"):
        chunk = sock.recv(1)
        assert chunk, "HTTP connection ended before its complete headers"
        header.extend(chunk)
    return int(bytes(header).split(b" ", 2)[1])


@contextmanager
def gateway_at(tmp_path, size=256, chunk_size=4):
    store = fragmented.ChunkStore(
        tmp_path / "partial", "https://media.example.invalid/clip",
        pinned_http.RemoteFile(size=size, etag='"revision-1"', content_type="video/mp4"),
        chunk_size=chunk_size,
    )
    server = fragmented._Gateway(store, "runner-token")
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    sockets = []

    def open_range(start=0, end=3):
        sock = socket.create_connection(("127.0.0.1", server.server_address[1]), timeout=2)
        sockets.append(sock)
        sock.sendall((
            "GET /runner-token/media HTTP/1.1\r\nHost: localhost\r\n"
            f"Range: bytes={start}-{end}\r\nConnection: close\r\n\r\n"
        ).encode("ascii"))
        return sock

    try:
        yield store, server, open_range
    finally:
        store.stop()
        for sock in sockets:
            sock.close()
        server.shutdown()
        server.server_close()
        thread.join(3)
        assert not thread.is_alive()


def test_repeated_fin_closed_range_requests_do_not_starve_replacements(tmp_path):
    """Read every header before close: there is no unread payload causing RST."""
    with gateway_at(tmp_path, size=1024) as (store, _server, open_range):
        for cycle in range(3):
            statuses = []
            for index in range(40):
                start = (cycle * 40 + index) * 4
                sock = open_range(start, start + 3)
                statuses.append(headers_of(sock))
                sock.close()
            start = (200 + cycle) * 4
            replacement = open_range(start, start + 3)
            status = headers_of(replacement)
            assert status == 206, (
                "new media request was refused after abandoned seeks", cycle, statuses, status,
            )
            store.write(200 + cycle, b"LIVE")
            assert replacement.recv(4) == b"LIVE"
            replacement.close()


@pytest.mark.parametrize("half_close", [False, True])
def test_live_paused_reader_and_write_half_close_receive_the_full_missing_chunk(
    half_close, tmp_path, monkeypatch,
):
    monkeypatch.setattr(loopback_http, "IDLE_TIMEOUT_SEC", 0.1)
    with gateway_at(tmp_path) as (store, _server, open_range):
        reader = open_range()
        assert headers_of(reader) == 206
        if half_close:
            reader.shutdown(socket.SHUT_WR)
        reader.settimeout(0.3)
        with pytest.raises(TimeoutError):
            reader.recv(1)
        store.write(0, b"ABCD")
        reader.settimeout(2)
        assert reader.recv(4) == b"ABCD", "FIN or a real pause must not become a false EOF"


def test_server_close_releases_stalled_writer_file_socket_and_handler(tmp_path):
    source = tmp_path / "large.media"
    with source.open("wb") as file:
        file.truncate(64 * 1024 * 1024)
    entered, exited = threading.Event(), threading.Event()

    class Handler(loopback_http.IdleLimitedHandler):
        def log_message(self, *_args):
            pass

        def do_GET(self):
            try:
                self.connection.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 4096)
                self.send_response(200)
                self.send_header("Content-Length", str(source.stat().st_size))
                self.end_headers()
                with source.open("rb") as incoming:
                    entered.set()
                    while chunk := incoming.read(64 * 1024):
                        self.wfile.write(chunk)
            except (ConnectionError, OSError):
                pass
            finally:
                exited.set()

    server = loopback_http.BoundedHTTPServer(("127.0.0.1", 0), Handler)
    service_thread = threading.Thread(target=server.serve_forever, daemon=True)
    service_thread.start()
    client = socket.socket()
    client.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4096)
    client.settimeout(2)
    client.connect(server.server_address)
    client.sendall(b"GET / HTTP/1.1\r\nHost: localhost\r\n\r\n")
    closer = None
    try:
        assert headers_of(client) == 200 and entered.wait(1)
        assert not exited.wait(0.2), "writer was not actually stalled"

        def close_server():
            server.shutdown()
            server.server_close()

        closer, _answers, errors = start_thread(close_server)
        assert exited.wait(2), "server close left an accepted writer, file and handler alive"
        closer.join(2)
        assert not closer.is_alive() and not errors
        assert all(Path(item.path) != source for item in psutil.Process().open_files())
        assert not [item for item in psutil.Process().net_connections(kind="tcp")
                    if item.fd != -1 and item.laddr and item.laddr.port == server.server_address[1]]
    finally:
        client.close()
        if closer is None:
            server.shutdown()
            server.server_close()
        else:
            closer.join(3)
        service_thread.join(3)
        assert exited.wait(2)


@pytest.mark.parametrize("first,second", [
    ("http://media.example/clip", "https://media.example/clip"),
    ("https://media.example:8001/clip", "https://media.example:8002/clip"),
    ("https://media.example/clip", "https://www.media.example/clip"),
    ("https://media.example/clip", "https://m.media.example/clip"),
    ("https://media.example/clip", "https://media.example/clip/"),
    ("https://media.example/clip?q=first&q=second", "https://media.example/clip?q=second&q=first"),
    ("https://media.example/clip", "https://media.example/clip?q="),
    ("https://alice@media.example/clip", "https://bob@media.example/clip"),
])
def test_distinct_origins_have_distinct_ready_and_partial_cache_identity(first, second, tmp_path):
    assert url_parser.normalize_url(first) != url_parser.normalize_url(second)
    assert local_copy.copy_key(first) != local_copy.copy_key(second)
    assert local_copy.partial_dir(first) != local_copy.partial_dir(second)
    folder = local_copy.new_copy_dir()
    folder.mkdir(parents=True)
    media = folder / "ready.mp4"
    media.write_bytes(b"only the first origin's media")
    local_copy.remember_copy(folder, media, first, "First")
    assert local_copy.find_copy(first) is not None
    assert local_copy.find_copy(second) is None


def test_restored_queue_rebuilds_legacy_ambiguous_origin_keys_without_losing_tasks(settings):
    urls = ["http://media.example:8001/clip", "https://media.example:8002/clip"]
    restored = [queue_task.task_from_state({
        "task_id": f"pending-{index}", "url": url,
        "normalized_url": "https://media.example/clip", "status": "queued",
    }, settings) for index, url in enumerate(urls)]
    assert all(task is not None for task in restored)
    assert len({task.normalized_url for task in restored}) == 2
    index = deduplication.Deduplicator()
    for task in restored:
        index.register(task)
    for url, task in zip(urls, restored, strict=True):
        found = index.find_duplicate(url, task.options)
        assert found is not None and found.task_id == task.id
    index.unregister(restored[0].id)
    assert index.find_duplicate(urls[0], restored[0].options) is None
    assert index.find_duplicate(urls[1], restored[1].options).task_id == restored[1].id


def test_known_youtube_aliases_still_share_one_media_identity():
    urls = [
        "https://youtu.be/abcd1234", "https://www.youtube.com/watch?v=abcd1234",
        "https://m.youtube.com/shorts/abcd1234", "https://youtube.com/watch?v=abcd1234&t=32",
    ]
    assert len({local_copy.copy_key(url) for url in urls}) == 1


def test_releasing_one_of_two_local_copy_owners_does_not_enable_eviction(settings, qapp):
    folder = local_copy.new_copy_dir()
    folder.mkdir(parents=True)
    media = folder / "ready.mp4"
    media.write_bytes(b"shared ready media")
    url = "https://media.example/clip"
    local_copy.remember_copy(folder, media, url, "Shared")
    found = local_copy.find_copy(url)
    assert found is not None
    first, second = local_copy.LocalCopy(settings), local_copy.LocalCopy(settings)
    try:
        first._adopt(found)
        second._adopt(found)
        first.release()
        first.release()  # an idempotent second release must not consume another owner's lease
        local_copy.trim_cache(keep=0, budget=0)
        assert media.read_bytes() == b"shared ready media"
        assert second.path == str(media)
        second._deliver_found()
        assert second.playable
        second.release()
        local_copy.trim_cache(keep=0, budget=0)
        assert not folder.exists()
    finally:
        first.shutdown()
        second.shutdown()


@pytest.fixture
def media_server(request):
    cert, key, fingerprint = request.getfixturevalue("tls_certificate")
    state = SimpleNamespace(
        mode="valid", release=threading.Event(), begun=threading.Event(),
        probe_begun=threading.Event(), health_begun=threading.Event(),
        requests=[], sent=0, body_received=0, peers_by_token={}, keep_alive=False, peers=[],
    )

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *_args):
            pass

        def do_GET(self):
            self.respond()

        def do_POST(self):
            self.respond()

        def do_PATCH(self):
            self.respond()

        def respond(self):
            state.requests.append((self.command, self.path))
            state.peers.append(self.client_address)
            state.begun.set()
            length = int(self.headers.get("Content-Length", "0"))
            if length:
                while length and not state.release.is_set():
                    if state.mode == "slow_upload":
                        state.release.wait(0.02)
                        continue
                    chunk = self.rfile.read(min(64 * 1024, length))
                    if not chunk:
                        break
                    length -= len(chunk)
                    state.body_received += len(chunk)
            probe = self.path.startswith("/media/")
            if probe:
                state.probe_begun.set()
            if self.path.startswith("/healthz"):
                state.health_begun.set()
            try:
                if state.mode == "headers":
                    state.release.wait(5)
                self.send_response(206 if probe else 200)
                if probe:
                    self.send_header("Content-Range", "bytes 0-0/8")
                    self.send_header("ETag", '"clip-v1"')
                self.send_header("Content-Type", "application/json")
                if state.mode in {"chunked", "drip", "probe_blocked", "probe_drip"}:
                    self.send_header("Transfer-Encoding", "chunked")
                    self.end_headers()
                    if state.mode == "probe_blocked":
                        state.release.wait(5)
                    else:
                        block = b"x" * 8192 if state.mode == "chunked" else b" "
                        while not state.release.wait(0.01):
                            self.wfile.write(f"{len(block):x}\r\n".encode() + block + b"\r\n")
                            self.wfile.flush()
                            state.sent += len(block)
                    self.wfile.write(b"0\r\n\r\n")
                elif state.mode == "oversized":
                    self.send_header("Content-Length", str(16 * 1024 * 1024))
                    self.end_headers()
                    self.wfile.flush()
                    state.release.wait(5)
                else:
                    body = b"X" if probe else json.dumps({
                        "version": protocol.PROTOCOL_VERSION,
                        "peers": state.peers_by_token.get(self.headers.get("Authorization"), 1),
                        "rooms": 1,
                        "available_bytes": 1000, "max_file_bytes": 1000,
                        "max_bytes": 1000, "ceiling": 1000, "waits": protocol.ITEM_NO_SPACE,
                        "size": 16, "offset": 0,
                        "url": "https://media.example/accepted", "title": "Accepted",
                    }).encode()
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                self.wfile.flush()
            except (ConnectionError, OSError):
                pass
            self.close_connection = not state.keep_alive

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.daemon_threads = True
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(cert, key)
    server.socket = context.wrap_socket(server.socket, server_side=True)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    # Keep accelerated reply deadlines independent of Windows localhost's
    # IPv6-first fallback to this IPv4-only listener. TLS still uses its pin.
    state.url = f"https://127.0.0.1:{server.server_address[1]}"
    state.websocket = state.url.replace("https://", "wss://") + "/ws"
    state.pin = fingerprint
    try:
        yield state
    finally:
        state.release.set()
        server.shutdown()
        server.server_close()
        thread.join(3)


def publisher_step(step, state, tmp_path, *, size=16):
    publisher = personal_video.PersonalVideoPublisher(None, None)
    publisher.trust(state.pin)
    source = tmp_path / "personal.mp4"
    with source.open("wb") as file:
        file.truncate(size)
    publisher._prepared = source
    publisher._temporary = False
    publisher._upload_size = size
    publisher._upload_url = state.url + "/upload?item=runner-item"
    publisher._upload_item = "runner-item"
    publisher._upload_digest = "a" * 64
    publisher._token = "runner-token"
    failures, ready, limits = [], [], []
    publisher.failed.connect(failures.append)
    publisher.sent.connect(lambda *args: ready.append(args))
    publisher.limits.connect(lambda *args: limits.append(args))

    def start():
        if step == "limits":
            publisher.ask_limits(state.websocket, "runner-token", "runner-item")
        elif step == "session":
            publisher._start_upload_session()
        elif step == "offset":
            publisher._read_upload_offset()
        else:
            publisher._send_piece(0)

    return publisher, start, failures, ready, limits


def dispose_publisher(publisher, qtbot):
    publisher.cancel()
    publisher._manager.clearConnectionCache()
    publisher.deleteLater()
    qtbot.wait(20)
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)


@pytest.mark.parametrize("step", ["limits", "session", "offset", "piece"])
@pytest.mark.parametrize("mode", ["oversized", "chunked", "drip", "headers"])
def test_all_upload_ack_paths_abort_oversize_or_unending_responses_before_finished(
    step, mode, media_server, tmp_path, monkeypatch, qtbot,
):
    media_server.mode = mode
    monkeypatch.setattr(personal_video, "HTTP_REPLY_TIMEOUT_MS", 200, raising=False)
    publisher, start, failures, ready, limits = publisher_step(step, media_server, tmp_path)
    retries, verifying, errors, finished = [], [], [], []
    publisher.retryable.connect(lambda: retries.append(True))
    publisher.verifying.connect(lambda: verifying.append(True))
    try:
        start()
        first = publisher._reply
        assert first is not None
        body = publisher._reply_bodies[id(first)]
        assert first.readBufferSize() == personal_video.MAX_HTTP_REPLY_BYTES + 1
        first.errorOccurred.connect(errors.append)
        first.finished.connect(lambda: finished.append(True))
        qtbot.waitUntil(lambda: media_server.begun.is_set() or bool(failures), timeout=3000)
        assert media_server.begun.is_set(), failures
        # The physical HTTP owner is bounded even when a lost final receipt
        # is recovered through status instead of declaring the file failed.
        qtbot.waitUntil(lambda: bool(errors) and bool(finished), timeout=1200)
        assert errors == [QNetworkReply.NetworkError.OperationCanceledError]
        assert finished == [True]
        assert id(first) not in publisher._reply_bodies
        assert len(body.data) <= personal_video.MAX_HTTP_REPLY_BYTES + 1
        assert not ready and not limits
        if mode in {"oversized", "chunked"}:
            assert len(failures) == 1 and not retries
            assert publisher._reply is None
        elif step != "piece":
            assert retries == [True] and not failures
            assert publisher._reply is None
        else:
            assert verifying == [True] and not failures and not retries
            assert publisher._verification_pending
            assert publisher._prepared is not None and publisher._prepared.is_file()
            qtbot.waitUntil(lambda: any(method == "GET" for method, _path in media_server.requests),
                            timeout=1200)
            assert [method for method, _path in media_server.requests].count("PATCH") == 1
            assert all(method in {"PATCH", "GET"} for method, _path in media_server.requests)
            assert len(publisher._reply_bodies) <= 1
            assert not ready and not failures and not retries
        if mode == "chunked":
            assert media_server.sent < 1024 * 1024, "Qt retained an excessive upload JSON response"
    finally:
        dispose_publisher(publisher, qtbot)


@pytest.mark.parametrize("step", ["limits", "session", "offset", "piece"])
@pytest.mark.parametrize("correct_pin", [True, False])
def test_upload_ack_bounds_preserve_certificate_pin_and_valid_responses(
    step, correct_pin, media_server, tmp_path, qtbot,
):
    publisher, start, failures, ready, limits = publisher_step(step, media_server, tmp_path)
    if not correct_pin:
        publisher.trust("sha256:" + "0" * 64)
    try:
        start()
        qtbot.waitUntil(lambda: bool(failures or ready or limits), timeout=2500)
        if correct_pin:
            assert not failures
            assert bool(limits) if step == "limits" else bool(ready)
        else:
            assert len(failures) == 1 and not ready and not limits
            assert not media_server.requests, "wrong TLS pin must be rejected before HTTP credentials/body"
    finally:
        dispose_publisher(publisher, qtbot)


def test_patch_response_deadline_does_not_include_an_unfinished_upload_body(
    media_server, tmp_path, monkeypatch, qtbot,
):
    media_server.mode = "slow_upload"
    monkeypatch.setattr(personal_video, "HTTP_REPLY_TIMEOUT_MS", 120, raising=False)
    publisher, start, failures, ready, _limits = publisher_step(
        "piece", media_server, tmp_path, size=32 * 1024 * 1024,
    )
    try:
        start()
        qtbot.waitUntil(lambda: media_server.begun.is_set() or bool(failures), timeout=3000)
        assert media_server.begun.is_set(), failures
        qtbot.wait(450)
        assert not failures and not ready
        assert publisher.busy and publisher._reply is not None
        assert publisher._upload_piece_sent < publisher._upload_piece, "body was not actually held"
    finally:
        dispose_publisher(publisher, qtbot)


def test_changed_trust_does_not_reuse_a_tls_connection_authenticated_by_the_previous_pin(
    media_server, tmp_path, qtbot,
):
    media_server.keep_alive = True
    publisher, start, failures, _ready, limits = publisher_step("limits", media_server, tmp_path)
    try:
        start()
        qtbot.waitUntil(lambda: bool(limits or failures), timeout=3000)
        assert len(limits) == 1 and not failures
        qtbot.wait(20)
        publisher.trust("sha256:" + "0" * 64)
        start()
        qtbot.waitUntil(lambda: bool(failures) or len(limits) > 1, timeout=3000)
        assert len(failures) == 1 and len(limits) == 1, (
            "changed pin accepted a connection authenticated before trust changed",
            len(failures), len(limits), len(set(media_server.peers)),
        )
        assert len(media_server.requests) == 1, "new credentials reached the old trusted TLS connection"
    finally:
        dispose_publisher(publisher, qtbot)


@pytest.mark.parametrize("callback", ["ssl_errors", "encrypted"])
def test_stale_native_tls_callback_cannot_reject_the_current_valid_reply(
    callback, media_server, tmp_path, qtbot,
):
    publisher, start, failures, _ready, limits = publisher_step("limits", media_server, tmp_path)
    try:
        start()
        old_reply = publisher._reply
        assert old_reply is not None
        publisher.pause_network()  # cancel only old HTTP, keeping the publisher usable
        publisher.trust(media_server.pin)
        start()
        current_reply = publisher._reply
        assert current_reply is not None and current_reply is not old_reply
        if callback == "ssl_errors":
            publisher._on_ssl_errors(old_reply, [])
        else:
            publisher._on_encrypted(old_reply)
        assert not publisher._certificate_rejected, "an obsolete TLS signal poisoned current trust"
        qtbot.waitUntil(lambda: bool(limits or failures), timeout=3000)
        assert len(limits) == 1 and not failures
    finally:
        dispose_publisher(publisher, qtbot)


def test_health_total_deadline_bounds_a_continuously_dripping_tls_reply(media_server):
    media_server.mode = "drip"
    worker, _answers, errors = start_thread(lambda: pinned_http.read_json(
        media_server.url + "/healthz", media_server.pin, timeout=0.2,
    ))
    try:
        assert media_server.health_begun.wait(2)
        worker.join(1.2)
        assert not worker.is_alive(), "per-read socket timeout did not bound a dripping health reply"
        assert errors, "an incomplete health body was incorrectly accepted"
    finally:
        media_server.release.set()
        worker.join(3)
        assert not worker.is_alive()


def test_probe_reads_only_the_requested_byte_and_detects_unending_extra_body(
    media_server, monkeypatch,
):
    media_server.mode = "probe_drip"
    signature = inspect.signature(pinned_http.probe_file)
    original_connect = pinned_http._connect

    def short_connect(url, pin, **kwargs):
        kwargs["timeout"] = 0.2
        return original_connect(url, pin, **kwargs)

    monkeypatch.setattr(pinned_http, "_connect", short_connect)
    options = {"timeout": 0.2} if "timeout" in signature.parameters else {}
    worker, _answers, errors = start_thread(lambda: pinned_http.probe_file(
        media_server.url + "/media/probe", media_server.pin, **options,
    ))
    try:
        assert media_server.probe_begun.wait(2)
        worker.join(1.2)
        assert not worker.is_alive(), "Range 0-0 probe read until CHUNK_BYTES/EOF instead of a bounded byte"
        assert errors
        assert media_server.sent < 32
    finally:
        media_server.release.set()
        worker.join(3)
        assert not worker.is_alive()


@pytest.mark.parametrize("phase", ["headers", "probe_blocked"])
def test_source_change_cancels_initial_probe_and_discovery_in_one_environment(
    phase, media_server, tmp_path, settings, qtbot,
):
    media_server.mode = phase
    copy = local_copy.LocalCopy(settings)
    discovery = server_load.ServerLoad()
    updated, failures = [], []
    discovery.updated.connect(lambda *args: updated.append(args))
    copy.failed.connect(failures.append)
    folder = local_copy.new_copy_dir()
    folder.mkdir(parents=True)
    ready_file = folder / "replacement.mp4"
    ready_file.write_bytes(b"already ready new source")
    next_url = "https://new.media.example/ready"
    local_copy.remember_copy(folder, ready_file, next_url, "Replacement")
    try:
        copy.fetch(media_server.url + "/media/initial", media_server.pin)
        discovery.check("removed-server", media_server.websocket, media_server.pin)
        qtbot.waitUntil(lambda: media_server.probe_begun.is_set()
                        and media_server.health_begun.is_set(), timeout=2500)
        assert copy._stream is None, "probe must still be inside FragmentedMedia construction"
        copy.fetch(next_url, "")
        cancel = getattr(discovery, "cancel", None)
        if cancel is not None:
            cancel("removed-server")
        shutdown = getattr(discovery, "shutdown", None)
        if shutdown is not None:
            shutdown()
        qtbot.waitUntil(lambda: copy.active_workers == 0
                        and discovery._pool.activeThreadCount() == 0, timeout=1500)
        # active_workers covers fetch workers, not the asynchronous ready-copy
        # lookup. Wait for the accepted replacement rather than that unrelated pool.
        qtbot.waitUntil(lambda: copy.path == str(ready_file) and copy.playable, timeout=1500)
        assert copy.path == str(ready_file) and copy.playable
        assert not failures and not updated
        assert "removed-server" not in discovery._busy
        assert not discovery._pending
    finally:
        copy.cancel()
        media_server.release.set()
        assert copy._pool.waitForDone(4000)
        assert discovery._pool.waitForDone(4000)
        qtbot.wait(20)
        copy.shutdown()
        shutdown = getattr(discovery, "shutdown", None)
        if shutdown is not None:
            shutdown()
        copy.deleteLater()
        discovery.deleteLater()
        qtbot.wait(20)
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)


def test_cancelled_discovery_cannot_publish_over_a_replacement_with_the_same_id(media_server, qtbot):
    media_server.mode = "headers"
    media_server.peers_by_token = {"Bearer old-test-token": 2, "Bearer new-test-token": 7}
    discovery = server_load.ServerLoad()
    updates = []
    discovery.updated.connect(lambda *args: updates.append(args))
    try:
        discovery.check("same-id", media_server.websocket, media_server.pin, "old-test-token")
        qtbot.waitUntil(lambda: media_server.health_begun.is_set(), timeout=2500)
        cancel = getattr(discovery, "cancel", None)
        if cancel is not None:
            cancel("same-id")
        media_server.mode = "valid"
        discovery.check("same-id", media_server.websocket, media_server.pin, "new-test-token")
        qtbot.waitUntil(lambda: bool(updates), timeout=1500)
        assert updates == [("same-id", 7, 1)]
        media_server.release.set()
        qtbot.waitUntil(lambda: discovery._pool.activeThreadCount() == 0, timeout=2500)
        qtbot.wait(20)
        assert updates == [("same-id", 7, 1)]
        assert not discovery._busy and not discovery._pending
    finally:
        media_server.release.set()
        shutdown = getattr(discovery, "shutdown", None)
        if shutdown is not None:
            shutdown()
        assert discovery._pool.waitForDone(4000)
        discovery.deleteLater()
        qtbot.wait(20)
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)


