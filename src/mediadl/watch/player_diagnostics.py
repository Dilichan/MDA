"""Player stderr records: bounded transport, with persistence owned by the parent."""

from __future__ import annotations

import json
import logging
import os
import re
import sys
import time
from contextlib import suppress
from typing import IO

from mediadl.utils import processes
from mediadl.utils.bounded_logging import BoundedFormatter, limit_record
from mediadl.utils.logging import sanitize

PREFIX = b"MDA_PLAYER_LOG "
MAX_LINE_BYTES = 16 * 1024
MAX_PENDING_BYTES = 64 * 1024
_SOURCE = re.compile(r"[A-Za-z0-9_.-]{1,128}\Z")
_LEVELS = {logging.DEBUG, logging.INFO, logging.WARNING, logging.ERROR, logging.CRITICAL}
log = logging.getLogger("mediadl.watch.player_child")


def _frame(level: int, source: str, text: str) -> bytes:
    # JSON escaping can multiply the UTF-8 size by six. These field bounds
    # keep the complete wire record below MAX_LINE_BYTES, including exceptions.
    payload = {"level": level, "source": source[:128], "text": limit_record(sanitize(text), 2048)}
    return PREFIX + json.dumps(payload, separators=(",", ":")).encode("ascii") + b"\n"


class PlayerLogHandler(logging.Handler):
    """No files, DB, Qt callbacks or threads; pressure drops bounded diagnostics."""

    def __init__(self) -> None:
        super().__init__()
        assert self.lock is not None
        self._guard = self.lock
        self._descriptor: int | None = None
        self._pending = bytearray()
        self._dropped = 0
        self._descriptor = processes.stderr_pipe_descriptor()
        try:
            os.set_inheritable(self._descriptor, False)
            try:
                os.set_blocking(self._descriptor, False)
            except PermissionError as error:
                if sys.platform != "win32" or getattr(error, "winerror", None) != 5:
                    raise
                # CPython queries the current mode first, which needs read
                # attributes that the sandbox's write-only stderr lacks.
                processes.set_windows_stderr_pipe_nonblocking(self._descriptor)
        except BaseException:
            os.close(self._descriptor)
            self._descriptor = None
            raise
        self.setFormatter(BoundedFormatter("%(message)s"))

    def emit(self, record: logging.LogRecord) -> None:
        with self._guard:
            if self._descriptor is None:
                return
            try:
                self._flush_pending()
                frame = _frame(record.levelno, record.name, self.format(record))
                if len(self._pending) + len(frame) > MAX_PENDING_BYTES:
                    self._dropped += 1
                    return
                self._pending.extend(frame)
                self._flush_pending()
            except (OSError, ValueError, TypeError, RecursionError):
                # handleError writes to the same stderr and can recurse.
                self._dropped += 1

    def _flush_pending(self) -> None:
        if self._descriptor is None:
            return
        if not self._pending and self._dropped:
            self._pending.extend(_frame(logging.WARNING, "player", f"Пропущено записей плеера: {self._dropped}"))
            self._dropped = 0
        # One bounded write; retain a short write's suffix before any next
        # frame. Windows byte pipes do not promise atomic JSON writes.
        if self._pending:
            try:
                written = os.write(self._descriptor, self._pending)
            except BlockingIOError:
                return
            if written:
                del self._pending[:written]

    def flush(self) -> None:
        # The parent may have exited; never reopen a file.
        with self._guard, suppress(OSError):
            self._flush_pending()

    def close(self) -> None:
        with self._guard:
            self.flush()
            if self._descriptor is not None:
                os.close(self._descriptor)
                self._descriptor = None
            self._pending.clear()
        super().close()


class PlayerLogReader:
    """Exact child's pipe, drained by its existing GUI owner with fixed budgets."""

    def __init__(self, stream: IO[bytes], pid: int) -> None:
        self._pipe = processes.PipeReader(stream)
        self._pid = pid
        self._buffer = bytearray()
        self._discarding = False
        self._since = time.monotonic()
        self._bytes = self._frames = self._dropped = 0
        self._closed = False

    def drain(self, *, final: bool = False) -> None:
        if self._closed:
            return
        now = time.monotonic()
        if now - self._since >= 1.0:
            self._report_drops()
            self._since, self._bytes, self._frames = now, 0, 0
        # Discard excess records while still consuming a bounded amount of
        # pipe data. No read waits for EOF or for an inherited foreign writer.
        for _ in range(4):
            try:
                chunk = self._pipe.read(MAX_LINE_BYTES)
            except OSError:
                self._dropped += 1
                chunk = b""
            if chunk is None:
                break
            if not chunk:
                final = True
                break
            self._consume(chunk)
        if final:
            if self._buffer and not self._discarding:
                self._publish(bytes(self._buffer))
            self._buffer.clear()
            self._report_drops()

    def _consume(self, chunk: bytes) -> None:
        # chunk is already bounded by PipeReader. A partial oversized line is
        # discarded through its delimiter, never published as a valid suffix.
        if self._frames >= 32 or self._bytes >= 64 * 1024:
            self._dropped += max(1, chunk.count(b"\n"))
            self._buffer.clear()
            self._discarding = not chunk.endswith(b"\n")
            return
        for index, piece in enumerate(chunk.split(b"\n", 32)):
            if index:
                if self._discarding:
                    self._discarding = False
                else:
                    self._publish(bytes(self._buffer))
                self._buffer.clear()
            if index == 32 and b"\n" in piece:
                self._dropped += piece.count(b"\n")
                self._buffer.clear()
                self._discarding = not piece.endswith(b"\n")
                return
            if self._discarding:
                continue
            if len(self._buffer) + len(piece) > MAX_LINE_BYTES:
                self._buffer.clear()
                self._discarding = True
                self._dropped += 1
            else:
                self._buffer.extend(piece)

    def _publish(self, line: bytes) -> None:
        if not line.strip():
            return
        if self._bytes + len(line) > 64 * 1024 or self._frames >= 32:
            self._dropped += 1
            return
        self._bytes += len(line)
        self._frames += 1
        level, source = logging.WARNING, "native"
        text = line.decode("utf-8", errors="replace").rstrip("\r")
        if line.startswith(PREFIX):
            try:
                value = json.loads(line[len(PREFIX):])
                if (not isinstance(value, dict) or set(value) != {"level", "source", "text"}
                        or type(value["level"]) is not int or value["level"] not in _LEVELS
                        or not isinstance(value["source"], str) or not _SOURCE.fullmatch(value["source"])
                        or not isinstance(value["text"], str) or len(value["text"]) > 2048):
                    raise ValueError("Invalid player diagnostic record")
                level, source, text = value["level"], value["source"], value["text"]
            except (ValueError, TypeError, RecursionError):
                pass  # Preserve bounded raw evidence with fixed native origin.
        # The child cannot forge root logger names, structured analytics,
        # timestamps or arbitrary LogRecord fields. Existing parent handlers
        # alone persist this receipt, subject to the selected logging level.
        text = text.encode("utf-8", errors="replace").decode("utf-8")
        log.log(level, "[%s] %s", source, limit_record(sanitize(text), 8192),
                extra={"task": f"player:{self._pid}", "stage": "player", "player_pid": self._pid})

    def _report_drops(self) -> None:
        if self._dropped:
            log.warning("Пропущено записей диагностики плеера: %s", self._dropped,
                        extra={"task": f"player:{self._pid}", "stage": "player", "player_pid": self._pid})
            self._dropped = 0

    def close(self) -> None:
        if not self._closed:
            try:
                self.drain(final=True)
            finally:
                self._closed = True
        self._pipe.close()
