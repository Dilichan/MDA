"""Анализ медиафайлов через FFprobe.

Используется перед перекодированием: приложение не должно перекодировать
файл, если достаточно копирования потоков (раздел 26 ТЗ).
"""

from __future__ import annotations

import contextlib
import json
import logging
import subprocess
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from mediadl.media.input_policy import flat_file_input_options
from mediadl.utils import numbers, paths, processes
from mediadl.utils.formatting import orientation_of

log = logging.getLogger(__name__)
MAX_PROBE_JSON_BYTES = 16 * 1024 * 1024
MAX_PROBE_ERROR_BYTES = 64 * 1024


@dataclass(slots=True)
class StreamInfo:
    index: int = 0
    kind: str = ""            # video / audio / subtitle
    codec: str = ""
    width: int | None = None
    height: int | None = None
    fps: float | None = None
    bitrate: int | None = None   # бит/с, как отдаёт FFprobe

    @property
    def bitrate_kbps(self) -> int | None:
        """Битрейт в кбит/с — единица, в которой его читают и показывают."""
        return self.bitrate // 1000 if self.bitrate else None
    channels: int | None = None
    sample_rate: int | None = None
    language: str = ""
    # Название дорожки из контейнера. У субтитров различаются обычно
    # только им: «Надписи (AniSlovo)» против «Полные (AniSlovo)».
    title: str = ""
    pixel_format: str = ""
    is_hdr: bool = False


@dataclass(slots=True)
class ProbeResult:
    path: Path
    duration: float = 0.0
    size: int = 0
    container: str = ""
    bitrate: int | None = None
    streams: list[StreamInfo] = field(default_factory=list)
    tags: dict[str, str] = field(default_factory=dict)

    @property
    def video(self) -> StreamInfo | None:
        return next((s for s in self.streams if s.kind == "video"), None)

    @property
    def audio(self) -> StreamInfo | None:
        return next(iter(self.audio_streams), None)

    @property
    def audio_streams(self) -> list[StreamInfo]:
        """Все звуковые дорожки по порядку.

        Порядок — это и есть номер, которым дорожку просят: mpv берёт
        `aid = номер + 1`, FFmpeg — `-map 0:a:<номер>`.
        """
        return [s for s in self.streams if s.kind == "audio"]

    @property
    def subtitles(self) -> list[StreamInfo]:
        return [s for s in self.streams if s.kind == "subtitle"]

    @property
    def has_video(self) -> bool:
        return self.video is not None

    @property
    def has_audio(self) -> bool:
        return self.audio is not None

    @property
    def orientation(self) -> str:
        stream = self.video
        return orientation_of(stream.width, stream.height) if stream else "unknown"


class FFprobeService:
    """Обёртка над ``ffprobe``."""

    def __init__(self, ffprobe_path: Path | None = None, *, flat_media: bool = False) -> None:
        self._path = ffprobe_path or paths.find_binary("ffprobe")
        self._flat_media = flat_media

    @property
    def available(self) -> bool:
        return self._path is not None

    @property
    def path(self) -> Path | None:
        return self._path

    def probe(
        self,
        media_path: Path,
        *,
        timeout: float = 60.0,
        stop: threading.Event | None = None,
    ) -> ProbeResult | None:
        """Прочитать сведения о файле. ``None`` — файл не читается."""
        if self._path is None:
            log.warning("FFprobe недоступен, анализ файла пропущен")
            return None
        if not media_path.is_file():
            log.warning("Файл для анализа не найден: %s", media_path)
            return None

        command = [
            str(self._path),
            "-v", "error",
            "-print_format", "json",
            "-show_format",
            "-show_streams",
        ]

        data = self._read_json(command, media_path, timeout=timeout, stop=stop)
        return self._parse(media_path, data) if data is not None else None

    def _read_json(
        self, command: list[str], media_path: Path, *, timeout: float,
        stop: threading.Event | None,
    ) -> dict | None:
        process: subprocess.Popen[bytes] | None = None
        try:
            policy = processes.media_probe_policy(Path(command[0])) if self._flat_media else None
            with contextlib.ExitStack() as inputs:
                launch: dict[str, Any] = {}
                if policy is not None:
                    # A regular readonly descriptor remains seekable, including
                    # MP4 with a trailing moov. The platform policy grants this
                    # media input without granting its containing directory.
                    launch = {"popen_factory": policy.popen_factory,
                              "resource_limits": policy.resource_limits,
                              "atomic_job": policy.atomic_job,
                              "stdin": inputs.enter_context(media_path.open("rb"))}
                options = flat_file_input_options(descriptor=policy.descriptor_protocol) if policy else []
                source = list(policy.input_arguments) if policy else [str(media_path)]
                process = processes.popen_owned(
                    [*command, *options, *source],
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    **processes.quiet_kwargs(),
                    **launch,
                )
            stdout, stderr = processes.capture_bounded(
                process, stdout_limit=MAX_PROBE_JSON_BYTES,
                stderr_limit=MAX_PROBE_ERROR_BYTES, timeout=timeout,
                cancelled=stop.is_set if stop is not None else None,
            )
        except InterruptedError:
            log.info("Разбор FFprobe отменён: %s", media_path.name)
            if process is not None:
                self._stop_process(process)
            return None
        except subprocess.TimeoutExpired:
            log.error("FFprobe не ответил за %.1f с: %s", timeout, media_path)
            if process is not None:
                self._stop_process(process)
            return None
        except (OSError, subprocess.SubprocessError) as exc:
            if process is not None:
                self._stop_process(process)
            log.error("Ошибка запуска FFprobe: %s", exc)
            return None
        finally:
            if process is not None:
                try:
                    processes.release_owned(process)
                finally:
                    for stream in (process.stdout, process.stderr):
                        if stream is not None:
                            with contextlib.suppress(OSError):
                                stream.close()

        if process.returncode != 0:
            log.warning("FFprobe вернул код %s: %s", process.returncode,
                        stderr[:300].decode("utf-8", "replace"))
            return None

        try:
            data = json.loads(stdout.decode("utf-8", "replace"))
        except (ValueError, RecursionError) as exc:
            log.warning("Не удалось разобрать ответ FFprobe: %s", exc)
            return None

        if not _valid_probe_output(data):
            log.warning("FFprobe вернул неподдерживаемую структуру данных")
            return None
        return data

    @staticmethod
    def _stop_process(process: subprocess.Popen[bytes]) -> None:
        """Остановить FFprobe и обязательно собрать завершившийся процесс."""
        with contextlib.suppress(OSError):
            processes.stop_tree(process)
        with contextlib.suppress(OSError, subprocess.SubprocessError):
            # После kill процесс обычно уже собран. Ошибка здесь не должна
            # превращать отмену выбора папки в падение фоновой задачи.
            process.wait(timeout=2.0)

    def sample_bitrates(
        self, media_path: Path, *, seconds: float = 30.0, timeout: float = 60.0,
        stop: threading.Event | None = None,
    ) -> dict[int, int]:
        """Оценить битрейт потоков по пакетам начала файла, в бит/с.

        WebM и некоторые MKV не записывают ``bit_rate``/``BPS`` у потоков.
        Вычитать из общего битрейта выдуманные 192 кбит/с опасно: у очень
        компактного ролика видео превращалось в 1 кбит/с. Читаем не кадры,
        а только размеры пакетов короткого участка — это быстро и не
        декодирует видео.
        """
        if self._path is None or not media_path.is_file():
            return {}
        sample_seconds = max(1.0, float(seconds))
        command = [
            str(self._path),
            "-v", "error",
            "-read_intervals", f"%+{sample_seconds:g}",
            "-show_packets",
            "-show_entries", "packet=stream_index,size,pts_time,duration_time",
            "-print_format", "json",
        ]
        data = self._read_json(command, media_path, timeout=timeout, stop=stop)
        if data is None:
            return {}
        packets = data.get("packets") or []

        # index → [байты, первая секунда, конец последнего пакета]
        totals: dict[int, list[float]] = {}
        for packet in packets:
            index = numbers.as_int(packet.get("stream_index"))
            packet_size = numbers.as_int(packet.get("size"))
            if index is None or not packet_size or packet_size < 0:
                continue
            pts = numbers.as_float(packet.get("pts_time"))
            duration = numbers.as_float(packet.get("duration_time")) or 0.0
            bucket = totals.setdefault(index, [0.0, float("inf"), float("-inf")])
            bucket[0] += packet_size
            if pts is not None:
                bucket[1] = min(bucket[1], pts)
                bucket[2] = max(bucket[2], pts + max(0.0, duration))

        measured: dict[int, int] = {}
        for index, (total_bytes, first, end) in totals.items():
            span = end - first
            if not 0.1 <= span <= sample_seconds * 1.5:
                span = sample_seconds
            measured[index] = max(1, round(total_bytes * 8 / span))
        return measured

    def _parse(self, media_path: Path, data: dict) -> ProbeResult:
        fmt = data.get("format") or {}
        result = ProbeResult(
            path=media_path,
            duration=numbers.as_float(fmt.get("duration")) or 0.0,
            size=int(numbers.as_float(fmt.get("size")) or 0),
            container=str(fmt.get("format_name") or ""),
            bitrate=int(numbers.as_float(fmt.get("bit_rate")) or 0) or None,
            tags={str(k).lower(): str(v) for k, v in (fmt.get("tags") or {}).items()},
        )

        for raw in data.get("streams") or []:
            kind = str(raw.get("codec_type") or "")
            if kind not in {"video", "audio", "subtitle"}:
                continue

            # Обложки внутри контейнера — это не видеодорожка.
            disposition = raw.get("disposition") or {}
            if kind == "video" and disposition.get("attached_pic"):
                continue

            transfer = str(raw.get("color_transfer") or "")
            primaries = str(raw.get("color_primaries") or "")

            result.streams.append(
                StreamInfo(
                    index=numbers.as_int(raw.get("index")) or 0,
                    kind=kind,
                    codec=str(raw.get("codec_name") or ""),
                    width=numbers.as_int(raw.get("width")),
                    height=numbers.as_int(raw.get("height")),
                    fps=_parse_fps(raw.get("avg_frame_rate") or raw.get("r_frame_rate")),
                    bitrate=(numbers.as_int(raw.get("bit_rate"))
                             or numbers.as_int((raw.get("tags") or {}).get("BPS"))
                             or numbers.as_int((raw.get("tags") or {}).get("BPS-eng"))),
                    channels=numbers.as_int(raw.get("channels")),
                    sample_rate=numbers.as_int(raw.get("sample_rate")),
                    language=str((raw.get("tags") or {}).get("language") or ""),
                    title=str((raw.get("tags") or {}).get("title") or ""),
                    pixel_format=str(raw.get("pix_fmt") or ""),
                    is_hdr=transfer in {"smpte2084", "arib-std-b67"} or primaries == "bt2020",
                )
            )

        return result


class LocalMediaProbe(FFprobeService):
    """Probe local media through the native regular-file boundary."""

    def __init__(self, ffprobe_path: Path | None = None) -> None:
        super().__init__(ffprobe_path, flat_media=True)


def _valid_probe_output(data: object) -> bool:
    """A sandboxed codec's output is still untrusted input to the parent."""
    if not isinstance(data, dict):
        return False
    fmt = data.get("format")
    if fmt is not None and not isinstance(fmt, dict):
        return False

    def tags_valid(tags: object) -> bool:
        return tags is None or (isinstance(tags, dict) and all(
            not isinstance(value, (dict, list)) for value in tags.values()
        ))

    def scalars_valid(row: dict, names: tuple[str, ...]) -> bool:
        return all(not isinstance(row.get(name), (dict, list)) for name in names)

    if fmt is not None and (not tags_valid(fmt.get("tags")) or not scalars_valid(
            fmt, ("duration", "size", "format_name", "bit_rate"))):
        return False
    for collection, limit in (("streams", 1024), ("packets", 131_072)):
        rows = data.get(collection)
        if rows is None:
            continue
        if not isinstance(rows, list) or len(rows) > limit:
            return False
        for row in rows:
            if not isinstance(row, dict):
                return False
            fields: tuple[tuple[str, int], ...]
            if collection == "streams":
                if (not tags_valid(row.get("tags")) or (row.get("disposition") is not None
                        and not isinstance(row["disposition"], dict))):
                    return False
                fields = (("index", 65535),)
                if not scalars_valid(row, (
                    "codec_type", "codec_name", "width", "height", "avg_frame_rate",
                    "r_frame_rate", "bit_rate", "channels", "sample_rate", "pix_fmt",
                    "color_transfer", "color_primaries",
                )):
                    return False
            else:
                fields = (("stream_index", 65535), ("size", 2**63 - 1))
                if not scalars_valid(row, ("pts_time", "duration_time")):
                    return False
            for name, maximum in fields:
                if row.get(name) is not None:
                    value = numbers.as_int(row[name])
                    if value is None or value > maximum:
                        return False
    return True


def _parse_fps(value: object) -> float | None:
    """``30000/1001`` → ``29.97``."""
    if not value:
        return None
    text = str(value)
    if "/" in text:
        numerator, _, denominator = text.partition("/")
        den, num = numbers.as_float(denominator), numbers.as_float(numerator)
        if den and num is not None:
            return numbers.as_float(round(num / den, 3))
        return None
    return numbers.as_float(text)
