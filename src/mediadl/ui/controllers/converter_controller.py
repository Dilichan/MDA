"""Контроллер страницы локального аудиоконвертера."""

from __future__ import annotations

import logging
import weakref
from pathlib import Path
from typing import Any

from PySide6.QtCore import Property, QObject, QThreadPool, Signal, Slot

from mediadl.app.bootstrap import BootstrapResult
from mediadl.config.defaults import AUDIO_FORMATS
from mediadl.config.settings import AppSettings
from mediadl.core.conversion import ConversionStatus, ConversionTask
from mediadl.downloader.exceptions import DownloadError, ErrorCode, classify, error_info
from mediadl.media.conversion_worker import ConversionWorker, ProbeWorker
from mediadl.media.converter import NO_AUDIO
from mediadl.media.ffprobe_service import ProbeResult
from mediadl.ui.controllers.background import LatestJob
from mediadl.utils import paths
from mediadl.utils.filename import sanitize_filename, stem_room, without_extension
from mediadl.utils.formatting import format_bitrate, format_duration, format_size

log = logging.getLogger(__name__)

# Порядок свой: в конвертере первым идёт то, ради чего сюда приходят, а в
# загрузке — «как есть». А подписи общие: два списка одних и тех же
# форматов разъезжаются на первой же правке, и человек видит «OGG» в
# одном месте и «OGG (Vorbis)» в другом.
#
# «Original» сюда не попадает намеренно: конвертер всегда перекодирует,
# и «не перекодировать» здесь означало бы ничего не делать.
FORMAT_ORDER: tuple[str, ...] = ("mp3", "wav", "flac", "m4a", "aac", "ogg", "opus")

FORMAT_OPTIONS: tuple[tuple[str, str], ...] = tuple(
    (value, dict(AUDIO_FORMATS)[value]) for value in FORMAT_ORDER
)

BITRATES: dict[str, tuple[str, ...]] = {
    "mp3": ("320", "256", "192", "128", "96"),
    "m4a": ("320", "256", "192", "128", "96"),
    "aac": ("320", "256", "192", "128", "96"),
    "ogg": ("256", "192", "128", "96"),
    "opus": ("192", "160", "128", "96", "64"),
}


class _ConversionEvents(QObject):
    """A task can be retried; events still belong to one worker instance."""

    def __init__(self, owner: ConverterController, worker: ConversionWorker) -> None:
        super().__init__(owner)
        self._owner = weakref.ref(owner)
        self._worker = weakref.ref(worker)

    def _deliver(self, name: str, *args: Any, terminal: bool = False) -> None:
        try:
            owner = self._owner()
            worker = self._worker()
            if owner is not None and worker is not None and not owner._closing and owner._worker is worker:
                getattr(owner, "_on_" + name)(*args)
        finally:
            if terminal:
                self.deleteLater()

    @Slot(str, float, str)
    def progress(self, task_id: str, value: float, stage: str) -> None:
        self._deliver("progress", task_id, value, stage)

    @Slot(str, str, str)
    def finished(self, task_id: str, path: str, warning: str) -> None:
        self._deliver("finished", task_id, path, warning, terminal=True)

    @Slot(str, dict)
    def failed(self, task_id: str, error: dict) -> None:
        self._deliver("failed", task_id, error, terminal=True)

    @Slot(str)
    def cancelled(self, task_id: str) -> None:
        self._deliver("cancelled", task_id, terminal=True)


class ConverterController(QObject):
    """Выбор файла, анализ и управление одной локальной конвертацией."""

    taskChanged = Signal()
    optionsChanged = Signal()
    # заголовок, сообщение, детали, код, подсказка из единого каталога ошибок
    errorOccurred = Signal(str, str, str, str, str, bool)
    notice = Signal(str, str)

    def __init__(
        self,
        settings: AppSettings,
        boot: BootstrapResult,
        parent: QObject | None = None,
    ) -> None:
        super().__init__(parent)
        self._settings = settings
        self._boot = boot
        self._pool = QThreadPool(self)
        self._pool.setMaxThreadCount(2)
        self._probe_jobs = LatestJob(self)
        self._task = ConversionTask(
            output_format=settings.audio.format
            if settings.audio.format in dict(FORMAT_OPTIONS)
            else "mp3",
            audio_bitrate=(
                settings.audio.bitrate if settings.audio.bitrate != "original" else "192"
            ),
        )
        self._output_directory = str(settings.general.resolved_download_dir())
        self._output_stem = "media"
        self._worker: ConversionWorker | None = None
        self._probe_worker: ProbeWorker | None = None
        self._closing = False
        self._shutdown_started = False

    # ------------------------------------------------------------ варианты

    @Property("QVariantList", constant=True)
    def formatOptions(self) -> list[dict[str, str]]:
        return [{"value": value, "label": label} for value, label in FORMAT_OPTIONS]

    @Property("QVariantList", notify=optionsChanged)
    def bitrateOptions(self) -> list[dict[str, str]]:
        return [
            {"value": value, "label": format_bitrate(int(value))}
            for value in BITRATES.get(self._task.output_format, ())
        ]

    @Property(bool, notify=optionsChanged)
    def bitrateEnabled(self) -> bool:
        return self._task.output_format in BITRATES

    @Property(str, notify=optionsChanged)
    def outputFormat(self) -> str:
        return self._task.output_format

    @Slot(str)
    def setOutputFormat(self, value: str) -> None:
        if value not in dict(FORMAT_OPTIONS) or value == self._task.output_format:
            return
        self._task.output_format = value
        choices = BITRATES.get(value, ())
        if choices and self._task.audio_bitrate not in choices:
            self._task.audio_bitrate = "192" if "192" in choices else choices[0]
        self.optionsChanged.emit()
        self.taskChanged.emit()

    @Property(str, notify=optionsChanged)
    def audioBitrate(self) -> str:
        return self._task.audio_bitrate

    @Slot(str)
    def setAudioBitrate(self, value: str) -> None:
        if value not in BITRATES.get(self._task.output_format, ()):
            return
        if value != self._task.audio_bitrate:
            self._task.audio_bitrate = value
            self.optionsChanged.emit()

    # ------------------------------------------------------------ пути

    @Property(str, notify=optionsChanged)
    def outputDirectory(self) -> str:
        return self._output_directory

    @Slot(str)
    def setOutputDirectory(self, value: str) -> None:
        local = str(paths.local_path(value)) if value else ""
        if local and local != self._output_directory:
            self._output_directory = local
            self.optionsChanged.emit()

    @Property(str, notify=optionsChanged)
    def outputStem(self) -> str:
        return self._output_stem

    @Slot(str)
    def setOutputStem(self, value: str) -> None:
        # Поле зовёт это и при простой потере фокуса: срезаем только
        # расширение звука, точки в самом имени остаются.
        cleaned = sanitize_filename(without_extension(value, FORMAT_ORDER) if value else "media")
        if cleaned != self._output_stem:
            self._output_stem = cleaned
            self.optionsChanged.emit()

    @Property(str, notify=optionsChanged)
    def outputPath(self) -> str:
        # Основу мерим и папкой: в глубокой папке весь путь не влез бы.
        folder = Path(self._output_directory)
        stem = sanitize_filename(self._output_stem, max_units=stem_room(folder))
        return str(folder / f"{stem}.{self.outputFormat}")

    # ------------------------------------------------------------ состояние

    @Property(str, notify=taskChanged)
    def sourcePath(self) -> str:
        return self._task.source_path

    @Property(str, notify=taskChanged)
    def sourceName(self) -> str:
        return Path(self._task.source_path).name if self._task.source_path else ""

    @Property(str, notify=taskChanged)
    def sourceSummary(self) -> str:
        if not self._task.source_path:
            return ""
        parts = [format_size(self._task.source_size), format_duration(self._task.duration)]
        if self._task.container:
            parts.append(self._task.container.split(",")[0].upper())
        return " · ".join(parts)

    @Property(str, notify=taskChanged)
    def audioSummary(self) -> str:
        if not self._task.has_audio:
            return "Аудиодорожка не найдена"
        parts = [self._task.audio_codec.upper() or "Аудио"]
        if self._task.source_audio_kbps:
            parts.append(format_bitrate(self._task.source_audio_kbps))
        if self._task.sample_rate:
            parts.append(f"{self._task.sample_rate // 1000} кГц")
        if self._task.channels:
            parts.append(f"Каналов: {self._task.channels}")
        return " · ".join(parts)

    @Property(bool, notify=taskChanged)
    def analyzing(self) -> bool:
        return self._task.status == ConversionStatus.ANALYZING

    @Property(bool, notify=taskChanged)
    def converting(self) -> bool:
        return self._task.status == ConversionStatus.RUNNING

    @Property(bool, notify=taskChanged)
    def canConvert(self) -> bool:
        return self._task.status in {
            ConversionStatus.READY,
            ConversionStatus.COMPLETED,
            ConversionStatus.FAILED,
            ConversionStatus.CANCELLED,
        } and self._task.has_audio

    @Property(float, notify=taskChanged)
    def progress(self) -> float:
        return self._task.progress

    @Property(bool, notify=taskChanged)
    def indeterminate(self) -> bool:
        return self._task.status == ConversionStatus.RUNNING and self._task.progress < 0

    @Property(str, notify=taskChanged)
    def stage(self) -> str:
        return self._task.stage

    @Property(bool, notify=taskChanged)
    def completed(self) -> bool:
        return self._task.status == ConversionStatus.COMPLETED

    @Property(str, notify=taskChanged)
    def warning(self) -> str:
        return self._task.warning

    # ------------------------------------------------------------ команды

    @Slot(str, result=bool)
    def selectFile(self, value: str) -> bool:
        if self._closing:
            return False
        if self.converting:
            self.notice.emit("Сначала отмените текущую конвертацию", "warning")
            return False
        source = paths.local_path(value)
        if not source.is_file():
            self.notice.emit("Выбранный файл не найден", "error")
            return False
        if self._boot.ffprobe_path is None:
            self._emit_error(DownloadError(ErrorCode.FFPROBE_MISSING).to_dict())
            return False

        self._task = ConversionTask(
            source_path=str(source.resolve()),
            output_format=self._task.output_format,
            audio_bitrate=self._task.audio_bitrate,
            status=ConversionStatus.ANALYZING,
            stage="Анализ файла",
        )
        self._output_stem = sanitize_filename(source.stem)
        worker = ProbeWorker(self._task.id, source.resolve(), self._boot.ffprobe_path)
        worker.signals.analyzed.connect(self._on_analyzed)
        worker.signals.failed.connect(self._on_failed)
        self._probe_worker = worker
        self._probe_jobs.submit(worker.run_cancelled)
        # Register the request before notifying subscribers. A synchronous
        # selection of B must supersede A, not be overwritten by A's tail.
        task = self._task
        self.taskChanged.emit()
        if not self._closing and self._task is task:
            self.optionsChanged.emit()
        return True

    @Slot()
    def start(self) -> None:
        if self._closing or not self.canConvert or self._worker is not None:
            return
        if self._boot.ffmpeg_path is None:
            self._emit_error(DownloadError(ErrorCode.FFMPEG_MISSING).to_dict())
            return

        output = Path(self.outputPath)
        if Path(self._task.source_path).resolve() == output.resolve():
            self.notice.emit("Исходный и выходной файл не могут совпадать", "error")
            return
        if output.exists():
            self.notice.emit("Файл с таким именем уже существует. Измените имя.", "warning")
            return

        self._task.output_path = str(output)
        self._task.status = ConversionStatus.RUNNING
        self._task.stage = "Подготовка"
        self._task.progress = 0.0
        self._task.warning = ""
        try:
            worker = ConversionWorker(
                self._task, self._boot.ffmpeg_path, self._boot.ffprobe_path
            )
        except Exception as exc:
            self._on_failed(self._task.id, classify(exc).to_dict())
            return
        events = _ConversionEvents(self, worker)
        worker.signals.progress.connect(events.progress)
        worker.signals.finished.connect(events.finished)
        worker.signals.failed.connect(events.failed)
        worker.signals.cancelled.connect(events.cancelled)
        self._worker = worker
        self.taskChanged.emit()
        if self._closing or self._worker is not worker:
            if self._worker is worker:
                self._worker = None
            events.deleteLater()
            return
        try:
            self._pool.start(worker)
        except Exception as exc:
            self._worker = None
            events.deleteLater()
            self._on_failed(self._task.id, classify(exc).to_dict())

    @Slot()
    def cancel(self) -> None:
        if self._worker is not None:
            self._task.stage = "Отмена"
            self.taskChanged.emit()
            self._worker.cancel()

    @Slot(str, object)
    def _on_analyzed(self, task_id: str, result: object) -> None:
        if self._closing or task_id != self._task.id or not isinstance(result, ProbeResult):
            return
        audio = result.audio
        self._task.source_size = result.size
        self._task.duration = result.duration
        self._task.container = result.container
        self._task.has_video = result.has_video
        self._task.has_audio = result.has_audio
        if audio is not None:
            self._task.audio_codec = audio.codec
            self._task.source_audio_kbps = audio.bitrate_kbps
            self._task.sample_rate = audio.sample_rate
            self._task.channels = audio.channels
        self._task.status = ConversionStatus.READY
        self._task.stage = "Готово к конвертации"
        self._probe_worker = None
        self.taskChanged.emit()
        if not result.has_audio:
            self.notice.emit(NO_AUDIO, "warning")

    @Slot(str, float, str)
    def _on_progress(self, task_id: str, value: float, stage: str) -> None:
        if self._closing or task_id != self._task.id:
            return
        self._task.progress = value
        self._task.stage = stage
        self.taskChanged.emit()

    @Slot(str, str, str)
    def _on_finished(self, task_id: str, output_path: str, warning: str) -> None:
        if self._closing or task_id != self._task.id:
            return
        self._task.status = ConversionStatus.COMPLETED
        self._task.output_path = output_path
        self._task.progress = 1.0
        self._task.stage = "Конвертация завершена"
        self._task.warning = warning
        self._worker = None
        self.taskChanged.emit()
        self.notice.emit("Файл успешно сконвертирован", "success")

    @Slot(str)
    def _on_cancelled(self, task_id: str) -> None:
        if self._closing or task_id != self._task.id:
            return
        self._task.status = ConversionStatus.CANCELLED
        self._task.stage = "Конвертация отменена"
        self._worker = None
        self.taskChanged.emit()
        self.notice.emit("Конвертация отменена", "info")

    @Slot(str, dict)
    def _on_failed(self, task_id: str, error: dict[str, Any]) -> None:
        if self._closing or task_id != self._task.id:
            return
        self._task.status = ConversionStatus.FAILED
        self._task.stage = "Ошибка"
        self._task.error = str(error.get("message") or error_info(ErrorCode.UNKNOWN).message)
        self._task.error_details = str(error.get("details") or "")
        self._task.error_code = str(error.get("code") or "unknown")
        self._worker = None
        self._probe_worker = None
        self.taskChanged.emit()
        self._emit_error(error)

    def _emit_error(self, error: dict[str, Any]) -> None:
        """Передать все пользовательские поля, не собирая подсказку второй раз."""
        self.errorOccurred.emit(
            str(error.get("title") or "Ошибка конвертации"),
            str(error.get("message") or error_info(ErrorCode.UNKNOWN).message),
            str(error.get("details") or ""),
            str(error.get("code") or "unknown"),
            str(error.get("hint") or ""),
            bool(error.get("needsCookies")),
        )

    def seal_shutdown(self) -> None:
        """Close admission without publishing signals or waiting for work."""
        self._closing = True

    @property
    def drained(self) -> bool:
        return self._closing and self._probe_jobs.idle and self._pool.waitForDone(0)

    def shutdown(self) -> None:
        if self._shutdown_started:
            return
        self._shutdown_started = True
        self.seal_shutdown()
        self._probe_jobs.shutdown()
        self._probe_worker = None
        if self._worker is not None:
            self._worker.cancel()
