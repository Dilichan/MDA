"""Запуск FFmpeg с чтением прогресса без блокировки интерфейса (раздел 26 ТЗ).

Все аргументы передаются списком — пользовательские строки и URL никогда не
попадают в командную оболочку. Прогресс читается построчно, диагностический
вывод — отдельным потоком, обновления отдаются через callback с ограничением
частоты.

За зависшим процессом следит сторож простоя: FFmpeg, переставший присылать
прогресс, снимается, и задача получает понятную ошибку вместо вечного
«Объединение» (см. ``_STALL_TIMEOUT``).
"""

from __future__ import annotations

import contextlib
import errno
import logging
import os
import re
import stat
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, replace
from itertools import pairwise
from pathlib import Path
from typing import BinaryIO

from mediadl.config.defaults import (
    AUDIO_CODEC_FOR_FORMAT,
    AUDIO_MUXER_FOR_FORMAT,
    VIDEO_MUXER_FOR_FORMAT,
)
from mediadl.downloader.exceptions import DownloadError, ErrorCode
from mediadl.media.input_policy import flat_file_input_options
from mediadl.utils import paths, processes
from mediadl.utils.formatting import format_eta
from mediadl.utils.logging import sanitize

log = logging.getLogger(__name__)

# Only actual FFmpeg progress keys are protocol records. A diagnostic such
# as ERROR=... in combined stderr must not disappear as an unknown key.
_PROGRESS_RE = re.compile(
    r"^(frame|fps|stream_\d+_\d+_q|bitrate|total_size|out_time_us|out_time_ms|"
    r"out_time|dup_frames|drop_frames|speed|progress)=(.*)$"
)

# Сторож простоя: сколько FFmpeg может не подавать признаков работы, прежде
# чем его снимут.
#
# Считать общее время работы нельзя: законная перекодировка полнометражного
# фильма идёт часами, и любой предел по нему обрывал бы честную задачу.
# Признаков работы два, и оба — факты: строка `-progress pipe:1` (FFmpeg
# присылает их примерно два раза в секунду) и выросший счётчик ввода-вывода
# процесса. Перенос индекса mp4 в начало многогигабайтного файла
# (`-movflags +faststart`) прогресса не пишет, но читает и пишет диск — его
# сторож больше не снимает. Зависший процесс (чаще всего — чтение с
# отвалившегося сетевого диска) не делает ни того ни другого и держал бы
# поток пула вечно. Срок — предохранитель там, где счётчика нет.
_STALL_TIMEOUT = 300.0

# Сколько ждать завершения снятого процесса, прежде чем убить его.
_KILL_GRACE = 5.0
_MAX_PROGRESS_LINE_CHARS = 4096
_MAX_STDERR_LINE_CHARS = 16000
_AMF_ENCODER = "h264_amf"

_STALL_MESSAGE = (
    f"FFmpeg перестал отвечать: {format_eta(_STALL_TIMEOUT)} без признаков работы. "
    "Процесс остановлен — попробуйте повторить операцию."
)

ProgressCallback = Callable[[float, str], None]
"""``(доля_выполнения 0…1, текст_этапа)``"""

AUDIO_EXTRACTION_STAGE = "Извлечение звука"


def supports_isolated_amf(encoder: str) -> bool:
    """The AMD D3D11 profile is available for Windows H.264 encoding."""
    return sys.platform == "win32" and encoder == _AMF_ENCODER


def _output_margin(size: int) -> int:
    return max(64 * 1024 * 1024, size // 10)


@dataclass(slots=True)
class _Heartbeat:
    """Момент последнего признака жизни FFmpeg (``time.monotonic``).

    Пишут поле поток чтения прогресса и сторож простоя (когда растёт
    ввод-вывод процесса), читает сторож. Блокировка не
    нужна: присваивание float неделимо, а точность до миллисекунды здесь
    никого не интересует.
    """

    last: float


# Два ответа, которые дают и склейка, и преобразование. Их было
# одиннадцать копий на два файла: правились бы по одной.
CANCELLED = "Операция отменена"


def missing_file(source: Path) -> str:
    """Что сказать про исходник, которого нет на месте."""
    return f"Файл не найден: {source.name}"


def short_ffmpeg_error(stderr: str) -> str:
    """Вернуть одну содержательную строку из диагностического вывода FFmpeg."""
    if not stderr:
        return "FFmpeg завершился с ошибкой"
    if ffmpeg_no_space(stderr):
        return "Недостаточно места на диске для обработки видео (errno 28)."
    lines = [line.strip() for line in stderr.splitlines() if line.strip()]
    markers = ("error", "invalid", "unable", "could not", "failed", "no such")
    for line in reversed(lines):
        if any(marker in line.lower() for marker in markers):
            return line[:300]
    return lines[-1][:300] if lines else "FFmpeg завершился с ошибкой"


def ffmpeg_no_space(stderr: str, returncode: int = 0) -> bool:
    """AVERROR(ENOSPC), включая unsigned код процесса Windows."""
    return returncode in (-errno.ENOSPC, (1 << 32) - errno.ENOSPC) or any(
        marker in stderr.lower()
        for marker in ("no space left", "not enough space", "disk full", "errno 28")
    )


@dataclass(slots=True)
class FFmpegResult:
    success: bool
    output_path: Path | None = None
    stderr: str = ""
    returncode: int = 0
    cancelled: bool = False

    @property
    def no_space(self) -> bool:
        return ffmpeg_no_space(self.stderr, self.returncode)


class FFmpegService:
    """Единая точка запуска FFmpeg."""

    def __init__(self, ffmpeg_path: Path | None = None) -> None:
        self._path = ffmpeg_path or paths.find_binary("ffmpeg")
        self._process: subprocess.Popen[str] | None = None
        self._cancelled = threading.Event()
        self._lock = threading.Lock()

    @property
    def available(self) -> bool:
        return self._path is not None

    @property
    def path(self) -> Path | None:
        return self._path

    def require(self) -> Path:
        if self._path is None:
            raise DownloadError(
                ErrorCode.FFMPEG_MISSING,
                "Исполняемый файл ffmpeg не найден ни в поставке, ни в PATH",
            )
        return self._path

    # ------------------------------------------------------------ выполнение

    def run_task_encode(
        self, args: list[str], *, source: Path, output: Path, duration: float,
        stage: str, on_progress: ProgressCallback | None,
        audio_only: bool = False, expected_output_bytes: int | None = None,
    ) -> FFmpegResult:
        """Encode one input and publish from the sandbox staging directory."""
        output_format = output.suffix.lower().lstrip(".")
        with tempfile.TemporaryDirectory(dir=output.parent) as folder:
            staged = Path(folder) / output.name
            available = paths.free_space_bytes(staged.parent)
            if available <= 0:
                return FFmpegResult(False, None, "Недостаточно места для преобразования файла", -errno.ENOSPC)
            result = self.run(
                [*args[:-1], str(staged)], duration=duration, stage=stage,
                on_progress=on_progress, output_path=staged, encode_source=source,
                expected_output_bytes=expected_output_bytes,
                encode_cpu_seconds=processes.media_encoding_cpu_budget(duration),
                encode_audio_format=output_format if audio_only else None,
                encode_video_format=None if audio_only else output_format,
                maximum_output_bytes=min(available, (1 << 63) - 1),
            )
            if not result.success:
                return result
            if self.cancelled:
                return FFmpegResult(False, None, cancelled=True, returncode=-1)
            staged.replace(output)
            return replace(result, output_path=output)

    def run_audio_file(
        self, args: list[str], *, source: Path, output: Path, duration: float,
        on_progress: ProgressCallback | None, expected_output_bytes: int | None,
    ) -> FFmpegResult:
        """Extract audio in native staging, then fill the caller's reserved output inode."""
        audio_format = output.suffix.lower().lstrip(".")
        if audio_format == "mp4":
            audio_format = "m4a"
        if audio_format not in AUDIO_MUXER_FOR_FORMAT:
            return FFmpegResult(False, None, "Формат защищённого аудиовыхода не поддерживается", -1)

        reserved = output.lstat()
        if not stat.S_ISREG(reserved.st_mode) or reserved.st_size:
            raise OSError("Protected audio output is not an empty reserved file")
        with tempfile.TemporaryDirectory(dir=paths.temp_root()) as folder, output.open("r+b") as outgoing:
            # Conversion recovery tracks this exact reserved inode. Keep it
            # open while the native process writes a separate staged file.
            if not os.path.samestat(reserved, os.fstat(outgoing.fileno())):
                raise OSError("Reserved audio output was replaced before conversion")
            native_output = Path(folder) / f"audio{output.suffix}"
            available = paths.free_space_bytes(native_output.parent)
            if available <= 0:
                return FFmpegResult(False, None, "Недостаточно места для извлечения звука", -errno.ENOSPC)
            result = self.run(
                [*args[:-1], str(native_output)], duration=duration, stage=AUDIO_EXTRACTION_STAGE,
                on_progress=on_progress, output_path=native_output, expected_output_bytes=expected_output_bytes,
                encode_source=source, encode_cpu_seconds=processes.media_encoding_cpu_budget(duration),
                encode_audio_format=audio_format, maximum_output_bytes=min(available, (1 << 63) - 1),
            )
            if not result.success:
                return result
            if self._cancelled.is_set():
                return FFmpegResult(False, None, cancelled=True, returncode=-1)
            paths.require_free_space([(output, native_output.stat().st_size)])
            with native_output.open("rb") as incoming:
                while chunk := incoming.read(4 * 1024 * 1024):
                    if self._cancelled.is_set():
                        return FFmpegResult(False, None, cancelled=True, returncode=-1)
                    outgoing.write(chunk)
            if self._cancelled.is_set():
                return FFmpegResult(False, None, cancelled=True, returncode=-1)
            outgoing.flush()
            if not os.path.samestat(reserved, output.stat(follow_symlinks=False)):
                raise OSError("Reserved audio output was replaced during conversion")
            return replace(result, output_path=output)

    def run(
        self,
        args: list[str],
        *,
        duration: float = 0.0,
        stage: str = "Обработка",
        on_progress: ProgressCallback | None = None,
        output_path: Path | None = None,
        timeout: float | None = None,
        low_priority: bool = False,
        reset_cancel: bool = False,
        expected_output_bytes: int | None = None,
        remux_source: Path | None = None,
        encode_source: Path | None = None,
        encode_cpu_seconds: int | None = None,
        encode_audio_format: str | None = None,
        encode_video_format: str | None = None,
        maximum_output_bytes: int | None = None,
    ) -> FFmpegResult:
        """Выполнить FFmpeg с указанными аргументами (без имени программы).

        Экземпляр сервиса принадлежит одной фоновой задаче. Поэтому отмена
        терминальна по умолчанию: если пользователь успел нажать «Отмена» до
        фактического старта процесса, следующий ``run`` не имеет права
        очистить флаг и запустить тяжёлую работу. Явный сброс оставлен только
        для служебных сценариев, которые сознательно переиспользуют объект.

        ``timeout`` ограничивает общее время и по умолчанию не задан. От
        зависшего процесса защищает не он, а сторож простоя: за паузами между
        строками прогресса следит отдельный поток, и делает это при любом
        запуске, даже когда прогресс никому не показывают (``_STALL_TIMEOUT``).
        """
        # The selected file policy owns the exact input and output for this launch.
        encoding = encode_source is not None
        audio_only = encode_audio_format is not None
        amf = encoding and not audio_only and ("-c:v", _AMF_ENCODER) in pairwise(args)
        if encoding != (encode_cpu_seconds is not None) or (encoding and remux_source is not None):
            raise ValueError("Protected encoding requires one source and an explicit CPU limit")
        if audio_only and (not encoding or encode_audio_format not in AUDIO_MUXER_FOR_FORMAT):
            raise ValueError("Protected audio requires a supported output format and encoding policy")
        if encode_video_format is not None and (
            not encoding or audio_only or encode_video_format not in VIDEO_MUXER_FOR_FORMAT
            or (amf and encode_video_format == "webm")
        ):
            raise ValueError("Protected video requires a supported output format and encoding policy")

        muxer = "mp4"
        if encode_audio_format is not None:
            muxer = AUDIO_MUXER_FOR_FORMAT[encode_audio_format]
        elif encode_video_format is not None:
            muxer = VIDEO_MUXER_FOR_FORMAT[encode_video_format]
        protected_source = encode_source if encoding else remux_source
        executable = self.require()
        if reset_cancel:
            self._cancelled.clear()
        elif self._cancelled.is_set():
            # Владелец мог отменить задачу между анализом файла и запуском
            # FFmpeg. Не оживляем уже отменённую фоновую работу.
            return FFmpegResult(False, None, cancelled=True, returncode=-1)

        if output_path is not None:
            try:
                self._check_output_space(args, output_path, expected_output_bytes)
            except OSError as exc:
                log.error("FFmpeg не запущен: %s", sanitize(str(exc)))
                return FFmpegResult(False, None, sanitize(str(exc)), -int(exc.errno or 1))

        policy = None
        if protected_source is not None:
            second_input = (
                muxer == "mp4" and encode_video_format is None
                and args.count("-i") == 2 and "mov_text" in args
            )
            if (output_path is None or type(maximum_output_bytes) is not int
                    or not 0 < maximum_output_bytes <= (1 << 63) - 1):
                raise ValueError("Protected media requires an output and a positive byte ceiling")
            try:
                if encode_cpu_seconds is not None:
                    policy = processes.media_encode_policy(executable, output_path=output_path,
                        output_limit=maximum_output_bytes, cpu_seconds=encode_cpu_seconds, amf=amf, muxer=muxer,
                        second_input=second_input)
                else:
                    actual_size = protected_source.stat().st_size
                    policy = processes.media_remux_policy(executable, output_path=output_path,
                        output_limit=min(maximum_output_bytes, actual_size + _output_margin(actual_size)),
                        second_input=second_input)
            except OSError as exc:
                log.error("Защищённая обработка видео не запущена: %s", sanitize(str(exc)))
                return FFmpegResult(False, None, "Не удалось включить защиту обработки видео", -1)
            if policy is not None:
                args = self._file_output_arguments(args, protected_source, output_path, policy,
                                                   encoding=encoding, amf=amf, audio_only=audio_only, muxer=muxer)
        combined_progress = policy is not None and (policy.output_to_stdout or policy.input_to_stdout)

        command = [
            str(executable),
            "-hide_banner",
            "-nostdin",
            "-loglevel", "error",
            "-y",
            *args,
            # Прогресс запрашивается всегда, даже когда показывать его некому:
            # по этим строкам сторож простоя отличает работу от зависания.
            # Раньше без ``on_progress`` вывод читался одним ``read()`` до конца
            # файла — на зависшем процессе он не возвращался никогда, и до
            # ``wait(timeout)`` дело просто не доходило.
            "-progress", "pipe:2" if combined_progress else "pipe:1",
            "-nostats",
        ]

        # Карты дорожек и фильтры обычно находятся после первых 14 аргументов.
        # Их отсутствие делало невозможным разбор отказа MKV/субтитров.
        log.debug("FFmpeg: %s", sanitize(subprocess.list2cmdline(command))[:16000])

        try:
            with contextlib.ExitStack() as handles:
                # Exclusive creation never truncates an existing file or a
                # symlink. These handles close in the parent after spawn;
                # the normal process lease owns all child lifetime/drain.
                source_handle = None
                stdout_handle: BinaryIO | None = None
                if policy is not None:
                    assert protected_source is not None and output_path is not None
                    source_handle = handles.enter_context(protected_source.open("rb"))
                    if policy.output_to_stdout:
                        stdout_handle = handles.enter_context(output_path.open("x+b"))
                    elif policy.input_to_stdout:
                        stdout_handle = handles.enter_context(protected_source.open("rb"))
                    log.debug("FFmpeg: изолированная обработка с одним выходным файлом")
                launch_options = processes.quiet_kwargs(low_priority=low_priority)
                if policy is not None:
                    launch_options.update(popen_factory=policy.popen_factory, resource_limits=policy.resource_limits,
                                          atomic_job=policy.atomic_job)
                process = processes.popen_owned(
                    command,
                    stdout=stdout_handle if stdout_handle is not None else subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    stdin=source_handle if policy else subprocess.DEVNULL,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    bufsize=1,
                    **launch_options,
                )
        except OSError as exc:
            raise DownloadError(
                ErrorCode.FFMPEG_MISSING, f"Не удалось запустить FFmpeg: {exc}"
            ) from exc

        with self._lock:
            self._process = process

        # Закрывает узкое окно гонки: cancel() мог прийти после проверки
        # выше, но до присваивания self._process и потому ещё не видел PID.
        if self._cancelled.is_set():
            self.request_cancel()

        stderr_lines: list[str] = []
        stderr_thread = threading.Thread(
            target=self._drain_stderr,
            args=(process, stderr_lines),
            daemon=True,
            name="ffmpeg-stderr",
        )
        finished = threading.Event()
        stalled = threading.Event()
        timed_out = threading.Event()
        deadline = time.monotonic() + max(0.0, timeout) if timeout is not None else None
        heartbeat = _Heartbeat(time.monotonic())
        watchdog = threading.Thread(
            target=self._watch_stall,
            args=(process, heartbeat, stalled, finished, deadline, timed_out),
            daemon=True,
            name="ffmpeg-watchdog",
        )
        try:
            if not combined_progress:
                stderr_thread.start()
            watchdog.start()
            self._read_progress(process, duration, stage, on_progress, heartbeat,
                                diagnostics=stderr_lines if combined_progress else None)
            process.wait(timeout=max(0.0, deadline - time.monotonic()) if deadline is not None else None)
        except subprocess.TimeoutExpired:
            # Общий предел задаёт вызывающий, и он редкость. Процесс всё равно
            # надо снять и дождаться: иначе останутся живой FFmpeg и открытые
            # трубы, а поток чтения stderr продолжит писать в список.
            timed_out.set()
            log.error("FFmpeg не уложился в отведённые %s с — процесс снимается", timeout)
            self._stop(process)
        except BaseException:
            # Callback мог стать неактуальным или упасть во время чтения.
            # Это не передаёт ему владение процессом и открытыми pipes.
            self._stop(process)
            raise
        finally:
            finished.set()
            processes.release_owned(process)
            with contextlib.suppress(OSError, subprocess.SubprocessError):
                process.wait(timeout=_KILL_GRACE)
            if watchdog.ident is not None:
                watchdog.join(timeout=_KILL_GRACE * 2)
            if stderr_thread.ident is not None:
                stderr_thread.join(timeout=3)
            for stream in (process.stdout, process.stderr):
                if stream is not None:
                    with contextlib.suppress(OSError):
                        stream.close()
            with self._lock:
                self._process = None

        stderr_text = sanitize("\n".join(stderr_lines))[-4000:]

        if self._cancelled.is_set():
            return FFmpegResult(False, None, stderr_text, process.returncode, cancelled=True)

        if timed_out.is_set():
            return FFmpegResult(False, None, "Превышено время выполнения FFmpeg", -1)

        if stalled.is_set():
            log.error("FFmpeg снят сторожем простоя: %s", stderr_text[-4000:])
            return FFmpegResult(False, None, _STALL_MESSAGE, process.returncode or -1)

        if not processes.owned_resources_released(process):
            log.error("Не завершена очистка прав подготовленного видео; публикация отменена")
            return FFmpegResult(False, None, "Не удалось завершить защищённую обработку видео", -1)

        if process.returncode != 0:
            log.error("FFmpeg завершился с кодом %s: %s", process.returncode, stderr_text)
            if ffmpeg_no_space(stderr_text, process.returncode):
                stderr_text = "No space left on device (errno 28).\n" + stderr_text
            return FFmpegResult(False, None, stderr_text, process.returncode)

        if encode_cpu_seconds is not None:
            try:
                if processes.windows_user_cpu_exceeded(process, encode_cpu_seconds):
                    return FFmpegResult(False, None, "Превышено процессорное время кодирования", -1)
            except OSError as exc:
                log.error("Не удалось проверить процессорное время FFmpeg: %s", sanitize(str(exc)))
                return FFmpegResult(False, None, "Не удалось проверить завершение кодирования", -1)

        if output_path is not None and not output_path.exists():
            return FFmpegResult(
                False, None, f"FFmpeg отработал, но файл не создан: {output_path.name}", 0
            )
        if policy is not None and output_path is not None:
            output_size = output_path.stat().st_size
            if output_size == 0:
                # The policy creates the file before spawning FFmpeg.
                return FFmpegResult(False, None, "FFmpeg не записал подготовленное видео", 0)
            if encoding and maximum_output_bytes is not None and output_size > maximum_output_bytes:
                return FFmpegResult(False, None, "Подготовленный файл превышает допустимый размер", 0)

        if on_progress is not None:
            on_progress(1.0, stage)

        return FFmpegResult(True, output_path, stderr_text, 0)

    @staticmethod
    def _check_output_space(args: list[str], output: Path, expected: int | None) -> None:
        """Оценить дополнительную копию, не прибавляя уже занятый исходник."""
        inputs = {
            Path(args[index + 1])
            for index, item in enumerate(args[:-1]) if item == "-i"
        }
        local_inputs = []
        for source in inputs:
            # Сетевые URL и lavfi не описывают локальные файлы.
            try:
                if source.is_file():
                    local_inputs.append(source)
            except OSError:
                continue
        if expected is None:
            expected = sum(source.stat().st_size for source in local_inputs)
        if expected <= 0:
            return  # неизвестный размер не выдаём за гарантию вместимости
        reclaim = 0
        if output.is_file() and output.resolve() not in {source.resolve() for source in local_inputs}:
            reclaim = output.stat().st_size  # -y освободит предыдущую незавершённую попытку
        required = max(0, expected - reclaim) + _output_margin(expected)
        paths.require_free_space([(output.parent, required)])

    @staticmethod
    def _file_output_arguments(
        args: list[str], source: Path, output: Path, policy: processes.MediaFilePolicy, *, encoding: bool,
        amf: bool, audio_only: bool, muxer: str,
    ) -> list[str]:
        """Bind each demuxer to the same authorized file and a separate cursor."""
        inputs = [index for index, argument in enumerate(args) if argument == "-i"]
        softsub = len(inputs) == 2 and bool(policy.second_input_arguments)
        if (not args or args[-1] != str(output) or (len(inputs) != 1 and not softsub)
                or any(index + 1 >= len(args) - 1 or args[index + 1] != str(source) for index in inputs)):
            raise ValueError("Protected media requires the exact authorized input and output")
        codecs: dict[str, tuple[str, ...]] = {"-c:v": ("copy",), "-c:a": ("copy",)}
        if audio_only:
            if len(inputs) != 1 or "-vn" not in args or "-c:v" in args:
                raise ValueError("Protected audio requires one input with video disabled")
            codecs = {"-c:a": ("copy", "alac", *AUDIO_CODEC_FOR_FORMAT.values())}
        elif encoding:
            if muxer == "webm":
                codecs.update({"-c:v": ("libvpx-vp9", "copy"), "-c:a": ("copy", "libopus")})
            else:
                codecs.update({"-c:v": (_AMF_ENCODER,) if amf else ("libx264", "copy"), "-c:a": ("copy", "aac")})
            if "-an" in args:
                if args.count("-an") != 1 or "-c:a" in args:
                    raise ValueError("Protected video without audio must not select an audio codec")
                del codecs["-c:a"]
        if softsub:
            codecs["-c:s"] = ("mov_text",)
        elif "-c:s" in args:
            raise ValueError("Protected subtitles require a separate demuxer")
        if any(
            args.count(flag) != 1 or args.index(flag) + 1 >= len(args) or args[args.index(flag) + 1] not in allowed
            for flag, allowed in codecs.items()
        ):
            raise ValueError("The requested codecs do not match the protected file policy")
        encode_video = encoding and not (audio_only or amf) and args[args.index("-c:v") + 1] != "copy"
        if encoding and not (audio_only or encode_video or amf) and (
            "-c:a" not in codecs or args[args.index("-c:a") + 1] == "copy"
        ):
            raise ValueError("Protected encoding requires a video or audio encoder")
        rewritten = ["-filter_threads", "2"] if encode_video else []
        if amf:
            if args.count("-pix_fmt") != 1 or args.index("-pix_fmt") + 1 >= len(args) - 1:
                raise ValueError("Protected AMF encoding requires one pixel format")
            args = args.copy()
            args[args.index("-pix_fmt") + 1] = "d3d11"
            upload_filter = "format=nv12,hwupload"
            if "-vf" in args:
                filter_value = args.index("-vf") + 1
                if args.count("-vf") != 1 or filter_value >= len(args) - 1:
                    raise ValueError("Protected AMF encoding accepts one video filter chain")
                args[filter_value] += f",{upload_filter}"
            else:
                args[-1:-1] = ["-vf", upload_filter]
            rewritten.extend(("-init_hw_device", "d3d11va=amd:,vendor_id=0x1002", "-filter_hw_device", "amd"))
        previous = 0
        for number, index in enumerate(inputs):
            native = policy.second_input_arguments if number else policy.input_arguments
            rewritten.extend(args[previous:index])
            rewritten.extend(flat_file_input_options(descriptor=policy.descriptor_protocol))
            rewritten.extend((*native[:-1], "-i", native[-1]))
            previous = index + 2
        rewritten.extend(args[previous:-1])
        if encode_video:
            rewritten.extend(("-threads:v", "2"))
        rewritten.extend(policy.output_arguments)
        return rewritten

    def _read_progress(
        self,
        process: subprocess.Popen[str],
        duration: float,
        stage: str,
        on_progress: ProgressCallback | None,
        heartbeat: _Heartbeat,
        *,
        diagnostics: list[str] | None = None,
    ) -> None:
        """Читать progress pipe (combined stderr in remux), ограничивая частоту обновлений.

        Читать нужно в любом случае, даже без ``on_progress``: иначе труба
        переполнится и FFmpeg встанет на записи. Заодно каждая строка отмечает
        для сторожа простоя, что процесс жив.
        """
        stream = process.stderr if diagnostics is not None else process.stdout
        if stream is None:
            return
        last_emit = 0.0
        last_fraction = 0.0
        finalizing = False
        min_interval = 0.15  # не чаще ~7 обновлений в секунду

        for line, truncated in processes.iter_bounded_lines(
                stream, max_chars=_MAX_STDERR_LINE_CHARS if diagnostics is not None else _MAX_PROGRESS_LINE_CHARS):
            # Любая строка — признак жизни, даже пропущенная ниже по ключу:
            # сторож простоя смотрит именно на эту отметку.
            heartbeat.last = time.monotonic()

            if self._cancelled.is_set():
                break

            match = _PROGRESS_RE.match(line.strip()) if not truncated and len(line) <= _MAX_PROGRESS_LINE_CHARS else None
            if diagnostics is not None and match is None:
                self._append_diagnostic(diagnostics, line)
            if match is None or on_progress is None:
                continue

            key, value = match.group(1), match.group(2)
            if key == "progress" and value == "end":
                # Даже progress=end ещё не является успешным wait()/exit.
                on_progress(last_fraction if duration > 0 else -1.0, "Завершение обработки файла")
                finalizing = True
                continue
            # В обоих ключах единица — микросекунда. Имя *_ms историческое.
            if key not in ("out_time_us", "out_time_ms"):
                continue

            try:
                microseconds = int(value)
            except ValueError:
                continue
            if not 0 <= microseconds <= (1 << 63) - 1:
                continue

            now = time.monotonic()
            if now - last_emit < min_interval:
                continue
            last_emit = now

            if duration > 0:
                fraction = min(0.99, max(last_fraction, microseconds / 1_000_000.0 / duration))
                last_fraction = fraction
                if fraction >= 0.99:
                    finalizing = True
                on_progress(fraction, "Завершение обработки файла" if finalizing else stage)
            else:
                on_progress(-1.0, stage)  # длительность неизвестна → неопределённый прогресс

    def _watch_stall(
        self,
        process: subprocess.Popen[str],
        heartbeat: _Heartbeat,
        stalled: threading.Event,
        finished: threading.Event,
        deadline: float | None = None,
        timed_out: threading.Event | None = None,
    ) -> None:
        """Снять FFmpeg, если он перестал сообщать о прогрессе.

        UI лишь запрашивает отмену. Фоновый владелец обязан выполнить
        TERM/KILL/reap, даже если stdout молчит или основной reader уже вышел.
        """
        interval = max(0.05, min(1.0, _STALL_TIMEOUT / 4))
        # Без номера процесса счётчика нет — сторож работает по прогрессу.
        # Падать ему нельзя: упавший сторож не снял бы и настоящее зависание.
        pid = getattr(process, "pid", None)
        last_io = processes.io_bytes(pid) if pid else None

        while not finished.wait(interval):
            if self._cancelled.is_set():
                self._stop(process)
                return
            if process.poll() is not None:
                processes.release_owned(process)
                return
            if deadline is not None and time.monotonic() >= deadline:
                # wait(timeout) вызывается лишь после EOF stdout. Применяем
                # тот же общий deadline и пока reader ожидает следующую строку.
                if timed_out is not None:
                    timed_out.set()
                log.error("FFmpeg превысил общий срок выполнения — процесс снимается")
                self._stop(process)
                return
            io = processes.io_bytes(pid) if pid else None
            if io is not None and io != last_io:
                # Читает или пишет диск — работает, даже если молчит.
                last_io = io
                heartbeat.last = time.monotonic()
            if time.monotonic() - heartbeat.last < _STALL_TIMEOUT:
                continue

            log.error("FFmpeg молчит дольше %.0f с — процесс снимается сторожем", _STALL_TIMEOUT)
            stalled.set()
            self._stop(process)
            return

    @staticmethod
    def _drain_stderr(process: subprocess.Popen[str], sink: list[str]) -> None:
        if process.stderr is None:
            return
        for line, _truncated in processes.iter_bounded_lines(
                process.stderr, max_chars=_MAX_STDERR_LINE_CHARS):
            FFmpegService._append_diagnostic(sink, line)

    @staticmethod
    def _append_diagnostic(sink: list[str], line: str) -> None:
        text = line.rstrip()
        if text:
            sink.append(text)
            if len(sink) > 400:
                del sink[:200]

    # ------------------------------------------------------------ отмена

    def cancel(self) -> None:
        """Остановить текущий процесс FFmpeg."""
        process = self.request_cancel()
        if process is not None:
            self._reap(process)

    def _stop(self, process: subprocess.Popen[str]) -> None:
        """Снять процесс, не объявляя работу отменённой пользователем.

        Флаг ``_cancelled`` здесь не ставится осознанно: он терминален для
        экземпляра и превратил бы сторожевое снятие в «Операция отменена» —
        пользователь не понял бы, за что.
        """
        with contextlib.suppress(OSError):
            process.terminate()
        try:
            self._reap(process)
        finally:
            # Лидер уже мог выйти, оставив stdout у потомка. Reap одного
            # лидера не освобождает pipe; lease закрывает всё своё дерево.
            processes.release_owned(process)

    @staticmethod
    def _reap(process: subprocess.Popen[str]) -> None:
        """Дождаться завершения снятого процесса, а не дождавшись — убить."""
        try:
            process.wait(timeout=_KILL_GRACE)
        except subprocess.TimeoutExpired:
            with contextlib.suppress(OSError):
                process.kill()
            with contextlib.suppress(subprocess.TimeoutExpired, OSError):
                process.wait(timeout=_KILL_GRACE)

    def request_cancel(self) -> subprocess.Popen[str] | None:
        """Попросить FFmpeg остановиться, не блокируя вызывающий поток.

        UI использует этот вариант: ожидать завершения процесса должен
        рабочий поток, а не обработчик кнопки «Отмена».
        """
        self._cancelled.set()
        with self._lock:
            process = self._process
        if process is None or process.poll() is not None:
            return None

        log.info("Остановка процесса FFmpeg")
        try:
            process.terminate()
        except OSError:
            return None
        return process

    @property
    def cancelled(self) -> bool:
        return self._cancelled.is_set()

    # ------------------------------------------------------------ версия

    def version(self, *, cancelled: Callable[[], bool] | None = None) -> str:
        if self._path is None:
            return ""
        try:
            completed = processes.run_owned(
                [str(self._path), "-version"],
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=15,
                cancelled=cancelled,
                **processes.quiet_kwargs(),
            )
        except (OSError, subprocess.SubprocessError):
            return ""
        first = completed.stdout.splitlines()[0] if completed.stdout else ""
        match = re.search(r"ffmpeg version (\S+)", first)
        return match.group(1) if match else first[:60]
