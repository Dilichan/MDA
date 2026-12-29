"""Проигрыватель, живущий в отдельном процессе.

Снаружи это обычный ``PlayerPort``: сеанс совместного просмотра работает
с ним так же, как раньше работал с mpv напрямую, и ничего не знает про
процессы. Внутри — запуск дочернего процесса и обмен командами.

Ради этого всё и затевалось: чужие оверлеи внедряются туда, где рисуется
графика, и падают внутри. Теперь это чужой процесс. Приложение замечает
его смерть, говорит об этом и поднимает проигрыватель заново с той же
секунды — просмотр продолжается.
"""

from __future__ import annotations

import logging
import os
import subprocess
import sys
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from PySide6.QtCore import QObject, QTimer, Signal
from PySide6.QtNetwork import QLocalSocket

from mediadl.core.viewing_history import language
from mediadl.services import components
from mediadl.services.background_jobs import LatestJob
from mediadl.utils import processes
from mediadl.watch import player_channel, player_sources, protocol
from mediadl.watch import player_ipc as ipc
from mediadl.watch.analytics import PlaybackSample
from mediadl.watch.chapters import Chapter, clean_chapters
from mediadl.watch.player_diagnostics import PlayerLogReader
from mediadl.watch.player_ipc import PLAYER_HOST_FLAG
from mediadl.watch.player_lifetime import SourceLeases
from mediadl.watch.player_media import MediaBroker
from mediadl.watch.sync import BufferSample

log = logging.getLogger(__name__)

# Сколько ждём, пока дочерний процесс подключится и представится.
STARTUP_TIMEOUT_MS = 20_000
# STATE приходит и на паузе, и без файла (не реже раза в две секунды).
# Изменение позиции не служит heartbeat: настоящая пауза не является сбоем.
IPC_TIMEOUT_SECONDS = 10.0
MAX_PENDING_BYTES = ipc.MAX_PENDING_BYTES
# Второй срок после terminate: зависший в libmpv процесс нужно снять,
# иначе живой PID навсегда блокирует перезапуск.
TERMINATE_GRACE_MS = 5000
PLAYER_START_FAILED = "Не удалось запустить проигрыватель"

# Пауза перед повторным запуском после падения. Без неё бесконечно
# перезапускали бы процесс, который падает сразу.
RESTART_DELAY_MS = 1500

# Больше этого числа падений на одном файле подряд — перестаём поднимать:
# что-то не так по существу, и мигание окна пользователю не поможет. Счёт
# обнуляет факт, а не срок: открыли другой файл или после падения файл
# сыграл ещё `RECOVERED_SECONDS` содержимого. Прежде счёт обнулял срок
# «прожил 30 с после готовности», и файл, роняющий проигрыватель позже
# этого срока, перезапускался бесконечно; а падение на битом месте ролика
# вперёд не продвигается и по-прежнему кончается отказом.
MAX_RESTARTS = 3
RECOVERED_SECONDS = 5.0

# QUIT обычно закрывает дочерний процесс почти сразу. Эти пределы нужны
# только для зависшего mpv: после принудительного завершения обязательно
# дожидаемся PID, иначе Windows ещё держит открытый видеофайл, а приложение
# уже сообщает, что плейлист очищен.
# stop() вызывается из UI-потока. Дочерний проигрыватель не хранит данных,
# поэтому ему даётся короткое окно на штатный QUIT, затем он снимается.
# Прежние 5 + 5 + 1 секунд превращали редкое зависание mpv в зависание
# всего интерфейса. Но и 0,15 с было мало: штатный выход — снос вывода,
# звука и самого Python — занимает около 0,16–0,2 с, и снимать приходилось
# почти каждый исправный проигрыватель («не завершился сам, снимаю»).
# Полсекунды — втрое больше замеренного; дольше — уже зависание. Снятый
# процесс уходит за миллисекунды, ожидание после снятия — только предел.
# Худший случай по-прежнему около 1,25 с.
STOP_TIMEOUT_SECONDS = 0.5
FILE_RELEASE_TIMEOUT_SECONDS = 0.25
QUIT_FLUSH_TIMEOUT_MS = 100
# Предел одной попытки строгого завершения дерева в фоновом потоке. Это
# граница ожидания с явным отказом: успех — только подтверждённый выход.
RETIRE_TIMEOUT_SECONDS = 2.0
RETIREMENT_POLL_MS = 25


@dataclass(eq=False)
class _Retirement:
    """One strict retirement of an exact player tree; the GUI owns it.

    The worker only writes the outcome and sets ``done``. It is not a
    second tree owner: ``processes`` keeps the Job/pidfd until success.
    """

    process: subprocess.Popen[bytes]
    source: str
    done: threading.Event = field(default_factory=threading.Event)
    ok: bool = False
    reported: bool = False


def _retire_player(receipt: _Retirement) -> None:
    try:
        processes.retire_owned(receipt.process, timeout=RETIRE_TIMEOUT_SECONDS)
        _wait_for_windows_file_release(receipt.source)
        receipt.ok = True
    except (OSError, subprocess.SubprocessError) as error:
        log.warning("Завершение процессов проигрывателя не подтверждено: %s", error)
    finally:
        receipt.done.set()


def _wait_for_windows_file_release(source: str) -> None:
    """Дождаться, пока Windows снимет дескрипторы завершённого процесса.

    Сигнал процесса и закрытие его файлов происходят не атомарно: сразу
    после успешного ``wait()`` удаление иногда ещё получает WinError 32.
    Переименование файла в самого себя ничего не меняет на диске, но
    требует того же разрешения на удаление и потому служит точной пробой.
    """
    if sys.platform != "win32" or not source:
        return
    path = Path(source)
    if not path.is_file():
        return
    deadline = time.monotonic() + FILE_RELEASE_TIMEOUT_SECONDS
    while True:
        try:
            path.replace(path)
            return
        except PermissionError:
            if time.monotonic() >= deadline:
                log.warning("Проигрыватель завершён, но файл ещё занят: %s", path.name)
                return
            time.sleep(0.02)
        except OSError:
            # Нет прав на каталог, сетевой том исчез и прочие ошибки не
            # означают, что процесс всё ещё держит файл.
            return


class PlayerProcess(QObject):
    """Управление процессом-проигрывателем."""

    # Проигрыватель готов принимать команды.
    ready = Signal()
    # Процесс умер. Флаг — будем ли поднимать заново.
    crashed = Signal(bool)
    # Источник не открылся: текст для пользователя.
    failed = Signal(str)
    # Колесо мыши над окном: +1 громче, -1 тише.
    volumeStep = Signal(int)
    # Состояние изменилось.
    stateChanged = Signal()
    # Ролик доигран до конца.
    finished = Signal()
    # В открытом файле нашлись текстовые дорожки субтитров. Спрашивать ли
    # человека и что делать с ответом, решает слой выше.
    subtitlesFound = Signal()
    # Фактическое положение окна после перемещения или изменения размера.
    geometryChanged = Signal(int, int, int, int)
    # Двойной щелчок по окну: во весь экран и обратно.
    fullScreenRequested = Signal()
    # Esc в окне: только выйти из полного экрана.
    fullScreenLeft = Signal()
    # Главы открытого файла стали известны или пропали вместе с файлом.
    chaptersChanged = Signal()

    # Список устройств вывода, каким его видит mpv. Спросить можно только у
    # живого процесса, поэтому приходит он сигналом, а не возвратом функции.
    audioDevicesChanged = Signal(list)
    drainedChanged = Signal()
    _mediaPrepared = Signal(object)

    def __init__(self, parent: QObject | None = None) -> None:
        super().__init__(parent)

        self._socket: QLocalSocket | None = None
        self._process: subprocess.Popen[bytes] | None = None
        self._diagnostics: PlayerLogReader | None = None
        self._diagnostic_process: subprocess.Popen[bytes] | None = None
        self._diagnostic_close_failed = False
        self._token = ""
        self._buffer = b""
        self._read_budget = ipc.ReadBudget()
        self._read_socket: QLocalSocket | None = None
        self._read_timer = QTimer(self)
        self._read_timer.setSingleShot(True)
        self._read_timer.timeout.connect(self._continue_read)

        self._position = 0.0
        self._position_sample_mono_ms = 0
        self._effective_speed = 1.0
        self._last_play_command = 0
        self._play_requested_mono_ms = 0
        self._play_confirmed_at_mono_ms = 0
        self._duration = 0.0
        self._paused = True
        self._speed = 1.0
        self._log_level = "DEBUG" if logging.getLogger().isEnabledFor(logging.DEBUG) else "INFO"
        self._ready = False
        self._finished = False
        self._buffering = False
        self._seeking = False
        self._seekable = False
        self._cache_duration = 0.0
        self._cache_known = False
        self._cache_after_ms = 0
        self._cache_speed = 0.0
        self._authorised = False
        self._process_ready = False
        self._suspended = False
        self._last_state_at = 0.0
        self._last_applied = 0
        self._command_progress_at = 0.0
        # Дескриптор окна, созданного дочерним процессом: его присылает
        # READY. Нужен живым проверкам — подвинуть окно так же, как это
        # делает мышью пользователь.
        self._window_handle = 0

        # Последний источник и место — чтобы восстановиться после падения.
        self._url = ""
        self._analytics_generation = 0
        self._audio = ""
        self._volume = 60
        # Показывать ли субтитры и сколько текстовых дорожек нашлось в
        # открытом файле. Второе присылает сам проигрыватель: он уже
        # разобрал файл, и второй разбор ради того же ответа не нужен.
        self._subtitle_track: int | None = None
        self._audio_track: int | None = None
        # «Не выбирали» и «выбрали никаких» — разные вещи, причём отдельно
        # для звука и субтитров. Выбор одной дорожки не даёт права менять
        # вторую: иначе восстановление аудио после падения mpv выключало
        # автоматически найденный соседний .srt.
        self._subtitle_track_chosen = False
        self._audio_track_chosen = False
        self._subtitle_tracks = 0
        self._observed_tracks: dict[str, Any] = {}
        self._audio_device = ""
        self._geometry: dict[str, int | bool] = {}
        self._click_through = True
        self._opacity = 0.9
        # Окно не должно появляться только потому, что создан процесс mpv.
        # Показ — исключительно явная команда пользователя.
        self._visible = False
        self._restarts = 0
        self._stopping = False
        self._start_deferred = False
        self._start_requested = False
        self.source_leases = SourceLeases()
        self._media: MediaBroker | None = None
        self._media_jobs = LatestJob(self)
        self._media_epoch = 0
        self._media_label = ""
        self._media_loading = False
        self._media_confirmation: str | None = None
        self._mediaPrepared.connect(self._on_media_prepared)
        self._media_timer = QTimer(self)
        self._media_timer.setInterval(RETIREMENT_POLL_MS)
        self._media_timer.timeout.connect(self._release_media_leases)
        self._closing = False
        self._shutdown_started = False
        self._shutdown_failure_reported = False
        self._shutdown_deadline = 0.0
        self._drain_notified = False
        # Единственная фоновая работа: строгое завершение точного дерева и
        # проверка освобождения файла. Одна квитанция на процесс; новая
        # заявка не заменяет и не отменяет уже начатую очистку.
        self._release_jobs = LatestJob(self)
        self._retirement: _Retirement | None = None
        self._retirement_timer = QTimer(self)
        self._retirement_timer.setInterval(RETIREMENT_POLL_MS)
        self._retirement_timer.timeout.connect(self._poll_retirement)
        # Перезапуски после падений исчерпаны: процесс поднимет только
        # открытие файла человеком (`load`).
        self._gave_up = False
        self._resume_restarting = False
        # С какого места продолжили после последнего падения.
        self._resume_from: float | None = None
        # Сколько команд отправлено. Доклад с меньшим номером собран до
        # последней из них и о ней не знает.
        self._commands = 0
        # Source/seek intent is distinct from the wire command counter: a
        # cached LOAD before connection, including the same URL, still retires
        # the report whose callback selected it. Volume/speed do not.
        self._state_revision = 0
        # Главы открытого файла и номер команды, которой его открыли:
        # главы, прочитанные раньше неё, — от прежнего файла.
        self._chapters: list[Chapter] = []
        self._opened_by = 0

        self._restart_timer = QTimer(self)
        self._restart_timer.setSingleShot(True)
        self._restart_timer.setInterval(RESTART_DELAY_MS)
        self._restart_timer.timeout.connect(self.start)

        self._startup_timer = QTimer(self)
        self._startup_timer.setSingleShot(True)
        self._startup_timer.setInterval(STARTUP_TIMEOUT_MS)
        self._startup_timer.timeout.connect(self._on_startup_timeout)

        self._termination_timer = QTimer(self)
        self._termination_timer.setSingleShot(True)
        self._termination_timer.timeout.connect(self._on_termination_timeout)
        self._terminating_process: subprocess.Popen[bytes] | None = None

        self._watchdog = QTimer(self)
        self._watchdog.setInterval(1000)
        self._watchdog.timeout.connect(self._check_alive)
        self._shutdown_timer = QTimer(self)
        self._shutdown_timer.setInterval(25)
        self._shutdown_timer.timeout.connect(self._poll_shutdown)

    # ------------------------------------------------------------ PlayerPort

    @property
    def position(self) -> float:
        return self._position

    @property
    def position_age_ms(self) -> float:
        """Возраст позиции, измеренной самим mpv, включая задержку IPC."""
        if not self._position_sample_mono_ms:
            return 0.0
        return max(0.0, time.monotonic_ns() / 1_000_000 - self._position_sample_mono_ms)

    @property
    def effective_speed(self) -> float:
        return self._effective_speed

    @property
    def play_confirmed_at_mono_ms(self) -> int:
        return self._play_confirmed_at_mono_ms

    @property
    def play_confirmation_pending(self) -> bool:
        return self._last_play_command > 0 and not self._play_confirmed_at_mono_ms

    @property
    def paused(self) -> bool:
        return self._paused

    @property
    def ready_to_play(self) -> bool:
        return self._ready

    @property
    def has_source(self) -> bool:
        """Держит ли проигрыватель источник, пусть и не открытый сейчас.

        Между падением процесса и его подъёмом открытого файла нет, но
        источник помнится: поднявшись, процесс продолжит с того же места.
        Для окна это «показывать есть что» — иначе оно спряталось бы на
        время перезапуска и уже не вернулось.
        """
        return bool(self._url)

    @property
    def analytics_sample(self) -> PlaybackSample:
        return PlaybackSample(
            self._url, self._analytics_generation, self._position, self._duration,
            self._position_sample_mono_ms, self._ready, self._paused,
            self._buffering, self._seeking, self._finished,
            self._effective_speed, self.play_confirmation_pending,
            audio_language=self._observed_tracks.get("audio", ""),
            subtitle_language=self._observed_tracks.get("subtitle", ""),
            audio_explicit=self._observed_tracks.get("audio_explicit", False),
            subtitle_explicit=self._observed_tracks.get("subtitle_explicit", False),
        )

    @staticmethod
    def _valid_observed_tracks(value: Any) -> bool:
        return (isinstance(value, dict) and type(value.get("schema")) is int and value["schema"] == 1
                and set(value) == {"schema", "audio", "subtitle", "audio_explicit", "subtitle_explicit"}
                and isinstance(value["audio"], str) and value["audio"] == language(value["audio"])
                and isinstance(value["subtitle"], str) and value["subtitle"] == language(value["subtitle"], subtitles=True)
                and type(value["audio_explicit"]) is bool and type(value["subtitle_explicit"]) is bool
                and (not value["audio_explicit"] or bool(value["audio"]))
                and (not value["subtitle_explicit"] or value["subtitle"] not in {"", "off"}))

    @property
    def duration(self) -> float:
        return self._duration

    @property
    def volume(self) -> int:
        return self._volume

    @property
    def window_handle(self) -> int:
        """Окно проигрывателя. Ноль — окна ещё нет."""
        return self._window_handle

    @property
    def buffering(self) -> bool:
        return self._buffering

    @property
    def seeking(self) -> bool:
        return self._seeking

    @property
    def seekable(self) -> bool:
        return self._ready and self._seekable

    @property
    def cache_duration(self) -> float:
        return self._cache_duration

    @property
    def buffer_sample(self) -> BufferSample | None:
        if (
            not self._cache_known or not self._position_sample_mono_ms
            or not self.ready_to_play or self.seeking or self.paused
            or self._position_sample_mono_ms <= self._cache_after_ms
        ):
            return None
        return BufferSample(self._cache_duration, self._position_sample_mono_ms / 1_000)

    @property
    def cache_speed(self) -> float:
        return self._cache_speed

    def chapters(self) -> list[Chapter]:
        """Главы открытого файла. Пусто — глав нет или файл ещё не открыт."""
        return list(self._chapters)

    def _set_chapters(self, found: list[Chapter]) -> None:
        if found != self._chapters:
            self._chapters = found
            self.chaptersChanged.emit()

    def load(self, url: str, audio_url: str = "") -> None:
        if self._closing:
            return
        if not url:
            self.unload()
            return
        self._analytics_generation += 1
        if self._start_deferred:
            self.source_leases.confirmed(url)
        self.source_leases.hold(url)
        self._state_revision += 1
        if url != self._url:
            # Другой файл — новый счёт падений: прежние были про прежний.
            self._restarts = 0
            self._resume_from = None
        self._url = url
        self._audio = audio_url
        self._ready = False
        self._seekable = False
        self._finished = False
        self._position = 0.0
        self._position_sample_mono_ms = 0
        self._last_play_command = 0
        self._play_confirmed_at_mono_ms = 0
        self._paused = True
        # Дорожки относятся к файлу, а не к процессу. Иначе следующий файл
        # наследовал ответ от предыдущего, а одинаковое число субтитров не
        # считалось новым событием вовсе.
        self._subtitle_track = None
        self._audio_track = None
        self._subtitle_track_chosen = False
        self._audio_track_chosen = False
        self._subtitle_tracks = 0
        self._observed_tracks = {}
        if self._gave_up and not self._stopping:
            # Перезапуски исчерпаны, процесса нет, а человек открыл файл:
            # поднимаем заново, и он откроет его, как после падения
            # (`_restore`). Иначе исправная серия молча не играла бы до
            # перезапуска приложения. Новый файл, как всякий, открывается на
            # паузе — не по прежнему «играет».
            self._paused = True
            self._set_chapters([])
            self.start()
            return
        if (
            self._process is None and self._socket is None
            and not self._startup_timer.isActive()
            and not self._process_ready and not self._stopping
        ):
            # Пустая комната держит состояние, но не процесс mpv.
            # Первый реальный файл запускает его; _restore() передаст LOAD,
            # видимость и остальные сохранённые настройки после READY.
            # Пока идёт запуск, LOAD возьмёт _restore(); встроенный плеер
            # проверки может быть готов без дочернего PID.
            self._paused = True
            self._set_chapters([])
            if not self.start():
                self.failed.emit(PLAYER_START_FAILED)
            return
        self._prepare_media(start=0.0)
        # У нового файла глав пока нет: их пришлёт процесс, когда откроет.
        self._opened_by = self._commands
        self._set_chapters([])

    def unload(self) -> None:
        self._invalidate_media_preparation()
        if self._media is not None:
            self._media.confirmed("")
            self._media_confirmation = ""
            self._media_timer.start()
        if self._start_deferred:
            self.source_leases.clear()
        self._state_revision += 1
        self._url = ""
        self._audio = ""
        self._position = 0.0
        self._position_sample_mono_ms = 0
        self._effective_speed = 1.0
        self._last_play_command = 0
        self._play_confirmed_at_mono_ms = 0
        self._duration = 0.0
        self._paused = True
        self._speed = 1.0
        self._ready = False
        self._finished = False
        self._buffering = False
        self._seeking = False
        self._seekable = False
        self._cache_duration = 0.0
        self._cache_speed = 0.0
        self._subtitle_track = None
        self._audio_track = None
        self._subtitle_track_chosen = False
        self._audio_track_chosen = False
        self._subtitle_tracks = 0
        self._observed_tracks = {}
        self._send(ipc.UNLOAD)
        self._set_chapters([])
        self.stateChanged.emit()

    def _forget_source(self) -> None:
        """Источник больше не откроется: не держать его и не продолжать с него.

        Не `unload()`: слать команду некому или незачем — процесс умер либо
        сам сказал, что открыть не смог. Длительность — тоже: по ней лента
        показывалась бы от ролика, которого уже нет.
        """
        self._invalidate_media_preparation()
        if self._media is not None:
            self._media.confirmed("")
            self._media_confirmation = ""
            self._media_timer.start()
        self._state_revision += 1
        self._url = ""
        self._audio = ""
        self._position = 0.0
        self._position_sample_mono_ms = 0
        self._last_play_command = 0
        self._play_confirmed_at_mono_ms = 0
        self._duration = 0.0
        self._set_chapters([])

    def set_paused(self, paused: bool) -> None:
        self._paused = bool(paused)
        requested_at = time.monotonic_ns() // 1_000_000
        self._send(ipc.PAUSE, paused=self._paused)
        if not paused:
            self._last_play_command = self._commands
            self._play_requested_mono_ms = requested_at
            self._play_confirmed_at_mono_ms = 0
        else:
            self._last_play_command = 0

    def seek(self, position: float, *, exact: bool = False) -> bool:
        """Перемотать. Место становится нашим сразу, не дожидаясь доклада.

        Иначе следующий шаг «на десять секунд» считался бы от места, где
        ролик был до этой перемотки: доклад приходит четыре раза в
        секунду, а на паузе реже. В журнале это выглядело так, что пять
        нажатий подряд отматывали на одно и то же место.
        """
        if not self.seekable:
            return False
        self._state_revision += 1
        self._finished = False
        self._position = protocol.clean_position(position)
        self._position_sample_mono_ms = 0
        self._send(ipc.SEEK, position=self._position, exact=bool(exact))
        return True

    def set_speed(self, speed: float) -> None:
        """Скорость — только если она отличается от нынешней, как и пауза.

        Сеанс зовёт её каждые полсекунды и в полном согласии со всеми: без
        защиты каждая команда шла по проводу, сдвигала номер команды — и
        доклад с позицией отбрасывался как отставший.
        """
        if self._speed == float(speed):
            return
        self._speed = float(speed)
        self._send(ipc.SPEED, speed=self._speed)

    def set_log_level(self, level: str) -> None:
        """Передать DEBUG/INFO работающему плееру и сохранить для перезапуска."""
        selected = "DEBUG" if level == "DEBUG" else "INFO"
        if selected == self._log_level:
            return
        self._log_level = selected
        self._send(ipc.LOG_LEVEL, level=selected)

    def set_volume(self, volume: int) -> None:
        self._volume = max(0, min(100, int(volume)))
        self._send(ipc.VOLUME, volume=self._volume)

    @property
    def subtitle_tracks(self) -> int:
        """Сколько текстовых дорожек субтитров в открытом файле."""
        return self._subtitle_tracks

    @property
    def subtitle_track(self) -> int | None:
        return self._subtitle_track

    def set_subtitle_track(self, ordinal: int | None) -> None:
        """Какую дорожку показывать. ``None`` — никакую.

        Номер один на всё приложение: столько же понимает FFmpeg в
        `-map 0:s:N` при подготовке ролика для комнаты.
        """
        self._subtitle_track = None if ordinal is None else max(0, int(ordinal))
        self._subtitle_track_chosen = True
        self._send(ipc.SUBTITLES, track=ipc.track_to_wire(self._subtitle_track))

    @property
    def audio_track(self) -> int | None:
        return self._audio_track

    def set_audio_track(self, ordinal: int | None) -> None:
        """Какую звуковую дорожку играть. ``None`` — как решит mpv.

        Номер один на всё приложение: столько же понимает FFmpeg в
        `-map 0:a:N` при подготовке ролика для комнаты.
        """
        self._audio_track = None if ordinal is None else max(0, int(ordinal))
        self._audio_track_chosen = True
        self._send(ipc.AUDIO_TRACK, track=ipc.track_to_wire(self._audio_track))

    def set_audio_device(self, device: str) -> None:
        """Куда выводить звук. Пусто — как решит система."""
        self._audio_device = str(device or "")
        self._send(ipc.AUDIO_DEVICE, device=self._audio_device)

    def request_audio_devices(self) -> None:
        """Попросить процесс перечислить устройства вывода."""
        self._send(ipc.LIST_AUDIO)

    # ------------------------------------------------------------ окно

    def set_geometry(
        self, x: int, y: int, width: int, height: int, *, auto_size: bool = False
    ) -> None:
        self._geometry = {"x": x, "y": y, "width": width, "height": height}
        self._geometry["auto_size"] = auto_size
        self._send(ipc.GEOMETRY, **self._geometry)

    def set_click_through(self, enabled: bool) -> None:
        self._click_through = bool(enabled)
        self._send(ipc.CLICKS, click_through=self._click_through)

    def set_opacity(self, opacity: float) -> None:
        self._opacity = max(0.2, min(1.0, float(opacity)))
        self._send(ipc.OPACITY, opacity=self._opacity)

    def set_visible(self, visible: bool) -> None:
        self._visible = bool(visible)
        self._send(ipc.VISIBLE, visible=self._visible)

    # ------------------------------------------------------------ запуск

    def defer_start(self) -> None:
        """Cache intent until the previous backend has physically drained."""
        self._start_deferred = True

    def resume_start(self) -> bool:
        self._start_deferred = False
        if not self._url:
            # A room cleared its pending source before the old PID exited.
            self._start_requested = False
            return True
        return not self._start_requested or self.start()

    def start(self) -> bool:
        """Поднять процесс-проигрыватель."""
        if self._closing:
            return False
        if self._start_deferred:
            self._start_requested = True
            return True
        self._start_requested = False
        if self._retirement is not None:
            # Прежнее дерево ещё не подтвердило выход: новый процесс только
            # после подтверждения. Явная просьба повторяет неудачную попытку.
            self._start_requested = True
            self._request_retirement(self._retirement.process)
            return True
        if self._process is not None and self._process.poll() is None:
            if self._terminating_process is self._process:
                log.warning("Прежний проигрыватель ещё завершается")
                return False
            log.debug("Процесс проигрывателя уже работает")
            return True
        if self._process is not None:
            self._start_requested = True
            self._request_retirement(self._process)
            return True
        self._stopping = False
        self._process_ready = False
        self._suspended = False
        self._last_state_at = 0.0
        self._last_applied = self._commands
        self._command_progress_at = 0.0

        token = ipc.new_token()
        try:
            command = self._build_command(token)
        except OSError as exc:
            log.error("Не удалось выбрать библиотеку проигрывателя: %s", exc)
            return False

        # Частный канал на stdin ребёнка вместо петлевого порта: никто не
        # слушает, подключиться со стороны нельзя (player_channel).
        try:
            channel = player_channel.create_pair()
        except OSError as exc:
            log.error("Не удалось создать канал проигрывателя: %s", exc)
            return False

        try:
            media_channel = player_channel.create_pair()
        except OSError as exc:
            player_channel.close_parent(channel.parent)
            os.close(channel.child)
            log.error("Не удалось создать канал видео: %s", exc)
            return False

        self._token = token

        log.info("Запуск процесса проигрывателя")
        child_env = {**os.environ, "QT_FORCE_STDERR_LOGGING": "1"}
        if sys.platform.startswith("linux"):
            child_env["MDA_PLAYER_PARENT_PID"] = str(os.getpid())
        try:
            # Общий владелец: Windows Job с момента создания, Linux — метка
            # и pidfd. Это владение деревом, а не песочница декодера.
            self._process = processes.popen_owned(
                command,
                stdin=channel.child,
                stdout=media_channel.child,
                stderr=subprocess.PIPE,
                env=child_env,
                **processes.quiet_kwargs(),
            )
        except (OSError, ValueError) as exc:
            player_channel.close_parent(channel.parent)
            player_channel.close_parent(media_channel.parent)
            log.error("Процесс проигрывателя не запустился: %s", exc)
            return False
        finally:
            # Конец потока дойдёт до ребёнка, только если его конец канала
            # остался лишь у него.
            os.close(channel.child)
            os.close(media_channel.child)
        try:
            self._media = MediaBroker(player_channel.Duplex(media_channel.parent))
        except (OSError, RuntimeError) as exc:
            player_channel.close_parent(channel.parent)
            log.error("Канал видео не запустился: %s", exc)
            self._request_retirement(self._process)
            return False
        if not self._adopt_channel(channel.parent):
            log.error("Канал проигрывателя не принят")
            if self._process.stderr is not None:
                self._process.stderr.close()
            self._request_retirement(self._process)
            return False
        try:
            assert self._process.stderr is not None
            self._diagnostics = PlayerLogReader(self._process.stderr, self._process.pid)
            self._diagnostic_process = self._process
            self._diagnostic_close_failed = False
        except OSError as exc:
            log.error("Проигрыватель запущен без канала диагностики: %s", exc)
            if self._process.stderr is not None:
                self._process.stderr.close()
            self._request_retirement(self._process)  # The same owner retires it.
            return False

        # Процесс есть — отказа от перезапусков больше нет. Раньше `Popen`
        # снимать флаг нельзя: упади запуск, следующий `load` уже не поднял бы.
        self._gave_up = False
        self._watchdog.start()
        self._startup_timer.start()
        return True

    def system_suspend(self) -> None:
        """Не считать состояние проигрывателя достоверным после сна."""
        self._state_revision += 1
        self._suspended = True
        self._cache_after_ms = time.monotonic_ns() // 1_000_000
        self._cache_known = False
        self._ready = False
        self._seekable = False
        self.stateChanged.emit()

    def system_resume(self) -> None:
        """Заменить возможный живой PID с мёртвым IPC без блокировки Qt."""
        if self._closing:
            return
        self._state_revision += 1
        self._suspended = False
        if self._stopping or (self._process is None and not self._url):
            return
        self._restart_timer.stop()
        self._startup_timer.stop()
        self._ready = False
        self._seekable = False
        self._process_ready = False
        self._authorised = False
        self._window_handle = 0
        socket = self._socket
        if socket is not None:
            self._dispose_socket(socket)
        process = self._process
        if process is None:
            if not self.start():
                self.failed.emit("Не удалось восстановить проигрыватель после сна")
            return
        self._resume_restarting = True
        if process.poll() is None:
            # Тот же ограниченный путь, что у старта и потери IPC. Таймер
            # принадлежит прокси и не переживёт stop() или замену PID.
            self._terminate_then_kill(process)
        self._watchdog.start()
        self._check_alive()
        self.stateChanged.emit()

    def _kill_stale_after_resume(self, process: subprocess.Popen[bytes]) -> None:
        self._clear_termination(process)
        if not self._resume_restarting or self._process is not process:
            return
        if process.poll() is not None:
            self._check_alive()
            return
        log.warning("Проигрыватель не завершился после сна; принудительно закрываю")
        try:
            process.kill()
        except OSError as exc:
            self._resume_restarting = False
            log.error("Не удалось заменить проигрыватель после сна: %s", exc)
            self.failed.emit("Не удалось восстановить проигрыватель после сна")

    @staticmethod
    def _build_command(token: str) -> list[str]:
        """Как позвать самих себя в режиме проигрывателя.

        В собранном виде это тот же ``.exe``: отдельного файла в поставке
        нет и не нужно. Из исходников — тот же ``main.py``, он сам кладёт
        ``src`` в пути импорта.
        """
        command = [sys.executable]
        if not getattr(sys, "frozen", False):
            entry = Path(__file__).resolve().parents[1] / "app" / "main.py"
            command.append(str(entry))
        command.extend((PLAYER_HOST_FLAG, player_channel.CHANNEL_ARGUMENT, token))
        if sys.platform == "win32":
            library = components.mpv_library_path()
            if library is None or not library.is_absolute() or not library.is_file():
                raise OSError(components.NO_PLAYER)
            command.append(str(library))
        return command

    def _send_quit(self) -> None:
        if self._media is not None:
            self._media.expect_peer_close()
        self._send(ipc.QUIT)

    def stop(self) -> None:
        """Завершить процесс и больше не поднимать."""
        if self._closing:
            return
        self._state_revision += 1
        source = self._url
        self._stopping = True
        self._suspended = False
        self._resume_restarting = False
        # A start cached behind a pending receipt is older than this stop.
        self._start_requested = False
        self._restart_timer.stop()
        self._startup_timer.stop()
        self._termination_timer.stop()
        self._terminating_process = None
        self._watchdog.stop()

        self._send_quit()

        # Отправку нужно дожать вручную: дальше идёт ожидание процесса, во
        # время которого цикл событий Qt не крутится, и команда завершения
        # так и осталась бы в буфере — процесс приходилось убивать.
        #
        # Ссылку берём заранее: проигрыватель уходит по QUIT сразу, Qt
        # зовёт обработчик разъединения прямо из `flush()`, а тот обнуляет
        # `self._socket` под ногами. Исключение уносило с собой остаток
        # остановки — ожидание процесса и снятие зависшего, — и приложение
        # закрывалось, оставляя проигрыватель работать («Ошибка остановки
        # проигрывателя: 'NoneType' object has no attribute
        # 'waitForBytesWritten'» в журнале).
        socket = self._socket
        if socket is not None:
            socket.flush()
            socket.waitForBytesWritten(QUIT_FLUSH_TIMEOUT_MS)

        process = self._process
        if process is not None:
            try:
                self._wait_with_diagnostics(process, STOP_TIMEOUT_SECONDS)
            except subprocess.TimeoutExpired:
                log.warning("Проигрыватель не завершился сам, снимаю")
            except OSError as exc:
                log.warning("Не удалось дождаться проигрывателя: %s", exc)
            # Выжившие процессы снимает и подтверждает тот же владелец в
            # фоне; источник и PID держим до подтверждения.
            self._request_retirement(process, source)

        # Закрываем тот же сокет, что дожимали: обработчик разъединения мог
        # обнулить поле, и по нему соединение осталось бы открытым до конца
        # жизни объекта.
        if socket is not None and socket is self._socket:
            self._dispose_socket(socket)

        if self._process is None:
            self.source_leases.clear()

    @property
    def drained(self) -> bool:
        return (self._process is None and self._socket is None and self._retirement is None
                and not self._shutdown_timer.isActive()
                and not self._retirement_timer.isActive()
                and self._release_jobs.idle and self._diagnostics is None
                and self._media_jobs.idle and self._media is None
                and not self._read_timer.isActive() and self._read_socket is None)

    # ------------------------------------------------------------ завершение дерева

    def _request_retirement(self, process: subprocess.Popen[bytes], source: str | None = None) -> None:
        """Submit one strict retirement per exact process; retry only after failure."""
        self._invalidate_media_preparation()
        if self._media is not None:
            self._media.close()
        current = self._retirement
        if current is not None and current.process is process:
            if current.done.is_set() and not current.ok and self._release_jobs.idle:
                current.done.clear()
                current.reported = False
                self._release_jobs.submit(lambda _stop: _retire_player(current))
            self._retirement_timer.start()
            return
        if current is not None:
            # A different process cannot start while one retires.
            log.error("Новая очистка проигрывателя до подтверждения прежней")
            return
        receipt = _Retirement(process, self._url if source is None else source)
        self._retirement = receipt
        self._release_jobs.submit(lambda _stop: _retire_player(receipt))
        self._retirement_timer.start()

    def _poll_retirement(self) -> None:
        receipt = self._retirement
        if receipt is None:
            self._retirement_timer.stop()
            return
        self._drain_diagnostics(receipt.process)
        if not self._release_jobs.idle:
            return  # Worker or its queued completion is still physically live.
        if not (receipt.done.is_set() and receipt.ok):
            # Failed, or never executed: owner and leases stay for a retry.
            self._retirement_timer.stop()
            if not receipt.reported:
                receipt.reported = True
                if self._shutdown_started:
                    self._report_shutdown_failure()
                else:
                    self._report_unconfirmed_exit()
            return
        if not self._retire_diagnostics(receipt.process):
            return  # Close of the exact reader is retried on the next tick.
        if not self._media_jobs.idle or (self._media is not None and not self._media.drained):
            if self._shutdown_started and time.monotonic() >= self._shutdown_deadline:
                self._report_shutdown_failure()
            return  # Parent byte readers also own the obsolete source lease.
        self._media = None
        self._media_timer.stop()
        self._retirement_timer.stop()
        self._retirement = None
        if self._process is receipt.process:
            self._process = None
        if self._closing:
            return  # _poll_shutdown finishes the remaining shutdown work.
        if self._resume_restarting or self._start_requested:
            # start() itself keeps the intent while the controller defers.
            self._resume_restarting = False
            if not self.start():
                self.failed.emit(PLAYER_START_FAILED)
        elif self._stopping:
            self.source_leases.clear()

    def _drain_diagnostics(self, process: subprocess.Popen[bytes] | None) -> None:
        if self._diagnostics is not None and process is self._diagnostic_process:
            self._diagnostics.drain()

    def _retire_diagnostics(self, process: subprocess.Popen[bytes]) -> bool:
        if self._diagnostics is None or process is not self._diagnostic_process:
            return True
        try:
            self._diagnostics.close()
        except OSError:
            if not self._diagnostic_close_failed:
                self._diagnostic_close_failed = True
                log.warning("Закрытие канала диагностики плеера не подтверждено")
            return False
        self._diagnostics = None
        self._diagnostic_process = None
        return True

    def _wait_with_diagnostics(self, process: subprocess.Popen[bytes], timeout: float) -> None:
        deadline = time.monotonic() + timeout
        while True:
            self._drain_diagnostics(process)
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise subprocess.TimeoutExpired(process.args, timeout)
            try:
                process.wait(timeout=min(0.025, remaining))
                return
            except subprocess.TimeoutExpired:
                continue

    def seal_shutdown(self) -> None:
        self._closing = True

    def begin_shutdown(self) -> None:
        """Seal restart/load first, then reap this PID through the Qt event loop."""
        if self._shutdown_started:
            return
        self.seal_shutdown()
        self._shutdown_started = True
        self._stopping = True
        self._suspended = False
        self._resume_restarting = False
        self._restart_timer.stop()
        self._startup_timer.stop()
        self._termination_timer.stop()
        self._terminating_process = None
        self._watchdog.stop()
        self._send_quit()
        socket = self._socket
        if socket is not None:
            socket.flush()  # Never waitForBytesWritten on the GUI quit path.
        self._shutdown_deadline = time.monotonic() + STOP_TIMEOUT_SECONDS
        self._shutdown_timer.start()
        receipt = self._retirement
        if receipt is not None:
            # Quit is an explicit request, like stop(): retry a refused receipt once.
            self._request_retirement(receipt.process)
        self._poll_shutdown()

    def _poll_shutdown(self) -> None:
        process = self._process
        if process is not None:
            self._drain_diagnostics(process)
            if self._retirement is not None:
                return  # _poll_retirement reports ACK or one bounded failure.
            try:
                code = process.poll()  # Popen reaps its actual child here.
            except OSError:
                self._report_shutdown_failure()
                return
            if code is None and time.monotonic() < self._shutdown_deadline:
                return  # Graceful QUIT window.
            # Root exited or ignored QUIT: the owner stops survivors and
            # confirms every member before the PID and source are released.
            self._request_retirement(process)
            return
        if not self._release_jobs.idle:
            return
        if self._socket is not None:
            self._dispose_socket(self._socket)
        self._ready = False
        self._seekable = False
        self._process_ready = False
        self._authorised = False
        self._shutdown_timer.stop()
        self.source_leases.clear()
        if not self._drain_notified:
            self._drain_notified = True
            self.drainedChanged.emit()

    def _report_shutdown_failure(self) -> None:
        if self._shutdown_failure_reported:
            return
        self._shutdown_failure_reported = True
        self._report_unconfirmed_exit()

    def _report_unconfirmed_exit(self) -> None:
        log.error("Выход проигрывателя не подтверждён; его процессы остаются под контролем")
        self.failed.emit("Не удалось подтвердить завершение проигрывателя")

    # ------------------------------------------------------------ связь

    def _dispose_socket(self, socket: QLocalSocket) -> None:
        """Закрыть конкретное соединение, не трогая сменившее его."""
        if socket is self._socket:
            self._socket = None
        if socket is self._read_socket:
            self._read_timer.stop()
            self._read_socket = None
        # abort() может синхронно испустить disconnected. После передачи
        # владения удалению никакой callback этого сокета уже не нужен.
        socket.blockSignals(True)
        socket.abort()
        socket.deleteLater()

    def _adopt_channel(self, descriptor: int) -> bool:
        """Adopt the parent end of this start's private channel."""
        if self._socket is not None:
            self._dispose_socket(self._socket)
        socket = QLocalSocket(self)
        if not socket.setSocketDescriptor(descriptor):
            player_channel.close_parent(descriptor)
            socket.deleteLater()
            return False
        self._socket = socket
        socket.setReadBufferSize(ipc.MAX_SOCKET_BYTES)
        self._authorised = False
        self._buffer = b""
        self._read_budget = ipc.ReadBudget()
        # Bound slots принадлежат QObject; нет замыкания, которое держит
        # Python-wrapper сокета после разрыва соединения.
        socket.readyRead.connect(self._on_ready_read)
        socket.disconnected.connect(self._on_socket_closed)
        return True

    def _on_ready_read(self, socket: QLocalSocket | None = None) -> None:
        sender = self.sender()
        current = socket or (sender if isinstance(sender, QLocalSocket) else self._socket)
        if current is None or current is not self._socket:
            return

        self._drain_diagnostics(self._process)

        chunk = bytes(current.read(ipc.MAX_READ_BYTES).data())
        if not self._read_budget.admit(chunk):
            log.warning("Проигрыватель превысил частоту входящего IPC")
            self._on_socket_closed(current)
            return
        messages, self._buffer, broken = ipc.read_messages(self._buffer, chunk, sender="проигрыватель")
        if broken:
            self._on_socket_closed(current)
            return
        for message in messages:
            if current is not self._socket:
                break
            self._handle(message)
        if current is self._socket and current.bytesAvailable() and not self._read_timer.isActive():
            self._read_socket = current
            self._read_timer.start(0)

    def _continue_read(self) -> None:
        current, self._read_socket = self._read_socket, None
        if current is not None and current is self._socket:
            self._on_ready_read(current)

    def _report_is_current(self, revision: int) -> bool:
        return (
            revision == self._state_revision and self._authorised
            and not self._closing and not self._stopping and not self._suspended
        )

    def _handle(self, message: dict[str, Any]) -> None:
        if self._closing:
            return
        kind = message.get("t")

        if not self._authorised:
            # До предъявления пропуска не слушаем ничего: канал частный,
            # но пропуск по-прежнему отличает именно этот запуск.
            if ipc.is_authorised(message, self._token):
                self._authorised = True
                self._restore()
            else:
                log.warning("Подключение без пропуска отклонено")
                if self._socket is not None:
                    self._on_socket_closed(self._socket)
            return

        if kind == ipc.STATE:
            revision = self._state_revision
            now = time.monotonic()
            self._last_state_at = now
            # Доклад, собранный до нашей последней команды, о ней не знает:
            # он назовёт прежнюю паузу и прежнее место. Своё в этом случае
            # вернее — команда уже отправлена и будет применена.
            applied = int(ipc.clean_number(message.get(ipc.APPLIED_NUMBER), 0))
            if applied > self._last_applied:
                self._last_applied = min(applied, self._commands)
                self._command_progress_at = now
            if self._media_loading:
                return  # A prior file's STATE cannot confirm a pending byte source.
            behind = applied < self._commands

            self._duration = protocol.clean_position(message.get("duration"))
            self._buffering = bool(message.get("buffering", False))
            self._seeking = bool(message.get("seeking", False))
            self._seekable = bool(message.get("seekable", False))
            if not behind:
                self._paused = bool(message.get("paused", True))
            # Место не берём и пока идёт перемотка: mpv доезжает до него
            # уже после того, как процесс принял команду, и всё это время
            # называет прежнее.
            # И пока файл открывается: mpv ещё не знает места и докладывает
            # 0, а падение в эту минуту увело бы перезапуск в начало фильма.
            if not behind and not self._seeking and message.get("ready"):
                self._position = protocol.clean_position(message.get("position"))
                sample = int(ipc.clean_number(message.get("sample_mono_ms"), 0))
                now_ms = time.monotonic_ns() // 1_000_000
                self._position_sample_mono_ms = sample if 0 < sample <= now_ms else 0
                self._effective_speed = max(
                    0.5, min(2.0, ipc.clean_number(message.get("effective_speed"), 1.0))
                )
                if (
                    self._last_play_command
                    and not self._play_confirmed_at_mono_ms
                    and applied >= self._last_play_command
                    and not bool(message.get("paused", True))
                    and not self._buffering
                    and self._position_sample_mono_ms >= self._play_requested_mono_ms
                ):
                    self._play_confirmed_at_mono_ms = self._position_sample_mono_ms
                if (
                    self._restarts
                    and self._resume_from is not None
                    and self._position >= self._resume_from + RECOVERED_SECONDS
                ):
                    # Восстановился: после падения файл ещё играл и ушёл
                    # вперёд. Случайные падения на длинном фильме не копятся
                    # в «окончательно».
                    self._restarts = 0
                    self._resume_from = None
            cache = message.get("cache_duration")
            cache_number = cache if isinstance(cache, (int, float)) and not isinstance(cache, bool) else -1.0
            valid_cache = 0 <= cache_number <= protocol.MAX_POSITION_SECONDS
            self._cache_duration = float(cache_number) if valid_cache else 0.0
            self._cache_known = (
                not behind and not self._seeking and bool(message.get("ready"))
                and message.get("cache_known") is True and valid_cache
            )
            self._cache_speed = max(0.0, ipc.clean_number(message.get("cache_speed")))

            found = int(ipc.clean_number(message.get("subtitles"), 0))
            subtitles_changed = found != self._subtitle_tracks
            self._subtitle_tracks = found

            # «Открыт» и «доигран» из отставшего доклада — про прежний файл:
            # команда открыть новый до процесса ещё не дошла. Поверив ему,
            # плеер тратил «играть, как откроется» на прежнюю серию, и новая
            # оставалась на паузе; «доигран» от прежней перескакивал бы
            # через новую. Своё вернее: load() уже сбросил оба.
            was_finished = self._finished
            if not behind:
                self._ready = bool(message.get("ready"))
                self._finished = bool(message.get("finished"))
                tracks = message.get("tracks")
                self._observed_tracks = dict(tracks) if isinstance(tracks, dict) and self._valid_observed_tracks(tracks) and self._ready else {}
            became_finished = self._finished and not was_finished
            if (bool(message.get("ready")) and applied >= self._opened_by
                    and self._media is not None and self._media_confirmation != self._url):
                self._media.confirmed(self._media_label)
                self._media_confirmation = self._url
                self._media_timer.start()
            # Apply the whole snapshot before external callbacks. LOAD/seek
            # from one observer retires the remaining old notifications.
            if subtitles_changed and found:
                self.subtitlesFound.emit()
                if not self._report_is_current(revision):
                    return
            # Позиция и длительность нужны полосе перемотки. Частота уже
            # ограничена дочерним процессом пятью сообщениями в секунду.
            self.stateChanged.emit()

            if became_finished and self._report_is_current(revision):
                self.finished.emit()

        elif kind == ipc.READY:
            self._process_ready = True
            self._last_state_at = time.monotonic()
            self._command_progress_at = self._last_state_at
            self._window_handle = int(ipc.clean_number(message.get("window")))
            self._startup_timer.stop()
            self.ready.emit()

        elif kind == ipc.FAILED:
            revision = self._state_revision
            if self._process_ready:
                load_number = message.get(ipc.LOAD_NUMBER)
                if (
                    type(load_number) is not int
                    or load_number <= 0
                    or load_number != self._opened_by
                    or not self._url
                ):
                    log.debug("Пропущен отказ от прежнего источника проигрывателя")
                    return
                # Процесс жив, а файл не открылся: сам он уже не откроется.
                # Держать его незачем — по «держит источник» лента держала
                # бы под себя пустое место. Отказ самого процесса — другое
                # дело: после перезапуска он продолжит с того же файла.
                revision += 1
                self._forget_source()
            elif ipc.LOAD_NUMBER in message:
                # Отказ старого процесса не должен стать отказом запуска
                # нового. Стартовый FAILED отправляется без номера LOAD.
                log.debug("Пропущен отказ источника после выхода проигрывателя")
                return
            if self._report_is_current(revision):
                self.failed.emit(str(message.get("message") or "Проигрыватель не запустился"))

        elif kind == ipc.WHEEL:
            direction = ipc.clean_number(message.get("direction"), 0)
            self.volumeStep.emit(1 if direction > 0 else -1 if direction < 0 else 0)

        elif kind == ipc.FULL_SCREEN:
            self.fullScreenRequested.emit()

        elif kind == ipc.LEAVE_FULL_SCREEN:
            self.fullScreenLeft.emit()

        elif kind == ipc.AUDIO_LIST:
            self.audioDevicesChanged.emit(ipc.clean_audio_devices(message.get("devices")))

        elif kind == ipc.CHAPTERS:
            # Главы, прочитанные до команды открыть нынешний файл, — от
            # прежнего. Их не берём: главы нового придут следом.
            applied = int(ipc.clean_number(message.get(ipc.APPLIED_NUMBER), 0))
            if not self._media_loading and applied >= self._opened_by:
                self._set_chapters(clean_chapters(message.get("chapters")))

        elif kind == ipc.WINDOW:
            geometry = ipc.clean_geometry(message)
            # Место, выбранное пользователем, — теперь и наше: после падения
            # плеера окно должно вернуться туда, где его оставили, а не туда,
            # где оно стояло при запуске.
            self._geometry = geometry.fields()
            self.geometryChanged.emit(*geometry)

    def _on_socket_closed(self, socket: QLocalSocket | None = None) -> None:
        sender = self.sender()
        current = socket or (sender if isinstance(sender, QLocalSocket) else self._socket)
        if current is None or current is not self._socket:
            return
        self._authorised = False
        self._process_ready = False
        self._ready = False
        self._seekable = False
        self._dispose_socket(current)
        # Потерянный IPC при живом дочернем процессе иначе навсегда лишал
        # приложение управления: watchdog видел живой PID и ничего не делал.
        # Частный канал не переподключить, поэтому и до пропуска тоже.
        if (not self._stopping and self._process is not None and self._process.poll() is None
                and self._terminating_process is not self._process):
            log.warning("Связь с проигрывателем потеряна, перезапускаю процесс")
            self._terminate_then_kill(self._process)

    def _send(self, kind: str, **fields: Any) -> None:
        if self._closing and kind != ipc.QUIT:
            return
        socket = self._socket
        if socket is None or not self._authorised or self._suspended:
            return
        if socket.state() != QLocalSocket.LocalSocketState.ConnectedState:
            return
        # Номер растёт только у отправленной команды: у неотправленной
        # процесс никогда не догонит наш счётчик, и доклады остались бы
        # «отставшими» навсегда — а с ними «открыт» и «доигран». Поэтому
        # сначала строка, потом номер: не собралась (одиночный суррогат в
        # имени файла) — номер не потрачен.
        fields[ipc.COMMAND_NUMBER] = self._commands + 1
        line = ipc.encode_line(kind, **fields)
        if socket.bytesToWrite() + len(line) > MAX_PENDING_BYTES:
            log.warning("Буфер команд проигрывателя переполнен; восстанавливаю связь")
            self._on_socket_closed(socket)
            return
        if socket.write(line) != len(line):
            log.warning("Команда проигрывателя не принята сокетом; восстанавливаю связь")
            self._on_socket_closed(socket)
            return
        if self._commands == self._last_applied:
            self._command_progress_at = time.monotonic()
        self._commands += 1

    def _invalidate_media_preparation(self) -> None:
        self._media_epoch += 1
        self._media_loading = False
        self._media_confirmation = None
        self._media_timer.stop()
        self._media_jobs.cancel()

    def _prepare_media(self, *, start: float) -> None:
        """Resolve parent-selected sources away from Qt, then publish one LOAD."""
        broker = self._media
        if broker is None:
            return
        self._invalidate_media_preparation()
        self._media_loading = True
        self._send(ipc.UNLOAD)  # Stop the previous file while parent I/O prepares the new one.
        epoch, source, audio = self._media_epoch, self._url, self._audio
        label = ipc.new_token()

        def prepare(stopped: threading.Event) -> None:
            descriptions: list[dict[str, Any]] = []
            result: dict[str, Any] = {"broker": broker, "epoch": epoch, "label": label,
                                      "source": source, "start": start}
            try:
                for selected in (source, audio):
                    if not selected:
                        descriptions.append({})
                        continue
                    if stopped.is_set():
                        raise InterruptedError("Player media preparation cancelled")
                    byte_source = player_sources.open_source(selected)
                    try:
                        description = broker.register(label, byte_source)
                    except BaseException:
                        byte_source.close()
                        raise
                    descriptions.append(description)
                try:
                    sidecars = player_sources.open_sidecars(source, stopped.is_set)
                except OSError:
                    if stopped.is_set():
                        raise InterruptedError("Player media preparation cancelled") from None
                    log.debug("Соседние субтитры недоступны для выбранного видео")
                    sidecars = []
                try:
                    while sidecars:
                        byte_source, tail = sidecars.pop(0)
                        try:
                            descriptions.append(broker.register(label, byte_source, tail))
                        except BaseException:
                            byte_source.close()
                            raise
                finally:
                    for byte_source, _tail in sidecars:
                        byte_source.close()
                if stopped.is_set():
                    raise InterruptedError("Player media preparation cancelled")
                result["descriptions"] = descriptions
            except (OSError, ValueError) as error:
                broker.revoke(label)
                result["error"] = type(error).__name__
            if stopped.is_set():
                broker.revoke(label)
                return
            try:
                self._mediaPrepared.emit(result)
            except RuntimeError:
                broker.revoke(label)

        self._media_jobs.submit(prepare)

    def _on_media_prepared(self, result: dict[str, Any]) -> None:
        broker, label = result["broker"], result["label"]
        if (self._closing or self._stopping or self._suspended
                or not self._authorised or self._socket is None
                or (self._process is not None and self._terminating_process is self._process)
                or broker is not self._media
                or result["epoch"] != self._media_epoch or result["source"] != self._url):
            broker.revoke(label)
            return
        if "error" in result:
            log.warning("Не удалось открыть источник для канала видео: %s", result["error"])
            revision = self._state_revision + 1
            self._forget_source()
            if self._state_revision == revision:
                self.failed.emit("Не удалось открыть выбранное видео")
            return
        descriptions = result["descriptions"]
        self._media_loading = False
        self._media_label = label
        self._send(ipc.LOAD, url=descriptions[0]["url"],
                   audio=descriptions[1].get("url", ""),
                   sources=[value for value in descriptions if value],
                   subtitles=[value["url"] for value in descriptions[2:]], start=self._position)
        self._opened_by = self._commands
        self._restore_tracks()
        self._send(ipc.PAUSE, paused=self._paused)
        if not self._paused:
            self._last_play_command = self._commands
            self._play_requested_mono_ms = time.monotonic_ns() // 1_000_000
            self._play_confirmed_at_mono_ms = 0

    def _release_media_leases(self) -> None:
        if (self._retirement is not None or self._closing or self._stopping
                or self._media_loading or self._media_confirmation is None
                or self._media_confirmation != self._url):
            return  # Physical player retirement remains the outer lease gate.
        broker = self._media
        if broker is None or (self._media_jobs.idle and broker.revocations_drained):
            self._media_timer.stop()
            self.source_leases.confirmed(self._media_confirmation)

    def _restore(self) -> None:
        """Вернуть процессу всё, что он должен знать.

        Вызывается и при первом запуске, и после падения: во втором случае
        просмотр продолжается с того же места.
        """
        self._send(ipc.LOG_LEVEL, level=self._log_level)
        if self._geometry:
            self._send(ipc.GEOMETRY, **self._geometry)
        self._send(ipc.CLICKS, click_through=self._click_through)
        self._send(ipc.OPACITY, opacity=self._opacity)
        self._send(ipc.VOLUME, volume=self._volume)
        # Догоняющая скорость комнаты переживает перезапуск: иначе процесс
        # играл бы на 1.0, а порт считал бы, что на 1.1, и не повторял бы её.
        if self._speed != 1.0:
            self._send(ipc.SPEED, speed=self._speed)
        # Устройство вывода — тоже выбор пользователя: после перезапуска
        # процесса звук обязан идти туда же, куда шёл до падения.
        self._send(ipc.AUDIO_DEVICE, device=self._audio_device)
        # Заодно спрашиваем список: до этого момента процесс ещё не
        # представился, и любая команда ему просто отбрасывалась — выпадающий
        # список так и оставался с одним «Как в системе».
        self._send(ipc.LIST_AUDIO)
        self._send(ipc.VISIBLE, visible=self._visible)

        if self._url:
            # Продолжаем с того места, где остановились, а не с начала:
            # после падения зритель не должен терять просмотренное.
            self._prepare_media(start=self._position)
            # Tracks/pause follow the actual asynchronous LOAD, never the
            # metadata request: LOAD itself resets the child's track choices.
        else:
            # Сохраняем договор setter'ов и тестового порта даже до LOAD;
            # при настоящем открытии команды всё равно повторятся после него.
            self._restore_tracks()

    def _restore_tracks(self) -> None:
        """Вернуть выбор дорожек после открытия источника.

        LOAD сбрасывает дочерний mpv на ``sid/aid=auto``. Поэтому выбор
        обязан идти после него, иначе при первом запуске и восстановлении
        после падения пользователь получал автоматическую дорожку.
        """
        if self._subtitle_track_chosen:
            self._send(ipc.SUBTITLES, track=ipc.track_to_wire(self._subtitle_track))
        if self._audio_track_chosen:
            self._send(ipc.AUDIO_TRACK, track=ipc.track_to_wire(self._audio_track))

    # ------------------------------------------------------------ живучесть

    def _on_startup_timeout(self) -> None:
        if self._stopping or self._suspended or self._process_ready:
            return
        log.error("Проигрыватель не подключился за %.0f с", STARTUP_TIMEOUT_MS / 1000)
        self.failed.emit("Проигрыватель не ответил вовремя")
        if self._process is not None and self._process.poll() is None:
            self._terminate_then_kill(self._process)

    def _terminate_then_kill(self, process: subprocess.Popen[bytes], *, graceful: bool = False) -> None:
        """Ограничить ожидание выхода именно этого дочернего процесса."""
        if self._stopping or self._process is not process:
            return
        if self._terminating_process is process and self._termination_timer.isActive():
            return
        self._terminating_process = process
        if graceful:
            # Media EOF can precede the child's actual error/normal exit.
            # Mark retirement before QUIT/control EOF, preserving that exit
            # code; the same existing timer still bounds an unresponsive peer.
            self._send_quit()
        else:
            try:
                process.terminate()
            except OSError as exc:
                log.warning("Не удалось попросить проигрыватель завершиться: %s", exc)
        self._termination_timer.start(TERMINATE_GRACE_MS)

    def _clear_termination(self, process: subprocess.Popen[bytes]) -> None:
        if self._terminating_process is process:
            self._termination_timer.stop()
            self._terminating_process = None

    def _on_termination_timeout(self) -> None:
        process = self._terminating_process
        if process is None:
            return
        if self._stopping or self._process is not process:
            self._clear_termination(process)
            return
        if self._resume_restarting:
            self._kill_stale_after_resume(process)
            return
        if process.poll() is not None:
            self._check_alive()
            return
        log.warning(
            "Проигрыватель не завершился за %.0f с после просьбы, снимаю",
            TERMINATE_GRACE_MS / 1000,
        )
        try:
            process.kill()
        except OSError as exc:
            if process.poll() is None:
                log.error("Не удалось снять зависший проигрыватель: %s", exc)
                self.failed.emit("Не удалось снять зависший проигрыватель")

    def _check_alive(self) -> None:
        self._drain_diagnostics(self._process)
        if self._closing or self._stopping or self._suspended or self._process is None:
            return
        if self._retirement is not None:
            return  # This exit is already recorded; continuation follows the ACK.

        if self._process.poll() is None:
            if self._media is not None and self._media.failed:
                if self._terminating_process is not self._process:
                    log.warning("Частный канал видео отказал; завершаю прежний проигрыватель")
                    self._terminate_then_kill(self._process, graceful=True)
                return
            if self._process_ready:
                now = time.monotonic()
                silent = now - self._last_state_at > IPC_TIMEOUT_SECONDS
                unapplied = (
                    self._commands > self._last_applied
                    and now - self._command_progress_at > IPC_TIMEOUT_SECONDS
                )
                if silent or unapplied:
                    log.warning(
                        "Проигрыватель не подтверждает %s; восстанавливаю связь",
                        "состояние" if silent else "команды",
                    )
                    if self._socket is not None:
                        self._on_socket_closed(self._socket)
                    else:
                        self._terminate_then_kill(self._process)
            return

        self._clear_termination(self._process)
        code = self._process.returncode
        # Record the exit once; the same PID and leases stay until the owner
        # confirms that every member of its tree has exited.
        self._request_retirement(self._process)
        self._startup_timer.stop()
        self._ready = False
        self._seekable = False
        self._position_sample_mono_ms = 0
        self._last_play_command = 0
        self._play_confirmed_at_mono_ms = 0
        self._authorised = False
        self._process_ready = False

        if self._socket is not None:
            self._dispose_socket(self._socket)

        if self._resume_restarting:
            self._resume_restarting = False
            log.info("Проигрыватель перезапускается после сна")
            if not self.start():
                self.failed.emit("Не удалось восстановить проигрыватель после сна")
            return

        will_restart = self._restarts < MAX_RESTARTS
        self._restarts += 1
        self._resume_from = self._position

        if will_restart:
            log.warning(
                "Процесс проигрывателя завершился (код %s), перезапуск %s из %s",
                code, self._restarts, MAX_RESTARTS,
            )
        else:
            log.error(
                "Процесс проигрывателя завершился (код %s) и после %s перезапусков — "
                "больше не поднимаю",
                code, MAX_RESTARTS,
            )
        if not will_restart:
            self._gave_up = True
            # Больше не поднимемся — держать источник незачем. Забываем до
            # сигнала: приложение сразу спросит, есть ли ролик, а докладов
            # от умершего процесса больше не будет.
            self._forget_source()
        self.crashed.emit(will_restart)

        if will_restart:
            self._restart_timer.start()
        else:
            self._watchdog.stop()
