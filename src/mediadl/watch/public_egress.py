"""Authenticated SOCKS gateway for untrusted room sources.

The downloader keeps its public CLI and end-to-end TLS. Every TCP connection,
including redirects and media fragments, resolves here and connects to the
checked numeric address. This is an egress boundary for supported downloaders,
not an operating-system sandbox for arbitrary third-party programs.
"""

from __future__ import annotations

import errno
import hmac
import ipaddress
import logging
import os
import select
import socket
import struct
import threading
import time
from collections.abc import Callable
from contextlib import suppress
from types import TracebackType

from mediadl.utils.network import resolve_tcp

log = logging.getLogger(__name__)

MAX_CONNECTIONS = 16
HANDSHAKE_TIMEOUT = 10.0
CONNECT_TIMEOUT = 10.0
IDLE_TIMEOUT = 120.0
POLL_INTERVAL = 0.2
BUFFER_BYTES = 64 * 1024
CLOSE_TIMEOUT = 2.0

# System DNS cannot be cancelled. A timed-out lookup retains its slot until
# getaddrinfo actually returns. Only the already admitted SOCKS handlers may
# wait for a slot; repeated cancellation cannot queue more system DNS work.
_V6_UNICAST = ipaddress.ip_network("2000::/3")
_V6_SPECIAL = tuple(map(ipaddress.ip_network, ("2001::/23", "2002::/16", "3fff::/20")))
_V4_SPECIAL = tuple(map(ipaddress.ip_network, ("192.0.0.0/24", "192.88.99.0/24")))


class _RefusedError(OSError):
    """The gateway cannot safely open this connection."""


def public_address(value: str) -> bool:
    """Only global unicast, excluding mapped and transition address forms."""
    if "%" in value:
        return False
    try:
        address = ipaddress.ip_address(value)
    except ValueError:
        return False
    if not address.is_global or address.is_multicast or address.is_reserved:
        return False
    if isinstance(address, ipaddress.IPv4Address):
        return not any(address in network for network in _V4_SPECIAL)
    if address not in _V6_UNICAST or any(address in network for network in _V6_SPECIAL):
        return False
    # ISATAP can embed a private IPv4 destination in an otherwise global prefix.
    return (int(address) >> 32) & 0xFFFFFFFF not in {0x00005EFE, 0x02005EFE}


def _addresses(
    host: str,
    port: int,
    stopped: Callable[[], bool],
    *,
    ipv4_only: bool = False,
) -> list[tuple[int, tuple]]:
    if not host or "%" in host or any(char in host for char in "\x00/\\"):
        raise _RefusedError("invalid destination")
    try:
        literal = ipaddress.ip_address(host)
    except ValueError:
        literal = None
    if literal is not None:
        if not public_address(str(literal)) or (ipv4_only and literal.version != 4):
            raise _RefusedError("non-public destination")
        family = socket.AF_INET if literal.version == 4 else socket.AF_INET6
        return [
            (family, (str(literal), port) if literal.version == 4 else (str(literal), port, 0, 0))
        ]
    if len(host) > 253:
        raise _RefusedError("invalid destination")
    deadline = time.monotonic() + CONNECT_TIMEOUT
    answer = resolve_tcp(
        host, port, deadline=deadline, stopped=stopped,
        family=socket.AF_INET if ipv4_only else socket.AF_UNSPEC,
    )
    result: list[tuple[int, tuple]] = []
    # Reject a mixed answer entirely: neither result order nor a subsequent
    # fallback may make the same name reach a private address.
    for family, socktype, proto, _canonical, sockaddr in answer:
        if (
            family not in {socket.AF_INET, socket.AF_INET6}
            or (ipv4_only and family != socket.AF_INET)
            or socktype != socket.SOCK_STREAM
            or proto != socket.IPPROTO_TCP
            or not public_address(sockaddr[0])
            or (family == socket.AF_INET6 and sockaddr[3])
        ):
            raise _RefusedError("non-public DNS answer")
        address = str(ipaddress.ip_address(sockaddr[0]))
        numeric = (address, port) if family == socket.AF_INET else (address, port, 0, 0)
        candidate = (family, numeric)
        if candidate not in result:
            result.append(candidate)
    if not result:
        raise _RefusedError("empty DNS answer")
    return result


class PublicEgress:
    """One bounded gateway, owned by one download and closed on cancellation."""

    def __init__(
        self, cancelled: Callable[[], bool] | None = None, *, ipv4_only: bool = False
    ) -> None:
        self._cancelled = cancelled or (lambda: False)
        self._ipv4_only = ipv4_only
        self._stop = threading.Event()
        self._lock = threading.Lock()
        self._sockets: set[socket.socket] = set()
        self._workers: set[threading.Thread] = set()
        self._listener: socket.socket | None = None
        self._acceptor: threading.Thread | None = None
        self._username = os.urandom(16).hex().encode("ascii")
        self._password = os.urandom(16).hex().encode("ascii")

    def __enter__(self) -> PublicEgress:
        listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            listener.bind(("127.0.0.1", 0))
            listener.listen(MAX_CONNECTIONS)
            listener.settimeout(POLL_INTERVAL)
            self._listener = listener
            self._acceptor = threading.Thread(target=self._accept, name="mda-egress", daemon=True)
            self._acceptor.start()
        except BaseException:
            listener.close()
            raise
        return self

    def __exit__(
        self,
        _kind: type[BaseException] | None,
        _value: BaseException | None,
        _traceback: TracebackType | None,
    ) -> None:
        self.close()

    @property
    def proxy_url(self) -> str:
        if self._listener is None or self._stop.is_set():
            raise RuntimeError("Public egress is not running")
        port = self._listener.getsockname()[1]
        return f"socks5h://{self._username.decode()}:{self._password.decode()}@127.0.0.1:{port}"

    def environment(self) -> dict[str, str]:
        """No inherited bypass list or different proxy for a child request."""
        environment = {
            key: value for key, value in os.environ.items() if not key.lower().endswith("_proxy")
        }
        for name in ("http_proxy", "https_proxy", "ftp_proxy", "all_proxy"):
            environment[name] = environment[name.upper()] = self.proxy_url
        environment["no_proxy"] = environment["NO_PROXY"] = ""
        return environment

    def _stopped(self) -> bool:
        return self._stop.is_set() or self._cancelled()

    def _accept(self) -> None:
        assert self._listener is not None
        try:
            while not self._stopped():
                try:
                    client, _peer = self._listener.accept()
                except TimeoutError:
                    continue
                except OSError:
                    break
                with self._lock:
                    if self._stopped() or len(self._workers) >= MAX_CONNECTIONS:
                        client.close()
                        continue
                    client.settimeout(POLL_INTERVAL)
                    self._sockets.add(client)
                    worker = threading.Thread(
                        target=self._serve, args=(client,), name="mda-egress-client", daemon=True
                    )
                    self._workers.add(worker)
                    try:
                        worker.start()
                    except RuntimeError:
                        self._workers.discard(worker)
                        self._sockets.discard(client)
                        client.close()
        finally:
            self.close()

    def close(self) -> None:
        self._stop.set()
        if self._listener is not None:
            self._listener.close()
        with self._lock:
            sockets = tuple(self._sockets)
            workers = tuple(self._workers)
        for connection in sockets:
            with suppress(OSError):
                connection.shutdown(socket.SHUT_RDWR)
            connection.close()
        deadline = time.monotonic() + CLOSE_TIMEOUT
        current = threading.current_thread()
        for worker in (self._acceptor, *workers):
            if worker is not None and worker is not current:
                worker.join(timeout=max(0.0, deadline - time.monotonic()))

    def _read(self, client: socket.socket, count: int, deadline: float) -> bytes:
        data = bytearray()
        while len(data) < count:
            if self._stopped() or time.monotonic() >= deadline:
                raise _RefusedError("handshake interrupted")
            try:
                part = client.recv(count - len(data))
            except TimeoutError:
                continue
            if not part:
                raise _RefusedError("incomplete handshake")
            data.extend(part)
        return bytes(data)

    def _serve(self, client: socket.socket) -> None:
        upstream: socket.socket | None = None
        authenticated = False
        connected = False
        try:
            deadline = time.monotonic() + HANDSHAKE_TIMEOUT
            version, count = self._read(client, 2, deadline)
            methods = self._read(client, count, deadline)
            if version != 5 or 2 not in methods:
                client.sendall(b"\x05\xff")
                return
            client.sendall(b"\x05\x02")
            auth_version, user_size = self._read(client, 2, deadline)
            username = self._read(client, user_size, deadline)
            password_size = self._read(client, 1, deadline)[0]
            password = self._read(client, password_size, deadline)
            authenticated = (
                auth_version == 1
                and hmac.compare_digest(username, self._username)
                and hmac.compare_digest(password, self._password)
            )
            client.sendall(b"\x01\x00" if authenticated else b"\x01\x01")
            if not authenticated:
                return
            version, command, reserved, kind = self._read(client, 4, deadline)
            if version != 5 or command != 1 or reserved:
                raise _RefusedError("unsupported SOCKS request")
            if kind == 1:
                host = socket.inet_ntop(socket.AF_INET, self._read(client, 4, deadline))
            elif kind == 4:
                host = socket.inet_ntop(socket.AF_INET6, self._read(client, 16, deadline))
            elif kind == 3:
                size = self._read(client, 1, deadline)[0]
                host = self._read(client, size, deadline).decode("ascii")
            else:
                raise _RefusedError("unsupported SOCKS address")
            port = struct.unpack("!H", self._read(client, 2, deadline))[0]
            if not port:
                raise _RefusedError("invalid port")
            upstream = self._connect(host, port)
            client.sendall(b"\x05\x00\x00\x01" + b"\x00" * 6)
            connected = True
            self._relay(client, upstream)
        except (OSError, ValueError):
            if authenticated and not connected:
                with suppress(OSError):
                    client.sendall(b"\x05\x02\x00\x01" + b"\x00" * 6)
                log.debug("Соединение источника комнаты отклонено защищённым шлюзом")
        finally:
            for connection in (client, upstream):
                if connection is not None:
                    with self._lock:
                        self._sockets.discard(connection)
                    connection.close()
            with self._lock:
                self._workers.discard(threading.current_thread())

    def _connect(self, host: str, port: int) -> socket.socket:
        addresses = _addresses(host, port, self._stopped, ipv4_only=self._ipv4_only)
        deadline = time.monotonic() + CONNECT_TIMEOUT
        for family, numeric in addresses:
            if self._stopped() or time.monotonic() >= deadline:
                break
            upstream = socket.socket(family, socket.SOCK_STREAM)
            upstream.setblocking(False)
            with self._lock:
                if self._stop.is_set():
                    upstream.close()
                    break
                self._sockets.add(upstream)
            try:
                # numeric was constructed from ip_address, never from a name.
                result = upstream.connect_ex(numeric)
                pending = {
                    errno.EINPROGRESS,
                    errno.EWOULDBLOCK,
                    errno.EALREADY,
                    getattr(errno, "WSAEWOULDBLOCK", 10035),
                }
                while result in pending and not self._stopped():
                    if time.monotonic() >= deadline:
                        raise _RefusedError("connection deadline")
                    _, writable, exceptional = select.select(
                        [], [upstream], [upstream], POLL_INTERVAL
                    )
                    if writable or exceptional:
                        result = upstream.getsockopt(socket.SOL_SOCKET, socket.SO_ERROR)
                if result or self._stopped():
                    raise _RefusedError("connection unavailable")
                return upstream
            except (OSError, ValueError):
                with self._lock:
                    self._sockets.discard(upstream)
                upstream.close()
        raise _RefusedError("connection unavailable")

    def _relay(self, client: socket.socket, upstream: socket.socket) -> None:
        client.setblocking(False)
        peers = {client: upstream, upstream: client}
        buffers: dict[socket.socket, bytearray] = {client: bytearray(), upstream: bytearray()}
        readers = set(peers)
        closed_writers: set[socket.socket] = set()
        deadline = time.monotonic() + IDLE_TIMEOUT
        while not self._stopped() and (readers or any(buffers.values())):
            if time.monotonic() >= deadline:
                return
            readable, writable, _ = select.select(
                [peer for peer in readers if len(buffers[peers[peer]]) < BUFFER_BYTES],
                [peer for peer, pending in buffers.items() if pending],
                [],
                POLL_INTERVAL,
            )
            for peer in readable:
                try:
                    data = peer.recv(BUFFER_BYTES - len(buffers[peers[peer]]))
                except BlockingIOError:
                    continue
                if data:
                    buffers[peers[peer]].extend(data)
                    deadline = time.monotonic() + IDLE_TIMEOUT
                else:
                    readers.discard(peer)
            for peer in writable:
                try:
                    sent = peer.send(buffers[peer])
                except BlockingIOError:
                    continue
                if not sent:
                    return
                del buffers[peer][:sent]
                deadline = time.monotonic() + IDLE_TIMEOUT
            for peer in peers:
                if peers[peer] not in readers and not buffers[peer] and peer not in closed_writers:
                    with suppress(OSError):
                        peer.shutdown(socket.SHUT_WR)
                    closed_writers.add(peer)
