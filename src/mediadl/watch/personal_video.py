"""Подготовка и отправка личного видео участника комнаты.

Шаги разделены намеренно. Пережимает файл участник **заранее**, пока идёт
предыдущий ролик: это долго и упирается в его процессор. Отправляет —
позже, когда сервер сообщит, что место освободилось. Слепить их в один
вызов не получится: между ними может пройти час ожидания.

Поэтому здесь три отдельных действия и ни одного цикла ожидания:

* :meth:`PersonalVideoPublisher.ask_limits` — сколько сервер готов принять
  сейчас и каким файл может быть в принципе;
* :meth:`PersonalVideoPublisher.prepare` — пережать под потолок. Найдя в
  ролике субтитры без ответа человека, она останавливается и просит
  спросить: решать за него нельзя, а спрашивать после часа пережатия
  поздно;
* :meth:`PersonalVideoPublisher.send` — отправить готовое.

Когда повторять и что показывать пользователю, решает
:mod:`mediadl.watch.upload_queue`. Сеть обслуживает Qt, пережатие уходит в
рабочий поток — интерфейс не блокируется ни на одной стадии.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import shutil
import sys
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Final
from urllib.parse import quote, urlsplit, urlunsplit

from PySide6.QtCore import (
    QByteArray,
    QFile,
    QIODevice,
    QObject,
    QRunnable,
    Qt,
    QThreadPool,
    QTimer,
    QUrl,
    QUrlQuery,
    Signal,
    Slot,
)
from PySide6.QtNetwork import QNetworkReply, QNetworkRequest

from mediadl.downloader.exceptions import ErrorCode, error_info
from mediadl.media.converter import room_encode_arguments, room_remux_arguments
from mediadl.media.ffmpeg_service import FFmpegService, short_ffmpeg_error
from mediadl.media.ffprobe_service import FFprobeService
from mediadl.media.hardware_encoder import CPU_FALLBACK_NOTE, detector_for
from mediadl.services import cleanup
from mediadl.services.qt_network import Http1NetworkAccessManager as QNetworkAccessManager
from mediadl.utils import paths, processes
from mediadl.utils.bitrate import bytes_for, kbps_for, seconds_for
from mediadl.utils.formatting import format_bitrate, format_duration, format_size
from mediadl.watch import local_copy, playlist, protocol, qt_pinning, servers

log = logging.getLogger(__name__)

# Каталог подготовки живёт в общем temp со своим префиксом: по нему уборка
# при старте отличает заготовки от частей загрузок, которые ждут
# возобновления и которые трогать нельзя.
UPLOAD_DIR_PREFIX = "watch-upload-"

# Что человек видит, пока его файл пережимается у него же. Слова одни и
# для полосы подготовки, и для доклада очереди: разойдись они — и на
# экране рядом окажутся две разные строки про одно и то же.
PREPARING_STAGE = "Подготовка видео на этом компьютере"

def sweep_upload_leftovers() -> int:
    """Убрать заготовки личного видео от прошлого запуска. Возвращает счёт.

    Пережатый ролик весит до гигабайт, а после падения приложения каталог
    ждал бы суточной уборки temp. Рядом в том же temp лежат части
    незавершённых загрузок — их отделяет приставка в имени.

    Что считать своим — в `cleanup.sweep_foreign`, общем с уборкой копий.
    """
    removed = cleanup.sweep_foreign(paths.temp_root(), prefix=UPLOAD_DIR_PREFIX)
    if removed:
        log.info("Убрано заготовок личного видео от прошлого запуска: %s", removed)
    return removed


def own_preparations() -> list[str]:
    """Имена заготовок этого запуска — их уборка трогать не должна.

    Заготовка живёт долго: фильм пережимается минутами, а потом ждёт места
    на сервере, и между этим может пройти час. «Очистить кеш» сносило её
    вместе с временными файлами, и отправка падала на «Не удалось открыть
    подготовленный файл» — при том что человек всего лишь освобождал
    место, которое эта же заготовка и занимала.
    """
    root = paths.temp_root()
    if not root.is_dir():
        return []
    return [entry.name for entry in root.iterdir() if cleanup.is_own(entry, UPLOAD_DIR_PREFIX)]


DIRECT_SUFFIXES = protocol.PERSONAL_VIDEO_SUFFIXES


def carried_subtitles(probe: object) -> list:
    """Дорожки субтитров, которые доедут до комнаты текстом."""
    tracks = getattr(probe, "subtitles", None) or []
    return [
        track for track in tracks
        if str(getattr(track, "codec", "")).strip().lower()
        in playlist.TEXT_SUBTITLE_CODECS
    ]


# Прямо отдаём только предсказуемо лёгкий для декодирования профиль. mpv
# умеет заметно больше, но AV1/HEVC/VP9 и многоканальный звук на слабых ПК
# способны зависать именно во время совместного просмотра. Всё остальное
# заранее нормализуется в H.264/AAC до 1080p30 (1440p30 по разрешению
# пользователя) на компьютере владельца.
DIRECT_VIDEO_CODECS = frozenset({"h264"})
DIRECT_AUDIO_CODECS = frozenset({"aac", "mp3"})
DIRECT_PIXEL_FORMATS = frozenset({"yuv420p"})

# Насколько плотно занимаем потолок. Запас нужен на перелёт кодировщика:
# он держит средний битрейт, но на сложных сценах уходит выше.
#
# Второго запаса — «оставить место следующему ролику» — здесь больше нет.
# Он появился, когда сервер делил потолок пополам под два файла разом, и
# после того, как деление убрали, вычитался дважды: сервер отдавал долю
# целиком, а ролик всё равно жался в половину. Стодесятиминутный фильм
# из-за этого ехал в 854×480 вместо 960×540 при том же потолке.
#
# Место следующему освобождает не качество, а очередь: он грузится в
# остаток, если влез, и ждёт досмотра, если нет. Качество ролика важнее
# мгновенного перехода.
TARGET_FILL = 0.95

# Лестница разрешений и ориентиры ВИДЕОбитрейта. Это не потолки качества:
# если исходный битрейт помещается, сохраняем его, даже если он выше.
QUALITY_LADDER: Final[tuple[tuple[int, int, int], ...]] = (
    (2560, 1440, 8000),
    (1920, 1080, 4500),
    (1280, 720, 2500),
    (960, 540, 1500),
    (854, 480, 850),
)


MIN_VIDEO_BITRATE_KBPS = 250
# QNetworkRequest по умолчанию ждёт бесконечно. Это inactivity timeout Qt:
# отсчёт начинается заново, пока реально передаются байты, поэтому медленный,
# но живой upload не обрывается, а переставший читать/отвечать сервер — да.
HTTP_IDLE_TIMEOUT_MS = 30_000
HTTP_REPLY_TIMEOUT_MS = 30_000
MAX_HTTP_REPLY_BYTES = 64 * 1024


def watch_http_url(websocket_url: str, endpoint: str) -> str:
    """Построить HTTP endpoint рядом с ``.../ws`` сервера комнат."""
    parts = urlsplit(websocket_url.strip())
    scheme = {"ws": "http", "wss": "https"}.get(parts.scheme.lower(), "")
    if not scheme or not parts.netloc:
        return ""
    base_path = parts.path.rstrip("/")
    if base_path.endswith("/ws"):
        base_path = base_path[:-3]
    path = f"{base_path}/{endpoint.lstrip('/')}"
    return urlunsplit((scheme, parts.netloc, path, "", ""))


def limits_of(payload: dict) -> tuple[int, int, str]:
    """Ответ сервера о месте: сколько примет сейчас, потолок и причина ожидания.

    Причину сервер называет всегда, и без неё ответ негоден: подставить
    «нет места» самим значило бы снова показать его рядом с десятью
    свободными гигабайтами.
    """
    waits = str(payload.get("waits") or "")
    if waits not in protocol.ITEM_WAITS:
        raise ValueError("Сервер комнат прислал неполный ответ о месте.")
    return (
        protocol.clean_count(payload.get("max_bytes")),
        protocol.clean_count(payload.get("ceiling")),
        waits,
    )


# Что делать с файлом перед отправкой.
KEEP_AS_IS = "as-is"    # отдать как есть: он и так совместим и скромен
REMUX = "remux"         # переложить: видео скопировать, лишнее убрать
ENCODE = "encode"       # пережать: не влезает или несовместим сам кадр


def choose_treatment(
    *,
    size: int,
    ceiling: int,
    sensible_bytes: int,
    direct_container: bool,
    direct_dimensions: bool,
    direct_frame_rate: bool,
    direct_video: bool,
    direct_audio: bool,
) -> str:
    """«Как есть», «переложить» или «пережать».

    Баланс такой: ролику, который влезает на сервер и уже сжат
    совместимым видео, качество не трогаем вовсе. «Переложить» —
    скопировать видеодорожку как есть, убрать лишнее (вторые дорожки,
    субтитры, шрифты) и привести звук и контейнер к совместимым:
    секунды работы вместо минут кодирования и ни одного потерянного
    пикселя. Раньше упитанный WEB-DL с шестиканальным E-AC-3
    перекодировался целиком — три минуты работы процессора и заметно
    худшая картинка только из-за звуковой дорожки.

    Пережатие остаётся тому, что на сервер не влезает или несовместимо
    самим кадром (HEVC/AV1, выше выбранного потолка, больше 30 кадров): его
    копированием не спасти.
    """
    if size > ceiling:
        return ENCODE
    if not (direct_video and direct_dimensions and direct_frame_rate):
        return ENCODE
    if direct_container and direct_audio and size <= sensible_bytes * 1.1:
        return KEEP_AS_IS
    return REMUX


def bitrate_split(
    total_kbps: int, *, has_audio: bool, source_audio_kbps: int | None = None,
) -> tuple[int, int]:
    """Поделить общий битрейт на видео и звук: (видео, звук) в кбит/с.

    Одно правило на подготовку ролика и на таблицу качества в checks:
    таблица переписала его у себя и отстала на ветке «немое видео».
    Сначала сохраняем исходный звук. Урезаем его лишь когда иначе видео
    не достаётся даже минимального бюджета. Не повышаем низкий битрейт.
    """
    desired = max(1, source_audio_kbps or 192)
    rates = sorted({desired, *(rate for rate in (192, 160, 128, 96) if rate < desired)}, reverse=True)
    audio_kbps = next(
        (rate for rate in rates if total_kbps - rate - 24 >= MIN_VIDEO_BITRATE_KBPS),
        rates[-1],
    ) if has_audio else 0
    return total_kbps - audio_kbps - 24, audio_kbps


def choose_quality(duration: float, ceiling: int) -> tuple[int, int, int]:
    """Оценка без сведений об исходнике: кадр и размер из общего планировщика."""
    plan = _quality_budget(duration, ceiling, has_audio=True)
    return plan.width, plan.height, plan.target_bytes


class RoomTooSmallError(ValueError):
    """Ролик не влезет в комнату даже в 480p. Текст — для человека, с числами."""


@dataclass(frozen=True)
class EncodePlan:
    """Что заказать кодировщику: кадр, битрейты и размер, к которому он целится."""

    width: int
    height: int
    video_kbps: int
    audio_kbps: int
    target_bytes: int


def floor_total_kbps(*, has_audio: bool) -> int:
    """Наименьший общий битрейт, при котором картинке достаётся её минимум."""
    total = MIN_VIDEO_BITRATE_KBPS
    while bitrate_split(total, has_audio=has_audio)[0] < MIN_VIDEO_BITRATE_KBPS:
        total += 1
    return total


def room_needed(duration: float, *, has_audio: bool) -> int:
    """Потолок, начиная с которого ролик такой длины влезает в 480p, байт.

    С тем же запасом на перелёт кодировщика, что и при пережатии: назвать
    человеку число, при котором ролик всё равно не влезет, — обмануть.
    """
    duration = max(0.001, duration)
    floor = floor_total_kbps(has_audio=has_audio)
    return int(bytes_for(floor, duration) / TARGET_FILL) + 1


def fits_within(ceiling: int, *, has_audio: bool) -> float:
    """Самый длинный ролик, который ещё влезает в потолок в 480p, секунд."""
    floor = floor_total_kbps(has_audio=has_audio)
    return float(int(seconds_for(max(0, ceiling) * TARGET_FILL, floor)))


def _quality_budget(
    duration: float, ceiling: int, *, has_audio: bool,
    source_video_kbps: int | None = None, source_audio_kbps: int | None = None,
    source_width: int = 0, source_height: int = 0, allow_1440p: bool = False,
) -> EncodePlan:
    """Сначала бюджет звука и видео, затем подходящий этому бюджету кадр."""
    duration = max(0.001, duration)
    limit = max(1, int(ceiling * TARGET_FILL))
    total = kbps_for(limit, duration)
    available_video, audio = bitrate_split(total, has_audio=has_audio, source_audio_kbps=source_audio_kbps)
    desired_video = max(1, source_video_kbps or (8000 if allow_1440p else 4500))
    video = min(desired_video, available_video)
    longest, shortest = max(source_width, source_height), min(source_width, source_height)
    ladder = [step for step in QUALITY_LADDER if step[1] <= (1440 if allow_1440p else 1080)]
    width, height, _rate = ladder[-1]
    for candidate_w, candidate_h, rate in ladder:
        # Низкобитрейтный исходник не увеличиваем и не уменьшаем только
        # потому, что его автор добился лучшего сжатия, чем наш ориентир.
        if source_video_kbps and longest > 0 and shortest > 0:
            ratio = min(1.0, candidate_w * candidate_h / (longest * shortest))
            rate = min(rate, max(1, int(source_video_kbps * ratio)))
        if video >= rate:
            width, height = candidate_w, candidate_h
            break
    target = min(limit, max(1, bytes_for(max(1, video + audio + 24), duration)))
    return EncodePlan(width, height, video, audio, target)


def plan_encode(
    duration: float, ceiling: int, *, has_audio: bool,
    source_video_kbps: int | None = None, source_audio_kbps: int | None = None,
    source_width: int = 0, source_height: int = 0, allow_1440p: bool = False,
) -> EncodePlan:
    """Ступень лестницы и битрейты под потолок — или отказ ``RoomTooSmallError``.

    Ниже 480p не опускаемся: это последняя ступень, на которой ролик ещё
    смотрят на общем экране, а 360p с квадратами — уже не просмотр. Не
    влез в 480p даже при минимальном битрейте — честный отказ с числами:
    какая комната ролику нужна, какая есть и какой длины ролик влез бы.

    Одно место на этот отказ: его читают подготовка перед пережатием и
    таблица качества в ``checks`` — своя копия порога у таблицы отстала бы
    на первой же правке.
    """
    duration = max(0.001, duration)
    plan = _quality_budget(
        duration, ceiling, has_audio=has_audio, source_video_kbps=source_video_kbps,
        source_audio_kbps=source_audio_kbps, source_width=source_width,
        source_height=source_height, allow_1440p=allow_1440p,
    )
    if plan.video_kbps >= min(MIN_VIDEO_BITRATE_KBPS, source_video_kbps or MIN_VIDEO_BITRATE_KBPS):
        return plan
    raise RoomTooSmallError(
        f"Ролик идёт {format_duration(duration)}: даже в {QUALITY_LADDER[-1][1]}p ему "
        f"нужна комната от {format_size(room_needed(duration, has_audio=has_audio))}, "
        f"а эта принимает {format_size(ceiling)}. Выберите ролик короче "
        f"{format_duration(fits_within(ceiling, has_audio=has_audio))} или попросите "
        "хозяина сервера увеличить комнату."
    )




class _PrepareSignals(QObject):
    progress = Signal(float, str)
    finished = Signal(str, bool)
    failed = Signal(str)
    terminated = Signal()


class _DigestSignals(QObject):
    """Ответ рабочего подсчёта SHA-256 перед отправкой."""

    finished = Signal(str, object)
    failed = Signal(str)
    terminated = Signal()


class _DigestWorker(QRunnable):
    """Посчитать контрольную сумму без остановки интерфейса."""

    def __init__(
        self, source: Path, *, digest: str = "", stamp: int | None = None, size: int = 0,
    ) -> None:
        super().__init__()
        self.setAutoDelete(True)
        self.source = source
        self.cancelled = threading.Event()
        self.signals = _DigestSignals()
        self.digest, self.stamp, self.size = digest, stamp, size

    def cancel(self) -> None:
        self.cancelled.set()

    def run(self) -> None:
        started = time.monotonic()
        log.info("Проверка SHA-256 перед отправкой: %s", self.source.name)
        try:
            digest = hashlib.sha256()
            with self.source.open("rb") as file:
                before = os.fstat(file.fileno())
                if self.digest and (self.stamp, self.size) == (before.st_mtime_ns, before.st_size):
                    if not self.cancelled.is_set():
                        self.signals.finished.emit(self.digest, self.stamp)
                    return
                while not self.cancelled.is_set():
                    chunk = file.read(protocol.UPLOAD_PIECE_BYTES)
                    if not chunk:
                        break
                    digest.update(chunk)
                after = os.fstat(file.fileno())
            if (before.st_mtime_ns, before.st_size) != (after.st_mtime_ns, after.st_size):
                raise ValueError("Подготовленный файл изменился во время проверки.")
            if not self.cancelled.is_set():
                self.stamp, self.size = after.st_mtime_ns, after.st_size
                if self.size <= 0:
                    raise ValueError("Подготовленное видео оказалось пустым.")
                log.info("Проверка SHA-256 завершена за %.2f с: %s",
                         time.monotonic() - started, self.source.name)
                self.signals.finished.emit(digest.hexdigest(), self.stamp)
        except Exception:
            if not self.cancelled.is_set():
                log.exception("Подготовленный файл не прошёл проверку перед отправкой")
                self.signals.failed.emit("Не удалось прочитать подготовленное видео.")
        finally:
            self.signals.terminated.emit()


class _PrepareWorker(QRunnable):
    def __init__(
        self,
        source: Path,
        ceiling: int,
        ffmpeg_path: Path | None,
        ffprobe_path: Path | None,
        subtitle_track: int | None = None,
        audio_track: int | None = None,
        hardware: str = "auto",
        allow_1440p: bool = False,
    ) -> None:
        super().__init__()
        # Какой кодировщик просить — настройка «аппаратное ускорение», та же,
        # что у конвертера. Детектор — тот же на путь к FFmpeg; заменяется в
        # тестах.
        self.hardware = hardware
        self.allow_1440p = allow_1440p
        self.detector = detector_for(ffmpeg_path)
        # QThreadPool должен освободить C++ QRunnable после run(). Publisher
        # держит Python-ссылку, пока работа активна, поэтому прежний
        # setAutoDelete(False) не давал полезной защиты и оставлял каждый
        # завершённый worker навсегда зарегистрированным внутри пула.
        self.setAutoDelete(True)
        self.source = source
        self.ceiling = ceiling
        # Какие дорожки везти в комнату. Номер считается среди дорожек
        # своего рода — так его понимают и FFmpeg в `-map 0:s:N` и
        # `-map 0:a:N`, и mpv в `sid` и `aid`.
        #
        # У субтитров ``None`` — «никаких», это законный выбор. У звука —
        # «не спрашивали»: молчащий ролик комнате не нужен.
        self.subtitle_track = subtitle_track
        self.audio_track = audio_track
        self.ffmpeg = FFmpegService(ffmpeg_path)
        self.ffprobe = FFprobeService(ffprobe_path, flat_media=True)
        self.signals = _PrepareSignals()
        self.cancelled = threading.Event()
        self._codec_temp_dir = paths.temp_root() / cleanup.own_name(UPLOAD_DIR_PREFIX)
        self.temp_dir = self._codec_temp_dir
        self.output = self.temp_dir / f"{source.stem[:120] or 'video'}.mp4"
        self.size = 0

    def cancel(self) -> None:
        self.cancelled.set()
        # terminate() достаточно отправить здесь; ждать процесс должен этот
        # worker, иначе выход из комнаты способен заморозить UI на 5 секунд.
        self.ffmpeg.request_cancel()

    @property
    def _carries_subtitles(self) -> bool:
        """Везём ли дорожку вообще."""
        return self.subtitle_track is not None

    def _subtitle_map(self) -> str:
        """Какую дорожку взять у FFmpeg. Вопрос — «нет такой, и ладно»."""
        return f"0:s:{self.subtitle_track}?"

    def _audio_map(self) -> str:
        """Какую звуковую дорожку везти. Не спрашивали — первую, как раньше.

        Везём ровно одну: в комнате у всех один файл, и выбор дорожки в
        нём — это выбор того, кто его принёс. Второй способ решать то же
        самое (у каждого свой mpv) давал разным людям разную озвучку.
        """
        number = 0 if self.audio_track is None else self.audio_track
        return f"0:a:{number}?"

    def _matches_choice(self, probe: object) -> bool:
        """Совпадает ли то, что в файле, с тем, что человек выбрал.

        Отдать файл как есть можно, только когда в нём ровно те дорожки,
        о которых договорились. Лишняя уедет в комнату вместе с видео, и
        все услышат и увидят не то — а «то» человек уже выбрал.

        Про звук могли не спрашивать: у ролика, скачанного по ссылке,
        выбора не было. Тогда и требовать нечего — как было до вопроса.
        """
        inside = list(getattr(probe, "subtitles", None) or [])
        if self.subtitle_track is None:
            subtitles_fit = not inside
        else:
            subtitles_fit = len(inside) == 1 and self.subtitle_track == 0

        sound = list(getattr(probe, "audio_streams", None) or [])
        audio_fits = self.audio_track is None or (
            len(sound) == 1 and self.audio_track == 0
        )
        return subtitles_fit and audio_fits

    def _raise_if_cancelled(self) -> None:
        if self.cancelled.is_set():
            raise _PreparationCancelledError

    def _ready(self, path: Path, temporary: bool) -> None:
        self.size = path.stat().st_size
        self.signals.finished.emit(str(path), temporary)

    def run(self) -> None:
        started = time.monotonic()
        separate_codec_stage = False
        log.info("Начата подготовка видео: %s; потолок=%s байт; ускорение=%s",
                 self.source.name, self.ceiling, self.hardware)
        try:
            self._raise_if_cancelled()
            if not self.source.is_file():
                raise ValueError("Выбранный файл больше не существует.")
            if self.ceiling <= 0:
                raise ValueError("Сервер не принимает личные видео.")

            size = self.source.stat().st_size
            direct_container = self.source.suffix.lower() in DIRECT_SUFFIXES
            # Размер не доказывает, что файл лёгкий для воспроизведения:
            # минутный AV1/4K60 может занимать меньше 16 MiB. Поэтому FFprobe
            # обязателен даже для маленького файла; он работает в этом worker
            # и не блокирует UI.
            if not self.ffprobe.available:
                raise ValueError(
                    "Не удалось проверить параметры видео: FFprobe не найден. "
                    "Переустановите приложение с медиакомпонентами."
                )

            self._raise_if_cancelled()
            probe = self.ffprobe.probe(self.source, stop=self.cancelled)
            log.info("Анализ видео завершён за %.2f с: %s",
                     time.monotonic() - started, self.source.name)
            self._raise_if_cancelled()
            if probe is None or not probe.has_video or probe.duration <= 0:
                raise ValueError("Не удалось распознать выбранное видео.")

            video = probe.video
            assert video is not None
            longest = max(video.width or 0, video.height or 0)
            shortest = min(video.width or 0, video.height or 0)
            if longest > 1280 or shortest > 720:
                sensible_kbps = 4700  # Full HD H.264 + AAC
            elif longest > 854 or shortest > 480:
                sensible_kbps = 2600  # 720p
            else:
                sensible_kbps = 1300  # 480p и меньше
            sensible_bytes = bytes_for(sensible_kbps, probe.duration)
            direct_dimensions = (
                longest > 0 and shortest > 0
                and longest <= (2560 if self.allow_1440p else 1920)
                and shortest <= (1440 if self.allow_1440p else 1080)
            )
            direct_frame_rate = video.fps is not None and 0 < video.fps <= 30.0
            direct_video = (
                video.codec.strip().lower() in DIRECT_VIDEO_CODECS
                and video.pixel_format.strip().lower() in DIRECT_PIXEL_FORMATS
                and not video.is_hdr
            )
            audio_tracks = probe.audio_streams
            if self.audio_track is not None and not 0 <= self.audio_track < len(audio_tracks):
                raise ValueError("Выбранной звуковой дорожки больше нет в файле. Выберите звук заново.")
            audio = audio_tracks[self.audio_track or 0] if audio_tracks else None
            direct_audio = audio is None or (
                audio.codec.strip().lower() in DIRECT_AUDIO_CODECS
                and audio.channels is not None
                and 0 < audio.channels <= 2
            )
            treatment = choose_treatment(
                size=size,
                ceiling=self.ceiling,
                sensible_bytes=sensible_bytes,
                direct_container=direct_container,
                direct_dimensions=direct_dimensions,
                direct_frame_rate=direct_frame_rate,
                direct_video=direct_video,
                direct_audio=direct_audio,
            )
            if treatment == KEEP_AS_IS and not self._matches_choice(probe):
                # В файле не то, о чём договорились: лишние дорожки или не
                # та выбрана. Перекладываем контейнер без единого
                # пережатого кадра — это секунды, зато в комнату уедет
                # ровно то, что человек выбрал.
                treatment = REMUX

            log.info(
                "План подготовки %s: режим=%s; исходник=%s байт, %.2f с, %s %sx%s, "
                "%s кадр/с; звук=%s; совместимость видео=%s, кадра=%s, частоты=%s",
                self.source.name, treatment, size, probe.duration, video.codec,
                video.width, video.height, video.fps, audio.codec if audio else "нет",
                direct_video, direct_dimensions, direct_frame_rate,
            )
            log.debug(
                "Дорожки подготовки: звук=%s; субтитры=%s; кодеки субтитров=%s",
                self._audio_map(), self._subtitle_map() if self._carries_subtitles else "нет",
                [(index, stream.codec) for index, stream in enumerate(probe.subtitles)],
            )
            if treatment == KEEP_AS_IS:
                # Большой по длительности, но уже эффективно сжатый файл не
                # портим повторным кодированием. 4K/60 fps при этом не
                # пропускаем: слабый ПК или канал могут не вытянуть их даже
                # при небольшом среднем битрейте.
                self._ready(self.source, False)
                log.info("Видео готово без преобразования за %.2f с: %s",
                         time.monotonic() - started, self.source.name)
                return

            if not self.ffmpeg.available:
                raise ValueError(
                    "Файл нужно привести к совместимому формату, но FFmpeg не найден. "
                    "Переустановите приложение с медиакомпонентами."
                )

            # WebM и часть MKV не сообщают битрейты отдельных потоков.
            # Короткая выборка пакетов даёт честную оценку без декодирования;
            # иначе из общего 130 кбит/с вычитались выдуманные 192 кбит/с
            # звука, а видео получало невозможный предел 1 кбит/с.
            missing_rate = video.bitrate_kbps is None or (
                audio is not None and audio.bitrate_kbps is None
            )
            sampler = getattr(self.ffprobe, "sample_bitrates", None)
            sampled = sampler(self.source, stop=self.cancelled) if missing_rate and callable(sampler) else {}
            self._raise_if_cancelled()

            def stream_rate(stream: object | None) -> int | None:
                if stream is None:
                    return None
                known = getattr(stream, "bitrate_kbps", None)
                if known:
                    return int(known)
                measured = sampled.get(int(getattr(stream, "index", -1)))
                return max(1, measured // 1000) if measured else None

            total_rate = (
                (probe.bitrate // 1000) if probe.bitrate
                else kbps_for(size, probe.duration)
            )
            audio_rate = stream_rate(audio)
            if audio is not None and not audio_rate:
                # Последняя защита, если измерение не удалось: неизвестный
                # звук не может занимать больше четверти всего исходника.
                # Это оценка, а не причина отдать видео один килобит.
                audio_rate = max(16, min(192, total_rate // 4))
            # Несовместимый звук приводим к AAC stereo. Битрейт lossless
            # или шести каналов не переносим целиком на два канала AAC.
            wanted_audio = (
                (audio_rate or 192) if direct_audio else min(audio_rate or 192, 320)
            )

            subtitle_map = self._subtitle_map() if self._carries_subtitles else None
            expected_output_bytes = size
            if treatment == REMUX:
                # Видеодорожка копируется байт в байт: терять качество
                # ради совместимого звука или контейнера незачем.
                attempts = [(room_remux_arguments(
                    self.source, self.output, audio_map=self._audio_map(),
                    subtitle_map=subtitle_map, copy_audio=direct_audio,
                    audio_kbps=wanted_audio,
                ), not direct_audio)]
            else:
                # Отказ решается здесь, до часа кодирования, а не после него.
                video_rate = stream_rate(video)
                if not video_rate:
                    rates = [stream_rate(track) for track in audio_tracks]
                    known_rates = [rate for rate in rates if rate is not None]
                    if len(known_rates) == len(rates):
                        remainder = total_rate - sum(known_rates) - 24
                        video_rate = remainder if remainder > 0 else total_rate
                    else:
                        # Общий битрейт — безопасная верхняя граница видео.
                        # Он может немного завысить цель, но никогда не
                        # уничтожит картинку из-за неизвестной аудиодорожки.
                        video_rate = total_rate
                    log.info(
                        "Битрейт видео безопасно оценён по контейнеру: %s",
                        format_bitrate(video_rate),
                    )
                plan = plan_encode(
                    probe.duration, self.ceiling, has_audio=audio is not None,
                    source_video_kbps=video_rate, source_audio_kbps=wanted_audio,
                    source_width=video.width or 0, source_height=video.height or 0,
                    allow_1440p=self.allow_1440p,
                )
                expected_output_bytes = plan.target_bytes
                encoder, note = self.detector.resolve(self.hardware, "h264")
                log.info(
                    "Перекодирование %s: кодировщик=%s; кадр до %sx%s; "
                    "видео=%s кбит/с, звук=%s кбит/с; целевой размер=%s байт",
                    self.source.name, encoder, plan.width, plan.height,
                    plan.video_kbps, plan.audio_kbps, plan.target_bytes,
                )
                if note:
                    log.warning(note)
                # Аппаратный кодировщик может отказать на конкретном материале —
                # тогда тот же ролик кодируется процессором, как у конвертера.
                encoders = (
                    [encoder] if self.detector.is_software(encoder)
                    else [encoder, self.detector.resolve("cpu", "h264")[0]]
                )
                attempts = [
                    (room_encode_arguments(
                        self.source, self.output, audio_map=self._audio_map(),
                        subtitle_map=subtitle_map, width=plan.width, height=plan.height,
                        video_kbps=plan.video_kbps, audio_kbps=plan.audio_kbps, hdr=video.is_hdr,
                        encoder=candidate,
                        copy_audio=bool(audio and direct_audio and audio_rate and plan.audio_kbps >= audio_rate),
                    ), candidate == "libx264" or (sys.platform == "win32" and candidate == "h264_amf"))
                    for candidate in encoders
                ]

            self.temp_dir.mkdir(parents=True, exist_ok=True)
            self.signals.progress.emit(0.0, PREPARING_STAGE)
            protected_remux = treatment == REMUX and direct_audio
            for number, (arguments, protected_encode) in enumerate(attempts):
                self._raise_if_cancelled()
                output = self.output
                if number:
                    log.warning(CPU_FALLBACK_NOTE)
                if (protected_encode or protected_remux) and output.parent != self._codec_temp_dir:
                    # The native process writes only in its owned stage. The
                    # parent moves the finished file to the worker destination.
                    self._codec_temp_dir.mkdir()
                    separate_codec_stage = True
                    output = self._codec_temp_dir / output.name
                elif number and protected_encode:
                    # A failed hardware attempt may have left a partial file.
                    retry_dir = self.temp_dir / "cpu-retry"
                    retry_dir.mkdir()
                    output = retry_dir / self.output.name
                if output != self.output:
                    arguments[-1] = str(output)
                cpu_seconds = None
                if protected_encode:
                    # The budget is total process CPU, which can exceed wall
                    # time. Scale with the probed length, including long films.
                    cpu_seconds = processes.media_encoding_cpu_budget(probe.duration)
                attempt_started = time.monotonic()
                result = self.ffmpeg.run(
                    arguments,
                    duration=probe.duration,
                    stage=PREPARING_STAGE,
                    on_progress=lambda value, stage: self.signals.progress.emit(value, stage),
                    output_path=output,
                    # Не понижаем приоритет ожидаемой пользователем работы.
                    # Параллелизм защищённого пути ограничивает FFmpegService.
                    low_priority=False,
                    # cancel() мог прийти ещё во время FFprobe. Сбрасывать этот
                    # флаг при входе в FFmpeg нельзя — работа воскреснет.
                    reset_cancel=False,
                    expected_output_bytes=expected_output_bytes,
                    remux_source=self.source if protected_remux else None,
                    encode_source=self.source if protected_encode else None,
                    encode_cpu_seconds=cpu_seconds,
                    maximum_output_bytes=self.ceiling,
                )
                log.info("Обработка %s: попытка=%s; время=%.2f с; код=%s; отмена=%s",
                         self.source.name, number + 1, time.monotonic() - attempt_started,
                         result.returncode, result.cancelled)
                if self.cancelled.is_set() or result.cancelled:
                    raise _PreparationCancelledError
                if result.success:
                    if output != self.output:
                        output.replace(self.output)
                    break
                if result.no_space:
                    # Другой кодировщик свободного места не добавит.
                    break
            if not result.success:
                raise ValueError(short_ffmpeg_error(result.stderr))
            made = self.output.stat().st_size
            if made > self.ceiling:
                # Запас в пять процентов кодировщик перелетел: бывает на
                # сплошном движении. Сказать, на сколько, — человек решит,
                # укоротить ролик или просить хозяина о месте.
                raise ValueError(
                    f"Сжатый файл вышел {format_size(made)}, а комната принимает "
                    f"{format_size(self.ceiling)}: кодировщик не уложился в запас. "
                    "Попробуйте ролик покороче."
                )
            log.info("Подготовка завершена за %.2f с: %s; размер=%s -> %s байт",
                     time.monotonic() - started, self.source.name, size, made)
            self._ready(self.output, True)
        except _PreparationCancelledError:
            # Отмена — ожидаемое действие, не красная ошибка пользователю.
            pass
        except (OSError, ValueError) as exc:
            # Ошибка не должна оставлять недописанный mp4 в temp. При
            # успешной подготовке каталог, напротив, живёт до отправки.
            shutil.rmtree(self.temp_dir, ignore_errors=True)
            self.signals.failed.emit(str(exc))
        except Exception:
            log.exception("Неожиданный отказ подготовки личного видео")
            shutil.rmtree(self.temp_dir, ignore_errors=True)
            self.signals.failed.emit("Не удалось подготовить видео.")
        finally:
            if separate_codec_stage:
                cleanup.remove_path(self._codec_temp_dir)
            if self.cancelled.is_set():
                # Только worker знает, что FFmpeg действительно завершился.
                # UI больше не удаляет каталог из-под ещё пишущего процесса.
                shutil.rmtree(self.temp_dir, ignore_errors=True)
            self.signals.terminated.emit()


class _StorageSignals(QObject):
    finished = Signal(object)
    terminated = Signal()


class _StorageWorker(QRunnable):
    """Файловый шаг того же последовательного владельца, без GUI I/O."""

    def __init__(self, work: Callable[[], object]) -> None:
        super().__init__()
        self.setAutoDelete(True)
        self.work = work
        self.signals = _StorageSignals()

    def run(self) -> None:
        result = None
        try:
            result = self.work()
        except Exception:
            log.exception("Файловый шаг личного видео не завершён")
        finally:
            self.signals.finished.emit(result)
            self.signals.terminated.emit()


class _PreparationCancelledError(Exception):
    """Внутренний выход без пользовательской ошибки."""


@dataclass
class _ReplyBody:
    timer: QTimer
    data: bytearray = field(default_factory=bytearray)
    error: str = ""
    timed_out: bool = False


class PersonalVideoPublisher(QObject):
    """Три отдельных действия над одним личным видео.

    Объект живёт столько же, сколько элемент очереди, которому он служит:
    между пережатием и отправкой может пройти сколько угодно времени.
    """

    # Ответ сервера о месте: сколько влезет сейчас, каким файл может быть и
    # почему может не влезть — словом из protocol.ITEM_WAITS.
    # Только «qint64»: int в сигнале Qt — 32-битный, и потолок сервера без
    # ограничения (десятки гигабайт свободного диска) заворачивался в
    # ~2 ГБ. Пережатие целилось в мусорный потолок и душило ролики,
    # которым место и так было.
    limits = Signal("qint64", "qint64", str)  # type: ignore[arg-type]
    # Ход пережатия: доля и подпись этапа.
    progress = Signal(float, str)
    # Файл готов к отправке.
    prepared = Signal(str)
    # Ход отправки.
    uploadProgress = Signal(float)
    verifying = Signal()
    # Файл принят сервером: адрес и заголовок.
    sent = Signal(str, str)
    # Сервер сейчас не примет — повторить позже. Почему — словом из
    # protocol.ITEM_WAITS.
    mustWait = Signal(str)
    # В ролике нашлись субтитры, а выбора человека ещё нет.
    # Сетевой обрыв/устаревший upload-token после reconnect: подготовленный
    # файл сохраняется, а планировщик повторяет запрос с новым WELCOME.
    retryable = Signal()
    failed = Signal(str)
    published = Signal(str, str, bool)
    settled = Signal()

    def __init__(
        self,
        ffmpeg_path: Path | None,
        ffprobe_path: Path | None,
        parent: QObject | None = None,
        *, pool: QThreadPool | None = None,
    ) -> None:
        super().__init__(parent)
        self._ffmpeg_path = ffmpeg_path
        self._ffprobe_path = ffprobe_path
        self._manager = QNetworkAccessManager(self)
        # Свой сертификат сервера: доверяем ему по отпечатку и только ему.
        # Без этого загрузка личного видео к своему же серверу не пройдёт —
        # чужим корневым центрам такой сертификат неизвестен.
        self._fingerprint = ""
        self._certificate_rejected = False
        self._manager.sslErrors.connect(self._on_ssl_errors)
        self._manager.encrypted.connect(self._on_encrypted)
        self._pool = pool if pool is not None else QThreadPool(self)
        if pool is None:
            self._pool.setMaxThreadCount(1)
        self._native: dict[QObject, object] = {}
        self._terminated: set[QObject] = set()
        self._native_timer = QTimer(self)
        self._native_timer.setInterval(20)
        self._native_timer.timeout.connect(self._advance)
        self._pending_send: tuple[str, str, str] | None = None
        self._accepted: tuple[str, str] | None = None
        self._notifying_sent = False
        self._copy_scope: int | None = None
        self._publication_started = False
        self._publication_done = False
        self._storage_phase = ""
        self._cache_lease: local_copy._FolderLease | None = None
        self._cache_folder: Path | None = None
        self._settled = False
        self._reply: QNetworkReply | None = None
        self._reply_bodies: dict[int, _ReplyBody] = {}
        self._file: QFile | None = None
        self._worker: _PrepareWorker | None = None
        self._digest_worker: _DigestWorker | None = None
        self._prepared: Path | None = None
        self._prepared_size = 0
        self._temporary = False
        self._token = ""
        self._cancelled = False
        # Параметры одного возобновляемого HTTP-приёма. Подготовленный файл
        # не меняется между повторами, поэтому SHA-256 считаем один раз и
        # снова спрашиваем сервер, с какого смещения продолжить.
        self._upload_url = ""
        self._upload_item = ""
        self._upload_digest = ""
        self._digest_stamp: int | None = None
        self._upload_size = 0
        self._upload_offset = 0
        self._upload_piece = 0
        self._upload_piece_sent = 0
        self._upload_piece_started = 0.0
        self._upload_started = 0.0
        self._verification_pending = False
        self._verification_started = 0.0
        self._verification_delay = 250
        self._verification_poll = QTimer(self)
        self._verification_poll.setSingleShot(True)
        self._verification_poll.timeout.connect(self._read_upload_offset)

    # ------------------------------------------------------------ состояние

    @property
    def prepared_path(self) -> Path | None:
        return self._prepared

    @property
    def prepared_is_ours(self) -> bool:
        """Готовый файл создан нами и его можно забрать.

        Ложь — это файл самого человека, который подошёл как есть. Такой
        не двигают и не удаляют: он лежит там, куда его положил владелец.
        """
        return self._temporary

    @property
    def prepared_size(self) -> int:
        return self._prepared_size

    @property
    def busy(self) -> bool:
        return (
            bool(self._native)
            or self._worker is not None
            or self._digest_worker is not None
            or self._reply is not None
            or self._verification_poll.isActive()
        )

    @property
    def drained(self) -> bool:
        return (
            not self._native and self._pool.waitForDone(0)
            and self._reply is None and not self._reply_bodies
            and self._prepared is None and self._cache_lease is None
            and self._pending_send is None and not self._storage_phase
        )

    def _start_native(self, worker: _PrepareWorker | _DigestWorker | _StorageWorker) -> None:
        self._native[worker.signals] = worker
        worker.signals.terminated.connect(self._native_terminated, Qt.ConnectionType.QueuedConnection)
        self._native_timer.start()
        self._pool.start(worker)

    @Slot()
    def _native_terminated(self) -> None:
        sender = self.sender()
        if sender in self._native:
            self._terminated.add(sender)
        self._advance()

    @Slot()
    def _advance(self) -> None:
        # A queued terminal result precedes the native QRunnable epilogue.
        # Keep every QObject and source until both acknowledgements exist.
        if self._notifying_sent:
            return
        if self._native:
            if len(self._terminated) != len(self._native) or not self._pool.waitForDone(0):
                return
            self._native.clear()
            self._terminated.clear()
            self._worker = None
            self._digest_worker = None
        if self._cache_lease is not None:
            lease, self._cache_lease = self._cache_lease, None
            discard = self._cancelled
            self._storage_phase = "release"
            worker = _StorageWorker(lambda: local_copy.release_retained_copy(lease, discard=discard))
            worker.signals.finished.connect(self._on_storage_finished)
            self._start_native(worker)
            return
        if self._cancelled and self._cache_folder is not None:
            folder, self._cache_folder = self._cache_folder, None
            self._storage_phase = "discard"
            worker = _StorageWorker(lambda: local_copy.discard_copy(folder))
            worker.signals.finished.connect(self._on_storage_finished)
            self._start_native(worker)
            return
        if self._cancelled:
            if self._prepared is not None:
                self._start_storage()
                return
        elif self._accepted is not None and not self._publication_started:
            self._publication_started = True
            self._start_storage()
            return
        elif self._pending_send is not None:
            request, self._pending_send = self._pending_send, None
            self.send(*request)
            return
        self._native_timer.stop()
        if (self._cancelled or self._publication_done) and self.drained:
            if not self._settled:
                self._settled = True
                self._cache_folder = None
                self.settled.emit()
        elif self._reply_bodies and (self._cancelled or self._publication_done):
            self._native_timer.start()

    def preserve_as_copy(self, scope: int) -> None:
        """Declare publication during sent; the source still belongs to us."""
        if not self._cancelled and not self._publication_started:
            self._copy_scope = scope

    def _start_storage(self) -> None:
        source, temporary = self._prepared, self._temporary
        accepted, scope = self._accepted, self._copy_scope
        publish = accepted is not None and scope is not None and not self._cancelled
        self._storage_phase = "publish" if publish else "cleanup"

        def work() -> local_copy._FolderLease | None:
            try:
                if publish and source is not None and accepted is not None and scope is not None:
                    return local_copy.retain_as_copy(
                        accepted[0], source, accepted[1], ours=temporary, scope=scope,
                    )
                return None
            finally:
                if temporary and source is not None:
                    shutil.rmtree(source.parent, ignore_errors=True)

        worker = _StorageWorker(work)
        worker.signals.finished.connect(self._on_storage_finished)
        self._start_native(worker)

    @Slot(object)
    def _on_storage_finished(self, result: object) -> None:
        phase, self._storage_phase = self._storage_phase, ""
        if phase in {"release", "discard"}:
            return
        self._prepared = None
        self._prepared_size = 0
        self._temporary = False
        self._cache_lease = result if isinstance(result, local_copy._FolderLease) else None
        self._cache_folder = self._cache_lease.folder if self._cache_lease is not None else None
        if self._accepted is not None:
            self._publication_done = True
            if not self._cancelled:
                url, title = self._accepted
                self.published.emit(url, title, self._cache_lease is not None)

    @property
    def awaiting_final_reply(self) -> bool:
        """Последний PATCH передан Qt, но сервер ещё не подтвердил файл."""
        if self._verification_pending and not self._cancelled:
            return True
        if (
            self._reply is None or self._file is None
            or self._upload_size <= 0 or self._upload_piece <= 0
            or self._upload_offset + self._upload_piece != self._upload_size
        ):
            return False
        return (
            self._upload_piece_sent >= self._upload_piece
            or self._file.pos() >= self._upload_size
        )

    # ------------------------------------------------------------ шаг 1

    def trust(self, fingerprint: str) -> None:
        """Какому сертификату верить у своего сервера."""
        fingerprint = servers.clean_fingerprint(fingerprint)
        if fingerprint == self._fingerprint:
            return
        # encrypted is not emitted when Qt reuses a pooled TLS connection.
        # A changed trust decision requires a new handshake before HTTP.
        self.pause_network()
        self._manager.clearConnectionCache()
        self._certificate_rejected = False
        self._fingerprint = fingerprint

    def _on_ssl_errors(self, reply: QNetworkReply, _errors: list) -> None:
        """Своему серверу верим по отпечатку, чужому — никак.

        Пропустить ошибки без разбора значило бы принять любой сертификат:
        личное видео человека ушло бы тому, кто встал посередине.
        """
        if reply is not self._reply:
            reply.abort()
            return
        if not self._fingerprint:
            return
        if qt_pinning.peer_trusted(reply.sslConfiguration(), self._fingerprint):
            reply.ignoreSslErrors()
        else:
            log.warning("Сертификат сервера не совпал с отпечатком — загрузки не будет")
            self._certificate_rejected = True

    def _on_encrypted(self, reply: QNetworkReply) -> None:
        """Сверить pin и для CA-valid сертификата до отправки HTTP-данных."""
        if reply is not self._reply:
            reply.abort()
            return
        if not self._fingerprint:
            return
        if qt_pinning.peer_trusted(reply.sslConfiguration(), self._fingerprint):
            return
        log.warning("Сертификат сервера не совпал с отпечатком — загрузки не будет")
        self._certificate_rejected = True
        reply.abort()

    def ask_limits(self, server_url: str, upload_token: str, item_id: str = "") -> None:
        """Спросить у сервера, сколько он готов принять под этот ролик.

        Номер ролика обязателен по смыслу: место в комнате достаётся тому,
        кто ближе к показу, и ответ «нет места» зависит от того, кто
        спрашивает.
        """
        if self._reply is not None or self._cancelled or self._accepted is not None:
            return
        endpoint = watch_http_url(server_url, "upload-limit")
        if not endpoint or not upload_token:
            self.failed.emit("Сервер не поддерживает загрузку личных видео.")
            return
        if item_id:
            endpoint = f"{endpoint}?item={quote(item_id, safe='')}"

        self._token = upload_token
        reply = self._manager.get(self._request(endpoint))
        self._track_reply(reply, self._limits_finished)

    def _limits_finished(self, reply: QNetworkReply) -> None:
        if reply is not self._reply:
            reply.deleteLater()
            return
        self._reply = None
        if self._invalid_reply(reply):
            return
        if self._is_retryable_reply(reply):
            reply.deleteLater()
            self.retryable.emit()
            return
        try:
            available, ceiling, waits = limits_of(self._json_reply(reply))
        except (ValueError, TypeError) as exc:
            reply.deleteLater()
            self.failed.emit(str(exc))
            return
        reply.deleteLater()
        self.limits.emit(available, ceiling, waits)

    # ------------------------------------------------------------ шаг 2

    def prepare(
        self,
        source: Path,
        ceiling: int,
        subtitle_track: int | None = None,
        audio_track: int | None = None,
        hardware: str = "auto",
        allow_1440p: bool = False,
    ) -> None:
        """Пережать файл под потолок сервера. Идёт в рабочем потоке.

        ``subtitle_track`` и ``audio_track`` — какие дорожки везти в
        комнату. Спрашивают человека до этого: пока он не ответил, файл в
        очередь не попадает вовсе.
        """
        # cancel() терминален для publisher: UploadQueue создаёт новый
        # объект на следующую задачу. Не позволяем старому queued-сигналу
        # смешаться с новым worker при случайном повторном использовании.
        if self.busy or self._cancelled or self._accepted is not None:
            return

        worker = _PrepareWorker(
            source,
            ceiling,
            self._ffmpeg_path,
            self._ffprobe_path,
            subtitle_track,
            audio_track,
            hardware=hardware,
            allow_1440p=allow_1440p,
        )
        self._worker = worker
        worker.signals.progress.connect(self._on_prepare_progress)
        worker.signals.finished.connect(self._on_prepared)
        worker.signals.failed.connect(self._on_prepare_failed)
        self._start_native(worker)

    @Slot(float, str)
    def _on_prepare_progress(self, value: float, stage: str) -> None:
        if not self._cancelled:
            self.progress.emit(value, stage)

    @Slot(str, bool)
    def _on_prepared(self, path: str, temporary: bool) -> None:
        worker = self._worker
        if worker is None or self.sender() is not worker.signals:
            return
        self._prepared_size = worker.size
        self._worker = None
        self._prepared = Path(path)
        self._temporary = temporary
        if not self._cancelled:
            self.prepared.emit(path)

    @Slot(str)
    def _on_prepare_failed(self, message: str) -> None:
        if self._cancelled:
            return
        self._worker = None
        self.failed.emit(message)

    # ------------------------------------------------------------ шаг 3

    def send(self, server_url: str, upload_token: str, item_id: str) -> None:
        """Отправить готовый файл кусками, продолжив прерванное.

        Первый запрос только заводит приём, второй читает устойчивое
        смещение, а дальше каждый PATCH несёт не больше 32 МБ. Поэтому
        потерянный HTTP-ответ и новый upload-token после reconnect не
        заставляют снова отправлять уже принятые байты.
        """
        if self._cancelled or self._accepted is not None:
            return
        if self._native:
            self._pending_send = (server_url, upload_token, item_id)
            if self._digest_worker is not None:
                self._digest_worker.cancel()
                self._digest_worker = None
            return
        if self._reply is not None or self._digest_worker is not None:
            return
        if self._prepared is None:
            self.failed.emit("Видео ещё не подготовлено.")
            return

        endpoint = watch_http_url(server_url, "upload")
        if not endpoint or not upload_token or not item_id:
            self.failed.emit("Сервер не поддерживает загрузку личных видео.")
            return
        url = QUrl(endpoint)
        query = QUrlQuery()
        query.addQueryItem("name", self._prepared.name)
        query.addQueryItem("item", item_id)
        url.setQuery(query)
        self._token = upload_token
        self._upload_url = url.toString()
        self._upload_item = item_id
        self._upload_offset = 0
        self._upload_piece = 0

        worker = _DigestWorker(
            self._prepared, digest=self._upload_digest, stamp=self._digest_stamp,
            size=self._upload_size,
        )
        self._digest_worker = worker
        # Bound slots не удерживают worker через цикл native Qt signal →
        # lambda → worker. Sender отличает запоздалый ответ отменённой работы.
        worker.signals.finished.connect(self._on_digest_finished)
        worker.signals.failed.connect(self._on_digest_failed)
        self._start_native(worker)

    @Slot(str, object)
    def _on_digest_finished(self, digest: str, stamp: object) -> None:
        worker = self._digest_worker
        if worker is None or self.sender() is not worker.signals or self._cancelled:
            return
        if not isinstance(stamp, int):
            self._digest_worker = None
            self.failed.emit("Не удалось определить дату подготовленного видео.")
            return
        self._digest_worker = None
        self._upload_digest = digest
        self._digest_stamp = stamp
        self._upload_size = worker.size
        self._start_upload_session()

    @Slot(str)
    def _on_digest_failed(self, message: str) -> None:
        worker = self._digest_worker
        if worker is None or self.sender() is not worker.signals or self._cancelled:
            return
        self._digest_worker = None
        self.failed.emit(message)

    def _start_upload_session(self) -> None:
        if not self._upload_url or not self._upload_digest or self._reply is not None:
            return
        self._upload_started = time.monotonic()
        log.info("Начат сетевой этап отправки: item=%s; размер=%s байт",
                 self._upload_item, self._upload_size)
        request = self._request(self._upload_url)
        request.setRawHeader(
            protocol.UPLOAD_LENGTH_HEADER.encode("ascii"), str(self._upload_size).encode("ascii")
        )
        request.setRawHeader(
            protocol.UPLOAD_DIGEST_HEADER.encode("ascii"),
            (protocol.UPLOAD_DIGEST_PREFIX + self._upload_digest).encode("ascii"),
        )
        request.setHeader(QNetworkRequest.KnownHeaders.ContentLengthHeader, 0)
        reply = self._manager.post(request, QByteArray())
        self._track_reply(reply, self._session_started)

    def _session_started(self, reply: QNetworkReply) -> None:
        if reply is not self._reply:
            reply.deleteLater()
            return
        self._reply = None
        if self._invalid_reply(reply):
            return
        if self._is_retryable_reply(reply):
            reply.deleteLater()
            self.retryable.emit()
            return
        try:
            payload = self._reply_payload(reply)
        except ValueError as exc:
            reply.deleteLater()
            self.failed.emit(str(exc))
            return
        status = self._status(reply)
        reply.deleteLater()
        if status >= 400:
            self._handle_upload_error(status, payload)
            return
        if self._accepted_upload(payload):
            return
        if self._verifying_payload(payload):
            return
        self._read_upload_offset()

    def _read_upload_offset(self) -> None:
        if self._reply is not None or not self._upload_url or self._cancelled or self._accepted is not None:
            return
        reply = self._manager.get(self._request(self._upload_url))
        self._track_reply(reply, self._offset_received)

    def _offset_received(self, reply: QNetworkReply) -> None:
        if reply is not self._reply:
            reply.deleteLater()
            return
        self._reply = None
        if self._invalid_reply(reply):
            return
        if self._is_retryable_reply(reply):
            reply.deleteLater()
            if self._verification_pending:
                self._wait_for_verification()
            else:
                self.retryable.emit()
            return
        try:
            payload = self._reply_payload(reply)
        except ValueError as exc:
            reply.deleteLater()
            self.failed.emit(str(exc))
            return
        status = self._status(reply)
        reply.deleteLater()
        if status >= 400:
            self._handle_upload_error(status, payload)
            return
        if self._accepted_upload(payload):
            return
        if self._verifying_payload(payload):
            return
        try:
            offset = self._checked_offset(payload)
        except ValueError as exc:
            self.failed.emit(str(exc))
            return
        self._send_piece(offset)

    def _send_piece(self, offset: int) -> None:
        if self._prepared is None:
            self.failed.emit("Подготовленное видео больше недоступно.")
            return
        if offset < 0 or offset >= self._upload_size:
            self.failed.emit("Сервер вернул неверное место продолжения загрузки.")
            return
        # Socket progress may only mean Qt handed bytes to the OS. The server's
        # durable partial offset wins, and puts us back in the transfer phase.
        self._verification_pending = False
        self._verification_started = 0.0
        self._verification_poll.stop()
        piece = min(protocol.UPLOAD_PIECE_BYTES, self._upload_size - offset)
        device = QFile(str(self._prepared), self)
        if not device.open(QIODevice.OpenModeFlag.ReadOnly) or not device.seek(offset):
            device.close()
            device.deleteLater()
            self.failed.emit("Не удалось открыть подготовленный файл.")
            return
        self._file = device
        self._upload_offset = offset
        self._upload_piece = piece
        self._upload_piece_sent = 0
        request = self._request(self._upload_url)
        request.setHeader(
            QNetworkRequest.KnownHeaders.ContentTypeHeader, "application/octet-stream"
        )
        request.setHeader(QNetworkRequest.KnownHeaders.ContentLengthHeader, piece)
        request.setRawHeader(
            protocol.UPLOAD_OFFSET_HEADER.encode("ascii"), str(offset).encode("ascii")
        )
        self._upload_piece_started = time.monotonic()
        log.info("upload_patch_start offset=%s size=%s", offset, piece)
        reply = self._manager.sendCustomRequest(request, b"PATCH", device)
        self._track_reply(reply, self._piece_finished, uploading=True)
        reply.uploadProgress.connect(self._on_upload_progress)
        self.uploadProgress.emit(offset / self._upload_size)

    def pause_network(self) -> None:
        """Оборвать только HTTP-шаг, сохранив worker и подготовленный файл."""
        self._verification_poll.stop()
        if self._digest_worker is not None:
            worker, self._digest_worker = self._digest_worker, None
            worker.cancel()
        self._pending_send = None
        if self._reply is not None:
            reply, self._reply = self._reply, None
            if self._file is not None:
                log.info(
                    "upload_patch_abort offset=%s size=%s sent=%s elapsed_ms=%s",
                    self._upload_offset, self._upload_piece, self._upload_piece_sent,
                    round((time.monotonic() - self._upload_piece_started) * 1000),
                )
            reply.abort()
            reply.deleteLater()
        self._close_file()

    def _on_upload_progress(self, sent: int, _total: int) -> None:
        if self._cancelled or self._accepted is not None:
            return
        if self._upload_size <= 0:
            self.uploadProgress.emit(-1.0)
            return
        moved = max(0, min(self._upload_piece, sent))
        self._upload_piece_sent = max(self._upload_piece_sent, moved)
        if self._reply is not None and self._upload_piece_sent >= self._upload_piece:
            self._arm_reply_deadline(self._reply)
            if self._upload_offset + self._upload_piece == self._upload_size:
                self._wait_for_verification()
        self.uploadProgress.emit((self._upload_offset + moved) / self._upload_size)

    def _piece_finished(self, reply: QNetworkReply) -> None:
        if reply is not self._reply:
            reply.deleteLater()
            return
        log.info(
            "upload_patch_end offset=%s size=%s sent=%s elapsed_ms=%s status=%s error=%s",
            self._upload_offset, self._upload_piece, self._upload_piece_sent,
            round((time.monotonic() - self._upload_piece_started) * 1000),
            self._status(reply), reply.error().value,
        )
        self._reply = None
        self._close_file()
        if self._invalid_reply(reply, recover_upload=True):
            return
        if self._is_retryable_reply(reply):
            reply.deleteLater()
            if (self._upload_size > 0 and self._upload_piece_sent >= self._upload_piece
                    and self._upload_offset + self._upload_piece == self._upload_size):
                self._wait_for_verification()
            else:
                self.retryable.emit()
            return
        try:
            payload = self._reply_payload(reply)
        except ValueError as exc:
            reply.deleteLater()
            self.failed.emit(str(exc))
            return
        status = self._status(reply)
        reply.deleteLater()
        if status >= 400:
            self._handle_upload_error(status, payload)
            return
        if self._accepted_upload(payload):
            return
        if self._verifying_payload(payload):
            return
        try:
            offset = self._checked_offset(payload)
        except ValueError as exc:
            self.failed.emit(str(exc))
            return
        if offset != self._upload_offset + self._upload_piece:
            self._read_upload_offset()
            return
        self._send_piece(offset)

    def _accepted_upload(self, payload: dict) -> bool:
        raw_url = payload.get("url")
        if not raw_url:
            return False
        if self._accepted is not None or self._cancelled:
            return True
        url = protocol.clean_http_url(raw_url)
        if not url:
            self.failed.emit("Сервер подтвердил видео с недопустимым адресом.")
            return True
        if ("size" in payload and self._upload_size > 0
                and protocol.clean_count(payload["size"]) != self._upload_size):
            self.failed.emit("Сервер подтвердил другой размер видео.")
            return True
        self._verification_poll.stop()
        self._verification_pending = False
        log.info("Сервер подтвердил видео: item=%s; сетевой этап=%.2f с; размер=%s байт",
                 self._upload_item, time.monotonic() - self._upload_started,
                 self._upload_size)
        title = str(payload.get("title") or "")
        self._accepted = (url, title)
        # Сначала сообщаем, потом убираем. Готовый файл ещё на диске, и он
        # нужен слушателю: владелец оставляет его себе копией, иначе через
        # минуту скачает с сервера ровно то, что сам туда отправил.
        self._notifying_sent = True
        try:
            self.sent.emit(url, title)
        finally:
            self._notifying_sent = False
            self._advance()
        return True

    def confirm_room_publication(self, item_id: str, url: str, title: str) -> bool:
        """Authenticated SOURCE for this exact item is also a server commit ACK."""
        if self._accepted is not None:
            return item_id == self._upload_item and url == self._accepted[0]
        if (item_id != self._upload_item or not url or self._cancelled
                or self._prepared is None or not self.awaiting_final_reply):
            return False
        self.pause_network()
        self._accepted_upload({"url": url, "title": title, "size": self._upload_size})
        return True

    def _verifying_payload(self, payload: dict) -> bool:
        if payload.get("state") != "verifying":
            return False
        if (self._upload_size <= 0 or protocol.clean_count(payload.get("size")) != self._upload_size
                or protocol.clean_count(payload.get("offset")) != self._upload_size):
            self.failed.emit("Сервер вернул неверный размер проверяемого видео.")
            return True
        self._wait_for_verification()
        return True

    def _wait_for_verification(self) -> None:
        if self._cancelled or self._accepted is not None:
            return
        if not self._verification_pending:
            self._verification_started = time.monotonic()
            self._verification_pending = True
            self._verification_delay = 250
            log.info("upload_verifying item=%s size=%s", self._upload_item, self._upload_size)
            self.verifying.emit()
        if self._cancelled:
            return
        if time.monotonic() - self._verification_started > 1800:
            self._verification_pending = False
            self.failed.emit("Сервер не завершил проверку видео за 30 минут.")
            return
        if self._reply is None and not self._verification_poll.isActive():
            self._verification_poll.start(self._verification_delay)
            self._verification_delay = min(5000, self._verification_delay * 2)

    def _checked_offset(self, payload: dict) -> int:
        size = protocol.clean_count(payload.get("size"))
        offset = protocol.clean_count(payload.get("offset"))
        if size != self._upload_size or offset < 0 or offset >= self._upload_size:
            raise ValueError("Сервер вернул неверное место продолжения загрузки.")
        return offset

    def _handle_upload_error(self, status: int, payload: dict) -> None:
        code = str(payload.get("code") or "")
        message = str(payload.get("error") or "Не удалось загрузить видео.")
        if code == protocol.UPLOAD_OFFSET:
            self._read_upload_offset()
        elif code in {protocol.UPLOAD_BUSY, protocol.UPLOAD_NO_SESSION}:
            if code == protocol.UPLOAD_BUSY and self._verification_pending:
                self._wait_for_verification()
            else:
                self.retryable.emit()
        elif code in protocol.ITEM_WAITS:
            self.mustWait.emit(code)
        elif status == 507:
            self.mustWait.emit(protocol.ITEM_NO_SPACE)
        else:
            self.failed.emit(message)

    # ------------------------------------------------------------ уборка

    def cancel(self) -> None:
        """Revoke admission now; storage waits for physical native exit."""
        self._cancelled = True
        self._pending_send = None
        if self._digest_worker is not None:
            self._digest_worker.cancel()
        if self._worker is not None:
            self._worker.cancel()
        self.pause_network()
        self._advance()

    def begin_shutdown(self) -> None:
        self.cancel()

    def cleanup(self) -> None:
        """Request owned asynchronous cleanup, never remove a worker's input."""
        self.cancel()

    def _close_file(self) -> None:
        if self._file is not None:
            self._file.close()
            self._file.deleteLater()
            self._file = None

    # ------------------------------------------------------------ служебное

    def _track_reply(
        self, reply: QNetworkReply, finished: Callable[[QNetworkReply], None], *,
        uploading: bool = False,
    ) -> None:
        """Одна граница для всех upload-ответов, до finished/readAll."""
        self._reply = reply
        self._certificate_rejected = False
        key = id(reply)
        timer = QTimer(reply)
        timer.setSingleShot(True)
        timer.timeout.connect(lambda: self._reject_reply(
            reply, "Сервер не завершил ответ вовремя.", timed_out=True
        ))
        self._reply_bodies[key] = _ReplyBody(timer)
        reply.setReadBufferSize(MAX_HTTP_REPLY_BYTES + 1)
        reply.metaDataChanged.connect(lambda: self._reply_headers(reply))
        reply.readyRead.connect(lambda: self._read_reply(reply))
        reply.finished.connect(lambda: self._finish_reply(reply, finished))
        reply.destroyed.connect(lambda: self._reply_bodies.pop(key, None))
        if not uploading:
            self._arm_reply_deadline(reply)

    def _arm_reply_deadline(self, reply: QNetworkReply) -> None:
        body = self._reply_bodies.get(id(reply))
        if body is not None and not body.error and not body.timer.isActive():
            body.timer.start(HTTP_REPLY_TIMEOUT_MS)

    def _reply_headers(self, reply: QNetworkReply) -> None:
        self._arm_reply_deadline(reply)
        raw = bytes(reply.rawHeader("Content-Length").data())
        if raw:
            try:
                length = int(raw)
                if length < 0 or length > MAX_HTTP_REPLY_BYTES:
                    raise ValueError
            except ValueError:
                self._reject_reply(reply, "Сервер прислал слишком большой или повреждённый ответ.")

    def _read_reply(self, reply: QNetworkReply) -> None:
        body = self._reply_bodies.get(id(reply))
        if body is None or body.error:
            return
        if not reply.isReadable():
            return
        self._arm_reply_deadline(reply)
        chunk = reply.read(MAX_HTTP_REPLY_BYTES + 1 - len(body.data))
        body.data.extend(bytes(chunk.data()))
        if len(body.data) > MAX_HTTP_REPLY_BYTES:
            self._reject_reply(reply, "Сервер прислал слишком большой ответ.")

    def _reject_reply(self, reply: QNetworkReply, message: str, *, timed_out: bool = False) -> None:
        body = self._reply_bodies.get(id(reply))
        if body is None or body.error:
            return
        body.error = message
        body.timed_out = timed_out
        body.timer.stop()
        log.warning("HTTP-ответ отправки видео отклонён: %s", message)
        reply.abort()

    def _finish_reply(
        self, reply: QNetworkReply, finished: Callable[[QNetworkReply], None],
    ) -> None:
        self._read_reply(reply)
        body = self._reply_bodies.get(id(reply))
        if body is not None:
            body.timer.stop()
        try:
            finished(reply)
        finally:
            self._reply_bodies.pop(id(reply), None)

    def _invalid_reply(self, reply: QNetworkReply, *, recover_upload: bool = False) -> bool:
        if self._wrong_server(reply):
            return True
        body = self._reply_bodies.get(id(reply))
        if body is not None and body.error:
            reply.deleteLater()
            final_piece = (recover_upload and self._upload_size > 0
                           and self._upload_piece > 0
                           and self._upload_piece_sent >= self._upload_piece
                           and self._upload_offset + self._upload_piece == self._upload_size)
            if body.timed_out and (final_piece or self._verification_pending):
                # Lost acknowledgement is unknown outcome, never proof of failure.
                self._wait_for_verification()
            elif body.timed_out:
                self.retryable.emit()
            else:
                self.failed.emit(body.error)
            return True
        return False

    def _request(self, url: str) -> QNetworkRequest:
        request = QNetworkRequest(QUrl(url))
        request.setTransferTimeout(HTTP_IDLE_TIMEOUT_MS)
        request.setRawHeader(b"Authorization", b"Bearer " + self._token.encode("utf-8"))
        request.setRawHeader(protocol.UPLOAD_FINALIZE_HEADER.encode("ascii"),
                             protocol.UPLOAD_FINALIZE_ASYNC.encode("ascii"))
        request.setAttribute(
            QNetworkRequest.Attribute.RedirectPolicyAttribute,
            QNetworkRequest.RedirectPolicy.NoLessSafeRedirectPolicy,
        )
        return request

    def _wrong_server(self, reply: QNetworkReply) -> bool:
        """Сертификат не тот, о котором сказала ссылка: отказ, а не повтор.

        Обрыв TLS снаружи выглядит как «сервер не ответил», и очередь
        повторяла бы запрос каждые пятнадцать секунд — навсегда. Комната
        на тот же случай отвечает отказом; здесь — теми же словами из
        каталога.
        """
        if not self._certificate_rejected:
            return False
        self._certificate_rejected = False
        reply.deleteLater()
        words = error_info(ErrorCode.SERVER_CERTIFICATE)
        self.failed.emit(f"{words.message} {words.hint}".strip())
        return True

    @staticmethod
    def _is_retryable_reply(reply: QNetworkReply) -> bool:
        """Повторить только запрос, на который сервер вообще не ответил.

        Код 401 при живом HTTP-соединении означает, что использованный token
        уже отвергнут. Повторять тот же запрос с тем же token по таймеру нельзя:
        это был бы бесконечный цикл. Реальный обрыв отдельно останавливает HTTP,
        а ``UploadQueue`` продолжает работу после WELCOME с новым token.
        """
        status = reply.attribute(QNetworkRequest.Attribute.HttpStatusCodeAttribute)
        network_error = reply.error()
        return network_error != QNetworkReply.NetworkError.NoError and not status

    def _reply_payload(self, reply: QNetworkReply) -> dict:
        body = self._reply_bodies.get(id(reply))
        if body is None:
            raise ValueError("Ответ сервера уже не относится к этой отправке.")
        if body.error:
            raise ValueError(body.error)
        raw = bytes(body.data)
        try:
            payload = json.loads(raw.decode("utf-8")) if raw else {}
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ValueError("Сервер вернул повреждённый ответ.") from exc
        return payload if isinstance(payload, dict) else {}

    @staticmethod
    def _status(reply: QNetworkReply) -> int:
        status = reply.attribute(QNetworkRequest.Attribute.HttpStatusCodeAttribute)
        return int(status) if status is not None else 0

    def _json_reply(self, reply: QNetworkReply) -> dict:
        payload = self._reply_payload(reply)
        status = self._status(reply)
        if reply.error() != QNetworkReply.NetworkError.NoError or not status or int(status) >= 400:
            raise ValueError(str(payload.get("error") or "Не удалось загрузить видео."))
        return payload
