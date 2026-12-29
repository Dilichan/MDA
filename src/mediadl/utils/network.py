"""Ограниченный DNS и отменяемое чтение HTTP без блокирования интерфейса."""

from __future__ import annotations

import errno
import http.client
import ipaddress
import select
import socket
import ssl
import threading
import time
import urllib.request
from collections.abc import Callable, Iterator
from contextlib import contextmanager, suppress
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

POLL_SECONDS = 0.1
_DNS_SLOTS = threading.BoundedSemaphore(2)


class ResponseTooLargeError(ValueError):
    """Сервер объявил или прислал больше разрешённого тела ответа."""


def close_socket(transport: socket.socket) -> None:
    """Прервать также Windows recv у makefile без повторного close старого fd."""
    # makefile держит _io_refs. Обычный close ждёт выхода reader, а одного
    # shutdown недостаточно для уже блокированного Windows recv заголовков.
    # После detach поздний reader не сможет закрыть переиспользованный fd.
    with suppress(OSError):
        transport.shutdown(socket.SHUT_RDWR)
    with suppress(OSError):
        descriptor = transport.detach()
        if descriptor >= 0:
            socket.close(descriptor)


def resolve_tcp(
    host: str, port: int, *, deadline: float, stopped: Callable[[], bool],
    family: int = socket.AF_UNSPEC,
) -> list[tuple[Any, ...]]:
    """Два системных lookup, без очереди фоновых jobs после отмены.

    getaddrinfo ОС не прерывается. Его slot освобождает только фактический
    выход daemon-worker; ожидающий клиент может выйти по отмене/сроку.
    """
    if stopped() or time.monotonic() >= deadline:
        raise TimeoutError("DNS interrupted")
    try:
        ipaddress.ip_address(host)
    except ValueError:
        pass
    else:
        # Numeric parsing cannot query DNS. Keep the OS's family/scope
        # handling, without waiting for unrelated native name lookups.
        addresses = socket.getaddrinfo(
            host, port, family, socket.SOCK_STREAM, socket.IPPROTO_TCP,
            flags=socket.AI_NUMERICHOST | socket.AI_NUMERICSERV,
        )
        if stopped() or time.monotonic() >= deadline:
            raise TimeoutError("DNS interrupted")
        return addresses
    while True:
        remaining = deadline - time.monotonic()
        if stopped() or remaining <= 0:
            raise TimeoutError("DNS interrupted")
        if _DNS_SLOTS.acquire(timeout=min(POLL_SECONDS, remaining)):
            break
    if stopped() or time.monotonic() >= deadline:
        _DNS_SLOTS.release()
        raise TimeoutError("DNS interrupted")
    done = threading.Event()
    answer: list[Any] = []

    def resolve() -> None:
        try:
            answer.append(socket.getaddrinfo(
                host, port, family, socket.SOCK_STREAM, socket.IPPROTO_TCP,
            ))
        except (OSError, UnicodeError, ValueError) as error:
            answer.append(error)
        finally:
            _DNS_SLOTS.release()
            done.set()

    worker = threading.Thread(target=resolve, name="mda-dns", daemon=True)
    try:
        worker.start()
    except RuntimeError:
        _DNS_SLOTS.release()
        raise
    while not done.wait(POLL_SECONDS):
        if stopped() or time.monotonic() >= deadline:
            raise TimeoutError("DNS interrupted")
    if stopped() or time.monotonic() >= deadline:
        raise TimeoutError("DNS interrupted")
    if not answer or isinstance(answer[0], BaseException):
        raise OSError("DNS unavailable")
    return answer[0]


class HttpTransfer:
    """Один HTTP-ответ с общим сроком и закрываемым до headers сокетом."""

    def __init__(self, cancelled: Callable[[], bool]) -> None:
        self._cancelled = cancelled
        self._stop = threading.Event()
        self._lock = threading.Lock()
        self._socket: socket.socket | None = None
        self._deadline = 0.0

    def _stopped(self) -> bool:
        return self._stop.is_set() or self._cancelled() or time.monotonic() >= self._deadline

    def cancel(self) -> None:
        self._stop.set()
        with self._lock:
            connection = self._socket
            self._socket = None
        if connection is not None:
            # Не закрываем HTTPResponse из другого потока: его buffered
            # reader может держать lock. Shutdown нижнего сокета разбудит I/O.
            close_socket(connection)

    def _adopt(self, connection: socket.socket) -> None:
        with self._lock:
            if self._stopped():
                connection.close()
                raise InterruptedError("HTTP transfer interrupted")
            self._socket = connection

    def _connect(self, host: str, port: int) -> socket.socket:
        addresses = resolve_tcp(host, port, deadline=self._deadline, stopped=self._stopped)
        for family, kind, proto, _canonical, address in addresses:
            if self._stopped():
                raise InterruptedError("HTTP transfer interrupted")
            connection = socket.socket(family, kind, proto)
            self._adopt(connection)
            connection.setblocking(False)
            try:
                result = connection.connect_ex(address)
                pending = {errno.EINPROGRESS, errno.EWOULDBLOCK, errno.EALREADY, 10035}
                while result in pending and not self._stopped():
                    _, writable, errors = select.select([], [connection], [connection], POLL_SECONDS)
                    if writable or errors:
                        result = connection.getsockopt(socket.SOL_SOCKET, socket.SO_ERROR)
                if result or self._stopped():
                    raise OSError("HTTP connection unavailable")
                connection.settimeout(max(POLL_SECONDS, self._deadline - time.monotonic()))
                return connection
            except (OSError, ValueError):
                connection.close()
        raise OSError("HTTP connection unavailable")

    def _secure(self, raw: socket.socket, context: ssl.SSLContext, host: str) -> ssl.SSLSocket:
        connection = context.wrap_socket(raw, server_hostname=host, do_handshake_on_connect=False)
        self._adopt(connection)
        connection.setblocking(False)
        while not self._stopped():
            try:
                connection.do_handshake()
                connection.settimeout(max(POLL_SECONDS, self._deadline - time.monotonic()))
                return connection
            except ssl.SSLWantReadError:
                select.select([connection], [], [], POLL_SECONDS)
            except ssl.SSLWantWriteError:
                select.select([], [connection], [], POLL_SECONDS)
        raise InterruptedError("TLS handshake interrupted")

    @contextmanager
    def open_response(
        self, url: str, *, timeout: float, headers: dict[str, str] | None = None,
        method: str = "GET", data: bytes | None = None,
        ssl_context: ssl.SSLContext | None = None,
        verify_peer: Callable[[bytes], None] | None = None,
        redirects: bool = True, use_proxy: bool = True,
    ) -> Iterator[Any]:
        """Один ответ с отменой DNS/TCP/TLS/headers/body и общим сроком.

        Проверка peer выполняется до HTTP-запроса. Владелец pinned API
        отключает redirects/proxy и сам разбирает HTTP-статус ответа.
        """
        if urlsplit(url).scheme.lower() not in {"http", "https"}:
            raise ValueError("HTTP URL required")
        self._deadline = time.monotonic() + max(0.0, timeout)
        finished = threading.Event()

        def watch() -> None:
            while not finished.wait(POLL_SECONDS):
                if self._stopped():
                    self.cancel()
                    return

        watchdog = threading.Thread(target=watch, name="mda-http-deadline", daemon=True)
        watchdog.start()
        response = None
        try:
            handlers: list[Any] = [
                _HttpHandler(self), _HttpsHandler(self, ssl_context, verify_peer),
                _HttpRedirectHandler(),
            ]
            if not redirects:
                handlers.append(_KeepResponse())
            if not use_proxy:
                handlers.append(urllib.request.ProxyHandler({}))
            opener = urllib.request.build_opener(*handlers)
            request = urllib.request.Request(
                url, data=data, method=method,
                headers={"User-Agent": "MDA", **(headers or {})},
            )
            response = opener.open(request, timeout=max(POLL_SECONDS, timeout))
            yield response
        finally:
            finished.set()
            self.cancel()
            watchdog.join(1.0)
            if response is not None:
                response.close()

    def _chunks(self, response: Any, maximum: int) -> Iterator[bytes]:
        raw_length = response.headers.get("Content-Length")
        length = int(raw_length) if raw_length is not None else None
        if length is not None and (length < 0 or length > maximum):
            raise ResponseTooLargeError("HTTP body exceeds limit")
        received = 0
        while True:
            if self._stopped():
                raise InterruptedError("HTTP transfer interrupted")
            chunk = response.read1(min(64 * 1024, maximum + 1 - received))
            if not chunk:
                break
            received += len(chunk)
            if received > maximum:
                raise ResponseTooLargeError("HTTP body exceeds limit")
            yield chunk
        if length is not None and received != length:
            raise OSError("Incomplete HTTP body")
        if self._stopped():
            raise InterruptedError("HTTP transfer interrupted")

    def read_bytes(self, response: Any, *, maximum: int) -> bytes:
        """Небольшой полный ответ; лимит действует до накопления тела."""
        return b"".join(self._chunks(response, maximum))

    def read_to(self, url: str, target: Path, *, maximum: int, timeout: float) -> None:
        """Сохранить полный ответ, удалив только собственную часть при отказе."""
        created = complete = False
        try:
            with self.open_response(url, timeout=timeout) as response, target.open("xb") as output:
                created = True
                for chunk in self._chunks(response, maximum):
                    output.write(chunk)
                complete = True
        finally:
            if created and not complete:
                target.unlink(missing_ok=True)


class _HttpConnection(http.client.HTTPConnection):
    _tunnel_host: str | None

    def __init__(self, owner: HttpTransfer, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._owner = owner

    def connect(self) -> None:
        self.sock = self._owner._connect(self.host, self.port)
        if self._tunnel_host:
            self._tunnel()  # type: ignore[attr-defined]  # CPython protected connect hook.


class _HttpsConnection(http.client.HTTPSConnection):
    _tunnel_host: str | None
    _context: ssl.SSLContext

    def __init__(
        self, owner: HttpTransfer, *args: Any,
        verify_peer: Callable[[bytes], None] | None = None, **kwargs: Any,
    ) -> None:
        super().__init__(*args, **kwargs)
        self._owner = owner
        self._verify_peer = verify_peer

    def connect(self) -> None:
        self.sock = self._owner._connect(self.host, self.port)
        if self._tunnel_host:
            self._tunnel()  # type: ignore[attr-defined]  # CPython protected connect hook.
        self.sock = self._owner._secure(self.sock, self._context, self._tunnel_host or self.host)
        if self._verify_peer is not None:
            self._verify_peer(self.sock.getpeercert(binary_form=True) or b"")


class _HttpHandler(urllib.request.HTTPHandler):
    def __init__(self, owner: HttpTransfer) -> None:
        super().__init__()
        self._owner = owner

    def http_open(self, request: Any) -> Any:
        return self.do_open(lambda *args, **kwargs: _HttpConnection(self._owner, *args, **kwargs), request)


class _HttpsHandler(urllib.request.HTTPSHandler):
    def __init__(
        self, owner: HttpTransfer, context: ssl.SSLContext | None,
        verify_peer: Callable[[bytes], None] | None,
    ) -> None:
        super().__init__()
        self._owner = owner
        self._ssl_context = context
        self._verify_peer = verify_peer

    def https_open(self, request: Any) -> Any:
        return self.do_open(lambda *args, **kwargs: _HttpsConnection(
            self._owner, *args, context=self._ssl_context,
            verify_peer=self._verify_peer, **kwargs,
        ), request)


class _KeepResponse(urllib.request.HTTPErrorProcessor):
    """Pinned API не следует redirect и разбирает статус у своего владельца."""

    def http_response(self, request: Any, response: Any) -> Any:  # noqa: ARG002
        return response

    https_response = http_response


class _HttpRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req: Any, fp: Any, code: int, msg: str, headers: Any, newurl: str) -> Any:
        if urlsplit(newurl).scheme.lower() not in {"http", "https"}:
            raise ValueError("Non-HTTP redirect refused")
        return super().redirect_request(req, fp, code, msg, headers, newurl)
