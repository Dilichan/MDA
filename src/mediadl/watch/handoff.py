"""Одноразовый билет комнаты между процессами SteamOS одного пользователя."""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import stat
import tempfile
import time
from collections.abc import Callable
from contextlib import AbstractContextManager, suppress
from pathlib import Path

from PySide6.QtCore import QEventLoop, QObject, Qt, QTimer, Signal, Slot

from mediadl.services.background_jobs import LatestJob
from mediadl.utils import paths
from mediadl.watch import protocol

log = logging.getLogger(__name__)
_FILENAME = "room-handoff.json"
_MAX_BYTES = 2048
_COPY_DIR = re.compile(r"[0-9]+-[0-9a-f]{12}-[0-9a-f]{12}\Z")
FILE_ACK_LIMIT_MS = 8_000


def server_binding(url: str, fingerprint: str) -> str:
    """Привязать секрет к адресу и сертификату без дублирования настроек."""
    return hashlib.sha256(f"{url}\0{fingerprint}".encode()).hexdigest()


def _directory() -> Path | None:
    runtime = paths.runtime_dir()
    getuid = getattr(os, "getuid", None)
    if runtime is None or getuid is None:
        return None
    folder = runtime / "mda"
    try:
        folder.mkdir(mode=0o700, exist_ok=True)
        metadata = folder.lstat()
        if not stat.S_ISDIR(metadata.st_mode) or metadata.st_uid != getuid():
            return None
        folder.chmod(0o700)
    except OSError:
        return None
    return folder


def save(ticket: dict[str, str | int]) -> bool:
    """Публиковать билет атомарно только в закрытом каталоге пользователя."""
    folder = _directory()
    if folder is None:
        return False
    encoded = json.dumps(ticket, ensure_ascii=False).encode("utf-8")
    if len(encoded) > _MAX_BYTES:
        return False
    temporary = ""
    try:
        descriptor, temporary = tempfile.mkstemp(prefix=".handoff-", dir=folder)
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(encoded)
            stream.flush()
            os.fsync(stream.fileno())
        Path(temporary).replace(folder / _FILENAME)
        return True
    except OSError as exc:
        log.error("Билет перехода не сохранён: %s", exc)
        return False
    finally:
        if temporary:
            with suppress(OSError):
                Path(temporary).unlink(missing_ok=True)


def read() -> dict[str, str] | None:
    folder = _directory()
    if folder is None:
        return None
    getuid = getattr(os, "getuid", None)
    if getuid is None:
        return None
    location = folder / _FILENAME
    try:
        descriptor = os.open(location, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    except FileNotFoundError:
        return None
    except OSError as exc:
        log.warning("Билет перехода недоступен: %s", exc)
        return None
    try:
        with os.fdopen(descriptor, "rb") as stream:
            metadata = os.fstat(stream.fileno())
            if (
                not stat.S_ISREG(metadata.st_mode)
                or metadata.st_uid != getuid()
                or metadata.st_mode & 0o077
                or metadata.st_size > _MAX_BYTES
            ):
                clear()
                return None
            value = json.loads(stream.read(_MAX_BYTES + 1).decode("utf-8"))
    except (OSError, UnicodeError, ValueError):
        clear()
        return None
    if not isinstance(value, dict) or value.get("protocol") != protocol.PROTOCOL_VERSION:
        clear()
        return None
    fields = ("server_id", "server_binding", "peer_id", "resume_token", "room_code")
    if any(not isinstance(value.get(field), str) or not value[field] for field in fields):
        clear()
        return None
    if (
        len(value["server_id"]) > 128
        or len(value["server_binding"]) != 64
        or any(char not in "0123456789abcdef" for char in value["server_binding"])
        or len(value["peer_id"]) > 64
        or len(value["resume_token"]) > 128
        or not protocol.normalize_room_code(value["room_code"])
    ):
        clear()
        return None
    ticket = {field: value[field] for field in fields}
    copy_dir = value.get("copy_dir")
    if isinstance(copy_dir, str) and _COPY_DIR.fullmatch(copy_dir):
        ticket["copy_dir"] = copy_dir
    history = {key: value.get(key, "") for key in ("viewing_session", "viewing_visit", "viewing_content")}
    if all(isinstance(text, str) and len(text) == (64 if key == "viewing_content" else 32)
           and all(char in "0123456789abcdef" for char in text) for key, text in history.items()):
        ticket.update(history)
    return ticket


def clear() -> bool:
    # Platforms without protected runtime tickets have nothing to revoke.
    # An ordinary Windows quit must not report a failed Linux-only write.
    if getattr(os, "getuid", None) is None:
        return True
    folder = _directory()
    if folder is None:
        return False
    try:
        (folder / _FILENAME).unlink(missing_ok=True)
    except OSError as exc:
        log.warning("Билет перехода не удалён: %s", exc)
        return False
    return True


class HandoffFile(QObject):
    """One serial file owner; only current replies can advance room handoff."""

    loaded = Signal(object)
    written = Signal(int, bool)
    _finished = Signal(int, str, object, bool)

    def __init__(self, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._jobs = LatestJob(self)
        self._revision = 0
        self._ack_revision = -1
        self._ack_saved = False
        self._last_kind = ""
        self._clearing = False
        self._snapshot: dict[str, str | int] | None = None
        self._closing = False
        self._retention: AbstractContextManager[None] | None = None
        self._retention_timer = QTimer(self)
        self._retention_timer.setInterval(20)
        self._retention_timer.timeout.connect(self._release_retention)
        self._finished.connect(self._on_finished, Qt.ConnectionType.QueuedConnection)

    @property
    def snapshot(self) -> dict[str, str | int] | None:
        return self._snapshot.copy() if self._snapshot is not None else None

    @property
    def drained(self) -> bool:
        self._release_retention()
        return self._jobs.idle and self._retention is None

    @property
    def saved(self) -> bool:
        """Physical drain and successful durable publication are separate facts."""
        return self._last_kind != "write" or (
            self._ack_revision == self._revision and self._ack_saved
        )

    def load(self) -> None:
        if self._closing:
            return
        if self._last_kind == "write" and (not self._jobs.idle or (self._clearing and not self.saved)):
            # A read cannot replace the mandatory latest clear/write. A
            # failed clear must not revive the explicitly cancelled ticket.
            log.debug("Чтение билета отложено до подтверждения текущей записи")
            return
        self._submit("read", None)

    def publish(self, ticket: dict[str, str | int] | None) -> int:
        if self._closing:
            return -1
        return self._submit("write", ticket)

    def _submit(self, kind: str, ticket: dict[str, str | int] | None) -> int:
        self._revision += 1
        revision = self._revision
        self._last_kind = kind
        self._clearing = kind == "write" and ticket is None
        captured = ticket.copy() if ticket is not None else None

        def work(_stop: object) -> None:
            # Once disk I/O starts, finish this atomic operation. A newer
            # clear/write runs after it, even when the old GUI reply is stale.
            result: dict[str, str | int] | None = captured
            success = False
            try:
                if kind == "read":
                    value = read()
                    result = dict(value) if value is not None else None
                    success = True
                else:
                    success = save(captured) if captured is not None else clear()
            except Exception:
                log.exception("Файловая операция билета перехода не завершена")
            self._finished.emit(revision, kind, result, success)

        self._jobs.submit(work)
        return revision

    @Slot(int, str, object, bool)
    def _on_finished(
        self, revision: int, kind: str, ticket: dict[str, str | int] | None, success: bool,
    ) -> None:
        if success:
            self._snapshot = ticket.copy() if ticket is not None else None
        self._ack_revision, self._ack_saved = revision, success
        if revision != self._revision or self._closing:
            return
        if kind == "read":
            self.loaded.emit(ticket if success else None)
        else:
            self.written.emit(revision, success)

    def publish_wait(
        self, ticket: dict[str, str | int], *, cancelled: Callable[[], bool],
        retain: AbstractContextManager[None],
    ) -> bool:
        """Await durable ACK with Qt alive, retaining the copy past any timeout."""
        self._release_retention()
        if self._closing or self._retention is not None or cancelled():
            return False
        retain.__enter__()
        self._retention = retain
        revision = self.publish(ticket)
        self._retention_timer.start()
        loop = QEventLoop()
        timer = QTimer()
        timer.setInterval(20)
        deadline = time.monotonic() + FILE_ACK_LIMIT_MS / 1000
        saved = False

        def check() -> None:
            nonlocal saved
            if self._closing or cancelled() or revision != self._revision:
                loop.quit()
            elif self._ack_revision == revision:
                saved = self._ack_saved
                loop.quit()
            elif time.monotonic() >= deadline:
                log.warning("Билет перехода не подтвердил запись до предела ожидания")
                loop.quit()

        timer.timeout.connect(check)
        timer.start()
        try:
            loop.exec()
        finally:
            timer.stop()
        return saved and not cancelled() and not self._closing and revision == self._revision

    @Slot()
    def _release_retention(self) -> None:
        if self._jobs.idle:
            retained, self._retention = self._retention, None
            if retained is not None:
                retained.__exit__(None, None, None)
            self._retention_timer.stop()

    def begin_shutdown(self, *, discard_pending: bool = False) -> None:
        if self._closing:
            return
        if discard_pending:
            self._submit("write", None)
        self._closing = True
        # Do not LatestJob.shutdown(): it would drop the accepted latest clear.
