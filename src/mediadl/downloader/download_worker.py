"""Исполнитель одной задачи загрузки.

Работает в фоновом потоке (``QRunnable``) и сообщает о прогрессе сигналами Qt —
интерфейс не блокируется ни на одном этапе (раздел 33 ТЗ).

Порядок работы:

1. получить метаданные (если их ещё нет);
2. выбрать дорожки по настройкам пользователя;
3. скачать во временный каталог задачи;
4. объединить / преобразовать при необходимости;
5. перенести результат в папку загрузок и очистить временные файлы.
"""

from __future__ import annotations

import os
from typing import TYPE_CHECKING

from mediadl.downloader.exceptions import output_error
from mediadl.downloader.format_selector import quality_key_of

if TYPE_CHECKING:
    from mediadl.services.cookies import CookieService

import contextlib
import http.client
import logging
import shutil
import time
from collections.abc import Sequence
from pathlib import Path
from threading import Event
from urllib.parse import urlsplit

from PySide6.QtCore import QObject, QRunnable, Signal

from mediadl.config.defaults import (
    AUDIO_MUXER_FOR_FORMAT,
    COVER_SUFFIXES,
    FILENAME_TEMPLATE,
    SUBTITLE_SUFFIXES,
)
from mediadl.config.settings import AppSettings
from mediadl.core.models import (
    DownloadMode,
    DownloadTask,
    MediaFormat,
    MediaInfo,
    TaskStage,
)
from mediadl.downloader import ytdlp_cli
from mediadl.downloader.exceptions import (
    CancelledError,
    DownloadError,
    ErrorCode,
    classify,
    transcode_error,
)
from mediadl.downloader.format_selector import FormatSelector, Selection
from mediadl.downloader.metadata_service import MetadataService
from mediadl.media.converter import Converter, MediaTags
from mediadl.media.ffmpeg_service import FFmpegService
from mediadl.media.ffprobe_service import LocalMediaProbe
from mediadl.services.cleanup import cleanup_task, prepare_task_dir
from mediadl.utils import paths
from mediadl.utils.filename import (
    MAX_STEM_BYTES,
    ConflictPolicy,
    apply_template,
    build_template_values,
    resolve_output_path,
    sanitize_filename,
    stem_room,
    subtitle_language,
    subtitle_tag,
)
from mediadl.utils.network import HttpTransfer
from mediadl.utils.publication import publish_ready, publish_ready_many

log = logging.getLogger(__name__)

# Минимальный интервал между обновлениями прогресса в интерфейсе.
_PROGRESS_INTERVAL = 0.2

# Сколько ждать ответа о совпавшем имени файла. Пользователь мог отойти от
# компьютера, а занятое место в очереди держит остальные задачи: по
# истечении срока сохраняем под новым именем — при этом ничего не теряется.
CONFLICT_ANSWER_TIMEOUT = 300.0
THUMBNAIL_TOTAL_TIMEOUT_SECONDS = 30.0
MAX_THUMBNAIL_BYTES = 12 * 1024 * 1024

# Имена файлов субтитров в каталоге задачи: «subtitle-manual.en.vtt»,
# «subtitle-automatic.en.vtt». По ним же потом отличают автоматические.
_SUBTITLE_FILE = "subtitle-"


def _is_automatic(path: Path) -> bool:
    return path.name.startswith(f"{_SUBTITLE_FILE}automatic.")


def _track_stem(stem: str, label: str) -> str:
    """Имя дорожки в режиме «Дорожки отдельно»: «Название [video]», «Название [audio]»."""
    return f"{stem} [{label}]"


class WorkerSignals(QObject):
    """Сигналы воркера (``QRunnable`` сам сигналы иметь не может)."""

    started = Signal(str)                       # task_id
    progress = Signal(str, dict)                # task_id, снимок прогресса
    stageChanged = Signal(str, str)             # task_id, stage
    infoReady = Signal(str, object)             # task_id, MediaInfo
    finished = Signal(str, str, list)           # task_id, основной путь, доп. файлы
    failed = Signal(str, dict)                  # task_id, описание ошибки
    cancelled = Signal(str)
    suspended = Signal(str)                     # task_id, части оставлены для докачки
    warning = Signal(str, str)                  # task_id, текст
    conflict = Signal(str, str)                 # task_id, занятое имя файла
    conflictSettled = Signal(str)               # task_id: ответа больше не ждём


class DownloadWorker(QRunnable):
    """Выполнение одной задачи от начала до конца."""

    def __init__(
        self,
        task: DownloadTask,
        settings: AppSettings,
        cookies: CookieService | None,
        ffmpeg_path: Path | None,
        ffprobe_path: Path | None,
    ) -> None:
        super().__init__()
        # Qt удаляет задачу после run(); пока она идёт, ссылку держит
        # менеджер очереди. С False PySide держал каждую загрузку ребёнком
        # пула до выхода из приложения (utils/threads.py).
        self.setAutoDelete(True)

        # The queue is the sole owner of its visible model. A running
        # attempt must not mutate it or observe later UI option changes.
        self.task = task.model_copy(deep=True)
        self.signals = WorkerSignals()

        self._settings = settings
        self._cookies = cookies
        self._cancel = Event()
        self._suspended = False
        # Что сохранено в папку человека: (основной файл, дополнительные).
        # Очередь при выходе берёт его отсюда — сигнал «готово» в этот
        # момент уже некому доставить.
        self.result: tuple[str, list[str]] | None = None
        self._ffmpeg = FFmpegService(ffmpeg_path)
        self._ffprobe = LocalMediaProbe(ffprobe_path)
        self._converter = Converter(self._ffmpeg, self._ffprobe)
        self._metadata = MetadataService(settings, cookies)

        self._temp_dir: Path | None = None
        self._last_emit = 0.0
        self._downloaded_files: list[Path] = []
        # Ответ пользователя на вопрос о совпавшем имени файла.
        self._answer = Event()
        self._answer_policy = ""
        # Что человек ответил на вопрос о совпавшем имени — только для этого
        # запуска. Записанный в задачу, ответ «Пропустить» навсегда менял её
        # политику, и «Повторить» пропускало снова, уже не спрашивая.
        self._conflict_answer = ""
        self._extra = {"task": task.id, "stage": "init"}
        self._thumbnail: HttpTransfer | None = None
        self._result_committed = False

    # ------------------------------------------------------------ управление

    def cancel(self) -> None:
        """Прервать задачу: останавливаются и yt-dlp, и FFmpeg."""
        self._cancel.set()
        self._ffmpeg.request_cancel()
        thumbnail = self._thumbnail
        if thumbnail is not None:
            thumbnail.cancel()
        # Задача могла ждать ответа о совпавшем имени — иначе отмена не
        # дошла бы до неё до самого истечения ожидания.
        self._answer.set()

    def suspend(self) -> None:
        """Остановить задачу до следующего запуска: скачанное остаётся на докачку.

        Выход из приложения — не «Отменить»: задача вернётся в очередь при
        следующем запуске (`QueueManager.restore_pending`), и каталог с
        недокачанными частями нужен ей, чтобы продолжить, а не начать с нуля.
        """
        self._suspended = True
        self.cancel()

    def answer_conflict(self, policy: str) -> None:
        """Принять ответ пользователя о совпавшем имени файла."""
        self._answer_policy = policy
        self._answer.set()

    @property
    def cancelled(self) -> bool:
        return self._cancel.is_set()

    def _check_cancel(self) -> None:
        if self._cancel.is_set():
            raise CancelledError()

    # ------------------------------------------------------------ основной цикл

    def run(self) -> None:
        task = self.task
        self.signals.started.emit(task.id)
        done = False
        outcome = ""
        failure: DownloadError | None = None

        try:
            self._temp_dir = prepare_task_dir(task.id)

            info = self._ensure_info()
            self._check_cancel()

            selection = self._build_selection(info)
            self._check_cancel()

            self._ensure_output_dir()
            self._settle_conflict(info, selection)
            self._check_cancel()

            self._verify_free_space(selection)

            if task.options.mode == DownloadMode.SEPARATE_TRACKS:
                main_path, extras = self._run_separate_tracks(info, selection)
            elif task.options.mode == DownloadMode.AUDIO_ONLY:
                main_path, extras = self._run_audio_only(info, selection)
            else:
                main_path, extras = self._run_video(info, selection)

            # Ролик уже в папке человека — задача закончена, и остановка после
            # этого ничего не отменяет. Проверка здесь превращала выход на
            # «Сохранении» в недокачанную задачу: после запуска «Продолжить»
            # качало ролик второй раз и клало рядом «(1)».
            # Shutdown читает результат напрямую, даже пока queued-сигнал
            # ещё некому доставить или уборка временной папки не закончена.
            self.result = (str(main_path), [str(p) for p in extras])
            self._set_stage(TaskStage.DONE)
            done = True

        except CancelledError:
            if self._suspended:
                # Каталог задачи не трогаем: в нём всё, что уже скачано.
                log.info("Задача остановлена до следующего запуска", extra={**self._extra, "stage": "suspend"})
                outcome = "suspended"
            else:
                log.info("Задача отменена", extra={**self._extra, "stage": "cancel"})
                self._set_stage(TaskStage.CANCELLED)
                outcome = "cancelled"

        except DownloadError as exc:
            failure = exc

        except Exception as exc:
            failure = classify(exc, url=task.url)

        finally:
            # Каталог убираем только за готовой задачей. У упавшей в нём всё
            # скачанное: ошибка сети советует «Повторить», и повтор обязан
            # докачать, а не начать с нуля. Каталог упавшей уберёт удаление
            # задачи из списка, «Очистить кеш» или уборка при запуске.
            if done:
                cleanup_task(task.id, keep_partial=False)
            elif outcome == "cancelled":
                cleanup_task(task.id, keep_partial=self._settings.download.keep_partial_on_cancel)

        # Terminal снимает владение папкой/worker в QueueManager. До него
        # должны закончиться все обращения старого поколения к её файлам.
        if done:
            assert self.result is not None
            self.signals.finished.emit(task.id, *self.result)
        elif outcome == "suspended":
            self.signals.suspended.emit(task.id)
        elif outcome == "cancelled":
            self.signals.cancelled.emit(task.id)
        elif failure is not None:
            self._fail(failure)

    def _fail(self, error: DownloadError) -> None:
        log.error(
            "Ошибка задачи (%s): %s",
            error.code.value,
            error.details[:300],
            extra={**self._extra, "stage": "error"},
        )
        self._set_stage(TaskStage.ERROR)
        self.signals.failed.emit(self.task.id, error.to_dict())

    # ------------------------------------------------------------ этапы

    def _ensure_info(self) -> MediaInfo:
        if self.task.media_info is not None and self.task.media_info.formats:
            return self.task.media_info

        self._set_stage(TaskStage.FETCHING_INFO)
        try:
            info = self._metadata.fetch(
                self.task.url, task_id=self.task.id, ffmpeg_path=self._ffmpeg.path,
                cancelled=self._cancel.is_set,
            )
        except DownloadError as exc:
            if self._cancel.is_set():
                raise CancelledError() from exc
            raise
        self.task.media_info = info
        self.signals.infoReady.emit(self.task.id, info)
        return info

    def _build_selection(self, info: MediaInfo) -> Selection:
        """Дорожки и операции — ровно те, что выбрал селектор по ключу задачи.

        Воркер больше не собирает ключ и не переписывает выбор по
        идентификаторам: второе решение с другой формулой склейки молча
        расходилось бы с тем, что человек видел на «Главной».
        """
        options = self.task.options
        selection = FormatSelector(info, audio_language=options.audio_language).select(
            options.mode,
            quality_key=quality_key_of(options),
            container=options.container,
            allow_transcode=options.allow_transcode,
            target_height=options.target_height,
        )

        if options.audio_language and options.mode != DownloadMode.VIDEO_ONLY:
            selected_audio = selection.audio or selection.video
            log.info(
                "Выбрана звуковая дорожка: язык=%s, формат=%s",
                selected_audio.language if selected_audio else options.audio_language,
                selected_audio.format_id if selected_audio else "—",
                extra=self._extra,
            )

        for warning in selection.warnings:
            self.signals.warning.emit(self.task.id, warning)
            log.warning(warning, extra=self._extra)

        return selection

    def _settle_conflict(self, info: MediaInfo, selection: Selection) -> None:
        """Спросить о совпавшем имени файла — до скачивания, а не после.

        Настройка «Спросить» до сих пор молча переименовывала: сигнал не
        отправлял никто. Спрашиваем здесь, потому что имя известно только
        после разбора и выбора формата, но байты ещё не качались — часа
        ожидания ради вопроса не будет.

        Ждём не бесконечно: пользователь мог отойти, а занятое место в
        очереди держит остальные задачи. По истечении срока поступаем как
        при «переименовать» — это единственный вариант, при котором ничего
        не теряется.
        """
        policy = self.task.options.conflict_policy
        if policy not in (ConflictPolicy.ASK, ConflictPolicy.SKIP):
            return

        stem, extension = self._main_name(info, selection)
        if not extension:
            return
        try:
            target, _skip = resolve_output_path(
                self._output_dir(), stem, extension,
                ConflictPolicy.SKIP,   # только проверка: имя занято или нет
            )
            if not target.exists():
                return
        except OSError as exc:
            # Отказ диска на самой проверке (длинный путь, нет доступа)
            # сохранить файл всё равно не даст — говорим об этом сразу, до
            # скачивания, и понятными словами.
            raise output_error(exc, url=self.task.url) from exc

        if policy == ConflictPolicy.SKIP:
            self._skip_existing(target)

        log.info(
            "Имя занято, спрашиваю пользователя: %s", target.name, extra=self._extra
        )
        self._answer.clear()
        self._answer_policy = ""
        self.signals.conflict.emit(self.task.id, target.name)

        if not self._answer.wait(CONFLICT_ANSWER_TIMEOUT):
            log.info("Ответа не дождались, сохраняю под новым именем", extra=self._extra)
        # Ответ пришёл, срок вышел или задачу отменили — окно вопроса больше
        # не нужно. Без этого оно висело после срока, а вопросы других задач
        # копились за ним.
        self.signals.conflictSettled.emit(self.task.id)
        self._check_cancel()

        chosen = self._answer_policy or ConflictPolicy.RENAME
        self._conflict_answer = chosen
        if chosen == ConflictPolicy.SKIP:
            self._skip_existing(target)

    def _main_name(self, info: MediaInfo, selection: Selection) -> tuple[str, str]:
        """Основа и расширение главного файла — до скачивания, для вопроса о совпадении.

        У отдельных дорожек главный файл — «Название [video]»: проверка
        смотрела на «Название.mp4», и «Спросить» не спрашивало никогда.
        """
        if self.task.options.mode != DownloadMode.SEPARATE_TRACKS:
            return self._build_stem(info, selection), self._final_extension(selection)
        video = selection.video
        stem = _track_stem(self._track_base(info, selection), "video")
        return stem, (video.extension or video.container) if video else ""

    def _track_base(self, info: MediaInfo, selection: Selection) -> str:
        """Основа имени дорожек — с местом под метку « [video]» / « [audio]».

        Основу режут по пределам имени и пути. Метка приклеивается после, и
        при длинном названии повторная обрезка в `resolve_output_path`
        срезала её: обе дорожки получали одно имя, а при «Перезаписать»
        звук ложился поверх видео.
        """
        label = max(len(_track_stem("", name)) for name in ("video", "audio"))
        return sanitize_filename(
            self._build_stem(info, selection),
            max_units=stem_room(self._output_dir()) - label,
            max_bytes=MAX_STEM_BYTES - label,
        )

    def _effective_policy(self) -> str:
        """Как класть файл при совпавшем имени: ответ человека сильнее настройки.

        «Спросить» сюда приходит уже отвеченным — вопрос задан в
        `_settle_conflict` до скачивания, и раз байты качались, человек
        согласился: остаётся положить файл, не затирая соседний.
        """
        policy = self._conflict_answer or self.task.options.conflict_policy or ConflictPolicy.RENAME
        return ConflictPolicy.RENAME if policy == ConflictPolicy.ASK else policy

    def _skip_existing(self, target: Path) -> None:
        """Пропустить загрузку: файл с таким именем уже есть.

        Проверка стоит до скачивания намеренно. Прежде «Пропустить»
        означало «скачать целиком и выбросить», а в историю попадала запись
        о чужом файле — том самом, который лежал в папке до нас.
        """
        log.info("Файл уже есть, загрузка пропущена: %s", target.name, extra=self._extra)
        self.signals.warning.emit(
            self.task.id, f"«{target.name}» уже есть в папке загрузок — загрузка пропущена"
        )
        raise CancelledError()

    def _ensure_output_dir(self) -> None:
        """Папка загрузок должна быть доступна до скачивания, а не после.

        Флешку вынули или сетевой диск отвалился — прежде это выяснялось
        на стадии «Сохранение», когда ролик уже скачан целиком. Пользователь
        терял время и трафик, а видел «Не удалось выполнить операцию»:
        ошибка Windows «путь не найден» не подходила ни под одну категорию.
        """
        try:
            self._output_dir()
        except OSError as exc:
            raise output_error(
                exc, url=self.task.url, when_unknown=ErrorCode.OUTPUT_DIR_MISSING
            ) from exc

    def _final_extension(self, selection: Selection, downloaded: Path | None = None) -> str:
        """Расширение файла в папке человека. Одно правило на два вопроса.

        До скачивания им проверяют, занято ли имя (``downloaded`` ещё
        нет); после — им же кладут файл. Пока это были две записи, они
        расходились: для ``m4a`` при исходнике ``.mp4`` проверка смотрела
        на ``Название.m4a``, а файл ложился как ``Название.mp4`` — и
        «Спросить» не спрашивало, «Пропустить» не пропускало.
        """
        options = self.task.options
        if options.mode != DownloadMode.AUDIO_ONLY:
            if downloaded is not None and downloaded.suffix:
                return downloaded.suffix.lstrip(".")
            return selection.container or "mp4"

        target = options.audio_format
        if target and target != "original":
            return target
        # «Как в источнике»: после скачивания расширение известно точно, до
        # него — из выбранной дорожки, а без неё имя предсказать нечем.
        if downloaded is not None:
            return downloaded.suffix.lstrip(".").lower() or "m4a"
        source = selection.audio
        return (source.extension or source.container or "m4a") if source else ""

    def _verify_free_space(self, selection: Selection) -> None:
        estimated = selection.estimated_size or 0
        target = self._output_dir()

        # Проверять только папку загрузок было мало: качается, объединяется
        # и пережимается всё во временном каталоге, а он почти всегда на
        # системном диске. Ролик на 40 ГБ «влезал» на просторный D: и
        # заполнял C: до нуля — с этого начинает сыпаться вся Windows.
        # Запас во временном каталоге больше: там одновременно лежат
        # исходник и результат каждого преобразования.
        places = (
            (paths.temp_root(), max(64 * 1024 * 1024, int(estimated * 2.2))),
            (target, max(64 * 1024 * 1024, int(estimated * 1.1))),
        )
        try:
            # temp и папка загрузок могут быть на одном томе: их будущие
            # копии тогда занимают общий свободный объём, а не два разных.
            paths.require_free_space(list(places))
        except OSError as exc:
            raise output_error(exc, url=self.task.url) from exc

    # ------------------------------------------------------------ сценарий: видео

    def _run_video(self, info: MediaInfo, selection: Selection) -> tuple[Path, list[Path]]:
        assert self._temp_dir is not None
        options = self.task.options

        # Coub хранит короткую видеопетлю отдельно от полной музыки.
        # yt-dlp склеивает их обычным `-c copy`: дорожки остаются разной
        # длины, поэтому после картинки бывает один звук или наоборот.
        # Скачиваем их отдельно и повторяем короткую дорожку до конца
        # длинной: ролик идёт столько, сколько идёт самая длинная.
        is_coub = info.platform.casefold() == "coub" or info.extractor.casefold() == "coub"
        coub_pair = (
            is_coub
            and options.mode == DownloadMode.VIDEO_AUDIO
            and selection.video is not None
            and selection.audio is not None
        )
        if coub_pair:
            assert selection.video is not None and selection.audio is not None
            self._set_stage(TaskStage.DOWNLOADING_VIDEO)
            video_file = self._download_single(selection.video, "video")
            self._check_cancel()
            self._set_stage(TaskStage.DOWNLOADING_AUDIO)
            audio_file = self._download_single(selection.audio, "audio")
            self._check_cancel()
            self._set_stage(TaskStage.MERGING)
            merge_container = "mkv" if selection.needs_transcode else selection.container
            downloaded = self._temp_dir / f"media.{merge_container or 'mp4'}"
            merged = self._converter.merge_to_longest_track(
                video_file,
                audio_file,
                downloaded,
                on_progress=self._ffmpeg_progress,
            )
            if merged.cancelled:
                raise CancelledError()
            if not merged.success:
                raise transcode_error(merged.error)
        else:
            self._set_stage(TaskStage.DOWNLOADING_VIDEO)
            # Несовместимые дорожки сначала складываем в MKV. Просьба сразу
            # собрать H.264/MP3 в WebM падает ещё внутри yt-dlp, не доходя
            # до нашего обязательного преобразования контейнера.
            merge_output = "mkv" if selection.needs_transcode else selection.container
            downloaded = self._download(selection, merge_output=merge_output)
        self._check_cancel()
        self._download_requested_subtitles()
        self._check_cancel()

        current = downloaded

        # Уменьшение разрешения и/или приведение кодеков к контейнеру.
        if selection.needs_transcode:
            self._set_stage(TaskStage.CONVERTING)
            converted = self._temp_dir / f"converted.{selection.container}"
            result = self._converter.fit_container(
                current,
                converted,
                target_width=selection.target_width,
                target_height=selection.target_height,
                add_padding=options.add_padding,
                allow_upscale=options.allow_upscale,
                hardware=options.hardware_acceleration,
                faststart=self._settings.video.faststart,
                on_progress=self._ffmpeg_progress,
                protected_video=True,
            )
            if result.cancelled:
                raise CancelledError()
            if not result.success:
                raise transcode_error(result.error)
            if result.warning:
                self.signals.warning.emit(self.task.id, result.warning)
            current = converted
        elif options.container != "original" and current.suffix.lower() != f".{selection.container}":
            # Готовый файл одним куском yt-dlp не склеивает и выбранный
            # контейнер к нему не применяет: вместо MKV оставался mp4.
            current = self._repack(current, selection.container)

        # Режим «видео без звука»: убрать дорожку, если она осталась.
        if options.mode == DownloadMode.VIDEO_ONLY:
            probe = self._ffprobe.probe(current, stop=self._cancel)
            # FFprobe возвращает None и при ошибке, и при штатной отмене.
            # Отмена важнее сообщения о непроверенной звуковой дорожке.
            self._check_cancel()
            if probe is None:
                # `None` означает не «звука нет», а что FFprobe не
                # запустился, завис, не прочитал контейнер или вернул
                # негодный ответ. Публиковать непроверенный исходник нельзя:
                # он может по-прежнему содержать звуковую дорожку.
                raise DownloadError(
                    ErrorCode.TRANSCODE_FAILED,
                    f"FFprobe не смог проверить звуковые дорожки: {current.name}",
                    message="Не удалось проверить звуковые дорожки видео.",
                )
            if probe.has_audio:
                self._set_stage(TaskStage.CONVERTING)
                muted = self._temp_dir / f"muted.{selection.container}"
                result = self._converter.strip_audio(current, muted, on_progress=self._ffmpeg_progress)
                # Отмена на любом преобразовании обязана останавливать
                # задачу. Иначе «Отмена» лишь пропускала этап, файл
                # доезжал до папки загрузок, а очередь показывала
                # «Отменено»: файл есть, записи о нём нет.
                if result.cancelled:
                    raise CancelledError()
                if result.success:
                    current = muted
                else:
                    # Публиковать исходник нельзя: пользователь явно выбрал
                    # видео без звука, а предупреждение превращало отказ
                    # FFmpeg в ложное «Готово» с аудиодорожкой.
                    failure = transcode_error(result.error)
                    if failure.code is ErrorCode.TRANSCODE_FAILED:
                        raise DownloadError(
                            failure.code,
                            failure.details,
                            message="Не удалось убрать звуковую дорожку.",
                        )
                    raise failure

        # Субтитры.
        subtitle_files = self._collect_subtitles()
        # То, что не оказалось внутри результата, обязано попасть рядом с
        # ним. Ошибка FFmpeg и выбор нескольких дорожек для наложения не
        # должны превращать скачанные субтитры во временный мусор.
        sidecar_subtitles = list(subtitle_files)
        if subtitle_files and options.subtitle_embed:
            self._set_stage(TaskStage.CONVERTING)
            with_subs = self._temp_dir / f"subbed.{selection.container}"
            result = self._converter.embed_subtitles(
                current, subtitle_files, with_subs, on_progress=self._ffmpeg_progress,
            )
            if result.cancelled:
                raise CancelledError()
            if result.success:
                current = with_subs
                sidecar_subtitles = []
            else:
                self.signals.warning.emit(
                    self.task.id,
                    f"Субтитры не встроены, сохраню рядом с видео: {result.error}",
                )
        elif subtitle_files and options.subtitle_burn_in:
            self._set_stage(TaskStage.CONVERTING)
            burned = self._temp_dir / f"burned.{selection.container}"
            result = self._converter.burn_subtitles(
                current, subtitle_files[0], burned,
                hardware=options.hardware_acceleration, on_progress=self._ffmpeg_progress,
            )
            if result.cancelled:
                raise CancelledError()
            if result.success:
                current = burned
                # В изображение можно разумно наложить только одну
                # дорожку. Остальные сохраняем как отдельные файлы.
                sidecar_subtitles = subtitle_files[1:]
            else:
                self.signals.warning.emit(
                    self.task.id,
                    f"Субтитры не наложены, сохраню рядом с видео: {result.error}",
                )

        # FFmpeg мог успешно завершиться одновременно с нажатием «Отмена»:
        # тогда его собственный result.cancelled ещё ложен, но публиковать
        # файл уже нельзя. Последняя проверка перед границей сохранения
        # закрывает это окно для любого из преобразований выше.
        self._check_cancel()
        self._set_stage(TaskStage.SAVING)
        extension = self._final_extension(selection, current)
        final = self._move_to_output(current, info, extension, selection)

        extras: list[Path] = []
        if sidecar_subtitles:
            extras.extend(self._move_extras(sidecar_subtitles, final))
        extras.extend(self._save_side_files(info, final))

        return final, extras

    def _repack(self, source: Path, container: str) -> Path:
        """Переложить готовый ролик в выбранный контейнер без перекодирования.

        Не подошли дорожки — ролик не теряем: остаётся исходный контейнер,
        а человеку говорим, почему расширение не то, что он выбрал.
        """
        assert self._temp_dir is not None
        self._set_stage(TaskStage.CONVERTING)
        target = self._temp_dir / f"repacked.{container}"
        result = self._converter.repack(
            source, target, faststart=self._settings.video.faststart,
            on_progress=self._ffmpeg_progress,
        )
        if result.cancelled:
            raise CancelledError()
        if result.success:
            return target
        log.warning("Контейнер %s не применён: %s", container, result.error, extra=self._extra)
        self.signals.warning.emit(
            self.task.id,
            f"Дорожки источника не помещаются в {container.upper()} без перекодирования — "
            f"сохраню как {source.suffix.lstrip('.').upper()}",
        )
        return source

    # ------------------------------------------------------------ сценарий: аудио

    def _run_audio_only(self, info: MediaInfo, selection: Selection) -> tuple[Path, list[Path]]:
        assert self._temp_dir is not None
        options = self.task.options

        self._set_stage(TaskStage.DOWNLOADING_AUDIO)
        downloaded = self._download(selection, audio_only=True)
        self._check_cancel()

        target_format = options.audio_format
        source_ext = downloaded.suffix.lstrip(".").lower()

        probe = self._ffprobe.probe(downloaded, stop=self._cancel)
        self._check_cancel()
        same_container = target_format in {"original", source_ext} or (
            target_format == "m4a" and source_ext in {"m4a", "mp4"}
        )
        # Совпадение суффикса не доказывает, что внутри нет видеопотока.
        # Неизвестный состав также проходит явное извлечение, не raw copy.
        if (same_container and probe is not None and not probe.has_video
                and not options.normalize_audio):
            final_ext = self._final_extension(selection, downloaded)
            current = downloaded
            if options.embed_metadata or options.embed_thumbnail:
                tagged = self._temp_dir / f"tagged.{final_ext}"
                result = self._converter.embed_metadata(
                    downloaded, tagged, self._build_tags(info),
                    cover_path=self._download_thumbnail(info) if options.embed_thumbnail else None,
                    on_progress=self._ffmpeg_progress,
                )
                if result.cancelled:
                    raise CancelledError()
                if result.success:
                    current = tagged
                else:
                    # Человек просил теги и обложку — молча отдать файл без
                    # них нельзя: снаружи это «встроилось», а внутри пусто.
                    self.signals.warning.emit(
                        self.task.id, f"Метаданные не встроены: {result.error}"
                    )
        else:
            if not self._ffmpeg.available:
                raise DownloadError(
                    ErrorCode.FFMPEG_MISSING,
                    "Преобразование звука невозможно без FFmpeg",
                )
            self._set_stage(TaskStage.CONVERTING)
            final_ext = (
                self._final_extension(selection, downloaded)
                if target_format == "original" else target_format
            )
            current = self._temp_dir / f"audio.{final_ext}"
            cover = self._download_thumbnail(info) if options.embed_thumbnail else None
            result = self._converter.extract_audio(
                downloaded,
                current,
                audio_format="m4a" if target_format == "mp4" else target_format,
                bitrate=options.audio_bitrate,
                normalize=options.normalize_audio,
                tags=self._build_tags(info) if options.embed_metadata else None,
                cover_path=cover,
                on_progress=self._ffmpeg_progress,
                probe=probe,
                protected_audio="task" if cover is None and final_ext in AUDIO_MUXER_FOR_FORMAT else False,
            )
            if result.cancelled:
                raise CancelledError()
            if not result.success:
                raise transcode_error(result.error)
            if result.warning:
                self.signals.warning.emit(self.task.id, result.warning)

        self._check_cancel()
        self._set_stage(TaskStage.SAVING)
        final = self._move_to_output(current, info, final_ext, selection)
        return final, self._save_side_files(info, final)

    # ------------------------------------------------------------ сценарий: отдельные дорожки

    def _run_separate_tracks(self, info: MediaInfo, selection: Selection) -> tuple[Path, list[Path]]:
        """Сохранить видео и аудио двумя файлами: ``Название [video].mp4`` и ``[audio].m4a``."""
        assert self._temp_dir is not None

        video_format = selection.video
        # A combined video can already carry the selected language. The
        # optional separate-audio fallback must obey that same selector.
        audio_format = selection.audio or FormatSelector(
            info, audio_language=self.task.options.audio_language,
        ).select(DownloadMode.AUDIO_ONLY).audio

        if video_format is None:
            raise DownloadError(ErrorCode.FORMAT_UNAVAILABLE, "Видеодорожка не найдена")

        self._set_stage(TaskStage.DOWNLOADING_VIDEO)
        video_file = self._download_single(video_format, "video")
        self._check_cancel()

        audio_file: Path | None = None
        if audio_format is not None:
            self._set_stage(TaskStage.DOWNLOADING_AUDIO)
            audio_file = self._download_single(audio_format, "audio")
        else:
            self.signals.warning.emit(
                self.task.id, "У источника нет отдельной аудиодорожки — сохранено только видео"
            )
        self._check_cancel()
        # Отмеченные субтитры обещаны и в этом режиме: раньше их молча
        # выбрасывали, задача кончалась «Готово» без единого слова.
        self._download_requested_subtitles()
        self._check_cancel()

        self._set_stage(TaskStage.SAVING)
        base_stem = self._track_base(info, selection)

        tracks = [(video_file, _track_stem(base_stem, "video"))]
        if audio_file is not None:
            tracks.append((audio_file, _track_stem(base_stem, "audio")))
        published = self._place_tracks(tracks)
        video_final, extras = published[0], published[1:]

        extras.extend(self._move_extras(self._collect_subtitles(), video_final))
        extras.extend(self._save_side_files(info, video_final))
        return video_final, extras

    # ------------------------------------------------------------ загрузка

    def _download(
        self,
        selection: Selection,
        *,
        audio_only: bool = False,
        merge_output: str = "",
    ) -> Path:
        """Скачать выбранные дорожки через yt-dlp. Возвращает путь к файлу."""
        assert self._temp_dir is not None

        options = [
            "-o", str(self._temp_dir / "media.%(ext)s"),
            "-f", selection.format_selector,
            "--paths", f"temp:{self._temp_dir}",
            # Одна задача — один ролик. `--no-playlist` спасает только от
            # ссылки «ролик внутри плейлиста»: адрес самого плейлиста
            # всё равно развернулся бы в десятки роликов, которые
            # писались бы поверх одного и того же `media.*` — часы
            # трафика и заполненный системный диск ради одного файла.
            # Плейлист целиком разбирается отдельно и ставится в
            # очередь по задаче на ролик.
            "--playlist-items", "1",
        ]

        if not audio_only and selection.needs_merge and merge_output:
            options += ["--merge-output-format", merge_output]

        if not self._ffmpeg.available and selection.needs_merge:
            raise DownloadError(
                ErrorCode.FFMPEG_MISSING,
                "Для объединения видео и аудио требуется FFmpeg",
            )

        log.info(
            "Скачивание формата %s", selection.format_selector,
            extra={**self._extra, "stage": "download"},
        )

        result_path = self._execute_ytdlp(options)
        self._downloaded_files.append(result_path)
        return result_path

    def _download_single(self, fmt: MediaFormat, label: str) -> Path:
        """Скачать одну конкретную дорожку без объединения."""
        assert self._temp_dir is not None

        return self._execute_ytdlp([
            "-o", str(self._temp_dir / f"{label}.%(ext)s"),
            "-f", fmt.format_id,
            "--paths", f"temp:{self._temp_dir}",
        ])

    def _execute_ytdlp(self, options: Sequence[str]) -> Path:
        """Вызвать yt-dlp и определить фактический путь результата."""
        assert self._temp_dir is not None

        before = self._snapshot_temp()
        report = ytdlp_cli.fresh_report(self._temp_dir)
        self._run_ytdlp([*options, *report])

        # Первое слово за yt-dlp: где файл, знает только она. Догадка по
        # каталогу — запасной путь на случай, если сказать не успела.
        produced, _title = ytdlp_cli.reported_file(self._temp_dir)
        if produced is None:
            log.warning(
                "yt-dlp не доложила, куда сохранила файл — ищу сам", extra=self._extra
            )
            produced = self._find_result(before)
        if produced is None:
            raise DownloadError(
                ErrorCode.UNKNOWN,
                "yt-dlp завершился, но файл не найден во временном каталоге",
            )
        return produced

    def _run_ytdlp(self, options: Sequence[str]) -> None:
        """Запустить yt-dlp с общей отменой, cookies и разбором ошибки."""
        common = ytdlp_cli.base_arguments(
            self._settings, self._cookies, ffmpeg_path=self._ffmpeg.path
        )

        def fetch(prepared: Sequence[str]) -> None:
            done = ytdlp_cli.run_download(
                [*prepared, "--", self.task.url],
                on_progress=self._on_progress,
                on_stage=self._on_postprocessor,
                cancelled=self._cancel.is_set,
                task_id=self.task.id,
            )
            if done.returncode != 0 and not self._cancel.is_set():
                raise classify(ytdlp_cli.explain(done), url=self.task.url)

        try:
            ytdlp_cli.answer_or_explain(
                [*common, *options], fetch, cookies=self._cookies, url=self.task.url
            )
        except DownloadError as exc:
            if self._cancel.is_set():
                raise CancelledError() from exc
            raise

        self._check_cancel()

    def _snapshot_temp(self) -> set[Path]:
        assert self._temp_dir is not None
        return {p for p in self._temp_dir.iterdir() if p.is_file()}

    def _find_result(self, before: set[Path]) -> Path | None:
        """Найти созданный медиафайл, игнорируя служебные и частичные."""
        assert self._temp_dir is not None

        ignored_suffixes = {".part", ".ytdl", ".temp", ".json", ".description", ".txt"}
        subtitle_suffixes = set(SUBTITLE_SUFFIXES)
        image_suffixes = set(COVER_SUFFIXES)

        candidates = [
            path
            for path in self._temp_dir.iterdir()
            if path.is_file()
            and path.suffix.lower() not in ignored_suffixes | subtitle_suffixes | image_suffixes
        ]

        fresh = [p for p in candidates if p not in before]
        pool = fresh or candidates
        if not pool:
            return None
        return max(pool, key=lambda p: p.stat().st_size)

    # ------------------------------------------------------------ прогресс

    def _on_progress(self, status: ytdlp_cli.Progress) -> None:
        """Доклад yt-dlp о ходе работы. Идёт часто — показываем реже."""
        if self._cancel.is_set():
            # Процесс останавливает сам `run_download`: он читает этот же
            # признак между строками доклада.
            return

        if status.status == "finished":
            # yt-dlp в этом докладе называет и скачанное, и итог. Нули здесь
            # показывали бы «100 % · 0 Б из 24 МБ» на готовой задаче.
            self._emit_progress(1.0, status.downloaded, status.total or None, None, None)
            return
        if status.status != "downloading":
            return

        now = time.monotonic()
        if now - self._last_emit < _PROGRESS_INTERVAL:
            return
        self._last_emit = now

        downloaded = status.downloaded
        total_int = status.total or None

        fraction = (downloaded / total_int) if total_int else 0.0
        self._emit_progress(
            min(fraction, 0.999),
            downloaded,
            total_int,
            status.speed or None,
            status.eta or None,
            fragment_index=status.fragment or None,
            fragment_count=status.fragments or None,
        )

    def _on_postprocessor(self, name: str) -> None:
        """Чем yt-dlp занята после загрузки — это видно человеку строкой."""
        if self._cancel.is_set():
            return
        if "Merger" in name:
            self._set_stage(TaskStage.MERGING)
        elif "Audio" in name or "Convert" in name:
            self._set_stage(TaskStage.CONVERTING)

    def _ffmpeg_progress(self, fraction: float, stage: str) -> None:
        """Callback FFmpeg. ``fraction < 0`` — прогресс неизвестен."""
        if self._cancel.is_set():
            return
        if fraction < 0:
            self.signals.progress.emit(
                self.task.id,
                {"percent": -1.0, "stage": self.task.stage.value, "message": stage},
            )
            return
        self.signals.progress.emit(
            self.task.id,
            {
                "percent": round(fraction * 100, 1),
                "stage": self.task.stage.value,
                "message": stage,
            },
        )

    def _emit_progress(
        self,
        fraction: float,
        downloaded: int,
        total: int | None,
        speed: float | None,
        eta: float | None,
        *,
        fragment_index: int | None = None,
        fragment_count: int | None = None,
    ) -> None:
        payload = {
            "percent": round(fraction * 100, 1),
            "downloadedBytes": downloaded,
            "totalBytes": total or 0,
            "speed": float(speed) if speed else 0.0,
            "eta": float(eta) if eta else 0.0,
            "stage": self.task.stage.value,
            "fragmentIndex": fragment_index or 0,
            "fragmentCount": fragment_count or 0,
        }
        self.signals.progress.emit(self.task.id, payload)

    def _set_stage(self, stage: TaskStage) -> None:
        self.task.stage = stage
        self._extra["stage"] = stage.value
        self.signals.stageChanged.emit(self.task.id, stage.value)

    # ------------------------------------------------------------ файлы результата

    def _build_stem(self, info: MediaInfo, selection: Selection) -> str:
        options = self.task.options
        width, height = info.source_resolution
        if selection.target_width and selection.target_height:
            width, height = selection.target_width, selection.target_height
        elif selection.video:
            width = selection.video.width or width
            height = selection.video.height or height

        values = build_template_values(
            title=info.title,
            author=info.author,
            platform=info.platform,
            media_id=info.id,
            upload_date=info.upload_date,
            width=width,
            height=height,
            fps=selection.video.fps if selection.video else info.fps,
            container=selection.container,
            playlist=info.playlist_title,
            duration=info.duration,
            quality=options.quality_label,
        )
        # Основу мерим и папкой назначения: в глубокой папке не влез бы путь.
        stem = apply_template(FILENAME_TEMPLATE, values)
        return sanitize_filename(stem, max_units=stem_room(self._output_dir()))

    def _output_dir(self) -> Path:
        raw = self.task.options.output_directory or str(
            self._settings.general.resolved_download_dir()
        )
        directory = Path(raw)
        directory.mkdir(parents=True, exist_ok=True)
        return directory

    def _move_to_output(
        self, source: Path, info: MediaInfo, extension: str, selection: Selection
    ) -> Path:
        stem = self._build_stem(info, selection)
        return self._place_file(source, stem, extension)

    def _place_file(self, source: Path, stem: str, extension: str) -> Path:
        directory = self._output_dir()
        target = directory / f"{sanitize_filename(stem)}.{extension.lstrip('.')}"
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            target = self._publish_file(source, target)
        except OSError as exc:
            raise output_error(exc, url=self.task.url) from exc

        log.info("Сохранено: %s", target.name, extra={**self._extra, "stage": "save"})
        return target

    def _place_tracks(self, tracks: list[tuple[Path, str]]) -> list[Path]:
        """Подготовить все дорожки до общей, уже неотменяемой публикации."""
        directory = self._output_dir()
        prepared: list[tuple[Path, Path, Path, bool]] = []
        try:
            for source, stem in tracks:
                target = directory / f"{sanitize_filename(stem)}{source.suffix}"
                temporary, moved = self._prepare_file(source, target)
                prepared.append((source, target, temporary, moved))
            self._check_cancel()
            finals = publish_ready_many(
                [(temporary, target) for _source, target, temporary, _moved in prepared],
                self._effective_policy(),
            )
        except (OSError, CancelledError) as exc:
            for source, _target, temporary, moved in reversed(prepared):
                self._restore_prepared(source, temporary, moved)
            if isinstance(exc, OSError):
                raise output_error(exc, url=self.task.url) from exc
            raise
        # После commit отмена/ошибка удаления исходной копии не превращает
        # уже готовый набор в задачу для повторного скачивания.
        self._result_committed = True
        for source, _target, _temporary, moved in prepared:
            if not moved:
                self._discard_published_source(source)
        for final in finals:
            log.info("Сохранено: %s", final.name, extra={**self._extra, "stage": "save"})
        return finals

    def _move_extras(self, files: list[Path], main_file: Path) -> list[Path]:
        """Перенести субтитры рядом с основным файлом."""
        result: list[Path] = []
        effective = self._effective_policy()
        manual_tags = {subtitle_tag(path) for path in files if not _is_automatic(path)}
        for path in files:
            language = subtitle_tag(path)
            if language and _is_automatic(path) and language in manual_tags:
                # Ручные и автоматические одного языка: без пометки вторые
                # ложились как «Название (1).en.srt» — к чужому имени.
                language = f"{language}-auto"
            # Метка языка едет с расширением, а не с основой: основу режут по
            # длине, и у длинного названия «.ru» отрезалось — а при
            # «Перезаписать» второй язык ложился поверх первого.
            tail = f".{language}{path.suffix}" if language else path.suffix
            # Выбор имени тоже спрашивает диск и может получить отказ: он в
            # той же защите, что и запись, — ролик уже сохранён, теряются
            # только субтитры.
            try:
                target, skip = resolve_output_path(
                    main_file.parent, main_file.stem, tail, effective
                )
                if skip:
                    log.info(
                        "Субтитры уже существуют, файл пропущен: %s",
                        target.name,
                        extra=self._extra,
                    )
                    continue
                target = self._publish_sidecar(path, target)
                result.append(target)
            except OSError as exc:
                self._side_file_lost("субтитры", exc)
        return result

    def _publish_sidecar(self, source: Path, target: Path) -> Path:
        """Атомарно опубликовать дополнительный файл рядом с результатом."""
        # Основной файл к этому моменту уже опубликован. Поздняя отмена не
        # должна оставлять готовый ролик без записи в истории: дополнительные
        # файлы спокойно доводим до конца.
        return self._publish_file(source, target, cancellable=False)

    def _publish_file(
        self,
        source: Path,
        target: Path,
        *,
        cancellable: bool = True,
    ) -> Path:
        """Опубликовать файл, не повреждая прежний target при любом отказе."""
        temporary, moved = self._prepare_file(source, target, cancellable=cancellable)
        try:
            final = publish_ready(temporary, target, self._effective_policy())
        except OSError:
            self._restore_prepared(source, temporary, moved)
            raise
        if not moved:
            self._discard_published_source(source)
        return final

    def _prepare_file(
        self, source: Path, target: Path, *, cancellable: bool = True,
    ) -> tuple[Path, bool]:
        """Полностью сформировать файл на томе назначения до публикации."""
        temporary = target.with_name(f".{target.name}.{self.task.id}.mda-part")
        temporary.unlink(missing_ok=True)
        moved = False
        try:
            if cancellable:
                self._check_cancel()
            try:
                source.replace(temporary)
                moved = True
            except OSError:
                # Другой том: сначала целиком копируем в скрытый временный
                # файл. Старый target остаётся нетронутым до os.replace.
                self._copy_for_publish(source, temporary, cancellable=cancellable)
            # Междисковая копия большого ролика может закончиться уже после
            # нажатия «Отмена». Не заменяем готовый файл результатом задачи,
            # которую очередь считает отменённой.
            if cancellable:
                self._check_cancel()
            # На Windows os.fsync() требует дескриптор, открытый на запись.
            # Файл уже полностью сформирован, поэтому режим r+b ничего в нём
            # не меняет, но позволяет гарантированно сбросить данные на диск.
            with temporary.open("r+b") as saved:
                os.fsync(saved.fileno())
            if cancellable:
                self._check_cancel()
            return temporary, moved
        except (OSError, CancelledError):
            self._restore_prepared(source, temporary, moved)
            raise

    def _restore_prepared(self, source: Path, temporary: Path, moved: bool) -> None:
        try:
            if moved and temporary.exists():
                temporary.replace(source)
            else:
                temporary.unlink(missing_ok=True)
        except OSError:
            log.warning("Не удалось убрать временный результат %s", temporary.name, extra=self._extra)

    def _discard_published_source(self, source: Path) -> None:
        try:
            source.unlink(missing_ok=True)
        except OSError:
            log.warning("Готовый файл сохранён, исходник остался для уборки: %s", source.name, extra=self._extra)

    def _copy_for_publish(
        self,
        source: Path,
        target: Path,
        *,
        cancellable: bool,
    ) -> None:
        """Копировать между томами кусками, чтобы «Отмена» не ждала весь файл."""
        with source.open("rb") as incoming, target.open("xb") as outgoing:
            while True:
                if cancellable:
                    self._check_cancel()
                chunk = incoming.read(4 * 1024 * 1024)
                if not chunk:
                    break
                if cancellable:
                    self._check_cancel()
                outgoing.write(chunk)
        shutil.copystat(source, target)

    def _publish_text(self, text: str, target: Path) -> Path:
        """Атомарно записать текстовый sidecar рядом с готовым роликом."""
        temporary = target.with_name(f".{target.name}.{self.task.id}.mda-part")
        temporary.unlink(missing_ok=True)
        try:
            with temporary.open("w", encoding="utf-8") as saved:
                saved.write(text)
                saved.flush()
                os.fsync(saved.fileno())
            return publish_ready(temporary, target, self._effective_policy())
        except OSError:
            with contextlib.suppress(OSError):
                temporary.unlink(missing_ok=True)
            raise

    def _sidecar_target(self, main_file: Path, extension: str) -> tuple[Path, bool]:
        """Имя дополнительного файла по той же политике, что у ролика."""
        return resolve_output_path(
            main_file.parent, main_file.stem, extension, self._effective_policy()
        )

    def _save_side_files(self, info: MediaInfo, main_file: Path) -> list[Path]:
        """Обложка и описание рядом с файлом, если это включено в настройках."""
        self._result_committed = True
        result: list[Path] = []
        options = self.task.options

        if options.write_thumbnail:
            cover = self._download_thumbnail(info)
            if cover is not None:
                try:
                    target, skip = self._sidecar_target(main_file, cover.suffix)
                    if skip:
                        log.info(
                            "Обложка уже существует, файл пропущен: %s",
                            target.name,
                            extra=self._extra,
                        )
                    elif target != main_file:
                        target = self._publish_sidecar(cover, target)
                        result.append(target)
                except OSError as exc:
                    self._side_file_lost("обложку", exc)

        if options.write_description and info.description:
            try:
                target, skip = self._sidecar_target(main_file, ".txt")
                if skip:
                    log.info(
                        "Описание уже существует, файл пропущен: %s",
                        target.name,
                        extra=self._extra,
                    )
                    return result
                target = self._publish_text(info.description, target)
                result.append(target)
            except OSError as exc:
                self._side_file_lost("описание", exc)

        return result

    def _side_file_lost(self, what: str, error: OSError) -> None:
        """Побочный файл не сохранился — человек просил его и должен знать.

        Молчать нельзя: без строки в журнале жалобу «обложки нет» нечем
        разбирать, а без предупреждения человек не узнает вовсе.
        """
        log.warning("Не удалось сохранить %s: %s", what, error, extra=self._extra)
        self.signals.warning.emit(self.task.id, f"Не удалось сохранить {what} рядом с файлом")

    # ------------------------------------------------------------ вспомогательное

    def _subtitle_options(self, languages: list[str], *, automatic: bool) -> list[str]:
        """Точный запрос одного вида субтитров к yt-dlp."""
        if not languages:
            return []
        shape = self.task.options.subtitle_format or "srt"
        return [
            "--write-auto-subs" if automatic else "--write-subs",
            "--sub-langs", ",".join(languages),
            "--sub-format", shape,
            "--convert-subs", shape,
        ]

    def _subtitle_requests(self) -> tuple[list[str], list[str]]:
        """Ручные и автоматические языки, включая задачи прошлой версии."""
        options = self.task.options
        manual = list(dict.fromkeys(options.subtitle_manual_languages))
        automatic = list(dict.fromkeys(options.subtitle_automatic_languages))
        if not manual and not automatic:
            if options.subtitle_write_manual:
                manual = list(dict.fromkeys(options.subtitle_languages))
            if options.subtitle_write_automatic:
                automatic = list(dict.fromkeys(options.subtitle_languages))
        return manual, automatic

    def _download_requested_subtitles(self) -> None:
        """Скачать каждый выбранный вид отдельно, не смешивая языки."""
        options = self.task.options
        if not options.subtitles_enabled:
            return
        assert self._temp_dir is not None
        manual, automatic = self._subtitle_requests()
        for label, languages, is_automatic in (
            ("manual", manual, False),
            ("automatic", automatic, True),
        ):
            picked = self._subtitle_options(languages, automatic=is_automatic)
            if not picked:
                continue
            try:
                self._run_ytdlp([
                    "--skip-download",
                    "--playlist-items", "1",
                    "-o", str(self._temp_dir / f"{_SUBTITLE_FILE}{label}.%(ext)s"),
                    *picked,
                ])
            except CancelledError:
                # Отмена и выход — не отказ сервиса: предупреждать о субтитрах
                # нечего, задача останавливается целиком.
                raise
            except DownloadError as error:
                # Видео к этому времени уже скачано: отказ сервиса на субтитрах
                # (YouTube часто отвечает 429) не повод его выбросить. Следующий
                # вид просить незачем — тот же сервис ответит тем же.
                log.warning(
                    "Субтитры не скачаны (%s): %s", error.code.value, error.details[:300],
                    extra={**self._extra, "stage": "subtitles"},
                )
                self.signals.warning.emit(
                    self.task.id, f"Субтитры не скачались, видео сохраню без них: {error.title}"
                )
                return

    def _collect_subtitles(self) -> list[Path]:
        if self._temp_dir is None:
            return []
        found = [
            p
            for p in self._temp_dir.iterdir()
            if p.is_file() and p.suffix.lower() in SUBTITLE_SUFFIXES
        ]
        # Для наложения важна первая дорожка. Следуем порядку, который
        # пришёл в задаче, а не алфавиту имён на диске: настройка ru,en не
        # должна неожиданно накладывать английскую лишь потому, что en
        # раньше ru.
        preferred_tags = [
            str(code).casefold() for code in self.task.options.subtitle_languages
        ]
        preferred_languages = [tag.split("-", 1)[0] for tag in preferred_tags]

        def order(path: Path) -> tuple[int, int, str]:
            tag = subtitle_tag(path).casefold()
            language = subtitle_language(path).casefold()
            try:
                return 0, preferred_tags.index(tag), path.name.casefold()
            except ValueError:
                pass
            try:
                return 1, preferred_languages.index(language), path.name.casefold()
            except ValueError:
                return 2, len(preferred_languages), path.name.casefold()

        return sorted(found, key=order)

    def _download_thumbnail(self, info: MediaInfo) -> Path | None:
        """Скачать обложку во временный каталог (для встраивания и сохранения)."""
        if self._temp_dir is None:
            return None

        if info.thumbnail_path and Path(info.thumbnail_path).is_file():
            return Path(info.thumbnail_path)
        if not info.thumbnail_url:
            return None

        # Локальная обложка от yt-dlp, если она уже скачана.
        for suffix in COVER_SUFFIXES:
            existing = list(self._temp_dir.glob(f"*{suffix}"))
            if existing:
                return existing[0]

        url = info.thumbnail_url
        if not url.startswith(("http://", "https://")):
            return None

        suffix = Path(urlsplit(url).path).suffix.lower()
        if suffix not in COVER_SUFFIXES:
            suffix = ".jpg"

        target = self._temp_dir / f"cover{suffix}"
        transfer = HttpTransfer(self._cancel.is_set)
        self._thumbnail = transfer
        try:
            transfer.read_to(
                url, target, maximum=MAX_THUMBNAIL_BYTES,
                timeout=THUMBNAIL_TOTAL_TIMEOUT_SECONDS,
            )
        except (http.client.HTTPException, OSError, ValueError) as exc:
            if self._cancel.is_set() and not self._result_committed:
                raise CancelledError() from exc
            log.debug("Не удалось скачать обложку: %s", exc, extra=self._extra)
            return None
        finally:
            self._thumbnail = None
            transfer.cancel()

        if self._cancel.is_set():
            if not self._result_committed:
                raise CancelledError()
            return None

        # WebP не принимается контейнерами MP4/MP3 — конвертируем в JPEG.
        if suffix == ".webp" and self._ffmpeg.available:
            converted = self._temp_dir / "cover.jpg"
            if self._converter.remux_plain(target, converted).success:
                return converted

        return target

    def _build_tags(self, info: MediaInfo) -> MediaTags:
        return MediaTags(
            title=info.title,
            artist=info.author,
            album=info.playlist_title or info.platform,
            date=(info.upload_date or "")[:4],
            comment=info.webpage_url,
        )


