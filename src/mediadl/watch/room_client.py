"""Соединение с сервером комнат.

Транспорт — ``QWebSocket``: он работает на цикле событий Qt, поэтому не нужен
ни отдельный поток, ни asyncio, и это согласуется с решением проекта «потоки
Qt вместо asyncio».

Модуль занимается связью и состоянием комнаты. Решение «перематывать или
менять скорость» принимает :mod:`mediadl.watch.sync` — там оно чистое
и покрыто тестами.
"""

from __future__ import annotations

import logging
import random
import secrets
import time
import weakref
from dataclasses import dataclass
from enum import Enum, auto
from typing import Any

import shiboken6
from PySide6.QtCore import QEventLoop, QObject, QSignalBlocker, QTimer, QUrl, Signal, Slot
from PySide6.QtNetwork import QAbstractSocket
from PySide6.QtWebSockets import QWebSocket

from mediadl.downloader.exceptions import ErrorCode, error_info
from mediadl.utils.logging import safe_url_for_log
from mediadl.watch import protocol, qt_pinning, servers
from mediadl.watch.analytics import feature_event
from mediadl.watch.room_analytics import RoomAnalytics
from mediadl.watch.sync import ServerClock

log = logging.getLogger(__name__)

# Первые обмены идут часто, чтобы часы сошлись за пару секунд, дальше редко —
# смещение меняется медленно.
FAST_PING_MS = 700
SLOW_PING_MS = 15_000
DEGRADED_PING_MS = 3_000
# Пока ещё нет оценки RTT, ответ через несколько секунд остаётся полезным.
# Если вытеснять seq уже через 2 с, такая сеть никогда не согласует часы.
PING_TIMEOUT_MS = 8_000
FAST_PING_COUNT = 6
WELCOME_TIMEOUT_MS = 15_000
LIVENESS_TIMEOUT_MS = 45_000
MAX_OUTGOING_BYTES = 256 * 1024

# Как часто сообщать серверу свою позицию.
REPORT_INTERVAL_MS = 2000

# Пауза перед повторным подключением после обрыва.
RECONNECT_BASE_MS = 1000
RECONNECT_CAP_MS = 30_000

# Завершение графического сеанса нельзя держать бесконечно. Успех определяет
# HANDOFF_READY от сервера; предел лишь позволяет закрыться при обрыве сети.
HANDOFF_ACK_LIMIT_MS = 8_000
MEMBERSHIP_FENCE_TIMEOUT_MS = 15_000


class _MembershipPhase(Enum):
    IDLE = auto()
    ENTERING = auto()
    JOINED = auto()
    RECOVERING = auto()
    LEAVING = auto()
    CLOSED = auto()


@dataclass(frozen=True)
class _RoomRequest:
    action: str
    code: str = ""
    request_id: str = ""
    private: bool = False

    def payload(self) -> dict[str, Any]:
        if self.action == protocol.CREATE_ROOM:
            return protocol.message(self.action, request_id=self.request_id, private=self.private)
        return protocol.message(self.action, code=self.code)


@dataclass
class _Membership:
    """The sole owner of membership intent; transport readiness is separate."""

    phase: _MembershipPhase = _MembershipPhase.IDLE
    generation: int = 0
    request: _RoomRequest | None = None
    deferred: _RoomRequest | None = None
    resume_requested: bool = False
    resume_blocked: bool = False
    fence: tuple[int, int] | None = None

    def cancel(self, phase: _MembershipPhase) -> None:
        self.generation += 1
        self.phase = phase
        self.request = None
        self.deferred = None
        self.resume_requested = False
        self.resume_blocked = True
        self.fence = None

# Заголовки отказов. Контроллер решает по ним, что сказать человеку, —
# значит, совпадать они обязаны буквой в букву, а не по памяти в двух
# файлах сразу.
FAILED_VERSION = "Версия сервера"
FAILED_ROOM = "Комната"
FAILED_NO_CONNECTION = "Нет связи с сервером"
# Отказ по сертификату описан в каталоге ошибок — там же, где все
# остальные причины. Здесь только имя, по которому его узнаёт контроллер.
WRONG_SERVER = error_info(ErrorCode.SERVER_CERTIFICATE)
FAILED_WRONG_SERVER = WRONG_SERVER.title


def monotonic_ms() -> int:
    """Неперестраиваемая шкала для измерения задержки и времени комнаты."""
    return time.monotonic_ns() // 1_000_000


class RoomClient(QObject):
    """Клиент комнаты: связь, состояние, команды."""

    connectionChanged = Signal()
    roomChanged = Signal()
    clockChanged = Signal()

    # Комната прислала полное состояние (вход или пересоздание).
    roomEntered = Signal(dict)
    # Источник сменился: ссылка и заголовок.
    sourceReceived = Signal(dict)
    # Команда воспроизведения от хозяина: действие, позиция, момент по часам сервера.
    playbackReceived = Signal(dict)
    # Сводка «кто на какой секунде» уже влилась в список участников: здесь
    # весь список, вместе с полями, на которые он не перерисовывается.
    peersStateReceived = Signal(list)
    # Участник вошёл или вышел.
    membersChanged = Signal(list)
    # Очередь роликов комнаты изменилась.
    queueChanged = Signal(list)
    # Сервер принял наш ролик в очередь и выдал ему номер.
    itemAdded = Signal(str)
    queueItemAdded = Signal(str, str)
    queueAddRejected = Signal(str, str, str)
    # Ошибка с готовым текстом для пользователя.
    failed = Signal(str, str, str)
    # WELCOME выдал новый HTTP-токен; ожидающие личные видео могут безопасно
    # продолжить сетевой шаг после reconnect.
    credentialsChanged = Signal()
    analyticsChanged = Signal(dict)
    handoffReady = Signal()
    handoffRestored = Signal()
    handoffFailed = Signal()
    _handoffWaitEnded = Signal()

    def __init__(self, parent: QObject | None = None) -> None:
        super().__init__(parent)

        self._transport_generation = 0
        self._membership = _Membership()
        self._socket = self._new_socket()

        # Отпечаток сертификата этого сервера. Пусто — сертификат обычный,
        # и доверие решает система.
        self._fingerprint = ""
        # Куда сохранён проверенный сертификат: его же предъявляют yt-dlp и
        # загрузка личного видео, иначе они не поверят своему серверу.

        self._clock = ServerClock()
        self._server_url = ""
        self._display_name = protocol.DEFAULT_NAME
        self._peer_id = ""
        self._upload_token = ""
        # Одноразовый пропуск логического peer. Сервер ротирует его после
        # каждого успешного resume, поэтому WELCOME всегда заменяет значение.
        self._resume_token = ""
        # True только для автоматического возврата после обрыва в комнате.
        # Обычное первое подключение, close() и явный leave его не используют.
        # Явный выход запрещает автоматический resume до нового CREATE/JOIN.
        # Сам токен остаётся годен на живом соединении для следующей комнаты.
        self._handoff_ready = False
        self._handoff_waiting: tuple[int, int, str, str] | None = None
        self._handoff_prepared = False
        self._handoff_restore_expected = False
        self._handoff_ticket_token = ""
        self._credentials_pending = False
        self._room_code = ""
        self._room_private = False
        # Код сохраняется на время reconnect, но членство подтверждает только
        # свежий ROOM текущего транспорта.
        self._host_id = ""
        self._members: list[dict[str, Any]] = []
        self._queue: list[dict[str, Any]] = []
        self._queue_revision = 0
        self._source_owner_id = ""
        self._source_item_id = ""
        self._source_revision = 0
        self._playback_revision = 0
        self._pending_playback: dict[str, Any] | None = None
        # Какой по счёту ролик комнаты у нас открыт. Сервер по этому числу
        # понимает, что мы уже перешли дальше и прежний файл можно удалить.
        self._loaded_revision = 0
        self._greeted = False
        self._want_connection = False
        self._sleeping = False
        self._reconnect_attempt = 0
        self._outage_notified = False
        self._ping_count = 0
        self._ping_sequence = 0
        self._pending_ping: tuple[int, int] | None = None
        self._hello_sent_at: int | None = None
        self._last_pong_at: int | None = None
        self._server_epoch = ""
        self._jitter = random.uniform

        self._ping_timer = QTimer(self)
        self._ping_timer.timeout.connect(self._send_ping)

        self._report_timer = QTimer(self)
        self._report_timer.setInterval(REPORT_INTERVAL_MS)
        self._report_timer.timeout.connect(self._send_report)

        self._reconnect_timer = QTimer(self)
        self._reconnect_timer.setSingleShot(True)
        self._reconnect_timer.timeout.connect(self._reconnect)

        self._liveness_timer = QTimer(self)
        self._liveness_timer.setInterval(1000)
        self._liveness_timer.timeout.connect(self._check_liveness)

        # Позиция, которую сообщаем серверу; заполняется контроллером плеера.
        self._local_position = 0.0
        self._local_paused = True
        self._sync_execution: tuple[int, int, int] | None = None
        self._room_analytics = RoomAnalytics(self)
        self._room_analytics.changed.connect(self._on_analytics_changed)
        self._room_analytics.operationFinished.connect(self._analytics_operation_finished)

    # ------------------------------------------------------------ состояние

    def _new_socket(self) -> QWebSocket:
        self._transport_generation += 1
        generation = self._transport_generation
        socket = QWebSocket(parent=self)
        socket.setMaxAllowedIncomingMessageSize(protocol.MAX_MESSAGE_BYTES)
        socket.setMaxAllowedIncomingFrameSize(protocol.MAX_MESSAGE_BYTES)
        owner_ref = weakref.ref(self)
        socket_ref = weakref.ref(socket)

        def deliver(method: str, *args: Any) -> None:
            owner, source = owner_ref(), socket_ref()
            if (owner is not None and source is not None
                    and owner._transport_generation == generation and owner._socket is source):
                getattr(owner, method)(*args)

        socket.connected.connect(lambda: deliver("_on_connected"))
        socket.disconnected.connect(lambda: deliver("_on_disconnected"))
        socket.textMessageReceived.connect(lambda raw: deliver("_on_message", raw))
        socket.errorOccurred.connect(lambda _error: deliver("_on_socket_error"))
        socket.sslErrors.connect(lambda errors: deliver("_on_ssl_errors", errors))
        return socket

    def _open_transport(self) -> None:
        old = self._socket
        old.blockSignals(True)
        self._socket = self._new_socket()
        old.abort()
        old.deleteLater()
        self._greeted = False
        self._upload_token = ""
        self._ping_timer.stop()
        self._report_timer.stop()
        self._liveness_timer.stop()
        self._socket.open(QUrl(self._server_url))

    def _begin_request(self, request: _RoomRequest) -> None:
        membership = self._membership
        if membership.phase == _MembershipPhase.LEAVING:
            membership.deferred = request
            return
        membership.generation += 1
        membership.phase = _MembershipPhase.ENTERING
        membership.request = request
        membership.resume_requested = False
        membership.resume_blocked = False
        if self.connected:
            self._send(request.payload())
        elif (self._want_connection and not self._sleeping
              and self._socket.state() == QAbstractSocket.SocketState.UnconnectedState):
            self._open_transport()

    def _start_membership_fence(self, *, clears_room: bool) -> None:
        membership = self._membership
        if not self.connected:
            return  # WELCOME sends LEAVE/fence when HELLO was already in flight.
        if membership.fence is not None:
            return
        if clears_room:
            self._send(protocol.message(protocol.LEAVE_ROOM))
        self._ping_timer.stop()
        self._pending_ping = None
        self._ping_sequence = (self._ping_sequence % 1_000_000_000) + 1
        membership.fence = (self._ping_sequence, monotonic_ms())
        seq, sent_at = membership.fence
        if not self._send(protocol.message(protocol.PING, seq=seq, t1=sent_at)):
            membership.fence = None

    def _finish_membership_fence(self) -> None:
        membership = self._membership
        membership.fence = None
        self._last_pong_at = monotonic_ms()
        self._ping_timer.start(FAST_PING_MS)
        if membership.phase == _MembershipPhase.LEAVING:
            request, membership.deferred = membership.deferred, None
            membership.phase = _MembershipPhase.IDLE
            if request is not None:
                self._begin_request(request)
            self.roomChanged.emit()

    @property
    def connected(self) -> bool:
        return (
            self._greeted
            and self._socket.state() == self._socket.state().__class__.ConnectedState
        )

    @property
    def transport_connected(self) -> bool:
        return self._socket.state() == self._socket.state().__class__.ConnectedState

    @property
    def peer_id(self) -> str:
        return self._peer_id

    @property
    def server_url(self) -> str:
        return self._server_url

    @property
    def upload_token(self) -> str:
        return self._upload_token

    @property
    def analytics_snapshot(self) -> dict[str, Any]:
        """Copied cumulative evidence; an old server is explicitly unavailable."""
        return {**self._room_analytics.snapshot, "local_lease": self.analytics_lease}

    @Slot(dict)
    def _on_analytics_changed(self, snapshot: dict[str, Any]) -> None:
        # Capture local provenance now. Even a queued downstream delivery
        # cannot attach a former room's cumulative summary to the new lease.
        self.analyticsChanged.emit({**snapshot, "local_lease": self.analytics_lease})

    @property
    def analytics_ready(self) -> bool:
        """Cheap admission check for the existing physical sample path."""
        return self.connected and self.in_room and self._room_analytics.consent_confirmed

    @property
    def analytics_lease(self) -> tuple[str, str, str, int, int]:
        return (self._server_epoch, self._room_code, self._peer_id,
                self._membership.generation, self._transport_generation)

    @property
    def source_revision(self) -> int:
        return self._source_revision

    @property
    def playback_revision(self) -> int:
        return self._playback_revision

    def set_analytics_consent(self, enabled: bool, pseudonym: str = "") -> None:
        self._room_analytics.set_consent(enabled, pseudonym)

    def submit_analytics_interval(self, interval: dict[str, Any]) -> bool:
        """Submit confirmed motion on the server monotonic clock, never REPORT."""
        return self.in_room and self._room_analytics.interval(interval)

    @Slot(dict)
    def _analytics_operation_finished(self, result: dict[str, Any]) -> None:
        if result.get("reconnect_required") is True:
            self._abort_transport("неизвестен результат команды комнаты")
        outcome = result.get("outcome")
        if outcome in {"rejected", "conflict"}:
            self.failed.emit("Управление", "Сервер отклонил действие. Состояние комнаты обновится автоматически.", "")
        elif outcome == "indeterminate":
            self.failed.emit("Управление", "Подтверждение действия потеряно. Проверьте состояние комнаты перед новым действием.", "")

    @property
    def room_code(self) -> str:
        return self._room_code

    @property
    def server_epoch(self) -> str:
        return self._server_epoch

    @property
    def in_room(self) -> bool:
        return self._membership.phase == _MembershipPhase.JOINED and bool(self._room_code)

    @property
    def room_reserved(self) -> bool:
        """Комната подтверждена или её вход ещё ждёт ответа/восстановления."""
        return bool(self._room_code or self._membership.request or self._membership.deferred)

    @property
    def room_private(self) -> bool:
        return self._room_private

    @property
    def is_host(self) -> bool:
        return bool(self._peer_id) and self._peer_id == self._host_id

    @property
    def members(self) -> list[dict[str, Any]]:
        return list(self._members)

    @property
    def queue(self) -> list[dict[str, Any]]:
        return list(self._queue)

    @property
    def source_owner_id(self) -> str:
        """Владелец текущего ролика, учитываемого сервером в личном пределе."""
        return self._source_owner_id

    @property
    def source_item_id(self) -> str:
        return self._source_item_id

    @property
    def clock(self) -> ServerClock:
        return self._clock

    def server_now_ms(self) -> float:
        """Текущее время по часам сервера."""
        return self._clock.to_server(monotonic_ms())

    def update_sync_execution(
        self, start_at_mono_ms: int, start_lateness_ms: int, command_latency_ms: int
    ) -> None:
        """Последнее подтверждение старта уйдёт с обычным отчётом раз в 2 с."""
        self._sync_execution = (
            start_at_mono_ms,
            max(-5_000, min(5_000, start_lateness_ms)),
            max(0, min(5_000, command_latency_ms)),
        )

    # ------------------------------------------------------------ подключение

    @property
    def fingerprint(self) -> str:
        """Отпечаток, которому доверяем у этого сервера."""
        return self._fingerprint

    def open(self, server_url: str, display_name: str, fingerprint: str = "") -> None:
        """Подключиться к серверу комнат.

        Отпечаток задан для сервера со своим сертификатом: чужим корневым
        центрам такой сертификат неизвестен, и доверять ему можно только
        по отпечатку из ссылки-приглашения.
        """
        address = server_url.strip()
        pin = servers.clean_fingerprint(fingerprint)
        self._display_name = protocol.clean_peer_name(display_name)

        if not address:
            self._fingerprint = pin
            self._want_connection = False
            self.failed.emit("Нет адреса", "Не задан адрес сервера комнат.", "")
            return

        # Сервер — это адрес вместе с отпечатком. Новым отпечатком человек
        # сменил доверие: соединение, проверенное прежним, ему не годится,
        # даже если адрес тот же.
        same_server = address == self._server_url and pin == self._fingerprint
        changed_server = bool(self._server_url) and not same_server
        if changed_server:
            # Пропуск является секретом конкретного сервера. Не отправляем его
            # другому узлу и не показываем состояние комнаты с другого узла.
            self._send_leave_if_possible()
            self._membership.cancel(_MembershipPhase.IDLE)
        self._server_url = address
        self._fingerprint = pin
        self._want_connection = True
        if changed_server:
            self._forget_connection_identity()
            self._reset_room()

        if self._sleeping:
            return

        active_states = {
            QAbstractSocket.SocketState.HostLookupState,
            QAbstractSocket.SocketState.ConnectingState,
            QAbstractSocket.SocketState.ConnectedState,
        }
        if same_server and self._socket.state() in active_states:
            return
        log.info("Подключение к серверу комнат: %s", safe_url_for_log(self._server_url))
        self._open_transport()

    def close(self) -> None:
        """Отключиться и больше не переподключаться."""
        self._want_connection = False
        self._reconnect_timer.stop()
        self._ping_timer.stop()
        self._report_timer.stop()
        self._liveness_timer.stop()
        self._send_leave_if_possible()
        self._membership.cancel(_MembershipPhase.CLOSED)
        self._forget_connection_identity()
        self._socket.close()
        self._reset_room()

    def prepare_handoff(self) -> dict[str, str] | None:
        """Получить подтверждение сервера до сохранения одноразового билета."""
        if not self.in_room or not self.connected or not self._resume_token:
            return None
        if self._membership.fence is not None:
            return None
        waiting = (self._membership.generation, self._transport_generation,
                   self._room_code, self._peer_id)
        self._handoff_waiting = waiting
        socket = self._socket
        self._handoff_ready = False
        if not self._send(protocol.message(protocol.HANDOFF_PREPARE)):
            self._handoff_waiting = None
            return None
        loop = QEventLoop(self)
        timer = QTimer(loop)
        timer.setSingleShot(True)
        timer.timeout.connect(loop.quit)
        socket.disconnected.connect(loop.quit)
        self.failed.connect(loop.quit)
        self.handoffReady.connect(loop.quit)
        self._handoffWaitEnded.connect(loop.quit)
        timer.start(HANDOFF_ACK_LIMIT_MS)
        try:
            if not self._handoff_ready:
                loop.exec()
        finally:
            timer.stop()
            if shiboken6.isValid(socket):
                socket.disconnected.disconnect(loop.quit)
            self.failed.disconnect(loop.quit)
            self.handoffReady.disconnect(loop.quit)
            self._handoffWaitEnded.disconnect(loop.quit)
        current = (self._membership.generation, self._transport_generation,
                   self._room_code, self._peer_id)
        accepted = self._handoff_ready and self._handoff_waiting == waiting and current == waiting
        self._handoff_waiting = None
        if not accepted or not self.connected or not self.in_room:
            self.cancel_handoff(restored=True)
            log.warning("Передача комнаты не подтверждена сервером")
            return None
        self._handoff_prepared = True
        return self.handoff_identity()

    def handoff_identity(self) -> dict[str, str] | None:
        """Текущий пропуск для закрытого локального билета комнаты."""
        if not self.in_room or not self.connected or not self._resume_token:
            return None
        return {
            "peer_id": self._peer_id,
            "resume_token": self._resume_token,
            "room_code": self._room_code,
        }

    def cancel_handoff(self, *, restored: bool = False) -> None:
        pending = self._handoff_waiting is not None
        prepared = self._handoff_prepared
        self._handoff_waiting = None
        self._handoff_ready = False
        self._handoff_prepared = False
        if (prepared or restored or pending) and self.connected and self.in_room:
            self._send(protocol.message(protocol.HANDOFF_CANCEL))
            self._start_membership_fence(clears_room=False)
        self._handoffWaitEnded.emit()

    def complete_handoff(self) -> None:
        """Подтвердить ROOM после удаления резервного билета с диска."""
        if self.in_room and self.connected:
            self._send(protocol.message(protocol.HANDOFF_COMPLETE))

    def close_for_handoff(self) -> None:
        """Освободить транспорт без LEAVE_ROOM после подтверждённой передачи."""
        if not self._handoff_prepared:
            self.close()
            return
        self._want_connection = False
        self._reconnect_timer.stop()
        self._ping_timer.stop()
        self._report_timer.stop()
        self._liveness_timer.stop()
        self._membership.cancel(_MembershipPhase.CLOSED)
        self._socket.close()
        self._reset_room()
        log.info("Транспорт комнаты передан следующему процессу")

    def _fail_handoff(self) -> None:
        if not self._handoff_restore_expected:
            return
        self._handoff_restore_expected = False
        self._handoff_ticket_token = ""
        # Ожидаемый код не означает членство нового временного peer. Не
        # посылать LEAVE_ROOM за участника, которого сервер не восстановил.
        self._room_code = ""
        self.close()
        self.handoffFailed.emit()

    def restore_handoff(
        self, server_url: str, display_name: str, fingerprint: str,
        peer_id: str, resume_token: str, room_code: str,
    ) -> bool:
        """Восстановить тот же peer; не выполнять JOIN с новым id при отказе."""
        if self.room_reserved or self.connected:
            return False
        if not peer_id or not resume_token or not protocol.normalize_room_code(room_code):
            return False
        self.open(server_url, display_name, fingerprint)
        if not self._want_connection:
            return False
        self._peer_id = peer_id
        self._resume_token = resume_token
        self._membership.phase = _MembershipPhase.RECOVERING
        self._membership.generation += 1
        self._membership.request = _RoomRequest(
            protocol.JOIN_ROOM, protocol.normalize_room_code(room_code),
        )
        self._membership.resume_requested = True
        self._membership.resume_blocked = False
        self._handoff_restore_expected = True
        self._handoff_ticket_token = resume_token
        self._room_code = protocol.normalize_room_code(room_code)
        return True

    def system_suspend(self) -> None:
        """Сразу признать сокет недействительным перед сном системы."""
        if self._sleeping:
            return
        self._sleeping = True
        self._reconnect_timer.stop()
        if not self._want_connection:
            return
        self._invalidate_after_sleep()

    def system_resume(self) -> None:
        """Переподключить прежний сервер/комнату после сигнала пробуждения."""
        self._sleeping = False
        if not self._want_connection:
            return
        self._reconnect_timer.stop()
        if (
            self._greeted or self.in_room or self._upload_token
            or self._socket.state() != QAbstractSocket.SocketState.UnconnectedState
        ):
            self._invalidate_after_sleep()
        self._reconnect_timer.start(0)

    def _invalidate_after_sleep(self) -> None:
        # QWebSocket может оставаться в ConnectedState с мёртвым TCP после
        # сна. Его сигналы блокируем, а обрыв проводим ровно один раз сами.
        blocker = QSignalBlocker(self._socket)
        try:
            self._socket.abort()
        finally:
            del blocker
        self._on_disconnected()

    # ------------------------------------------------------------ команды

    def create_room(self, private: bool = False) -> bool:
        """Создать комнату. Если связи ещё нет, действие выполнится после неё."""
        if self.room_reserved and self._membership.phase != _MembershipPhase.LEAVING:
            return False
        self._begin_request(_RoomRequest(
            protocol.CREATE_ROOM, request_id=secrets.token_hex(16), private=bool(private),
        ))
        return True

    def join_room(self, code: str) -> None:
        """Войти в комнату по коду."""
        normalized = protocol.normalize_room_code(code)
        if not normalized:
            self.failed.emit(
                "Неверный код",
                "Код состоит из шести символов, например ACD-34F.",
                code,
            )
            return
        if self.room_reserved and self._membership.phase != _MembershipPhase.LEAVING:
            return
        self._begin_request(_RoomRequest(protocol.JOIN_ROOM, normalized))

    def leave_room(self) -> None:
        # Явный выход отменяет уже запланированный автоматический resume. Сам
        # токен сохраняем до следующего WELCOME: если на этом же живом сокете
        # пользователь затем войдёт в другую комнату, новый обрыв ещё можно
        # будет восстановить как тот же логический peer.
        self._membership.cancel(_MembershipPhase.LEAVING)
        self._handoff_waiting = None
        self._handoff_prepared = False
        self._handoff_ready = False
        self._handoff_restore_expected = False
        self._handoff_ticket_token = ""
        self._start_membership_fence(clears_room=True)
        self._reset_room()
        self._handoffWaitEnded.emit()

    def set_source(self, url: str, title: str = "") -> None:
        """Объявить, что смотрим. Доступно только хозяину комнаты."""
        self._send(protocol.message(
            protocol.SET_SOURCE,
            kind=protocol.SOURCE_URL,
            url=url,
            title=title[:protocol.MAX_TITLE_LENGTH],
        ))

    def clear_source(self) -> None:
        """Убрать то, что комната смотрит. Только хозяин."""
        self._send(protocol.message(protocol.CLEAR_SOURCE))

    def send_control(self, action: str, position: float, *, origin: str = "button") -> bool:
        """Отправить команду воспроизведения; вернуть результат отправки."""
        if action not in protocol.CONTROL_ACTIONS:
            raise ValueError(f"Неизвестное действие: {action}")
        command = protocol.message(
            protocol.CONTROL, action=action, position=float(position),
        )
        if self._room_analytics.operations_supported:
            return self._room_analytics.operation(command, self._source_revision, origin)
        return self._send(command)

    def update_local_state(self, position: float, paused: bool) -> None:
        """Запомнить своё положение — оно уходит серверу по таймеру."""
        self._local_position = max(0.0, float(position))
        self._local_paused = bool(paused)

    def set_loaded_revision(self, revision: int) -> None:
        """Отметить, что мы открыли этот по счёту ролик комнаты.

        Пока все не отметились, сервер держит прежний файл: у отставшего
        видео оборвалось бы на середине.
        """
        self._loaded_revision = protocol.clean_revision(revision)

    # ------------------------------------------------------------ очередь

    def queue_add_link(self, url: str, title: str = "") -> None:
        """Поставить в очередь ссылку — она готова к показу сразу."""
        self._send(protocol.message(
            protocol.QUEUE_ADD,
            kind=protocol.ITEM_LINK,
            url=url,
            title=title[:protocol.MAX_TITLE_LENGTH],
        ))

    def queue_add_personal(self, title: str, request_id: str = "") -> None:
        """Занять место в очереди под свой файл. Номер придёт в ``itemAdded``."""
        self._send(protocol.message(
            protocol.QUEUE_ADD,
            kind=protocol.ITEM_PERSONAL,
            title=title[:protocol.MAX_TITLE_LENGTH],
            **({"request_id": cleaned} if (cleaned := protocol.clean_id(request_id)) else {}),
        ))

    def queue_remove(self, item_id: str) -> None:
        self._send(protocol.message(protocol.QUEUE_REMOVE, id=item_id))

    def clear_my_queue(self) -> None:
        """Убрать всё своё из очереди и текущий собственный ролик."""
        self._send(protocol.message(protocol.QUEUE_CLEAR_MINE))

    def queue_move(self, item_id: str, position: int) -> None:
        self._send(protocol.message(protocol.QUEUE_MOVE, id=item_id, to=int(position)))

    def queue_report(self, item_id: str, state: str, progress: float = -1.0) -> None:
        """Доложить комнате, как идёт подготовка нашего ролика."""
        if state not in protocol.OWNER_REPORTED_STATES:
            raise ValueError(f"Недопустимое состояние элемента: {state}")
        self._send(protocol.message(
            protocol.QUEUE_PROGRESS, id=item_id, state=state, progress=float(progress)
        ))

    def report_download(
        self,
        state: str,
        share: float = -1.0,
        *,
        downloaded: int = 0,
        total: int = 0,
        speed: int = 0,
        intent: int = 0,
    ) -> None:
        """Доложить комнате, как идёт скачивание ролика к нам на диск.

        Доклад несёт ревизию открытого ролика: смена источника могла
        разминуться с докладом в пути, и без ревизии «готов» прежнего
        ролика выглядел бы готовностью нового.
        """
        if state not in protocol.DOWNLOAD_STATES:
            raise ValueError(f"Недопустимое состояние загрузки: {state}")
        self._send(protocol.message(
            protocol.DOWNLOAD_REPORT,
            state=state,
            share=float(share),
            revision=self._loaded_revision,
            bytes=protocol.clean_count(downloaded),
            total=protocol.clean_count(total),
            speed=protocol.clean_count(speed),
            intent=protocol.clean_revision(intent),
        ))

    def request_buffer(self, intent: int) -> bool:
        """Событийный запрос ожидания; не даёт права менять позицию комнаты."""
        return self._send(protocol.message(
            protocol.BUFFER_NEEDED, revision=self._loaded_revision,
            intent=protocol.clean_revision(intent),
        ))

    def buffer_override(self, intent: int, *, start: bool = False) -> bool:
        """Отпустить барьер; ``start`` также запрашивает единый общий запуск.

        Контекст берётся только из принятых серверных снимков. Старое
        решение не может продолжить другую комнату, ролик или ручную паузу.
        Автоматический отказ ждать сохраняет паузу (start=False).
        """
        command = protocol.message(
            protocol.BUFFER_OVERRIDE, intent=protocol.clean_revision(intent),
            room=self._room_code, source_revision=self._source_revision,
            revision=self._playback_revision, start=start,
        )
        if self._room_analytics.operations_supported:
            return self._room_analytics.operation(command, self._source_revision,
                                                  "button" if start else "system")
        return self._send(command)

    def set_control_right(self, peer_id: str, allowed: bool) -> None:
        """Выдать или отобрать право перематывать. Доступно хозяину комнаты."""
        self._send(protocol.message(
            protocol.CONTROL_RIGHT, peer=protocol.clean_id(peer_id), allowed=bool(allowed)
        ))

    def set_room_private(self, private: bool) -> None:
        """Скрыть или опубликовать комнату. Доступно её хозяину."""
        self._send(protocol.message(
            protocol.SET_ROOM_PRIVATE, private=bool(private)
        ))

    def play_next(self, *, origin: str = "button") -> None:
        """Включить следующий готовый ролик. Доступно хозяину комнаты."""
        command = protocol.message(protocol.NEXT)
        if self._room_analytics.operations_supported:
            self._room_analytics.operation(command, self._source_revision, origin)
        else:
            self._send(command)

    # ------------------------------------------------------------ приём

    @Slot(str)
    def _on_message(self, raw: str) -> None:
        try:
            data = protocol.decode(raw)
            protocol.validate_snapshot(data)
        except protocol.ProtocolError as exc:
            log.warning("Испорченное сообщение от сервера: %s", exc)
            return

        kind = data["t"]

        if not self._want_connection or not self.transport_connected:
            return
        if (kind not in {protocol.PONG, protocol.WELCOME, protocol.ROOM,
                         protocol.ERROR, protocol.HANDOFF_READY}
                and not self.in_room):
            return

        if kind == protocol.PONG:
            self._handle_pong(data)
        elif kind == protocol.WELCOME:
            self._handle_welcome(data)
        elif kind == protocol.ROOM:
            self._handle_room(data)
        elif kind == protocol.ROOM_PRIVACY:
            self._handle_room_privacy(data)
        elif kind == protocol.HANDOFF_READY:
            current = (self._membership.generation, self._transport_generation,
                       self._room_code, self._peer_id)
            if self._handoff_waiting == current and self.in_room:
                self._handoff_ready = True
                self.handoffReady.emit()
        elif kind == protocol.SOURCE:
            revision = protocol.clean_revision(data.get("revision"))
            playback_revision = protocol.clean_revision(
                (data.get("playback") or {}).get("revision")
            )
            if revision < self._source_revision or (
                revision == self._source_revision
                and playback_revision < self._playback_revision
            ):
                log.debug("Запоздалый SOURCE ревизии %s отброшен", revision)
                return
            self._source_revision = revision
            self._playback_revision = max(self._playback_revision, playback_revision)
            self._source_item_id = protocol.clean_id(data.get("item_id")) if data.get("url") else ""
            self._source_owner_id = (
                protocol.clean_text(data.get("owner"), 64) if data.get("url") else ""
            )
            generation = self._membership.generation
            self.sourceReceived.emit(data)
            if generation == self._membership.generation and self.in_room:
                self._flush_pending_playback()
        elif kind == protocol.PLAYBACK:
            self._handle_playback(data)
        elif kind == protocol.PEERS_STATE:
            self._handle_peers_state(data)
        elif kind == protocol.QUEUE:
            self._handle_queue(data)
        elif kind == protocol.PEER_JOINED:
            self._handle_peer_joined(data)
        elif kind == protocol.PEER_LEFT:
            self._handle_peer_left(data)
        elif kind == protocol.ERROR:
            self._handle_error(data)
        else:
            log.debug("Сообщение без обработчика: %s", kind)

    def _handle_playback(self, data: dict[str, Any]) -> None:
        source_revision = protocol.clean_revision(data.get("source_revision"))
        revision = protocol.clean_revision(data.get("revision"))
        if source_revision < self._source_revision:
            log.debug("Запоздалый PLAYBACK источника %s отброшен", source_revision)
            return
        if source_revision > self._source_revision:
            pending = self._pending_playback
            if pending is None or (
                source_revision, revision
            ) >= (
                protocol.clean_revision(pending.get("source_revision")),
                protocol.clean_revision(pending.get("revision"))
            ):
                self._pending_playback = data
            return
        if revision < self._playback_revision:
            log.debug("Запоздалый PLAYBACK ревизии %s отброшен", revision)
            return
        self._playback_revision = revision
        self.playbackReceived.emit(data)

    def _flush_pending_playback(self) -> None:
        pending = self._pending_playback
        if pending is None:
            return
        source_revision = protocol.clean_revision(pending.get("source_revision"))
        if source_revision > self._source_revision:
            return
        self._pending_playback = None
        if source_revision == self._source_revision:
            self._handle_playback(pending)

    def _handle_welcome(self, data: dict[str, Any]) -> None:
        if not self._want_connection or self._greeted:
            return
        previous_peer_id = self._peer_id
        previous_epoch = self._server_epoch
        membership = self._membership
        attempted_resume = membership.resume_requested
        self._peer_id = protocol.clean_text(data.get("peer_id"), 64)
        self._server_epoch = protocol.clean_text(data.get("server_epoch"), 32)
        if previous_epoch and self._server_epoch != previous_epoch:
            self._source_revision = 0
            self._source_owner_id = ""
            self._source_item_id = ""
            self._playback_revision = 0
            self._pending_playback = None
        self._upload_token = protocol.clean_text(data.get("upload_token"), 128)
        self._resume_token = protocol.clean_text(data.get("resume_token"), 128)
        membership.resume_requested = False
        self._credentials_pending = True
        self._greeted = True
        self._hello_sent_at = None
        self._last_pong_at = monotonic_ms()
        self._reconnect_attempt = 0
        self._outage_notified = False
        if self._handoff_restore_expected and self._peer_id != previous_peer_id:
            log.warning("Сервер не восстановил участника после смены режима")
            self._fail_handoff()
            return
        if attempted_resume and previous_peer_id and self._peer_id == previous_peer_id:
            log.info("Сеанс комнаты восстановлен, идентификатор %s", self._peer_id)
        else:
            log.info("Сервер комнат принял подключение, идентификатор %s", self._peer_id)

        self._ping_count = 0
        self._ping_timer.start(FAST_PING_MS)
        # TCP-connect emitted connectionChanged while ``connected`` was ещё
        # False. WELCOME is the transition to authenticated/ready state.
        if membership.phase == _MembershipPhase.LEAVING:
            self._start_membership_fence(clears_room=True)
        elif attempted_resume and previous_peer_id and self._peer_id == previous_peer_id:
            # The same HELLO handler returns ROOM, or NOT_IN_ROOM when the
            # pending enter never committed. A duplicate JOIN has a second
            # indistinguishable ROOM and is not sent.
            pass
        elif membership.request is not None:
            membership.phase = _MembershipPhase.ENTERING
            self._send(membership.request.payload())
        self._send_ping()
        self.connectionChanged.emit()

    def _handle_room(self, data: dict[str, Any]) -> None:
        membership = self._membership
        recovering = membership.phase == _MembershipPhase.RECOVERING
        if membership.phase not in {_MembershipPhase.ENTERING, _MembershipPhase.RECOVERING}:
            log.debug("ROOM отброшен: актуального входа не ожидается")
            return
        room_code = protocol.normalize_room_code(str(data.get("code") or ""))
        private = data.get("private")
        if not room_code or type(private) is not bool:
            self._fail_handoff()
            self.failed.emit(
                "Комната",
                "Сервер прислал повреждённое состояние комнаты.",
                "неверный код или режим приватности",
            )
            return
        if self._handoff_restore_expected and room_code != self._room_code:
            log.warning("Сервер вернул другую комнату после смены режима")
            self._fail_handoff()
            return
        request = membership.request
        incoming_request_id = protocol.clean_id(data.get("request_id"))
        if request is None or (
            request.action == protocol.JOIN_ROOM and request.code != room_code
        ) or (
            request.action == protocol.CREATE_ROOM and incoming_request_id != request.request_id
        ):
            log.debug("ROOM отброшен: не соответствует актуальному входу")
            return
        restoring_handoff = self._handoff_restore_expected
        same_logical_room = room_code == self._room_code
        if not same_logical_room:
            # Ревизия ролика считается в своей комнате: в чужой она совпала
            # бы случайно, и доклад о прежнем ролике сервер принял бы за
            # доклад о новом.
            self._loaded_revision = 0
            self._source_revision = 0
            self._playback_revision = 0
            self._pending_playback = None
        source = data.get("source") or {}
        source_revision = protocol.clean_revision(source.get("revision"))
        playback_revision = protocol.clean_revision(
            (data.get("playback") or {}).get("revision")
        )
        if same_logical_room and (
            source_revision < self._source_revision
            or (source_revision == self._source_revision
                and playback_revision < self._playback_revision)
        ):
            log.debug("Запоздалый ROOM отброшен: источник=%s, просмотр=%s",
                      source_revision, playback_revision)
            return
        incoming_queue_revision = protocol.clean_revision(data.get("queue_revision"))
        keep_newer_queue = (
            same_logical_room and incoming_queue_revision < self._queue_revision
        )
        self._room_code = room_code
        self._room_private = private
        membership.phase = _MembershipPhase.JOINED
        membership.resume_blocked = False
        membership.request = None
        self._host_id = protocol.clean_text(data.get("host"), 64)
        self._members = self._clean_members(data.get("members"))
        if not keep_newer_queue:
            self._queue_revision = incoming_queue_revision
        self._reconnect_attempt = 0
        self._outage_notified = False

        self._report_timer.start()
        log.info("Вход в комнату подтверждён, участников %s", len(self._members))

        if not keep_newer_queue:
            self._queue = self._clean_queue(data.get("queue"))

        self._source_revision = source_revision
        self._playback_revision = max(self._playback_revision, playback_revision)
        self._source_owner_id = (
            protocol.clean_text(source.get("owner"), 64) if source.get("url") else ""
        )
        self._source_item_id = protocol.clean_id(source.get("item_id")) if source.get("url") else ""
        notify_credentials = self._credentials_pending
        self._credentials_pending = False
        if restoring_handoff:
            self._handoff_restore_expected = False
            self._handoff_ticket_token = ""

        generation = membership.generation
        self._room_analytics.configure(self._server_url, self._upload_token, self._fingerprint)
        self.roomChanged.emit()
        if generation != membership.generation or not self.in_room:
            return
        self.membersChanged.emit(self._members)
        if generation != membership.generation or not self.in_room:
            return
        self.queueChanged.emit(self._queue)
        if generation != membership.generation or not self.in_room:
            return
        self.roomEntered.emit(data)
        if generation != membership.generation or not self.in_room:
            return
        # Только ROOM подтверждает, что новый upload-token уже относится к
        # участнику этой комнаты. При неудачном resume WELCOME приходит до
        # JOIN, и ранний HTTP-запрос получил бы 409 и потерял подготовку.
        if notify_credentials:
            self.credentialsChanged.emit()
            if generation != membership.generation or not self.in_room:
                return

        if source.get("url"):
            self.sourceReceived.emit(protocol.message(
                protocol.SOURCE, **source, playback=data.get("playback") or {}
            ))
            if generation != membership.generation or not self.in_room:
                return
        self._flush_pending_playback()
        if restoring_handoff and generation == membership.generation and self.in_room:
            feature_event("handoff_restore")
            self.handoffRestored.emit()
        elif recovering and same_logical_room and generation == membership.generation and self.in_room:
            feature_event("reconnect_restore")

    def _handle_room_privacy(self, data: dict[str, Any]) -> None:
        private = data.get("private")
        if type(private) is not bool:
            log.warning("Сервер прислал повреждённую приватность комнаты")
            return
        if self._room_private == private:
            return
        self._room_private = private
        self.roomChanged.emit()

    def _handle_queue(self, data: dict[str, Any]) -> None:
        revision = protocol.clean_revision(data.get("revision"))
        if revision < self._queue_revision:
            log.debug(
                "Устаревший снимок очереди отброшен: %s < %s",
                revision,
                self._queue_revision,
            )
            return
        self._queue_revision = revision
        self._queue = self._clean_queue(data.get("items"))
        generation = self._membership.generation
        self.queueChanged.emit(self._queue)
        if generation != self._membership.generation or not self.in_room:
            return

        # Номер приходит только тому, кто добавил: под ним он будет грузить файл.
        added = protocol.clean_id(data.get("added"))
        request_id = protocol.clean_id(data.get("added_request_id"))
        if added:
            self.itemAdded.emit(added)
            if generation != self._membership.generation or not self.in_room:
                return
            self.queueItemAdded.emit(added, request_id)

    def _handle_peer_joined(self, data: dict[str, Any]) -> None:
        peer = data.get("peer") or {}
        cleaned = self._clean_members([peer])
        if cleaned:
            peer = cleaned[0]
            self._members = [m for m in self._members if m.get("id") != peer.get("id")]
            if len(self._members) < protocol.MAX_ROOM_MEMBERS:
                self._members.append(peer)
        self.membersChanged.emit(self._members)

    def _handle_peer_left(self, data: dict[str, Any]) -> None:
        peer_id = protocol.clean_text(data.get("peer_id"), 64)
        self._members = [m for m in self._members if m.get("id") != peer_id]

        host_id = protocol.clean_text(data.get("host"), 64)
        if host_id and host_id != self._host_id:
            self._host_id = host_id
            for member in self._members:
                member["host"] = member.get("id") == host_id
            self.roomChanged.emit()

        self.membersChanged.emit(self._members)

    def _handle_peers_state(self, data: dict[str, Any]) -> None:
        """Сводка комнаты: кто на какой секунде, кто сколько скачал.

        Сводка не заменяет список участников: в ней нет флага хозяина, а
        входы и выходы приходят отдельными событиями. Из неё переносятся
        только меняющиеся поля. ``membersChanged`` уходит лишь тогда, когда
        изменилось видимое интерфейсу поле: сводка приходит каждые две
        секунды, а на каждый такой сигнал QML пересобирает строки
        участников — вместе с галочкой, по которой хозяин мог кликать.
        """
        peers = self._clean_members(data.get("peers"))
        fresh_by_id = {str(peer.get("id")): peer for peer in peers}
        changed = False
        for member in self._members:
            fresh = fresh_by_id.get(str(member.get("id")))
            if fresh is None:
                continue
            for key in ("download", "downloadShare", "canControl", "canStartAnyway", "awaited"):
                if member.get(key) != fresh.get(key):
                    member[key] = fresh.get(key)
                    changed = True
            # Байты, скорость и номер барьера меняются с каждым докладом.
            # Список на них не перерисовывается, но расчёт окна без них
            # слеп: скорость соседа оставалась нулём из снимка ROOM, и
            # «окно готово» не уходило на сервер ни у кого в комнате.
            for key in ("downloadBytes", "downloadTotal", "downloadSpeed",
                        "bufferIntent", "position", "paused"):
                if key in fresh:
                    member[key] = fresh[key]
        if changed:
            self.membersChanged.emit(self._members)
        self.peersStateReceived.emit(self._members)

    def _handle_pong(self, data: dict[str, Any]) -> None:
        incoming = (protocol.clean_revision(data.get("seq")),
                    protocol.clean_timestamp(data.get("t1")))
        if self._membership.fence == incoming:
            self._finish_membership_fence()
            return  # Server-side cleanup is not a clock/RTT measurement.
        outstanding = self._pending_ping
        if outstanding is None:
            return
        sequence = protocol.clean_revision(data.get("seq"))
        sent_at = protocol.clean_timestamp(data.get("t1"))
        if (sequence, sent_at) != outstanding:
            return
        self._pending_ping = None
        received_at = monotonic_ms()
        received_server = protocol.clean_timestamp(data.get("t2"))
        sent_server = protocol.clean_timestamp(data.get("t3"))
        if not received_server or not sent_server:
            return
        if not self._clock.observe_four(sent_at, received_server, sent_server, received_at):
            return
        self._last_pong_at = received_at

        self._ping_count += 1
        if self._ping_count >= FAST_PING_COUNT:
            latest_rtt = self._clock.samples[-1].round_trip_ms
            poor_network = (
                self._clock.jitter_ms > 30
                or latest_rtt > max(100.0, self._clock.round_trip_ms * 1.8)
            )
            self._ping_timer.start(DEGRADED_PING_MS if poor_network else SLOW_PING_MS)
        if self._ping_count == FAST_PING_COUNT:
            log.info(
                "Часы согласованы: смещение %.0f мс, задержка %.0f мс",
                self._clock.offset_ms,
                self._clock.round_trip_ms,
            )
        self.clockChanged.emit()

    def _handle_error(self, data: dict[str, Any]) -> None:
        code = str(data.get("code") or "")
        message = str(data.get("message") or protocol.UNKNOWN_ERROR)
        details = str(data.get("details") or "")
        request_id = protocol.clean_id(data.get("request_id"))
        membership = self._membership
        request = membership.request
        if code == protocol.ERR_VERSION:
            self._want_connection = False
            self._reconnect_timer.stop()
            membership.cancel(_MembershipPhase.CLOSED)
        elif membership.phase == _MembershipPhase.LEAVING:
            return  # A cancelled enter cannot reject its deferred successor.
        elif (code == protocol.ERR_NOT_IN_ROOM
              and membership.phase == _MembershipPhase.RECOVERING
              and request is not None and not self._handoff_restore_expected):
            membership.phase = _MembershipPhase.ENTERING
            self._send(request.payload())
            return
        elif request is not None and code in {
            protocol.ERR_NO_ROOM, protocol.ERR_ROOM_FULL,
            protocol.ERR_RATE_LIMIT, protocol.ERR_BAD_MESSAGE,
        }:
            if request_id and request_id != request.request_id:
                return
            membership.cancel(_MembershipPhase.IDLE)
            self._reset_room()
        if self._handoff_restore_expected:
            self._fail_handoff()
        log.warning("Сервер комнат отказал (%s): %s", code, details or message)
        self.failed.emit(
            FAILED_VERSION if code == protocol.ERR_VERSION else FAILED_ROOM,
            message, details,
        )
        if request_id:
            self.queueAddRejected.emit(request_id, code, message)

    # ------------------------------------------------------------ сокет

    @Slot()
    def _on_connected(self) -> None:
        if self._sleeping or not self._want_connection:
            self._socket.abort()
            return
        # Для wss с pin сверка обязана случиться до HELLO: в нём может быть
        # одноразовый resume-token. CA-valid сертификат не вызывает
        # sslErrors, поэтому одной проверки в том сигнале недостаточно.
        if self._fingerprint and not qt_pinning.peer_trusted(
            self._socket.sslConfiguration(), self._fingerprint
        ):
            self._reject_wrong_server()
            return
        log.info("Соединение с сервером комнат установлено")
        self._greeted = False
        # Смещение относится к конкретному соединению/серверу. Старые
        # образцы могли дать резкую ложную перемотку сразу после возврата.
        self._clock.reset()
        self._pending_ping = None
        self._ping_count = 0
        self._hello_sent_at = monotonic_ms()
        self._last_pong_at = None
        self._liveness_timer.start()
        hello = protocol.message(
            protocol.HELLO,
            version=protocol.PROTOCOL_VERSION,
            name=self._display_name,
        )
        if self._membership.resume_requested and self._resume_token:
            hello["resume_token"] = (
                self._handoff_ticket_token
                if self._handoff_restore_expected else self._resume_token
            )
            if self._handoff_restore_expected:
                hello["handoff"] = True
        self._send(hello)
        self.connectionChanged.emit()

    @Slot()
    def _on_disconnected(self) -> None:
        self._room_analytics.reset()
        log.info("Соединение с сервером комнат закрыто")
        self._greeted = False
        membership = self._membership
        was_confirmed = self.in_room
        if membership.phase == _MembershipPhase.LEAVING:
            request, membership.deferred = membership.deferred, None
            membership.fence = None
            membership.phase = _MembershipPhase.ENTERING if request else _MembershipPhase.IDLE
            membership.request = request
        elif membership.phase in {_MembershipPhase.JOINED, _MembershipPhase.ENTERING}:
            membership.phase = _MembershipPhase.RECOVERING
            if membership.request is None and self._room_code:
                membership.request = _RoomRequest(protocol.JOIN_ROOM, self._room_code)
        membership.fence = None
        self._handoff_waiting = None
        self._handoff_ready = False
        self._handoff_prepared = False
        self._upload_token = ""
        self._ping_timer.stop()
        self._report_timer.stop()
        self._liveness_timer.stop()
        self._hello_sent_at = None
        self._last_pong_at = None
        if self._want_connection:
            # Resume нужен и между запросом CREATE/JOIN и ответом ROOM: сервер
            # уже мог выполнить запрос, хотя клиент ещё не знает код комнаты.
            membership.resume_requested = bool(
                membership.phase == _MembershipPhase.RECOVERING
                and not membership.resume_blocked and self._resume_token
            )
            if not self._sleeping:
                exponent = min(self._reconnect_attempt, 8)
                maximum = min(RECONNECT_CAP_MS, RECONNECT_BASE_MS * (2**exponent))
                delay = max(RECONNECT_BASE_MS, int(self._jitter(RECONNECT_BASE_MS, maximum)))
                self._reconnect_attempt += 1
                self._reconnect_timer.start(delay)
        else:
            membership.resume_requested = False
        self._handoffWaitEnded.emit()
        self.connectionChanged.emit()
        if was_confirmed:
            self.roomChanged.emit()

    @Slot(list)
    def _on_ssl_errors(self, errors: list) -> None:
        """Свой сертификат сервера: верим ему ровно по отпечатку.

        Позвать ``ignoreSslErrors`` без разбора значило бы принимать любой
        сертификат — то есть отдать комнату первому, кто встанет
        посередине. Поэтому сверяется отпечаток, и только он.
        """
        if not self._fingerprint:
            log.warning("Сертификат сервера не принят: отпечаток неизвестен")
            return

        if not qt_pinning.peer_trusted(self._socket.sslConfiguration(), self._fingerprint):
            self._reject_wrong_server()
            return

        # Ошибки относятся к тому же сертификату: он самоподписанный и
        # чужим центрам неизвестен. Отпечаток сошёлся — этого достаточно.
        self._socket.ignoreSslErrors(errors)

    def _reject_wrong_server(self) -> None:
        """Не отдать секреты узлу с чужим сертификатом и не стучать повторно."""
        log.warning(
            "Сертификат сервера не совпал с отпечатком из ссылки — соединения нет"
        )
        self._want_connection = False
        self._outage_notified = True
        self._reconnect_timer.stop()
        self._socket.abort()
        self._fail_handoff()
        self.failed.emit(
            FAILED_WRONG_SERVER,
            f"{WRONG_SERVER.message} {WRONG_SERVER.hint}",
            "",
        )

    @Slot()
    def _on_socket_error(self) -> None:
        if self._sleeping:
            return
        message = self._socket.errorString()
        log.warning("Ошибка соединения с сервером комнат: %s", message)
        if not self._outage_notified:
            self._outage_notified = True
            self.failed.emit(
                FAILED_NO_CONNECTION,
                "Не удалось связаться с сервером комнат. Проверьте подключение к интернету.",
                message,
            )

    @Slot()
    def _reconnect(self) -> None:
        if (
            self._want_connection
            and not self._sleeping
            and self._socket.state() == QAbstractSocket.SocketState.UnconnectedState
        ):
            log.info("Повторное подключение к серверу комнат")
            self._open_transport()

    # ------------------------------------------------------------ таймеры

    @Slot()
    def _check_liveness(self) -> None:
        if self._sleeping or not self._want_connection or not self.transport_connected:
            return
        now = monotonic_ms()
        fence = self._membership.fence
        if fence is not None and now - fence[1] >= MEMBERSHIP_FENCE_TIMEOUT_MS:
            self._abort_transport("не подтверждено завершение прежнего входа")
            return
        if not self._greeted:
            expired = (
                self._hello_sent_at is not None
                and now - self._hello_sent_at >= WELCOME_TIMEOUT_MS
            )
        else:
            # Несколько потерянных ping допустимы. Срок зависит от RTT и
            # джиттера, но ограничен: зависший сервер не держит комнату вечно.
            limit = min(90_000, max(
                LIVENESS_TIMEOUT_MS,
                4 * self._clock.round_trip_ms + 8 * self._clock.jitter_ms,
            ))
            expired = self._last_pong_at is not None and now - self._last_pong_at >= limit
        if expired:
            self._abort_transport("сервер не подтвердил живое соединение")

    def _abort_transport(self, reason: str) -> None:
        if not self.transport_connected:
            return
        log.warning("Соединение комнаты прервано: %s", reason)
        self._liveness_timer.stop()
        # Единственный штатный disconnected сохранит resume и назначит
        # прежний backoff; здесь не создаётся второй цикл повторов.
        self._socket.abort()

    @Slot()
    def _send_ping(self) -> None:
        if self._membership.fence is not None:
            return
        now = monotonic_ms()
        if self._pending_ping is not None:
            age = now - self._pending_ping[1]
            if age < max(PING_TIMEOUT_MS, 2 * self._clock.round_trip_ms):
                return
            # Новый запрос вытесняет потерянный: поздний ответ на старый seq
            # уже не меняет часы. При потере ответов повторяем чаще.
            self._ping_timer.start(DEGRADED_PING_MS)
        self._ping_sequence = (self._ping_sequence % 1_000_000_000) + 1
        self._pending_ping = (self._ping_sequence, now)
        if self._send(protocol.message(protocol.PING, seq=self._ping_sequence, t1=now)) is False:
            self._pending_ping = None

    @Slot()
    def _send_report(self) -> None:
        if not self.in_room:
            return
        report = protocol.message(
            protocol.REPORT_STATE,
            position=self._local_position,
            paused=self._local_paused,
            revision=self._loaded_revision,
            rtt_ms=round(self._clock.round_trip_ms),
            jitter_ms=round(self._clock.jitter_ms),
        )
        if self._sync_execution is not None:
            start_at, lateness, latency = self._sync_execution
            report.update(
                start_at_mono_ms=start_at,
                start_lateness_ms=lateness,
                command_latency_ms=latency,
            )
        self._send(report)

    # ------------------------------------------------------------ служебное

    def _send(self, payload: dict[str, Any]) -> bool:
        """Отправить, если есть кому. Ответ — ушло ли: отправитель знает это сразу."""
        if not self.transport_connected:
            log.debug("Сообщение %s не отправлено: нет соединения", payload.get("t"))
            return False
        kind = str(payload.get("t") or "")
        if kind != protocol.HELLO and not self._greeted:
            log.debug("Сообщение %s не отправлено: WELCOME ещё не получен", kind)
            return False
        if kind in protocol.ROOM_MESSAGES and not self.in_room:
            log.debug("Сообщение %s не отправлено: вход в комнату не подтверждён", kind)
            return False
        encoded = protocol.encode(payload)
        size = len(encoded.encode("utf-8")) + 14
        if self._socket.bytesToWrite() + size > MAX_OUTGOING_BYTES:
            self._abort_transport("переполнен исходящий буфер")
            return False
        if self._socket.sendTextMessage(encoded) < 0:
            self._abort_transport("не удалось передать кадр")
            return False
        return True

    def _forget_connection_identity(self) -> None:
        """Забыть секреты peer при явном завершении или смене сервера."""
        self._greeted = False
        self._peer_id = ""
        self._upload_token = ""
        self._resume_token = ""
        self._membership.resume_requested = False
        self._membership.fence = None
        self._handoff_waiting = None
        self._credentials_pending = False
        # Билет передачи — пропуск того же peer на прежнем сервере. Новый
        # сервер выдаст другой peer_id, и ожидание восстановления закрыло бы
        # только что открытое соединение как отказ передачи.
        self._handoff_restore_expected = False
        self._handoff_ticket_token = ""
        self._handoff_prepared = False
        self._handoff_ready = False
        self._handoffWaitEnded.emit()

    def _send_leave_if_possible(self) -> None:
        """Закрыть серверный peer явно, не оставляя grace-призрака."""
        if self.connected and self.room_reserved:
            self._send(protocol.message(protocol.LEAVE_ROOM))
            # Следом часто идёт `abort()`, а он выбрасывает неотправленный
            # буфер: LEAVE не доходил, и участник висел призраком весь grace.
            self._socket.flush()

    @staticmethod
    def _clean_members(value: Any) -> list[dict[str, Any]]:
        """Ограничить данные удалённого сервера перед передачей в QML."""
        if not isinstance(value, list):
            return []

        result: list[dict[str, Any]] = []
        seen: set[str] = set()
        for raw in value[: protocol.MAX_ROOM_MEMBERS]:
            if not isinstance(raw, dict):
                continue
            peer_id = protocol.clean_text(raw.get("id"), 64)
            if not peer_id or peer_id in seen:
                continue
            seen.add(peer_id)
            result.append({
                "id": peer_id,
                "name": protocol.clean_peer_name(raw.get("name")),
                "host": bool(raw.get("host", False)),
                # Поля обязательны: сервер другой версии сюда не доберётся —
                # рукопожатие разойдётся на PROTOCOL_VERSION раньше.
                "download": protocol.clean_download_state(raw.get("download")),
                "downloadShare": protocol.clean_share(raw.get("downloadShare")),
                "downloadBytes": protocol.clean_count(raw.get("downloadBytes")),
                "downloadTotal": protocol.clean_count(raw.get("downloadTotal")),
                "downloadSpeed": protocol.clean_count(raw.get("downloadSpeed")),
                "bufferIntent": protocol.clean_revision(raw.get("bufferIntent")),
                "canControl": bool(raw.get("canControl", False)),
                "canStartAnyway": raw.get("canStartAnyway") is True,
                "awaited": bool(raw.get("awaited", False)),
                **({"position": protocol.clean_position(raw.get("position"))}
                   if "position" in raw else {}),
                **({"paused": bool(raw.get("paused"))} if "paused" in raw else {}),
            })
        return result

    def _clean_queue(self, value: Any) -> list[dict[str, Any]]:
        """Ограничить данные удалённого сервера перед передачей в QML."""
        if not isinstance(value, list):
            return []

        result: list[dict[str, Any]] = []
        seen: set[str] = set()
        for raw in value[: protocol.MAX_QUEUE_ITEMS]:
            if not isinstance(raw, dict):
                continue
            item_id = protocol.clean_id(raw.get("id"))
            state = str(raw.get("state") or "")
            if not item_id or item_id in seen or state not in protocol.ITEM_STATES:
                continue
            seen.add(item_id)

            owner = protocol.clean_text(raw.get("owner"), 64)
            size = protocol.clean_count(raw.get("size"))

            result.append({
                "id": item_id,
                "kind": str(raw.get("kind") or ""),
                "owner": owner,
                "ownerName": protocol.clean_peer_name(raw.get("owner_name")),
                "title": protocol.clean_text(raw.get("title"), protocol.MAX_TITLE_LENGTH),
                "state": state,
                "progress": protocol.clean_share(raw.get("progress")),
                "size": size,
                "mine": bool(owner) and owner == self._peer_id,
                "requestId": protocol.clean_id(raw.get("request_id")),
            })
        return result

    def _reset_room(self) -> None:
        self._room_analytics.reset("membership_required")
        self._room_code = ""
        self._room_private = False
        self._host_id = ""
        self._members = []
        self._queue = []
        self._queue_revision = 0
        self._source_owner_id = ""
        self._source_item_id = ""
        self._source_revision = 0
        self._playback_revision = 0
        self._pending_playback = None
        self._loaded_revision = 0
        self._local_position = 0.0
        self._local_paused = True
        self._sync_execution = None
        self._report_timer.stop()
        generation = self._membership.generation
        self.roomChanged.emit()
        if generation != self._membership.generation:
            return
        self.membersChanged.emit(self._members)
        if generation != self._membership.generation:
            return
        self.queueChanged.emit(self._queue)
