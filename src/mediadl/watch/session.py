"""Сеанс совместного просмотра: комната плюс плеер.

Здесь сходятся три части: :mod:`room_client` приносит команды хозяина,
:mod:`sync` считает, что делать с расхождением, а плеер выполняет. Сам сеанс
решений не принимает — он только переносит их между частями, поэтому его
можно проверить с поддельным плеером и поддельной комнатой.

Плеер описан протоколом :class:`PlayerPort`, а не конкретным классом: тесты
подставляют заглушку, а в приложении работает mpv.
"""

from __future__ import annotations

import logging
import time
from collections import deque
from dataclasses import dataclass
from typing import Any, Protocol, runtime_checkable

from PySide6.QtCore import QObject, Qt, QTimer, Signal

from mediadl.utils.logging import safe_url_for_log
from mediadl.watch import protocol
from mediadl.watch.sync import (
    SEEK_THRESHOLD,
    AdaptiveSpeed,
    BufferSample,
    SyncDecision,
    catch_up_speed,
    decide,
    expected_position,
)

log = logging.getLogger(__name__)

# Как часто сверяться с комнатой. Чаще нет смысла: расхождение накапливается
# медленно, а лишние правки плеера заметнее самого расхождения.
SYNC_INTERVAL_MS = 500

# TCP/WebSocket обычно даёт ответ либо разрыв. При серверном отказе без
# PLAYBACK не держим локальное действие вечно: это граница отказа, после
# которой снова принимаем последний подтверждённый сервером anchor.
LOCAL_CONTROL_ACK_TIMEOUT = 30.0

# Пока часы не сверены, синхронизировать нечего: без смещения любое сравнение
# позиций даёт мусор.
MIN_CLOCK_SAMPLES = 2

# Пауза между исправляющими перемотками.
#
# Перемотка в сетевом потоке стоит нескольких секунд перебуферизации: поток
# перезапрашивается с нового места. Без этой паузы получалась бы петля —
# перемотались, забуферизовались, отстали, перемотались снова. Подгонка
# скоростью в это время продолжает работать, она буферу не мешает.
SEEK_COOLDOWN = 6.0

# Сколько ждать движения плеера, прежде чем признать, что догонять нечем.
# Перемотка занимает секунды, буферизация — десяток; двадцать секунд полной
# неподвижности означают, что дело не в сети.
STALL_PATIENCE = 20.0

# После нескольких перемоток, которые не приблизили плеер к цели, новые
# только выбрасывают уже скачанный буфер. Оставляем мягкую подгонку
# скоростью и ждём следующего явного действия пользователя/нового ролика.
MAX_CORRECTION_SEEK_MISSES = 3

# Ниже этого позиция считается не изменившейся: плеер докладывает её с
# небольшой дрожью даже на паузе.
POSITION_EPSILON = 0.2


@runtime_checkable
class PlayerPort(Protocol):
    """Минимум, который сеанс требует от проигрывателя.

    Готовность зовётся ``ready_to_play``, а не ``ready``: у процесса
    проигрывателя ``ready`` — Qt-сигнал «пропуск принят, окно есть», и
    сеанс, взявший его за булев признак, считал бы файл открытым до
    открытия. Прослойки между сеансом и процессом нет: сеанс говорит с
    ним напрямую, поэтому имена обязаны совпадать здесь и там.
    """

    @property
    def position(self) -> float: ...

    @property
    def paused(self) -> bool: ...

    @property
    def ready_to_play(self) -> bool: ...

    @property
    def buffering(self) -> bool: ...

    @property
    def seeking(self) -> bool: ...

    @property
    def seekable(self) -> bool: ...

    def unload(self) -> None: ...

    def set_paused(self, paused: bool) -> None: ...

    def seek(self, position: float, *, exact: bool = False) -> bool | None: ...

    def set_speed(self, speed: float) -> None: ...


@dataclass(slots=True)
class PlaybackAnchor:
    """Последнее, что известно о воспроизведении в комнате."""

    position: float = 0.0
    paused: bool = True
    at_ms: int = 0
    at_mono_ms: int = 0
    start_at_mono_ms: int = 0
    known: bool = False
    intent: int = 0
    pending: bool = False
    auto_resume: bool = False

    def update(self, payload: dict[str, Any]) -> None:
        self.position = protocol.clean_position(payload.get("position"))
        self.paused = bool(payload.get("paused", True))
        self.at_ms = protocol.clean_timestamp(payload.get("at_ms"))
        self.at_mono_ms = protocol.clean_timestamp(payload.get("at_mono_ms"))
        self.start_at_mono_ms = protocol.clean_timestamp(payload.get("start_at_mono_ms"))
        self.intent = protocol.clean_revision(payload.get("intent"))
        self.pending = bool(payload.get("pending", False))
        self.auto_resume = bool(payload.get("auto_resume", False))
        self.known = self.at_mono_ms > 0 or self.at_ms > 0


class WatchSession(QObject):
    """Держит локальный плеер в согласии с комнатой."""

    # Расхождение изменилось — для отладочной строки в интерфейсе.
    driftChanged = Signal(float)
    # Сеанс что-то сделал с плеером: строка для журнала и подсказки.
    correctionApplied = Signal(str)
    # Плеер встал, а комната ушла вперёд: догонять прекращаем.
    stalled = Signal()
    # Появился или сменился источник.
    sourceChanged = Signal(str, str)
    # Нужно открыть новый ролик. Скачиванием и открытием занимается владелец
    # сеанса: комната ждёт, пока все скачают, и сеанс об этом не знает.
    openRequested = Signal(str, str)
    # Тот же ролик включили заново: копия на месте, а сервер забыл о ней.
    clipRestarted = Signal()
    # Сервер принял команду «играть». Это именно команда, а не периодическая
    # сверка состояния: владелец может вернуть спрятанное окно один раз и не
    # спорить с человеком, если тот уберёт его уже во время просмотра.
    playbackStarted = Signal()
    # Комната сообщила новое положение просмотра: идёт, стоит, ждёт окон.
    anchorChanged = Signal()
    # Окно загрузки нужно у этой секунды: по нему объявляется готовность
    # нынешнего барьера, и стоять оно обязано там, где комната.
    bufferRequested = Signal(float)

    def __init__(self, room: Any, player: PlayerPort, parent: QObject | None = None) -> None:
        super().__init__(parent)

        self._room = room
        self._player = player
        self._anchor = PlaybackAnchor()
        self._source_url = ""
        self._source_title = ""
        self._source_revision = 0
        # Номер ролика считается в своей комнате — помним, в какой.
        self._room_code = ""
        self._room_epoch = ""
        self._drift = 0.0
        # Ролик доигран до конца и новой команды из комнаты ещё не было.
        self._finished = False
        # Плеер стоит на месте, хотя комната играет: догонять бесполезно.
        self._stalled = False
        self._media_complete = False
        self._buffer_requested: tuple[int, int] | None = None
        self._command_latency = 0.0
        self._moved_at = 0.0
        self._last_position = -1.0
        # Позиция, которую хозяин запросил, но плеер ещё не подтвердил.
        self._last_seek_at = 0.0
        # Команды одному WebSocket сервер обрабатывает и возвращает по порядку.
        # Пока более новая локальная команда ждёт ответа, старое собственное
        # PLAYBACK нельзя применять к плееру или к опорной точке.
        self._local_controls: deque[tuple[str, int, float]] = deque()
        self._seek_serial = 0
        self._pending_correction: float | None = None
        self._correction_seek_misses = 0
        self._seek_candidate_sign = 0
        self._seek_candidate_count = 0
        self._speed_command = 1.0
        self._speed_regulator = AdaptiveSpeed()
        self._sleeping = False
        self._stopped = False
        self._local_play_requested = False
        self._started_anchor_mono_ms = 0
        self._start_dispatched_mono_ms = 0
        self._start_dispatched_for = 0
        self._reported_start_at = 0

        room.sourceReceived.connect(self._on_source)
        room.playbackReceived.connect(self._on_playback)
        room.roomEntered.connect(self._on_room_entered)
        if hasattr(room, "connectionChanged"):
            room.connectionChanged.connect(self._on_room_connection_changed)
        if hasattr(room, "clockChanged"):
            room.clockChanged.connect(self._run_scheduled_start)

        self._timer = QTimer(self)
        self._timer.setInterval(SYNC_INTERVAL_MS)
        self._timer.timeout.connect(self.tick)
        self._start_timer = QTimer(self)
        self._start_timer.setSingleShot(True)
        self._start_timer.setTimerType(Qt.TimerType.PreciseTimer)
        self._start_timer.timeout.connect(self._run_scheduled_start)

    # ------------------------------------------------------------ состояние

    @property
    def source_url(self) -> str:
        return self._source_url

    @property
    def source_title(self) -> str:
        return self._source_title

    @property
    def drift(self) -> float:
        """Насколько мы отстаём от комнаты: плюс — отстаём, минус — спешим."""
        return self._drift

    @property
    def anchor(self) -> PlaybackAnchor:
        return self._anchor

    @property
    def start_armed(self) -> bool:
        """Комната ждёт окон и запустится сама, как только они будут готовы."""
        return self._anchor.pending and self._anchor.auto_resume

    @property
    def room_running(self) -> bool:
        """Комната идёт или запустится сама — по её часам, без своего плеера."""
        return (self._anchor.known and not self._anchor.paused) or self.start_armed

    @property
    def room_position(self) -> float:
        """Где комната сейчас — там и окно загрузки нового ролика."""
        return self._target_position()

    def start(self) -> None:
        self._stopped = False
        self._timer.start()

    def stop(self) -> None:
        self._stopped = True
        self._timer.stop()
        self._start_timer.stop()
        self._reset_speed()

    def system_suspend(self) -> None:
        """Ждать свежего снимка комнаты после пробуждения."""
        self._sleeping = True
        self._reset_speed()
        self._timer.stop()
        self._start_timer.stop()

    # ------------------------------------------------------------ приём из комнаты

    def _on_room_connection_changed(self) -> None:
        if not self._room.in_room:
            self._local_controls.clear()

    def _on_room_entered(self, data: dict[str, Any]) -> None:
        # ROOM содержит свежий снимок после входа/восстановления; ответы
        # прежнего соединения уже не могут подтвердить локальные команды.
        self._local_controls.clear()
        if self._sleeping:
            self._sleeping = False
            self._timer.start()
        playback = data.get("playback") or {}
        if playback:
            self._anchor.update(playback)
            self._plan_start()
            self.anchorChanged.emit()

        code = protocol.normalize_room_code(str(data.get("code") or ""))
        epoch = getattr(self._room, "server_epoch", "")
        another_room = code != self._room_code or epoch != self._room_epoch
        self._room_code = code
        self._room_epoch = epoch

        incoming_source = data.get("source") or {}
        incoming_revision = protocol.clean_revision(incoming_source.get("revision"))
        incoming_url = protocol.clean_url(incoming_source.get("url"))
        if incoming_url and incoming_url == self._source_url:
            if another_room:
                # Тот же ролик в соседней комнате для неё включён заново: номер
                # у неё свой и мог совпасть. Совпавший номер выглядел «ничего
                # не изменилось», и готовая копия новой комнате не докладывалась.
                self._source_revision = 0
            # Обычное переподключение к той же комнате: прямые ссылки уже
            # разобраны локально, повторный yt-dlp и новый буфер не нужны.
            # Но пока нас не было, комната могла уйти на другую секунду — окно
            # готовим у неё, иначе готовность ушла бы от прежнего места. И не
            # только при открытом барьере: отключённого сервер не ждёт, и
            # барьер перемотки мог запуститься, пока нас не было.
            if self._anchor.known:
                self.bufferRequested.emit(self._target_position())
            return

        # Переход в другую/пустую комнату немедленно прекращает старое
        # видео и обесценивает фоновый результат старого resolve.
        self._source_url = ""
        self._source_title = ""
        self._source_revision = 0
        self._player.unload()
        # Пустой источник — только когда ролика у комнаты нет: владелец
        # читает его как «хозяин убрал ролик». Другой ролик придёт следующим
        # же кадром SOURCE — клиент отдаёт его сразу после ROOM, — и пустой
        # перед ним давал «Ролик убрали» и тут же «Комната включила ролик».
        if not incoming_url:
            self._source_revision = incoming_revision
            self.sourceChanged.emit("", "")

    def _on_source(self, data: dict[str, Any]) -> None:
        revision = protocol.clean_revision(data.get("revision"))
        if revision < self._source_revision:
            log.debug("Запоздалый источник ревизии %s отброшен", revision)
            return
        url = protocol.clean_url(data.get("url"))
        if not url:
            # Пустой источник — это «хозяин убрал ролик», а не мусор:
            # адрес в сообщении отсутствует целиком.
            if data.get("url") in (None, ""):
                self._local_controls.clear()
                self._source_url = ""
                self._source_title = ""
                self._source_revision = revision
                self._finished = False
                self._media_complete = False
                self._buffer_requested = None
                self._local_play_requested = False
                self._pending_correction = None
                self._start_timer.stop()
                self._reset_speed()
                empty_playback = dict(data.get("playback") or {})
                empty_playback.update(
                    position=0.0, paused=True, pending=False,
                    auto_resume=False, start_at_mono_ms=0,
                )
                self._anchor.update(empty_playback)
                self._player.unload()
                self._room.set_loaded_revision(revision)
                self.anchorChanged.emit()
                log.info("Комната убрала ролик")
                self.sourceChanged.emit("", "")
                return
            log.warning("Комната прислала недопустимый источник")
            return

        same_source = url == self._source_url
        if not same_source or revision != self._source_revision:
            self._media_complete = False
            self._buffer_requested = None
            self._reset_speed()
        if not same_source:
            self._local_controls.clear()
        self._finished = False
        self._resume_after_stall()
        self._source_url = url
        self._source_title = protocol.clean_text(data.get("title"), protocol.MAX_TITLE_LENGTH)
        self._anchor.update(data.get("playback") or {})
        self._plan_start()
        self.anchorChanged.emit()

        log.info("Источник комнаты: %s", self._source_title or safe_url_for_log(url))

        # Отмечаемся, что перешли на этот ролик, — до начала своей загрузки:
        # доклады о ней уходят с этой ревизией, и сервер отбрасывает
        # запоздавшие доклады о прежнем ролике. Прежний файл сервера нам
        # больше не нужен: своя загрузка при смене ролика его бросает.
        restarted = same_source and bool(revision) and revision != self._source_revision
        if restarted:
            self._local_controls.clear()
        if revision:
            self._source_revision = revision
            self._room.set_loaded_revision(revision)

        if not same_source:
            # Прежний ролик прекращается сразу, ещё до загрузки нового.
            #
            # Комната ушла вперёд — значит, смотреть старое больше некому.
            # Без этого у того, кто не смог скачать новый ролик, спокойно
            # доигрывал прежний: человек смотрел своё, комната своё, и
            # понять это было неоткуда. Так и вышло на первом же вечере.
            self._player.unload()

            # Открывает не сеанс, а владелец: ролик сначала скачивается
            # целиком, и только потом попадает в проигрыватель. Сеанс же
            # занимается синхронизацией и о загрузке ничего не знает.
            self.openRequested.emit(url, self._source_title)
        elif restarted:
            # Тот же ролик включили заново — начать сначала или он стоял в
            # очереди дважды. Сервер сбросил загрузку у всех, а копия на
            # месте: качать нечего, и без доклада комната ждала бы всех в
            # «ещё не качает». Доложить её заново — дело владельца.
            self.clipRestarted.emit()

        self.sourceChanged.emit(url, self._source_title)

    def _on_playback(self, data: dict[str, Any]) -> None:
        """Команда хозяина: применяем сразу, не дожидаясь очередной сверки."""
        action = str(data.get("action") or "")
        sender = str(data.get("by") or "")
        buffer_reply = (
            action == protocol.PAUSE and bool(data.get("pending"))
            and self._buffer_requested == (self._source_revision, self._anchor.intent)
            and protocol.clean_revision(data.get("intent")) != self._anchor.intent
        )
        # Системная пауза барьера не подтверждает ручной CONTROL PAUSE,
        # который человек мог отправить сразу после запроса запаса.
        own_command = bool(sender) and sender == self._room.peer_id and not buffer_reply
        own_seek_serial = 0
        if own_command and self._local_controls:
            if self._local_controls[0][0] != action:
                # Отказанная команда не имеет эха. Если пришёл ответ на
                # следующую, выбрасываем неполучившие ответ записи.
                while self._local_controls and self._local_controls[0][0] != action:
                    self._local_controls.popleft()
            if self._local_controls:
                _, own_seek_serial, _ = self._local_controls.popleft()
                if self._local_controls:
                    log.debug(
                        "Пропущено собственное устаревшее %s: ждём %s более новых команд",
                        action, len(self._local_controls),
                    )
                    return
        previous_start = self._anchor.start_at_mono_ms
        previous_barrier = self._anchor.intent
        self._anchor.update(data)
        if self._anchor.paused or previous_barrier != self._anchor.intent:
            self._reset_speed()
        if previous_start != self._anchor.start_at_mono_ms:
            self._started_anchor_mono_ms = 0
            self._start_dispatched_mono_ms = 0
            self._start_dispatched_for = 0
        self._plan_start()
        self.anchorChanged.emit()

        if self._anchor.paused:
            self._local_play_requested = False
        if action == protocol.PLAY and not self._anchor.paused:
            # PLAYBACK приходит только после серверной проверки права на
            # управление комнатой. Сообщаем владельцу и о своей, и о чужой
            # принятой команде; повторный показ своей команды безвреден.
            self.playbackStarted.emit()
        # Пауза в самом конце — это наш же доклад о том, что ролик кончился;
        # снимать защиту нельзя, иначе сверка тут же вернёт его к жизни.
        # А вот перемотка или «играть» означают, что комната решила смотреть
        # дальше, и следить за ней снова надо.
        if action == protocol.SEEK or not self._anchor.paused:
            self._finished = False
            self._resume_after_stall()

        if not self._anchor.known:
            return
        target = self._target_position()
        log.info(
            "Команда комнаты: действие=%s intent=%s позиция=%.3f "
            "пауза=%s ожидание=%s старт=%s",
            action, self._anchor.intent, target, self._anchor.paused,
            self._anchor.pending, self._anchor.start_at_mono_ms,
        )
        if action == protocol.SEEK or self._anchor.pending:
            # Окно двигается и до того, как плеер что-то открыл: первая
            # загрузка ещё идёт, а готовность нового барьера объявят по
            # окну, где бы оно ни стояло.
            self.bufferRequested.emit(target)
        if not self._player.ready_to_play:
            return

        # Локальная перемотка хозяина уже применена в host_seek(). Сервер
        # возвращает её и отправителю, но повторный seek выбросил бы только
        # что набранный сетевой буфер и снова подвесил большой ролик.
        # Собственная перемотка уже ушла в локальный mpv в ``host_seek``.
        # Его позиция обновляется асинхронно, поэтому проверка расстояния
        # здесь раньше посылала ту же команду второй раз и теряла буфер.
        own_seek_is_current = (
            action == protocol.SEEK and own_command
            and own_seek_serial > 0 and own_seek_serial == self._seek_serial
        )
        needs_seek = (
            not own_seek_is_current
            and (
                action == protocol.SEEK
                or buffer_reply
                or abs(target - self._effective_position()) >= SEEK_THRESHOLD
            )
        )

        if self._anchor.paused or self._anchor.pending:
            # На паузе mpv может сделать точную перемотку.
            self._set_paused(True)
            if needs_seek and self._is_seekable():
                self._seek(target, force=True)
        else:
            # Сначала встаём в нужное место и лишь затем начинаем играть.
            if needs_seek and self._is_seekable():
                self._seek(target, force=True)
            if self._start_waiting():
                self._set_paused(True)
            else:
                self._start_player()
        if self._anchor.paused or self._anchor.pending or self._start_waiting() or needs_seek:
            self._reset_speed()
        else:
            # Новая опорная точка во время воспроизведения не должна
            # обрывать слышимую коррекцию одним скачком.
            self._set_nudge_speed(0.0, active=False)
        self.correctionApplied.emit(f"команда «{action}» на {target:.1f} с")

    # ------------------------------------------------------------ сверка

    def tick(self) -> None:
        """Одна сверка: где комната, где мы, что с этим делать."""
        if self._sleeping or self._stopped:
            return
        self._room.update_local_state(self._effective_position(), self._player.paused)
        self._maybe_report_start_execution()

        if self._local_controls:
            if time.monotonic() - self._local_controls[0][2] >= LOCAL_CONTROL_ACK_TIMEOUT:
                log.warning(
                    "Нет подтверждения команды комнаты %s за %.0f с "
                    "(ожидается %s); возвращаюсь к состоянию сервера",
                    self._local_controls[0][0], LOCAL_CONTROL_ACK_TIMEOUT,
                    len(self._local_controls),
                )
                self._local_controls.clear()
            else:
                # Пока сервер не подтвердил свою последнюю команду, anchor
                # заведомо старее локального действия. Иначе очередной тик
                # снимет только что поставленную паузу или начнёт играть в
                # середине перемотки при RTT больше интервала сверки.
                self._reset_speed()
                return

        if self._finished:
            # Ролик кончился, а комната по своим часам считает, что он всё
            # ещё идёт: её «текущая позиция» уходит за длительность файла.
            # Без этого выхода сверка снимала бы паузу и возвращала плеер к
            # концу ролика снова и снова — с уже спрятанным окном.
            return

        # Участник мог открыть источник уже после команды play/pause. Одной
        # коррекции позиции недостаточно: mpv всегда загружает новый файл на
        # паузе и без этого опоздавший зритель так и оставался стоять.
        #
        # Пока идёт буферизация, паузу не трогаем. Её в этот момент держит
        # сам mpv, набирая запас; снимать её значило бы играть с пустым
        # буфером — картинка дёргается, запас не набирается никогда, а
        # позиция стоит на месте.
        if (
            self._anchor.known
            and self._player.ready_to_play
            and not self._player.buffering
            and not self._player.seeking
            and self._player.paused != (self._anchor.paused or self._start_waiting())
        ):
            if self._anchor.paused or self._start_waiting():
                self._set_paused(True)
            else:
                self._start_player()

        if self._start_waiting():
            self._reset_speed()
            return

        if not self._can_sync():
            if self._player.ready_to_play and self._player.buffering:
                self._request_buffer()
            return

        self._judge_last_correction()

        if self._give_up_if_stuck():
            return

        target = self._target_position()

        if self._anchor.paused:
            # На паузе догонять нечем — только встать на нужное место.
            self._drift = target - self._player.position
            self.driftChanged.emit(self._drift)
            if abs(self._drift) >= SEEK_THRESHOLD:
                if not self._is_seekable():
                    self._report_stalled()
                else:
                    self._seek(target)
            return

        age_ms = getattr(self._player, "position_age_ms", 0.0)
        if age_ms > 1_000:
            # Старый кадр IPC нельзя считать текущей позицией: сеть или
            # процесс проигрывателя могли задержаться, а рывок был бы ложным.
            self._set_nudge_speed(0.0, active=False)
            return
        uncertainty = 0.0
        if self._anchor.at_mono_ms and hasattr(self._room.clock, "uncertainty_ms"):
            uncertainty = self._room.clock.uncertainty_ms(
                time.monotonic_ns() // 1_000_000
            ) / 1_000.0
        enter = max(0.20, min(0.45, 1.5 * uncertainty))
        exit_at = max(0.10, min(0.30, uncertainty))
        decision = decide(
            self._effective_position(), target,
            hold_threshold=exit_at if self._speed_command != 1.0 else enter,
        )
        self._drift = decision.drift
        self.driftChanged.emit(self._drift)
        if decision.action == "seek" and abs(decision.drift) < 3.0 and uncertainty > 0.1:
            sign = 1 if decision.drift > 0 else -1
            if sign == self._seek_candidate_sign:
                self._seek_candidate_count += 1
            else:
                self._seek_candidate_sign = sign
                self._seek_candidate_count = 1
            if self._seek_candidate_count < 2:
                decision = SyncDecision(
                    action="nudge",
                    speed=catch_up_speed(decision.drift),
                    drift=decision.drift,
                )
        else:
            self._seek_candidate_count = 0
            self._seek_candidate_sign = 0
        self._apply(decision, uncertainty=uncertainty)

    def _apply(self, decision: SyncDecision, *, uncertainty: float = 0.0) -> None:
        if decision.action == "seek" and decision.seek_to is not None:
            if not self._is_seekable():
                # Прямой эфир или ещё не готовый сетевой индекс. Резкий
                # seek невозможен, но мягко догонять скоростью можно.
                self._set_nudge_speed(
                    decision.drift, uncertainty=uncertainty, emergency=True,
                )
                applied = SyncDecision(
                    action="nudge", speed=self._speed_command, drift=decision.drift,
                )
                self.correctionApplied.emit(applied.description + " (перемотка недоступна)")
                return
            waited = time.monotonic() - self._last_seek_at
            if waited < SEEK_COOLDOWN:
                # Ещё не отбуферизовались после прошлой перемотки. Пока
                # тянемся скоростью — это буферу не мешает. В журнале эти
                # секунды раньше выглядели пустыми, и разобрать по нему
                # рывок после перемотки было нечем.
                speed = catch_up_speed(decision.drift)
                self._set_nudge_speed(
                    decision.drift, uncertainty=uncertainty, emergency=True,
                )
                log.debug(
                    "Синхронизация: расхождение %+.2f с, перемотка не раньше "
                    "чем через %.1f с — запрошено %.3f, применено %.3f",
                    decision.drift, SEEK_COOLDOWN - waited, speed,
                    self._speed_command,
                )
                return

            self._seek(decision.seek_to)
            self._reset_speed()
        elif decision.action == "nudge":
            self._set_nudge_speed(decision.drift, uncertainty=uncertainty)
        else:
            self._set_nudge_speed(0.0, active=False)

        if decision.action == "nudge":
            applied = SyncDecision(
                action="nudge", speed=self._speed_command, drift=decision.drift,
            )
            self.correctionApplied.emit(applied.description)
        elif decision.action == "seek":
            log.debug("Синхронизация: %s", decision.description)
            self.correctionApplied.emit(decision.description)

    def _set_nudge_speed(
        self, drift: float, *, uncertainty: float = 0.0,
        active: bool = True, emergency: bool = False,
    ) -> None:
        """Ограничить разгон и торможение одним локальным регулятором."""
        sample = getattr(self._player, "buffer_sample", None)
        if not isinstance(sample, BufferSample):
            sample = None
        round_trip = getattr(self._room.clock, "round_trip_ms", 0.0) / 1_000
        now = time.monotonic()
        was_limited = self._speed_regulator.buffer_limited
        speed = self._speed_regulator.advance(
            drift, uncertainty, now,
            active=active, emergency=emergency,
            buffer=sample, complete=self._media_complete,
            command_latency=self._command_latency + round_trip,
        )
        if self._speed_regulator.needs_buffer:
            self._request_buffer()
        changed = speed != self._speed_command
        if changed:
            self._speed_command = speed
            self._player.set_speed(speed)
        if changed or was_limited != self._speed_regulator.buffer_limited:
            log.debug(
                "Темп синхронизации: ошибка=%+.3f с погрешность=%.3f с "
                "цель=%.4f команда=%.4f тренд=%+.3f с/с аварийно=%s буфер_ограничил=%s "
                "запас=%s возраст=%s приход=%s копия=%s",
                drift, uncertainty, self._speed_regulator.target, speed,
                self._speed_regulator.error_rate, emergency, self._speed_regulator.buffer_limited,
                sample.ahead_seconds if sample is not None else None,
                now - sample.measured_at if sample is not None else None,
                self._speed_regulator.arrival_rate, self._media_complete,
            )

    def set_media_complete(self, complete: bool) -> None:
        """Готовность полной копии — от её владельца, а не по demux-кэшу."""
        if self._media_complete != complete:
            self._media_complete = complete
            self._speed_regulator.last_buffer = None
            self._speed_regulator.arrival_rate = None

    def _request_buffer(self) -> None:
        key = (self._source_revision, self._anchor.intent)
        if (
            self._media_complete or not self._anchor.known or self._anchor.paused
            or self._anchor.pending or self._buffer_requested == key
            or self._sleeping or self._stopped or self._player.seeking
            or getattr(self._player, "play_confirmation_pending", False)
            or not getattr(self._room, "in_room", True)
            or not getattr(self._room, "connected", True)
        ):
            return
        request = getattr(self._room, "request_buffer", None)
        sample = getattr(self._player, "buffer_sample", None)
        ahead = sample.ahead_seconds if isinstance(sample, BufferSample) else None
        buffering = self._player.buffering
        arrival = self._speed_regulator.arrival_rate
        if request is not None and request(self._anchor.intent) is not False:
            self._buffer_requested = key
            log.info(
                "Запрошен общий запас: источник=%s intent=%s "
                "буферизация=%s запас=%s с приход=%s",
                *key, buffering, ahead, arrival,
            )

    def _reset_speed(self) -> None:
        self._speed_regulator.reset()
        self._speed_command = 1.0
        self._player.set_speed(1.0)

    def _can_sync(self) -> bool:
        if not self._anchor.known or not self._player.ready_to_play:
            return False
        if getattr(self._player, "play_confirmation_pending", False):
            # Команда ушла, но фактическое воспроизведение ещё не увидели.
            return False
        # Пока сетевой поток набирает запас или выполняет перемотку, позиция
        # закономерно отстаёт от комнаты. Исправляющая перемотка в этот момент
        # выбрасывает уже загруженный буфер и запускает бесконечный цикл.
        if self._player.buffering or self._player.seeking:
            self._reset_speed()
            # Ожидание сети — не неподвижность. Терпение к вставшему плееру
            # отсчитывается заново, когда он снова может играть: иначе после
            # долгой буферизации первая же сверка видела «25 секунд без
            # движения» и бросала догонять уже идущее видео.
            self._moved_at = time.monotonic()
            return False
        # Без сверенных часов сравнивать позиции бессмысленно.
        return len(self._room.clock.samples) >= MIN_CLOCK_SAMPLES

    def _target_position(self) -> float:
        if self._anchor.at_mono_ms and len(self._room.clock.samples) < MIN_CLOCK_SAMPLES:
            # До сверки часов монотонные шкалы двух машин несопоставимы.
            return self._anchor.position
        return expected_position(
            self._anchor.position,
            self._anchor.at_mono_ms or self._anchor.at_ms,
            self._room.server_now_ms(),
            paused=self._anchor.paused,
        )

    def _start_waiting(self) -> bool:
        if self._anchor.paused or self._anchor.pending or not self._anchor.start_at_mono_ms:
            return False
        if self._started_anchor_mono_ms == self._anchor.start_at_mono_ms:
            return False
        if len(self._room.clock.samples) < MIN_CLOCK_SAMPLES:
            return True
        return self._room.server_now_ms() < self._anchor.start_at_mono_ms

    def _plan_start(self) -> None:
        self._start_timer.stop()
        if not self._start_waiting():
            return
        if len(self._room.clock.samples) < MIN_CLOCK_SAMPLES:
            delay_ms = 100
        else:
            delay_ms = max(1, min(1_000, int(
                self._anchor.start_at_mono_ms - self._room.server_now_ms()
            )))
        self._start_timer.start(delay_ms)

    def _run_scheduled_start(self) -> None:
        if (
            self._sleeping or self._anchor.paused or self._anchor.pending
            or not self._anchor.start_at_mono_ms
            or self._started_anchor_mono_ms == self._anchor.start_at_mono_ms
        ):
            return
        if self._start_waiting():
            self._plan_start()
            return
        if self._player.ready_to_play and not self._player.buffering and not self._player.seeking:
            self._start_player()

    def _start_player(self) -> None:
        if self._anchor.start_at_mono_ms:
            self._started_anchor_mono_ms = self._anchor.start_at_mono_ms
        if self._player.paused:
            self._start_dispatched_mono_ms = time.monotonic_ns() // 1_000_000
            self._start_dispatched_for = self._anchor.start_at_mono_ms
            self._set_paused(False)

    def _maybe_report_start_execution(self) -> None:
        start_at = self._start_dispatched_for
        if not start_at or self._reported_start_at == start_at:
            return
        confirmed = getattr(self._player, "play_confirmed_at_mono_ms", 0)
        if confirmed < self._start_dispatched_mono_ms:
            return
        if len(self._room.clock.samples) < MIN_CLOCK_SAMPLES:
            return
        report = getattr(self._room, "update_sync_execution", None)
        if report is not None:
            self._command_latency = min(5.0, max(0, confirmed - self._start_dispatched_mono_ms) / 1_000)
            report(
                start_at,
                round(self._room.clock.to_server(confirmed) - start_at),
                confirmed - self._start_dispatched_mono_ms,
            )
        self._reported_start_at = start_at

    def _effective_position(self) -> float:
        """Положение на текущий момент, а не на момент опроса mpv."""
        position = self._player.position
        if self._player.paused or self._player.buffering or self._player.seeking:
            return position
        if getattr(self._player, "play_confirmation_pending", False):
            return position
        age_ms = getattr(self._player, "position_age_ms", 0.0)
        if not 0 < age_ms <= 1_000:
            return position
        speed = getattr(self._player, "effective_speed", 1.0)
        return position + age_ms * max(0.0, min(2.0, speed)) / 1_000

    def _set_paused(self, paused: bool) -> None:
        """Пауза — только если она отличается от нынешней.

        Сервер возвращает команду и тому, кто её отдал, и до этого она
        уходила проигрывателю второй раз: в журнале пары «пауза, пауза»,
        а у зрителя рывок. Своё состояние плеер знает сразу после
        команды — доклад, отставший от неё, его больше не переписывает
        (номера команд в `player_ipc`).
        """
        if self._player.paused != paused:
            self._player.set_paused(paused)

    def _seek(self, position: float, *, force: bool = False) -> bool:
        """Перемотать один раз и поставить защиту от повторной перемотки."""
        if not self._is_seekable():
            return False
        now = time.monotonic()
        if not force and now - self._last_seek_at < SEEK_COOLDOWN:
            return False

        if not force and self._correction_seek_misses >= MAX_CORRECTION_SEEK_MISSES:
            return False

        target = max(0.0, float(position))
        # В комнате перемотка всегда точная — и коррекция, и команда.
        # Комната запоминает то место, что нажали, а быстрая перемотка
        # округляет его вниз до ключевого кадра: плеер встаёт на одну-три
        # секунды раньше собственной комнаты, скорость за шесть секунд
        # выбирает лишь полсекунды, и дальше его догоняет вторая, точная
        # перемотка — тот самый рывок после перемотки (журнал 28 августа:
        # «перемотка на 756.2 с (расхождение +3.37 с)» через шесть секунд
        # после каждого нажатия). Быстрая остаётся у одиночного плеера:
        # там промах никто не считает, а отклик важнее.
        accepted = self._player.seek(target, exact=True)
        if accepted is False:
            return False
        self._seek_serial += 1
        # Cooldown относится только к реально принятой команде. Если mpv
        # успел сменить seekable между STATE и отправкой, блокировать новую
        # попытку на шесть секунд нечем.
        self._last_seek_at = now
        if not force:
            self._pending_correction = target
        return True

    def _judge_last_correction(self) -> None:
        """Довезла ли прошлая коррекция плеер туда, куда просили.

        Спрашивать нужно сразу, как плеер успокоился, — сюда мы попадаем
        только после `_can_sync`, а он ждёт конца перемотки и буферизации.
        Прежняя проверка сравнивала позицию с целью через шесть секунд, то
        есть с целью, устаревшей на все шесть: плеер за это время уезжал
        вперёд, разница выходила меньше допуска, и промахов не набиралось
        никогда. Петля бесполезных перемоток крутилась, пока комната не
        сменит ролик.

        Считаем промахом только отставание: уехать вперёд от цели плеер
        может законно — он всё это время играл.
        """
        target = self._pending_correction
        if target is None:
            return
        self._pending_correction = None

        if self._player.position >= target - SEEK_THRESHOLD:
            self._correction_seek_misses = 0
            return

        self._correction_seek_misses += 1
        log.debug(
            "Коррекция не довезла: просили %.1f с, плеер на %.1f с (промах %s из %s)",
            target,
            self._player.position,
            self._correction_seek_misses,
            MAX_CORRECTION_SEEK_MISSES,
        )
        if self._correction_seek_misses >= MAX_CORRECTION_SEEK_MISSES:
            self._report_stalled()

    def _is_seekable(self) -> bool:
        return self._player.seekable

    def _report_stalled(self) -> None:
        if self._stalled:
            return
        self._stalled = True
        self._reset_speed()
        log.warning(
            "Синхронизация остановлена: позиция %.1f с, цель %.1f с, "
            "перематываемость %s, неудачных поправок %s",
            self._player.position,
            self._target_position() if self._anchor.known else 0.0,
            self._is_seekable(),
            self._correction_seek_misses,
        )
        self.stalled.emit()

    def _give_up_if_stuck(self) -> bool:
        """Перестать догонять комнату, если плеер стоит на месте.

        Комната отсчитывает время по часам, а не по тому, что происходит у
        участника. Если видео встало — оборвался поток, кончилось скачанное,
        файл короче ожидаемого, — расхождение растёт вечно, и сверка вечно
        перематывает. Каждая перемотка выбрасывает уже загруженное, так что
        встать оно уже и не сможет: получается «зависло и дёргается».

        Одна попытка догнать полезна, бесконечная — нет. Двадцати секунд без
        движения достаточно, чтобы понять, что дело не в сети.
        """
        now = time.monotonic()
        position = self._player.position

        if abs(position - self._last_position) > POSITION_EPSILON:
            self._last_position = position
            self._moved_at = now
            return self._stalled

        if self._moved_at == 0.0:
            self._moved_at = now
            return False

        if self._stalled:
            return True
        if self._anchor.paused or now - self._moved_at < STALL_PATIENCE:
            return False

        self._stalled = True
        self._reset_speed()
        log.warning(
            "Плеер стоит на %.1f с, а комната ушла на %.1f — прекращаю догонять",
            position,
            self._target_position(),
        )
        self.stalled.emit()
        return True

    def _resume_after_stall(self) -> None:
        """Комната решила что-то новое — снова пробуем за ней успевать."""
        self._stalled = False
        self._moved_at = 0.0
        self._last_position = -1.0
        self._pending_correction = None
        self._correction_seek_misses = 0
        self._seek_candidate_sign = 0
        self._seek_candidate_count = 0

    def mark_finished(self) -> None:
        """Ролик доигран: перестать подтягивать позицию под часы комнаты.

        Комната об этом не знает и продолжает отсчитывать время, поэтому
        защита нужна каждому участнику у себя. Объявить паузу всей комнате
        может только хозяин — это решает контроллер.
        """
        if self._finished:
            return
        self._finished = True
        self._reset_speed()

    # ------------------------------------------------------------ команды хозяина

    def host_set_source(self, url: str, title: str = "") -> None:
        self._room.set_source(url, title)

    # Место берётся у плеера без оговорок: он знает про свою перемотку
    # сразу, как только её отдали, и доклад, отставший от команды, его
    # больше не переписывает (номера команд в `player_ipc`). Раньше сеанс
    # держал своё «намерение» со своим сроком годности — второй механизм на
    # ту же задачу, и сроки у них были разные.
    def host_play(self, *, hold: bool = False) -> None:
        """«Играть» всей комнате.

        Сервер откроет барьер при ``hold`` или назначит общий момент старта.
        Свой плеер запускаем только после ответа сервера.
        """
        del hold
        position = self._player.position
        self._local_play_requested = True
        self._send_control(protocol.PLAY, position)

    def host_pause(self) -> None:
        position = self._player.position
        self._local_play_requested = False
        self._start_timer.stop()
        self._player.set_paused(True)
        self._send_control(protocol.PAUSE, position)

    def room_play(self) -> None:
        """«Играть» без своего плеера: место — по часам комнаты."""
        self._send_control(protocol.PLAY, self._target_position())

    def room_pause(self) -> None:
        """«Пауза» без своего плеера: место — по часам комнаты."""
        self._send_control(protocol.PAUSE, self._target_position())

    def host_seek(self, position: float) -> bool:
        target = protocol.clean_position(position)

        if not self._is_seekable():
            return False

        was_paused = self._player.paused
        self._player.set_paused(True)
        self.bufferRequested.emit(target)
        if not self._seek(target, force=True):
            self._player.set_paused(was_paused)
            return False
        self._send_control(protocol.SEEK, target)
        return True

    def _send_control(self, action: str, position: float) -> None:
        if self._room.send_control(action, position) is not False:
            self._local_controls.append(
                (action, self._seek_serial if action == protocol.SEEK else 0,
                 time.monotonic())
            )

    def host_toggle(self) -> None:
        """Пробел: играть или пауза — по уже применённому состоянию плеера."""
        if self._player.paused and not self._local_play_requested:
            self.host_play()
        else:
            self.host_pause()
