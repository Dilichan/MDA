"""Bounded readonly media streams on the player's private byte channel.

Only the parent registers sources. The decoder receives random identifiers,
never filenames or URLs; a source's bytes and lifetime remain in the parent.
The libmpv callbacks implement stream_cb.h (including cancellation, API 1.106)
and never call back into libmpv. Their references survive ``close()`` so the
handle owner can retain this object through ``mpv_terminate_destroy``.
"""

from __future__ import annotations

import ctypes
import logging
import queue
import re
import secrets
import struct
import threading
import time
from collections import deque
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass, field
from typing import Any, Protocol

from mediadl.watch.player_channel import PeerClosedError

log = logging.getLogger(__name__)
MAX_READ = 1024 * 1024
MAX_STREAMS = 8
MAX_SOURCES = 64
HEADER = struct.Struct("<BIIQI")
OPEN, READ, CANCEL, CLOSE, DATA, ERROR = range(1, 7)
_URL = re.compile(r"mda://([0-9a-f]{32})(?:/[a-z0-9._-]{1,64})?\Z")
_MAX_SIZE = (1 << 63) - 1


class ByteChannel(Protocol):
    def read_exact(self, length: int) -> bytes: ...
    def write_all(self, data: bytes) -> None: ...
    def close(self) -> None: ...

    @property
    def drained(self) -> bool: ...


class ByteSource(Protocol):
    size: int

    def read(self, offset: int, length: int, stopped: Callable[[], bool]) -> bytes: ...
    def wake(self) -> None: ...
    def close(self) -> None: ...


class MediaError(OSError):
    """The private source contract failed; no URL fallback is permitted."""


def media_identifier(url: object) -> str | None:
    match = _URL.fullmatch(url) if isinstance(url, str) else None
    return match.group(1) if match is not None else None


@dataclass(eq=False)
class _Source:
    label: str
    source: ByteSource
    url: str
    retired: bool = False
    users: int = 0
    closing: bool = False
    closed: bool = False
    close_failed: bool = False


@dataclass
class _ServerStream:
    record: _Source
    stopped: threading.Event = field(default_factory=threading.Event)
    requests: queue.Queue[tuple[int, int, int] | None] = field(default_factory=lambda: queue.Queue(1))
    busy: bool = False
    sequence: int = 0
    closed: bool = False
    response_lock: threading.Lock = field(default_factory=threading.Lock)


class MediaBroker:
    """One receiver and at most eight admitted readonly stream workers.

    ``register`` is memory-only: the caller resolves/stat/opens a ByteSource
    in its existing background work first. A revoked source closes after its
    last read worker, and only then may its surrounding folder lease close.
    """

    def __init__(self, channel: ByteChannel, on_failure: Callable[[], None] | None = None) -> None:
        self._channel = channel
        self._on_failure = on_failure
        self._lock = threading.RLock()
        self._write_lock = threading.Lock()
        self._stopped = threading.Event()
        self._peer_close_expected = threading.Event()
        self._failed = False
        self._sources: dict[str, _Source] = {}
        self._streams: dict[int, _ServerStream] = {}
        self._threads: list[tuple[threading.Thread, _ServerStream]] = []
        self._retire_requested = threading.Event()
        self._open_times: deque[float] = deque()
        self._last_stream = 0
        self._receiver = threading.Thread(target=self._receive, name="mda-media-broker", daemon=True)
        self._retirer = threading.Thread(target=self._retire_loop, name="mda-media-retire", daemon=True)
        try:
            self._retirer.start()
            self._receiver.start()
        except BaseException:
            self.close()
            raise

    def register(self, label: str, source: ByteSource, tail: str = "") -> dict[str, str | int]:
        if (not isinstance(label, str) or not label or type(source.size) is not int
                or not 0 <= source.size <= _MAX_SIZE
                or (tail and re.fullmatch(r"[a-z0-9._-]{1,64}", tail) is None)):
            raise ValueError("Invalid registered media source")
        with self._lock:
            if self._stopped.is_set() or len(self._sources) >= MAX_SOURCES:
                raise MediaError("Media registration is unavailable")
            if any(record.source is source for record in self._sources.values()):
                raise ValueError("A byte source already has an owner")
            identifier = secrets.token_hex(16)
            while identifier in self._sources:
                identifier = secrets.token_hex(16)
            url = f"mda://{identifier}" + (f"/{tail}" if tail else "")
            self._sources[identifier] = _Source(label, source, url)
            return {"url": url, "size": source.size}

    @property
    def failed(self) -> bool:
        return self._failed

    @property
    def drained(self) -> bool:
        with self._lock:
            return (self._stopped.is_set() and not self._receiver.is_alive()
                    and not self._retirer.is_alive()
                    and not any(thread.is_alive() for thread, _stream in self._threads)
                    and not self._sources and self._channel.drained)

    def source_drained(self, label: str) -> bool:
        with self._lock:
            return (not any(record.label == label for record in self._sources.values())
                    and not any(thread.is_alive() and stream.record.label == label
                                for thread, stream in self._threads))

    @property
    def revocations_drained(self) -> bool:
        with self._lock:
            return (not any(record.retired for record in self._sources.values())
                    and not any(thread.is_alive() and stream.record.retired for thread, stream in self._threads))

    def revoke(self, label: str) -> None:
        self._revoke(lambda record: record.label == label)

    def confirmed(self, label: str) -> None:
        self._revoke(lambda record: record.label != label)

    def _revoke(self, predicate: Callable[[_Source], bool]) -> None:
        with self._lock:
            for record in self._sources.values():
                if predicate(record):
                    record.retired = True
                    record.close_failed = False  # An explicit request arms one attempt.
            streams = [stream for stream in self._streams.values() if stream.record.retired]
        self._stop_streams(streams)
        self._retire_requested.set()

    def close(self) -> None:
        self._begin_close(retry_failed=True)

    def expect_peer_close(self) -> None:
        """Accept EOF at the next frame boundary during application-requested shutdown."""
        self._peer_close_expected.set()

    def _begin_close(self, *, retry_failed: bool) -> None:
        self._stopped.set()
        self._channel.close()
        with self._lock:
            for record in self._sources.values():
                record.retired = True
                if retry_failed:
                    record.close_failed = False
            streams = list(self._streams.values())
        self._stop_streams(streams)
        self._retire_requested.set()

    def _retire_loop(self) -> None:
        while True:
            self._retire_requested.wait()
            self._retire_requested.clear()
            self._retire_sources()
            with self._lock:
                if self._stopped.is_set() and not self._sources:
                    return

    def _stop_streams(self, streams: list[_ServerStream]) -> None:
        for stream in streams:
            stream.stopped.set()
            try:
                stream.record.source.wake()
            except Exception:
                log.warning("Не удалось разбудить чтение источника плеера")
            # The already admitted read observes stopped before doing IO.
            with suppress(queue.Full):
                stream.requests.put_nowait(None)

    def _retire_sources(self) -> None:
        with self._lock:
            retiring = [(identifier, record) for identifier, record in self._sources.items()
                        if record.retired and not record.users and not record.closing and not record.close_failed]
            for _identifier, record in retiring:
                record.closing = True
        for identifier, record in retiring:
            try:
                record.source.close()
            except Exception:
                with self._lock:
                    record.close_failed = True
                    record.closing = False
                log.warning("Закрытие байтового источника плеера не подтверждено")
            else:
                with self._lock:
                    record.closed = True
                    self._sources.pop(identifier, None)

    def _fail(self) -> None:
        with self._lock:
            notify = not self._failed and not self._stopped.is_set()
            if notify:
                self._failed = True
        self._begin_close(retry_failed=False)
        if notify:
            log.warning("Закрыт недействительный канал источника плеера")
            if self._on_failure is not None:
                try:
                    self._on_failure()
                except Exception:
                    log.warning("Не доставлен отказ канала источника плеера")

    def _receive(self) -> None:
        try:
            while not self._stopped.is_set():
                try:
                    header = self._channel.read_exact(HEADER.size)
                except PeerClosedError:
                    if not self._peer_close_expected.is_set():
                        raise
                    self._begin_close(retry_failed=False)
                    return
                kind, stream_id, sequence, offset, length = HEADER.unpack(header)
                if not stream_id:
                    raise MediaError("Invalid stream identity")
                if kind == OPEN:
                    if sequence or offset or length != 32:
                        raise MediaError("Invalid open frame")
                    identifier = self._channel.read_exact(32).decode("ascii")
                    self._open_stream(stream_id, identifier)
                    continue
                with self._lock:
                    stream = self._streams.get(stream_id)
                if stream is None:
                    raise MediaError("Unknown media stream")
                if kind == READ:
                    # Hold only this stream's lock while a previous response
                    # finishes. It cannot stall GUI cancellation or other reads.
                    with stream.response_lock:
                        if (stream.closed or stream.stopped.is_set() or stream.busy
                                or not sequence or sequence <= stream.sequence
                                or not 0 < length <= MAX_READ or offset > stream.record.source.size):
                            raise MediaError("Invalid read frame")
                        stream.busy, stream.sequence = True, sequence
                        stream.requests.put_nowait((sequence, offset, length))
                        continue
                if kind not in (CANCEL, CLOSE) or sequence or offset or length:
                    raise MediaError("Invalid stream command")
                if kind == CLOSE:
                    stream.closed = True
                self._stop_streams([stream])
                if kind == CLOSE:
                    with self._lock:
                        self._streams.pop(stream_id, None)
        except Exception:
            self._fail()

    def _open_stream(self, stream_id: int, identifier: str) -> None:
        now = time.monotonic()
        with self._lock:
            self._threads[:] = [(thread, stream) for thread, stream in self._threads if thread.is_alive()]
            while self._open_times and self._open_times[0] < now - 10:
                self._open_times.popleft()
            record = self._sources.get(identifier)
            if (record is None or record.retired or stream_id <= self._last_stream
                    or len(self._streams) >= MAX_STREAMS or len(self._threads) >= MAX_STREAMS
                    or len(self._open_times) >= 256):
                raise MediaError("Media stream admission refused")
            self._last_stream = stream_id
            self._open_times.append(now)
            stream = _ServerStream(record)
            record.users += 1
            self._streams[stream_id] = stream
            thread = threading.Thread(target=self._serve, args=(stream_id, stream),
                                      name="mda-media-read", daemon=True)
            self._threads.append((thread, stream))
            try:
                thread.start()
            except BaseException:
                self._threads.remove((thread, stream))
                self._streams.pop(stream_id)
                record.users -= 1
                raise

    def _serve(self, stream_id: int, stream: _ServerStream) -> None:
        try:
            while True:
                request = stream.requests.get()
                if request is None:
                    break
                sequence, offset, length = request
                try:
                    if stream.stopped.is_set():
                        raise InterruptedError("Media source revoked")
                    size = stream.record.source.size
                    count = min(length, size - offset)
                    data = stream.record.source.read(offset, count, stream.stopped.is_set) if count else b""
                    # A durable fragment can end before the requested range.
                    # Short positive reads are ordinary stream_cb semantics;
                    # zero before the declared size would be a false EOF.
                    if not isinstance(data, bytes) or len(data) > count or (count and not data):
                        raise MediaError("A source returned incomplete bytes")
                    kind = DATA
                except Exception:
                    data, kind = b"", ERROR
                if stream.stopped.is_set():
                    # Revocation belongs to the parent too: an admitted read
                    # must receive an error even if libmpv has not cancelled
                    # its callback yet. The worker sends it, never the GUI.
                    data, kind = b"", ERROR
                if self._stopped.is_set():
                    break
                with stream.response_lock, self._write_lock:
                    self._channel.write_all(HEADER.pack(kind, stream_id, sequence, offset, len(data)) + data)
                    stream.busy = False
                if stream.stopped.is_set():
                    break
        except Exception:
            self._fail()
        finally:
            with self._lock:
                stream.record.users -= 1
            self._retire_requested.set()


# stream_cb.h uses int64_t / uint64_t, also on Windows (not ssize_t/size_t).
_Read = ctypes.CFUNCTYPE(ctypes.c_int64, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_uint64)
_Seek = ctypes.CFUNCTYPE(ctypes.c_int64, ctypes.c_void_p, ctypes.c_int64)
_Size = ctypes.CFUNCTYPE(ctypes.c_int64, ctypes.c_void_p)
_Close = ctypes.CFUNCTYPE(None, ctypes.c_void_p)


class _StreamInfo(ctypes.Structure):
    _fields_ = [("cookie", ctypes.c_void_p), ("read_fn", _Read), ("seek_fn", _Seek),
                ("size_fn", _Size), ("close_fn", _Close), ("cancel_fn", _Close)]


_Open = ctypes.CFUNCTYPE(ctypes.c_int, ctypes.c_void_p, ctypes.c_char_p, ctypes.POINTER(_StreamInfo))


@dataclass
class _ClientStream:
    identifier: str
    size: int
    condition: threading.Condition = field(default_factory=threading.Condition)
    position: int = 0
    cancelled: bool = False
    closed: bool = False
    sequence: int = 0
    requested: tuple[int, int] | None = None
    response: bytes | None = None
    error: bool = False


class MediaClient:
    """The decoder's callbacks and two bounded IO workers, without filesystem IO."""

    def __init__(self, channel: ByteChannel) -> None:
        self._channel = channel
        self._lock = threading.RLock()
        self._stopped = threading.Event()
        self._catalogue: dict[str, tuple[str, int]] = {}
        self._failed_sources: set[str] = set()
        self._eof_sources: set[str] = set()
        self._streams: dict[int, _ClientStream] = {}
        self._next_stream = 1
        self._outgoing: queue.Queue[bytes | None] = queue.Queue(32)
        self._installed = False
        self._open_callback = _Open(self._open)
        self._read_callback = _Read(self._read)
        self._seek_callback = _Seek(self._seek)
        self._size_callback = _Size(self._size)
        self._close_callback = _Close(self._close_stream)
        self._cancel_callback = _Close(self._cancel_stream)
        self._sender = threading.Thread(target=self._send, name="mda-media-send", daemon=True)
        self._receiver = threading.Thread(target=self._receive, name="mda-media-receive", daemon=True)
        try:
            self._sender.start()
            self._receiver.start()
        except BaseException:
            self.close()
            raise

    def install(self, library: Any, handle: Any) -> None:
        try:
            version = int(library.mpv_client_api_version())
        except (AttributeError, TypeError, ValueError) as error:
            raise MediaError("Readonly media callbacks are unavailable") from error
        major, minor = version >> 16, version & 0xFFFF
        register = getattr(library, "mpv_stream_cb_add_ro", None)
        if self._installed or register is None or major not in (1, 2) or (major == 1 and minor < 106):
            raise MediaError("Readonly media callbacks are unavailable")
        register.restype = ctypes.c_int
        register.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_void_p, _Open]
        if register(handle, b"mda", None, self._open_callback) < 0:
            raise MediaError("Readonly media callback registration failed")
        self._installed = True

    def configure(self, descriptions: list[dict[str, Any]]) -> None:
        if not isinstance(descriptions, list) or len(descriptions) > MAX_SOURCES:
            raise MediaError("Invalid media catalogue")
        catalogue: dict[str, tuple[str, int]] = {}
        for description in descriptions:
            if not isinstance(description, dict) or set(description) != {"url", "size"}:
                raise MediaError("Invalid media description")
            url, size = description["url"], description["size"]
            identifier = media_identifier(url)
            if identifier is None or identifier in catalogue or type(size) is not int or not 0 <= size <= _MAX_SIZE:
                raise MediaError("Invalid media description")
            catalogue[identifier] = url, size
        with self._lock:
            if self._stopped.is_set():
                raise MediaError("Media channel is closed")
            self._catalogue = catalogue
            self._failed_sources.intersection_update(catalogue)
            self._eof_sources.intersection_update(catalogue)

    def accepts(self, url: object) -> bool:
        identifier = media_identifier(url)
        with self._lock:
            description = self._catalogue.get(identifier or "")
            return not self._stopped.is_set() and description is not None and description[0] == url

    def source_failed(self, url: object) -> bool:
        identifier = media_identifier(url)
        with self._lock:
            return self._stopped.is_set() or identifier is None or identifier in self._failed_sources

    def source_reached_eof(self, url: object) -> bool:
        identifier = media_identifier(url)
        with self._lock:
            return (not self._stopped.is_set() and identifier is not None
                    and identifier in self._eof_sources and identifier not in self._failed_sources)

    @property
    def drained(self) -> bool:
        return (self._stopped.is_set() and not self._sender.is_alive()
                and not self._receiver.is_alive() and self._channel.drained)

    def close(self) -> None:
        self._stopped.set()
        self._channel.close()
        with self._lock:
            streams = list(self._streams.values())
            self._catalogue.clear()
        for stream in streams:
            with stream.condition:
                stream.cancelled = True
                stream.condition.notify_all()
        with suppress(queue.Full):
            self._outgoing.put_nowait(None)

    def _enqueue(self, data: bytes) -> bool:
        if self._stopped.is_set():
            return False
        try:
            self._outgoing.put_nowait(data)
            return True
        except queue.Full:
            # A caller can hold its stream condition here. Do not acquire the
            # other stream conditions in that callback: the receive worker
            # wakes and performs the shared close after IO cancellation.
            self._stopped.set()
            self._channel.close()
            return False

    def _send(self) -> None:
        try:
            while not self._stopped.is_set():
                frame = self._outgoing.get()
                if frame is None or self._stopped.is_set():
                    break
                self._channel.write_all(frame)
        except Exception:
            self.close()

    def _receive(self) -> None:
        try:
            while not self._stopped.is_set():
                kind, stream_id, sequence, offset, length = HEADER.unpack(self._channel.read_exact(HEADER.size))
                if kind not in (DATA, ERROR) or length > MAX_READ or (kind == ERROR and length):
                    raise MediaError("Invalid media response")
                data = self._channel.read_exact(length) if length else b""
                with self._lock:
                    stream = self._streams.get(stream_id)
                    if stream is None:
                        if 0 < stream_id < self._next_stream:
                            continue  # A response admitted before this stream closed.
                        raise MediaError("Unknown media response")
                with stream.condition:
                    if stream.cancelled:
                        continue
                    if (not sequence or sequence != stream.sequence or stream.requested is None
                            or stream.response is not None
                            or offset != stream.requested[0] or length > stream.requested[1]
                            or (kind == DATA and length == 0 and offset < stream.size)):
                        raise MediaError("Unexpected media response")
                    stream.response, stream.error = data, kind == ERROR
                    stream.condition.notify_all()
        except (OSError, EOFError, ValueError, struct.error):
            self.close()

    def _open(self, _user: Any, uri: bytes | None, info: Any) -> int:
        try:
            url = uri.decode("ascii") if uri is not None else ""
            identifier = media_identifier(url)
            with self._lock:
                description = self._catalogue.get(identifier or "")
                if (self._stopped.is_set() or description is None or description[0] != url
                        or len(self._streams) >= MAX_STREAMS or self._next_stream > 0xFFFFFFFF):
                    return -1
                stream_id = self._next_stream
                self._next_stream += 1
                self._streams[stream_id] = _ClientStream(identifier or "", description[1])
            assert identifier is not None
            if not self._enqueue(HEADER.pack(OPEN, stream_id, 0, 0, 32) + identifier.encode("ascii")):
                with self._lock:
                    self._streams.pop(stream_id, None)
                return -1
            info[0] = _StreamInfo(stream_id, self._read_callback, self._seek_callback, self._size_callback,
                                  self._close_callback, self._cancel_callback)
            return 0
        except BaseException:
            return -1  # Exceptions must never unwind through a C callback.

    def _stream(self, cookie: int | None) -> _ClientStream | None:
        with self._lock:
            return self._streams.get(int(cookie or 0))

    def _read(self, cookie: int | None, buffer: int | None, nbytes: int) -> int:
        try:
            stream = self._stream(cookie)
            if stream is None or (nbytes and not buffer):
                return -1
            with stream.condition:
                if stream.cancelled or self._stopped.is_set() or stream.requested is not None:
                    return -1
                count = min(nbytes, MAX_READ, stream.size - stream.position)
                if not count:
                    if nbytes and stream.position == stream.size:
                        with self._lock:
                            self._eof_sources.add(stream.identifier)
                    return 0
                if stream.sequence == 0xFFFFFFFF:
                    return -1
                stream.sequence += 1
                stream.requested = stream.position, count
                stream.response, stream.error = None, False
                if not self._enqueue(HEADER.pack(READ, int(cookie or 0), stream.sequence, stream.position, count)):
                    stream.requested = None
                    return -1
                while stream.response is None and not stream.cancelled and not self._stopped.is_set():
                    stream.condition.wait()
                data = stream.response
                stream.requested = None
                stream.response = None
                if stream.cancelled or self._stopped.is_set() or stream.error or data is None:
                    if stream.error:
                        with self._lock:
                            self._failed_sources.add(stream.identifier)
                    return -1
                ctypes.memmove(buffer, data, len(data))
                stream.position += len(data)
                if stream.position == stream.size:
                    # mpv can stop at size_fn without asking for one more
                    # read. Require actual final bytes, never a seek alone.
                    with self._lock:
                        self._eof_sources.add(stream.identifier)
                return len(data)
        except BaseException:
            return -1

    def _seek(self, cookie: int | None, position: int) -> int:
        try:
            stream = self._stream(cookie)
            if stream is not None:
                with stream.condition:
                    if not stream.cancelled and stream.requested is None and 0 <= position <= stream.size:
                        stream.position = position
                        return position
            return -1
        except BaseException:
            return -1

    def _size(self, cookie: int | None) -> int:
        try:
            stream = self._stream(cookie)
            return stream.size if stream is not None and not stream.cancelled else -1
        except BaseException:
            return -1

    def _cancel_stream(self, cookie: int | None) -> None:
        try:
            stream = self._stream(cookie)
            if stream is None:
                return
            with stream.condition:
                if stream.cancelled:
                    return
                stream.cancelled = True
                stream.condition.notify_all()
                self._enqueue(HEADER.pack(CANCEL, int(cookie or 0), 0, 0, 0))
        except BaseException:
            self.close()

    def _close_stream(self, cookie: int | None) -> None:
        try:
            with self._lock:
                stream = self._streams.pop(int(cookie or 0), None)
            if stream is not None:
                with stream.condition:
                    stream.cancelled, stream.closed = True, True
                    stream.condition.notify_all()
                    self._enqueue(HEADER.pack(CLOSE, int(cookie or 0), 0, 0, 0))
        except BaseException:
            self.close()
