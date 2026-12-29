"""Сервер комнат совместного просмотра.

Сводит несколько клиентов и держит их на одной секунде. Личные видео может
принять во временный дисковый буфер: только текущее и следующее видео
комнаты, с адаптивной квотой, резервом места и автоматической очисткой.

Запуск для разработки:

    python -m app.main --host 127.0.0.1 --port 8080

В бою запускается через systemd за nginx, который держит TLS: см. каталог
``deploy``.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import hashlib
import json
import logging
import os
import re
import secrets
import ssl
import sys
import time
import uuid
import weakref
from collections import defaultdict, deque
from collections.abc import Awaitable, Callable, Coroutine, Sequence
from dataclasses import dataclass
from ipaddress import ip_address, ip_network
from pathlib import Path
from typing import Any

from aiohttp import WSMsgType, web

from app import analytics_api, protocol
from app.diagnostics import (
    MAX_REPORT_BYTES,
    DiagnosticStorage,
    DiagnosticStorageError,
)
from app.media_storage import (
    MEDIA_ROUTE,
    PART_MAX_AGE_SECONDS,
    UPLOAD_CHUNK_BYTES,
    MediaStorage,
    Space,
    StorageError,
    UploadReservation,
    UsageSnapshot,
)
from app.rooms import (
    DISCONNECT_GRACE_SECONDS,
    Peer,
    QueueItem,
    Room,
    RoomError,
    RoomRegistry,
)

log = logging.getLogger("watchsync")
SERVER_EPOCH = secrets.token_hex(8)

# Как часто рассылать сводку «кто на какой секунде».
STATE_BROADCAST_SECONDS = 2.0
# Обычные числовые доклады всех участников объединяются на комнату.
# Готовность, состав и управление этим окном не задерживаются.
DOWNLOAD_PROGRESS_SECONDS = 0.5

# Как часто убирать пустые комнаты.
CLEANUP_SECONDS = 30.0

# Льготные отключения проверяются чаще обычной уборки комнат: хозяин не
# должен оставаться призраком ещё полминуты после окончания grace-периода.
DISCONNECT_SWEEP_SECONDS = 1.0

# Защита от перебора кодов: столько неудачных входов на одно соединение.
# Кодов около трёхсот миллионов, так что десяти попыток на соединение
# достаточно, чтобы перебор перестал иметь смысл.
MAX_FAILED_JOINS = 10

# Ошибка клиента не должна завалить слабый VPS тысячами кадров. Нормальное
# приложение отправляет меньше одного сообщения в секунду; лимит оставляет
# большой запас даже для стрессового перетаскивания полосы.
MESSAGE_RATE_WINDOW_SECONDS = 10.0
MAX_MESSAGES_PER_WINDOW = 200

# Ресурсные пределы WebSocket. До HELLO соединение не занимает Peer/токен и
# обязано представиться быстро; после HELLO один NAT получает щедрый, но
# конечный пул. Глобальный предел страхует VPS от распределённой атаки.
HELLO_TIMEOUT_SECONDS = 10.0
MAX_PENDING_SOCKETS = 64
MAX_PENDING_SOCKETS_PER_IP = 8
MAX_PEERS = 1000
MAX_PEERS_PER_IP = 40
MAX_ROOMS_PER_IP = 20
MAX_FAILED_JOINS_PER_IP_WINDOW = 40
ABUSE_WINDOW_SECONDS = 60.0

# SET_SOURCE запускает тяжёлый resolve на всех клиентах; общий лимит кадров
# слишком велик для этой операции.
ACTION_WINDOW_SECONDS = 10.0
MAX_SOURCE_ACTIONS_PER_WINDOW = 8

# Один не читающий WebSocket не должен останавливать рассылки всей комнаты.
SEND_TIMEOUT_SECONDS = 2.0
MAX_SEND_BUFFER_BYTES = 256 * 1024
SOCKET_CLOSE_TIMEOUT_SECONDS = 0.25

# Медленный кусок PATCH не держит lock загрузки бесконечно: под ним ждут и
# удаление ролика из очереди, и уборка брошенных загрузок. 64 КБ/с
# (~0.5 Мбит/с) оставляет большой запас честным слабым линиям: кусок в 32 МБ
# можно грузить больше десяти минут; отдельный idle timeout ловит соединение,
# которое вовсе замолчало.
UPLOAD_IDLE_TIMEOUT_SECONDS = 30.0
UPLOAD_MIN_BYTES_PER_SECOND = 64 * 1024
UPLOAD_TOTAL_BASE_SECONDS = 120.0

# Полоса места не должна превращать небольшой health-ответ в список из
# тысячи файлов на сервере с сотнями комнат. Ближайшие элементы остаются
# отдельными цветными сегментами, хвост складывается в один.
MAX_STORAGE_BAR_ITEMS = 100

# Публичный health опрашивают приложение и установщик, но каждый обход
# каталога стоит stat на каждый ролик. Короткий кеш делает нормальный UI
# свежим и не позволяет превратить endpoint в генератор дисковой нагрузки.
HEALTH_CACHE_SECONDS = 2.0
HEALTH_RATE_WINDOW_SECONDS = 60.0
MAX_HEALTH_REQUESTS_PER_IP = 120

# Admission отказывает сразу, не создавая очередь ожидающих executor-задач.
# Media имеет отдельный пул: десять участников за NAT могут читать по три
# фрагмента, не занимая слоты управления загрузкой или WebSocket/PING.
MAX_HTTP_REQUESTS = 32
MAX_HTTP_REQUESTS_PER_SOURCE = 16
MAX_MEDIA_READERS = 64
MAX_MEDIA_READERS_PER_SOURCE = 32
MEDIA_SEND_TIMEOUT_SECONDS = 60 * 60.0

DIAGNOSTIC_RATE_WINDOW_SECONDS = 60 * 60.0
# После долгой комнаты клиент может накопить 60 снимков. Разрешаем
# одному устройству выгрузить эту очередь за несколько минут, сохраняя
# общий предел для VPS и запас на новые снимки/ошибки.
MAX_DIAGNOSTICS_PER_PEER = 90
MAX_DIAGNOSTICS_GLOBAL = 300
MAX_DIAGNOSTICS_PER_SOURCE = 240
MAX_DIAGNOSTIC_ATTEMPTS_PER_SOURCE = 360
MAX_DIAGNOSTIC_RATE_KEYS = 2000
DIAGNOSTIC_IDLE_TIMEOUT_SECONDS = 15.0
DIAGNOSTIC_TOTAL_TIMEOUT_SECONDS = 30.0
MAX_DIAGNOSTIC_READERS = 4
MAX_DIAGNOSTIC_READERS_PER_PEER = 1
_REPORT_ID = re.compile(r"[A-Za-z0-9_-]{1,64}\Z")


class HealthSnapshotCache:
    """Короткий общий кеш с одним выполняющимся обходом хранилища."""

    def __init__(self, storage: MediaStorage, ttl: float = HEALTH_CACHE_SECONDS) -> None:
        self._storage = storage
        self._ttl = ttl
        self._snapshot: UsageSnapshot | None = None
        self._expires_at = 0.0
        self._pending: asyncio.Task[UsageSnapshot] | None = None
        self._generation = -1

    async def get(self) -> UsageSnapshot:
        now = time.monotonic()
        if (self._snapshot is not None and now < self._expires_at
                and self._generation == self._storage.usage_generation):
            return self._snapshot
        if self._pending is None:
            pending = asyncio.create_task(asyncio.to_thread(self._storage.usage_snapshot))
            self._pending = pending

            def finished(job: asyncio.Task[UsageSnapshot]) -> None:
                if self._pending is job:
                    self._pending = None
                if not job.cancelled() and job.exception() is None:
                    snapshot = job.result()
                    self._snapshot = snapshot
                    self._generation = snapshot.generation
                    self._expires_at = time.monotonic() + self._ttl

            pending.add_done_callback(finished)
        # A cancelled HTTP caller must not release the physical disk scan
        # and create an unbounded queue of abandoned executor work.
        return await asyncio.shield(self._pending)

    async def close(self) -> None:
        if self._pending is not None:
            with contextlib.suppress(Exception):
                await asyncio.shield(self._pending)


class HttpAdmission:
    """Слоты принадлежат выполняющейся работе, а не ожидающим клиентам."""

    def __init__(self) -> None:
        self.active = 0
        self.by_source: dict[str, int] = {}

    def acquire(self, source: str, total: int, per_source: int) -> bool:
        count = self.by_source.get(source, 0)
        if self.active >= total or count >= per_source:
            return False
        self.active += 1
        self.by_source[source] = count + 1
        return True

    def release(self, source: str) -> None:
        count = self.by_source.get(source, 0)
        if count:
            self.active -= 1
            if count == 1:
                self.by_source.pop(source)
            else:
                self.by_source[source] = count - 1


class _BoundedFileResponse(web.FileResponse):
    def __init__(self, path: Path, admission: HttpAdmission, source: str) -> None:
        super().__init__(path)
        self._admission = admission
        self._source = source
        self._released = False

    async def _sendfile(self, request: Any, fobj: Any, offset: int, count: int) -> Any:
        # asyncio.sendfile updates the file offset by bytes actually sent,
        # including partial transfer on error. The fallback reports completed
        # writer writes separately and never guesses from Content-Length.
        self._analytics_store = request.app.get(analytics_api.ANALYTICS_KEY)
        self._analytics_fallback = False
        self._analytics_bytes = 0
        before = offset
        try:
            return await super()._sendfile(request, fobj, offset, count)
        finally:
            if self._analytics_store:
                sent = self._analytics_bytes if self._analytics_fallback else max(0, fobj.tell() - before)
                self._analytics_store.emit("media_response_bytes", sent,
                                           "writer" if self._analytics_fallback else "sendfile")

    async def _sendfile_fallback(self, writer: Any, fobj: Any, offset: int, count: int) -> Any:
        self._analytics_fallback = True
        response = self
        class CountedWriter:
            async def write(self, data: bytes) -> None:
                await writer.write(data)
                response._analytics_bytes += len(data)
            async def drain(self) -> None:
                await writer.drain()
        counted: Any = CountedWriter()
        await super()._sendfile_fallback(counted, fobj, offset, count)
        return writer

    async def prepare(self, request: web.Request) -> Any:
        # FileResponse выполняет sendfile внутри prepare, после возврата
        # media_handler. Поэтому middleware-finally освободил бы слот рано.
        try:
            return await asyncio.wait_for(
                super().prepare(request), timeout=MEDIA_SEND_TIMEOUT_SECONDS,
            )
        finally:
            if not self._released:
                self._released = True
                self._admission.release(self._source)


class MemberProgressBroadcaster:
    """Одна отложенная рассылка на комнату, без очереди докладов.

    Храним только dirty-комнаты; снимок строится непосредственно при отправке.
    Пока медленный сокет ждёт timeout, новая задача для комнаты не создаётся.
    Срочный кадр отменяет начатую числовую рассылку до своей отправки.
    """

    def __init__(self, app: web.Application) -> None:
        self.app = app
        self.tasks: dict[str, asyncio.Task[None]] = {}
        self.dirty: dict[str, Room] = {}
        self.sending: set[str] = set()
        self.closed = False

    def changed(self, room: Room) -> None:
        if self.closed or not room.member_ids:
            return
        self.dirty[room.code] = room
        if room.code not in self.tasks:
            self._start(room)

    def supersede(self, room: Room, *, members: bool) -> None:
        """Полный снимок заменяет pending; другой срочный кадр — лишь in-flight."""
        if members:
            self.dirty.pop(room.code, None)
        elif room.code in self.sending:
            self.dirty[room.code] = room
        task = self.tasks.get(room.code)
        if task is not None and (members or room.code in self.sending):
            task.cancel()

    def _start(self, room: Room) -> None:
        task = asyncio.create_task(self._flush(room), name="download_progress")
        self.tasks[room.code] = task
        task.add_done_callback(lambda done: self._finished(room, done))

    async def _flush(self, room: Room) -> None:
        while room.code in self.dirty and not self.closed:
            await asyncio.sleep(DOWNLOAD_PROGRESS_SECONDS)
            self.dirty.pop(room.code, None)
            if not room.member_ids:
                return
            registry: RoomRegistry = self.app[REGISTRY_KEY]
            self.sending.add(room.code)
            try:
                await broadcast(
                    self.app, room, peers_state_message(room, registry.peers_of(room)),
                    _progress=True,
                )
            finally:
                self.sending.discard(room.code)

    def _finished(self, room: Room, task: asyncio.Task[None]) -> None:
        if self.tasks.get(room.code) is not task:
            return
        self.tasks.pop(room.code)
        _background_done(self.app, task)
        if not self.closed and room.member_ids and room.code in self.dirty:
            self._start(room)
        else:
            self.dirty.pop(room.code, None)

    async def discard(self, room_codes: list[str]) -> None:
        """Убрать также ещё не начавшиеся задачи, дождавшись их отмены."""
        tasks = []
        for code in room_codes:
            self.dirty.pop(code, None)
            task = self.tasks.get(code)
            if task is not None:
                task.cancel()
                tasks.append(task)
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    async def close(self) -> None:
        self.closed = True
        await self.discard(list(self.tasks))


REGISTRY_KEY = web.AppKey("registry", RoomRegistry)
SOCKETS_KEY = web.AppKey("sockets", dict)
ALL_SOCKETS_KEY = web.AppKey("all_sockets", set)
SHUTTING_DOWN_KEY = web.AppKey("shutting_down", asyncio.Event)
TASKS_KEY = web.AppKey("tasks", list)
TOKENS_KEY = web.AppKey("upload_tokens", dict)
STORAGE_KEY = web.AppKey("media_storage", MediaStorage)
ABUSE_KEY = web.AppKey("abuse_guard", object)
QUEUE_LOCKS_KEY = web.AppKey("queue_locks", dict)
TASK_FAILURES_KEY = web.AppKey("task_failures", list)
UPLOAD_LOCKS_KEY = web.AppKey("upload_locks", dict)
UPLOAD_SESSIONS_KEY = web.AppKey("upload_sessions", dict)
UPLOAD_VERIFYING_KEY = web.AppKey("upload_verifying", dict)
UPLOAD_VERIFY_SLOTS_KEY = web.AppKey("upload_verify_slots", asyncio.Semaphore)
MAX_UPLOAD_VERIFICATIONS = 32


@dataclass
class UploadVerification:
    reservation: UploadReservation
    task: asyncio.Task[None] | None = None
    error: StorageError | None = None
    cancelled: bool = False
HEALTH_CACHE_KEY = web.AppKey("health_snapshot_cache", HealthSnapshotCache)
HTTP_ADMISSION_KEY = web.AppKey("http_admission", HttpAdmission)
MEDIA_ADMISSION_KEY = web.AppKey("media_admission", HttpAdmission)
DIAGNOSTICS_KEY = web.AppKey("diagnostic_storage", DiagnosticStorage)
DIAGNOSTIC_RATES_KEY = web.AppKey("diagnostic_rates", dict)
DIAGNOSTIC_GLOBAL_RATE_KEY = web.AppKey("diagnostic_global_rate", deque)
DIAGNOSTIC_READERS_KEY = web.AppKey("diagnostic_readers", dict)
DIAGNOSTIC_SOURCE_RATES_KEY = web.AppKey("diagnostic_source_rates", dict)
DIAGNOSTIC_ATTEMPTS_KEY = web.AppKey("diagnostic_attempt_rates", dict)
MEMBER_PROGRESS_KEY = web.AppKey("member_progress", MemberProgressBroadcaster)


def within_limit(
    attempts: deque[float], limit: int, window: float, now: float, *, record: bool = True
) -> bool:
    """Уместится ли ещё одна попытка в скользящее окно.

    Выкидывает вышедшее из окна, сравнивает с пределом и записывает новую,
    если место есть. Отказ слота не занимает: иначе шквал сообщений
    продлевал бы сам себе наказание.

    Одна на все три меры: попытки войти по коду, действия участника и
    частота его сообщений. Раньше этот цикл был написан трижды.
    """
    cutoff = now - window
    while attempts and attempts[0] < cutoff:
        attempts.popleft()
    if len(attempts) >= limit:
        return False
    if record:
        attempts.append(now)
    return True


class AbuseGuard:
    """Ограничения процесса и IP без доверия к X-Forwarded-For."""

    def __init__(self) -> None:
        self.pending_total = 0
        self.pending_by_ip: dict[str, int] = defaultdict(int)
        self.peers_by_ip: dict[str, int] = defaultdict(int)
        self.failed_joins_by_ip: dict[str, deque[float]] = defaultdict(deque)
        self.health_requests_by_ip: dict[str, deque[float]] = defaultdict(deque)

    def admit_pending(self, ip: str) -> bool:
        if (
            self.pending_total >= MAX_PENDING_SOCKETS
            or self.pending_by_ip[ip] >= MAX_PENDING_SOCKETS_PER_IP
        ):
            return False
        self.pending_total += 1
        self.pending_by_ip[ip] += 1
        return True

    def release_pending(self, ip: str) -> None:
        if self.pending_by_ip.get(ip, 0) > 0:
            self.pending_by_ip[ip] -= 1
            self.pending_total = max(0, self.pending_total - 1)
            if not self.pending_by_ip[ip]:
                self.pending_by_ip.pop(ip, None)

    def admit_peer(self, ip: str, total_peers: int) -> bool:
        return total_peers < MAX_PEERS and self.peers_by_ip[ip] < MAX_PEERS_PER_IP

    def add_peer(self, ip: str) -> None:
        self.peers_by_ip[ip] += 1

    def release_peer(self, ip: str) -> None:
        if self.peers_by_ip.get(ip, 0) > 0:
            self.peers_by_ip[ip] -= 1
            if not self.peers_by_ip[ip]:
                self.peers_by_ip.pop(ip, None)

    def failed_join_allowed(
        self, ip: str, *, now: float | None = None, record: bool = True
    ) -> bool:
        moment = time.monotonic() if now is None else now
        allowed = within_limit(
            self.failed_joins_by_ip[ip],
            MAX_FAILED_JOINS_PER_IP_WINDOW,
            ABUSE_WINDOW_SECONDS,
            moment,
            record=record,
        )
        self._forget_quiet_ips(moment - ABUSE_WINDOW_SECONDS)
        return allowed

    def health_allowed(self, ip: str, *, now: float | None = None) -> bool:
        """Ограничить дешёвый ответ, не допуская дорогого шквала запросов."""
        moment = time.monotonic() if now is None else now
        attempts = self.health_requests_by_ip[ip]
        allowed = within_limit(
            attempts,
            MAX_HEALTH_REQUESTS_PER_IP,
            HEALTH_RATE_WINDOW_SECONDS,
            moment,
        )
        cutoff = moment - HEALTH_RATE_WINDOW_SECONDS
        quiet = [
            address
            for address, requests in self.health_requests_by_ip.items()
            if not requests or requests[-1] < cutoff
        ]
        for address in quiet:
            self.health_requests_by_ip.pop(address, None)
        return allowed

    def _forget_quiet_ips(self, cutoff: float) -> None:
        """Забыть адреса, чьи попытки давно вышли из окна.

        Сервер живёт неделями, и словарь иначе рос бы на каждый адрес,
        хоть раз ошибшийся кодом комнаты: запись остаётся навсегда, даже
        когда все метки времени из неё вычищены. Подсеть IPv6 даёт таких
        адресов сколько угодно, а служба ограничена по памяти — упёршись
        в предел, она перезапускается и стирает видео всех живых комнат.
        """
        quiet = [
            ip for ip, attempts in self.failed_joins_by_ip.items()
            if not attempts or attempts[-1] < cutoff
        ]
        for ip in quiet:
            self.failed_joins_by_ip.pop(ip, None)


def _remote_ip(request: web.Request) -> str:
    """IP клиента; X-Real-IP доверяем только локальному reverse proxy."""
    peer = request.transport.get_extra_info("peername") if request.transport else None
    raw_peer = str(peer[0]) if isinstance(peer, tuple) and peer else ""
    try:
        transport_ip = ip_address(raw_peer)
    except ValueError:
        return "unknown"
    if transport_ip.is_loopback:
        forwarded = request.headers.get("X-Real-IP", "").strip()
        try:
            return str(ip_address(forwarded)) if forwarded else str(transport_ip)
        except ValueError:
            pass
    return str(transport_ip)


def _source_key(address: str) -> str:
    """Reconnects and IPv6 address rotation within one /64 share a budget."""
    try:
        parsed = ip_address(address)
    except ValueError:
        return "unknown"
    return str(ip_network(f"{parsed}/64", strict=False)) if parsed.version == 6 else str(parsed)


def _diagnostic_bucket(
    rates: dict[str, deque[float]], key: str, now: float,
) -> deque[float] | None:
    if key not in rates and len(rates) >= MAX_DIAGNOSTIC_RATE_KEYS:
        cutoff = now - DIAGNOSTIC_RATE_WINDOW_SECONDS
        for old_key, events in list(rates.items()):
            if not events or events[-1] < cutoff:
                rates.pop(old_key, None)
        if len(rates) >= MAX_DIAGNOSTIC_RATE_KEYS:
            return None
    return rates.setdefault(key, deque())


def server_time_ms() -> int:
    """Общие часы комнаты. Клиенты приводят к ним своё время сами."""
    return int(time.time() * 1000)


def server_mono_ms() -> int:
    """Неперестраиваемые часы процесса для исполнения команд комнаты."""
    return time.monotonic_ns() // 1_000_000


def upload_total_timeout(size: int) -> float:
    """Дедлайн загрузки: фиксированный запас плюс размер / слабая линия."""
    return UPLOAD_TOTAL_BASE_SECONDS + max(0, int(size)) / UPLOAD_MIN_BYTES_PER_SECOND


# ---------------------------------------------------------------- отправка


def send_to(
    socket: web.WebSocketResponse, payload: dict[str, Any], *,
    valid: Callable[[], bool] | None = None,
) -> Coroutine[Any, Any, None]:
    """Отправить кадр, молча пережив уже закрытое соединение."""
    return _wait_deliveries(_queue_batch(socket, ((protocol.encode(payload), valid),)))


class SocketSendState:
    """Один writer и общий бюджет ожидающих кадров конкретного сокета."""

    def __init__(self) -> None:
        self.lock = asyncio.Lock()
        self.pending_bytes = 0
        self.failed = False


# Состояние не держит транспорт живым после выхода handler.
_socket_senders: weakref.WeakKeyDictionary[web.WebSocketResponse, SocketSendState] = (
    weakref.WeakKeyDictionary()
)


def _socket_transport(socket: web.WebSocketResponse) -> Any:
    # У aiohttp нет public accessor транспорта WebSocket; исходный request
    # остаётся владельцем и при ожидании writer.drain().
    request = getattr(socket, "_req", None)
    return getattr(request, "transport", None)


async def _close_socket(
    socket: web.WebSocketResponse, *, code: int, message: bytes, abort: bool = False
) -> None:
    transport = _socket_transport(socket)
    if abort and transport is not None:
        transport.abort()
    try:
        await asyncio.wait_for(
            socket.close(code=code, message=message, drain=False),
            timeout=SOCKET_CLOSE_TIMEOUT_SECONDS,
        )
    except asyncio.CancelledError:
        if transport is not None:
            transport.abort()
        raise
    except Exception:
        if transport is not None:
            transport.abort()


def room_delivery_guard(
    app: web.Application, room: Room, peer_id: str, socket: web.WebSocketResponse,
) -> Callable[[], bool]:
    registry: RoomRegistry = app[REGISTRY_KEY]
    peer = registry.peer(peer_id)
    epoch = peer.membership_epoch if peer is not None else -1

    def current() -> bool:
        return bool(
            peer is not None and registry.peer(peer_id) is peer
            and peer.membership_epoch == epoch and registry.room_of(peer) is room
            and registry.owns_room(room) and app[SOCKETS_KEY].get(peer_id) is socket
        )

    return current


def _queue_batch(
    socket: web.WebSocketResponse,
    frames: Sequence[tuple[str, Callable[[], bool] | None]],
) -> asyncio.Task[None]:
    """Reserve ordering/budget synchronously, before broadcast yields.

    Every caller creates the same writer task directly. A gather of lazy
    send coroutines could otherwise enqueue an old membership after a newer
    direct reply. One fair lock owns actual sends, including WELCOME+ROOM.
    """
    state = _socket_senders.get(socket)
    if state is None:
        state = SocketSendState()
        _socket_senders[socket] = state
    admitted = tuple((encoded, valid) for encoded, valid in frames
                     if valid is None or valid())
    size = sum(len(encoded.encode("utf-8")) + 14 for encoded, _valid in admitted)
    transport = _socket_transport(socket)
    buffered = transport.get_write_buffer_size() if transport is not None else 0
    accepted = not socket.closed and not state.failed and bool(admitted)
    overflow = accepted and buffered + state.pending_bytes + size > MAX_SEND_BUFFER_BYTES
    if overflow:
        state.failed = True
    elif accepted:
        state.pending_bytes += size

    async def write() -> None:
        async with state.lock:
            for encoded, valid in admitted:
                if state.failed or socket.closed:
                    return
                if valid is None or valid():
                    await socket.send_str(encoded)
                    request = getattr(socket, "_req", None)
                    owner = getattr(request, "app", {}).get(analytics_api.ANALYTICS_KEY)
                    if owner:
                        owner.emit("ws_response_bytes", len(encoded.encode("utf-8")), "json")

    async def deliver() -> None:
        if overflow:
            log.warning("WebSocket отключён: превышен бюджет исходящих данных")
            await _close_socket(socket, code=1013, message=b"slow consumer", abort=True)
            return
        if not accepted:
            return
        try:
            await asyncio.wait_for(write(), timeout=SEND_TIMEOUT_SECONDS)
        except (OSError, RuntimeError, asyncio.TimeoutError):
            if not state.failed:
                state.failed = True
                log.info("WebSocket отключён: доставка кадра не завершилась")
                await _close_socket(socket, code=1013, message=b"delivery failed", abort=True)
    task = asyncio.create_task(deliver(), name="socket_delivery")
    if accepted and not overflow:
        # Cancellation may happen before deliver() starts. The reservation
        # still has exactly one release, even in that case.
        def released(_done: asyncio.Task[None]) -> None:
            state.pending_bytes -= size

        task.add_done_callback(released)
    return task


async def _send_encoded(
    socket: web.WebSocketResponse, encoded: str, *, valid: Callable[[], bool] | None = None,
) -> None:
    await _queue_batch(socket, ((encoded, valid),))


def broadcast(
    request_app: web.Application,
    room: Room,
    payload: dict[str, Any],
    *,
    skip: str = "",
    _progress: bool = False,
) -> Awaitable[None]:
    """Разослать кадр всем участникам комнаты, кроме указанного."""
    progress = request_app.get(MEMBER_PROGRESS_KEY)
    if progress is not None and not _progress:
        progress.supersede(
            room, members=not room.member_ids or payload.get("t") == protocol.PEERS_STATE,
        )
    sockets = request_app[SOCKETS_KEY]
    recipients = []
    for member_id in list(room.member_ids):
        if member_id == skip:
            continue
        socket = sockets.get(member_id)
        if socket is not None and not socket.closed:
            recipients.append((socket, room_delivery_guard(request_app, room, member_id, socket)))
    if not recipients:
        return _wait_deliveries()
    # Каждый не читающий сокет ждёт свой bounded timeout параллельно с
    # остальными. Последовательная отправка растягивала бы «паузу» для
    # последнего участника на N * timeout, а в фоновой сводке задерживала
    # бы заодно и все прочие комнаты.
    encoded = protocol.encode(payload)
    return _wait_deliveries(*(_queue_batch(socket, ((encoded, valid),))
                              for socket, valid in recipients))


def broadcast_queue(
    request_app: web.Application,
    room: Room,
    *,
    added_for: str = "",
    added: str = "",
    added_request_id: str = "",
) -> Awaitable[None]:
    """Разослать очередь. Добавивший вдобавок узнаёт номер своего элемента.

    Номер нужен ему одному: под ним он будет загружать файл. Остальным он
    ни к чему, поэтому в общую рассылку не попадает.
    """
    # Snapshot and writer reservations are one synchronous operation. A room
    # lock held across delivery would let an old broadcast reserve its place
    # only after a newer ROOM/PEER event had already entered the writer.
    registry: RoomRegistry = request_app[REGISTRY_KEY]
    peers = {peer.id: peer for peer in registry.peers_of(room)}
    revision = room.queue_revision
    sockets = request_app[SOCKETS_KEY]
    deliveries = []
    for member_id in list(room.member_ids):
        socket = sockets.get(member_id)
        if socket is None:
            continue
        payload = protocol.message(
            protocol.QUEUE, items=room.queue_payload(peers, for_peer=member_id), revision=revision,
        )
        if added and member_id == added_for:
            payload["added"] = added
            if added_request_id:
                payload["added_request_id"] = added_request_id
        deliveries.append(_queue_batch(socket, ((
            protocol.encode(payload),
            room_delivery_guard(request_app, room, member_id, socket),
        ),)))
    return _wait_deliveries(*deliveries)


async def _wait_deliveries(*deliveries: Awaitable[Any]) -> None:
    if deliveries:
        await asyncio.gather(*deliveries)


async def release_room_media(app: web.Application, room: Room, media_id: str) -> bool:
    """Удалить файл, сохраняя владельца повтора при отказе или отмене."""
    if not media_id:
        return False
    # Отмена ожидания не останавливает to_thread. Обязанность удаления
    # остаётся у комнаты, пока работа диска не завершится успешно.
    room.retire_again(media_id)
    try:
        removed = await asyncio.to_thread(
            app[STORAGE_KEY].release_media, room.code, media_id
        )
    except OSError:
        log.exception("Комната %s: файл будет удалён повторно", room.code)
        return False
    room.forget_retired(media_id)
    return removed


async def release_retired(request_app: web.Application, room: Room) -> None:
    """Удалить досмотренные файлы, если все уже перешли на новый ролик."""
    registry: RoomRegistry = request_app[REGISTRY_KEY]
    pending = room.handover_done(registry.peers_of(room))
    # handover_done отдаёт весь пакет. Отмена первого удаления не должна
    # потерять остальные файлы, до которых этот вызов ещё не дошёл.
    for media_id in pending:
        room.retire_again(media_id)
    for media_id in pending:
        if await release_room_media(request_app, room, media_id):
            log.info("Комната %s: досмотренный ролик удалён", room.code)


async def remove_room_resources(
    request_app: web.Application, room_codes: list[str]
) -> None:
    """Удалить диск и служебные lock-и окончательно забытых комнат."""
    if not room_codes:
        return
    await request_app[MEMBER_PROGRESS_KEY].discard(room_codes)
    # Непринятый .part держит комнату в ``_active_rooms``. Пока его не
    # снять, ``remove_rooms`` намеренно бережёт весь каталог — а после
    # закрытия комнаты продолжать этот upload уже некому.
    await abort_room_uploads(request_app, set(room_codes))
    # Рекурсивное удаление каталогов ждёт диск — только в потоке.
    await asyncio.to_thread(request_app[STORAGE_KEY].remove_rooms, room_codes)
    locks: dict[str, asyncio.Lock] = request_app[QUEUE_LOCKS_KEY]
    for code in room_codes:
        locks.pop(code, None)


# ---------------------------------------------------------------- обработчики


async def handle_hello(context: Connection, data: dict[str, Any]) -> None:
    # Версию сверил websocket_handler на первом кадре: сюда доходит только
    # приветствие своей версии. Вторая проверка была недостижима и жила бы
    # вечно, расходясь с первой при каждой правке.

    # Новый транспорт может продолжить прежний логический сеанс. Пропуск
    # длинный, случайный и одноразовый: именем или IP чужую очередь
    # перехватить нельзя. Ждать TCP-таймаута прежнего интерфейса не нужно —
    # предъявивший свежий пропуск безопасно вытесняет старый транспорт.
    resume_token = protocol.clean_text(data.get("resume_token"), 128)
    handoff_requested = data.get("handoff") is True
    displaced_socket: web.WebSocketResponse | None = None
    resumed_peer = False
    if resume_token and not context.greeted:
        resumed = context.registry.resume(
            resume_token, context.peer.id, handoff=handoff_requested
        )
        if resumed is not None:
            displaced_socket = context.rebind_peer(resumed)
            resumed_peer = True

    context.peer.name = protocol.clean_peer_name(data.get("name"))
    context.greeted = True

    welcome = protocol.message(
            protocol.WELCOME,
            peer_id=context.peer.id,
            name=context.peer.name,
            server_ms=server_time_ms(),
            server_epoch=SERVER_EPOCH,
            version=protocol.PROTOCOL_VERSION,
            upload_token=context.upload_token,
            resume_token=context.peer.resume_token,
        )
    room = context.registry.room_of(context.peer) if resumed_peer else None
    frames: list[tuple[str, Callable[[], bool] | None]] = [
        (protocol.encode(welcome), context.owns_peer_lease),
    ]
    if resumed_peer:
        if room is not None:
            frames.append((protocol.encode(protocol.message(
                protocol.ROOM,
                **room.payload(context.registry_peers(room), for_peer=context.peer.id),
                **({"request_id": room.create_request_id}
                   if room.host_id == context.peer.id and room.create_request_id else {}),
            )), room_delivery_guard(context.app, room, context.peer.id, context.socket)))
        else:
            frames.append((protocol.encode(protocol.error_message(protocol.ERR_NOT_IN_ROOM)),
                           context.owns_peer_lease))
    # Reserve both existing JSON frames before the first yield. No old
    # transport close/cleanup may split WELCOME from its resumed ROOM.
    await _queue_batch(context.socket, frames)
    if displaced_socket is not None and not displaced_socket.closed:
        # Новый транспорт уже получил WELCOME и стал единственным адресатом
        # рассылок. Теперь старый можно закрыть: его finally увидит, что lease
        # передан, и не пометит тот же логический peer отключённым.
        with contextlib.suppress(
            ConnectionError, RuntimeError, asyncio.TimeoutError
        ):
            # Мёртвый старый интерфейс может не ответить на close handshake.
            # Он не должен задерживать JOIN на новом интерфейсе до TCP-timeout.
            await asyncio.wait_for(
                displaced_socket.close(
                    code=1000, message=b"session resumed", drain=False
                ),
                timeout=0.25,
            )
    if room is not None and context.owns_peer_lease():
        await asyncio.gather(
            broadcast_members(context.app, room, context.registry),
            commit_buffer_if_ready(context.app, room, context.registry),
        )


async def handle_create_room(context: Connection, data: dict[str, Any]) -> None:
    # create() умеет сам освободить истёкшие коды ради глобального лимита,
    # но только HTTP-слой знает о диске. Подбираем их здесь заранее, чтобы
    # соответствующие каталоги не оставались бесхозными.
    expired = context.registry.drop_expired()
    try:
        previous = context.registry.room_of(context.peer)
        same_singleton = previous is not None and previous.member_ids == [context.peer.id]
        if not same_singleton:
            owned = sum(
                room_candidate.creator_ip == context.remote_ip
                for room_candidate in context.registry.rooms()
            )
            if owned >= MAX_ROOMS_PER_IP:
                raise RoomError(protocol.ERR_RATE_LIMIT, "слишком много комнат с этого адреса")
        request_id = protocol.clean_id(data.get("request_id"))
        private = data.get("private")
        if type(private) is not bool:
            raise RoomError(protocol.ERR_BAD_MESSAGE, "приватность должна быть логическим значением")
        room = context.registry.create(
            context.peer, request_id=request_id, private=private
        )
        analytics_api.remember_room(context.app, room, context.peer)
        analytics_api.room_event(context.app, room, context.peer, "create",
                                 {"outcome": "accepted"}, room.analytics_id + ":create")
        reply = context.send_room(room,
            protocol.message(
                protocol.ROOM,
                **room.payload(context.registry_peers(room), for_peer=context.peer.id),
                **({"request_id": request_id} if request_id else {}),
            )
        )
        departure = (announce_departure(context.app, context.peer, previous)
                     if previous is not None and previous is not room else None)
        if previous is not None and previous is not room and not previous.member_ids:
            expired.append(previous.code)
        deliveries: list[Awaitable[Any]] = [reply]
        if departure is not None:
            deliveries.append(departure)
        await _wait_deliveries(*deliveries)
    finally:
        await remove_room_resources(context.app, expired)


async def handle_set_room_private(
    context: Connection, data: dict[str, Any]
) -> None:
    """Скрыть или открыть комнату без пересоздания и потери очереди."""
    room = context.registry.require_host(context.peer)
    private = data.get("private")
    if type(private) is not bool:
        raise RoomError(protocol.ERR_BAD_MESSAGE, "приватность должна быть логическим значением")
    if room.private == private:
        return
    room.private = private
    await broadcast(
        context.app,
        room,
        protocol.message(protocol.ROOM_PRIVACY, private=room.private),
    )


async def handle_join_room(context: Connection, data: dict[str, Any]) -> None:
    now = time.monotonic()
    guard: AbuseGuard = context.app[ABUSE_KEY]
    # Проверка до lookup: верный код тоже не даёт обойти исчерпанный бюджет.
    # Проверка не расходует попытку; учитывается только настоящий отказ join.
    if not within_limit(
        context.failed_joins, MAX_FAILED_JOINS, ABUSE_WINDOW_SECONDS, now, record=False
    ) or not guard.failed_join_allowed(context.remote_ip, now=now, record=False):
        raise RoomError(protocol.ERR_RATE_LIMIT, "слишком много попыток входа")
    previous = context.registry.room_of(context.peer)
    try:
        room = context.registry.join(str(data.get("code") or ""), context.peer)
    except RoomError:
        within_limit(context.failed_joins, MAX_FAILED_JOINS, ABUSE_WINDOW_SECONDS, now)
        guard.failed_join_allowed(context.remote_ip, now=now)
        raise

    context.failed_joins.clear()

    # Повторный JOIN (в частности сразу после resume) лишь запрашивает полный
    # снимок: участник всё это время оставался в комнате. Новичок — другое
    # дело, его комната ждёт и ради него останавливается.
    arrived = previous is not room
    stopped = room.welcome(context.peer, server_time_ms()) if arrived else False
    if arrived:
        analytics_api.room_event(context.app, room, context.peer, "join", {"outcome": "accepted"})
    if stopped:
        analytics_api.room_event(context.app, room, context.peer, "pause", {"reason": "newcomer"})
    if stopped:
        # Комната остановилась ради пришедшего и ждёт его окна. Полная копия
        # у остальных годна сразу, частичная докладывает окно заново — как
        # после перемотки.
        room.renew_buffers(context.registry.peers_of(room))
    paused_payload = (
        protocol.message(
            protocol.PLAYBACK,
            action=protocol.PAUSE,
            by=context.peer.id,
            source_revision=room.source.revision,
            **room.playback.payload(),
        ) if stopped else None
    )

    reply = context.send_room(room,
        protocol.message(
            protocol.ROOM,
            **room.payload(context.registry_peers(room), for_peer=context.peer.id),
        )
    )
    departure = (announce_departure(context.app, context.peer, previous)
                 if previous is not None and previous is not room else None)
    if not arrived:
        await reply
        return
    peers = context.registry.peers_of(room)
    awaited = room.awaited(peers)
    joined = broadcast(
        context.app,
        room,
        protocol.message(
            protocol.PEER_JOINED,
            peer=room.member(
                context.peer, awaited, starters=room.start_permissions(peers, awaited)
            ),
            members=len(room.member_ids),
        ),
        skip=context.peer.id,
    )
    deliveries: list[Awaitable[Any]] = [reply, joined]
    if departure is not None:
        deliveries.append(departure)
    if paused_payload is not None:
        # Новичок пришёл посреди просмотра. Полный снимок он уже получил, а
        # остальным нужна отдельная команда: у них ролик идёт.
        deliveries.append(broadcast(
            context.app,
            room,
            paused_payload,
            skip=context.peer.id,
        ))
        # Частичные копии остальных снова докладывают окно — теперь их ждут.
        deliveries.append(broadcast_members(context.app, room, context.registry))
        log.info("Комната %s остановлена: пришёл %s", room.code, context.peer.id)
    await _wait_deliveries(*deliveries)


async def handle_leave_room(context: Connection, _data: dict[str, Any]) -> None:
    previous = context.registry.room_of(context.peer)
    analytics_api.room_event(context.app, previous, context.peer, "leave", {"reason": "expected"})
    room = context.registry.leave(context.peer)
    if room is not None:
        await announce_departure(context.app, context.peer, room)


async def handle_handoff_prepare(context: Connection, _data: dict[str, Any]) -> None:
    """Подтвердить сохранение peer до выключения прежнего процесса."""
    room = context.registry.require_room(context.peer)
    if not context.registry.prepare_handoff(context.peer):
        raise RoomError(protocol.ERR_NOT_IN_ROOM, "передавать нечего")
    paused_payload = hold_for_return_frame(room, context.registry, context.peer)
    # Прежний процесс ещё на связи, но окна у него уже нет: комната встаёт
    # сейчас, а не когда закроется его соединение.
    deliveries = []
    if paused_payload is not None:
        deliveries.append(broadcast(context.app, room, paused_payload))
        log.info("Комната %s остановлена: %s меняет режим", room.code, context.peer.id)
    deliveries.append(broadcast_members(context.app, room, context.registry))
    ready = context.send_room(room, protocol.message(protocol.HANDOFF_READY))
    await finish_even_if_cancelled(_wait_deliveries(*deliveries, ready))
    log.info("Участник %s подготовил передачу сеанса", context.peer.id)


def hold_for_return_frame(
    room: Room, registry: RoomRegistry, peer: Peer,
) -> dict[str, Any] | None:
    """Зафиксировать паузу без await, затем вернуть её неизменный кадр."""
    if not room.hold_for_return(peer, server_time_ms()):
        return None
    # Частичные копии остальных снова докладывают окно, как после
    # перемотки; полные годны сразу.
    room.renew_buffers(registry.peers_of(room))
    return protocol.message(
        protocol.PLAYBACK,
        action=protocol.PAUSE,
        by=peer.id,
        source_revision=room.source.revision,
        **room.playback.payload(),
    )


async def finish_even_if_cancelled(operation: Awaitable[None]) -> None:
    """Довести рассылку до конца, когда aiohttp отменяет WebSocket handler."""
    task = asyncio.ensure_future(operation)
    interrupted = False
    while not task.done():
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            interrupted = True
    task.result()
    if interrupted:
        raise asyncio.CancelledError


async def handle_handoff_cancel(context: Connection, _data: dict[str, Any]) -> None:
    room = context.registry.require_room(context.peer)
    context.registry.cancel_handoff(context.peer)
    log.info("Участник %s отменил передачу сеанса", context.peer.id)
    # Отменивший остаётся здесь со своим окном: комнату, которая ждала его
    # перехода, больше ничто не держит.
    await broadcast_members(context.app, room, context.registry)
    await commit_buffer_if_ready(context.app, room, context.registry)


async def handle_handoff_complete(context: Connection, _data: dict[str, Any]) -> None:
    context.registry.require_room(context.peer)
    context.registry.complete_handoff(context.peer)
    log.info("Участник %s завершил передачу сеанса", context.peer.id)


async def handle_set_source(context: Connection, data: dict[str, Any]) -> None:
    room = context.require_source_change()

    kind = str(data.get("kind") or "")
    if kind not in protocol.SOURCE_KINDS:
        raise RoomError(protocol.ERR_BAD_MESSAGE, f"неизвестный вид источника: {kind}")

    url = protocol.clean_url(data.get("url"))
    if not url:
        raise RoomError(protocol.ERR_BAD_MESSAGE, "ссылка отсутствует или недопустима")

    room.set_source(kind, url, protocol.clean_text(data.get("title"), protocol.MAX_TITLE_LENGTH))
    await announce_source(context.app, room)


async def handle_clear_source(context: Connection, _data: dict[str, Any]) -> None:
    """Хозяин убрал то, что смотрели: у всех пустеет экран.

    Нужно ровно там, где ролик оказался не тем: включённую ссылку иначе
    убрать было нечем — очередь пуста, «следующего» нет, и комната
    оставалась с ней до конца вечера.
    """
    room = context.require_source_change()

    room.clear_source()
    if not await promote_first_ready(context.app, room):
        await announce_source(context.app, room)


def announce_source(app: web.Application, room: Room) -> Awaitable[None]:
    """Разослать новый ролик комнаты и обнулить воспроизведение."""
    if not app[REGISTRY_KEY].owns_room(room):
        return _wait_deliveries()
    analytics_api.queue_state(app, room)
    room.restart_playback(server_time_ms())
    # Новый ролик качают заново все. Без сброса комната считала бы готовыми
    # тех, кто скачал прежний.
    for member in app[REGISTRY_KEY].peers_of(room):
        member.reset_download()

    payload = protocol.message(
        protocol.SOURCE, **room.source_payload(), playback=room.playback.payload()
    )
    # Хозяин получает тот же кадр, что и остальные, и внутри той же
    # параллельной рассылки: отдельная отправка ему первым задерживала бы
    # смену ролика всей комнате на его собственный таймаут.
    return broadcast(app, room, payload)


def promote_first_ready(app: web.Application, room: Room) -> Awaitable[bool]:
    """Сразу отдать пустой комнате первый готовый ролик для скачивания.

    Это не запускает воспроизведение: :func:`announce_source` оставляет
    комнату на паузе и открывает общий барьер готовности. Убирается только
    лишний ручной «Старт» между окончанием загрузки и началом скачивания у
    остальных участников.
    """
    item = (room.next_ready() if app[REGISTRY_KEY].owns_room(room)
            and room.source.empty else None)
    if item is None:
        return _delivery_result(False)
    room.start_source(item)
    analytics_api.queue_state(app, room)
    return _delivery_result(True, announce_source(app, room), broadcast_queue(app, room))


async def _delivery_result(result: bool, *deliveries: Awaitable[Any]) -> bool:
    await _wait_deliveries(*deliveries)
    return result


async def handle_next(context: Connection, _data: dict[str, Any]) -> None:
    """Включить следующий готовый ролик очереди."""
    room = context.require_source_change()

    item = room.next_ready()
    if item is None:
        if not room.source.empty:
            # Клиент старого протокола мог успеть показать кнопку «Старт» до
            # автоматического выбора только что загруженного ролика. Повторный
            # NEXT для уже выбранного источника делаем идемпотентным: отвечаем
            # только отправителю и не сбрасываем загрузку всей комнаты.
            await context.send_room(room,
                protocol.message(
                    protocol.SOURCE,
                    **room.source_payload(),
                    playback=room.playback.payload(),
                )
            )
            return
        raise RoomError(protocol.ERR_NO_ITEM, "в очереди нет готового ролика")

    room.start_source(item)
    analytics_api.queue_state(context.app, room)
    analytics_api.room_event(context.app, room, context.peer, "next", {"outcome": "accepted"})
    await announce_source(context.app, room)
    await broadcast_queue(context.app, room)


async def handle_queue_add(context: Connection, data: dict[str, Any]) -> None:
    room = context.registry.require_room(context.peer)

    kind = str(data.get("kind") or "")
    if kind not in protocol.ITEM_KINDS:
        raise RoomError(protocol.ERR_BAD_MESSAGE, f"неизвестный вид элемента: {kind}")

    url = ""
    if kind == protocol.ITEM_LINK:
        url = protocol.clean_url(data.get("url"))
        if not url:
            raise RoomError(protocol.ERR_BAD_MESSAGE, "ссылка отсутствует или недопустима")

    request_id = protocol.clean_id(data.get("request_id"))
    item = room.add_item(
        context.peer.id,
        kind,
        protocol.clean_text(data.get("title"), protocol.MAX_TITLE_LENGTH),
        url,
        request_id,
    )
    analytics_api.queue_state(context.app, room)
    analytics_api.room_event(context.app, room, context.peer, "queue_add",
        {"outcome": "accepted"}, room.analytics_id + ":queue:" + item.id)
    queue_delivery = broadcast_queue(
        context.app,
        room,
        added_for=context.peer.id,
        added=item.id,
        added_request_id=request_id,
    )
    await _wait_deliveries(queue_delivery, promote_first_ready(context.app, room))


async def handle_queue_remove(context: Connection, data: dict[str, Any]) -> None:
    room = context.registry.require_room(context.peer)

    item = room.remove_item(protocol.clean_id(data.get("id")), context.peer.id)
    analytics_api.queue_state(context.app, room, [item])
    # Место освобождается сразу: следующий в очереди ждёт именно его.
    await release_item_media(context.app, room, item)
    await broadcast_queue(context.app, room)


async def handle_queue_clear_mine(context: Connection, _data: dict[str, Any]) -> None:
    """Участник убирает всё своё, включая уже выбранный личный ролик.

    Одним сообщением, а не двенадцатью удалениями подряд: сезон из
    двенадцати серий упёрся бы в предел сообщений, а комната получила бы
    двенадцать рассылок вместо одной.
    """
    room = context.registry.require_room(context.peer)
    cleanup = drop_queue_of(context.app, room, context.peer.id)
    current = room.source_item
    deliveries: list[Awaitable[Any]] = [cleanup]
    if current is not None and current.owner_id == context.peer.id:
        room.clear_source()
        log.info("Комната %s: участник %s убрал текущий свой ролик", room.code, context.peer.id)
        # Source selection belongs to this command, before disk cleanup can
        # yield to a replacement socket or to a later source selection.
        promoted = promote_first_ready(context.app, room)
        deliveries.append(promoted)
        if room.source.empty:
            deliveries.append(announce_source(context.app, room))
    deliveries.append(broadcast_queue(context.app, room))
    await _wait_deliveries(*deliveries)


async def handle_queue_move(context: Connection, data: dict[str, Any]) -> None:
    room = context.registry.require_host(context.peer)

    try:
        position = int(data.get("to", 0))
    except (TypeError, ValueError, OverflowError):
        raise RoomError(protocol.ERR_BAD_MESSAGE, "место в очереди должно быть числом") from None

    room.move_item(protocol.clean_id(data.get("id")), position)
    await broadcast_queue(context.app, room)


async def handle_download_report(context: Connection, data: dict[str, Any]) -> None:
    """Участник докладывает, как скачивает ролик себе на диск.

    Комната ждёт всех, поэтому доля каждого видна каждому: иначе ожидание
    выглядит зависанием и непонятно, кого именно ждут.
    """
    room = context.registry.require_room(context.peer)
    if any(name in data and not protocol.valid_count(data[name])
           for name in ("bytes", "total", "speed")):
        raise RoomError(protocol.ERR_BAD_MESSAGE, "недопустимый размер или скорость загрузки")

    # Доклад относится к тому ролику, который участник открыл, и мог
    # разминуться со сменой источника в пути: «готов» прежнего ролика
    # выглядел бы готовностью нового, и хозяин запустил бы просмотр, пока
    # остальные ещё качают. Ревизия обязательна — она есть у любого
    # приложения, которое прошло рукопожатие этой версии протокола.
    revision = protocol.clean_revision(data.get("revision"))
    if revision != room.source.revision:
        return

    previous = (context.peer.download_state, context.peer.buffer_intent)
    previous_numbers = (
        context.peer.download_share, context.peer.download_bytes,
        context.peer.download_total, context.peer.download_speed,
    )
    state = protocol.clean_download_state(data.get("state"))
    intent = protocol.clean_revision(data.get("intent"))
    # Полная копия годна у любой позиции. Готовность окна, наоборот,
    # относится к одной перемотке: доклад с прежним номером не должен
    # выглядеть готовностью после того, как сервер открыл новый барьер.
    if context.peer.download_state == protocol.DOWNLOAD_READY and state in {
        protocol.DOWNLOAD_IDLE,
        protocol.DOWNLOAD_RUNNING,
        protocol.DOWNLOAD_PLAYABLE,
    }:
        state = protocol.DOWNLOAD_READY
    elif state == protocol.DOWNLOAD_PLAYABLE and intent != room.playback.intent:
        state = protocol.DOWNLOAD_RUNNING
    context.peer.download_state = state
    context.peer.download_share = (
        1.0 if state == protocol.DOWNLOAD_READY else protocol.clean_share(data.get("share"))
    )
    context.peer.download_bytes = protocol.clean_count(data.get("bytes"))
    context.peer.download_total = protocol.clean_count(data.get("total"))
    context.peer.download_speed = protocol.clean_count(data.get("speed"))
    # Готовность имеет смысл только для нынешней позиции. Обычный прогресс
    # можно показать и от запоздавшего доклада, но им нельзя закрыть барьер.
    if state == protocol.DOWNLOAD_READY:
        context.peer.buffer_intent = room.playback.intent
    elif intent == room.playback.intent and state == protocol.DOWNLOAD_PLAYABLE:
        context.peer.buffer_intent = intent
    current = (context.peer.download_state, context.peer.buffer_intent)
    numbers = (
        context.peer.download_share, context.peer.download_bytes,
        context.peer.download_total, context.peer.download_speed,
    )
    if (
        current != previous or state == protocol.DOWNLOAD_FAILED
        or str(data.get("state") or "") not in protocol.DOWNLOAD_STATES
    ):
        # Барьер принимается сразу, даже если сводка ждёт медленный сокет.
        await asyncio.gather(
            commit_buffer_if_ready(context.app, room, context.registry),
            broadcast_members(context.app, room, context.registry),
        )
    else:
        if numbers != previous_numbers:
            context.app[MEMBER_PROGRESS_KEY].changed(room)
        await commit_buffer_if_ready(context.app, room, context.registry)


def scheduled_start_delay_ms(peers: list[Peer]) -> int:
    """Один ограниченный запас на доставку PLAY и запуск локальных плееров."""
    network_budget = max(
        (
            peer.rtt_ms / 2 + 2 * peer.jitter_ms + peer.command_latency_ms
            for peer in peers
        ),
        default=0.0,
    )
    return max(150, min(800, int(100 + network_budget)))


def commit_buffer_if_ready(
    app: web.Application,
    room: Room,
    registry: RoomRegistry,
) -> Awaitable[bool]:
    """Единожды запустить подготовленную позицию по серверным часам."""
    if (
        not registry.owns_room(room)
        or not room.playback.pending
        or not room.playback.auto_resume
        or room.waiting_for_buffer(registry.peers_of(room))
    ):
        return _delivery_result(False)
    room.playback.pending = False
    room.playback.auto_resume = False
    room.playback.schedule_start(
        server_time_ms(), scheduled_start_delay_ms(registry.peers_of(room))
    )
    analytics_api.room_event(app, room, None, "barrier_start", {"outcome": "started"})
    delivery = broadcast(
        app,
        room,
        protocol.message(
            protocol.PLAYBACK,
            action=protocol.PLAY,
            by="",
            source_revision=room.source.revision,
            **room.playback.payload(),
        ),
    )
    return _delivery_result(True, delivery)


async def handle_buffer_needed(context: Connection, data: dict[str, Any]) -> None:
    """Общий запас исчерпан: удержать серверную позицию до нового окна."""
    room = context.registry.require_room(context.peer)
    if (
        protocol.clean_revision(data.get("revision")) != room.source.revision
        or protocol.clean_revision(data.get("intent")) != room.playback.intent
        or room.source.empty or room.playback.paused or room.playback.pending
        or context.peer.id in room.buffer_skipped
        or context.peer.download_state not in {protocol.DOWNLOAD_RUNNING, protocol.DOWNLOAD_PLAYABLE}
    ):
        return
    now_ms = server_time_ms()
    room.playback.freeze(now_ms)
    room.hold_start(room.playback.position, now_ms)
    room.renew_buffers(context.registry.peers_of(room))
    analytics_api.room_event(context.app, room, context.peer, "pause", {"reason": "buffer"})
    log.info("Комната %s: общий запас запрошен участником %s, intent=%s",
             room.code, context.peer.id, room.playback.intent)
    await asyncio.gather(
        broadcast(context.app, room, protocol.message(
            protocol.PLAYBACK, action=protocol.PAUSE, by=context.peer.id,
            source_revision=room.source.revision, **room.playback.payload(),
        )),
        broadcast_members(context.app, room, context.registry),
    )


async def handle_buffer_override(context: Connection, data: dict[str, Any]) -> None:
    """Отпустить текущий барьер; явное действие также назначает общий старт.

    Автоматический отказ ждать зависшую загрузку остаётся хозяйским и не
    отменяет ручную паузу. Явно продолжить при недоступном хозяине может
    готовый участник. Все изменения и резервирование кадров — до await.
    """
    room = context.registry.require_room(context.peer)
    if (
        data.get("room") != room.code
        or any(type(data.get(key)) is not int or data[key] != expected for key, expected in (
            ("source_revision", room.source.revision),
            ("revision", room.playback.revision),
            ("intent", room.playback.intent),
        ))
    ):
        log.info("Комната %s: «не ждать» к прежнему состоянию отброшено", room.code)
        return
    if type(data.get("start")) is not bool:
        raise RoomError(protocol.ERR_BAD_MESSAGE, "действие продолжения должно быть флагом")
    peers = context.registry.peers_of(room)
    awaited = room.awaited(peers)
    start = data["start"]
    if (
        (start and context.peer.id not in room.start_permissions(peers, awaited))
        or (not start and not room.is_host(context.peer.id))
    ):
        raise RoomError(protocol.ERR_NOT_HOST, "продолжение без ожидания сейчас недоступно")
    skipped = {peer.id for peer in room.unready_for_buffer(peers)}
    if room.source.empty or (not skipped and not room.playback.pending):
        return
    room.buffer_skipped.update(skipped)
    analytics_api.room_event(context.app, room, context.peer, "continue",
        {"outcome": "accepted", "start": start, "skipped": len(skipped)})
    if start and room.playback.paused:
        room.playback.pending = True
        room.playback.auto_resume = True
    # commit_buffer_if_ready резервирует PLAY синхронно: доставка состава
    # не может пропустить вперёд SEEK/PAUSE, а потом запустить старую позицию.
    delivery = commit_buffer_if_ready(context.app, room, context.registry)
    members = broadcast_members(context.app, room, context.registry)
    log.info("Комната %s: продолжение без ожидания, by=%s, skipped=%s, start=%s, intent=%s",
             room.code, context.peer.id, len(skipped), start, room.playback.intent)
    await _wait_deliveries(delivery, members)


async def handle_control_right(context: Connection, data: dict[str, Any]) -> None:
    """Хозяин выдаёт или отбирает право перематывать — каждому отдельно."""
    room = context.registry.require_host(context.peer)

    peer_id = protocol.clean_id(data.get("peer"))
    target = next(
        (member for member in context.registry.peers_of(room) if member.id == peer_id),
        None,
    )
    if target is None:
        raise RoomError(protocol.ERR_NOT_IN_ROOM, "участник не найден")
    if room.is_host(target.id):
        return  # у хозяина право есть всегда, отбирать его не у кого

    target.can_control = bool(data.get("allowed"))
    analytics_api.room_event(context.app, room, target, "role_transfer",
        {"role": "controller" if target.can_control else "member"})
    await broadcast_members(context.app, room, context.registry)


def peers_state_message(room: Room, peers: list) -> dict[str, Any]:
    """Кадр PEERS_STATE — один на рассылку после доклада и на фоновую.

    Пока кадр собирали в двух местах, поле, добавленное в одно, из другого
    пропадало бы через две секунды — молча.
    """
    awaited = room.awaited(peers)
    starters = room.start_permissions(peers, awaited)
    return protocol.message(
        protocol.PEERS_STATE,
        server_ms=server_time_ms(),
        peers=[room.peer_state(peer, awaited, starters=starters) for peer in peers],
    )


def broadcast_members(
    app: web.Application, room: Room, registry: RoomRegistry
) -> Awaitable[None]:
    """Разослать состав комнаты: доли загрузки и права перемотки."""
    return broadcast(app, room, peers_state_message(room, registry.peers_of(room)))


async def handle_queue_progress(context: Connection, data: dict[str, Any]) -> None:
    """Владелец докладывает, как идёт подготовка его ролика."""
    room = context.registry.require_room(context.peer)

    item = room.item(protocol.clean_id(data.get("id")))
    if item is None:
        # Доклад опоздал: сервер дочитал файл и уже сделал ролик источником
        # (или его убрали), пока последний процент шёл по WebSocket. Отказ
        # показывал владельцу «Этого ролика в очереди уже нет» сразу после
        # успешной отправки. Об уходе ролика клиент узнаёт из QUEUE.
        log.debug("Комната %s: доклад о ролике вне очереди пропущен", room.code)
        return
    if item.owner_id != context.peer.id:
        raise RoomError(protocol.ERR_NOT_OWNER, "докладывать можно только о своём ролике")
    if item.ready:
        # Готовность ставит сервер, приняв файл. Отменить её докладом нельзя:
        # иначе опоздавшее сообщение убрало бы из очереди готовый ролик.
        return

    state = str(data.get("state") or "")
    if state not in protocol.OWNER_REPORTED_STATES:
        raise RoomError(protocol.ERR_BAD_MESSAGE, f"неизвестное состояние: {state}")

    item.state = state
    item.progress = protocol.clean_share(data.get("progress"))
    room.queue_revision += 1
    await broadcast_queue(context.app, room)


async def handle_control(context: Connection, data: dict[str, Any]) -> None:
    action = str(data.get("action") or "")
    if action not in protocol.CONTROL_ACTIONS:
        raise RoomError(protocol.ERR_BAD_MESSAGE, f"неизвестное действие: {action}")

    # Управляет просмотром хозяин и тот, кому он это разрешил. Право одно
    # на всё: старт, стоп и перемотка одинаково двигают просмотр всей
    # комнате, и делить их между собой не за что — галочка у участника
    # называется «управление» и означает ровно это.
    room = context.registry.require_room(context.peer)
    if not room.can_control(context.peer):
        raise RoomError(
            protocol.ERR_NOT_HOST, "управление просмотром не разрешено хозяином"
        )

    now_ms = server_time_ms()
    position = protocol.clean_position(data.get("position"))
    peers = context.registry.peers_of(room)
    stopped = False
    members_changed = False
    if action == protocol.SEEK:
        room.begin_seek(position, now_ms)
        room.renew_buffers(peers)
        members_changed = True
    elif action == protocol.PLAY and room.playback.pending:
        # Позицию барьера держит сервер: запоздавший «играть» не должен
        # подменить только что заказанную перемотку старыми часами
        # отправителя.
        room.playback.set_time(now_ms)
        room.playback.auto_resume = True
    elif action == protocol.PLAY and room.start_must_wait(peers):
        # Кто-то пришёл, пока комната стояла, и окна у него ещё нет:
        # запуск ждёт его так же, как ждёт после перемотки.
        room.hold_start(position, now_ms)
        room.renew_buffers(peers)
        members_changed = True
    elif action == protocol.PLAY:
        room.playback.position = position
        room.playback.schedule_start(now_ms, scheduled_start_delay_ms(peers))
    elif room.playback.pending:
        # Пауза посреди барьера только отменяет автозапуск. Позиция — его:
        # готовность окна докладывали у неё под этим номером, а пауза,
        # разминувшаяся с перемоткой, несёт секунду прежнего места.
        room.playback.auto_resume = False
        room.playback.set_time(now_ms)
    else:
        room.playback.position = position
        room.playback.paused = True
        room.playback.auto_resume = False
        room.playback.set_time(now_ms)
        stopped = True

    payload = protocol.message(
        protocol.PLAYBACK,
        action=action,
        by=context.peer.id,
        source_revision=room.source.revision,
        **room.playback.payload(),
    )
    analytics_api.room_event(context.app, room, context.peer, "control",
        {"action": action, "origin": "core23", "reason": "seek" if action == protocol.SEEK else "manual",
         "pending": room.playback.pending, "playback_revision": room.playback.revision})
    deliveries: list[Awaitable[Any]] = []
    if members_changed:
        deliveries.append(broadcast_members(context.app, room, context.registry))
    deliveries.append(broadcast(context.app, room, payload))
    if stopped:
        # Идущая комната не ждёт никого, а вставшая — тех, кого подождал бы
        # запуск: чьё окно сбилось, пока смотрели.
        deliveries.append(broadcast_members(context.app, room, context.registry))
    if action in {protocol.SEEK, protocol.PLAY}:
        deliveries.append(commit_buffer_if_ready(context.app, room, context.registry))
    await _wait_deliveries(*deliveries)


async def handle_report_state(context: Connection, data: dict[str, Any]) -> None:
    context.peer.position = protocol.clean_position(data.get("position"))
    context.peer.paused = bool(data.get("paused"))
    context.peer.reported_at_ms = server_time_ms()
    context.peer.revision = protocol.clean_revision(data.get("revision"))
    context.peer.rtt_ms = max(0.0, min(5_000.0, protocol.clean_number(data.get("rtt_ms"))))
    context.peer.jitter_ms = max(
        0.0, min(1_000.0, protocol.clean_number(data.get("jitter_ms")))
    )

    # Отчёты приходят раз в пару секунд — этого достаточно, чтобы заметить,
    # что все перешли на новый ролик, и сразу освободить место под следующий.
    room = context.registry.room_of(context.peer)
    if room is not None:
        if (
            room.playback.start_at_mono_ms
            and protocol.clean_timestamp(data.get("start_at_mono_ms"))
            == room.playback.start_at_mono_ms
        ):
            context.peer.command_latency_ms = max(
                0.0, min(1_000.0, protocol.clean_number(data.get("command_latency_ms")))
            )
            context.peer.start_lateness_ms = max(
                -5_000.0,
                min(5_000.0, protocol.clean_number(data.get("start_lateness_ms"))),
            )
        await release_retired(context.app, room)


async def handle_ping(context: Connection, data: dict[str, Any]) -> None:
    received_ms = server_mono_ms()
    sequence = protocol.clean_revision(data.get("seq"))
    sent_ms = protocol.clean_timestamp(data.get("t1"))
    if not sequence or not sent_ms:
        raise RoomError(protocol.ERR_BAD_MESSAGE, "неверный ping")
    await context.send(
        protocol.message(
            protocol.PONG,
            seq=sequence,
            t1=sent_ms,
            t2=received_ms,
            t3=server_mono_ms(),
        )
    )


HANDLERS = {
    protocol.HELLO: handle_hello,
    protocol.CREATE_ROOM: handle_create_room,
    protocol.JOIN_ROOM: handle_join_room,
    protocol.LEAVE_ROOM: handle_leave_room,
    protocol.HANDOFF_PREPARE: handle_handoff_prepare,
    protocol.HANDOFF_CANCEL: handle_handoff_cancel,
    protocol.HANDOFF_COMPLETE: handle_handoff_complete,
    protocol.SET_SOURCE: handle_set_source,
    protocol.CLEAR_SOURCE: handle_clear_source,
    protocol.CONTROL: handle_control,
    protocol.REPORT_STATE: handle_report_state,
    protocol.PING: handle_ping,
    protocol.QUEUE_ADD: handle_queue_add,
    protocol.QUEUE_REMOVE: handle_queue_remove,
    protocol.QUEUE_CLEAR_MINE: handle_queue_clear_mine,
    protocol.QUEUE_MOVE: handle_queue_move,
    protocol.QUEUE_PROGRESS: handle_queue_progress,
    protocol.NEXT: handle_next,
    protocol.DOWNLOAD_REPORT: handle_download_report,
    protocol.BUFFER_NEEDED: handle_buffer_needed,
    protocol.BUFFER_OVERRIDE: handle_buffer_override,
    protocol.CONTROL_RIGHT: handle_control_right,
    protocol.SET_ROOM_PRIVATE: handle_set_room_private,
}

# До приветствия разрешены только приветствие и проверка связи.
BEFORE_HELLO = frozenset({protocol.HELLO, protocol.PING})

# Отказ тому, кто заговорил раньше приветствия. Одна строка на оба места,
# где это проверяется: первый кадр соединения и все следующие.
GREET_FIRST = "сначала нужно поздороваться"


def drop_queue_of(app: web.Application, room: Room, peer_id: str) -> Awaitable[None]:
    """Убрать из очереди всё, что добавил участник, и освободить его место.

    Одно место на два повода: человек вышел из комнаты или передумал
    смотреть свой сезон. Забыть про файлы во втором случае значило бы
    держать место до самого закрытия комнаты.
    """
    removed = room.drop_items_of(peer_id)
    for item in removed:
        room.retire_again(item.media_id)
    return _release_items(app, room, removed)


async def _release_items(app: web.Application, room: Room, items: list[QueueItem]) -> None:
    for item in items:
        await release_item_media(app, room, item)


async def release_item_media(app: web.Application, room: Room, item: QueueItem) -> None:
    """Освободить файл элемента очереди, если он загружен.

    Одно правило на три повода — убрали элемент, вышли из комнаты,
    передумали смотреть своё. И одно поведение при отказе диска: файл
    возвращается в очередь на удаление, как у досмотренных роликов, —
    иначе он навсегда занял бы одно из мест комнаты.
    """
    # Докачка ещё не успела выдать ``media_id``, но её .part уже занимает
    # место и держит бронь комнаты. Снять её надо тем же путём, что и
    # готовый файл: при удалении элемента, выходе владельца и закрытии
    # комнаты.
    media_id = item.media_id
    room.retire_again(media_id)
    await abort_item_upload(app, room, item, wait=bool(media_id))
    if not media_id:
        return
    await release_room_media(app, room, media_id)


def announce_departure(
    app: web.Application,
    peer: Peer,
    room: Room,
) -> Awaitable[None]:
    """Сообщить оставшимся, что участник вышел и, возможно, сменился хозяин.

    Заодно очередь избавляется от его роликов: готовить их больше некому, а
    загруженные файлы держали бы место до самого закрытия комнаты.
    """
    cleanup = drop_queue_of(app, room, peer.id)

    left = broadcast(
        app,
        room,
        protocol.message(
            protocol.PEER_LEFT,
            peer_id=peer.id,
            host=room.host_id,
            members=len(room.member_ids),
        ),
    )
    queue = broadcast_queue(app, room)
    committed = commit_buffer_if_ready(app, room, app[REGISTRY_KEY])
    return _wait_deliveries(left, queue, committed, cleanup)


# ---------------------------------------------------------------- соединение


class Connection:
    """Одно WebSocket-соединение и его участник."""

    def __init__(
        self,
        app: web.Application,
        socket: web.WebSocketResponse,
        *,
        remote_ip: str = "unknown",
    ) -> None:
        self.app = app
        self.socket = socket
        self.registry: RoomRegistry = app[REGISTRY_KEY]
        self.remote_ip = remote_ip
        self.peer = Peer(id=uuid.uuid4().hex[:12], remote_ip=remote_ip)
        self.analytics_started_ms = time.monotonic_ns() / 1_000_000
        self.command_lock = asyncio.Lock()
        self.operation_stream = analytics_api.OperationStream()
        self.greeted = False
        self.failed_joins: deque[float] = deque()
        self.message_times: deque[float] = deque()
        self.action_times: dict[str, deque[float]] = defaultdict(deque)
        self.rate_limit_notified = False
        self.upload_token = secrets.token_urlsafe(32)
        if analytics_api.CONNECTIONS_KEY in app:
            app[analytics_api.CONNECTIONS_KEY][socket] = self

    def send(self, payload: dict[str, Any]) -> Coroutine[Any, Any, None]:
        return send_to(self.socket, payload, valid=self.owns_peer_lease)

    def owns_peer_lease(self) -> bool:
        return (self.registry.peer(self.peer.id) is self.peer
                and self.app[SOCKETS_KEY].get(self.peer.id) is self.socket)

    def send_room(self, room: Room, payload: dict[str, Any]) -> Coroutine[Any, Any, None]:
        return send_to(self.socket, payload, valid=room_delivery_guard(
            self.app, room, self.peer.id, self.socket,
        ))

    def registry_peers(self, room: Room) -> dict[str, Peer]:
        return {peer.id: peer for peer in self.registry.peers_of(room)}

    def rebind_peer(self, peer: Peer) -> web.WebSocketResponse | None:
        """Передать логического участника новому WebSocket.

        Возвращает прежний транспорт, чтобы HELLO закрыл его после WELCOME.
        Карта сокетов одновременно служит lease: finally вытесненного
        соединения не имеет права отключать уже восстановленного участника.
        """
        provisional_id = self.peer.id
        sockets: dict[str, web.WebSocketResponse] = self.app[SOCKETS_KEY]
        displaced = sockets.get(peer.id)
        sockets.pop(provisional_id, None)
        # Старый HTTP-токен больше не должен начинать новые запросы после
        # передачи сеанса. Уже пишущийся кусок сам завершится или оборвётся,
        # а клиент продолжит его с выданным ниже новым токеном и offset.
        tokens: dict[str, str] = self.app[TOKENS_KEY]
        for token, owner in list(tokens.items()):
            if owner == peer.id:
                tokens.pop(token, None)
        self.peer = peer
        self.analytics_started_ms = time.monotonic_ns() / 1_000_000
        peer.remote_ip = self.remote_ip
        sockets[peer.id] = self.socket
        tokens[self.upload_token] = peer.id
        log.info("Соединение %s восстановило участника %s", provisional_id, peer.id)
        return displaced if displaced is not self.socket else None

    def action_allowed(self, action: str, limit: int, *, now: float | None = None) -> bool:
        moment = time.monotonic() if now is None else now
        return within_limit(self.action_times[action], limit, ACTION_WINDOW_SECONDS, moment)

    def require_source_change(self) -> Room:
        """Хозяин меняет ролик комнаты — и не слишком часто.

        Одно правило на три обработчика (задать, убрать, следующий): ключ
        окна и предел были переписаны в каждом, и опечатка в ключе дала бы
        одному из них отдельное окно — защита ослабла бы молча.
        """
        room = self.registry.require_host(self.peer)
        if not self.action_allowed("source", MAX_SOURCE_ACTIONS_PER_WINDOW):
            raise RoomError(protocol.ERR_RATE_LIMIT, "слишком часто меняется источник")
        return room

    async def admit_message(self) -> bool:
        """Учесть сообщение в окне частоты. False — шквал, отвечать не надо."""
        now = time.monotonic()
        if not within_limit(
            self.message_times, MAX_MESSAGES_PER_WINDOW, MESSAGE_RATE_WINDOW_SECONDS, now
        ):
            # Сказать об этом нужно один раз: сообщение о шквале, посланное
            # на каждое сообщение шквала, — это второй шквал.
            if not self.rate_limit_notified:
                self.rate_limit_notified = True
                await self.send(
                    protocol.error_message(
                        protocol.ERR_RATE_LIMIT, "слишком много сообщений за короткое время"
                    )
                )
            return False
        self.rate_limit_notified = False
        return True

    async def dispatch(self, raw: str) -> None:
        store = self.app.get(analytics_api.ANALYTICS_KEY)
        if store:
            store.emit("ws_request_bytes", len(raw.encode("utf-8")), "json")
        if not await self.admit_message():
            return

        try:
            data = protocol.decode(raw)
        except protocol.ProtocolError as exc:
            if store:
                store.emit("security_refusal", 1, "invalid_frame")
            await self.send(protocol.error_message(protocol.ERR_BAD_MESSAGE, str(exc)))
            return

        await self.dispatch_decoded(data)

    async def dispatch_decoded(self, data: dict[str, Any]) -> None:
        """Обработать уже разобранное сообщение.

        Первый кадр соединения разбирает websocket_handler: ему нужны тип и
        версия до того, как участник займёт место. Разбирать ту же строку
        второй раз и проверять версию второй раз незачем — две проверки
        одного и того же расходятся молча.
        """
        kind = data["t"]
        store = self.app.get(analytics_api.ANALYTICS_KEY)
        if store:
            store.emit("protocol_message", 1, kind if kind in HANDLERS else "unknown")
        if self.greeted and self.app[SOCKETS_KEY].get(self.peer.id) is not self.socket:
            # Между сменой сетевого интерфейса и close старого TCP в его
            # буфере могли остаться команды. Lease уже у нового транспорта:
            # проигрывать запоздавшие seek/pause от вытесненного сокета нельзя.
            log.info("Пропущен кадр вытесненного соединения %s", self.peer.id)
            return
        if self.greeted and kind == protocol.HELLO:
            await self.send(
                protocol.error_message(
                    protocol.ERR_BAD_MESSAGE,
                    "повторное приветствие в одном соединении запрещено",
                )
            )
            return
        handler = HANDLERS.get(kind)
        if handler is None:
            await self.send(
                protocol.error_message(protocol.ERR_BAD_MESSAGE, f"неизвестный тип: {kind}")
            )
            return

        if not self.greeted and kind not in BEFORE_HELLO:
            await self.send(
                protocol.error_message(protocol.ERR_BAD_MESSAGE, GREET_FIRST)
            )
            return

        async with self.command_lock:
            # HTTP can own the handler while this reader waits. A transport
            # replacement during that await must not dispatch its stale frame.
            if self.greeted and not self.owns_peer_lease():
                return
            try:
                await handler(self, data)
            except RoomError as exc:
                await self.send(
                    protocol.error_message(
                        exc.code,
                        exc.details,
                        request_id=protocol.clean_id(data.get("request_id")),
                    )
                )


async def websocket_handler(request: web.Request) -> web.WebSocketResponse:
    if request.app[SHUTTING_DOWN_KEY].is_set():
        raise web.HTTPServiceUnavailable(text="Сервер завершает работу.")
    guard: AbuseGuard = request.app[ABUSE_KEY]
    remote_ip = _remote_ip(request)
    if not guard.admit_pending(remote_ip):
        raise web.HTTPServiceUnavailable(
            text="Слишком много незавершённых подключений. Повторите позже."
        )
    pending_active = True

    def release_pending() -> None:
        nonlocal pending_active
        if pending_active:
            guard.release_pending(remote_ip)
            pending_active = False

    socket = web.WebSocketResponse(heartbeat=30.0, max_msg_size=protocol.MAX_MESSAGE_BYTES)
    try:
        await socket.prepare(request)
    except BaseException:
        release_pending()
        raise

    request.app[ALL_SOCKETS_KEY].add(socket)
    connection = Connection(request.app, socket, remote_ip=remote_ip)
    registry: RoomRegistry = request.app[REGISTRY_KEY]
    peer_registered = False

    try:
        if request.app[SHUTTING_DOWN_KEY].is_set():
            await _close_socket(socket, code=1001, message=b"server shutdown")
            return socket
        try:
            first = await asyncio.wait_for(socket.receive(), timeout=HELLO_TIMEOUT_SECONDS)
        except asyncio.TimeoutError:   # на 3.10 это не встроенный TimeoutError
            release_pending()
            await socket.close(code=1008, message=b"hello timeout")
            return socket
        if first.type != WSMsgType.TEXT:
            release_pending()
            await socket.close(code=1008, message=b"text hello required")
            return socket
        try:
            first_data = protocol.decode(first.data)
        except protocol.ProtocolError:
            release_pending()
            await socket.close(code=1008, message=b"invalid hello")
            return socket
        if first_data.get("t") != protocol.HELLO:
            await send_to(
                socket,
                protocol.error_message(
                    protocol.ERR_BAD_MESSAGE,
                    GREET_FIRST,
                ),
            )
            release_pending()
            await socket.close(code=1008, message=b"hello required")
            return socket
        # Неверная версия не становится полноценным Peer. Иначе атакующий
        # мог один раз прислать отвергнутый HELLO, затем поддерживать heartbeat
        # и бессрочно занимать глобальный/IP slot.
        if first_data.get("version") != protocol.PROTOCOL_VERSION:
            await send_to(
                socket,
                protocol.error_message(
                    protocol.ERR_VERSION,
                    (
                        f"сервер говорит на версии {protocol.PROTOCOL_VERSION}, "
                        f"клиент на {first_data.get('version')}"
                    ),
                ),
            )
            release_pending()
            await socket.close(code=1008, message=b"unsupported version")
            return socket
        # Reconnect заменяет уже учтённого логического участника. При полном
        # сервере и при смене интерфейса на IP с заполненной квотой он не
        # должен отбрасываться раньше, чем HELLO предъявит одноразовый секрет.
        # Неизвестный/истёкший токен льготы не даёт и проходит обычные лимиты.
        resume_token = protocol.clean_text(first_data.get("resume_token"), 128)
        handoff_requested = first_data.get("handoff") is True
        replacing_peer = bool(resume_token) and registry.can_resume(
            resume_token, handoff=handoff_requested
        )
        if not replacing_peer and not guard.admit_peer(remote_ip, registry.peer_count):
            release_pending()
            await socket.close(code=1013, message=b"server busy")
            return socket

        release_pending()
        registry.add_peer(connection.peer)
        guard.add_peer(remote_ip)
        peer_registered = True
        request.app[SOCKETS_KEY][connection.peer.id] = socket
        request.app[TOKENS_KEY][connection.upload_token] = connection.peer.id
        log.info("Подключение %s (всего %s)", connection.peer.id, registry.peer_count)
        # Первый кадр уже разобран, но в окно частоты входит наравне со
        # всеми: иначе шквал начинался бы на одно сообщение позже.
        if await connection.admit_message():
            await connection.dispatch_decoded(first_data)

        async for message in socket:
            if message.type == WSMsgType.TEXT:
                await connection.dispatch(message.data)
            elif message.type == WSMsgType.ERROR:
                log.warning("Соединение %s: %s", connection.peer.id, socket.exception())
                break
            elif message.type in (WSMsgType.CLOSE, WSMsgType.CLOSING, WSMsgType.CLOSED):
                break
    finally:
        request.app[ALL_SOCKETS_KEY].discard(socket)
        request.app[analytics_api.CONNECTIONS_KEY].pop(socket, None)
        release_pending()
        if peer_registered:
            sockets: dict[str, web.WebSocketResponse] = request.app[SOCKETS_KEY]
            owns_peer_lease = sockets.get(connection.peer.id) is socket
            if owns_peer_lease:
                sockets.pop(connection.peer.id, None)
            request.app[TOKENS_KEY].pop(connection.upload_token, None)
            guard.release_peer(remote_ip)
            if not owns_peer_lease:
                log.info(
                    "Вытесненное соединение %s закрыто без отключения участника",
                    connection.peer.id,
                )
            else:
                room = registry.room_of(connection.peer)
                analytics_api.room_event(request.app, room, connection.peer, "disconnect",
                    {"reason": "handoff" if connection.peer.handoff_away else "unexpected"})
                if room is None:
                    registry.disconnect(connection.peer.id)
                    log.info(
                        "Отключение %s (осталось %s)",
                        connection.peer.id,
                        registry.peer_count,
                    )
                else:
                    # Место в комнате держится grace-период: обрыв связи не
                    # должен выглядеть уходом. Не вернулся — выведет
                    # `expire_disconnected` и объявит уход комнате.
                    registry.detach(connection.peer.id)
                    log.info(
                        "Связь с %s оборвалась; место в комнате %s временно сохранено",
                        connection.peer.id,
                        room.code,
                    )
                    paused_payload = hold_for_return_frame(room, registry, connection.peer)

                    deliveries: list[Awaitable[Any]] = []
                    if paused_payload is not None:
                        deliveries.append(broadcast(request.app, room, paused_payload))
                        log.info("Комната %s остановлена до возвращения %s",
                                 room.code, connection.peer.id)
                    deliveries.extend((
                        broadcast_members(request.app, room, registry),
                        commit_buffer_if_ready(request.app, room, registry),
                    ))
                    await finish_even_if_cancelled(_wait_deliveries(*deliveries))

    return socket


def _usage_and_limit(
    storage: MediaStorage, rooms: int, snapshot: UsageSnapshot
) -> tuple[UsageSnapshot, int, Space]:
    """Занятое место, текущий предел и наше место — из одного снимка.

    ``/watch/healthz`` открыт наружу без авторизации, а обход стоит одного
    ``stat`` на каждый файл. Снимок коротко кешируется и делится между
    одновременными запросами, чтобы чужой запрос не занимал диск VPS.
    """
    return (
        snapshot,
        storage.upload_limit(snapshot=snapshot, rooms=rooms),
        storage.space(snapshot=snapshot, rooms=rooms),
    )


def _health_room(request: web.Request, registry: RoomRegistry) -> Room | None:
    """Комната владельца bearer-токена или ``None`` для публичного запроса."""
    peer_id = request.app[TOKENS_KEY].get(_bearer_token(request))
    peer = registry.peer(peer_id or "")
    return registry.room_of(peer) if peer is not None else None


def _storage_bar_items(snapshot: UsageSnapshot, room: Room) -> list[dict[str, Any]]:
    """Файлы только этой комнаты — с названиями для её участников.

    Health остаётся публичным для проверки установки. Подробности появляются
    только с действующим токеном участника. Чужие комнаты сюда не попадают
    вообще: участнику важна его квота, а не устройство чужих очередей.
    """
    titles = {
        item.media_id: item.title
        for item in room.queue
        if item.media_id and item.title
    }
    if room.source.media_id and room.source.title:
        titles[room.source.media_id] = room.source.title

    rows: list[dict[str, Any]] = []
    ordered = sorted(
        (item for item in snapshot.items if item.room_code == room.code),
        key=lambda item: item.media_id,
    )
    for item in ordered:
        title = titles.get(item.media_id, "") or item.title
        if not title:
            title = (
                "Загрузка вашей комнаты"
                if item.partial
                else "Ролик вашей комнаты"
            )
        opaque_id = hashlib.sha256(
            f"{room.code}\0{item.media_id}".encode()
        ).hexdigest()[:16]
        rows.append(
            {
                "id": opaque_id,
                "title": protocol.clean_text(title, protocol.MAX_TITLE_LENGTH),
                "bytes": max(0, int(item.size)),
                "mine": True,
                "uploading": item.partial,
            }
        )

    if len(rows) > MAX_STORAGE_BAR_ITEMS:
        kept = rows[: MAX_STORAGE_BAR_ITEMS - 1]
        tail = rows[MAX_STORAGE_BAR_ITEMS - 1 :]
        tail_id = hashlib.sha256(
            f"{room.code}\0storage-bar-tail".encode()
        ).hexdigest()[:16]
        kept.append(
            {
                # Клиент принимает только безопасные hex-id, как и для
                # обычных media_id. Агрегированный хвост — такой же
                # стабильный элемент полосы, а не особый строковый маркер.
                "id": tail_id,
                "title": f"Остальные ролики вашей комнаты: {len(tail)}",
                "bytes": sum(int(item["bytes"]) for item in tail),
                "mine": True,
                "uploading": any(bool(item["uploading"]) for item in tail),
            }
        )
        return kept
    return rows


def _listed_rooms(registry: RoomRegistry) -> list[tuple[Room, Peer]]:
    """Открытые непустые комнаты с хозяином — всё, что видно анонимно."""
    listed: list[tuple[Room, Peer]] = []
    for room in registry.rooms():
        if room.private or not room.member_ids:
            continue
        host = registry.peer(room.host_id)
        if host is not None:
            listed.append((room, host))
    return listed


def _public_rooms(
    listed: list[tuple[Room, Peer]], snapshot: UsageSnapshot, room_share: int, free: int
) -> list[dict[str, Any]]:
    """Безопасный discovery-снимок только открытых непустых комнат.

    Код публичной комнаты является адресом входа и потому публикуется.
    Приватные комнаты отсекаются до построения строки: ни имя хозяина, ни
    размер роликов, ни сам факт комнаты наружу не просачиваются.
    """
    rows: list[tuple[float, dict[str, Any]]] = []
    for room, host in listed:
        used = max(
            0,
            int(snapshot.bytes_by_room.get(room.code, 0))
            + int(snapshot.outstanding_by_room.get(room.code, 0)),
        )
        allocated = max(0, int(room_share))
        rows.append(
            (
                room.created_at,
                {
                    "code": room.code,
                    "name": protocol.clean_peer_name(host.name),
                    "participants": min(
                        len(room.member_ids), protocol.MAX_ROOM_MEMBERS
                    ),
                    "max_participants": protocol.MAX_ROOM_MEMBERS,
                    "used_bytes": used,
                    "allocated_bytes": allocated,
                    "available_bytes": min(
                        max(0, int(free)), max(0, allocated - used)
                    ),
                    "title": protocol.clean_text(
                        room.source.title, protocol.MAX_TITLE_LENGTH
                    ),
                },
            )
        )
    # Новые комнаты наверху; сортировка выполняется после единственного
    # линейного прохода, а при MAX_ROOMS=500 практически бесплатна.
    rows.sort(key=lambda pair: pair[0], reverse=True)
    return [row for _created_at, row in rows]


async def health_handler(request: web.Request) -> web.Response:
    registry: RoomRegistry = request.app[REGISTRY_KEY]
    storage: MediaStorage = request.app[STORAGE_KEY]
    guard: AbuseGuard = request.app[ABUSE_KEY]
    if not guard.health_allowed(_remote_ip(request)):
        return web.json_response(
            {"error": "Слишком много проверок состояния. Повторите позже."},
            status=429,
            headers={"Retry-After": "10"},
        )
    task_failures = request.app.get(TASK_FAILURES_KEY) or []
    snapshot = await request.app[HEALTH_CACHE_KEY].get()
    listed = _listed_rooms(registry)
    room = _health_room(request, registry)
    # Доля комнаты делится по числу комнат. Посчитанная по всем, она выдала
    # бы анонимному наблюдателю, сколько приватных комнат на сервере:
    # «доля» падала вдвое от одного их появления. Поэтому анонимно — только
    # по видимым открытым комнатам. Участнику — настоящие числа: по ним
    # сервер примет его ролик, а число комнат он и так получил бы делением
    # доли на свой остаток.
    counted = registry.room_count if room is not None else len(listed)
    snapshot, limit, place = _usage_and_limit(storage, counted, snapshot)
    details = _storage_bar_items(snapshot, room) if room is not None else []
    room_used = (
        snapshot.bytes_by_room.get(room.code, 0)
        + snapshot.outstanding_by_room.get(room.code, 0)
        if room is not None
        else 0
    )
    room_available = (
        min(place.free, max(0, place.room_share - room_used))
        if room is not None
        else 0
    )
    public_rooms = _public_rooms(listed, snapshot, place.room_share, place.free)
    # Общие счётчики тоже являются discovery-данными. Если вернуть сюда
    # registry.room_count/peer_count, пустой public_rooms вместе с rooms=1
    # раскроет сам факт приватной комнаты. Квота анонимно делится тоже
    # только по открытым комнатам — см. выше.
    public_peers = sum(int(row["participants"]) for row in public_rooms)
    return web.json_response(
        {
            "status": "degraded" if task_failures else "ok",
            "version": protocol.PROTOCOL_VERSION,
            "rooms": len(public_rooms),
            "peers": public_peers,
            "server_ms": server_time_ms(),
            "temporary_media_bytes": snapshot.total,
            "upload_max_bytes": limit,
            # Место на диске: по нему хозяин сервера выбирает размер
            # комнаты. Без этих чисел он выставляет предел вслепую.
            "disk_free_bytes": place.disk_free,
            "disk_total_bytes": place.disk_total,
            # Место глазами сервера — то, что он и покажет, и примет.
            # Диск тома больше свободного места роликов почти вдвое:
            # часть его не наша ни при каких обстоятельствах, и писать
            # её человеку как доступную значит обещать несуществующее.
            "space_total_bytes": place.capacity,
            "space_free_bytes": place.free,
            "room_share_bytes": place.room_share,
            "room_limit_bytes": storage.max_file_bytes,
            # Discovery для сохранённых серверов. Приватные комнаты сюда
            # не входят; их код принимается только явным JOIN как пароль.
            "public_rooms": public_rooms,
            # Участник получает только свою квоту и свои файлы. В публичном
            # healthz подробных ключей нет; чужие комнаты не перечисляются.
            **(
                {
                    "room_used_bytes": room_used,
                    "room_available_bytes": room_available,
                    "storage_items": details,
                }
                if room is not None
                else {}
            ),
            "background_failures": list(task_failures),
        }
    )


# ---------------------------------------------------------------- личные видео


def _bearer_token(request: web.Request) -> str:
    value = request.headers.get("Authorization", "")
    prefix = "Bearer "
    return value[len(prefix) :].strip() if value.startswith(prefix) else ""


def _authenticated_member(request: web.Request) -> tuple[Peer, Room]:
    """Загружает не хозяин, а владелец элемента очереди.

    Права хозяина здесь ни при чём: ролики в очередь ставят все участники,
    и смена хозяина посреди закачки не должна её обрывать.
    """
    peer = _authenticated_peer(request)
    try:
        room = request.app[REGISTRY_KEY].require_room(peer)
    except RoomError as exc:
        message = protocol.ERROR_MESSAGES.get(exc.code, "Нет прав на загрузку.")
        raise StorageError(409, message) from exc
    return peer, room


def _authenticated_peer(request: web.Request) -> Peer:
    """Действующий HTTP-токен живого WebSocket, без требования комнаты."""
    peer_id = request.app[TOKENS_KEY].get(_bearer_token(request))
    peer = request.app[REGISTRY_KEY].peer(peer_id or "")
    if peer is None:
        raise StorageError(401, "Подключение к серверу устарело. Переподключитесь.")
    return peer


def _valid_diagnostic(data: Any) -> bool:
    """Принимать только ограниченные поля, без произвольных вложений."""
    if not isinstance(data, dict) or set(data) != {
        "id", "protocol", "app_version", "build", "platform",
        "error", "traceback", "log_tail", "actions",
    }:
        return False
    if not isinstance(data["id"], str) or not _REPORT_ID.fullmatch(data["id"]):
        return False
    if type(data["protocol"]) is not int or data["protocol"] != protocol.PROTOCOL_VERSION:
        return False
    for name, limit in (
        ("app_version", 32), ("build", 32), ("platform", 64),
        ("error", 2048), ("traceback", 32 * 1024), ("log_tail", 160 * 1024),
    ):
        if not isinstance(data[name], str) or len(data[name]) > limit:
            return False
    actions = data["actions"]
    return (
        isinstance(actions, list)
        and len(actions) <= 30
        and all(isinstance(item, str) and len(item) <= 80 for item in actions)
    )


def _unique_json_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for name, value in pairs:
        if name in result:
            raise ValueError("повторный ключ JSON")
        result[name] = value
    return result


async def diagnostics_handler(request: web.Request) -> web.Response:
    """Принять отчёт от живого проверенного соединения без входа в комнату."""
    def refusal(message: str, status: int) -> web.Response:
        response = web.json_response({"error": message}, status=status)
        # У отказа может остаться медленное непрочитанное тело. Keep-alive
        # не должен заставлять aiohttp дочитывать его ради следующего запроса.
        response.force_close()
        return response

    if request.app[SHUTTING_DOWN_KEY].is_set():
        return refusal("Сервер завершает работу.", 503)
    try:
        peer = _authenticated_peer(request)
    except StorageError as error:
        return _storage_error(error)
    if request.content_type != "application/json":
        return refusal("Нужен JSON.", 415)
    if request.content_length is not None and request.content_length > MAX_REPORT_BYTES:
        return refusal("Отчёт слишком большой.", 413)

    readers: dict[str, int] = request.app[DIAGNOSTIC_READERS_KEY]
    if (
        sum(readers.values()) >= MAX_DIAGNOSTIC_READERS
        or readers.get(peer.id, 0) >= MAX_DIAGNOSTIC_READERS_PER_PEER
    ):
        return refusal("Сервер временно занят.", 429)
    now = time.monotonic()
    source = _source_key(peer.remote_ip)
    attempt_bucket = _diagnostic_bucket(request.app[DIAGNOSTIC_ATTEMPTS_KEY], source, now)
    if attempt_bucket is None or not within_limit(
        attempt_bucket, MAX_DIAGNOSTIC_ATTEMPTS_PER_SOURCE, DIAGNOSTIC_RATE_WINDOW_SECONDS, now,
    ):
        return refusal("Слишком много запросов диагностики.", 429)
    rates: dict[str, deque[float]] = request.app[DIAGNOSTIC_RATES_KEY]

    def accepted_budget(now: float, *, record: bool = False) -> bool:
        # Проверить можно до чтения тела, списать — только после валидации.
        source_limit = min(MAX_DIAGNOSTICS_PER_SOURCE, max(1, MAX_DIAGNOSTICS_GLOBAL * 2 // 3))
        budgets = (
            (_diagnostic_bucket(rates, peer.id, now), MAX_DIAGNOSTICS_PER_PEER),
            (_diagnostic_bucket(request.app[DIAGNOSTIC_SOURCE_RATES_KEY], source, now), source_limit),
            (request.app[DIAGNOSTIC_GLOBAL_RATE_KEY], MAX_DIAGNOSTICS_GLOBAL),
        )
        if any(events is None or not within_limit(
            events, limit, DIAGNOSTIC_RATE_WINDOW_SECONDS, now, record=False,
        ) for events, limit in budgets):
            return False
        if record:
            for events, _limit in budgets:
                assert events is not None
                events.append(now)
        return True

    if not accepted_budget(now):
        return refusal("Слишком много отчётов.", 429)
    # До этой точки нет await: допуск и занятие slot атомарны
    # в цикле событий. Очередь semaphore перед чтением тела не создаётся.
    readers[peer.id] = readers.get(peer.id, 0) + 1

    def release_slot(job: asyncio.Task[Any] | None = None) -> None:
        if job is not None:
            # При отмене handler shield оставляет дисковую работу жить до
            # завершения. Её исключение не должно остаться непрочитанным.
            with contextlib.suppress(asyncio.CancelledError):
                job.exception()
        remaining = readers.get(peer.id, 0) - 1
        if remaining > 0:
            readers[peer.id] = remaining
        else:
            readers.pop(peer.id, None)

    work: asyncio.Task[Any] | None = None
    try:
        body = bytearray()
        deadline = time.monotonic() + DIAGNOSTIC_TOTAL_TIMEOUT_SECONDS
        iterator = request.content.iter_chunked(64 * 1024).__aiter__()
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return refusal("Истекло время приёма отчёта.", 408)
            try:
                chunk = await asyncio.wait_for(
                    anext(iterator),
                    timeout=min(remaining, DIAGNOSTIC_IDLE_TIMEOUT_SECONDS),
                )
            except StopAsyncIteration:
                break
            except asyncio.TimeoutError:
                return refusal("Истекло время приёма отчёта.", 408)
            body.extend(chunk)
            if len(body) > MAX_REPORT_BYTES:
                return refusal("Отчёт слишком большой.", 413)
        raw = bytes(body)
        try:
            data = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique_json_object)
        except (UnicodeDecodeError, ValueError, RecursionError):
            return refusal("Неверный JSON.", 400)
        if not _valid_diagnostic(data):
            return refusal("Неверный формат отчёта или версия.", 400)
        if not accepted_budget(time.monotonic(), record=True):
            return refusal("Слишком много отчётов.", 429)
        work = asyncio.create_task(
            asyncio.to_thread(request.app[DIAGNOSTICS_KEY].store, raw, data["id"], sender=source)
        )
        # Slot принадлежит fsync до фактического выхода, даже если клиент
        # отменил запрос: повторные cancel не накапливают to_thread очередь.
        work.add_done_callback(release_slot)
        try:
            await asyncio.shield(work)
        except DiagnosticStorageError as error:
            return web.json_response({"error": str(error)}, status=507)
        except OSError:
            log.exception("Не удалось сохранить диагностический пакет")
            return web.json_response({"error": "Сервер не сохранил отчёт."}, status=500)
        return web.json_response({"id": data["id"]}, status=201)
    finally:
        if work is None:
            release_slot()


def _storage_error(error: StorageError) -> web.Response:
    payload: dict[str, Any] = {"error": error.message}
    if error.code:
        payload["code"] = error.code
    return web.json_response(payload, status=error.status)


def _public_base(request: web.Request) -> str:
    """Внешний адрес личного видео. Уходит в ``SOURCE`` всей комнате.

    Только проверенная конфигурация администратора. Даже публичный Host
    или X-Forwarded-* участника не определяет адрес публикации.
    """
    storage: MediaStorage = request.app[STORAGE_KEY]
    candidate = storage.public_base
    if not candidate or protocol.clean_url(candidate) != candidate:
        raise StorageError(
            500,
            "Сервер не знает своего внешнего адреса и не может принять видео. "
            "Администратору: задайте WATCHSYNC_PUBLIC_BASE.",
        )
    return candidate


def _upload_limits(
    storage: MediaStorage,
    room_code: str,
    rooms: int,
    *,
    place_promised: bool = False,
    its_turn: bool = True,
    snapshot: UsageSnapshot | None = None,
) -> dict[str, Any]:
    """Оба предела за один обход дерева: и текущий, и принципиальный.

    ``its_turn`` — очередь этого ролика занимать место. Не его — предел
    нулевой, и клиент ждёт. Потолок подготовки при этом остаётся полным:
    готовить ролик нужно заранее и в полном качестве, ждёт только
    отправка.

    ``waits`` — почему файл может не влезть, словом из ``ITEM_WAITS``.
    Владелец показывает его себе и докладывает комнате: пока причина была
    одна на всё, человек читал «ждёт места на сервере» рядом с десятью
    свободными гигабайтами.
    """
    snapshot = snapshot if snapshot is not None else storage.usage_snapshot()
    if not its_turn:
        waits = protocol.ITEM_WAITS_TURN
    elif storage.no_slot(room_code, snapshot=snapshot, place_promised=place_promised):
        waits = protocol.ITEM_NO_SLOT
    else:
        waits = protocol.ITEM_NO_SPACE
    return {
        "max_bytes": storage.upload_limit(
            room_code, snapshot=snapshot, place_promised=place_promised, rooms=rooms
        ) if its_turn else 0,
        "ceiling": storage.file_ceiling(snapshot=snapshot, rooms=rooms),
        "expires_after_seconds": storage.max_age_seconds,
        "waits": waits,
    }


async def upload_limit_handler(request: web.Request) -> web.Response:
    try:
        peer, room = _authenticated_member(request)
        storage: MediaStorage = request.app[STORAGE_KEY]
        snapshot = await request.app[HEALTH_CACHE_KEY].get()
        if peer.room_code != room.code or request.app[REGISTRY_KEY].peer(peer.id) is not peer:
            raise StorageError(409, "Участник уже покинул комнату.")
        # Спрашивают всегда про конкретный ролик очереди. Если ему уступит
        # место сосед подальше, отвечать «мест нет» нельзя: клиент повторяет
        # вопрос, а не идёт загружаться, и ждал бы так до конца вечера.
        item = room.upload_item(protocol.clean_id(request.query.get("item", "")))
        promised = item is not None and room.yields_place_to(item) is not None
        # Место занимает ближайший к показу. Иначе ролик из конца очереди
        # уезжает поперёд него, а потом уступает место и грузится заново.
        its_turn = item is None or not room.waits_its_turn(item)
        limits = _upload_limits(
            storage, room.code,
            request.app[REGISTRY_KEY].room_count,
            place_promised=promised, its_turn=its_turn, snapshot=snapshot,
        )
        if item is not None and item.owner_id == peer.id:
            # Собственное уже обещанное место нельзя вычитать при докачке.
            # Готовый файл тоже учитываем: последний ответ мог потеряться.
            reservation = request.app[UPLOAD_SESSIONS_KEY].get(_upload_key(room, item))
            held = reservation.size if reservation is not None else (
                item.size if item.ready and item.media_id and item.url else 0
            )
            limits["max_bytes"] = max(limits["max_bytes"], held)
        return web.json_response(limits)
    except StorageError as error:
        return _storage_error(error)


async def make_place_for(
    app: web.Application, room: Room, item: QueueItem
) -> UsageSnapshot:
    """Освободить место под ролик, который ближе к показу.

    Комната держит два файла. Пока место доставалось тому, кто успел
    первым, ролик из начала очереди ждал за спиной у последнего — и
    дождаться не мог: тот освобождается, лишь когда до него дойдёт черёд.

    Уступивший ролик не теряется: он возвращается в состояние «ждёт места»
    и загрузится заново, когда очередь дойдёт до него.
    """
    storage: MediaStorage = app[STORAGE_KEY]
    owner = app[REGISTRY_KEY].peer(item.owner_id)
    snapshot = await asyncio.to_thread(storage.usage_snapshot)
    if not _item_is_current(app, owner, room, item):
        raise StorageError(409, "Ролик убрали из очереди во время загрузки.", protocol.UPLOAD_GONE)
    if not storage.no_slot(room.code, snapshot=snapshot):
        return snapshot

    victim = room.yields_place_to(item)
    if victim is None:
        return snapshot

    media_id = room.take_place_from(victim)
    await release_room_media(app, room, media_id)
    log.info(
        "Комната %s: «%s» уступил место ролику «%s»",
        room.code, victim.title, item.title,
    )
    await broadcast_queue(app, room)
    return await asyncio.to_thread(storage.usage_snapshot)


def _upload_key(room: Room, item: QueueItem) -> tuple[str, str]:
    """Ключ незавершённой отправки: один на элемент очереди."""
    return room.code, item.id


def _upload_item(request: web.Request) -> tuple[Peer, Room, QueueItem]:
    """Проверить, что запрос относится к своему личному ролику."""
    peer, room = _authenticated_member(request)
    item = room.upload_item(protocol.clean_id(request.query.get("item", "")))
    if item is None:
        raise StorageError(
            404, protocol.ERROR_MESSAGES[protocol.ERR_NO_ITEM], protocol.UPLOAD_GONE
        )
    if item.owner_id != peer.id:
        raise StorageError(403, "Загружать можно только свой ролик.", protocol.UPLOAD_REFUSED)
    if item.kind != protocol.ITEM_PERSONAL:
        raise StorageError(
            409, "Этот элемент очереди — ссылка, файл ему не нужен.", protocol.UPLOAD_REFUSED
        )
    return peer, room, item


def _uploaded_payload(item: QueueItem) -> dict[str, Any]:
    """Единственный ответ уже принятому ролику — для потерянного ответа."""
    return {
        "url": item.url,
        "title": item.title,
        "size": item.size,
        "already_uploaded": True,
    }


def _header_integer(request: web.Request, name: str, *, positive: bool) -> int:
    value = request.headers.get(name, "").strip()
    if not value or not value.isdecimal():
        raise StorageError(400, f"Заголовок {name} содержит неверное число.", protocol.UPLOAD_REFUSED)
    number = int(value)
    if number < 0 or (positive and number == 0):
        raise StorageError(400, f"Заголовок {name} содержит неверное число.", protocol.UPLOAD_REFUSED)
    return number


def _reservation_offset(reservation: UploadReservation) -> int:
    """Сколько байт уже устойчиво лежит в .part."""
    try:
        return reservation.part_path.stat().st_size
    except FileNotFoundError:
        return 0


def _has_digest(path: Path, expected: str) -> bool:
    """Сверить готовый .part без удержания гигабайта в памяти."""
    digest = hashlib.sha256()
    with path.open("rb") as source:
        while chunk := source.read(UPLOAD_CHUNK_BYTES):
            digest.update(chunk)
    return secrets.compare_digest(digest.hexdigest(), expected)


def _item_is_current(
    app: web.Application, peer: Peer | None, room: Room, item: QueueItem
) -> bool:
    registry: RoomRegistry = app[REGISTRY_KEY]
    return (peer is not None and registry.peer(peer.id) is peer and registry.owns_room(room)
            and registry.room_of(peer) is room and room.upload_item(item.id) is item)


async def _abort_upload_reservation(
    app: web.Application,
    key: tuple[str, str],
    reservation: UploadReservation,
) -> None:
    """Убрать уже заблокированную незавершённую отправку."""
    sessions: dict[tuple[str, str], UploadReservation] = app[UPLOAD_SESSIONS_KEY]
    if sessions.get(key) is not reservation:
        return
    sessions.pop(key, None)
    storage: MediaStorage = app[STORAGE_KEY]
    await asyncio.to_thread(storage.abort, reservation)


async def abort_item_upload(
    app: web.Application, room: Room, item: QueueItem, *, wait: bool = True,
) -> None:
    """Снять бронь и .part элемента очереди, если он ещё загружается."""
    key = _upload_key(room, item)
    job = app[UPLOAD_VERIFYING_KEY].get(key)
    if job is not None:
        job.cancelled = True
        if not wait and job.task is not None and not job.task.done():
            # The tracked verifier owns the part and its eventual cleanup.
            # A QUEUE_REMOVE command must not wait for disk I/O on this socket.
            return
    locks: dict[tuple[str, str], asyncio.Lock] = app[UPLOAD_LOCKS_KEY]
    lock = locks.setdefault(key, asyncio.Lock())
    async with lock:
        sessions: dict[tuple[str, str], UploadReservation] = app[UPLOAD_SESSIONS_KEY]
        reservation = sessions.get(key)
        if reservation is not None:
            await _abort_upload_reservation(app, key, reservation)
        app[UPLOAD_VERIFYING_KEY].pop(key, None)


def _reservation_is_stale(reservation: UploadReservation, cutoff: float) -> bool:
    try:
        return reservation.part_path.stat().st_mtime < cutoff
    except FileNotFoundError:
        # Между POST и первым PATCH файл ещё не создан, но бронь уже жива.
        return reservation.created_at < cutoff
    except OSError:
        return True


async def cleanup_upload_sessions(app: web.Application) -> int:
    """Освободить брошенные докачки даже у ещё живой комнаты.

    ``MediaStorage.cleanup_stale`` бережёт активную комнату целиком, а
    незавершённый upload после обрыва HTTP там всё равно никто не продолжит
    бесконечно. Сессия и запись куска защищены одним lock, поэтому уборщик
    не удалит файл, который как раз дописывается.
    """
    cutoff = time.time() - PART_MAX_AGE_SECONDS
    sessions: dict[tuple[str, str], UploadReservation] = app[UPLOAD_SESSIONS_KEY]
    stale = list(sessions.items())
    removed = 0
    locks: dict[tuple[str, str], asyncio.Lock] = app[UPLOAD_LOCKS_KEY]
    for key, reservation in stale:
        if not await asyncio.to_thread(_reservation_is_stale, reservation, cutoff):
            continue
        lock = locks.setdefault(key, asyncio.Lock())
        async with lock:
            if sessions.get(key) is reservation and await asyncio.to_thread(
                _reservation_is_stale, reservation, cutoff
            ):
                await _abort_upload_reservation(app, key, reservation)
                removed += 1
    return removed


async def abort_room_uploads(app: web.Application, room_codes: set[str]) -> int:
    """Бросить части загрузок комнат, которые окончательно закрылись."""
    sessions: dict[tuple[str, str], UploadReservation] = app[UPLOAD_SESSIONS_KEY]
    jobs = app[UPLOAD_VERIFYING_KEY]
    for key, job in list(jobs.items()):
        if key[0] in room_codes:
            job.cancelled = True
    doomed = [
        (key, reservation)
        for key, reservation in sessions.items()
        if key[0] in room_codes
    ]
    locks: dict[tuple[str, str], asyncio.Lock] = app[UPLOAD_LOCKS_KEY]
    for key, reservation in doomed:
        lock = locks.setdefault(key, asyncio.Lock())
        async with lock:
            if sessions.get(key) is reservation:
                await _abort_upload_reservation(app, key, reservation)
    pending = [job.task for key, job in list(jobs.items())
               if key[0] in room_codes and job.task is not None
               and job.task is not asyncio.current_task()]
    if pending:
        await asyncio.gather(*pending, return_exceptions=True)
    for key in list(jobs):
        if key[0] in room_codes:
            jobs.pop(key, None)
    return len(doomed)


def _upload_offset_payload(reservation: UploadReservation, offset: int) -> dict[str, int]:
    return {"offset": offset, "size": reservation.size}


def _offset_error(reservation: UploadReservation, offset: int) -> web.Response:
    payload: dict[str, Any] = _upload_offset_payload(reservation, offset)
    payload.update(
        {
            "error": "Сервер уже принял другое число байт. Продолжаем с его места.",
            "code": protocol.UPLOAD_OFFSET,
        }
    )
    return web.json_response(payload, status=409)


def _upload_lock(request: web.Request, room: Room, item: QueueItem) -> asyncio.Lock:
    locks: dict[tuple[str, str], asyncio.Lock] = request.app[UPLOAD_LOCKS_KEY]
    return locks.setdefault(_upload_key(room, item), asyncio.Lock())


def _async_upload(request: web.Request) -> bool:
    return request.headers.get(protocol.UPLOAD_FINALIZE_HEADER) == protocol.UPLOAD_FINALIZE_ASYNC


def _verification_response(job: UploadVerification) -> web.Response:
    if job.error is not None:
        return _storage_error(job.error)
    return web.json_response({"state": "verifying", "offset": job.reservation.size,
                              "size": job.reservation.size}, status=202)


def _schedule_upload_verification(
    app: web.Application, peer: Peer, room: Room, item: QueueItem,
    reservation: UploadReservation, lock: asyncio.Lock, public_base: str,
) -> UploadVerification:
    jobs = app[UPLOAD_VERIFYING_KEY]
    if app[SHUTTING_DOWN_KEY].is_set() or sum(
        job.task is not None and not job.task.done() for job in jobs.values()
    ) >= MAX_UPLOAD_VERIFICATIONS:
        raise StorageError(409, "Сервер занят проверкой файлов. Подождите.", protocol.UPLOAD_BUSY)
    key = _upload_key(room, item)
    job = UploadVerification(reservation)
    jobs[key] = job
    job.task = asyncio.create_task(_run_upload_verification(
        app, peer, room, item, job, lock, public_base
    ), name="upload_verification")
    log.info("upload_verifying item=%s size=%s", item.id, reservation.size)
    return job


async def _run_upload_verification(
    app: web.Application, peer: Peer, room: Room, item: QueueItem,
    job: UploadVerification, lock: asyncio.Lock, public_base: str,
) -> None:
    key = _upload_key(room, item)
    try:
        async with app[UPLOAD_VERIFY_SLOTS_KEY]:
            if (job.cancelled or app[SHUTTING_DOWN_KEY].is_set()
                    or not _item_is_current(app, peer, room, item)):
                raise StorageError(404, "Ролик больше не ожидает загрузки.", protocol.UPLOAD_GONE)
            await _finalize_upload(app, peer, room, item, job.reservation, public_base)
    except StorageError as error:
        job.error = error
    except OSError:
        log.exception("Не удалось проверить личное видео")
        job.error = StorageError(507, "Сервер не смог прочитать или сохранить видео.", protocol.ITEM_NO_SPACE)
    except asyncio.CancelledError:
        job.error = StorageError(503, "Проверка прервана остановкой сервера.", protocol.UPLOAD_BUSY)
        raise
    except Exception:
        log.exception("Неожиданный отказ проверки личного видео")
        job.error = StorageError(500, "Сервер не смог завершить проверку видео.", protocol.UPLOAD_REFUSED)
    finally:
        try:
            if job.error is not None:
                await _abort_upload_reservation(app, key, job.reservation)
                if job.cancelled and app[UPLOAD_VERIFYING_KEY].get(key) is job:
                    app[UPLOAD_VERIFYING_KEY].pop(key, None)
            elif app[UPLOAD_VERIFYING_KEY].get(key) is job:
                app[UPLOAD_VERIFYING_KEY].pop(key, None)
        finally:
            lock.release()


async def stop_upload_verifications(app: web.Application) -> None:
    """Drain disk readers before analytics/storage cleanup; never orphan a hash."""
    app[SHUTTING_DOWN_KEY].set()
    for job in app[UPLOAD_VERIFYING_KEY].values():
        job.cancelled = True
    tasks = [job.task for job in app[UPLOAD_VERIFYING_KEY].values() if job.task is not None]
    if tasks:
        await asyncio.gather(*tasks, return_exceptions=True)
    app[UPLOAD_VERIFYING_KEY].clear()


async def upload_start_handler(request: web.Request) -> web.Response:
    """Завести или найти незавершённую отправку без тела запроса."""
    lock: asyncio.Lock | None = None
    acquired = False
    try:
        peer, room, item = _upload_item(request)
        # У стартового шага обязателен явный пустой Content-Length. Иначе
        # chunked-тело можно было бы не читать вовсе, оставив соединение с
        # непринятыми байтами и занятую сессию.
        if request.content_length != 0:
            raise StorageError(
                400, "Первый запрос загрузки не должен содержать видео.", protocol.UPLOAD_REFUSED
            )
        if item.ready and item.media_id and item.url:
            return web.json_response(_uploaded_payload(item))
        if item.media_id or item.url:
            raise StorageError(409, "У этого ролика уже есть загруженный файл.", protocol.UPLOAD_REFUSED)

        job = request.app[UPLOAD_VERIFYING_KEY].get(_upload_key(room, item))
        if job is not None and job.task is not None and not job.task.done():
            if _async_upload(request):
                return _verification_response(job)
            raise StorageError(409, "Последний кусок ещё проверяется.", protocol.UPLOAD_BUSY)

        size = _header_integer(request, protocol.UPLOAD_LENGTH_HEADER, positive=True)
        digest = protocol.clean_digest(request.headers.get(protocol.UPLOAD_DIGEST_HEADER))
        if not digest:
            raise StorageError(400, "Не удалось проверить контрольную сумму видео.", protocol.UPLOAD_REFUSED)
        title, _suffix = MediaStorage.clean_filename(request.query.get("name", ""))
        storage: MediaStorage = request.app[STORAGE_KEY]
        _public_base(request)  # проверить адрес до брони места

        lock = _upload_lock(request, room, item)
        if lock.locked():
            raise StorageError(409, "Этот ролик уже загружается.", protocol.UPLOAD_BUSY)
        await lock.acquire()
        acquired = True
        if not _item_is_current(request.app, peer, room, item):
            raise StorageError(404, protocol.ERROR_MESSAGES[protocol.ERR_NO_ITEM], protocol.UPLOAD_GONE)

        sessions: dict[tuple[str, str], UploadReservation] = request.app[UPLOAD_SESSIONS_KEY]
        reservation = sessions.get(_upload_key(room, item))
        if reservation is not None:
            if (
                reservation.size != size
                or reservation.digest != digest
                or reservation.title != title
            ):
                raise StorageError(
                    409,
                    "Параметры продолжения не совпали с начатой загрузкой.",
                    protocol.UPLOAD_REFUSED,
                )
            offset = await asyncio.to_thread(_reservation_offset, reservation)
            if _async_upload(request) and offset == reservation.size:
                job = _schedule_upload_verification(
                    request.app, peer, room, item, reservation, lock, _public_base(request)
                )
                acquired = False
                return _verification_response(job)
            return web.json_response(_upload_offset_payload(reservation, offset))

        # Черёд решает, кому занимать новое место. Начатая загрузка своё уже
        # заняла, и отказ докачать бронь не снимает: переставленный хозяином
        # вперёд ролик ждал бы комнату, пока уборка через четверть часа не
        # выбросит всё, что успело доехать.
        if room.waits_its_turn(item):
            raise StorageError(
                409, "Сейчас загружается ролик, который ближе к показу.", protocol.ITEM_WAITS_TURN
            )

        snapshot = await make_place_for(request.app, room, item)
        if not _item_is_current(request.app, peer, room, item):
            raise StorageError(409, "Ролик убрали из очереди во время загрузки.", protocol.UPLOAD_GONE)
        reservation = storage.reserve(
            room.code,
            request.query.get("name", ""),
            size,
            digest=digest,
            snapshot=snapshot,
            rooms=request.app[REGISTRY_KEY].room_count,
        )
        sessions[_upload_key(room, item)] = reservation
        request.app[UPLOAD_VERIFYING_KEY].pop(_upload_key(room, item), None)
        return web.json_response(_upload_offset_payload(reservation, 0))
    except StorageError as error:
        return _storage_error(error)
    except OSError:
        log.exception("Не удалось завести приём личного видео")
        return _storage_error(
            StorageError(507, "Сервер не смог создать временный файл.", protocol.ITEM_NO_SPACE)
        )
    finally:
        if lock is not None and acquired:
            lock.release()


async def upload_status_handler(request: web.Request) -> web.Response:
    """Сказать клиенту смещение, с которого надо продолжать."""
    lock: asyncio.Lock | None = None
    acquired = False
    try:
        peer, room, item = _upload_item(request)
        if item.ready and item.media_id and item.url:
            return web.json_response(_uploaded_payload(item))
        job = request.app[UPLOAD_VERIFYING_KEY].get(_upload_key(room, item))
        if job is not None and _async_upload(request):
            return _verification_response(job)
        # Последний PATCH после записи всех байтов ещё проверяет SHA-256.
        # В этот момент размер .part уже равен полному, но URL ещё не
        # опубликован. Отдать offset == size нельзя: клиент справедливо не
        # умеет отправлять нулевой кусок и сочтёт докачку повреждённой.
        #
        # Не ждём lock: хеш большого фильма может считаться дольше сетевого
        # тайм-аута. UPLOAD_BUSY для клиента означает безопасно повторить
        # запрос после короткой паузы.
        lock = _upload_lock(request, room, item)
        if lock.locked():
            raise StorageError(
                409, "Последний кусок ещё проверяется.", protocol.UPLOAD_BUSY
            )
        # Между locked() и acquire() нет await с переключением задачи;
        # свободный asyncio.Lock захватывается сразу. Повторная проверка под
        # ним защищает также от удаления элемента вместе с загрузкой.
        await lock.acquire()
        acquired = True
        if not _item_is_current(request.app, peer, room, item):
            raise StorageError(
                404, protocol.ERROR_MESSAGES[protocol.ERR_NO_ITEM], protocol.UPLOAD_GONE
            )
        if item.ready and item.media_id and item.url:
            return web.json_response(_uploaded_payload(item))
        sessions: dict[tuple[str, str], UploadReservation] = request.app[UPLOAD_SESSIONS_KEY]
        reservation = sessions.get(_upload_key(room, item))
        if reservation is None:
            raise StorageError(404, "На сервере нет начатой загрузки этого ролика.", protocol.UPLOAD_NO_SESSION)
        offset = await asyncio.to_thread(_reservation_offset, reservation)
        if offset > reservation.size:
            await _abort_upload_reservation(request.app, _upload_key(room, item), reservation)
            raise StorageError(409, "Временный файл на сервере повреждён.", protocol.UPLOAD_REFUSED)
        if _async_upload(request) and offset == reservation.size:
            job = _schedule_upload_verification(
                request.app, peer, room, item, reservation, lock, _public_base(request)
            )
            acquired = False
            return _verification_response(job)
        return web.json_response(_upload_offset_payload(reservation, offset))
    except StorageError as error:
        return _storage_error(error)
    finally:
        if lock is not None and acquired:
            lock.release()


async def _finalize_upload(
    app: web.Application, peer: Peer, room: Room, item: QueueItem,
    reservation: UploadReservation, public_base: str,
) -> dict[str, Any]:
    """The existing publication transaction, owned until its physical hash exits."""
    sessions = app[UPLOAD_SESSIONS_KEY]
    offset = reservation.size
    digest_started = time.monotonic()
    work = asyncio.create_task(asyncio.to_thread(
        _has_digest, reservation.part_path, reservation.digest
    ), name="upload_hash_read")
    try:
        digest_ok = await asyncio.shield(work)
    except asyncio.CancelledError:
        # Cancellation cannot release the file lease while the OS reader runs.
        await work
        raise
    log.info(
        "upload_patch_sha size=%s elapsed_ms=%s ok=%s",
        reservation.size, round((time.monotonic() - digest_started) * 1000), digest_ok,
    )
    app[analytics_api.ANALYTICS_KEY].emit("disk_hash_ms", (time.monotonic() - digest_started) * 1000)
    if (app[SHUTTING_DOWN_KEY].is_set()
            or (app[UPLOAD_VERIFYING_KEY].get(_upload_key(room, item)) is not None
                and app[UPLOAD_VERIFYING_KEY][_upload_key(room, item)].cancelled)
            or not _item_is_current(app, peer, room, item)
            or sessions.get(_upload_key(room, item)) is not reservation):
        await _abort_upload_reservation(app, _upload_key(room, item), reservation)
        raise StorageError(409, "Ролик убрали из очереди во время загрузки.", protocol.UPLOAD_GONE)
    if not digest_ok:
        await _abort_upload_reservation(app, _upload_key(room, item), reservation)
        raise StorageError(400, "Контрольная сумма видео не сошлась.", protocol.UPLOAD_DIGEST)

    # commit — один rename, и он намеренно без потока: между ним и записью
    # файла в элемент очереди нет ни одного await. Отмена задачи в такой
    # щели оставила бы на диске файл, о котором никто уже не узнает, а он
    # занимает одно из двух мест комнаты. Отменяет задачу остановка
    # сервера; обрыв связи — нет: при ``handler_cancellation=False`` aiohttp
    # сообщает о нём исключением при чтении тела.
    _path, url = app[STORAGE_KEY].commit(reservation, public_base=public_base)
    sessions.pop(_upload_key(room, item), None)
    item.url = url
    item.media_id = reservation.media_id
    item.size = offset
    item.state = protocol.ITEM_READY
    item.progress = 1.0
    room.queue_revision += 1
    app[analytics_api.ANALYTICS_KEY].emit("uploads_committed")
    app[analytics_api.ANALYTICS_KEY].emit("upload_unique_bytes", offset)
    if not item.title:
        item.title = reservation.title
    if not await promote_first_ready(app, room):
        await broadcast_queue(app, room)
    log.info("Комната %s: личное видео докачано, %s байт", room.code, offset)
    return {"url": url, "title": item.title, "size": offset, "offset": offset}


async def upload_patch_handler(request: web.Request) -> web.Response:
    """Дописывать один ограниченный кусок и принять файл после SHA-256."""
    lock: asyncio.Lock | None = None
    acquired = False
    reservation: UploadReservation | None = None
    room: Room | None = None
    item: QueueItem | None = None
    try:
        peer, room, item = _upload_item(request)
        if item.ready and item.media_id and item.url:
            return web.json_response(_uploaded_payload(item))
        sessions: dict[tuple[str, str], UploadReservation] = request.app[UPLOAD_SESSIONS_KEY]
        reservation = sessions.get(_upload_key(room, item))
        if reservation is None:
            raise StorageError(404, "На сервере нет начатой загрузки этого ролика.", protocol.UPLOAD_NO_SESSION)

        requested = _header_integer(request, protocol.UPLOAD_OFFSET_HEADER, positive=False)
        lock = _upload_lock(request, room, item)
        if lock.locked():
            raise StorageError(409, "Предыдущий кусок ещё записывается.", protocol.UPLOAD_BUSY)
        await lock.acquire()
        acquired = True
        if (not _item_is_current(request.app, peer, room, item)
                or sessions.get(_upload_key(room, item)) is not reservation):
            await _abort_upload_reservation(request.app, _upload_key(room, item), reservation)
            raise StorageError(409, "Ролик убрали из очереди во время загрузки.", protocol.UPLOAD_GONE)

        actual = await asyncio.to_thread(_reservation_offset, reservation)
        if (not _item_is_current(request.app, peer, room, item)
                or sessions.get(_upload_key(room, item)) is not reservation):
            await _abort_upload_reservation(request.app, _upload_key(room, item), reservation)
            raise StorageError(409, "Ролик убрали из очереди во время загрузки.", protocol.UPLOAD_GONE)
        if requested != actual:
            return _offset_error(reservation, actual)
        remaining = reservation.size - actual
        content_length = request.content_length
        if content_length is None or content_length <= 0 or content_length > remaining:
            raise StorageError(400, "Размер куска загрузки неверен.", protocol.UPLOAD_REFUSED)
        if content_length > protocol.UPLOAD_PIECE_BYTES:
            raise StorageError(413, "Кусок загрузки слишком большой.", protocol.UPLOAD_REFUSED)

        # Пустая часть могла остаться от обрыва до первого байта. Offset
        # уже проверен под lock, поэтому append подходит и для нулевой части.
        # Открытие и запись ждут диск: на общем VPS он занят чужой работой,
        # и мегабайтный кусок в цикле событий останавливал бы синхронизацию
        # во всех комнатах разом.
        target = await asyncio.to_thread(MediaStorage.open_part, reservation)
        received = 0
        transfer_started = time.monotonic()
        write_seconds = 0.0
        deadline = time.monotonic() + upload_total_timeout(content_length)
        try:
            iterator = request.content.iter_chunked(UPLOAD_CHUNK_BYTES).__aiter__()
            while True:
                timeout = min(UPLOAD_IDLE_TIMEOUT_SECONDS, deadline - time.monotonic())
                if timeout <= 0:
                    raise StorageError(408, "Кусок загружался слишком долго.", protocol.UPLOAD_BUSY)
                try:
                    chunk = await asyncio.wait_for(anext(iterator), timeout=timeout)
                except StopAsyncIteration:
                    break
                except asyncio.TimeoutError as exc:
                    raise StorageError(
                        408, "Загрузка слишком долго не передавала данные.", protocol.UPLOAD_BUSY
                    ) from exc
                received += len(chunk)
                if received > content_length:
                    raise StorageError(400, "Получено больше данных, чем заявлено.", protocol.UPLOAD_REFUSED)
                write_started = time.monotonic()
                try:
                    await asyncio.to_thread(target.write, chunk)
                finally:
                    write_seconds += time.monotonic() - write_started
        finally:
            # Закрытие — сброс нескольких килобайт буфера, поток ему не нужен.
            close_started = time.monotonic()
            try:
                target.close()
            finally:
                write_seconds += time.monotonic() - close_started
                elapsed = time.monotonic() - transfer_started
                log.info(
                    "upload_patch_receive offset=%s bytes=%s wait_ms=%s write_ms=%s",
                    actual, received, round(max(0.0, elapsed - write_seconds) * 1000),
                    round(write_seconds * 1000),
                )
                request.app[analytics_api.ANALYTICS_KEY].emit("upload_transport_bytes", received)
                request.app[analytics_api.ANALYTICS_KEY].emit("disk_write_ms", write_seconds * 1000)
                request.app[analytics_api.ANALYTICS_KEY].emit("upload_wait_ms", max(0, elapsed - write_seconds) * 1000)
        if received != content_length:
            raise StorageError(400, "Кусок загрузки оборвался до конца.", protocol.UPLOAD_OFFSET)
        if not _item_is_current(request.app, peer, room, item):
            # Одного abort в момент удаления могло не хватить на Windows:
            # открытый файл нельзя удалить. Теперь он закрыт, и повтор точно
            # освобождает место.
            await _abort_upload_reservation(request.app, _upload_key(room, item), reservation)
            raise StorageError(409, "Ролик убрали из очереди во время загрузки.", protocol.UPLOAD_GONE)

        offset = actual + received
        if offset < reservation.size:
            return web.json_response(_upload_offset_payload(reservation, offset))
        if _async_upload(request):
            job = _schedule_upload_verification(
                request.app, peer, room, item, reservation, lock, _public_base(request)
            )
            acquired = False  # The tracked job now owns this exact lock.
            return _verification_response(job)
        async with request.app[UPLOAD_VERIFY_SLOTS_KEY]:
            return web.json_response(await _finalize_upload(
                request.app, peer, room, item, reservation, _public_base(request)
            ))
    except StorageError as error:
        return _storage_error(error)
    except (ConnectionError, asyncio.IncompleteReadError):
        # Уже записанное остаётся в .part: следующий token спросит offset и
        # не заставит владельца слать тот же кусок заново.
        return _storage_error(
            StorageError(400, "Загрузка оборвалась: связь с сервером прервалась.", protocol.UPLOAD_OFFSET)
        )
    except OSError:
        log.exception("Не удалось записать кусок личного видео")
        if reservation is not None and room is not None and item is not None:
            await _abort_upload_reservation(request.app, _upload_key(room, item), reservation)
        return _storage_error(
            StorageError(507, "Сервер не смог записать временный файл.", protocol.ITEM_NO_SPACE)
        )
    finally:
        if lock is not None and acquired:
            lock.release()


async def upload_delete_handler(request: web.Request) -> web.Response:
    """Бросить незавершённую отправку по явной отмене клиента."""
    try:
        _peer, room, item = _upload_item(request)
        await abort_item_upload(request.app, room, item)
        return web.Response(status=204)
    except StorageError as error:
        return _storage_error(error)


async def media_handler(request: web.Request) -> web.StreamResponse:
    admission = request.app[MEDIA_ADMISSION_KEY]
    source = _source_key(_remote_ip(request))
    if not admission.acquire(source, MAX_MEDIA_READERS, MAX_MEDIA_READERS_PER_SOURCE):
        raise _http_capacity_refusal()
    try:
        return _media_response(request, admission, source)
    except BaseException:
        admission.release(source)
        raise


def _media_response(
    request: web.Request, admission: HttpAdmission, source: str,
) -> web.StreamResponse:
    code = protocol.normalize_room_code(request.match_info.get("room", ""))
    if not code:
        raise web.HTTPNotFound()
    storage: MediaStorage = request.app[STORAGE_KEY]
    path = storage.media_path(
        code,
        request.match_info.get("media_id", ""),
        request.match_info.get("filename", ""),
    )
    if path is None:
        raise web.HTTPNotFound()
    response = _BoundedFileResponse(path, admission, source)
    response.headers["Cache-Control"] = "private, no-store"
    response.headers["Accept-Ranges"] = "bytes"
    return response


# ---------------------------------------------------------------- фоновые задачи


def _http_capacity_refusal() -> web.HTTPTooManyRequests:
    response = web.HTTPTooManyRequests(headers={"Retry-After": "2"})
    # A rejected slow body must not keep a connection draining outside
    # admission just to preserve HTTP keep-alive.
    response.force_close()
    return response


@web.middleware
async def http_admission(request: web.Request, handler: Callable) -> web.StreamResponse:
    if (request.path not in {"/upload-limit", "/upload", "/diagnostics"}
            and not request.path.startswith("/analytics/v1")):
        return await handler(request)
    admission = request.app[HTTP_ADMISSION_KEY]
    source = _source_key(_remote_ip(request))
    if not admission.acquire(source, MAX_HTTP_REQUESTS, MAX_HTTP_REQUESTS_PER_SOURCE):
        raise _http_capacity_refusal()
    try:
        return await handler(request)
    finally:
        admission.release(source)


async def state_broadcaster(app: web.Application) -> None:
    """Раз в пару секунд рассылать «кто на какой секунде»."""
    registry: RoomRegistry = app[REGISTRY_KEY]
    try:
        while True:
            await asyncio.sleep(STATE_BROADCAST_SECONDS)
            # Сначала собираются готовые сводки, и только потом рассылаются:
            # незавершённая корутина, брошенная при отмене задачи, ушла бы в
            # сборщик мусора с предупреждением.
            summaries = []
            for room in registry.rooms():
                try:
                    # Отставший участник не должен держать место вечно: здесь
                    # срабатывает срок ожидания, если отчёты от него не пришли.
                    await release_retired(app, room)

                    peers = registry.peers_of(room)
                    if len(peers) < 2:
                        continue
                    summaries.append(broadcast(app, room, peers_state_message(room, peers)))
                except OSError:
                    log.exception("Цикл состояния комнаты %s пережил ошибку ОС", room.code)

            # Комнаты друг о друге не знают: зависший сокет одной не должен
            # растягивать сводку остальным на свой таймаут. Отказ одной
            # рассылки не отменяет соседние — иначе одна сломанная комната
            # лишала бы сводок весь сервер.
            outcomes = await asyncio.gather(
                *summaries,
                return_exceptions=True,
            )
            for outcome in outcomes:
                if isinstance(outcome, Exception):
                    log.error("Сводка комнаты не разослалась", exc_info=outcome)
    except asyncio.CancelledError:
        pass


async def expire_disconnected(
    app: web.Application,
    *,
    now: float | None = None,
    grace_seconds: float = DISCONNECT_GRACE_SECONDS,
) -> int:
    """Окончательно убрать не вернувшихся участников и их файлы очереди."""
    registry: RoomRegistry = app[REGISTRY_KEY]
    departures = registry.drop_disconnected(now=now, grace_seconds=grace_seconds)
    await _wait_deliveries(*(announce_departure(app, peer, room) for peer, room in departures))
    if departures:
        log.info("Истёк срок восстановления для участников: %s", len(departures))
    return len(departures)


async def disconnected_janitor(app: web.Application) -> None:
    """Быстро завершать grace-сеансы независимо от уборки пустых комнат."""
    try:
        while True:
            await asyncio.sleep(DISCONNECT_SWEEP_SECONDS)
            try:
                await expire_disconnected(app)
            except Exception:
                # Любая ошибка, а не только ошибка ОС: выпав из цикла, эта
                # задача уносит с собой весь вывод участников из grace, а
                # значит и признание комнаты пустой. Файлы всех комнат
                # остались бы на диске до перезапуска службы — молча.
                log.exception("Очистка оборванных соединений пережила ошибку")
    except asyncio.CancelledError:
        pass


async def janitor(app: web.Application) -> None:
    """Убирать комнаты, из которых все давно вышли."""
    registry: RoomRegistry = app[REGISTRY_KEY]
    try:
        while True:
            await asyncio.sleep(CLEANUP_SECONDS)
            try:
                expired = registry.drop_expired()
                storage: MediaStorage = app[STORAGE_KEY]
                await remove_room_resources(app, expired)
                # Уборка обходит всё дерево и удаляет файлы: в цикле событий
                # она подтормаживала бы синхронизацию каждые полминуты.
                await asyncio.to_thread(
                    storage.cleanup_stale,
                    protected_rooms={room.code for room in registry.rooms()},
                )
                removed = await cleanup_upload_sessions(app)
                if removed:
                    log.info("Убрано брошенных докачек личного видео: %s", removed)
            except Exception:
                # Уборщик обязан пережить любую ошибку: без него диск
                # общего VPS заполняется чужими роликами до отказа.
                log.exception("Уборка временных файлов пережила ошибку")
    except asyncio.CancelledError:
        pass


async def start_background(app: web.Application) -> None:
    jobs = (
        ("state_broadcaster", state_broadcaster(app)),
        ("disconnected_janitor", disconnected_janitor(app)),
        ("janitor", janitor(app)),
    )
    tasks = [asyncio.create_task(job, name=name) for name, job in jobs]
    for task in tasks:
        task.add_done_callback(lambda done, owner=app: _background_done(owner, done))
    app[TASKS_KEY] = tasks


def _background_done(app: web.Application, task: asyncio.Task[Any]) -> None:
    """Сделать неожиданный выход фоновой задачи видимым healthcheck-у."""
    if task.cancelled():
        return
    exception = task.exception()
    if exception is None:
        return
    name = task.get_name()
    failures: list[str] = app[TASK_FAILURES_KEY]
    failures.append(f"{name}: {type(exception).__name__}")
    del failures[:-20]
    log.critical(
        "Фоновая задача %s аварийно завершилась",
        name,
        exc_info=(type(exception), exception, exception.__traceback__),
    )


async def stop_background(app: web.Application) -> None:
    await app[MEMBER_PROGRESS_KEY].close()
    tasks = app.get(TASKS_KEY) or []
    for task in tasks:
        task.cancel()
    for task in tasks:
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await task
    await app[HEALTH_CACHE_KEY].close()


def create_app(
    *,
    upload_root: Path | None = None,
    diagnostics_root: Path | None = None,
    public_base: str | None = None,
    storage_options: dict[str, Any] | None = None,
) -> web.Application:
    # Ручное потоковое чтение дополнительно ограничено MediaStorage; высокий
    # предел aiohttp нужен только чтобы он не отверг тело раньше адаптивной проверки.
    # Refused/incomplete bodies are closed, never drained outside admission.
    # Valid fully consumed uploads keep normal HTTP keep-alive.
    app = web.Application(
        client_max_size=16 * 1024**3, middlewares=[analytics_api.observe_http, http_admission],
        handler_args={"lingering_time": 0},
    )
    app[REGISTRY_KEY] = RoomRegistry()
    app[SOCKETS_KEY] = {}
    app[ALL_SOCKETS_KEY] = set()
    app[SHUTTING_DOWN_KEY] = asyncio.Event()
    app[TOKENS_KEY] = {}
    app[ABUSE_KEY] = AbuseGuard()
    app[HTTP_ADMISSION_KEY] = HttpAdmission()
    app[MEDIA_ADMISSION_KEY] = HttpAdmission()
    app[QUEUE_LOCKS_KEY] = {}
    app[TASK_FAILURES_KEY] = []
    app[UPLOAD_LOCKS_KEY] = weakref.WeakValueDictionary()
    app[UPLOAD_SESSIONS_KEY] = {}
    app[UPLOAD_VERIFYING_KEY] = {}
    app[UPLOAD_VERIFY_SLOTS_KEY] = asyncio.Semaphore(2)
    app[DIAGNOSTIC_RATES_KEY] = {}
    app[DIAGNOSTIC_GLOBAL_RATE_KEY] = deque()
    app[DIAGNOSTIC_READERS_KEY] = {}
    app[DIAGNOSTIC_SOURCE_RATES_KEY] = {}
    app[DIAGNOSTIC_ATTEMPTS_KEY] = {}
    app[MEMBER_PROGRESS_KEY] = MemberProgressBroadcaster(app)

    default_root = (
        Path("/var/lib/watchsync/uploads")
        if sys.platform != "win32"
        else Path(os.environ.get("TEMP", ".")) / "watchsync-uploads"
    )
    root = upload_root or Path(os.environ.get("WATCHSYNC_UPLOAD_DIR", default_root))
    base = public_base if public_base is not None else os.environ.get("WATCHSYNC_PUBLIC_BASE", "")
    options = dict(storage_options or {})
    # Потолок на файл задаётся окружением, чтобы поднять его вместе с диском,
    # не пересобирая сервер. Ноль снимает ограничение.
    ceiling = os.environ.get("WATCHSYNC_MAX_FILE_BYTES", "").strip()
    if ceiling.isdigit():
        options.setdefault("max_file_bytes", int(ceiling))
    storage = MediaStorage(root, public_base=base, **options)
    storage.prepare()
    app[STORAGE_KEY] = storage
    app[HEALTH_CACHE_KEY] = HealthSnapshotCache(storage)
    default_diagnostics = (
        Path("/var/lib/watchsync/diagnostics")
        if sys.platform != "win32"
        else Path(os.environ.get("TEMP", ".")) / "watchsync-diagnostics"
    )
    reports_root = diagnostics_root or (
        upload_root.parent / "diagnostics" if upload_root is not None
        else Path(os.environ.get("WATCHSYNC_DIAGNOSTICS_DIR", default_diagnostics))
    )
    reports = DiagnosticStorage(reports_root)
    reports.prepare()
    app[DIAGNOSTICS_KEY] = reports

    app.router.add_get("/ws", websocket_handler)
    app.router.add_get("/healthz", health_handler)
    app.router.add_get("/upload-limit", upload_limit_handler)
    app.router.add_post("/upload", upload_start_handler)
    app.router.add_get("/upload", upload_status_handler)
    app.router.add_patch("/upload", upload_patch_handler)
    app.router.add_delete("/upload", upload_delete_handler)
    app.router.add_post("/diagnostics", diagnostics_handler)
    app.router.add_get(MEDIA_ROUTE, media_handler)

    analytics_api.install(app, Path(os.environ.get("WATCHSYNC_ANALYTICS_DB",
        str(root.parent / "analytics" / "analytics.sqlite3"))))
    storage.measure = app[analytics_api.ANALYTICS_KEY].emit
    reports.measure = app[analytics_api.ANALYTICS_KEY].emit

    app.on_startup.append(start_background)
    app.on_shutdown.append(close_sockets)
    app.on_shutdown.append(stop_upload_verifications)
    app.on_cleanup.append(stop_background)
    return app


async def close_sockets(app: web.Application) -> None:
    """Закрыть оставшиеся соединения при остановке.

    Без этого aiohttp ждёт открытые WebSocket до истечения таймаута —
    остановка службы растягивалась бы на минуту. По той же причине сокеты
    закрываются разом: последовательно один не отвечающий клиент задержал
    бы закрытие всех остальных.
    """
    app[SHUTTING_DOWN_KEY].set()
    sockets = set(app[ALL_SOCKETS_KEY]) | set(app[SOCKETS_KEY].values())
    await asyncio.gather(
        *(_close_socket(socket, code=1001, message=b"server shutdown") for socket in sockets)
    )
    # Карта lease остаётся обработчикам finally: они отключают именно своего
    # участника и токен. Её ранняя очистка делала бы каждого «вытесненным».


def tls_context() -> ssl.SSLContext | None:
    """Свой сертификат, если он задан окружением. ``None`` — TLS снаружи.

    Домашний VPS без домена — обычный случай: чужого nginx на нём нет, а
    выпустить сертификат Let's Encrypt не на что. Отвечать при этом
    открытым текстом нельзя: всё, что смотрит комната, и все личные видео
    шли бы по сети как есть. Поэтому сервер умеет держать TLS сам, со
    своим сертификатом, а приложение сверяет его отпечаток.

    Половина настройки — ошибка, а не разрешённый случай: сервер, тихо
    поднявшийся без шифрования там, где его просили, страшнее упавшего.
    """
    cert = os.environ.get("WATCHSYNC_TLS_CERT", "").strip()
    key = os.environ.get("WATCHSYNC_TLS_KEY", "").strip()
    if not cert and not key:
        return None
    if not cert or not key:
        raise RuntimeError(
            "TLS настроен наполовину: нужны и WATCHSYNC_TLS_CERT, и WATCHSYNC_TLS_KEY"
        )

    context = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
    context.load_cert_chain(cert, key)
    return context


def main() -> None:
    parser = argparse.ArgumentParser(description="Сервер комнат совместного просмотра")
    parser.add_argument("--host", default=os.environ.get("WATCHSYNC_HOST", "127.0.0.1"))
    parser.add_argument("--port", type=int, default=int(os.environ.get("WATCHSYNC_PORT", "8080")))
    parser.add_argument("--log-level", default=os.environ.get("WATCHSYNC_LOG", "INFO"))
    args = parser.parse_args()

    logging.basicConfig(
        level=args.log_level.upper(),
        format="%(asctime)s | %(levelname)-8s | %(name)s | %(message)s",
    )

    context = tls_context()
    log.info(
        "Сервер комнат запускается на %s:%s%s",
        args.host, args.port, " со своим сертификатом" if context else "",
    )
    web.run_app(create_app(), host=args.host, port=args.port, ssl_context=context, print=None)


if __name__ == "__main__":
    main()
