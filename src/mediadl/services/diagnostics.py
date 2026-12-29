"""Диагностика с согласием на конкретный сервер и ограниченной очередью.

Сбор выключен по умолчанию. При DEBUG выбранному серверу создаются
ограниченные снимки журнала независимо от входа в комнату. Действия хранятся
только в памяти и называются заранее заданными кодами, без ссылок, имён
файлов и текста ввода. При ошибке
очищенный пакет попадает в отдельный каталог; сервер A никогда не получает
пакет, подготовленный для B. Удаление возможно только после ответа с тем же id.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import sys
import tempfile
import threading
import time
import uuid
import weakref
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from mediadl import BUILD_NUMBER, __version__
from mediadl.services import cleanup
from mediadl.utils import paths, processes
from mediadl.utils.logging import sanitize
from mediadl.watch import pinned_http, protocol

log = logging.getLogger(__name__)
_SESSION_ID = uuid.uuid4().hex[:12]
_OUTBOX_PRIVACY_VERSION = 1
# Previous tails could start each file section in the middle of a secret's
# identifying prefix. Its first physical line cannot safely be recovered.
_LEGACY_LOG_FRAGMENT = re.compile(
    r"(\[(?:mda|player|launch|crash)\.log\]\r?\n)[^\r\n]*(?:\r?\n|$)"
)

# Во время многочасового просмотра отправка ждёт окончания комнаты. При
# трёхминутном шаге 60 снимков удерживают до трёх часов истории, оставаясь
# меньше обычной ротации mda.log.
MAX_PENDING_REPORTS = 60
MAX_PENDING_BYTES = 6 * 1024 * 1024
MAX_PACKET_BYTES = 128 * 1024
MAX_LOG_TAIL_BYTES = 80 * 1024
DEBUG_SNAPSHOT_INTERVAL_SECONDS = 180.0
DEBUG_ERROR_MIN_INTERVAL_SECONDS = 30.0
DEBUG_SNAPSHOT_MARKER = "debug-snapshot"
MAX_FLUSH_REPORTS = 4
BACKLOG_BATCH_PAUSE_SECONDS = 10.0
# A filled server or an expired token must not receive the same packet on
# every minute-long pulse. These waits only defer the network attempt; the
# disk queue keeps the original packet id across sleep and process restarts.
QUOTA_RETRY_SECONDS = 30 * 60
AUTH_RETRY_SECONDS = 15 * 60
NETWORK_RETRY_SECONDS = 60
SNAPSHOT_CLOSE_TIMEOUT_SECONDS = 1.0
SAFE_ACTIONS = frozenset({
    "navigate.home", "navigate.download", "navigate.watch", "navigate.servers",
    "watch.play", "watch.pause", "watch.seek", "watch.join", "watch.leave",
    "server.select", "download.start", "download.cancel",
})

_actions: deque[str] = deque(maxlen=20)
_actions_lock = threading.Lock()


def record_action(action: str) -> None:
    """Запомнить только безопасный код действия, без пользовательских данных."""
    if action in SAFE_ACTIONS:
        with _actions_lock:
            _actions.append(action)


def recent_actions() -> list[str]:
    with _actions_lock:
        return list(_actions)


@dataclass(frozen=True, slots=True)
class Destination:
    server_id: str
    url: str
    fingerprint: str
    token: str = ""
    consent: bool = False
    connected: bool = False
    in_room: bool = False
    debug_logs: bool = False

    @property
    def ready(self) -> bool:
        return bool(
            self.consent and self.connected and self.token
            and self.url.startswith("wss://")
        )


def _log_tail() -> str:
    """Последние байты только нужных журналов, с общим пределом."""
    timezone_offset = datetime.now().astimezone().strftime("%z")
    header = (
        f"MDA-SNAPSHOT v1 utc={datetime.now(UTC).isoformat(timespec='milliseconds')} "
        f"session={_SESSION_ID} tz={timezone_offset[:3]}:{timezone_offset[3:]}"
    )
    pieces: list[str] = [header]
    budget = MAX_LOG_TAIL_BYTES - len(header.encode("utf-8")) - 1
    for name, allowance in (("mda.log", 40 * 1024), ("player.log", 32 * 1024),
                            ("launch.log", 4 * 1024), ("crash.log", 4 * 1024)):
        if budget <= 0:
            break
        file = paths.logs_dir() / name
        try:
            with file.open("rb") as stream:
                stream.seek(0, os.SEEK_END)
                offset = max(0, stream.tell() - min(budget, allowance))
                stream.seek(offset)
                chunk = stream.read(min(budget, allowance))
                if offset:
                    # Never export a secret whose identifying prefix was
                    # clipped by the byte budget at the start of the tail.
                    chunk = chunk.partition(b"\n")[2]
        except OSError:
            continue
        if not chunk:
            continue
        piece = sanitize(chunk.decode("utf-8", "replace"))
        pieces.append(f"[{name}]\n{piece}")
        budget -= len(chunk)
    return "\n".join(pieces)


class DiagnosticOutbox:
    """Локальная очередь с атомарной записью и ограничением объёма."""

    def __init__(self, root: Path | None = None) -> None:
        self.root = root or (paths.app_data_dir() / "diagnostics" / "pending")
        self._lock = threading.RLock()
        self._prune_parts()

    def _prune_parts(self) -> None:
        for path in self.root.glob(".report-*.part"):
            match = re.fullmatch(r"\.report-([0-9]+)-[a-z0-9_-]+\.part", path.name)
            if (match and not path.is_symlink() and path.is_file()
                    and not processes.process_alive(int(match[1]))):
                try:
                    path.unlink(missing_ok=True)
                except OSError as exc:
                    log.debug("Не убран незавершённый пакет диагностики: %s", type(exc).__name__)

    def enqueue(
        self, destination: Destination, error: str, traceback: str = "", *,
        report_id: str = "", cancelled: Callable[[], bool] = lambda: False,
    ) -> str:
        if not destination.consent or not destination.server_id or cancelled():
            return ""
        report_id = report_id or uuid.uuid4().hex
        if re.fullmatch(r"[a-f0-9]{32}", report_id) is None:
            raise ValueError("Invalid diagnostic report id")
        payload: dict[str, Any] = {
            "id": report_id,
            "protocol": protocol.PROTOCOL_VERSION,
            "app_version": __version__,
            "build": str(BUILD_NUMBER),
            "platform": sys.platform,
            "error": sanitize(error[:2048]),
            "traceback": sanitize(traceback[:16 * 1024]),
            "log_tail": _log_tail(),
            "actions": recent_actions(),
        }
        packet = {
            "privacy_version": _OUTBOX_PRIVACY_VERSION,
            "server_id": destination.server_id,
            "url": destination.url,
            "fingerprint": destination.fingerprint,
            "payload": payload,
        }
        encoded = json.dumps(packet, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        if len(encoded) > MAX_PACKET_BYTES:
            payload["log_tail"] = payload["log_tail"].split("\n", 1)[0]
            encoded = json.dumps(packet, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        if len(encoded) > MAX_PACKET_BYTES:
            return ""
        with self._lock:
            if cancelled():
                return ""
            self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
            self._prune_parts()
            if os.name != "nt":
                self.root.chmod(0o700)
            temporary: Path | None = None
            try:
                with tempfile.NamedTemporaryFile(
                    mode="wb", dir=self.root, prefix=cleanup.own_name(".report-"), suffix=".part",
                    delete=False,
                ) as stream:
                    temporary = Path(stream.name)
                    stream.write(encoded)
                    stream.flush()
                    os.fsync(stream.fileno())
                if cancelled():
                    return ""
                self._stamp_after_newest(temporary)
                published = self.root / f"{report_id}.json"
                temporary.replace(published)
                # Revocation does not wait for filesystem I/O in the GUI.
                # A race with replace must neither acknowledge nor retain
                # a cancelled packet; sender eligibility is revoked first.
                if cancelled():
                    published.unlink(missing_ok=True)
                    return ""
                self._trim()
            finally:
                if temporary is not None:
                    temporary.unlink(missing_ok=True)
        return report_id

    def _stamp_after_newest(self, path: Path) -> None:
        """Сделать новый пакет строго новее прежних по времени изменения.

        Порядок очереди — время изменения файла. Linux ставит его по грубому
        таймеру с шагом в миллисекунды, и пакеты, записанные подряд,
        получали одну отметку: «старые первыми» при отправке и вытеснении
        становилось случайным. Шаг удваивается, пока файловая система не
        сохранит отметку новее: её точность бывает от наносекунд до 2 с.
        """
        newest = max((item.stat().st_mtime_ns for item in self.root.glob("*.json")), default=-1)
        own = path.stat().st_mtime_ns
        step = 1_000_000
        while own <= newest and step <= 4_000_000_000:
            os.utime(path, ns=(newest + step, newest + step))
            own = path.stat().st_mtime_ns
            step *= 2

    def _trim(self) -> None:
        files = sorted(self.root.glob("*.json"), key=lambda path: path.stat().st_mtime_ns)
        total = sum(path.stat().st_size for path in files)
        dropped = 0
        while len(files) > 1 and (
            len(files) > MAX_PENDING_REPORTS or total > MAX_PENDING_BYTES
        ):
            oldest = files.pop(0)
            total -= oldest.stat().st_size
            oldest.unlink(missing_ok=True)
            dropped += 1
        if dropped:
            log.warning("Локальная очередь диагностики переполнена: удалено старых пакетов %s", dropped)

    def pending(self, destination: Destination) -> list[tuple[Path, dict[str, Any]]]:
        with self._lock:
            self._prune_parts()
            found: list[tuple[Path, dict[str, Any]]] = []
            if not self.root.is_dir():
                return found
            for path in sorted(self.root.glob("*.json"), key=lambda item: item.stat().st_mtime_ns):
                try:
                    packet = json.loads(path.read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    continue
                if (
                    isinstance(packet, dict)
                    and packet.get("server_id") == destination.server_id
                    and packet.get("url") == destination.url
                    and packet.get("fingerprint") == destination.fingerprint
                    and isinstance(packet.get("payload"), dict)
                ):
                    payload = dict(packet["payload"])
                    cleaned = {
                        key: sanitize(
                            _LEGACY_LOG_FRAGMENT.sub(r"\1", value)
                            if key == "log_tail"
                            and packet.get("privacy_version") != _OUTBOX_PRIVACY_VERSION
                            else value
                        ) for key, value in payload.items()
                        if key in {"error", "traceback", "log_tail"} and isinstance(value, str)
                    }
                    if any(payload[key] != value for key, value in cleaned.items()):
                        payload.update(cleaned)
                        # Old queued packets must be cleaned too. A changed
                        # body needs a stable new id: its former body may have
                        # reached the server before the ACK was lost.
                        payload["id"] = hashlib.sha256(json.dumps(
                            payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
                        ).encode("utf-8")).hexdigest()[:32]
                    found.append((path, payload))
            return found

    def remove(self, path: Path) -> None:
        with self._lock:
            if path.parent == self.root and path.suffix == ".json":
                path.unlink(missing_ok=True)

    def discard(self, server_id: str) -> None:
        with self._lock:
            if not self.root.is_dir():
                return
            for path in self.root.glob("*.json"):
                try:
                    packet = json.loads(path.read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    continue
                if isinstance(packet, dict) and packet.get("server_id") == server_id:
                    path.unlink(missing_ok=True)


class DiagnosticSender:
    """Отправка одного снимка назначения; новый сервер не наследует очередь."""

    def __init__(
        self, outbox: DiagnosticOutbox,
        post: Callable[[str, str, str, dict, Callable[[], bool]], str] = pinned_http.post_diagnostics,
    ) -> None:
        self.outbox = outbox
        self.post = post
        self._lock = threading.Lock()
        self._target: tuple[str, str, str] | None = None
        self._retry_reason = ""
        self._retry_token = ""
        self._retry_failures = 0
        self._retry_until = 0.0

    def _clear_retry(self) -> None:
        self._retry_reason = ""
        self._retry_token = ""
        self._retry_failures = 0
        self._retry_until = 0.0

    def _defer(self, destination: Destination, error: Exception) -> None:
        if isinstance(error, pinned_http.DiagnosticHTTPError):
            status = error.status
            if status == 507:
                reason, first, maximum = "HTTP 507", QUOTA_RETRY_SECONDS, 4 * 60 * 60
            elif status == 401:
                reason, first, maximum = "HTTP 401", AUTH_RETRY_SECONDS, 4 * 60 * 60
            elif status == 429:
                reason, first, maximum = "HTTP 429", 5 * 60, 30 * 60
            elif 400 <= status < 500:
                reason, first, maximum = f"HTTP {status}", 60 * 60, 4 * 60 * 60
            elif 500 <= status < 600:
                reason, first, maximum = f"HTTP {status}", 5 * 60, 60 * 60
            else:
                reason, first, maximum = f"HTTP {status}", NETWORK_RETRY_SECONDS, 15 * 60
        else:
            reason, first, maximum = type(error).__name__, NETWORK_RETRY_SECONDS, 15 * 60
        if reason != self._retry_reason:
            self._retry_failures = 0
        self._retry_reason = reason
        self._retry_token = destination.token
        self._retry_failures += 1
        delay = min(maximum, first * (2 ** min(self._retry_failures - 1, 8)))
        self._retry_until = time.monotonic() + delay
        log.warning("Отправка диагностики отложена после %s на %s с", reason, delay)

    def flush(
        self, destination: Destination,
        allowed: Callable[[], bool] = lambda: True,
        on_delivered: Callable[[str], None] | None = None,
        *, current: Callable[[], bool] = lambda: True,
    ) -> int:
        """Traffic eligibility gates starts; ownership fences late ACKs."""
        if not destination.ready:
            return 0
        with self._lock:
            target = (destination.server_id, destination.url, destination.fingerprint)
            if target != self._target:
                self._target = target
                self._clear_retry()
            elif self._retry_reason == "HTTP 401" and destination.token != self._retry_token:
                # An upload token belongs to one live WebSocket peer. A new
                # WELCOME gives the queued packet an immediate fresh chance.
                self._clear_retry()
            if time.monotonic() < self._retry_until:
                return 0
            sent = 0
            for path, payload in self.outbox.pending(destination)[:MAX_FLUSH_REPORTS]:
                if not allowed() or not current():
                    break
                try:
                    acknowledgement = self.post(
                        destination.url, destination.fingerprint, destination.token, payload,
                        lambda: not current(),
                    )
                except Exception as exc:
                    # Never log the exception text: transport errors can
                    # carry the URL, authorization header or server body.
                    if current():
                        self._defer(destination, exc)
                    break
                if not current():
                    # The HTTP operation may finish after close, revocation,
                    # or a new binding. Retain this ID for a future retry;
                    # no late acknowledgement may update a closed UI.
                    break
                if acknowledgement != payload.get("id"):
                    log.warning("Отправка диагностики отложена: неверное подтверждение")
                    break
                self.outbox.remove(path)
                self._clear_retry()
                sent += 1
                if on_delivered is not None and current():
                    try:
                        on_delivered(str(payload["id"]))
                    except Exception:
                        # Подтверждение уже принято: ошибка UI не задерживает очередь.
                        log.debug("Интерфейс не принял подтверждение диагностики")
        if sent:
            log.info("Доставлено диагностических пакетов: %s", sent)
        return sent


class _ErrorCapture(logging.Handler):
    def __init__(self, owner: DiagnosticReporter) -> None:
        super().__init__(logging.ERROR)
        self._owner = owner

    def emit(self, record: logging.LogRecord) -> None:
        try:
            trace = record.exc_text or (
                logging.Formatter().formatException(record.exc_info)
                if record.exc_info else ""
            )
            self._owner.capture(record.getMessage(), trace)
        except Exception:
            # Ошибка диагностики не должна породить рекурсивную ошибку журнала.
            pass


@dataclass(slots=True)
class _SnapshotRequest:
    destination: Destination
    report_id: str
    error: str
    traceback: str
    stopped: threading.Event
    notified: bool = False


class DiagnosticReporter:
    """Сохранять и передавать отчёты выбранному серверу без входа в комнату."""

    def __init__(
        self, binding: Callable[[], Destination | None],
        outbox: DiagnosticOutbox | None = None,
        sender: DiagnosticSender | None = None,
    ) -> None:
        self._binding = binding
        self.outbox = outbox or DiagnosticOutbox()
        self.sender = sender or DiagnosticSender(self.outbox)
        self._lock = threading.Lock()
        self._destination: Destination | None = None
        self._generation = 0
        self._busy = False
        self._again = False
        self._alive = True
        # Колбэк читает только потокобезопасный снимок занятости. Qt-объекты
        # из отправляющего потока трогать нельзя.
        self._send_allowed: Callable[[], bool] = lambda: True
        self._on_delivered: Callable[[str], None] | None = None
        self._on_saved: Callable[[str, bool], None] | None = None
        self._snapshot_worker: threading.Thread | None = None
        self._threads: weakref.WeakSet[threading.Thread] = weakref.WeakSet()
        self._stopping = threading.Event()
        self._active_snapshot: _SnapshotRequest | None = None
        self._pending_snapshot: _SnapshotRequest | None = None
        self._purges: set[str] = set()
        self._purging: set[str] = set()
        self._failed_purges: set[str] = set()
        self._revoked: set[str] = set()
        self._last_debug_at: float | None = None
        self._last_error_snapshot_at: float | None = None
        self._debug_server: tuple[str, str, str] | None = None
        self._handler = _ErrorCapture(self)
        logging.getLogger().addHandler(self._handler)

    def capture(self, error: str, traceback: str = "") -> str:
        destination = self._binding()
        if destination is None or not destination.consent:
            return ""
        if destination.debug_logs:
            # ERROR уже записан в mda.log. Один снимок содержит его вместе
            # с контекстом и заменяет отдельный ERROR-пакет.
            return self.snapshot_if_due(force=True)
        with self._lock:
            report_id, replaced = self._request_snapshot_locked(destination, error, traceback)
        if replaced is not None:
            self._notify_saved(replaced, False)
        return report_id

    @staticmethod
    def _snapshot_key(destination: Destination) -> tuple[str, str, str, bool]:
        return (
            destination.server_id, destination.url, destination.fingerprint,
            destination.debug_logs,
        )

    def _request_snapshot_locked(
        self, destination: Destination, error: str, traceback: str = "",
    ) -> tuple[str, _SnapshotRequest | None]:
        if (not self._alive or not destination.server_id
                or not destination.consent or destination.server_id in self._revoked
                or destination.server_id in self._purging):
            return "", None
        pending = self._pending_snapshot
        replaced = None
        # Only the newest pending context is needed. Its reserved ID remains
        # stable so repeated manual requests can still track persistence.
        if (pending is not None and not pending.stopped.is_set()
                and self._snapshot_key(pending.destination) == self._snapshot_key(destination)):
            pending.error = error[:2048]
            pending.traceback = traceback[:16 * 1024]
        else:
            if pending is not None:
                pending.stopped.set()
                replaced = pending
            pending = _SnapshotRequest(
                destination, uuid.uuid4().hex, error[:2048], traceback[:16 * 1024],
                threading.Event(),
            )
            self._pending_snapshot = pending
        if not self._start_snapshot_worker_locked():
            self._pending_snapshot = None
            return "", replaced
        return pending.report_id, replaced

    def _notify_saved(self, request: _SnapshotRequest, saved: bool) -> None:
        with self._lock:
            if request.notified or not self._alive:
                return
            request.notified = True
            callback = self._on_saved
        # In particular, a replaced pending request must get its terminal
        # result. Do not call an external/Qt callback under the metadata lock.
        if callback is not None:
            try:
                callback(request.report_id, saved)
            except Exception:
                log.debug("Интерфейс не принял результат сохранения диагностики")

    def _start_snapshot_worker_locked(self) -> bool:
        if self._snapshot_worker is None:
            self._snapshot_worker = threading.Thread(
                target=self._collect, name="mda-diagnostic-snapshot", daemon=True,
            )
            self._threads.add(self._snapshot_worker)
            try:
                self._snapshot_worker.start()
            except RuntimeError as exc:
                self._snapshot_worker = None
                log.warning("Поток сбора диагностики не запущен: %s", type(exc).__name__)
                return False
        return True

    def _collect(self) -> None:
        while True:
            with self._lock:
                purges = self._purges
                self._purges = set()
                request = self._pending_snapshot
                self._pending_snapshot = None
                self._active_snapshot = request
                if not purges and request is None:
                    self._snapshot_worker = None
                    return
            for server_id in purges:
                try:
                    self.outbox.discard(server_id)
                except Exception as exc:
                    log.warning("Очередь диагностики не очищена: %s", type(exc).__name__)
                    with self._lock:
                        self._failed_purges.add(server_id)
                else:
                    with self._lock:
                        self._failed_purges.discard(server_id)
                        if server_id not in self._purges:
                            self._purging.discard(server_id)
            if purges:
                self.snapshot_if_due()
                self.flush_soon()
            if request is None:
                continue
            report_id = ""
            try:
                report_id = self.outbox.enqueue(
                    request.destination, request.error, request.traceback,
                    report_id=request.report_id, cancelled=request.stopped.is_set,
                )
            except Exception as exc:
                log.warning("Снимок диагностики не сохранён: %s", type(exc).__name__)
            with self._lock:
                self._active_snapshot = None
                saved = bool(report_id and not request.stopped.is_set())
            self._notify_saved(request, saved)
            if saved:
                log.debug("Диагностический снимок сохранён в локальной очереди")
                self.flush_soon()

    def snapshot_if_due(
        self, now: float | None = None, *, force: bool = False,
        manual: bool = False,
    ) -> str:
        """Заказать DEBUG-снимок и вернуть зарезервированный id, не факт записи.

        Снимок не требует комнаты или даже живого соединения. Готовность к
        HTTP проверяет отправитель, а очередь переживает сон, разрыв сети,
        выход приложения и смену уровня на INFO.
        """
        moment = time.monotonic() if now is None else now
        with self._lock:
            destination = self._destination
            if not self._alive or destination is None:
                return ""
            if not destination.consent or not destination.debug_logs:
                return ""
            key = (destination.server_id, destination.url, destination.fingerprint)
            if key != self._debug_server:
                self._last_debug_at = None
                self._last_error_snapshot_at = None
                self._debug_server = key
            minimum = (
                DEBUG_ERROR_MIN_INTERVAL_SECONDS if force
                else DEBUG_SNAPSHOT_INTERVAL_SECONDS
            )
            previous = self._last_error_snapshot_at if force else self._last_debug_at
            if not manual and previous is not None and moment - previous < minimum:
                return ""
            report_id, replaced = self._request_snapshot_locked(destination, DEBUG_SNAPSHOT_MARKER)
            if report_id:
                self._last_debug_at = moment
                if force:
                    self._last_error_snapshot_at = moment
        if replaced is not None:
            self._notify_saved(replaced, False)
        return report_id

    def snapshot_now(self) -> str:
        """Заказать ручной снимок; callback подтвердит фактическую запись."""
        return self.snapshot_if_due(manual=True)

    def pulse(self) -> None:
        """Один ограниченный шаг: новый снимок по сроку и повтор очереди."""
        with self._lock:
            # Failed deletion remains ineligible for sending. Retry on the
            # regular pulse, never in a tight loop or in the GUI itself.
            if self._alive and (self._failed_purges or self._purges):
                self._purges.update(self._failed_purges)
                self._failed_purges.clear()
                self._start_snapshot_worker_locked()
        self.snapshot_if_due()
        self.flush_soon()

    def update(self, destination: Destination | None) -> None:
        with self._lock:
            if not self._alive:
                return
            for request in (self._active_snapshot, self._pending_snapshot):
                if request is not None and (
                    destination is None or not destination.consent
                    or self._snapshot_key(request.destination) != self._snapshot_key(destination)
                ):
                    request.stopped.set()
            if destination is not None and destination.consent:
                self._revoked.discard(destination.server_id)
            self._destination = destination
            self._generation += 1
            if destination is None or not destination.debug_logs:
                self._last_debug_at = None
                self._last_error_snapshot_at = None
        self.flush_soon()
        self.snapshot_if_due()

    def revoke(self, server_id: str) -> None:
        with self._lock:
            if not self._alive:
                return
            self._generation += 1
            self._revoked.add(server_id)
            self._purges.add(server_id)
            self._purging.add(server_id)
            for request in (self._active_snapshot, self._pending_snapshot):
                if request is not None and request.destination.server_id == server_id:
                    request.stopped.set()
            if self._debug_server is not None and self._debug_server[0] == server_id:
                self._last_debug_at = None
                self._last_error_snapshot_at = None
                self._debug_server = None
            self._start_snapshot_worker_locked()

    def set_send_allowed(self, allowed: Callable[[], bool]) -> None:
        """Низкий приоритет: запускать отправку лишь когда приложение свободно."""
        with self._lock:
            self._send_allowed = allowed
        self.flush_soon()

    def set_delivery_callback(self, callback: Callable[[str], None]) -> None:
        """Сообщать об id лишь после ответа сервера и удаления из очереди."""
        with self._lock:
            self._on_delivered = callback

    def set_save_callback(self, callback: Callable[[str, bool], None]) -> None:
        """Подтвердить публикацию после fsync, отдельно от сетевой доставки."""
        with self._lock:
            self._on_saved = callback

    def flush_soon(self) -> None:
        with self._lock:
            if (
                not self._alive or self._destination is None
                or self._destination.server_id in self._revoked
                or self._destination.server_id in self._purging
                or not self._destination.ready or not self._send_allowed()
            ):
                return
            if self._busy:
                self._again = True
                return
            self._busy = True
        with self._lock:
            if not self._alive:
                self._busy = False
                return
            worker = threading.Thread(target=self._run, name="mda-diagnostics", daemon=True)
            self._threads.add(worker)
            try:
                worker.start()
            except RuntimeError as exc:
                self._busy = False
                log.warning("Поток отправки диагностики не запущен: %s", type(exc).__name__)

    def _run(self) -> None:
        try:
            while True:
                with self._lock:
                    destination = self._destination
                    generation = self._generation
                    send_allowed = self._send_allowed
                    self._again = False
                if destination is not None:
                    def is_current(
                        generation: int = generation,
                        server_id: str = destination.server_id,
                    ) -> bool:
                        return (
                            self._alive and self._generation == generation
                            and server_id not in self._revoked
                            and server_id not in self._purging
                        )

                    def allowed(
                        current: Callable[[], bool] = is_current,
                        send_allowed: Callable[[], bool] = send_allowed,
                    ) -> bool:
                        return current() and send_allowed()

                    sent = self.sender.flush(
                        destination, allowed=allowed,
                        on_delivered=self._on_delivered,
                        current=is_current,
                    )
                    if (
                        sent == MAX_FLUSH_REPORTS
                        and allowed()
                        and self.outbox.pending(destination)
                    ):
                        # Простой может начаться после долгого просмотра.
                        # Продолжаем очередь малыми порциями без ожидания
                        # минутного pulse и перепроверяем занятость после паузы.
                        self._stopping.wait(BACKLOG_BATCH_PAUSE_SECONDS)
                        if allowed():
                            continue
                with self._lock:
                    if self._again and self._alive:
                        continue
                    self._busy = False
                    return
        except Exception as exc:
            # Диагностика не должна убить поток приложения или застрять в
            # состоянии busy; следующая ошибка/переподключение попробует ещё.
            with self._lock:
                self._busy = False
            log.warning("Диагностический поток остановился: %s", type(exc).__name__)

    @property
    def drained(self) -> bool:
        with self._lock:
            return not self._alive and not any(worker.is_alive() for worker in self._threads)

    def begin_shutdown(self) -> None:
        with self._lock:
            if not self._alive:
                return
            self._alive = False
            self._generation += 1
            self._stopping.set()
        logging.getLogger().removeHandler(self._handler)
        self._handler.close()

    def seal_shutdown(self) -> None:
        self.begin_shutdown()

    def close(self) -> None:
        self.begin_shutdown()
        with self._lock:
            worker = self._snapshot_worker
        # Normal quit may persist already accepted work, but a stuck disk
        # cannot keep the application alive indefinitely.
        if worker is not None and worker is not threading.current_thread():
            worker.join(SNAPSHOT_CLOSE_TIMEOUT_SECONDS)
        with self._lock:
            for request in (self._active_snapshot, self._pending_snapshot):
                if request is not None:
                    request.stopped.set()
