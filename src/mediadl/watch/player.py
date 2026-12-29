"""Проигрыватель поверх libmpv.

Библиотека подключается напрямую через ``ctypes``. Готовая обвязка
``python-mpv`` не нужна: приложению требуется десяток вызовов, а лишняя
зависимость попадает в установщик.

Почему mpv, а не QtMultimedia: YouTube отдаёт совмещённый поток только
в 640 × 360, всё качество выше идёт раздельными дорожками. mpv принимает
звук отдельным файлом (``audio-file``) и соединяет его с видео сам.

Класс :class:`MpvPlayer` живёт в процессе проигрывателя (:mod:`player_host`).
Сеанс совместного просмотра говорит не с ним, а с ``PlayerProcess`` через
``PlayerPort`` из :mod:`session` — и проверяется с заглушкой.
"""

from __future__ import annotations

import contextlib
import ctypes
import json
import locale
import logging
import math
import os
import re
import sys
import time
from ctypes import c_char_p, c_double, c_int, c_int64, c_ulonglong, c_void_p
from pathlib import Path
from urllib.parse import urlsplit

from PySide6.QtCore import QObject, QTimer, Signal

from mediadl.core.viewing_history import language
from mediadl.services import components
from mediadl.watch import player_ipc as ipc
from mediadl.watch import playlist
from mediadl.watch.chapters import MAX_CHAPTERS, Chapter, clean_chapters
from mediadl.watch.player_media import MediaClient
from mediadl.watch.sync import BufferSample

log = logging.getLogger(__name__)

# Значения из client.h. Нужны только эти: строки задаются отдельным вызовом,
# а узлы и списки приложению не требуются.
MPV_FORMAT_FLAG = 3
MPV_FORMAT_INT64 = 4
MPV_FORMAT_DOUBLE = 5

# Как часто спрашивать у mpv позицию. Чаще нет смысла: сверка с комнатой
# идёт вдвое реже, а лишние обращения только греют процессор.
POLL_INTERVAL_MS = 250

# libmpv сообщает готовность файла событием. ``idle-active=false`` для
# сетевого источника наступает раньше: демультиплексор уже создан, но seek
# ещё отвергается. Именно в это короткое окно команда комнаты раньше
# терялась или запускала цикл повторных перемоток.
MPV_EVENT_NONE = 0
MPV_EVENT_LOG_MESSAGE = 2
MPV_EVENT_FILE_LOADED = 8
MPV_EVENT_QUEUE_OVERFLOW = 24
MAX_EVENTS_PER_POLL = 256

# Собственный шлюз фрагментов имеет ровно этот маршрут. Для него факт
# неудачной загрузки сообщает ChunkStore.fail(), а сетевой таймер libavformat
# ошибочно принимает долгую честную докачку за конец файла.
_ROOM_GATEWAY_PATH = re.compile(r"/[A-Za-z0-9_-]{32}/media\Z")


def _room_gateway_url(url: str) -> bool:
    try:
        parts = urlsplit(url)
        return (
            parts.scheme == "http"
            and parts.hostname == "127.0.0.1"
            and parts.port is not None
            and parts.username is None
            and parts.password is None
            and not parts.query
            and not parts.fragment
            and bool(_ROOM_GATEWAY_PATH.fullmatch(parts.path))
        )
    except ValueError:
        # Некорректный адрес — обычная ошибка открытия mpv, а не падение
        # процесса проигрывателя ещё до loadfile.
        return False

# Предохранитель от зависшего открытия: «открыто» решает событие mpv
# FILE_LOADED, а срок лишь обрывает ожидание, которого так и не случилось, —
# отказом и командой `stop`. Минута — с запасом к худшему честному случаю
# (первый ответ медленного сервера, NAS, просыпающийся диск); бесконечная
# чёрная рамка вместо ошибки недопустима.
LOAD_TIMEOUT_SECONDS = 60.0

# Насколько перемотка может промахнуться, прежде чем это станет поводом
# записать в журнал состояние потока. Быстрая перемотка идёт до ближайшего
# ключевого кадра, поэтому пара секунд промаха — норма.
SEEK_MISS_SECONDS = 5.0

# Сколько ждём, пока mpv доедет до заказанного места. Свой флаг он
# поднимает не мгновенно: между командой и первым опросом он ещё опущен, а
# место — прежнее, и приложение принимало его за окончательное.
SEEK_WAIT_SECONDS = 2.0

# Ответ playing_track, когда дорожки такого рода не играет ни одной.
# Стенд дорожек сравнивает с этим же словом, а не с набранным заново.
NOTHING_PLAYING = "нет"

# Насколько близко нужно подъехать, чтобы считать место достигнутым.
# Быстрая перемотка идёт до ближайшего ключевого кадра.
SEEK_LANDED_SECONDS = 2.0


# Опции, с которыми создаётся проигрыватель.
#
# `keep-open` — не закрывать файл на последнем кадре: иначе позиция
# обнуляется и сеанс решает, что все перемотались в начало.
# `hwdec=auto-safe` — аппаратное декодирование там, где оно надёжно.
# `ytdl=no` — mpv не должен сам звать youtube-dl: ссылку разбирает
# приложение через yt-dlp и передаёт готовые адреса дорожек.
# Сколько дорожек смотрим у файла. Полсотни — это уже не фильм, а
# издевательство над проигрывателем; считать их все незачем.
MAX_TRACKS_LOOKED_AT = 50

BASE_OPTIONS: dict[str, str] = {
    "keep-open": "yes",
    "idle": "yes",
    "hwdec": "auto-safe",
    "ytdl": "no",
    "osc": "no",
    "input-default-bindings": "no",
    "input-vo-keyboard": "no",
    "terminal": "no",
    "audio-display": "no",
    "force-window": "no",
    # При коррекции темпа высота звука остаётся прежней (scaletempo2).
    "audio-pitch-correction": "yes",
    # Буфер вперёд: рывки сети не должны сбивать синхронизацию.
    "cache": "yes",
    # Не качаем ролик целиком: держим до 30 секунд вперёд, максимум 128 МиБ.
    # После старта и перемотки ждём небольшой устойчивый запас вместо серии
    # коротких зависаний на каждом следующем сегменте.
    "cache-secs": "30",
    "demuxer-max-bytes": "128MiB",
    "demuxer-max-back-bytes": "32MiB",
    "cache-pause": "yes",
    "cache-pause-initial": "yes",
    "cache-pause-wait": "3",
    "stream-buffer-size": "1MiB",
}

# A room server controls media bytes, never player configuration or secondary
# inputs. libmpv's access-references=no also blocks nested libavformat io_open
# (HLS/concat/MOV reference files), not just mpv's own playlist expansion.
# These are applied last and may not be overridden by window/output options.
# They reduce the input surface; they are not an OS sandbox for a decoder RCE.
SECURITY_OPTIONS: dict[str, str] = {
    "config": "no",
    "load-scripts": "no",
    "access-references": "no",
    "load-unsafe-playlists": "no",
    "cookies": "no",
}


# Windows закреплён за Direct3D 11. Сам mpv выбирает его же, но при неудаче
# откатился бы на OpenGL, а драйвер OpenGL от AMD уже ронял приложение с
# обращением к чужой памяти (amdxx64.dll, 0xc0000005).
#
# Linux закреплён за PulseAudio с запасным ALSA. SteamOS предоставляет Pulse
# поверх PipeWire, поэтому звук продолжает идти в выбранное системой устройство.
# Собственную libpipewire из Ubuntu в AppImage использовать нельзя: она загружает
# SPA-модули SteamOS другой версии. Запрос ``audio-device-list`` после такого
# смешения ABI воспроизводимо завершал player-host с SIGSEGV ещё до открытия
# ролика. Явный список AO не даёт mpv даже инициализировать опасный backend.
def _output_options(platform: str) -> dict[str, str]:
    if platform == "win32":
        return {"gpu-api": "d3d11", "gpu-context": "d3d11"}
    if platform.startswith("linux"):
        return {"ao": "pulse,alsa"}
    return {}


OUTPUT_OPTIONS = _output_options(sys.platform)


class MpvError(RuntimeError):
    """Ошибка libmpv с понятным текстом."""


class _MpvEvent(ctypes.Structure):
    """Стабильная ABI-часть ``mpv_event`` из client.h."""

    _fields_ = [
        ("event_id", c_int),
        ("error", c_int),
        ("reply_userdata", c_ulonglong),
        ("data", c_void_p),
    ]


class _MpvLogMessage(ctypes.Structure):
    """Стабильный префикс mpv_event_log_message до поля log_level.

    Строки принадлежат mpv до следующего mpv_wait_event.
    """

    _fields_ = [("prefix", c_char_p), ("level", c_char_p), ("text", c_char_p)]


def _load_library() -> ctypes.CDLL:
    """Загрузить libmpv из поставки приложения."""
    library = components.mpv_library_path()
    if library is None:
        raise MpvError(components.NO_PLAYER)
    return _open_library(library)


def _open_library(library: Path) -> ctypes.CDLL:
    # Каталог библиотеки добавляется в пути поиска: у libmpv могут быть
    # соседние зависимости, и без этого Windows их не найдёт. На системах
    # без add_dll_directory загрузка всё равно попробует пройти.
    if sys.platform == "win32":
        with contextlib.suppress(OSError, AttributeError):
            os.add_dll_directory(str(library.parent))

    try:
        return ctypes.CDLL(str(library))
    except OSError as exc:
        raise MpvError(f"Не удалось загрузить {library.name}: {exc}") from exc


def _bind(library: ctypes.CDLL) -> None:
    """Объявить сигнатуры. Без этого ctypes портит указатели на 64 битах."""
    library.mpv_create.restype = c_void_p
    library.mpv_create.argtypes = []

    library.mpv_initialize.restype = c_int
    library.mpv_initialize.argtypes = [c_void_p]

    library.mpv_terminate_destroy.restype = None
    library.mpv_terminate_destroy.argtypes = [c_void_p]

    library.mpv_set_option_string.restype = c_int
    library.mpv_set_option_string.argtypes = [c_void_p, c_char_p, c_char_p]

    library.mpv_set_property_string.restype = c_int
    library.mpv_set_property_string.argtypes = [c_void_p, c_char_p, c_char_p]
    # Строку возвращает сама библиотека и сама же обязана её освободить:
    # restype здесь c_void_p, а не c_char_p, иначе ctypes скопирует байты и
    # потеряет указатель, который нужно вернуть через mpv_free.
    library.mpv_get_property_string.restype = c_void_p
    library.mpv_get_property_string.argtypes = [c_void_p, c_char_p]
    library.mpv_free.restype = None
    library.mpv_free.argtypes = [c_void_p]

    library.mpv_set_property.restype = c_int
    library.mpv_set_property.argtypes = [c_void_p, c_char_p, c_int, c_void_p]

    library.mpv_get_property.restype = c_int
    library.mpv_get_property.argtypes = [c_void_p, c_char_p, c_int, c_void_p]

    library.mpv_command.restype = c_int
    library.mpv_command.argtypes = [c_void_p, ctypes.POINTER(c_char_p)]

    library.mpv_wait_event.restype = ctypes.POINTER(_MpvEvent)
    library.mpv_wait_event.argtypes = [c_void_p, c_double]

    library.mpv_request_log_messages.restype = c_int
    library.mpv_request_log_messages.argtypes = [c_void_p, c_char_p]

    library.mpv_error_string.restype = c_char_p
    library.mpv_error_string.argtypes = [c_int]

    library.mpv_client_api_version.restype = c_ulonglong
    library.mpv_client_api_version.argtypes = []


class MpvHandle:
    """Низкоуровневый доступ к одному экземпляру mpv."""

    def __init__(
        self, window_id: int | None = None, *, media_client: MediaClient | None = None,
        library_path: Path | None = None, **options: str,
    ) -> None:
        self._media_client = media_client
        self._library = _load_library() if library_path is None else _open_library(library_path)
        _bind(self._library)

        # Qt применяет системную локаль при создании QGuiApplication. libmpv,
        # напротив, требует десятичную точку и отказывается даже создавать
        # контекст, если LC_NUMERIC осталась, например, ru_RU.UTF-8. На
        # Windows это маскировала локаль C, а на SteamOS player-host получал
        # NULL от mpv_create ещё до открытия файла. Это отдельный процесс,
        # поэтому вернуть числовую локаль C безопасно для основного UI.
        locale.setlocale(locale.LC_NUMERIC, "C")
        handle = self._library.mpv_create()
        if not handle:
            raise MpvError("libmpv не смогла создать проигрыватель")
        self._handle: int | None = handle
        # terminal=no не должен лишать диагностики сетевых/декодерных
        # отказов. Забираем только warn/error через существующий журнал,
        # где SecretFilter удаляет секреты из адресов и сообщений.
        if self._library.mpv_request_log_messages(handle, b"warn") < 0:
            log.warning("mpv не включил сообщения диагностики")

        # Окно и прочие опции задаются до инициализации: часть из них
        # позже уже не действует.
        if window_id:
            self._option("wid", str(int(window_id)))
        stream_options = ({"sub-auto": "no", "audio-file-auto": "no", "cover-art-auto": "no"}
                          if media_client is not None else {})
        for name, value in {
            **BASE_OPTIONS, **OUTPUT_OPTIONS, **options, **SECURITY_OPTIONS, **stream_options,
        }.items():
            if sys.platform.startswith("linux") and name in {
                "ytdl", "osc", "auto-window-resize",
            }:
                # Поставляемая libmpv 0.35 собрана без Lua, а опция размера
                # появилась позже. Эти три параметра она отвергает ещё до
                # создания окна; размер задаётся отдельно командой GEOMETRY.
                continue
            try:
                self._option(name, value, required=name in SECURITY_OPTIONS or name in stream_options)
            except MpvError:
                self.close()
                raise

        code = self._library.mpv_initialize(handle)
        if code < 0:
            self.close()
            raise MpvError(f"Не удалось запустить проигрыватель: {self._describe(code)}")
        if media_client is not None:
            try:
                media_client.install(self._library, handle)
            except OSError as error:
                self.close()
                raise MpvError("Не удалось включить защищённый канал видео") from error

    # ------------------------------------------------------------ служебное

    @property
    def alive(self) -> bool:
        return self._handle is not None

    def _describe(self, code: int) -> str:
        text = self._library.mpv_error_string(code)
        return text.decode("utf-8", "replace") if text else f"код {code}"

    def _option(self, name: str, value: str, *, required: bool = False) -> None:
        if self._handle is None:
            return
        code = self._library.mpv_set_option_string(
            self._handle, name.encode("utf-8"), value.encode("utf-8")
        )
        if code < 0:
            # mpv builds without Lua/JavaScript have no script loader and no
            # corresponding option. Only this documented absence is harmless.
            if name == "load-scripts" and code == -5:
                return
            if required:
                raise MpvError(f"Проигрыватель не включил защиту {name}")
            log.warning("mpv не принял опцию %s=%s: %s", name, value, self._describe(code))

    def api_version(self) -> tuple[int, int]:
        raw = self._library.mpv_client_api_version()
        return (raw >> 16) & 0xFFFF, raw & 0xFFFF

    # ------------------------------------------------------------ свойства

    def _applied(self, name: str, value: object, code: int) -> None:
        """Записать отказ mpv. Молчаливый отказ здесь уже дорого стоил.

        `aid` и `sid` у mpv — «число либо auto/no», и числом двойной
        точности они не задаются: mpv отвечает отказом, а свойство
        остаётся прежним. Выбранная человеком озвучка не включалась
        вовсе, играла первая, и ни в одном журнале не было ни строчки.
        """
        if code < 0:
            log.warning("mpv не принял %s=%s: %s", name, value, self._describe(code))

    def set_text(self, name: str, value: str) -> None:
        if self._handle is None:
            return
        code = self._library.mpv_set_property_string(
            self._handle, name.encode("utf-8"), value.encode("utf-8")
        )
        self._applied(name, value, code)

    def set_number(self, name: str, value: float) -> None:
        if self._handle is None:
            return
        holder = c_double(float(value))
        code = self._library.mpv_set_property(
            self._handle, name.encode("utf-8"), MPV_FORMAT_DOUBLE, ctypes.byref(holder)
        )
        self._applied(name, value, code)

    def set_flag(self, name: str, value: bool) -> None:
        if self._handle is None:
            return
        holder = c_int(1 if value else 0)
        code = self._library.mpv_set_property(
            self._handle, name.encode("utf-8"), MPV_FORMAT_FLAG, ctypes.byref(holder)
        )
        self._applied(name, value, code)

    def text(self, name: str, default: str = "") -> str:
        """Строковое свойство mpv.

        Память под строку выделяет сама библиотека, поэтому её нужно вернуть
        через ``mpv_free``: без этого каждый опрос списка устройств вывода
        подтекал бы на несколько килобайт.
        """
        if self._handle is None:
            return default
        pointer = self._library.mpv_get_property_string(
            self._handle, name.encode("utf-8")
        )
        if not pointer:
            return default
        try:
            raw = ctypes.cast(pointer, c_char_p).value
            return raw.decode("utf-8", "replace") if raw else default
        finally:
            self._library.mpv_free(pointer)

    def number(self, name: str, default: float = 0.0) -> float:
        if self._handle is None:
            return default
        holder = c_double()
        code = self._library.mpv_get_property(
            self._handle, name.encode("utf-8"), MPV_FORMAT_DOUBLE, ctypes.byref(holder)
        )
        return holder.value if code >= 0 else default

    def flag(self, name: str, default: bool = False) -> bool:
        if self._handle is None:
            return default
        holder = c_int()
        code = self._library.mpv_get_property(
            self._handle, name.encode("utf-8"), MPV_FORMAT_FLAG, ctypes.byref(holder)
        )
        return bool(holder.value) if code >= 0 else default

    def integer(self, name: str, default: int = 0) -> int:
        if self._handle is None:
            return default
        holder = c_int64()
        code = self._library.mpv_get_property(
            self._handle, name.encode("utf-8"), MPV_FORMAT_INT64, ctypes.byref(holder)
        )
        return int(holder.value) if code >= 0 else default

    # ------------------------------------------------------------ команды

    def command(self, *arguments: str) -> bool:
        """Выполнить команду mpv. Аргументы передаются массивом строк."""
        if self._handle is None:
            return False

        encoded = [str(argument).encode("utf-8") for argument in arguments]
        array = (c_char_p * (len(encoded) + 1))(*encoded, None)

        code = self._library.mpv_command(self._handle, array)
        if code < 0:
            log.warning("mpv отклонил команду %s: %s", arguments[0], self._describe(code))
            return False
        return True

    def events(self) -> list[int]:
        """Забрать накопленные события, не блокируя поток Qt.

        Очередь libmpv конечна. Раньше приложение вообще её не читало:
        после долгого ролика она переполнялась, а надёжного признака
        ``FILE_LOADED`` у нас не было. Ограничение защищает цикл интерфейса
        и одновременно оставляет переполнение заметным в журнале.
        """
        if self._handle is None:
            return []

        result: list[int] = []
        for _ in range(MAX_EVENTS_PER_POLL):
            event = self._library.mpv_wait_event(self._handle, 0.0)
            if not event:
                break
            event_id = int(event.contents.event_id)
            if event_id == MPV_EVENT_NONE:
                break
            if event_id == MPV_EVENT_LOG_MESSAGE:
                if event.contents.data:
                    message = ctypes.cast(
                        event.contents.data, ctypes.POINTER(_MpvLogMessage)
                    ).contents
                    prefix = (message.prefix or b"").decode("utf-8", errors="replace")
                    level = (message.level or b"").decode("ascii", errors="replace")
                    text = (message.text or b"").decode("utf-8", errors="replace").rstrip()
                    log.log(
                        logging.ERROR if level in {"fatal", "error"} else logging.WARNING,
                        "mpv [%s]: %s", prefix, text,
                    )
                continue
            if event_id == MPV_EVENT_QUEUE_OVERFLOW:
                log.warning("Очередь событий mpv переполнилась")
            result.append(event_id)
        return result

    def close(self) -> None:
        if self._handle is None:
            return
        handle, self._handle = self._handle, None
        if self._media_client is not None:
            self._media_client.close()  # Wake native reads before waiting for mpv.
        self._library.mpv_terminate_destroy(handle)


class MpvPlayer(QObject):
    """Проигрыватель для совместного просмотра.

    Позиция, пауза, перемотка и скорость — то, что процесс проигрывателя
    транслирует сеансу по IPC; сам сеанс с этим классом не встречается.
    """

    # Состояние поменялось — для интерфейса.
    stateChanged = Signal()
    # Не удалось открыть источник: текст готов к показу.
    failed = Signal(str)
    # Главы открытого файла стали известны.
    chaptersChanged = Signal()

    def __init__(
        self,
        window_id: int | None = None,
        parent: QObject | None = None,
        *,
        media_client: MediaClient | None = None,
        library_path: Path | None = None,
        **options: str,
    ) -> None:
        super().__init__(parent)

        self._media_client = media_client
        self._mpv = MpvHandle(
            window_id, media_client=media_client, library_path=library_path, **options,
        )
        self._media_urls: list[str] = []
        self._position = 0.0
        self._position_sample_mono_ms = 0
        self._effective_speed = 1.0
        self._duration = 0.0
        self._paused = True
        self._loaded = False
        self._file_loaded = False
        self._text_subtitles = 0
        # Главы открытого файла. Читаются один раз, когда файл открыт.
        self._chapters: list[Chapter] = []
        self._seekable = False
        self._finished = False
        self._volume = 60
        # Какую дорожку субтитров показывать. До ответа человека — как
        # решает mpv: спрятать дорожку у того, кто её ждёт, хуже, чем
        # показать её тому, кто сейчас скажет «не надо».
        self._subtitle_track: int | None = None
        self._audio_track: int | None = None
        self._track_metadata: dict[tuple[str, int], str] = {}
        self._observed_tracks: dict[str, str | bool | int] = {}
        self._track_observations_left = 0
        self._buffering = False
        self._seeking = False
        self._cache_duration = 0.0
        self._cache_known = False
        self._cache_speed = 0.0
        self._seek_target = 0.0
        self._seek_started_at = 0.0
        self._load_started_at = 0.0
        self._load_failed = False

        major, minor = self._mpv.api_version()
        log.info("Проигрыватель запущен, версия API libmpv %s.%s", major, minor)

        self._poll = QTimer(self)
        self._poll.setInterval(POLL_INTERVAL_MS)
        self._poll.timeout.connect(self._refresh)

    # ------------------------------------------------------------ PlayerPort

    @property
    def position(self) -> float:
        return self._position

    @property
    def sample_mono_ms(self) -> int:
        """Когда libmpv действительно сообщил текущую позицию."""
        return self._position_sample_mono_ms

    @property
    def effective_speed(self) -> float:
        return self._effective_speed

    @property
    def paused(self) -> bool:
        return self._paused

    @property
    def ready(self) -> bool:
        """Файл открыт и позиция имеет смысл."""
        # У прямых трансляций длительность закономерно неизвестна (0), но
        # воспроизведение и синхронизация всё равно должны работать.
        return self._loaded

    @property
    def loading(self) -> bool:
        """Источник был запрошен и ещё не дошёл до ``FILE_LOADED``."""
        return bool(self._load_started_at) and not self._load_failed

    @property
    def finished(self) -> bool:
        """Ролик доигран до конца.

        Файл намеренно не закрывается (``keep-open``): иначе позиция
        обнулилась бы, и комната решила бы, что все перемотались в начало.
        Значит, конец нужно замечать отдельно.
        """
        return self._finished

    @property
    def buffering(self) -> bool:
        return self._buffering

    @property
    def seeking(self) -> bool:
        """Идёт ли перемотка прямо сейчас.

        Не только по флагу mpv: он поднимается не мгновенно, и в этот
        промежуток проигрыватель называет прежнее место как окончательное.
        Приложение считало от него следующий шаг «на десять секунд», и
        пять нажатий подряд отматывали на одно и то же место.
        """
        return self._seeking or self._waiting_for_seek()

    def _waiting_for_seek(self) -> bool:
        """Своя команда отправлена, а место ещё прежнее."""
        if not self._seek_started_at:
            return False
        if time.monotonic() - self._seek_started_at > SEEK_WAIT_SECONDS:
            return False
        return abs(self._position - self._seek_target) > SEEK_LANDED_SECONDS

    @property
    def seekable(self) -> bool:
        """Можно ли безопасно отправить перемотку прямо сейчас."""
        return self._loaded and self._seekable

    @property
    def cache_duration(self) -> float:
        return self._cache_duration

    @property
    def buffer_sample(self) -> BufferSample | None:
        if (
            not self._cache_known or not self._position_sample_mono_ms
            or not self.ready or self.seeking or self.paused
        ):
            return None
        return BufferSample(self._cache_duration, self._position_sample_mono_ms / 1_000)

    @property
    def cache_speed(self) -> float:
        return self._cache_speed

    def load(self, url: str, audio_url: str = "", start: float = 0.0,
             subtitles: list[str] | None = None) -> None:
        """Открыть источник. Звук отдельной дорожкой — через ``audio-file``.

        ``start`` — с какой секунды начать. Нужен после перезапуска
        проигрывателя: просмотр продолжается с того же места, а не с начала.
        """
        if not self._mpv.alive:
            return
        sidecars = [] if subtitles is None else subtitles
        if self._media_client is not None and (
            not self._media_client.accepts(url)
            or (bool(audio_url) and not self._media_client.accepts(audio_url))
            or not isinstance(sidecars, list) or len(sidecars) > 16
            or any(not self._media_client.accepts(item) for item in sidecars)
        ):
            log.warning("Проигрыватель отклонил источник вне частного канала")
            self.failed.emit("Источник видео не разрешён приложением")
            return
        self._media_urls = [url, *([audio_url] if audio_url else [])]

        # Прежний файл останавливаем до открытия нового: mpv меняет источник
        # асинхронно, и доклад о старом файле не должен прийти после команды
        # открыть новый.
        if self._loaded or self._load_started_at:
            self._mpv.command("stop")

        self._loaded = False
        self._file_loaded = False
        self._text_subtitles = 0
        self._chapters = []
        self._seekable = False
        self._finished = False
        self._duration = 0.0
        self._position = 0.0
        self._load_started_at = time.monotonic()
        self._load_failed = False
        # Выбор дорожек файловый, не вечный. Новый файл начинает с правил
        # mpv (`auto`), после LOAD родитель при необходимости пришлёт
        # явный ответ человека. Без сброса sid от прошлой серии выключал
        # автоматически найденный соседний .srt у следующей.
        self._subtitle_track = None
        self._audio_track = None
        self._track_metadata = {}
        self._observed_tracks = {}
        self._track_observations_left = 0
        self._mpv.set_text("sid", "auto")
        self._mpv.set_flag("sub-visibility", True)
        self._mpv.set_text("aid", "auto")

        # Опции файловые: задаются до загрузки и действуют на следующий файл.
        # Только свой loopback-шлюз может ждать фрагмент без socket timeout:
        # завершение/ошибку ему сообщает downloader. Для чужих URL сохраняем
        # штатный ограниченный таймер, чтобы зависший сервер не держал плеер.
        if self._media_client is None:
            self._mpv.set_text("network-timeout", "0" if _room_gateway_url(url) else "60")
        # Пустая строка в path-list у mpv означает файл с пустым именем.
        # Очищаем список явно, чтобы следующая серия не унаследовала звук;
        # append передаёт путь одним элементом, даже если в нём есть запятая.
        self._mpv.command("change-list", "audio-files", "clr", "")
        if audio_url:
            self._mpv.command("change-list", "audio-files", "append", audio_url)
        if self._media_client is not None:
            self._mpv.command("change-list", "sub-files", "clr", "")
            for subtitle in sidecars:
                self._mpv.command("change-list", "sub-files", "append", subtitle)
        self._mpv.set_text("start", f"{max(0.0, float(start)):.3f}")

        log.info("Проигрыватель открывает источник%s", " со звуком отдельно" if audio_url else "")
        self._mpv.command("loadfile", url, "replace")
        self._mpv.set_flag("pause", True)
        self._paused = True
        self._poll.start(POLL_INTERVAL_MS)
        self.stateChanged.emit()

    def unload(self) -> None:
        """Закрыть текущий файл и сбросить его состояние."""
        if self._mpv.alive:
            self._mpv.command("stop")
        self._media_urls = []
        self._loaded = False
        self._file_loaded = False
        self._text_subtitles = 0
        self._chapters = []
        self._seekable = False
        self._finished = False
        self._duration = 0.0
        self._position = 0.0
        self._paused = True
        self._buffering = False
        self._seeking = False
        self._cache_duration = 0.0
        self._cache_speed = 0.0
        self._load_started_at = 0.0
        self._poll.stop()
        self.stateChanged.emit()

    def set_paused(self, paused: bool) -> None:
        if not self._mpv.alive:
            return
        self._mpv.set_flag("pause", bool(paused))
        self._paused = bool(paused)
        log.info("Команда проигрывателю: %s", "пауза" if paused else "воспроизведение")
        self.stateChanged.emit()

    def seek(self, position: float, *, exact: bool = False) -> bool:
        """Перемотать. ``exact`` — попасть ровно, а не на ключевой кадр.

        Человеку, который тянет ленту, важнее мгновенный отклик: сетевой
        поток начинает с ближайшего ключевого кадра, и промах в пару
        секунд он же сам и поправит. На паузе точность бесплатна.

        А вот перемотке в комнате быстрая противопоказана — и команде, и
        коррекции. Ключевые кадры у ролика стоят через несколько секунд, и
        округление вниз ставит плеер раньше места, которое запомнила
        комната: расхождение остаётся, а картинка получает рывок — через
        шесть секунд после каждого нажатия хозяина.
        """
        if not self._mpv.alive or not self.seekable:
            log.info("Перемотка отложена: источник ещё не готов или не перематывается")
            return False
        target = max(0.0, float(position))
        mode = "absolute+exact" if exact or self._paused else "absolute+keyframes"
        self._seek_target = target
        self._seek_started_at = time.monotonic()
        log.info("Перемотка на %.1f с (%s)", target, "точная" if "exact" in mode else "быстрая")
        if not self._mpv.command("seek", f"{target:.3f}", mode):
            self._seek_started_at = 0.0
            return False
        return True

    def _log_seek_miss(self) -> None:
        """Перемотка не туда — записать всё, что объясняет почему.

        Такое бывает по нескольким причинам сразу: поток оказался
        неперематываемым, файл на сервере короче, чем думает комната, или
        скачанного просто не хватает и mpv упирается в край буфера. По
        одной строке «получено не то» их не различить, а повторить у себя
        удаётся не всегда — поэтому подробности пишем сразу.
        """
        log.warning(
            "Перемотка не достигла цели: запрошено %.1f, получено %.1f с. "
            "Длительность %.1f, конец скачанного %.1f с, запас %.1f с, "
            "перематываемость %s/%s, сеть %.2f МБ/с, %s",
            self._seek_target,
            self._position,
            self._duration,
            self._mpv.number("demuxer-cache-time", 0.0),
            self._cache_duration,
            self._mpv.flag("seekable", False),
            self._mpv.flag("partially-seekable", False),
            self._cache_speed / (1024 * 1024),
            "поток оборвался" if self._mpv.flag("eof-reached", False) else "поток жив",
        )

    def set_speed(self, speed: float) -> None:
        if not self._mpv.alive:
            return
        # За пределами этого диапазона звук становится неузнаваемым, а
        # синхронизация всё равно перейдёт на перемотку.
        selected = max(0.5, min(2.0, float(speed)))
        log.debug("Команда темпа libmpv: %.4f", selected)
        self._mpv.set_number("speed", selected)

    # ------------------------------------------------------------ прочее

    @property
    def duration(self) -> float:
        return self._duration

    @property
    def volume(self) -> int:
        return self._volume

    def set_volume(self, volume: int) -> None:
        self._volume = max(0, min(100, int(volume)))
        if self._mpv.alive:
            self._mpv.set_number("volume", self._volume)
        self.stateChanged.emit()

    @property
    def text_subtitles(self) -> int:
        """Сколько в файле текстовых дорожек субтитров.

        Посчитано при открытии файла (``_count_text_subtitles``). Свойство
        читается на каждом докладе состояния — пять раз в секунду, — а
        обход дорожек стоит по два обращения к libmpv на каждую: у
        сериального MKV это было полтора десятка синхронных вызовов в
        поток отрисовки mpv на каждый тик ради числа, которое не меняется.
        """
        return self._text_subtitles

    def _count_text_subtitles(self) -> int:
        """Пересчитать текстовые дорожки субтитров — при открытии файла.

        Спрашиваем сам mpv: он уже разобрал файл, и второй разбор через
        FFprobe стоил бы лишнего запуска процесса на каждый ролик.

        Картиночные (PGS, VobSub) не считаются — теми же правилами, что и
        при подготовке ролика для комнаты: вжечь их в кадр можно только
        пережав всё видео, а качество дороже. Про то, чего мы не умеем
        сделать дёшево, не спрашиваем.
        """
        if not self._mpv.alive:
            return 0
        total = int(self._mpv.number("track-list/count", 0))
        found = 0
        for index in range(min(total, MAX_TRACKS_LOOKED_AT)):
            if self._mpv.text(f"track-list/{index}/type") != "sub":
                continue
            codec = self._mpv.text(f"track-list/{index}/codec").strip().lower()
            if codec in playlist.TEXT_SUBTITLE_CODECS:
                found += 1
        return found

    @property
    def chapters(self) -> list[Chapter]:
        """Главы открытого файла по порядку. Пусто — глав нет или файл не открыт."""
        return list(self._chapters)

    def _read_chapters(self) -> list[Chapter]:
        """Главы открытого файла — у самого mpv, один раз при открытии.

        По одному свойству на главу, как и с дорожками: без разбора JSON,
        в который mpv превращает список целиком. Безымянная глава отвечает
        отказом на `title` — это пустое имя, а не ошибка.
        """
        if not self._mpv.alive:
            return []
        total = int(self._mpv.number("chapter-list/count", 0))
        return clean_chapters([
            {
                "start": self._mpv.number(f"chapter-list/{index}/time", -1.0),
                "title": self._mpv.text(f"chapter-list/{index}/title"),
            }
            for index in range(min(total, MAX_CHAPTERS))
        ])

    @property
    def subtitle_track(self) -> int | None:
        """Какую дорожку показываем. ``None`` — никакую."""
        return self._subtitle_track

    def set_subtitle_track(self, ordinal: int | None) -> None:
        """Показать дорожку по счёту. ``None`` — не показывать ничего.

        Номер считается с нуля среди всех дорожек субтитров файла — так
        же, как его понимает FFmpeg в `-map 0:s:N`. У mpv нумерация с
        единицы, отсюда и `+ 1`; порядок дорожек у них общий.

        Раньше выбор был из двух: показывать или нет. Какую из пяти
        дорожек показать, решал mpv, и человек с русским переводом внутри
        файла смотрел японские подписи.
        """
        self._subtitle_track = None if ordinal is None else max(0, int(ordinal))
        self._observed_tracks = {}
        self._track_observations_left = 4
        log.info("Дорожка субтитров: %s", "нет" if ordinal is None else ordinal)
        if self._mpv.alive:
            if self._subtitle_track is None:
                self._mpv.set_flag("sub-visibility", False)
            else:
                # Строкой, а не числом: `sid` у mpv — «номер либо auto/no»,
                # и число двойной точности он отвергает молча.
                self._mpv.set_text("sid", str(self._subtitle_track + 1))
                self._mpv.set_flag("sub-visibility", True)
        self.stateChanged.emit()

    @property
    def audio_track(self) -> int | None:
        """Какую звуковую дорожку играем. ``None`` — как решит mpv."""
        return self._audio_track

    def set_audio_track(self, ordinal: int | None) -> None:
        """Играть дорожку по счёту. ``None`` — не вмешиваться.

        Номер считается с нуля среди звуковых дорожек файла — так же, как
        его понимает FFmpeg в `-map 0:a:N`. У mpv нумерация с единицы,
        отсюда и `+ 1`; порядок дорожек у них общий.

        Пока выбора не было, дорожку выбирал mpv — по языку системы и по
        отметке «по умолчанию» в файле. У серии с оригиналом и дубляжом
        это давало японскую озвучку человеку, который её не просил.
        """
        self._audio_track = None if ordinal is None else max(0, int(ordinal))
        self._observed_tracks = {}
        self._track_observations_left = 4
        log.info("Звуковая дорожка: %s", "как решит mpv" if ordinal is None else ordinal)
        if self._mpv.alive and self._audio_track is not None:
            # Строкой по той же причине, что и `sid`.
            self._mpv.set_text("aid", str(self._audio_track + 1))
        self.stateChanged.emit()

    @property
    def observed_tracks(self) -> dict[str, str | bool | int]:
        """Cached actual selections; intent alone is never playback evidence."""
        return dict(self._observed_tracks)

    def _read_track_metadata(self) -> None:
        self._track_metadata = {}
        count = min(256, max(0, self._mpv.integer("track-list/count", 0)))
        for index in range(count):
            prefix = f"track-list/{index}/"
            kind = self._mpv.text(prefix + "type")
            if kind not in {"audio", "sub"}:
                continue
            identity = self._mpv.integer(prefix + "id", -1)
            if identity >= 0:
                self._track_metadata[kind, identity] = language(self._mpv.text(prefix + "lang")) or "und"

    def _observe_tracks(self) -> None:
        if not self._file_loaded or not self._track_observations_left:
            return
        self._track_observations_left -= 1
        audio_id = self._mpv.integer("aid", -1)
        subtitle_id = self._mpv.integer("sid", -1)
        subtitle_visible = self._mpv.flag("sub-visibility", True)
        audio = self._track_metadata.get(("audio", audio_id), "")
        subtitle = self._track_metadata.get(("sub", subtitle_id), "") if subtitle_visible else "off"
        audio_match = self._audio_track is not None and audio_id == self._audio_track + 1 and bool(audio)
        subtitle_match = (self._subtitle_track is not None and subtitle_id == self._subtitle_track + 1
                          and subtitle_visible and bool(subtitle))
        pending = ((self._audio_track is not None and not audio_match)
                   or (self._subtitle_track is not None and not subtitle_match))
        if pending:
            # A refused/delayed command remains unknown after the bounded
            # confirmation window, rather than attributing time to its intent.
            self._observed_tracks = {}
            return
        self._observed_tracks = {"schema": 1, "audio": audio, "subtitle": subtitle,
                                 "audio_explicit": bool(audio_match), "subtitle_explicit": bool(subtitle_match)}
        self._track_observations_left = 0

    def playing_track(self, kind: str) -> str:
        """Какую дорожку mpv играет прямо сейчас — как он сам её зовёт.

        ``kind`` — ``audio`` или ``sub``, как их называет сам mpv.
        Название, а не номер: человеку в журнале нужно имя. У дорожки без
        имени — а после перекладки в MP4 имени не остаётся — берётся её
        номер в списке.
        """
        count = int(self._mpv.number("track-list/count"))
        for index in range(count):
            if self._mpv.text(f"track-list/{index}/type") != kind:
                continue
            if self._mpv.flag(f"track-list/{index}/selected"):
                return self._mpv.text(f"track-list/{index}/title") or f"№{index}"
        return NOTHING_PLAYING

    def set_audio_device(self, device: str) -> None:
        """Куда выводить звук. Пустая строка — как решит система.

        ``auto`` — собственное значение mpv для устройства по умолчанию:
        при смене устройства в Windows звук уходит следом, и это то, чего
        пользователь ждёт, пока не выбрал что-то сам.
        """
        self._audio_device = device.strip() or "auto"
        if self._mpv.alive:
            self._mpv.set_text("audio-device", self._audio_device)

    def audio_devices(self) -> list[dict[str, str]]:
        """Устройства вывода глазами mpv: ``name`` и ``description``.

        Список берётся у самого mpv, а не у Windows: играет он, и имена
        устройств у него свои. Спрашивать имеет смысл только у живого
        процесса — до его создания список пуст.
        """
        if not self._mpv.alive:
            return []

        # libmpv 0.35 перебирает здесь все собранные AO, даже если `ao`
        # закреплён за PulseAudio. В старой Linux-сборке это всё равно
        # инициализировало упакованный PipeWire и падало внутри несовместимых
        # SPA-модулей SteamOS. Новые сборки идут без PipeWire, но пропуск
        # запроса оставляем и для обновившихся поверх старой AppImage: список
        # устройств не стоит процесса проигрывателя. Системное устройство и
        # регулировка громкости доступны без перечисления.
        if sys.platform.startswith("linux"):
            return []

        raw = self._mpv.text("audio-device-list")
        try:
            found = json.loads(raw) if raw else []
        except ValueError:
            log.warning("mpv вернул нечитаемый список устройств вывода")
            return []

        return ipc.clean_audio_devices(found)

    def set_geometry_option(self, specification: str) -> None:
        """Положение и размер собственного окна mpv, вида ``640x360+100+50``.

        Нужно там, где окно создаёт сам mpv, а не приложение.
        """
        self._mpv.set_text("geometry", specification)

    def set_window(self, window_id: int) -> None:
        """Перенести вывод в другое окно.

        Работает только до первой загрузки: mpv привязывается к окну при
        инициализации, поэтому окно создаётся раньше проигрывателя.
        """
        self._mpv.set_text("wid", str(int(window_id)))

    def shutdown(self) -> None:
        self._poll.stop()
        self._mpv.close()

    # ------------------------------------------------------------ опрос

    def _refresh(self) -> None:
        if not self._mpv.alive:
            return

        events = self._mpv.events()
        if MPV_EVENT_FILE_LOADED in events:
            self._file_loaded = True
            self._read_track_metadata()
            self._track_observations_left = 4
            # Дорожки файла известны с этого момента и до следующего load:
            # считаем один раз здесь, а не при каждом докладе состояния.
            self._text_subtitles = self._count_text_subtitles()
            self._chapters = self._read_chapters()
            if self._chapters:
                log.info("Глав в файле: %s", len(self._chapters))
            self.chaptersChanged.emit()
            # Что вышло из выбора, знает только сам mpv: номер он может и
            # не принять, ответив отказом. Раньше журнал об этом молчал, и
            # жалобу «играет не та дорожка» приходилось воспроизводить
            # руками на файле пользователя.
            log.info("Файл открыт, играют дорожки: звук %s, субтитры %s",
                     self.playing_track("audio"), self.playing_track("sub"))

        self._observe_tracks()

        duration = self._mpv.number("duration", 0.0)
        position = self._mpv.number("time-pos", 0.0)
        # Тестовый источник времени может предоставлять только monotonic();
        # в обычном процессе monotonic_ns() сохраняет точность измерения.
        sampled_at = (
            time.monotonic_ns() // 1_000_000
            if hasattr(time, "monotonic_ns") else int(time.monotonic() * 1_000)
        )
        effective_speed = self._mpv.number("speed", 1.0)
        paused = self._mpv.flag("pause", True)
        buffering = self._mpv.flag("paused-for-cache", False)
        seeking = self._mpv.flag("seeking", False)
        cache_duration = self._mpv.number("demuxer-cache-duration", float("nan"))
        cache_speed = float(self._mpv.integer("cache-speed", 0))

        was_ready = self.ready
        was_finished = self._finished
        was_buffering = self._buffering
        was_seeking = self._seeking
        was_seekable = self._seekable

        self._duration = duration
        self._position = position
        self._position_sample_mono_ms = sampled_at
        if abs(effective_speed - self._effective_speed) >= 0.0001:
            log.debug(
                "Наблюдаемый темп libmpv: %.4f, метка позиции %s мс",
                effective_speed, sampled_at,
            )
        self._effective_speed = max(0.5, min(2.0, effective_speed))
        self._paused = paused
        self._loaded = self._file_loaded and not self._mpv.flag("idle-active", True)
        self._seekable = self._loaded and (
            self._mpv.flag("seekable", False)
            or self._mpv.flag("partially-seekable", False)
        )
        self._finished = self._mpv.flag("eof-reached", False)
        if self._media_client is not None and self._media_urls:
            failed = any(self._media_client.source_failed(url) for url in self._media_urls)
            self._finished = (self._finished and not failed
                              and self._media_client.source_reached_eof(self._media_urls[0]))
            if failed and not self._load_failed:
                self._load_failed = True
                self._load_started_at = 0.0
                self._loaded = False
                self._mpv.command("stop")
                self.failed.emit("Чтение выбранного видео прервано")
        self._buffering = buffering
        self._seeking = seeking
        self._cache_known = math.isfinite(cache_duration) and cache_duration >= 0
        self._cache_duration = cache_duration if self._cache_known else 0.0
        self._cache_speed = max(0.0, cache_speed)

        if self._loaded:
            self._load_started_at = 0.0
        elif (
            self._load_started_at
            and not self._load_failed
            and time.monotonic() - self._load_started_at > LOAD_TIMEOUT_SECONDS
        ):
            self._load_failed = True
            self._load_started_at = 0.0
            log.error("Источник не открылся за %.0f с", LOAD_TIMEOUT_SECONDS)
            # Срок — предохранитель от зависшего открытия, и отказ обязан быть
            # окончательным: без `stop` mpv дооткрывал файл, и фильм шёл из
            # окна, которое уже спрятали со словами «не открылось».
            self._mpv.command("stop")
            self.failed.emit("Видео не открылось за минуту. Проверьте ссылку и соединение.")

        if self._buffering != was_buffering:
            if self._buffering:
                log.info(
                    "Буферизация началась на %.1f с: запас %.1f с, сеть %.1f МБ/с",
                    self._position,
                    self._cache_duration,
                    self._cache_speed / (1024 * 1024),
                )
            else:
                log.info(
                    "Буферизация закончилась: запас %.1f с, сеть %.1f МБ/с",
                    self._cache_duration,
                    self._cache_speed / (1024 * 1024),
                )

        if was_seeking and not self._seeking and self._seek_started_at:
            elapsed = time.monotonic() - self._seek_started_at
            log.info(
                "Перемотка завершена за %.2f с: запрошено %.1f, получено %.1f с",
                elapsed,
                self._seek_target,
                self._position,
            )
            if abs(self._position - self._seek_target) > SEEK_MISS_SECONDS:
                self._log_seek_miss()
            self._seek_started_at = 0.0

        if (
            self.ready != was_ready
            or self._finished != was_finished
            or self._buffering != was_buffering
            or self._seeking != was_seeking
            or self._seekable != was_seekable
        ):
            self.stateChanged.emit()


def library_version() -> str:
    """Версия libmpv или пустая строка, если её нет."""
    try:
        library = _load_library()
        _bind(library)
        raw = library.mpv_client_api_version()
    except MpvError:
        return ""
    return f"{(raw >> 16) & 0xFFFF}.{raw & 0xFFFF}"


def library_location() -> Path | None:
    return components.mpv_library_path()
