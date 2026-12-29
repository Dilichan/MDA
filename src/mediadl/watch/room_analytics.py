"""Optional analytics/v1 transport with separate consent and bounded retries."""

from __future__ import annotations

import copy
import json
import logging
import secrets
import time
from collections import deque
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit, urlunsplit

from PySide6.QtCore import QByteArray, QObject, QTimer, QUrl, Signal
from PySide6.QtNetwork import QNetworkReply, QNetworkRequest

from mediadl.core.room_statistics import valid_room_summary as _summary_valid
from mediadl.core.viewing_history import hexadecimal
from mediadl.services.qt_network import Http1NetworkAccessManager
from mediadl.watch import qt_pinning

log = logging.getLogger(__name__)
MAX_REPLY = 64 * 1024
MAX_QUEUE = 32
MAX_QUEUED_BYTES = 256 * 1024
REQUEST_DEADLINE_SECONDS = 30


@dataclass
class _Request:
    endpoint: str
    payload: dict[str, Any] | None
    raw: bytes
    deadline: float
    attempt: int = 0
    sequenced: bool = False


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    value: dict[str, Any] = {}
    for key, item in pairs:
        if key in value:
            raise ValueError("duplicate_json_key")
        value[key] = item
    return value


def _invalid_constant(_value: str) -> Any:
    raise ValueError("nonfinite_json")


class RoomAnalytics(QObject):
    changed = Signal(dict)
    operationFinished = Signal(dict)

    def __init__(self, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._manager = Http1NetworkAccessManager(self)
        self._manager.sslErrors.connect(self._ssl_errors)
        self._reply: QNetworkReply | None = None
        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.timeout.connect(self._timeout)
        self._summary_timer = QTimer(self)
        self._summary_timer.setInterval(30_000)
        self._summary_timer.timeout.connect(self._refresh)
        self._queue: deque[_Request] = deque()
        self._current: _Request | None = None
        self._bytes = bytearray()
        self._generation = 0
        self._finishing: set[int] = set()
        self._failure = ""
        self._consent_sequence = 0
        self._base = ""
        self._token = ""
        self._fingerprint = ""
        self._desired_consent = False
        self._pseudonym = ""
        self._consented = False
        self._available = False
        self._operation_scope = ""
        self._operation_stream = ""
        self._operation_sequence = 0
        self._operation_blocked = False
        self._snapshot: dict[str, Any] = {"schema": 1, "state": "unavailable",
            "reason": "not_connected", "consent": False, "consent_confirmed": False}

    @property
    def snapshot(self) -> dict[str, Any]:
        return copy.deepcopy(self._snapshot)

    @property
    def available(self) -> bool:
        return self._available

    @property
    def consent_confirmed(self) -> bool:
        return self._available and self._consented

    @property
    def operations_supported(self) -> bool:
        return bool(self._operation_scope)

    def _publish(self, **values: Any) -> None:
        self._snapshot.update(values)
        self.changed.emit(self.snapshot)

    def configure(self, url: str, token: str, fingerprint: str) -> None:
        self.reset("probing")
        parts = urlsplit(url)
        if (parts.scheme not in {"ws", "wss"} or not parts.hostname
                or parts.username or parts.password or parts.query or parts.fragment or not token):
            self._publish(reason="invalid_server_url")
            return
        path = parts.path.rstrip("/")
        if path.endswith("/ws"):
            path = path[:-3]
        self._base = urlunsplit(({"ws": "http", "wss": "https"}.get(parts.scheme, ""),
                                 parts.netloc, path + "/analytics/v1", "", ""))
        self._token = token
        self._fingerprint = fingerprint
        self._manager.clearAccessCache()
        self._enqueue("", None)

    def reset(self, reason: str = "not_connected") -> None:
        self._generation += 1
        self._available = False
        self._operation_scope = ""
        self._operation_stream = ""
        self._operation_sequence = 0
        self._operation_blocked = False
        self._consented = False
        self._timer.stop()
        self._summary_timer.stop()
        self._queue.clear()
        reply, self._reply = self._reply, None
        self._current = None
        if reply is not None:
            reply.abort()
            reply.deleteLater()
        self._token = ""
        self._base = ""
        self._snapshot = {"schema": 1, "state": "unavailable", "reason": reason,
                          "consent": self._desired_consent, "consent_confirmed": False}
        self.changed.emit(self.snapshot)

    def set_consent(self, enabled: bool, pseudonym: str = "") -> None:
        self._desired_consent = bool(enabled)
        self._pseudonym = pseudonym[:64] if enabled else ""
        self._consented = False
        self._summary_timer.stop()
        self._queue = deque(item for item in self._queue
                            if item.endpoint not in {"/intervals", "/summary", "/consent"})
        if (not enabled and self._current
                and self._current.endpoint in {"/intervals", "/summary", "/consent"}):
            reply, self._reply = self._reply, None
            self._current = None
            self._timer.stop()
            if reply is not None:
                reply.abort()
                reply.deleteLater()
        generation = self._generation
        self._publish(consent=self._desired_consent, consent_confirmed=False)
        if generation == self._generation and self._available:
            self._send_consent()

    def _send_consent(self) -> None:
        self._consent_sequence += 1
        self._enqueue("/consent", {"schema": 1, "enabled": self._desired_consent,
            "pseudonym": self._pseudonym, "generation": self._consent_sequence}, priority=True)

    def interval(self, value: dict[str, Any]) -> bool:
        if not self._available or not self._consented:
            return False
        if not isinstance(value, dict):
            return False
        allowed = {"id", "source_revision", "playback_revision", "start_ms", "end_ms",
            "uncertainty_ms", "media_start", "media_end", "duration_seconds", "final",
            "sync_observed_ms", "sync_in_budget_ms", "rebuffer_ms"}
        if set(value) - allowed:
            return False
        report = dict(value)
        report.setdefault("id", secrets.token_hex(16))
        return self._enqueue("/intervals", {"schema": 1, "intervals": [report]})

    def operation(self, command: dict[str, Any], revision: int, origin: str = "button") -> bool:
        if not self._available or not self.operations_supported or self._operation_blocked:
            return False
        return self._enqueue("/operation", {"schema": 1, "id": secrets.token_hex(16),
            "scope": self._operation_scope, "stream": self._operation_stream,
            # Reserve the maximum encoded size; assign the actual sequence
            # only on first dispatch, so expired unsent commands leave no gap.
            "sequence": 2**53 - 1,
            "source_revision": revision, "origin": origin, "command": command})

    def _enqueue(self, endpoint: str, payload: dict[str, Any] | None, *, priority: bool = False) -> bool:
        try:
            raw = json.dumps(payload, separators=(",", ":"), allow_nan=False).encode() if payload is not None else b""
            frozen = json.loads(raw) if payload is not None else None
            size = len(raw)
            queued = sum(len(item.raw) for item in self._queue)
            if self._current:
                queued += len(self._current.raw)
        except (TypeError, ValueError, RecursionError):
            self._publish(last_error="invalid_request")
            return False
        if size > 32 * 1024:
            self._publish(last_error="request_too_large")
            return False
        limit = MAX_QUEUE if endpoint == "/operation" else MAX_QUEUE - 4
        byte_limit = MAX_QUEUED_BYTES if endpoint == "/operation" else MAX_QUEUED_BYTES - 32 * 1024
        if len(self._queue) + int(self._current is not None) >= limit or queued + size > byte_limit:
            self._publish(queue_dropped=int(self._snapshot.get("queue_dropped", 0)) + 1)
            return False
        item = _Request(endpoint, frozen, raw, time.monotonic() + REQUEST_DEADLINE_SECONDS)
        if endpoint == "/operation":
            # Commands retain their own FIFO, but never wait behind an
            # optional summary/interval HTTP timeout. Aborting telemetry is
            # safe: its immutable receipt ID is retried, never regenerated.
            index = next((index for index, waiting in enumerate(self._queue)
                          if waiting.endpoint != "/operation"), len(self._queue))
            self._queue.insert(index, item)
            self._preempt_observation()
        elif priority:
            self._queue.appendleft(item)
        else:
            self._queue.append(item)
        self._next()
        return True

    def _preempt_observation(self) -> None:
        current, reply = self._current, self._reply
        if current is None or current.endpoint not in {"/summary", "/intervals"} or reply is None:
            return
        self._timer.stop()
        self._reply = None
        self._current = None
        discarded = current.attempt >= 2
        generation = self._generation
        if not discarded:
            current.attempt += 1
            self._queue.append(current)
        # Detach before abort: QNetworkReply may emit finished synchronously.
        # That callback must not finish the command about to take this slot.
        reply.abort()
        reply.deleteLater()
        if discarded and generation == self._generation:
            self._publish(last_error="observation_preempted",
                queue_dropped=int(self._snapshot.get("queue_dropped", 0)) + 1)

    def _next(self) -> None:
        if self._reply is not None or not self._queue or not self._base or not self._token:
            return
        while self._queue and self._queue[0].deadline <= time.monotonic():
            expired = self._queue.popleft()
            if expired.endpoint == "/operation" and expired.payload:
                if expired.sequenced:
                    self._fail_operation_stream(expired.payload["id"], "deadline")
                    return
                self.operationFinished.emit({"schema": 1, "id": expired.payload["id"],
                    "outcome": "rejected", "reason": "deadline"})
        if self._reply is not None or not self._queue or not self._base or not self._token:
            return
        self._current = self._queue.popleft()
        endpoint, payload = self._current.endpoint, self._current.payload
        if endpoint == "/operation" and payload is not None:
            if self._operation_blocked:
                self._current = None
                return
            if not self._current.sequenced:
                if self._operation_sequence >= 2**53 - 1:
                    self._current = None
                    self._fail_operation_stream(payload["id"], "sequence_exhausted")
                    return
                self._operation_sequence += 1
                payload["sequence"] = self._operation_sequence
                self._current.raw = json.dumps(payload, separators=(",", ":"), allow_nan=False).encode()
                self._current.sequenced = True
        request = QNetworkRequest(QUrl(self._base + endpoint))
        request.setAttribute(QNetworkRequest.Attribute.RedirectPolicyAttribute,
                             QNetworkRequest.RedirectPolicy.ManualRedirectPolicy)
        request.setTransferTimeout(10_000)
        request.setRawHeader(QByteArray(b"Authorization"), QByteArray(("Bearer " + self._token).encode()))
        request.setHeader(QNetworkRequest.KnownHeaders.ContentTypeHeader, "application/json")
        self._bytes = bytearray()
        self._failure = ""
        if payload is None:
            reply = self._manager.get(request)
        else:
            reply = self._manager.post(request, QByteArray(self._current.raw))
        reply.setReadBufferSize(MAX_REPLY + 1)
        self._reply = reply
        generation = self._generation
        reply.readyRead.connect(lambda: self._read(reply, generation))
        reply.encrypted.connect(lambda: self._encrypted(reply, generation))
        reply.finished.connect(lambda: self._finished(reply, generation))
        self._timer.start(max(1, min(10_000, int((self._current.deadline - time.monotonic()) * 1000))))

    def _encrypted(self, reply: QNetworkReply, generation: int) -> None:
        if generation != self._generation or reply is not self._reply:
            return
        if self._fingerprint and not qt_pinning.peer_trusted(reply.sslConfiguration(), self._fingerprint):
            self._failure = "certificate_mismatch"
            reply.abort()

    def _fail_operation_stream(self, identity: str, reason: str) -> None:
        """An unknown outcome seals this lease; never replay via core fallback."""
        self._operation_blocked = True
        self._queue = deque(item for item in self._queue if item.endpoint != "/operation")
        self.operationFinished.emit({"schema": 1, "id": identity,
            "outcome": "indeterminate", "reason": reason, "reconnect_required": True})

    def _ssl_errors(self, reply: QNetworkReply, errors: list) -> None:
        if reply is not self._reply:
            return
        if self._fingerprint and qt_pinning.peer_trusted(reply.sslConfiguration(), self._fingerprint):
            reply.ignoreSslErrors(errors)

    def _read(self, reply: QNetworkReply, generation: int) -> None:
        if generation != self._generation or reply is not self._reply:
            return
        self._bytes.extend(bytes(reply.read(MAX_REPLY + 1 - len(self._bytes)).data()))
        if len(self._bytes) > MAX_REPLY or reply.bytesAvailable() > MAX_REPLY - len(self._bytes):
            self._failure = "reply_too_large"
            reply.abort()

    def _timeout(self) -> None:
        if self._reply is not None:
            self._reply.abort()

    def _finished(self, reply: QNetworkReply, generation: int) -> None:
        marker = id(reply)
        if marker in self._finishing:
            return
        self._finishing.add(marker)
        try:
            self._finish_reply(reply, generation)
        finally:
            self._finishing.discard(marker)

    def _finish_reply(self, reply: QNetworkReply, generation: int) -> None:
        if generation != self._generation or reply is not self._reply:
            return
        self._timer.stop()
        self._read(reply, generation)
        if generation != self._generation or reply is not self._reply:
            return
        self._reply = None
        current, self._current = self._current, None
        status = reply.attribute(QNetworkRequest.Attribute.HttpStatusCodeAttribute)
        trusted = (not self._fingerprint or qt_pinning.peer_trusted(reply.sslConfiguration(), self._fingerprint))
        error = reply.error()
        reply.deleteLater()
        if current is None:
            return
        endpoint, payload, attempt = current.endpoint, current.payload, current.attempt
        try:
            data = json.loads(self._bytes, object_pairs_hook=_unique_object,
                parse_constant=_invalid_constant) if len(self._bytes) <= MAX_REPLY else None
        except (ValueError, UnicodeDecodeError, RecursionError):
            data = None
        valid = (trusted and not self._failure and error == QNetworkReply.NetworkError.NoError
                 and isinstance(data, dict) and type(data.get("schema")) is int and data["schema"] == 1)
        data = data if isinstance(data, dict) else {}
        if endpoint in {"/summary", "/intervals"}:
            valid = valid and _summary_valid(data)
        elif endpoint == "/operation":
            valid = (valid and payload is not None and data.get("id") == payload["id"]
                and type(data.get("sequence")) is int and data["sequence"] == payload["sequence"]
                and type(data.get("next_sequence")) is int
                and data.get("outcome") in {"accepted", "no_change", "rejected", "conflict", "indeterminate"})
        if endpoint == "":
            self._available = bool(valid and status == 200 and data.get("capability") == "analytics/v1")
            sequenced = (self._available and data.get("operation_schema") == "sequenced/v1"
                and data.get("delivery") == "lease_at_most_once" and hexadecimal(data.get("operation_scope"), 32))
            self._operation_scope = data["operation_scope"] if sequenced else ""
            self._operation_stream = secrets.token_hex(16) if sequenced else ""
            self._publish(state="available" if self._available else "unavailable",
                reason="" if self._available else "server_upgrade_required" if status == 404 else "capability_unavailable",
                operation_delivery="lease_at_most_once" if sequenced else "core23_without_dedup")
            if generation == self._generation and self._available:
                self._send_consent()
        elif valid and status == 200:
            if endpoint == "/consent":
                self._consented = (data.get("enabled") is True and self._desired_consent
                                   and data.get("generation") == self._consent_sequence)
                self._publish(consent_confirmed=self._consented)
                if generation != self._generation:
                    return
                if self._consented:
                    self._summary_timer.start()
                    self._enqueue("/summary", None)
            elif endpoint in {"/intervals", "/summary"} and self._desired_consent and self._consented:
                if (self._snapshot.get("scope_id") == data["scope_id"]
                        and self._snapshot.get("server_id") == data["server_id"]
                        and self._snapshot.get("sequence", -1) > data["sequence"]):
                    self._next()
                    return
                self._snapshot.update(data)
                self._publish(consent=True)
            elif endpoint == "/operation":
                assert payload is not None
                if (data["outcome"] in {"indeterminate", "conflict"}
                        or data["next_sequence"] != payload["sequence"] + 1):
                    self._fail_operation_stream(payload["id"], "sequence_or_outcome_unknown")
                    return
                self.operationFinished.emit(copy.deepcopy(data))
                if generation != self._generation:
                    return
                self._publish(last_operation=data)
                if self._consented:
                    self._enqueue("/summary", None)
        elif (trusted and endpoint in {"/operation", "/intervals"} and attempt < 2
              and not self._failure and current.deadline > time.monotonic()
              and (status is None or status in {429, 503}) and error != QNetworkReply.NetworkError.SslHandshakeFailedError):
            # The stable operation/interval id is retained through a lost ACK.
            current.attempt += 1
            self._queue.appendleft(current)
        else:
            self._publish(last_error="request_rejected" if status else "network_unavailable")
            if generation == self._generation and endpoint == "/operation" and payload:
                self._fail_operation_stream(payload["id"], "request_failed")
                return
        if generation == self._generation:
            self._next()

    def _refresh(self) -> None:
        if self._available and self._consented and not self._queue and self._reply is None:
            self._enqueue("/summary", None)
