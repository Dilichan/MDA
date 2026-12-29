"""Общее для просмотра в одиночку и вместе.

Здесь всё, что не зависит от сервера: процесс проигрывателя, разбор ссылок,
окно поверх игры, громкость, прозрачность, сквозные клики и глобальные
горячие клавиши. Комната и плейлист живут в наследниках.

Разделение появилось не ради красоты. Просмотр в одиночку — тот же плеер и
то же окно, что и совместный; вторая копия этого кода означала бы, что
исправление громкости или окна нужно вносить дважды, а найти вторую копию
через полгода будет некому.

Наследник обязан решить два вопроса: что делать по нажатию «пауза» и что
делать, когда ролик доигран. Всё остальное уже здесь.
"""

from __future__ import annotations

import logging
import os
import uuid
from collections.abc import Callable, Sequence
from pathlib import Path
from threading import Event
from typing import Any

from PySide6.QtCore import Property, QObject, QRect, QTimer, Signal, Slot

from mediadl.app.bootstrap import BootstrapResult
from mediadl.config.defaults import HOTKEY_ACTIONS, hotkey_fields
from mediadl.config.settings import AppSettings
from mediadl.core.viewing_history import ViewingContext, hexadecimal
from mediadl.media.ffprobe_service import LocalMediaProbe
from mediadl.services import components
from mediadl.services.cookies import CookieService
from mediadl.ui.controllers.background import LatestJob
from mediadl.utils.formatting import format_duration, format_seconds, format_speed
from mediadl.watch import protocol, track_choice
from mediadl.watch.analytics import PlaybackObserver, PlaybackSample
from mediadl.watch.chapters import chapter_marks, name_at
from mediadl.watch.hotkeys import FALLBACKS, HotkeyManager, describe_hotkey
from mediadl.watch.local_copy import LocalCopy
from mediadl.watch.overlay import (
    full_screen_rect,
    remember_geometry,
    saved_geometry,
)
from mediadl.watch.player_proxy import PLAYER_START_FAILED, PlayerProcess
from mediadl.watch.playlist import file_dialog_filter, scan_folder

log = logging.getLogger(__name__)


def _rows(tracks: Sequence[Any]) -> list[dict[str, Any]]:
    """Дорожки строками для выпадающего списка."""
    return [{"value": track.ordinal, "label": track.label} for track in tracks]


# Строка «никаких субтитров» в выпадающем списке серии. Номер −1 — тот же,
# каким разметка и так отвечает «никакой».
NO_SUBTITLES_ROW = "Не показывать"


def _subtitle_rows(tracks: Sequence[Any]) -> list[dict[str, Any]]:
    """Субтитры серии строками — и первой строкой «не показывать».

    Без неё ответ «никаких» было нечем показать: выпадающий список на
    незнакомое значение ставит первую строку, и запомненное «без субтитров»
    выглядело как «Надписи», а в «Сохранить» уходило «без субтитров». Видно
    одно — сохраняется другое. Заодно «никаких» теперь можно выбрать у одной
    серии, а не только кнопкой на все сразу.

    У серии без субтитров список пуст: выбирать там не из чего.
    """
    if not tracks:
        return []
    return [{"value": -1, "label": NO_SUBTITLES_ROW}, *_rows(tracks)]


def _shown(answers: dict[str, Any], clip: Any, kind: str) -> int:
    """Номер дорожки для выпадающего списка. ``-1`` — никакой."""
    answer = answers.get(str(clip.path))
    chosen = getattr(answer, kind, None) if answer is not None else None
    return -1 if chosen is None else int(chosen)


def _chosen(values: Any, index: int, tracks: Sequence[Any]) -> int | None:
    """Номер дорожки из ответа разметки — и только тот, который у ролика есть.

    Ответ приходит из QML списком, а лежать в нём может что угодно: пусто,
    если строки ещё не построены, чужая длина, если список сменился под
    рукой, или мусор, если привязка сломалась. Всё это — «не выбрали», а
    не повод уронить слот: исключение из слота уходит в Qt, и человек
    видит закрывшееся окно вместо ответа.

    Номер, которого у файла нет, отдельно опасен. Дальше он идёт молча:
    mpv его не применит, а FFmpeg по `-map 0:a:999?` уберёт дорожку
    вовсе — и в комнату уедет немое видео. Ошибки при этом не будет ни
    одной. Поэтому ответом считается только то, что есть в списке.
    """
    try:
        chosen = int(values[index])
    except (TypeError, ValueError, IndexError, KeyError, OverflowError):
        return None
    return chosen if any(track.ordinal == chosen for track in tracks) else None

# Имена действий для горячих клавиш.
ACTION_TOGGLE = "toggle"
ACTION_VOLUME_UP = "volume_up"
ACTION_VOLUME_DOWN = "volume_down"
ACTION_OVERLAY = "overlay"
ACTION_CLICKS = "clicks"
ACTION_SEEK_BACK = "seek_back"
ACTION_SEEK_FORWARD = "seek_forward"
ACTION_FULL_SCREEN = "full_screen"

# Что говорим человеку про негодную ссылку. Одни слова на все места, где
# ссылку принимают: их было три, и правились бы они по одному.
BAD_LINK = "Введите публичную ссылку http:// или https://"

VOLUME_STEP = 5

# Шаг перемотки горячей клавишей. Десять секунд — то, чем пользуются
# чаще всего: «не расслышал» и «пропусти заставку».
SEEK_STEP_SEC = 10.0

# Слова про отсутствующий проигрыватель живут в `services/components`:
# их видят и библиотека, и страница комнаты.
NO_PLAYER = components.NO_PLAYER

# Через сколько показывать окно с ходом разбора дорожек. Сезон FFprobe
# разбирает секунду с лишним, и без окна «Добавить папку» выглядела
# несработавшей. Один файл — десятую долю секунды: окно на него только
# мелькнуло бы. Порог выбран хозяином проекта.
SLOW_LOOK_MS = 300


class _PlayerEvents(QObject):
    """Receive queued signals in Qt, only for the controller's exact player."""

    def __init__(self, owner: PlaybackController, player: Any) -> None:
        super().__init__(owner)
        self._owner = owner
        self._player = player
        player.stateChanged.connect(self.state_changed)
        player.volumeStep.connect(self.volume_step)
        player.crashed.connect(self.crashed)
        player.failed.connect(self.failed)
        player.finished.connect(self.finished)
        player.geometryChanged.connect(self.geometry_changed)
        player.fullScreenRequested.connect(self.full_screen_requested)
        player.fullScreenLeft.connect(self.full_screen_left)
        player.audioDevicesChanged.connect(self.audio_devices_changed)
        player.chaptersChanged.connect(self.chapters_changed)

    def retire(self) -> None:
        self._player = None
        self.deleteLater()

    def _current(self) -> bool:
        return (
            self._player is not None and self._owner._player is self._player
            and not self._owner._playback_closing
        )

    @Slot()
    def state_changed(self) -> None:
        if self._current():
            self._owner._observe_playback()
            self._owner._on_state_changed()

    @Slot(int)
    def volume_step(self, direction: int) -> None:
        if self._current():
            self._owner._on_volume_step(direction)

    @Slot(bool)
    def crashed(self, will_restart: bool) -> None:
        if self._current():
            self._owner._playback_analytics.boundary("crashed")
            self._owner._on_player_crashed(will_restart)

    @Slot(str)
    def failed(self, message: str) -> None:
        if self._current():
            self._owner._playback_analytics.boundary("failed")
            self._owner._on_player_failed(message)

    @Slot()
    def finished(self) -> None:
        if self._current():
            self._owner._observe_playback()
            self._owner._playback_analytics.boundary("finished")
            self._owner._on_playback_finished()

    @Slot(int, int, int, int)
    def geometry_changed(self, x: int, y: int, width: int, height: int) -> None:
        if self._current():
            self._owner._on_geometry_changed(x, y, width, height)

    @Slot()
    def full_screen_requested(self) -> None:
        if self._current():
            self._owner.toggleFullScreen()

    @Slot()
    def full_screen_left(self) -> None:
        if self._current():
            self._owner.leaveFullScreen()

    @Slot(list)
    def audio_devices_changed(self, devices: list) -> None:
        if self._current():
            self._owner._on_audio_devices(devices)

    @Slot()
    def chapters_changed(self) -> None:
        if self._current():
            self._owner.chaptersChanged.emit()


class PlaybackController(QObject):
    """Плеер, окно и горячие клавиши — без единой строчки про сервер."""

    sourceChanged = Signal()
    playbackChanged = Signal()
    overlayChanged = Signal()

    # Список устройств вывода пришёл от процесса плеера либо сменился выбор.
    audioDevicesChanged = Signal()
    # У добавленных роликов есть из чего выбирать: звуковые дорожки или
    # субтитры. Сигнал общий для «Плеера» и «Совместного просмотра»:
    # вопрос человеку один и тот же, и ответ у него один на сеанс.
    trackChoiceNeeded = Signal()
    # Строки окна дорожек поменялись: человек убрал ролик из добавляемых.
    # Отдельно от вопроса: на вопрос окно открывается и берёт ответы
    # заново, а на правку списка — только перерисовывает строки, не трогая
    # того, что человек в них уже выбрал.
    trackClipsChanged = Signal()
    # Разбор дорожек затянулся: окно открывается сразу и показывает ход.
    trackLookSlow = Signal()
    # Сколько файлов уже разобрано.
    trackLookChanged = Signal()
    # Вопрос закрыт — ответом, отменой или потому, что выбирать не из чего.
    # Окно, открытое на время разбора, по нему и закрывается.
    trackChoiceSettled = Signal()
    # Ход скачивания ролика перед просмотром.
    downloadChanged = Signal()
    # Главы открытого файла пришли или пропали. Отдельно от доклада о
    # воспроизведении: засечки меняются раз на файл, а доклад — пять раз
    # в секунду, и лента пересобирала бы их на каждом.
    chaptersChanged = Signal()

    # Короткое сообщение пользователю: текст и вид (info / success / warning / error).
    notice = Signal(str, str)
    drainedChanged = Signal()
    _folderScanned = Signal(int, object, object)

    def __init__(
        self,
        settings: AppSettings,
        cookies: CookieService,
        boot: BootstrapResult,
        parent: QObject | None = None,
        *,
        remote_sources: bool = False,
    ) -> None:
        super().__init__(parent)

        self._settings = settings
        self._cookies = cookies
        self._boot = boot
        self._playback_closing = False
        self._playback_analytics = PlaybackObserver()
        self._analytics_binding: tuple[Any, str, int, str, str, ViewingContext] | None = None
        self._viewing_session = uuid.uuid4().hex
        self._viewing_content = ""
        self._viewing_context: ViewingContext | None = None
        self._viewing_restore: dict[str, str] = {}
        self._viewing_collection = ""
        self._analytics_load_revision = 0
        self._analytics_loading: int | None = None
        self._shutdown_started = False
        self._drain_notified = False
        self._retired_players: list[Any] = []
        self._drain_timer = QTimer(self)
        self._drain_timer.setInterval(25)
        self._drain_timer.timeout.connect(self._check_shutdown)
        self._folder_jobs = LatestJob(self)
        self._folder_generation = 0
        self._folderScanned.connect(self._on_folder_scanned)

        self._player: Any | None = None
        self._player_events: _PlayerEvents | None = None
        # Какую дорожку субтитров показывать у какого файла. Ответ живёт
        # здесь, в общем слое: спрашивают одинаково и «Плеер», и комната.
        self._subtitles = track_choice.Choices()
        self._clips: list[track_choice.ClipTracks] = []
        self._answers: dict[str, track_choice.Answer] = {}
        self._after_choice: Callable[[list[Path]], None] | None = None
        # Что человек добавлял и что из этого убрал в окне дорожек. Дело
        # получает первое без второго — в том же порядке, в каком добавляли.
        self._asked: list[Path] = []
        self._dropped: set[Path] = set()
        # `getattr` — тот же приём, что у комнаты с FFmpeg: в проверках
        # сюда приходит заглушка загрузки без путей к внешним программам.
        self._track_probe = LocalMediaProbe(getattr(boot, "ffprobe_path", None))
        self._looker = track_choice.Looker(
            self._track_probe.probe,
            self,
            interruptible_probe=lambda path, stop: self._track_probe.probe(
                path, stop=stop
            ),
        )
        self._looker.ready.connect(self._on_clips_looked_at)
        self._looker.progress.connect(self._on_look_progress)
        # Идёт ли разбор и сколько сделано. Окно показывает ход, только если
        # разбор затянулся дольше `SLOW_LOOK_MS`.
        self._probing = False
        self._look_done = 0
        self._look_total = 0
        self._look_watch = QTimer(self)
        self._look_watch.setSingleShot(True)
        self._look_watch.setInterval(SLOW_LOOK_MS)
        self._look_watch.timeout.connect(self._on_look_slow)
        self._hotkeys = HotkeyManager(self)
        self._assigned_hotkeys: dict[str, str] = {}
        self._hotkeys_started = False
        self._overlay_visible = False
        # Один таймер на «Плеер» и комнату: оба режима наследуют
        # этот контроллер. Таймер заводится только пока видимое окно
        # действительно стоит на паузе.
        self._pause_hide = QTimer(self)
        self._pause_hide.setSingleShot(True)
        self._pause_hide.timeout.connect(self._auto_hide_paused_overlay)
        # Куда вернуть окно из полного экрана. None — оно не разворачивалось.
        self._before_full: QRect | None = None
        self._source_title = ""
        # Устройства вывода, какими их видит mpv. До запуска процесса их
        # неоткуда взять — список приходит сигналом.
        self._audio_devices: list[dict[str, str]] = []

        # Ссылка сначала скачивается целиком и только потом открывается:
        # источник душит долгое соединение, а кусками отдаёт быстро.
        # A server/other participant chooses room URLs. That authority never
        # includes access to browser sessions on this device. Local playback
        # keeps the user's explicitly configured authenticated downloads.
        self._copy = LocalCopy(settings, None if remote_sources else cookies, self)
        self._copy.progress.connect(self._on_copy_progress)
        self._copy.ready.connect(self._on_copy_ready)
        self._copy.failed.connect(self._on_copy_failed)
        self._copy.stalled.connect(self._on_copy_stalled)
        self._copy.playableChanged.connect(self._on_copy_playable)
        self._copy.rangesChanged.connect(self._on_copy_ranges)
        self._copy.complete.connect(self._on_copy_complete)
        self._downloading = False
        self._download_share = -1.0
        self._download_speed = 0.0
        self._download_left = 0.0
        # Связь с сервером прервалась, и загрузка ждёт повтора.
        self._download_stalled = False
        self._download_ranges: list[dict[str, float]] = []
        self._buffer_target: dict[str, float] = {}
        self._pending_url = ""
        self._playback_sleeping = False
        self._sleep_copy_url = ""
        self._sleep_copy_pin: str | None = None
        # Что выбрало «Авто» и почему. Выбор без объяснения выглядит
        # самоуправством: человек видит 720p там, где просил «как лучше».

        self._hotkeys.triggered.connect(self._on_hotkey)
        self._hotkeys.assignedChanged.connect(self._on_hotkeys_assigned)
        self._hotkeys.rejected.connect(
            lambda action, why: self.notice.emit(
                why if action == "portal" else f"{why} ({action})", "warning"
            )
        )

    # ------------------------------------------------------------ состояние

    @Property(str, notify=sourceChanged)
    def sourceTitle(self) -> str:
        return self._source_title

    # ------------------------------------------------------------ скачивание

    @Property(bool, notify=downloadChanged)
    def downloading(self) -> bool:
        return self._downloading

    @Property(float, notify=downloadChanged)
    def downloadProgress(self) -> float:
        """Доля от нуля до единицы. Минус один — размер ещё неизвестен."""
        return self._download_share

    @Property(str, notify=downloadChanged)
    def downloadText(self) -> str:
        """Строка под полосой: скорость и сколько ещё ждать."""
        if not self._downloading:
            return ""
        if self._download_stalled:
            return "Связь с сервером прервалась — продолжу с того же места"
        parts = ["Скачиваю ролик"]
        if self._download_speed > 0:
            parts.append(format_speed(self._download_speed))
        if self._download_left > 0:
            parts.append(f"осталось {format_duration(self._download_left)}")
        return " · ".join(parts)

    @Property("QVariantList", notify=downloadChanged)
    def downloadRanges(self) -> list[dict[str, float]]:
        """Скачанные на диск диапазоны в долях файла — второй слой ленты."""
        return self._download_ranges

    @Property("QVariantMap", notify=downloadChanged)
    def bufferTargetRange(self) -> dict[str, float]:
        """Окно, без которого просмотр сейчас не продолжится, в долях файла."""
        return self._buffer_target

    @Property(bool, notify=playbackChanged)
    def playing(self) -> bool:
        return self._player is not None and self._player.ready_to_play and not self._player.paused

    @Property(bool, notify=playbackChanged)
    def playbackReady(self) -> bool:
        return self._player is not None and self._player.ready_to_play

    @Property(bool, notify=playbackChanged)
    def clipOpen(self) -> bool:
        """Есть ли ролик в проигрывателе — открытый, открывающийся или
        ждущий подъёма процесса после падения.

        По нему лента перемотки держит своё место, пока при смене серии
        длительность на миг ноль, и не держит, пока ролика нет вовсе: он
        ещё качается, и пустота под кнопками стояла бы минутами.
        """
        return self._player is not None and self._player.has_source

    @Property(float, notify=playbackChanged)
    def position(self) -> float:
        return self._player.position if self._player else 0.0

    @Property(float, notify=playbackChanged)
    def duration(self) -> float:
        return self._player.duration if self._player else 0.0

    def _no_video_here(self, folder: Path) -> None:
        """Сказать, что играть в папке нечего.

        Жалуются оба экрана — «Плеер» на свой плейлист, комната на очередь
        роликов, — и слова у них были свои, слово в слово одинаковые.
        """
        self.notice.emit(f"В папке «{folder.name}» нет видеофайлов", "warning")

    @Slot(float, result=str)
    def timeText(self, seconds: float) -> str:
        """Время под лентой перемотки — теми же словами, что и везде.

        Разметка считала его сама, и на ролике в 65 секунд под лентой было
        `1:05`, а в истории у той же записи `01:05`.

        Ленте нужен ноль, а не прочерк: время под ней есть всегда, даже
        когда плеер ещё не сказал позицию.
        """
        return format_duration(max(0.0, seconds))

    @Property("QVariantList", notify=chaptersChanged)
    def chapterMarks(self) -> list[dict[str, Any]]:
        """Засечки ленты: где начинается каждая глава открытого файла и как зовётся."""
        if self._player is None:
            return []
        return chapter_marks(self._player.chapters())

    @Slot(float, "QVariantList", result=str)
    def timelineText(self, seconds: float, marks: list) -> str:
        """Подпись точки на ленте: глава под ней, если главы есть, и время.

        Засечки приходят аргументом — тем самым списком, который лента
        взяла у `chapterMarks`. Подпись зависит только от аргументов, как и
        `timeText`, и привязка пересчитывается, когда пришли главы. Одна
        подпись на подсказку под мышью и на подсказку, пока ленту тянут.
        """
        time = self.timeText(seconds)
        name = name_at(marks, seconds)
        return f"{name} · {time}" if name else time

    @Property(bool, notify=playbackChanged)
    def seekable(self) -> bool:
        return self._player is not None and bool(getattr(self._player, "seekable", False))

    @Property(bool, notify=playbackChanged)
    def buffering(self) -> bool:
        return self._player is not None and (self._player.buffering or self._player.seeking)

    @Property(str, notify=playbackChanged)
    def bufferingText(self) -> str:
        if self._player is None:
            return ""
        if self._player.seeking:
            return "Перемотка…"
        if not self._player.buffering:
            return ""

        seconds = self._player.cache_duration
        # Через общий форматтер, а не делением на мегабайт: сеть в 18 КБ/с
        # округлялась до «0,0 МБ/с», и настоящая беда выглядела как ноль.
        speed = self._player.cache_speed
        reserve = format_seconds(seconds)
        if speed > 0:
            return f"Буферизация · запас {reserve} · сеть {format_speed(speed)}"
        return f"Буферизация · запас {reserve}"

    @Property(bool, notify=overlayChanged)
    def overlayVisible(self) -> bool:
        return self._overlay_visible

    @Property(bool, notify=overlayChanged)
    def clickThrough(self) -> bool:
        # На полном экране окно всегда принимает мышь: иначе ни двойным
        # щелчком, ни Esc из него не выйти. Настройку не меняем — после
        # возврата она снова применяется к обычному окну.
        return self._before_full is None and self._settings.watch.click_through

    @Property(int, notify=overlayChanged)
    def volume(self) -> int:
        return self._player.volume if self._player else self._settings.watch.volume

    @Property(float, notify=overlayChanged)
    def opacity(self) -> float:
        return self._settings.watch.overlay_opacity

    @Property("QVariantList", notify=audioDevicesChanged)
    def audioDevices(self) -> list[dict[str, str]]:
        """Куда можно вывести звук. Первым — «как в системе».

        Список приходит от живого mpv, поэтому до запуска проигрывателя в
        нём только системный вариант. Выбранное пользователем устройство
        добавляется, даже если mpv его сейчас не видит: наушники могли быть
        отключены, и молча забыть выбор — значит увести звук в колонки.
        """
        devices: list[dict[str, str]] = [
            {"name": "", "description": "Как в системе"}
        ]
        known = {item["name"] for item in self._audio_devices}
        devices.extend(self._audio_devices)

        chosen = self._settings.watch.audio_device
        if chosen and chosen not in known:
            devices.append({"name": chosen, "description": f"{chosen} (сейчас недоступно)"})
        return devices

    @Property(str, notify=audioDevicesChanged)
    def audioDevice(self) -> str:
        return self._settings.watch.audio_device

    @Property(bool, constant=True)
    def playerAvailable(self) -> bool:
        return os.environ.get("MDA_BROWSER_PLAYER") == "1" or components.mpv_library_path() is not None

    @Property(str, constant=True)
    def noPlayerText(self) -> str:
        """Что показать, когда проигрывателя нет. Одни слова на всё."""
        return NO_PLAYER

    @Property(str, constant=True)
    def fileFilter(self) -> str:
        """Один список видеоформатов для обеих страниц просмотра."""
        return file_dialog_filter()

    @Property(str, notify=overlayChanged)
    def clicksHotkey(self) -> str:
        if self._hotkeys_started and self._hotkeys.is_portal:
            return self._assigned_hotkeys.get(ACTION_CLICKS, "клавиша не назначена")
        return self._settings.watch.hotkey_toggle_clicks

    @Property("QStringList", notify=overlayChanged)
    def hotkeyHints(self) -> list[str]:
        """Что действительно занято, а не что записано в настройках.

        Часть сочетаний может быть занята чужими программами, и тогда
        взяты запасные — пользователь должен видеть работающие.

        Пока плеер не запускался, занимать было нечего: тогда показываем
        настроенное. Иначе страница «Плеер», где список виден всегда,
        встречала бы пятью строчками «занято, клавиши нет» — неправдой,
        потому что никто ничего не пробовал занять.
        """
        watch = self._settings.watch
        step = int(SEEK_STEP_SEC)
        wanted = {
            action: (short.format(step=step), getattr(watch, field))
            for action, field, _label, short in HOTKEY_ACTIONS
        }

        hints: list[str] = []
        for action, (title, preferred) in wanted.items():
            if not self._hotkeys_started and not self._assigned_hotkeys:
                hints.append(f"{title} — {describe_hotkey(preferred)}")
                continue
            actual = self._assigned_hotkeys.get(action)
            if actual is None:
                if self._hotkeys.pending:
                    status = "ожидание разрешения"
                elif self._hotkeys.is_portal:
                    status = "клавиша не назначена"
                else:
                    status = "занято, клавиши нет"
                hints.append(f"{title} — {status}")
            else:
                display = actual if self._hotkeys.is_portal else describe_hotkey(actual)
                hints.append(f"{title} — {display}")
        return hints

    # ------------------------------------------------------------ окно и звук

    @Slot(str)
    def setAudioDevice(self, device: str) -> None:
        """Запомнить устройство вывода и увести звук туда же сейчас.

        Пустая строка — «как в системе»: mpv получает `auto` и следует за
        устройством по умолчанию Windows.
        """
        self._settings.watch.audio_device = str(device or "")
        if self._player is not None:
            self._player.set_audio_device(self._settings.watch.audio_device)
        self._settings.request_save()
        self.audioDevicesChanged.emit()

    # ------------------------------------------------------------ дорожки

    def _scan_folder(
        self, folder: Path, order: str, proceed: Callable[[list[Path]], None],
    ) -> None:
        if self._playback_closing:
            return
        self._forget_question()
        generation = self._folder_generation

        def work(stop: Event) -> None:
            try:
                files = scan_folder(folder, order, stopped=stop.is_set)
            except Exception:
                log.exception("Не удалось разобрать каталог видео")
                files = []
            if not stop.is_set():
                self._folderScanned.emit(generation, files, proceed)
        self._folder_jobs.submit(work)

    def _on_folder_scanned(
        self, generation: int, files: list[Path], proceed: Callable[[list[Path]], None],
    ) -> None:
        if not self._playback_closing and generation == self._folder_generation:
            proceed(files)

    def _ask_about_tracks(
        self, paths: Sequence[Path], proceed: Callable[[list[Path]], None]
    ) -> None:
        """Спросить про дорожки и, если человек согласен, сделать дело.

        Дело откладывается целиком: пока на вопрос не ответили, ролики не
        добавлены и ничего не играет. Раньше файл успевал начать играть до
        вопроса, а «отмена» ничего не отменяла.

        Дело получает то, что осталось: в окне дорожек лишний ролик можно
        убрать — опенинг, превью, уже просмотренную серию. Поэтому `proceed`
        берёт список, а не помнит свой: иначе убранное всё равно доехало бы
        в плейлист.

        Разбор идёт FFprobe в отдельном потоке: у сезона из двенадцати
        серий это секунда с лишним, а интерфейс ждать не должен.
        """
        if self._playback_closing:
            return
        files = [path for path in paths if path.is_file()]
        if not files:
            proceed(list(paths))
            return

        self._asked = list(paths)
        self._dropped = set()
        self._after_choice = proceed
        self._probing = True
        self._look_done, self._look_total = 0, len(files)
        self.trackLookChanged.emit()
        self._look_watch.start()
        self._looker.look(files)

    def _on_look_slow(self) -> None:
        if not self._playback_closing and self._probing:
            self.trackLookSlow.emit()

    def _on_look_progress(self, done: int, total: int) -> None:
        if self._playback_closing:
            return
        self._look_done, self._look_total = done, total
        self.trackLookChanged.emit()

    def _stop_looking(self) -> None:
        self._probing = False
        self._look_watch.stop()
        self.trackLookChanged.emit()

    @Property(str, notify=trackLookChanged)
    def trackLookText(self) -> str:
        """Ход разбора словами — для окна, пока выбирать ещё не из чего."""
        return f"Разбираю дорожки: {self._look_done} из {self._look_total}"

    @Property(float, notify=trackLookChanged)
    def trackLookShare(self) -> float:
        return self._look_done / self._look_total if self._look_total else 0.0

    def _on_clips_looked_at(self, clips: list) -> None:
        if self._playback_closing:
            return
        self._stop_looking()
        self._clips = list(clips)
        # Прежний ответ про этот файл — сильнее первой дорожки.
        self._answers = track_choice.default_answers(self._clips, self._subtitles)
        self.trackClipsChanged.emit()
        if not track_choice.anything_to_ask(self._clips):
            # Выбирать не из чего — окна быть не должно.
            self._apply_choice(self._answers)
            return
        self.trackChoiceNeeded.emit()

    @Slot(int, bool)
    def keepTrackClip(self, row: int, keep: bool) -> None:
        """Оставить ролик в деле или убрать его. Файл на диске не трогается.

        Строка из списка не уходит: убранную возвращают тем же местом, а
        номера соседей не сдвигаются. Пока строки уходили, соседняя вставала
        ровно на место убранной, и второй щелчок двойного убирал и её.
        """
        if not 0 <= row < len(self._clips):
            return
        path = self._clips[row].path
        if keep:
            self._dropped.discard(path)
        else:
            self._dropped.add(path)

    def _kept_rows(self) -> list[tuple[int, track_choice.ClipTracks]]:
        """Оставленные строки окна — со своими номерами: по ним приходят выборы."""
        return [
            (index, clip)
            for index, clip in enumerate(self._clips)
            if clip.path not in self._dropped
        ]

    @Property("QVariantList", notify=trackClipsChanged)
    def trackClips(self) -> list[dict[str, Any]]:
        """Строки окна: ролик, его звуковые дорожки и его субтитры.

        Первая дорожка каждого рода выбрана по умолчанию — этим занимается
        разметка, а порядок здесь тот же, в каком дорожки лежат в файле.
        """
        return [
            {
                "title": clip.title,
                "audio": _rows(clip.audio),
                "subtitles": _subtitle_rows(clip.subtitles),
                # Что выбрано заранее: прежний ответ про этот файл, а если
                # его не было — первая дорожка. Разметка ставит это в
                # выпадающий список, чтобы человек видел свой ответ, а не
                # первую строку вместо него.
                "chosenAudio": _shown(self._answers, clip, "audio"),
                "chosenSubtitles": _shown(self._answers, clip, "subtitles"),
            }
            for clip in self._clips
        ]

    @Slot("QVariantList", "QVariantList")
    def chooseTracks(self, audio: list, subtitles: list) -> None:
        """Выбранное построчно: номер дорожки или ``-1`` — никакой.

        Про убранный ролик ответа нет: человек сказал «не надо», а не «вот
        эта дорожка», и запоминать за него нечего.
        """
        answers: dict[str, track_choice.Answer] = {}
        for index, clip in self._kept_rows():
            answers[str(clip.path)] = track_choice.Answer(
                audio=_chosen(audio, index, clip.audio),
                subtitles=_chosen(subtitles, index, clip.subtitles),
            )
        self._apply_choice(answers)

    @Slot("QVariantList")
    def refuseSubtitles(self, audio: list) -> None:
        """«Без субтитров»: дело делаем, подписи не берём, звук — выбранный.

        Выбор звука приходит из окна тем же списком, что и в «Сохранить»,
        и проверяется так же: номер, которого у ролика нет, — не выбор.
        """
        rows = self._kept_rows()
        picked = [_chosen(audio, index, clip.audio) for index, clip in rows]
        self._apply_choice(track_choice.without_subtitles([clip for _, clip in rows], picked))

    @Slot()
    def cancelTracks(self) -> None:
        """«Отмена» — отмена действия, а не отказ от дорожек.

        Ролики не добавляются в плейлист, в очередь комнаты не уходят и
        ничего не запускают.
        """
        self._forget_question()

    def _forget_question(self) -> None:
        """Вопрос закрыт — любым из путей. Строки окна пустеют сразу."""
        self._folder_generation += 1
        self._folder_jobs.cancel()
        if self._probing:
            # «Отмена», пока файлы ещё разбираются: поздний ответ открыл бы
            # окно выбора заново, будто отмены и не было.
            self._looker.drop()
            self._stop_looking()
        self._clips = []
        self._answers = {}
        self._after_choice = None
        self._asked = []
        self._dropped = set()
        self.trackClipsChanged.emit()
        self.trackChoiceSettled.emit()

    def _apply_choice(self, answers: dict[str, track_choice.Answer]) -> None:
        self._subtitles.remember(
            answers,
            subtitle_paths=(clip.path for clip in self._clips if clip.subtitles),
        )
        proceed = self._after_choice
        kept = [path for path in self._asked if path not in self._dropped]
        # Убрал всё — значит не добавлять ничего. Звать дело с пустым списком
        # нельзя: папка сказала бы «Из папки добавлено: 0», будто что-то
        # сломалось, хотя человек сам всё убрал.
        nothing_left = bool(self._dropped) and not kept
        self._forget_question()
        if proceed is not None and not nothing_left:
            proceed(kept)

    def _play_chosen_tracks_of(self, path: Path | str) -> None:
        """Поставить плееру те дорожки, которые выбрали для этого файла.

        Про что не спрашивали — не трогаем: у ролика, скачанного по
        ссылке, дорожек не бывает, а у чужого личного видео дорожка уже
        вшита тем, кто его принёс.
        """
        if self._player is None or not self._subtitles.asked(path):
            return
        self._player.set_audio_track(self._subtitles.audio_of(path))
        # Нет встроенной дорожки — не значит «выключить». Если рядом лежит
        # сохранённый приложением .srt/.vtt, mpv подхватит его сам, пока мы
        # не пришлём явное `sid=no`.
        if self._subtitles.subtitles_decided(path):
            self._player.set_subtitle_track(self._subtitles.subtitles_of(path))

    def _on_audio_devices(self, devices: list) -> None:
        # Список уже чист: его чистит player_ipc.clean_audio_devices на пути
        # от mpv. Своя копия чистки здесь подставляла пустое описание.
        self._audio_devices = list(devices)
        log.info("Устройств вывода звука: %s", len(self._audio_devices))
        self.audioDevicesChanged.emit()

    @Slot(int)
    def setVolume(self, volume: int) -> None:
        self._apply_volume(volume)
        self._settings.request_save()

    @Slot(int)
    def previewVolume(self, volume: int) -> None:
        """Применить звук во время движения ползунка, пока не записывая JSON."""
        self._apply_volume(volume)

    def _apply_volume(self, volume: int) -> None:
        self._settings.watch.volume = max(0, min(100, int(volume)))
        if self._player is not None:
            self._player.set_volume(self._settings.watch.volume)
        self.overlayChanged.emit()

    @Slot()
    def toggleOverlay(self) -> None:
        """Показать или спрятать окно.

        Права у показа и у скрытия разные. Показывать нечего, пока нет
        ролика, — тут отказ честен. А спрятать видимое окно можно всегда:
        оно висит поверх всего и не ловит мышь, и отказ «окно появится
        после загрузки видео» человек читал, глядя прямо на это окно.
        """
        if self._overlay_visible:
            self._hide_overlay()
            self.overlayChanged.emit()
            return
        if self._player is None or not self._player.ready_to_play:
            self.notice.emit("Окно появится после загрузки видео", "info")
            return
        self._show_overlay()

    @Slot()
    def toggleClickThrough(self) -> None:
        """Пропускать клики сквозь окно или ловить их.

        Работает и до запуска плеера: настройка сохраняется, а окно
        получает её при появлении (``_ensure_player``). Раньше кнопка
        молча ничего не делала, пока не начнётся ролик, — а настраивают
        её как раз заранее, до игры.
        """
        if self._before_full is not None:
            self.notice.emit(
                "В полном экране окно всегда ловит клики — так из него можно выйти",
                "info",
            )
            return

        watch = self._settings.watch
        watch.click_through = not watch.click_through
        if self._player is not None:
            self._player.set_click_through(watch.click_through)
        self._settings.request_save()

        if watch.click_through:
            message = "Клики проходят сквозь окно — управление горячими клавишами"
        else:
            message = "Окно ловит мышь: перетащите за середину, за край — размер"

        self.notice.emit(message, "info")
        self.overlayChanged.emit()

    @Slot(float)
    def setOpacity(self, opacity: float) -> None:
        self._apply_opacity(opacity)
        self._settings.request_save()

    @Slot(float)
    def previewOpacity(self, opacity: float) -> None:
        """Показать прозрачность вживую; запись делается один раз при отпускании."""
        self._apply_opacity(opacity)

    def _apply_opacity(self, opacity: float) -> None:
        self._settings.watch.overlay_opacity = max(0.2, min(1.0, float(opacity)))
        if self._player is not None:
            self._player.set_opacity(self._settings.watch.overlay_opacity)
        self.overlayChanged.emit()

    def _analytics_context(self) -> dict[str, Any]:
        return {}

    def _load_analytics_media(self, source: str, audio: str = "", *,
                              content_id: str = "", kind: str = "unknown") -> bool:
        """Bind a logical content ID only to the exact physical LOAD epoch.

        Playlist/session selection can already describe the next video while
        the previous one is still open. Never infer content from that mutable
        selection in a later player report. Reentrant LOADs, even of the same
        path, invalidate the outer call before it can publish its binding.
        """
        player = self._player
        if player is None or self._playback_closing:
            return False
        self._analytics_load_revision += 1
        revision = self._analytics_load_revision
        self._analytics_binding = None
        self._analytics_loading = revision
        try:
            self._playback_analytics.boundary("source")
            if (revision != self._analytics_load_revision or self._player is not player
                    or self._playback_closing):
                return False
            assert player is not None
            player.load(source, audio)
            if (revision != self._analytics_load_revision or self._player is not player
                    or self._playback_closing):
                return False
            sample = getattr(player, "analytics_sample", None)
            if (revision != self._analytics_load_revision or self._player is not player
                    or self._playback_closing):
                return False
            if isinstance(sample, PlaybackSample):
                if sample.source != source:
                    return False
                context = self._viewing_context
                if (context is None or not content_id or content_id != self._viewing_content
                        or context.collection != self._viewing_collection):
                    restored, self._viewing_restore = self._viewing_restore, {}
                    if restored.get("viewing_content") == content_id and content_id:
                        self._viewing_session = restored["viewing_session"]
                        visit = restored["viewing_visit"]
                    else:
                        visit = uuid.uuid4().hex
                    context = ViewingContext(self._viewing_session, visit, kind,
                                             self._source_title, self._viewing_collection)
                    self._viewing_context, self._viewing_content = context, content_id
                self._analytics_binding = (
                    player, sample.source, sample.generation, sample.backend, content_id, context,
                )
            return True
        finally:
            if self._analytics_loading == revision:
                self._analytics_loading = None

    def _invalidate_analytics_media(self) -> None:
        self._analytics_load_revision += 1
        self._analytics_binding = None
        self._analytics_loading = None

    def _observe_playback(self) -> None:
        if self._analytics_loading is not None:
            # BrowserPlayer emits stateChanged synchronously inside load().
            # There is no confirmed content binding until that call returns.
            return
        player = self._player
        sample = getattr(player, "analytics_sample", None)
        if isinstance(sample, PlaybackSample):
            binding = self._analytics_binding
            content_id = ""
            history = None
            if (binding is not None and binding[0] is player
                    and binding[1:4] == (sample.source, sample.generation, sample.backend)):
                content_id = binding[4]
                history = binding[5]
            self._playback_analytics.observe(
                sample, content_id=content_id, history=history, **self._analytics_context(),
            )

    def _end_viewing_session(self) -> None:
        self._viewing_session = uuid.uuid4().hex
        self._viewing_content = ""
        self._viewing_context = None
        self._viewing_restore = {}

    def _viewing_ticket(self) -> dict[str, str]:
        context = self._viewing_context
        if context is None or not self._viewing_content:
            return {}
        return {"viewing_session": context.session, "viewing_visit": context.visit,
                "viewing_content": self._viewing_content}

    def _restore_viewing_ticket(self, ticket: dict[str, str]) -> None:
        fields = {key: ticket.get(key, "") for key in ("viewing_session", "viewing_visit", "viewing_content")}
        if all(hexadecimal(value, 64 if key == "viewing_content" else 32) for key, value in fields.items()):
            self._viewing_restore = fields

    def _on_state_changed(self) -> None:
        """Доклад проигрывателя: позиция, длительность, что открыто.

        Приходит четыре раза в секунду и сюда же приводит все исходы
        сразу — поэтому проверку «есть ли что показывать» держим здесь, а
        не в каждом из них по отдельности.
        """
        if self._playback_closing:
            return
        self._sync_overlay()
        self._sync_pause_auto_hide()
        self.playbackChanged.emit()

    def _on_volume_step(self, direction: int) -> None:
        """Колесо мыши над окном."""
        if self._playback_closing:
            return
        self.setVolume(self.volume + direction * VOLUME_STEP)

    def _on_geometry_changed(self, x: int, y: int, width: int, height: int) -> None:
        if self._playback_closing:
            return
        watch = self._settings.watch
        previous = (watch.overlay_x, watch.overlay_y, watch.overlay_width, watch.overlay_height)
        remember_geometry(watch, QRect(x, y, width, height))
        current = (watch.overlay_x, watch.overlay_y, watch.overlay_width, watch.overlay_height)
        if current != previous:
            self._settings.request_save()

    def _clean_link(self, url: str) -> str:
        """Годная ссылка или пусто. Пустая — человеку уже сказано, почему.

        Правило одно на «Плеер» и на комнату: и там и там ссылку вводит
        человек в поле, и отказ должен звучать одинаково.
        """
        cleaned: str = protocol.clean_url(url)
        if not cleaned:
            self.notice.emit(BAD_LINK, "warning")
        return cleaned

    @Property(int, constant=True)
    def seekStep(self) -> int:
        """Шаг перемотки в секундах — один и для клавиш, и для кнопок."""
        return int(SEEK_STEP_SEC)

    @Property(bool, notify=overlayChanged)
    def fullScreen(self) -> bool:
        return self._before_full is not None

    @Slot()
    def leaveFullScreen(self) -> None:
        """Вернуть окно из полного экрана. Вне его — ничего не делать.

        Esc в окне плеера означает ровно это. Развернуть им нельзя: одна
        клавиша не должна делать два разных дела в зависимости от того,
        где окно сейчас.
        """
        if self._before_full is None:
            return
        self.toggleFullScreen()

    @Slot()
    def toggleFullScreen(self) -> None:
        """Развернуть окно на весь экран и вернуть обратно.

        Разворачиваем на тот экран, где окно стоит сейчас, а не на
        главный: у человека их бывает несколько, и «на весь экран»
        означает тот, куда он смотрит.
        """
        if self._player is None:
            return
        watch = self._settings.watch
        current = QRect(
            watch.overlay_x, watch.overlay_y, watch.overlay_width, watch.overlay_height
        )
        if self._before_full is not None:
            back, self._before_full = self._before_full, None
            # Возвращаем сохранённый режим только после выхода. Пока окно
            # занимало экран, клик всегда должен был приходить в него.
            self._player.set_click_through(watch.click_through)
            self._player.set_geometry(back.x(), back.y(), back.width(), back.height())
        else:
            self._before_full = QRect(current)
            self._player.set_click_through(False)
            whole = full_screen_rect(current)
            self._player.set_geometry(
                whole.x(), whole.y(), whole.width(), whole.height()
            )
        # Окно показываем: разворачивать спрятанное бессмысленно.
        if not self._overlay_visible:
            self.toggleOverlay()
        self.overlayChanged.emit()

    def _apply_saved_geometry(self) -> None:
        """Отдать процессу запомненное положение окна."""
        if self._player is None:
            return

        rect = saved_geometry(self._settings.watch)
        watch = self._settings.watch
        self._player.set_geometry(
            rect.x(), rect.y(), rect.width(), rect.height(),
            auto_size=(watch.overlay_x, watch.overlay_y) == (-1, -1),
        )

    def _show_overlay(self) -> None:
        """Показать окно, если его ещё не показывали."""
        if self._player is None or self._overlay_visible:
            return
        self._overlay_visible = True
        self._player.set_visible(True)
        self._sync_pause_auto_hide()
        self.overlayChanged.emit()

    def _hide_overlay(self) -> None:
        self._pause_hide.stop()
        if self._player is not None:
            self._player.set_visible(False)
        self._overlay_visible = False

    def _sync_pause_auto_hide(self) -> None:
        """Завести отсчёт на паузе или снять его во всех остальных состояниях.

        Доклад mpv приходит несколько раз в секунду. Уже идущий
        таймер не перезапускаем: иначе тридцать секунд никогда не
        закончатся. Смена задержки в настройках, напротив, начинает новый
        отсчёт с новым временем.
        """
        watch = self._settings.watch
        player = self._player
        should_wait = (
            watch.auto_hide_on_pause
            and self._overlay_visible
            and player is not None
            and player.ready_to_play
            and player.paused
        )
        if not should_wait:
            self._pause_hide.stop()
            return

        delay = watch.auto_hide_pause_seconds * 1000
        if self._pause_hide.interval() != delay:
            self._pause_hide.setInterval(delay)
        if not self._pause_hide.isActive():
            self._pause_hide.start()

    @Slot()
    def refreshPauseAutoHide(self) -> None:
        """Сразу применить настройку автоскрытия к уже открытому окну.

        Без явного сигнала выключение подхватывалось бы только следующим
        докладом проигрывателя. На паузе состояние почти не меняется, а
        включённый только что таймер мог вообще не завестись до нажатия
        другой кнопки.
        """
        self._sync_pause_auto_hide()

    def _auto_hide_paused_overlay(self) -> None:
        """Срок истёк: повторно проверить состояние и спрятать окно."""
        watch = self._settings.watch
        player = self._player
        if not (
            watch.auto_hide_on_pause
            and self._overlay_visible
            and player is not None
            and player.ready_to_play
            and player.paused
        ):
            self._sync_pause_auto_hide()
            return
        self._hide_overlay()
        self.overlayChanged.emit()

    def _reveal_for_play(self) -> None:
        """Нажали «Играть» — спрятанное окно возвращается вместе с видео.

        Правило одно на все пути: кнопка «Плеера», кнопка комнаты и горячая
        клавиша паузы. «Играть» снимал паузу у спрятанного окна, и ролик шёл
        без картинки: звук есть, окна нет, и человек искал, куда оно делось.

        Зовётся только на ЗАПУСК, не на паузу. В комнате это относится и к
        принятой сервером команде другого участника: если просмотр начался,
        у каждого зрителя должна появиться картинка вместе со звуком.
        """
        if self._player is not None and self._player.ready_to_play:
            self._show_overlay()

    def _something_to_show(self) -> bool:
        """Есть ли что показывать: ролик открыт или вот-вот откроется."""
        if self._player is None:
            return False
        if self._player.ready_to_play or self._player.has_source:
            return True
        # Ролик готовится: идёт загрузка. Прятать окно на это время
        # значило бы мигать им между роликами.
        return self._downloading

    def _sync_overlay(self) -> None:
        """Окно живёт, пока есть что показывать.

        Одно место на все исходы: ролик доигран, комната убрала его,
        разбор ссылки не удался, файл не скачался, проигрыватель закрыл
        источник. Каждый из них прятал окно сам — и там, где про это
        забыли, окно оставалось поверх всего, а убрать его было нечем:
        кнопка отказывалась работать, пока нет ролика.
        """
        if self._overlay_visible and not self._something_to_show():
            self._hide_overlay()
            self.overlayChanged.emit()

    # ------------------------------------------------------------ жизненный цикл

    @Slot()
    def sync_player_logging(self) -> None:
        """Сменить подробность журнала уже работающего libmpv процесса."""
        set_log_level = getattr(self._player, "set_log_level", None)
        if callable(set_log_level):
            set_log_level(self._settings.advanced.log_level)

    def _ensure_player(self, *, defer_native_start: bool = False) -> bool:
        """Подготовить проигрыватель, запуская native-процесс по необходимости."""
        if self._playback_closing:
            return False
        if self._player is not None:
            return True

        if not self.playerAvailable:
            self.notice.emit(NO_PLAYER, "error")
            return False

        # В Gaming Mode ролик рисует браузер Steam: у службы нет ни экрана,
        # ни звукового устройства. В обычной сессии остаётся отдельный mpv-
        # процесс, изолирующий приложение от внедрений в графику.
        browser_player = os.environ.get("MDA_BROWSER_PLAYER") == "1"
        if browser_player:
            from mediadl.watch.browser_player import BrowserPlayer

            self._player = BrowserPlayer(self)
        else:
            self._player = PlayerProcess(self)
            # Плеер может быть подменён лёгким процессом в проверках или
            # внешнем расширении; подробность нужна только тому, кто её
            # поддерживает. Настоящий PlayerProcess имеет этот метод.
            set_log_level = getattr(self._player, "set_log_level", None)
            if callable(set_log_level):
                set_log_level(self._settings.advanced.log_level)
        leases = getattr(self._player, "source_leases", None)
        retain_source = getattr(self._copy, "retain_source", None)
        if leases is not None and callable(retain_source):
            leases.acquire = retain_source
        if self._retired_players:
            self._player.defer_start()
        # Bound QObject slots preserve AutoConnection affinity. A Python
        # closure here could run in the HTTP/sender thread instead of Qt.
        self._player_events = _PlayerEvents(self, self._player)

        # Комната может оставаться пустой сколько угодно. Ей нужны часы и
        # связь, но не отдельный mpv с принудительно созданным чёрным окном.
        # Первый LOAD поднимет процесс через PlayerProcess.load(); служба с
        # BrowserPlayer стартует сразу, чтобы локальный API был доступен.
        if not (defer_native_start and not browser_player) and not self._player.start():
            failed = self._player
            self._player = None
            self._player_events.retire()
            self._player_events = None
            self._retire_player(failed)
            self.notice.emit(PLAYER_START_FAILED, "error")
            return False

        watch = self._settings.watch
        self._player.set_volume(watch.volume)
        self._player.set_opacity(watch.overlay_opacity)
        self._player.set_click_through(watch.click_through)
        self._player.set_audio_device(watch.audio_device)
        # Список устройств знает только живой mpv, поэтому спрашиваем его
        # сразу после запуска — к моменту, когда пользователь откроет
        # выпадающий список, ответ уже придёт.
        self._player.request_audio_devices()
        self._apply_saved_geometry()

        if os.environ.get("MDA_BROWSER_PLAYER") != "1":
            self._install_hotkeys()
        self.overlayChanged.emit()
        return True

    # ------------------------------------------------------------ скачивание

    def _start_download(self, url: str) -> None:
        """Начать скачивание ролика. Прежняя копия и загрузка отбрасываются."""
        if self._playback_closing:
            return
        self._sleep_copy_url = ""
        self._sleep_copy_pin = None
        self._pending_url = url
        self._downloading = True
        self._download_share = -1.0
        self._download_speed = 0.0
        self._download_left = 0.0
        self._download_stalled = False
        self.downloadChanged.emit()
        if self._playback_sleeping:
            # Комната может сменить источник, пока сеть ещё отсутствует.
            # Оставляем только последний запрос и не запускаем worker во сне.
            self._copy.cancel()
            self._sleep_copy_url = url
            self._sleep_copy_pin = self._pinned_server(url)
            self._download_stalled = True
            self.downloadChanged.emit()
            return
        self._copy.fetch(url, self._pinned_server(url))

    def _stop_download(self, *, discard_partial: bool = False) -> None:
        """Бросить загрузку и убрать копию: смотреть её больше не будут.

        Часть серверного файла обычно сохраняется для докачки. При
        окончательном выходе из комнаты её удаляет worker после закрытия.
        """
        self._sleep_copy_url = ""
        self._sleep_copy_pin = None
        self._copy.cancel(discard_partial=discard_partial)
        self._copy.release()
        self._pending_url = ""
        self._download_ranges = []
        self._buffer_target = {}
        if self._downloading:
            self._downloading = False
            self.downloadChanged.emit()

    def _on_copy_progress(self, share: float, speed: float, left: float) -> None:
        self._download_stalled = False
        self._download_share = share
        self._download_speed = speed
        self._download_left = left
        self.downloadChanged.emit()

    def _on_copy_stalled(self, _pause: float) -> None:
        """Связь прервалась: загрузка сама продолжит с того же места."""
        self._download_stalled = True
        self._download_speed = 0.0
        self._download_left = 0.0
        self.downloadChanged.emit()

    def _on_copy_playable(self, _ready: bool) -> None:
        """Для комнаты. Одиночный плеер раньше полной копии не запускается."""

    def _on_copy_ranges(self) -> None:
        snapshot = self._copy.download_map
        if snapshot.total <= 0:
            self._download_ranges = []
            self._buffer_target = {}
        else:
            total = float(snapshot.total)
            self._download_ranges = [
                {"start": start / total, "end": end / total}
                for start, end in snapshot.ranges
            ]
            start, end = snapshot.target
            self._buffer_target = {"start": start / total, "end": end / total}
        self.downloadChanged.emit()

    def _on_copy_complete(self, _path: str, _title: str) -> None:
        """Для доклада комнате. Плеер уже смотрит через локальный адрес."""

    def _on_copy_ready(self, path: str, title: str) -> None:
        """Файл на диске — дальше обычное воспроизведение."""
        if self._playback_closing:
            return
        self._sleep_copy_url = ""
        self._sleep_copy_pin = None
        self._downloading = False
        self._pending_url = ""
        self.downloadChanged.emit()
        if not self._source_title:
            self._source_title = title
            self.sourceChanged.emit()
        self._play_local(path)

    def _on_copy_failed(self, message: str) -> None:
        if self._playback_closing:
            return
        # Ссылку запоминаем до сброса: наследник решает, можно ли повторить
        # попытку, а спросить её больше будет негде.
        url = self._pending_url
        self._sleep_copy_url = ""
        self._sleep_copy_pin = None
        self._downloading = False
        self._pending_url = ""
        self.downloadChanged.emit()
        self.notice.emit(message, "error")
        self._on_download_failed(url, message)

    def _pinned_server(self, url: str) -> str | None:
        """Лежит ли ролик на сервере комнаты и чему в нём верить.

        ``None`` — не лежит: это ссылка на сайт. Иначе отпечаток
        сертификата сервера или пустая строка, если сертификат обычный.
        В одиночном «Плеере» сервера нет вовсе.
        """
        return None

    def _play_local(self, path: str) -> None:
        """Открыть скачанный файл. Наследник решает, что делать дальше."""

    def _on_download_failed(self, url: str, message: str) -> None:
        """Загрузка не удалась. Плейлист идёт дальше, комната ждёт остальных."""

    def _retire_player(self, player: Any) -> None:
        """Retain the backend until its PID/HTTP worker and release ACK exit."""
        binding = self._analytics_binding
        if self._player is player or (binding is not None and binding[0] is player):
            self._invalidate_analytics_media()
        self._retired_players.append(player)
        player.set_visible(False)
        player.begin_shutdown()
        if player.drained:
            self._retired_players.remove(player)
            player.deleteLater()
        else:
            self._drain_timer.start()

    def _stop_player(self) -> None:
        """Убрать окно, загрузку и процесс. Наследник добавляет своё."""
        self._invalidate_analytics_media()
        self._playback_analytics.boundary("stop")
        closing = self._playback_closing or getattr(self, "_closing", False)
        if closing:
            self.seal_shutdown()
            self._copy.begin_shutdown(defer_cleanup=True)
            self._hotkeys.begin_shutdown()
        self._pause_hide.stop()
        self._stop_download()
        player, self._player = self._player, None
        if self._player_events is not None:
            self._player_events.retire()
            self._player_events = None
        if player is not None:
            self._retire_player(player)
        # _stop_download released only the UI copy. The retired backend's
        # source lease protects its file independently of a new download.
        self._overlay_visible = False
        # Процесс мог упасть, пока был на полном экране. Новый процесс не
        # должен наследовать несуществующий полный экран и ложный режим
        # обычных кликов.
        self._before_full = None
        self._source_title = ""
        self._hotkeys.unregister_all()
        self._assigned_hotkeys = {}
        self._hotkeys_started = False
        self.sourceChanged.emit()
        self.playbackChanged.emit()
        self.overlayChanged.emit()
        # Процесса нет — нет и глав: засечки уходят вместе с ним.
        self.chaptersChanged.emit()
        if closing:
            self._drain_timer.start()
            self._check_shutdown()

    @Slot()
    def reinstallHotkeys(self) -> None:
        """Перечитать сочетания из настроек. Зовётся после переназначения.

        Без этого новое сочетание начинало работать только со следующего
        запуска: система помнит те, что зарегистрированы, а не те, что
        записаны в настройках.
        """
        if not self._hotkeys_started:
            return
        self._hotkeys.unregister_all()
        self._install_hotkeys()

    def _install_hotkeys(self) -> None:
        if self._playback_closing:
            return
        watch = self._settings.watch
        fields = hotkey_fields()
        self._hotkeys_started = True
        self._assigned_hotkeys = self._hotkeys.register_all(
            {action: getattr(watch, field) for action, field in fields.items()},
            FALLBACKS,
        )

        taken = [
            action for action in (ACTION_TOGGLE, ACTION_OVERLAY, ACTION_CLICKS)
            if self._assigned_hotkeys.get(action) not in (None, getattr(watch, fields[action]))
        ]
        if taken:
            self.notice.emit(
                "Часть сочетаний занята другими программами — взяты запасные. "
                "Действующие показаны на этой странице.",
                "info",
            )

        self.overlayChanged.emit()

    @Slot(dict)
    def _on_hotkeys_assigned(self, assigned: dict[str, str]) -> None:
        """Portal permission, refusal and later rebinding all update the UI."""
        if self._playback_closing or not self._hotkeys_started:
            return
        self._assigned_hotkeys = assigned
        self.overlayChanged.emit()

    def system_suspend(self) -> None:
        """Остановить сеть и снять ложную готовность плеера перед сном."""
        if self._playback_closing or self._playback_sleeping:
            return
        self._playback_analytics.boundary("sleep")
        self._playback_sleeping = True
        if self._copy.busy and self._pending_url:
            self._sleep_copy_url = self._pending_url
            self._sleep_copy_pin = self._pinned_server(self._pending_url)
            self._copy.cancel()
            self._download_stalled = True
            self._download_speed = 0.0
            self._download_left = 0.0
            self.downloadChanged.emit()
        if self._player is not None:
            self._player.system_suspend()
        self.playbackChanged.emit()

    def system_resume(self) -> None:
        """Вернуть процесс или страницу проигрывателя после пробуждения."""
        if self._playback_closing or not self._playback_sleeping:
            return
        self._playback_sleeping = False
        self._playback_analytics.resumed()
        if self._player is not None:
            self._player.system_resume()
        self._resume_copy_after_sleep()
        self.playbackChanged.emit()

    def _resume_copy_after_sleep(self) -> None:
        if self._playback_closing:
            return
        url = self._sleep_copy_url
        if not url or self._pending_url != url or not self._downloading:
            self._sleep_copy_url = ""
            self._sleep_copy_pin = None
            return
        # Отменённый QRunnable может ещё закрывать файл и записывать карту
        # фрагментов. Повторяем только после фактического освобождения пула.
        if getattr(self._copy, "active_workers", 0):
            QTimer.singleShot(50, self._resume_copy_after_sleep)
            return
        pin = self._sleep_copy_pin
        self._sleep_copy_url = ""
        self._sleep_copy_pin = None
        self._download_stalled = False
        self.downloadChanged.emit()
        self._copy.fetch(url, pin)

    def seal_shutdown(self) -> None:
        """Close admission before any externally reentrant Qt shutdown signal."""
        if self._playback_closing:
            return
        self._playback_closing = True
        self._looker.shutdown()
        self._folder_jobs.shutdown()
        self._copy.seal_shutdown()
        self._hotkeys.seal_shutdown()
        if self._player is not None:
            self._player.seal_shutdown()
        for player in self._retired_players:
            player.seal_shutdown()

    def begin_shutdown(self) -> None:
        """Request stop, retaining every owner until its physical drain."""
        if self._shutdown_started:
            return
        self.seal_shutdown()
        self._shutdown_started = True
        for player in self._retired_players:
            player.begin_shutdown()
        self._copy.begin_shutdown(defer_cleanup=True)
        self._hotkeys.begin_shutdown()
        self._forget_question()
        self._stop_player()
        self._drain_timer.start()
        self._check_shutdown()

    @property
    def drained(self) -> bool:
        return (
            self._shutdown_started and self._player is None and not self._retired_players
            and self._copy.drained and self._hotkeys.drained
            and self._looker.drained and self._folder_jobs.idle
        )

    def _check_shutdown(self) -> None:
        retained = []
        for player in self._retired_players:
            if player.drained:
                player.deleteLater()
            else:
                retained.append(player)
        self._retired_players = retained
        if not self._shutdown_started:
            if not retained:
                self._drain_timer.stop()
                player = self._player
                if player is not None and not player.resume_start() and self._player is player:
                    self._stop_player()
                    self.notice.emit(PLAYER_START_FAILED, "error")
            return
        if not retained:
            self._copy.finish_shutdown()
        if self.drained and not self._drain_notified:
            self._drain_notified = True
            self._drain_timer.stop()
            self.drainedChanged.emit()

    def shutdown(self) -> None:
        self.begin_shutdown()

    # ------------------------------------------------------------ приём

    def _on_player_failed(self, message: str) -> None:
        if self._playback_closing:
            return
        # Окно прячем, только когда показывать стало нечего: файл не
        # открылся, и проигрыватель его забыл. Отказ самого процесса (не
        # ответил вовремя) источник помнит, и перезапуск продолжит с него —
        # спрятанное окно он вернул бы спрятанным, и фильм играл бы без
        # картинки.
        if self._player is None or not self._player.has_source:
            self._hide_overlay()
        self.overlayChanged.emit()
        self.playbackChanged.emit()
        self.notice.emit(message, "error")

    def _on_player_crashed(self, will_restart: bool) -> None:
        """Процесс-проигрыватель умер.

        Ради этого он и вынесен отдельно: приложение остаётся живым.
        """
        if self._playback_closing:
            return
        if will_restart:
            self.notice.emit(
                "Проигрыватель неожиданно закрылся — запускаю заново с того же места.",
                "warning",
            )
        else:
            self._hide_overlay()
            self.notice.emit(
                "Проигрыватель не смог восстановиться после нескольких попыток. "
                "Попробуйте снова или перезапустите приложение.",
                "error",
            )
            self.overlayChanged.emit()
        self.playbackChanged.emit()

    def _on_hotkey(self, action: str) -> None:
        if self._playback_closing:
            return
        if action == ACTION_TOGGLE:
            self.togglePlayback()
        elif action == ACTION_VOLUME_UP:
            self.setVolume(self.volume + VOLUME_STEP)
        elif action == ACTION_VOLUME_DOWN:
            self.setVolume(self.volume - VOLUME_STEP)
        elif action == ACTION_OVERLAY:
            self.toggleOverlay()
        elif action == ACTION_CLICKS:
            self.toggleClickThrough()
        elif action == ACTION_SEEK_BACK:
            self.seekBy(-SEEK_STEP_SEC)
        elif action == ACTION_SEEK_FORWARD:
            self.seekBy(SEEK_STEP_SEC)
        elif action == ACTION_FULL_SCREEN:
            self.toggleFullScreen()

    # ------------------------------------------------------------ за наследником

    @Slot()
    def togglePlayback(self) -> None:
        """Пауза или продолжение. Вместе — через комнату, одному — напрямую."""

    @Slot(float)
    def seekTo(self, position: float) -> None:
        """Перемотка."""

    @Slot(float)
    def seekBy(self, seconds: float) -> None:
        """Перемотка на столько-то секунд от нынешнего места.

        Считается от позиции проигрывателя, а не от полосы на экране:
        полоса обновляется четыре раза в секунду, и за это время «минус
        десять» дважды подряд отматывали бы на одно и то же место.
        """
        if self._player is None or not self._player.ready_to_play:
            return
        duration = float(self._player.duration or 0.0)
        target = float(self._player.position or 0.0) + seconds
        if duration > 0:
            # У самого конца перематывать вперёд некуда: оставляем секунду,
            # иначе ролик сразу считается доигранным.
            target = min(target, duration - 1.0)
        self.seekTo(max(0.0, target))

    def _on_playback_finished(self) -> None:
        """Ролик доигран: дальше плейлист, очередь комнаты или ничего."""
