"""Loopback players must survive abandoned local HTTP connections."""

from __future__ import annotations

import socket
import threading
import time
import urllib.request
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import urlsplit

import pytest

from mediadl.watch import browser_player, fragmented, pinned_http


@contextmanager
def running_player(kind: str, tmp_path: Path):
    if kind == "browser":
        player = browser_player.BrowserPlayer()
        assert player.start()
        try:
            yield player._server, player.page_url
        finally:
            player.stop()
    else:
        store = fragmented.ChunkStore(
            tmp_path / "partial",
            "https://one.test/media/a",
            pinned_http.RemoteFile(size=8, etag='"clip-v1"', content_type="video/mp4"),
            chunk_size=4,
        )
        server = fragmented._Gateway(store, "secret")
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield server, f"http://127.0.0.1:{server.server_address[1]}/secret/media"
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)
            assert not thread.is_alive()


def connect(port: int) -> socket.socket:
    sock = socket.create_connection(("127.0.0.1", port), timeout=2)
    sock.settimeout(0.7)
    return sock


def wait_for(predicate, timeout: float = 4.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return predicate()


def assert_closed(sock: socket.socket) -> None:
    """A rejected request may get an HTTP error before EOF."""
    try:
        while sock.recv(4096):
            pass
    except ConnectionError:
        pass


@pytest.mark.parametrize("kind,limit", [("browser", 32), ("gateway", 64)])
def test_abandoned_connections_are_rejected_before_handler_threads(
    kind: str, limit: int, tmp_path: Path, qapp, monkeypatch,
) -> None:
    del qapp
    handler = browser_player._BrowserHandler if kind == "browser" else fragmented._GatewayHandler
    release = threading.Event()
    active = 0
    maximum = 0
    lock = threading.Lock()
    original_handle = handler.handle

    def parked_handler(self) -> None:
        nonlocal active, maximum
        with lock:
            active += 1
            maximum = max(maximum, active)
        try:
            release.wait(timeout=5)
        finally:
            with lock:
                active -= 1

    monkeypatch.setattr(handler, "handle", parked_handler)
    sockets: list[socket.socket] = []
    try:
        with running_player(kind, tmp_path) as (server, url):
            assert server is not None
            port = server.server_address[1]
            accepted = 0
            spawned = 0
            original = server.process_request
            original_worker = server.process_request_thread

            def count_accepts(request, address) -> None:
                nonlocal accepted
                accepted += 1
                original(request, address)

            def count_workers(request, address) -> None:
                nonlocal spawned
                spawned += 1
                original_worker(request, address)

            monkeypatch.setattr(server, "process_request", count_accepts)
            monkeypatch.setattr(server, "process_request_thread", count_workers)
            for _ in range(limit + 8):
                sockets.append(connect(port))
            assert wait_for(lambda: accepted == limit + 8), (kind, accepted)
            assert spawned <= limit, (kind, spawned)
            assert maximum <= limit, (kind, maximum)
            # An overflow socket is refused now, instead of waiting in its own thread.
            assert_closed(sockets[-1])
            release.set()
            for sock in sockets:
                sock.close()
            assert wait_for(lambda: active == 0)
            monkeypatch.setattr(handler, "handle", original_handle)
            request = urllib.request.Request(url, method="HEAD") if kind == "gateway" else url
            with urllib.request.urlopen(request, timeout=2) as response:
                assert response.status == 200
    finally:
        release.set()
        for sock in sockets:
            sock.close()
        assert wait_for(lambda: active == 0)


@pytest.mark.parametrize("kind", ["browser", "gateway"])
@pytest.mark.parametrize("incomplete", [b"GET /", b"GET /bad HTTP/1.1\r\nHost: localhost\r\nX-Wait: "])
def test_idle_request_line_and_headers_release_handler(
    kind: str, incomplete: bytes, tmp_path: Path, qapp, monkeypatch,
) -> None:
    del qapp
    real_settimeout = socket.socket.settimeout
    main_thread = threading.current_thread()

    def shorten_server_idle(self, value) -> None:
        if threading.current_thread() is not main_thread and value is not None and value >= 2:
            value = 0.12
        real_settimeout(self, value)

    monkeypatch.setattr(socket.socket, "settimeout", shorten_server_idle)
    with running_player(kind, tmp_path) as (server, _):
        assert server is not None
        with connect(server.server_address[1]) as sock:
            sock.sendall(incomplete)
            assert_closed(sock)


def test_incomplete_browser_report_body_releases_handler(
    tmp_path: Path, qapp, monkeypatch,
) -> None:
    del qapp
    real_settimeout = socket.socket.settimeout
    main_thread = threading.current_thread()

    def shorten_server_idle(self, value) -> None:
        if threading.current_thread() is not main_thread and value is not None and value >= 2:
            value = 0.12
        real_settimeout(self, value)

    monkeypatch.setattr(socket.socket, "settimeout", shorten_server_idle)
    with running_player("browser", tmp_path) as (server, url):
        assert server is not None
        report_path = urlsplit(url.replace("/room/", "/report/").rstrip("/")).path
        with connect(server.server_address[1]) as sock:
            sock.sendall(
                f"POST {report_path} HTTP/1.1\r\n"
                "Host: localhost\r\nContent-Length: 100\r\n\r\n{".encode()
            )
            assert_closed(sock)


def test_waiting_gateway_response_has_no_request_read_deadline(
    tmp_path: Path, qapp, monkeypatch,
) -> None:
    del qapp
    real_settimeout = socket.socket.settimeout
    main_thread = threading.current_thread()

    def shorten_server_idle(self, value) -> None:
        if threading.current_thread() is not main_thread and value is not None and value >= 2:
            value = 0.12
        real_settimeout(self, value)

    monkeypatch.setattr(socket.socket, "settimeout", shorten_server_idle)
    observed: list[float | None] = []
    original_headers = fragmented._GatewayHandler._headers

    def delayed_headers(self, *args, **kwargs) -> None:
        original_headers(self, *args, **kwargs)
        observed.append(self.connection.gettimeout())
        time.sleep(0.3)

    monkeypatch.setattr(fragmented._GatewayHandler, "_headers", delayed_headers)
    with running_player("gateway", tmp_path) as (server, url):
        assert server is not None

        def write_media(start, length, output, *, stopped=None, waiting=None) -> None:
            assert (start, length) == (0, 8)
            output.write(b"abcdefgh")

        server.store.read = write_media
        response = urllib.request.urlopen(url, timeout=2)
        assert response.status == 200
        assert response.read() == b"abcdefgh"
        assert observed == [None]
