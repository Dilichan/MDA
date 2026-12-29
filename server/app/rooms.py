"""Состояние комнат: кто где, что смотрим, на какой секунде.

Модуль намеренно ничего не знает про WebSocket и aiohttp — он оперирует
участниками и комнатами. Благодаря этому вся логика (вход, выход, передача
прав, переполнение) проверяется обычными тестами без сети.

Отправкой сообщений занимается ``main.py``: он спрашивает у комнаты список
получателей и рассылает им кадры.
"""

from __future__ import annotations

import logging
import secrets
import time
import uuid
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from app import protocol

log = logging.getLogger(__name__)

# Комната без участников живёт ещё столько секунд. Даёт хозяину переподключиться
# после обрыва связи, не потеряв код и не собирая всех заново.
EMPTY_ROOM_TTL = 120.0

# Сколько ждать отставших, прежде чем удалить досмотренный ролик. Обычно все
# переключаются за секунду-другую, но участник с медленным диском или в
# свёрнутом окне не должен стоить остальным места на сервере.
HANDOVER_TIMEOUT = 20.0

# Краткий сетевой обрыв не равен выходу из комнаты. В течение этого срока
# логический участник сохраняет место, права хозяина и свою очередь. Вернуться
# к нему можно только по длинному случайному пропуску, полученному при HELLO;
# имя и IP для восстановления намеренно не используются.
DISCONNECT_GRACE_SECONDS = 20.0

# Только подтверждённый переход между процессами сохраняет место дольше
# обычного сетевого обрыва. Предел освобождает комнату, если новый процесс
# так и не появился; решение о передаче принимает флаг, а не этот таймер.
HANDOFF_MAX_SECONDS = 15 * 60.0

# Предел на число комнат: VPS слабый, и бесконечный рост памяти ему ни к чему.
MAX_ROOMS = 500

# Optional motion admission never retains more than this recent state history.
MOTION_LATE_WINDOW_MS = 120_000
MAX_MOTION_WINDOWS = 256


class RoomError(Exception):
    """Отказ с кодом из протокола — его можно отправить клиенту как есть."""

    def __init__(self, code: str, details: str = "") -> None:
        super().__init__(code)
        self.code = code
        self.details = details


@dataclass(slots=True)
class Peer:
    """Один подключённый клиент."""

    id: str
    name: str = protocol.DEFAULT_NAME
    room_code: str = ""
    # Local delivery ownership, never sent over the wire. A -> leave -> A
    # is a different membership even when the room code is unchanged.
    membership_epoch: int = field(default=0, init=False)
    analytics_joined_ms: float = field(default=0, init=False, repr=False)
    position: float = 0.0
    paused: bool = True
    reported_at_ms: int = 0
    rtt_ms: float = 0.0
    jitter_ms: float = 0.0
    command_latency_ms: float = 0.0
    start_lateness_ms: float = 0.0
    # Какой по счёту ролик комнаты у него открыт. По этому полю видно, все ли
    # уже перешли на новый и можно ли удалять прежний файл.
    revision: int = 0
    # Одноразовый пропуск для безопасного восстановления после нового
    # WebSocket-соединения; после успешного resume сразу ротируется.
    resume_token: str = field(default_factory=lambda: secrets.token_urlsafe(32))
    # ``None`` — соединение живо; число — когда оборвалось.
    disconnected_at: float | None = None
    handoff_deadline: float | None = None
    # Старый билет остаётся пригодным до подтверждения ROOM новым процессом.
    handoff_token: str = ""
    # Участник подготовил передачу и ещё не вернулся новым процессом: смена
    # режима Steam Deck. Прежний процесс ещё на связи, но окна у него уже нет.
    handoff_away: bool = False
    # Реальный TCP-адрес для процессных abuse limits; не публикуется клиентам.
    remote_ip: str = ""
    # Ролик смотрят с диска, поэтому перед стартом комната ждёт, пока все
    # его скачают. Состояние видно всем: иначе ожидание выглядит зависанием.
    download_state: str = protocol.DOWNLOAD_IDLE
    download_share: float = -1.0
    download_bytes: int = 0
    download_total: int = 0
    download_speed: int = 0
    buffer_intent: int = 0
    # Право перематывать выдаёт хозяин — каждому отдельно. Живёт на
    # логическом участнике и потому переживает переподключение.
    can_control: bool = False

    def reset_download(self) -> None:
        """Начать скачивание с нуля — при входе и при каждой смене ролика.

        Одно правило на оба повода: без сброса комната считала бы готовым
        того, кто скачал прежний ролик, и запускала бы просмотр, пока у
        него не скачано ни байта.
        """
        self.download_state = protocol.DOWNLOAD_IDLE
        self.download_share = -1.0
        self.download_bytes = 0
        self.download_total = 0
        self.download_speed = 0
        self.buffer_intent = 0

    def public(
        self, *, is_host: bool, can_control: bool, awaited: bool, can_start_anyway: bool,
    ) -> dict[str, Any]:
        """Как участник виден остальным. Право и ожидание решает комната."""
        return {
            "id": self.id,
            "name": self.name,
            "host": is_host,
            "download": self.download_state,
            "downloadShare": self.download_share,
            "downloadBytes": self.download_bytes,
            "downloadTotal": self.download_total,
            "downloadSpeed": self.download_speed,
            "bufferIntent": self.buffer_intent,
            "canControl": can_control,
            "canStartAnyway": can_start_anyway,
            "awaited": awaited,
        }


@dataclass(slots=True)
class Playback:
    """Опорная точка воспроизведения: позиция и момент, когда она была верна.

    Хранится на сервере, чтобы подключившийся позже сразу попал в нужное
    место, а не ждал следующей команды хозяина.
    """

    position: float = 0.0
    paused: bool = True
    at_ms: int = 0
    at_mono_ms: int = 0
    start_at_mono_ms: int = 0
    _paired_wall_ms: int = 0
    # Барьер фрагментов. Каждая перемотка получает новый номер: запоздавшая
    # готовность прежней позиции уже не может запустить комнату.
    intent: int = 0
    # В отличие от intent, растёт при каждой смене pause/play/seek/барьера.
    revision: int = 0
    pending: bool = False
    auto_resume: bool = False
    _motion_close: Callable[[float], None] | None = field(default=None, repr=False, compare=False)
    _motion_open: Callable[[], None] | None = field(default=None, repr=False, compare=False)

    def payload(self) -> dict[str, Any]:
        payload = {
            "position": self.position,
            "paused": self.paused,
            "at_ms": self.at_ms,
            "intent": self.intent,
            "revision": self.revision,
            "pending": self.pending,
            "auto_resume": self.auto_resume,
        }
        if self.at_mono_ms:
            payload["at_mono_ms"] = self.at_mono_ms
        if self.start_at_mono_ms:
            payload["start_at_mono_ms"] = self.start_at_mono_ms
        return payload

    def set_time(self, now_ms: int) -> None:
        """Связать историческую wall-метку с устойчивой монотонной шкалой."""
        if self._motion_close is not None:
            self._motion_close(time.monotonic_ns() / 1_000_000)
        self.revision += 1
        self.at_ms = now_ms
        self.at_mono_ms = time.monotonic_ns() // 1_000_000
        self._paired_wall_ms = now_ms
        self.start_at_mono_ms = 0

    def schedule_start(self, now_ms: int, delay_ms: int) -> None:
        """Назначить одну будущую опорную точку готовым участникам."""
        self.paused = False
        self.set_time(now_ms)
        self.at_ms += delay_ms
        self._paired_wall_ms += delay_ms
        self.at_mono_ms += delay_ms
        self.start_at_mono_ms = self.at_mono_ms
        if self._motion_open is not None:
            self._motion_open()

    def freeze(self, now_ms: int) -> None:
        """Остановиться там, где комната смотрит сейчас.

        Выставить одну паузу мало: позиция в опорной точке осталась от
        момента запуска, и вся комната откатилась бы к ней назад — тем
        дальше, чем дольше смотрели.
        """
        if not self.paused and self.at_ms:
            elapsed_ms = (
                time.monotonic_ns() // 1_000_000 - self.at_mono_ms
                if self.at_mono_ms and self._paired_wall_ms == self.at_ms
                else now_ms - self.at_ms
            )
            gone = max(0, elapsed_ms) / 1000.0
            self.position = protocol.clean_position(self.position + gone)
        self.paused = True
        self.set_time(now_ms)


@dataclass(slots=True)
class Source:
    """Что смотрим: внешняя ссылка или URL временного личного видео."""

    kind: str = ""
    url: str = ""
    title: str = ""
    # Заполняется, когда играет личное видео: по нему сервер знает, какой
    # файл освобождать после перехода на следующий ролик.
    media_id: str = ""
    # Растёт при каждой смене ролика. Участники возвращают его в отчётах.
    revision: int = 0

    @property
    def empty(self) -> bool:
        return not self.url

    @property
    def analytics_key(self) -> str:
        """One source identity for current and retained motion evidence."""
        return self.kind + ":" + (self.media_id or self.url)

    def payload(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "url": self.url,
            "title": self.title,
            "revision": self.revision,
        }


@dataclass(slots=True)
class QueueItem:
    """Один ролик в очереди комнаты.

    Ссылку добавляют готовой, а личный файл сначала пережимает у себя его
    владелец — поэтому у элемента есть состояние, а не только адрес.
    """

    id: str
    kind: str
    owner_id: str
    title: str = ""
    url: str = ""
    media_id: str = ""
    size: int = 0
    state: str = protocol.ITEM_WAITING
    progress: float = -1.0
    # Идемпотентный ключ клиентской команды. Не является секретом, но в
    # снимках отдаётся только владельцу элемента.
    request_id: str = ""

    @property
    def ready(self) -> bool:
        return self.state == protocol.ITEM_READY and bool(self.url)

    def payload(self, owner_name: str = "", *, for_peer: str = "") -> dict[str, Any]:
        """Что видят участники.

        Адрес сюда намеренно не попадает: он нужен только в момент показа и
        приходит отдельным сообщением. Чужое личное видео не должно быть
        доступно всей комнате раньше своей очереди — и после неё тоже.
        """
        payload = {
            "id": self.id,
            "kind": self.kind,
            "owner": self.owner_id,
            "owner_name": owner_name,
            "title": self.title,
            "state": self.state,
            "progress": self.progress,
            "size": self.size,
        }
        if self.request_id and for_peer == self.owner_id:
            payload["request_id"] = self.request_id
        return payload


@dataclass(frozen=True, slots=True)
class MotionWindow:
    """Server intent that can admit only the confirmed interior of motion."""

    source_revision: int
    playback_revision: int
    source_key: str
    item: str
    start_ms: float
    end_ms: float | None = None


@dataclass(slots=True)
class Room:
    code: str
    host_id: str
    # Independent of the reusable public room code and never serialized in ROOM.
    analytics_id: str = field(default_factory=lambda: uuid.uuid4().hex, init=False)
    # Публичную комнату можно выбрать из списка сервера. Приватная в этот
    # список не попадает вовсе, а её случайный код становится паролем.
    private: bool = False
    # Адрес создателя остаётся у комнаты и после окончательного отключения
    # старого клиента. Иначе последовательность CREATE -> disconnect могла
    # оставить сотни пустых комнат до TTL, обходя процессный лимит на IP.
    creator_ip: str = ""
    # Один CREATE может быть отправлен повторно после обрыва между запросом
    # и ROOM. Ключ делает такой retry идемпотентным для того же хозяина.
    create_request_id: str = ""
    member_ids: list[str] = field(default_factory=list)
    source: Source = field(default_factory=Source)
    # Исходный QueueItem текущего личного ролика нужен HTTP-докачке после
    # автоматического извлечения из очереди. Потерянный финальный ответ
    # повторяется по item id и обязан вернуть уже принятый файл, а не 404.
    source_item: QueueItem | None = None
    playback: Playback = field(default_factory=Playback)
    queue: list[QueueItem] = field(default_factory=list)
    # Недавно принятые команды нужны дольше самого элемента очереди. Первый
    # готовый ролик теперь сразу становится источником, поэтому повтор
    # QUEUE_ADD после потерянного ответа уже не найдёт его в ``queue`` и без
    # этой карты создал бы дубль. Карта ограничена; элементы живой очереди
    # дополнительно ищутся ниже и не теряют идемпотентность при вытеснении.
    accepted_requests: dict[tuple[str, str], QueueItem] = field(default_factory=dict)
    created_at: float = field(default_factory=time.monotonic)
    emptied_at: float | None = None
    # Файлы, которые досмотрели и осталось удалить, когда все перейдут дальше.
    retiring: list[str] = field(default_factory=list)
    retiring_since: float = 0.0
    # Версия меняется ровно при логическом изменении очереди. Клиент игнорирует
    # более старые снимки, даже если медленная рассылка закончилась позже.
    queue_revision: int = 0
    # Участников, которых хозяин явно решил не ждать, помнит сервер. Иначе
    # переподключение хозяина возвращало локально пропущенного в ожидание.
    buffer_skipped: set[str] = field(default_factory=set)
    _motion_windows: deque[MotionWindow] = field(default_factory=deque, init=False, repr=False)
    _motion_missing: tuple[int, int] | None = field(default=None, init=False, repr=False)
    motion_admission_gaps: int = field(default=0, init=False)

    def __post_init__(self) -> None:
        self.playback._motion_close = self.close_motion_window
        self.playback._motion_open = self.open_motion_window

    def _trim_motion_windows(self, now_ms: float) -> None:
        cutoff = now_ms - MOTION_LATE_WINDOW_MS
        while self._motion_windows:
            end = self._motion_windows[0].end_ms
            if end is None or end >= cutoff:
                break
            self._motion_windows.popleft()

    def close_motion_window(self, now_ms: float | None = None) -> None:
        """Close before source/revision mutation; never wait for a writer."""
        moment = time.monotonic_ns() / 1_000_000 if now_ms is None else now_ms
        self._trim_motion_windows(moment)
        if self._motion_windows and self._motion_windows[-1].end_ms is None:
            window = self._motion_windows[-1]
            self._motion_windows[-1] = MotionWindow(
                window.source_revision, window.playback_revision, window.source_key,
                window.item, window.start_ms, moment,
            )

    def open_motion_window(self) -> None:
        """Retain one immutable source binding for a scheduled playing revision."""
        moment = time.monotonic_ns() / 1_000_000
        self._trim_motion_windows(moment)
        if self.source.empty or self.playback.paused or self.playback.pending:
            return
        revision = (self.source.revision, self.playback.revision)
        if (self._motion_windows and self._motion_windows[-1].end_ms is None
                and (self._motion_windows[-1].source_revision,
                     self._motion_windows[-1].playback_revision) == revision):
            return
        recovering = self._motion_missing == revision
        if len(self._motion_windows) >= MAX_MOTION_WINDOWS:
            # Keep earlier live evidence. The new revision is explicitly unknown.
            if not recovering:
                self._motion_missing = revision
                self.motion_admission_gaps += 1
            return
        self._motion_missing = None
        self._motion_windows.append(MotionWindow(
            *revision, self.source.analytics_key,
            self.source_item.id if self.source_item else "",
            moment if recovering else float(self.playback.at_mono_ms or moment),
        ))

    def motion_window(self, source_revision: int, playback_revision: int,
                      start_ms: float, end_ms: float, now_ms: float) -> MotionWindow:
        self._trim_motion_windows(now_ms)
        revision = (source_revision, playback_revision)
        if self._motion_missing == revision:
            if revision == (self.source.revision, self.playback.revision):
                # Capacity can recover during a long playing revision. Admit
                # only observations from now, never reconstruct the lost gap.
                self.open_motion_window()
            if self._motion_missing == revision:
                raise ValueError("motion_history_full")
        for window in reversed(self._motion_windows):
            if (window.source_revision, window.playback_revision) == revision:
                if start_ms < window.start_ms:
                    raise ValueError("interval_before_playback_revision")
                if end_ms <= (window.end_ms if window.end_ms is not None else now_ms):
                    return window
                break
        raise ValueError("stale_revision")

    def is_host(self, peer_id: str) -> bool:
        return peer_id == self.host_id

    def welcome(self, peer: Peer, now_ms: int) -> bool:
        """Принять новичка: ролика у него ещё нет, и комната ждёт его тоже.

        Возвращает ``True``, если ради него пришлось остановить просмотр.

        Состояние загрузки сбрасывается всегда. Вышедший готовым копию с
        собой не уносит: вернувшись, он проходит тот же путь, что и любой
        новый участник. Без сброса комната считала бы его готовым по
        прошлому докладу и начала бы смотреть, пока он качает.

        Просмотр останавливается: иначе присоединившийся в середине
        досматривал бы остаток, а начало не увидел вовсе.

        Хозяйское «не ждать» с вошедшего снимается — вернувшийся ждётся, как
        новый, иначе «Играть» запускало бы комнату, пока у него ни байта. С
        остальных оно не снимается: решение живёт до перемотки, и новичок не
        возвращает в ожидание вставшего, которого хозяин уже отпустил.
        """
        peer.reset_download()
        peer.revision = 0
        # Право управления выдаёт хозяин своей комнаты. Вошедший по тому же
        # соединению из чужой комнаты приносил бы его с собой.
        peer.can_control = False
        self.buffer_skipped.discard(peer.id)
        if self.source.empty or self.playback.paused:
            return False
        self.playback.freeze(now_ms)
        self.playback.intent += 1
        self.playback.pending = True
        self.playback.auto_resume = True
        return True

    def hold_for_return(self, peer: Peer, now_ms: int) -> bool:
        """Подождать участника, у которого пропало окно без выхода из комнаты.

        Возвращает ``True``, если ради него пришлось остановить просмотр.

        Обрыв связи, сон, падение приложения, смена режима Steam Deck —
        участник не уходил, его место держится, и он вернётся. Раньше
        комната шла дальше, и он возвращался перемоткой на десятки секунд.
        Теперь она встаёт, как ради пришедшего: пауза от сервера, мимо прав
        управления, и сама продолжает, когда он вернётся с готовым окном
        (``commit_buffer_if_ready``). Не вернулся за льготное время —
        уходит из комнаты, и она продолжает без него. Прежнее «не ждать»
        хозяина с него снимается: это новое ожидание.
        """
        self.buffer_skipped.discard(peer.id)
        if self.source.empty or self.playback.paused:
            return False
        self.playback.freeze(now_ms)
        self.playback.intent += 1
        self.playback.pending = True
        self.playback.auto_resume = True
        return True

    @property
    def full(self) -> bool:
        return len(self.member_ids) >= protocol.MAX_ROOM_MEMBERS

    def can_control(self, peer: Peer) -> bool:
        """Хозяин может всегда, остальные — по его галочке.

        Одна формула на показ (кадры с canControl) и на проверку команды
        CONTROL: пока они были записаны порознь, кнопки у человека
        оставались бы активными, а нажатие получало бы отказ.
        """
        return self.is_host(peer.id) or peer.can_control

    def start_permissions(self, peers: list[Peer], awaited: set[str]) -> set[str]:
        """Узкое право продолжить текущий ролик; роль хозяина не меняется.

        Недоступность хозяина не даёт гостям перемотку и смену источника.
        Продолжить может только присутствующий с актуальным окном. Решение
        вычисляется на том же снимке, что awaited, без нового списка готовности.
        """
        if self.source.empty or not awaited or not any(self.is_host(peer.id) for peer in peers):
            return set()
        online = [peer for peer in peers
                  if peer.disconnected_at is None and not peer.handoff_away]
        if any(self.is_host(peer.id) for peer in online):
            return {self.host_id}
        return {
            peer.id for peer in online
            if peer.buffer_intent == self.playback.intent
            and peer.download_state in {protocol.DOWNLOAD_PLAYABLE, protocol.DOWNLOAD_READY}
        }

    def member(
        self, peer: Peer, awaited: set[str], *, starters: set[str] | frozenset[str] = frozenset(),
    ) -> dict[str, Any]:
        """Участник в ROOM и PEER_JOINED. ``awaited`` — ответ `awaited` комнаты."""
        return peer.public(
            is_host=self.is_host(peer.id),
            can_control=self.can_control(peer),
            can_start_anyway=peer.id in starters,
            awaited=peer.id in awaited,
        )

    def peer_state(
        self, peer: Peer, awaited: set[str], *, starters: set[str] | frozenset[str] = frozenset(),
    ) -> dict[str, Any]:
        """Строка участника в кадре PEERS_STATE — одна на обе рассылки.

        Рассылка после доклада и фоновая раз в две секунды собирали кадр
        каждая своим словарём: поле, добавленное в одну, из другой
        пропадало бы через две секунды — молча.
        """
        # Одна форма участника на ROOM и на PEERS_STATE: набор ключей задаёт
        # ``Peer.public``, живые поля добавляются сверху.
        return {
            **self.member(peer, awaited, starters=starters),
            "position": peer.position,
            "paused": peer.paused,
        }

    def restart_playback(self, now_ms: int) -> None:
        """Новый источник начинается с начала и на паузе: все нажмут «готов»."""
        self.playback.position = 0.0
        self.playback.paused = True
        self.playback.set_time(now_ms)
        self.playback.intent += 1
        self.playback.pending = True
        self.playback.auto_resume = False
        self.buffer_skipped.clear()

    def begin_seek(self, position: float, now_ms: int) -> None:
        """Заморозить комнату и открыть новый барьер у позиции перемотки."""
        resume = not self.playback.paused or self.playback.auto_resume
        self.playback.position = protocol.clean_position(position)
        self.playback.paused = True
        self.playback.set_time(now_ms)
        self.playback.intent += 1
        self.playback.pending = True
        self.playback.auto_resume = resume
        self.buffer_skipped.clear()

    def hold_start(self, position: float, now_ms: int) -> None:
        """«Играть», пока кто-то не готов: барьер у нынешней позиции.

        Пришедший, пока комната стояла на паузе, барьера не открывает —
        ждать тогда нечего. Запуск без его окна оставил бы его догонять уже
        идущий ролик, поэтому запуск проходит тот же барьер, что старт и
        перемотка, и уходит всем разом. Пропущенных хозяином не возвращаем:
        его «не ждать» живёт до следующей перемотки.
        """
        self.playback.position = protocol.clean_position(position)
        self.playback.paused = True
        self.playback.set_time(now_ms)
        self.playback.intent += 1
        self.playback.pending = True
        self.playback.auto_resume = True

    def renew_buffers(self, peers: list[Peer]) -> None:
        """Новый номер барьера: полная копия годна сразу, окно — докладывают заново.

        Одно правило на перемотку, удержанный запуск и пришедшего во время
        просмотра. Готовность частичной копии относилась к прежней позиции:
        в списке она становится «скачивает», а не остаётся «готов».
        """
        for peer in peers:
            if peer.download_state == protocol.DOWNLOAD_READY:
                peer.buffer_intent = self.playback.intent
            elif peer.download_state == protocol.DOWNLOAD_PLAYABLE:
                peer.download_state = protocol.DOWNLOAD_RUNNING

    def unready_for_buffer(self, peers: list[Peer]) -> list[Peer]:
        """Участники без окна у нынешнего номера барьера.

        Отключённый, чьё место держится, и переносящий сеанс в новый процесс
        окна не имеют: комната ждёт их возвращения (``hold_for_return``).
        """
        return [
            peer for peer in peers
            if peer.id not in self.buffer_skipped
            and (
                peer.handoff_away
                or peer.disconnected_at is not None
                or (
                    peer.download_state != protocol.DOWNLOAD_FAILED
                    and not (
                        peer.buffer_intent == self.playback.intent
                        and peer.download_state in {
                            protocol.DOWNLOAD_PLAYABLE, protocol.DOWNLOAD_READY,
                        }
                    )
                )
            )
        ]

    def waiting_for_buffer(self, peers: list[Peer]) -> list[Peer]:
        """Кого ждёт открытый барьер. Нет барьера — не ждут никого."""
        if not self.playback.pending:
            return []
        return self.unready_for_buffer(peers)

    def awaited(self, peers: list[Peer]) -> set[str]:
        """Кого ждёт комната: открытый барьер или запуск, который его откроет.

        Решает сервер, приложения только показывают. Пока приложение считало
        ожидание само, списки расходились с барьером: пропущенный хозяином
        оставался «ждём» у остальных и гасил им «Паузу», а после перемотки
        хозяин не видел, что комната снова ждёт, и не мог её сдвинуть.
        Идущая комната не ждёт никого: запуска, который пришлось бы
        держать, у неё нет.
        """
        if self.source.empty or not (self.playback.pending or self.playback.paused):
            return set()
        return {peer.id for peer in self.unready_for_buffer(peers)}

    def start_must_wait(self, peers: list[Peer]) -> bool:
        """Запуск без барьера оставил бы кого-то без окна. Ролика нет — ждать нечего."""
        return not self.source.empty and bool(self.unready_for_buffer(peers))

    def payload(self, peers: dict[str, Peer], *, for_peer: str = "") -> dict[str, Any]:
        """Полное состояние комнаты — отправляется при входе."""
        present = [peers[member_id] for member_id in self.member_ids if member_id in peers]
        awaited = self.awaited(present)
        starters = self.start_permissions(present, awaited)
        return {
            "code": self.code,
            "host": self.host_id,
            "private": self.private,
            "members": [self.member(peer, awaited, starters=starters) for peer in present],
            "source": self.source_payload(),
            "playback": self.playback.payload(),
            "queue": self.queue_payload(peers, for_peer=for_peer),
            "queue_revision": self.queue_revision,
        }

    def source_payload(self) -> dict[str, Any]:
        """Текущий источник с владельцем — для личного предела очереди."""
        payload = self.source.payload()
        payload["owner"] = self.source_item.owner_id if self.source_item is not None else ""
        payload["item_id"] = self.source_item.id if self.source_item is not None else ""
        return payload

    # ------------------------------------------------------------ очередь

    def queue_payload(
        self,
        peers: dict[str, Peer],
        *,
        for_peer: str = "",
    ) -> list[dict[str, Any]]:
        return [
            item.payload(
                peers[item.owner_id].name if item.owner_id in peers else "",
                for_peer=for_peer,
            )
            for item in self.queue
        ]

    def item(self, item_id: str) -> QueueItem | None:
        return next((entry for entry in self.queue if entry.id == item_id), None)

    def upload_item(self, item_id: str) -> QueueItem | None:
        """Свой файл в очереди либо уже выбранный текущим источником."""
        queued = self.item(item_id)
        if queued is not None:
            return queued
        if self.source_item is not None and self.source_item.id == item_id:
            return self.source_item
        return None

    def add_item(
        self,
        peer_id: str,
        kind: str,
        title: str,
        url: str = "",
        request_id: str = "",
    ) -> QueueItem:
        """Поставить ролик в очередь. Ссылка готова сразу, личный файл — нет."""
        if request_id:
            key = (peer_id, request_id)
            accepted = self.accepted_requests.get(key)
            if accepted is not None:
                return accepted
            previous = next(
                (
                    entry
                    for entry in self.queue
                    if entry.owner_id == peer_id and entry.request_id == request_id
                ),
                None,
            )
            if previous is not None:
                return previous
        if len(self.queue) >= protocol.MAX_QUEUE_ITEMS:
            raise RoomError(protocol.ERR_QUEUE_FULL)
        mine = sum(1 for entry in self.queue if entry.owner_id == peer_id)
        if self.source_item is not None and self.source_item.owner_id == peer_id:
            mine += 1
        if mine >= protocol.MAX_QUEUE_PER_PEER:
            raise RoomError(
                protocol.ERR_QUEUE_FULL,
                f"своих роликов в очереди не больше {protocol.MAX_QUEUE_PER_PEER}",
            )

        item = QueueItem(
            id=uuid.uuid4().hex[:12],
            kind=kind,
            owner_id=peer_id,
            title=title,
            url=url,
            state=protocol.ITEM_READY if kind == protocol.ITEM_LINK else protocol.ITEM_WAITING,
            request_id=request_id,
        )
        self.queue.append(item)
        if request_id:
            # 180 записей — два полных снимка очереди. Этого достаточно для
            # сетевых повторов, а память комнаты остаётся O(MAX_QUEUE_ITEMS).
            limit = protocol.MAX_QUEUE_ITEMS * 2
            if len(self.accepted_requests) >= limit:
                self.accepted_requests.pop(next(iter(self.accepted_requests)))
            self.accepted_requests[(peer_id, request_id)] = item
        self.queue_revision += 1
        return item

    def remove_item(self, item_id: str, peer_id: str) -> QueueItem:
        """Убрать свой ролик. Чужой может убрать только хозяин комнаты."""
        item = self.item(item_id)
        if item is None:
            current = self.source_item
            if current is not None and current.id == item_id and (
                current.owner_id != peer_id and not self.is_host(peer_id)
            ):
                raise RoomError(protocol.ERR_NOT_OWNER)
            raise RoomError(protocol.ERR_NO_ITEM)
        if item.owner_id != peer_id and not self.is_host(peer_id):
            raise RoomError(protocol.ERR_NOT_OWNER)
        self.queue.remove(item)
        self.queue_revision += 1
        return item

    def move_item(self, item_id: str, position: int) -> None:
        item = self.item(item_id)
        if item is None:
            raise RoomError(protocol.ERR_NO_ITEM)
        self.queue.remove(item)
        self.queue.insert(max(0, min(position, len(self.queue))), item)
        self.queue_revision += 1

    def next_ready(self) -> QueueItem | None:
        """Первый ролик, который уже можно включить."""
        return next((entry for entry in self.queue if entry.ready), None)

    # ------------------------------------------------------- место под ролик

    def yields_place_to(self, item: QueueItem) -> QueueItem | None:
        """Чей файл уступит место этому ролику. ``None`` — уступать некому.

        Комната держит два файла, и без этого правила место доставалось
        тому, кто успел первым. Ролик, стоящий в очереди первым, ждал бы
        за спиной у последнего — а тот и не думает освобождаться, пока до
        него не дойдёт очередь. Хозяин при этом не может ни включить
        первый (файла нет), ни дождаться его.

        Уступает самый дальний загруженный ролик и только тот, что стоит
        **позади** просителя: место идёт вперёд, к показу, и никогда
        назад. Правило одностороннее, поэтому уступивший не отберёт место
        обратно — иначе двое участников гоняли бы по кругу гигабайты.

        Играющий ролик уступить не может: ``start_source`` выводит его из
        очереди, а здесь ищут только по ней.
        """
        if item not in self.queue:
            return None
        mine = self.queue.index(item)
        return next(
            (entry for entry in reversed(self.queue[mine + 1:]) if entry.media_id),
            None,
        )

    def waits_its_turn(self, item: QueueItem) -> bool:
        """Впереди стоит ролик, которому место нужнее.

        Место в комнате одно, а желающих несколько: у одного папка, у
        другого ролик. Пока оно доставалось успевшему первым, ролик из
        конца очереди уезжал на сервер поперёд ближайшего к показу — а
        потом уступал ему место (:meth:`yields_place_to`) и загружался
        заново, когда очередь дойдёт. Гигабайт туда, гигабайт обратно, и
        всё это по чужому каналу.

        Готовить ролик у себя это не мешает: ждёт только отправка.

        Место держит не всякий, кто стоит впереди. Ссылке файл на сервере
        не нужен вовсе, и пустой ``media_id`` у неё — норма, а не
        ожидание. Ролик, подготовка которого сорвалась, не займёт место
        уже никогда. Считать их значило бы держать очередь вечно: живая
        проверка комнаты так и встала — личный ролик ждал за спиной у
        десятка ссылок и не уехал ни разу.
        """
        if item not in self.queue:
            return False
        ahead = self.queue[: self.queue.index(item)]
        return any(
            entry.kind == protocol.ITEM_PERSONAL
            and not entry.media_id
            and entry.state != protocol.ITEM_FAILED
            for entry in ahead
        )

    def take_place_from(self, item: QueueItem) -> str:
        """Забрать у ролика загруженный файл. Возвращает, что удалять.

        Ролик не пропадает и не ломается: он снова ждёт, а его владелец
        загрузит файл заново, когда очередь дойдёт до него. Ждёт он своего
        черёда, а не места: место забрал ролик впереди, и он сейчас грузится.
        """
        media_id = item.media_id
        item.media_id = ""
        item.url = ""
        item.size = 0
        item.progress = 0.0
        item.state = protocol.ITEM_WAITS_TURN
        self.queue_revision += 1
        return media_id

    def drop_items_of(self, peer_id: str) -> list[QueueItem]:
        """Убрать из очереди всё, что добавил ушедший участник."""
        leaving = [entry for entry in self.queue if entry.owner_id == peer_id]
        self.queue = [entry for entry in self.queue if entry.owner_id != peer_id]
        self.accepted_requests = {
            key: item
            for key, item in self.accepted_requests.items()
            if key[0] != peer_id
        }
        if leaving:
            self.queue_revision += 1
        return leaving

    # ------------------------------------------------------------ смена ролика

    def start_source(self, item: QueueItem) -> None:
        """Включить ролик из очереди и вывести его оттуда."""
        if item in self.queue:
            self.queue.remove(item)
            self.queue_revision += 1
        self.set_source(item.kind, item.url, item.title, item.media_id)
        self.source_item = item

    def set_source(self, kind: str, url: str, title: str, media_id: str = "") -> None:
        """Сменить источник, отправив прежний файл на удаление."""
        self.close_motion_window()
        if self.source.media_id and self.source.media_id != media_id:
            self.retiring.append(self.source.media_id)
            self.retiring_since = time.monotonic()

        self.source.kind = protocol.SOURCE_URL if kind == protocol.ITEM_LINK else kind
        self.source.url = url
        self.source.title = title
        self.source.media_id = media_id
        self.source.revision += 1
        self.source_item = None

    def clear_source(self) -> None:
        """Убрать то, что комната смотрит: экран пустеет у всех.

        Файл прежнего ролика уходит на удаление тем же путём, что и при
        смене: место на сервере освобождается, а не ждёт конца комнаты.
        """
        self.set_source(protocol.SOURCE_URL, "", "")

    def handover_done(self, peers: list[Peer], *, now: float | None = None) -> list[str]:
        """Файлы, которые уже можно удалить: все перешли либо истёк срок.

        Ждём отставших, но не бесконечно — иначе один зависший участник
        занимал бы место до самого закрытия комнаты.
        """
        if not self.retiring:
            return []

        moment = time.monotonic() if now is None else now
        everyone = all(peer.revision >= self.source.revision for peer in peers)
        if not everyone and moment - self.retiring_since < HANDOVER_TIMEOUT:
            return []

        released = self.retiring
        self.retiring = []
        return released

    def retire_again(self, media_id: str) -> None:
        """Вернуть файл в очередь на удаление: с диска он не ушёл.

        Без этого списанный из учёта, но оставшийся на диске файл не
        подберёт никто: уборка обходит комнаты, в которых есть участники.
        """
        if media_id and media_id not in self.retiring:
            self.retiring.append(media_id)
            self.retiring_since = time.monotonic()

    def forget_retired(self, media_id: str) -> None:
        """Снять обязанность удаления только после завершённой работы диска."""
        if media_id in self.retiring:
            self.retiring.remove(media_id)


class RoomRegistry:
    """Все живые комнаты процесса."""

    def __init__(self) -> None:
        self._rooms: dict[str, Room] = {}
        self._peers: dict[str, Peer] = {}
        self._resume_tokens: dict[str, str] = {}

    # ------------------------------------------------------------ участники

    def add_peer(self, peer: Peer) -> None:
        self._peers[peer.id] = peer
        peer.disconnected_at = None
        self._resume_tokens[peer.resume_token] = peer.id

    def peer(self, peer_id: str) -> Peer | None:
        return self._peers.get(peer_id)

    def peers_of(self, room: Room) -> list[Peer]:
        return [self._peers[member] for member in room.member_ids if member in self._peers]

    def rooms(self) -> list[Room]:
        """Снимок списка комнат — по нему безопасно идти во время рассылки."""
        return list(self._rooms.values())

    @property
    def peer_count(self) -> int:
        return len(self._peers)

    @property
    def room_count(self) -> int:
        return len(self._rooms)

    # ------------------------------------------------------------ комнаты

    def create(
        self, peer: Peer, *, request_id: str = "", private: bool = False
    ) -> Room:
        """Создать комнату и сделать участника её хозяином."""
        self.drop_expired()
        previous = self.room_of(peer)
        if (
            request_id
            and previous is not None
            and previous.host_id == peer.id
            and previous.create_request_id == request_id
        ):
            return previous
        # Повторное «создать» заменяет собственную пустеющую комнату, а не
        # плодит до TTL сотни комнат одним участником. Если в прежней комнате
        # остались люди, она продолжает жить и учитывается в общем пределе.
        replaces_own_room = previous is not None and previous.member_ids == [peer.id]
        if len(self._rooms) >= MAX_ROOMS and not replaces_own_room:
            raise RoomError(protocol.ERR_RATE_LIMIT, "достигнут предел числа комнат")

        # Всё, что способно штатно завершиться ошибкой, делаем до выхода из
        # прежней комнаты. Даже при исчерпании пространства кодов CREATE не
        # должен оставить участника без комнаты и её файлы без владельца.
        code = self._unique_code()
        room = Room(
            code=code,
            host_id=peer.id,
            private=bool(private),
            creator_ip=peer.remote_ip,
            create_request_id=request_id,
            member_ids=[peer.id],
        )
        room.playback.set_time(int(time.time() * 1000))

        self.leave(peer)
        if previous is not None and not previous.member_ids:
            self._rooms.pop(previous.code, None)

        self._rooms[code] = room
        peer.room_code = code
        peer.membership_epoch += 1
        peer.analytics_joined_ms = time.monotonic_ns() / 1_000_000
        self._peers.setdefault(peer.id, peer)

        log.info("Комната %s создана участником %s", code, peer.id)
        return room

    def join(self, code: str, peer: Peer) -> Room:
        """Войти в комнату по коду."""
        normalized = protocol.normalize_room_code(code)
        if not normalized:
            raise RoomError(protocol.ERR_NO_ROOM, "код неверного формата")

        room = self._rooms.get(normalized)
        if room is None:
            raise RoomError(protocol.ERR_NO_ROOM)

        if peer.id in room.member_ids:
            return room

        if room.full:
            raise RoomError(protocol.ERR_ROOM_FULL)

        self.leave(peer)

        # Пустая комната некоторое время сохраняет код для переподключения.
        # Если первым вернулся не прежний хозяин, именно вошедший участник
        # должен получить права — старого peer уже нет среди участников.
        if not room.member_ids:
            room.host_id = peer.id
        room.member_ids.append(peer.id)
        room.emptied_at = None
        peer.room_code = normalized
        peer.membership_epoch += 1
        peer.analytics_joined_ms = time.monotonic_ns() / 1_000_000
        self._peers.setdefault(peer.id, peer)

        log.info("Участник %s вошёл в комнату %s", peer.id, normalized)
        return room

    def leave(self, peer: Peer) -> Room | None:
        """Выйти из текущей комнаты. Возвращает покинутую комнату."""
        self.cancel_handoff(peer)
        if not peer.room_code:
            return None

        room = self._rooms.get(peer.room_code)
        peer.room_code = ""
        peer.membership_epoch += 1
        if room is None:
            return None

        if peer.id in room.member_ids:
            room.member_ids.remove(peer.id)

        if not room.member_ids:
            # Комнату не удаляем сразу: обрыв связи не должен стоить кода.
            room.emptied_at = time.monotonic()
        elif room.is_host(peer.id):
            # Права переходят тому, кто пришёл раньше остальных.
            room.host_id = room.member_ids[0]
            log.info("Комната %s: хозяин сменился на %s", room.code, room.host_id)

        return room

    def disconnect(self, peer_id: str) -> Room | None:
        """Окончательно убрать участника (явный выход или истёкшая льгота)."""
        peer = self._peers.pop(peer_id, None)
        if peer is None:
            return None
        self._resume_tokens.pop(peer.resume_token, None)
        return self.leave(peer)

    def detach(self, peer_id: str, *, now: float | None = None) -> Room | None:
        """Отметить сетевой обрыв, пока не удаляя участника и его очередь."""
        peer = self._peers.get(peer_id)
        if peer is None:
            return None
        room = self.room_of(peer)
        if room is None:
            self.disconnect(peer_id)
            return None
        # Повторная обработка закрытия одного транспорта не продлевает льготу.
        if peer.disconnected_at is None:
            peer.disconnected_at = time.monotonic() if now is None else now
        return room

    def prepare_handoff(self, peer: Peer, *, now: float | None = None) -> bool:
        """Зафиксировать явную передачу живого участника следующему процессу."""
        if peer.disconnected_at is not None or self.room_of(peer) is None:
            return False
        moment = time.monotonic() if now is None else now
        self.cancel_handoff(peer)
        peer.handoff_token = peer.resume_token
        peer.handoff_deadline = moment + HANDOFF_MAX_SECONDS
        peer.handoff_away = True
        return True

    def cancel_handoff(self, peer: Peer) -> None:
        if peer.handoff_token and peer.handoff_token != peer.resume_token:
            self._resume_tokens.pop(peer.handoff_token, None)
        peer.handoff_token = ""
        peer.handoff_deadline = None
        peer.handoff_away = False

    def complete_handoff(self, peer: Peer) -> None:
        """Сменить резерв на новый токен после записи билета на диск."""
        if peer.handoff_deadline is None:
            return
        if time.monotonic() >= peer.handoff_deadline:
            self.cancel_handoff(peer)
            return
        if peer.handoff_token and peer.handoff_token != peer.resume_token:
            self._resume_tokens.pop(peer.handoff_token, None)
        peer.handoff_token = peer.resume_token

    def can_handoff(self, token: str, *, now: float | None = None) -> bool:
        """Холодный процесс предъявил именно действующий резервный билет."""
        peer_id = self._resume_tokens.get(token)
        peer = self._peers.get(peer_id or "")
        moment = time.monotonic() if now is None else now
        return bool(
            peer is not None
            and token in {peer.handoff_token, peer.resume_token}
            and peer.handoff_deadline is not None
            and moment < peer.handoff_deadline
        )

    def can_resume(
        self,
        token: str,
        *,
        handoff: bool = False,
        now: float | None = None,
        grace_seconds: float = DISCONNECT_GRACE_SECONDS,
    ) -> bool:
        """Действителен ли пропуск для замены уже учтённого peer.

        WebSocket проверяет это до общего и per-IP лимитов: reconnect не
        создаёт нового логического пользователя и потому должен пройти даже
        при заполненном сервере. Пустой, неизвестный и истёкший секрет такой
        льготы не дают.
        """
        peer_id = self._resume_tokens.get(token)
        peer = self._peers.get(peer_id or "")
        if peer is None:
            return False
        moment = time.monotonic() if now is None else now
        if handoff and not self.can_handoff(token, now=moment):
            return False
        if token == peer.handoff_token and token != peer.resume_token and not handoff:
            return False
        if token == peer.handoff_token and token != peer.resume_token and (
            peer.handoff_deadline is None or moment >= peer.handoff_deadline
        ):
            return False
        if peer.disconnected_at is None:
            return True
        if peer.handoff_deadline is not None and moment < peer.handoff_deadline:
            return True
        return moment - peer.disconnected_at < max(0.0, grace_seconds)

    def resume(
        self,
        token: str,
        replacement_id: str,
        *,
        handoff: bool = False,
        now: float | None = None,
        grace_seconds: float = DISCONNECT_GRACE_SECONDS,
    ) -> Peer | None:
        """Подменить временного peer прежним по криптографическому пропуску.

        Пропуск годится и для передачи ещё живого логического сеанса новому
        транспорту. Это не вход по имени или IP, а предъявление длинного
        одноразового секрета: при смене Ethernet на Wi-Fi новый WebSocket
        часто успевает прийти раньше, чем TCP старого интерфейса признан
        оборванным. После успеха пропуск сразу ротируется, поэтому повторить
        перехват тем же кадром HELLO нельзя. Временный peer нового WebSocket
        удаляется из реестра без побочных комнат.
        """
        peer_id = self._resume_tokens.get(token)
        peer = self._peers.get(peer_id or "")
        if peer is None or not self.can_resume(
            token, handoff=handoff, now=now, grace_seconds=grace_seconds
        ):
            return None

        replacement = self._peers.get(replacement_id)
        if replacement is not None and replacement.room_code:
            return None
        if replacement is not None:
            self._peers.pop(replacement.id, None)
            self._resume_tokens.pop(replacement.resume_token, None)

        # Обычный пропуск одноразовый. Только билет явного handoff остаётся
        # резервом до подтверждения ROOM или истечения предела.
        if handoff and token != peer.handoff_token:
            # Файл нового процесса уже мог содержать очередной токен, а
            # HANDOFF_COMPLETE не успел дойти перед его аварийным выходом.
            # Резервом теперь становится предъявленный, записанный токен.
            if peer.handoff_token:
                self._resume_tokens.pop(peer.handoff_token, None)
            peer.handoff_token = token
        if peer.resume_token != peer.handoff_token:
            self._resume_tokens.pop(peer.resume_token, None)
        peer.resume_token = secrets.token_urlsafe(32)
        self._resume_tokens[peer.resume_token] = peer.id
        if handoff:
            # Следующий процесс не унаследовал окно, файл и измерения прежнего.
            # Сохранить его старое READY значило бы запустить барьер без кадра.
            # Дальше комнату держит его собственный доклад о готовности.
            peer.reset_download()
            peer.revision = 0
            peer.position = 0.0
            peer.paused = True
            peer.reported_at_ms = 0
            peer.rtt_ms = 0.0
            peer.jitter_ms = 0.0
            peer.command_latency_ms = 0.0
            peer.start_lateness_ms = 0.0
        peer.disconnected_at = None
        peer.handoff_away = False
        return peer

    def drop_disconnected(
        self,
        *,
        now: float | None = None,
        grace_seconds: float = DISCONNECT_GRACE_SECONDS,
    ) -> list[tuple[Peer, Room]]:
        """Окончательно вывести тех, кто не вернулся за льготное время."""
        moment = time.monotonic() if now is None else now
        expired = [
            peer
            for peer in self._peers.values()
            if peer.disconnected_at is not None
            and not (
                peer.handoff_deadline is not None
                and moment < peer.handoff_deadline
            )
            and moment - peer.disconnected_at >= max(0.0, grace_seconds)
        ]
        departures: list[tuple[Peer, Room]] = []
        for peer in expired:
            room = self.disconnect(peer.id)
            if room is not None:
                departures.append((peer, room))
        return departures

    def room_of(self, peer: Peer) -> Room | None:
        if not peer.room_code:
            return None
        return self._rooms.get(peer.room_code)

    def owns_room(self, room: Room) -> bool:
        """A deferred operation must not address a replacement room by code."""
        return self._rooms.get(room.code) is room

    def require_room(self, peer: Peer) -> Room:
        room = self.room_of(peer)
        if room is None:
            raise RoomError(protocol.ERR_NOT_IN_ROOM)
        return room

    def require_host(self, peer: Peer) -> Room:
        room = self.require_room(peer)
        if not room.is_host(peer.id):
            raise RoomError(protocol.ERR_NOT_HOST)
        return room

    # ------------------------------------------------------------ обслуживание

    def drop_expired(self) -> list[str]:
        """Убрать комнаты, из которых все вышли достаточно давно."""
        now = time.monotonic()
        expired = [
            code
            for code, room in self._rooms.items()
            if room.emptied_at is not None and now - room.emptied_at > EMPTY_ROOM_TTL
        ]
        for code in expired:
            del self._rooms[code]
        if expired:
            log.info("Убрано пустых комнат: %s", len(expired))
        return expired

    def _unique_code(self) -> str:
        for _ in range(50):
            code = protocol.new_room_code()
            if code not in self._rooms:
                return code
        raise RoomError(protocol.ERR_RATE_LIMIT, "не удалось подобрать свободный код")
