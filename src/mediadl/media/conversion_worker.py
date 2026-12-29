"""Фоновые исполнители анализа и локальной конвертации."""

from __future__ import annotations

import contextlib
import logging
import re
import time
import uuid
from pathlib import Path
from threading import Event

from PySide6.QtCore import QObject, QRunnable, Signal

from mediadl.core.conversion import ConversionTask
from mediadl.downloader.exceptions import DownloadError, ErrorCode, classify, transcode_error
from mediadl.media import conversion_recovery
from mediadl.media.converter import Converter
from mediadl.media.ffmpeg_service import FFmpegService
from mediadl.media.ffprobe_service import LocalMediaProbe as FFprobeService
from mediadl.utils.publication import publish_ready

log = logging.getLogger(__name__)


class ConversionSignals(QObject):
    analyzed = Signal(str, object)
    progress = Signal(str, float, str)
    finished = Signal(str, str, str)
    failed = Signal(str, dict)
    cancelled = Signal(str)


class ProbeWorker(QRunnable):
    """Анализ локального файла вне GUI-потока."""

    def __init__(self, task_id: str, source: Path, ffprobe_path: Path | None) -> None:
        super().__init__()
        self.setAutoDelete(True)
        self.task_id = task_id
        self.source = source
        self.ffprobe_path = ffprobe_path
        self.signals = ConversionSignals()
        self._stop = Event()

    def cancel(self) -> None:
        self._stop.set()

    def run(self) -> None:
        self.run_cancelled(self._stop)

    def run_cancelled(self, stop: Event) -> None:
        try:
            if stop.is_set():
                return
            result = FFprobeService(self.ffprobe_path).probe(self.source, stop=stop)
            if stop.is_set():
                return
            if result is None:
                raise DownloadError(
                    ErrorCode.TRANSCODE_FAILED,
                    f"FFprobe не смог прочитать файл: {self.source.name}",
                    message="Не удалось распознать выбранный медиафайл.",
                )
            self.signals.analyzed.emit(self.task_id, result)
        except Exception as exc:
            if not stop.is_set():
                self.signals.failed.emit(self.task_id, classify(exc).to_dict())


# Сколько часть должна пролежать, прежде чем считаться брошенной. Меньше
# нельзя: часть, которую прямо сейчас пишет другой запущенный экземпляр,
# трогать нельзя, а отличить его от упавшего можно только по времени.
ABANDONED_PART_AGE_SECONDS = 3600.0

# Наша часть: «.<номер задачи>.part.<расширение>», у прежних версий перед
# номером стояло ещё название. Номер задачи — двенадцать знаков uuid4.
_OUR_PART = re.compile(r"\.(?:.+\.)?[0-9a-f]{12}\.part\.[^.]+")


def sweep_abandoned_parts(folder: Path, *, keep: Path | None = None) -> int:
    """Убрать части от конвертаций, снятых вместе с приложением.

    Часть лежит в каталоге пользователя, а не во временном: приложение
    заглядывает туда только по его просьбе, поэтому уборка делается перед
    следующей конвертацией в тот же каталог. Иначе оборванная конвертация
    оставляла бы гигабайты там, где их никто не ищет.

    Возвращает число убранных.
    """
    cutoff = time.time() - ABANDONED_PART_AGE_SECONDS
    removed = 0
    for stale in folder.glob(".*.part.*"):
        if keep is not None and stale == keep:
            continue
        if not _OUR_PART.fullmatch(stale.name):
            # Папка человека: чужой файл с похожим именем — не наш хвост.
            continue
        with contextlib.suppress(OSError):
            if stale.stat().st_mtime < cutoff:
                stale.unlink()
                removed += 1
    return removed


class ConversionWorker(QRunnable):
    """Извлечение аудио с безопасной записью через временный файл."""

    def __init__(
        self,
        task: ConversionTask,
        ffmpeg_path: Path | None,
        ffprobe_path: Path | None,
    ) -> None:
        super().__init__()
        # Qt удаляет задачу после run(); пока она идёт, ссылку держит
        # контроллер. С False PySide держал её ребёнком пула навсегда
        # (utils/threads.py).
        self.setAutoDelete(True)
        self.task = task.model_copy(deep=True)
        self.signals = ConversionSignals()
        self._cancel = Event()
        self._ffmpeg = FFmpegService(ffmpeg_path)
        self._ffprobe = FFprobeService(ffprobe_path)
        self._partial_path: Path | None = None
        self._attempt_id = uuid.uuid4().hex[:12]

    def cancel(self) -> None:
        self._cancel.set()
        self._ffmpeg.request_cancel()

    def run(self) -> None:
        source = Path(self.task.source_path)
        output = Path(self.task.output_path)
        # Последний суффикс остаётся целевым форматом, чтобы FFmpeg правильно
        # определил muxer. Файл появляется в том же каталоге для атомарной замены.
        # Названия в имени части нет: с ним она была длиннее результата, и у
        # длинного названия её путь не влезал туда, куда влез бы результат.
        partial = output.with_name(f".{self.task.id}.{self._attempt_id}.part{output.suffix}")
        self._partial_path = partial
        outcome = "cancelled"
        failure: dict | None = None
        warning = ""
        record: Path | None = None
        try:
            if self._cancel.is_set():
                return
            output.parent.mkdir(parents=True, exist_ok=True)
            sweep_abandoned_parts(output.parent, keep=partial)
            record = conversion_recovery.register_partial(partial)
            converter = Converter(self._ffmpeg, self._ffprobe)
            result = converter.extract_audio(
                source,
                partial,
                audio_format=self.task.output_format,
                bitrate=self.task.audio_bitrate,
                protected_audio=True,
                on_progress=lambda value, stage: self.signals.progress.emit(
                    self.task.id, value, stage
                ),
            )

            if self._cancel.is_set() or result.cancelled:
                return
            if not result.success:
                raise transcode_error(result.error)

            output = publish_ready(partial, output)
            self._partial_path = None
            outcome = "finished"
            warning = result.warning
        except Exception as exc:
            if not self._cancel.is_set():
                log.error("Локальная конвертация не удалась: %s", exc)
                outcome = "failed"
                failure = classify(exc).to_dict()
        finally:
            if self._partial_path is not None:
                with contextlib.suppress(OSError):
                    self._partial_path.unlink()
            if record is not None:
                conversion_recovery.retire_partial(record, partial)
            # Terminal is the resource-release barrier. The controller may
            # admit a retry immediately when this signal reaches the GUI.
            if outcome == "finished":
                self.signals.finished.emit(self.task.id, str(output), warning)
            elif outcome == "failed":
                assert failure is not None
                self.signals.failed.emit(self.task.id, failure)
            else:
                self.signals.cancelled.emit(self.task.id)
