"""Преобразования FFmpeg: масштабирование, извлечение аудио, метаданные,
субтитры, нормализация громкости (разделы 12, 14, 15, 26 ТЗ).

Пропорции всегда сохраняются: используется ``force_original_aspect_ratio=decrease``
и ``force_divisible_by=2``. Чёрные поля добавляются только по явной настройке.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from mediadl.config.defaults import (
    AUDIO_CODEC_FOR_FORMAT,
    CONTAINER_AUDIO_CODECS,
    CONTAINER_VIDEO_CODECS,
    LOSSLESS_AUDIO_FORMATS,
    VIDEO_MUXER_FOR_FORMAT,
)
from mediadl.media.ffmpeg_service import (
    AUDIO_EXTRACTION_STAGE,
    CANCELLED,
    FFmpegResult,
    FFmpegService,
    ProgressCallback,
    missing_file,
    short_ffmpeg_error,
    supports_isolated_amf,
)
from mediadl.media.ffprobe_service import FFprobeService, LocalMediaProbe, ProbeResult
from mediadl.media.hardware_encoder import CPU_FALLBACK_NOTE, HardwareEncoderDetector, detector_for
from mediadl.utils.filename import subtitle_language, three_letter_language
from mediadl.utils.formatting import format_resolution

log = logging.getLogger(__name__)

# Про отсутствующий звук говорят дважды: конвертер отказывается работать,
# а экран предупреждает сразу после разбора файла. Слова одни — иначе
# человек прочтёт про одно и то же двумя разными способами.
NO_AUDIO = "В выбранном файле нет аудиодорожки"


# Битрейт, если в настройке не число: тот же, что подставит конвертер.
DEFAULT_AUDIO_KBPS = 192


def requested_bitrate(bitrate: str) -> int:
    """Битрейт из настройки; непонятное — DEFAULT_AUDIO_KBPS."""
    try:
        return int(bitrate)
    except ValueError:
        return DEFAULT_AUDIO_KBPS


def pointless_upscale(source_kbps: float | None, bitrate: str, audio_format: str) -> str:
    """Предупреждение о битрейте выше исходного — или пустая строка.

    Одно правило на предупреждение до загрузки (страница ссылки) и после
    (конвертер): разбор настройки, запас в десять процентов и форматы без
    потерь, которым битрейт не задают. Копия на странице про последние не
    знала и предупреждала о FLAC, которому конвертер битрейт не ставит.
    """
    if not source_kbps or bitrate == "original":
        return ""
    if audio_format == "original" or audio_format in LOSSLESS_AUDIO_FORMATS:
        return ""
    target = requested_bitrate(bitrate)
    if target > source_kbps * 1.1:
        return upscale_warning(int(source_kbps), target)
    return ""


def upscale_warning(source_kbits: int, target_kbits: int) -> str:
    """Повышать битрейт бессмысленно — сказать об этом одними словами.

    Говорят это двое: конвертер перед работой и разбор ссылки при выборе
    качества звука. Копии уже разошлись — одна досказывала про размер
    файла, вторая обрывалась на полуслове.
    """
    return (
        f"Исходная дорожка — примерно {source_kbits} кбит/с. "
        f"Преобразование в {target_kbits} кбит/с не улучшит качество звука, "
        f"файл станет только больше."
    )


@dataclass(slots=True)
class ConvertResult:
    success: bool
    output: Path | None = None
    error: str = ""
    warning: str = ""
    cancelled: bool = False

    @classmethod
    def of(cls, result: FFmpegResult, output_path: Path, *, warning: str = "") -> ConvertResult:
        """Итог FFmpeg — в итог операции. Одно правило на все операции.

        Отмена — отмена, отказ — короткая ошибка, успех — путь. Пока это
        было переписано в каждой операции, одна копия уже отстала:
        преобразование субтитров не различало отмену и отвечало
        «FFmpeg завершился с ошибкой» там, где человек сам нажал «Отмена».
        """
        if result.cancelled:
            return cls(False, error=CANCELLED, cancelled=True)
        if not result.success:
            return cls(False, error=short_ffmpeg_error(result.stderr))
        return cls(True, output_path, warning=warning)


@dataclass(slots=True)
class MediaTags:
    title: str = ""
    artist: str = ""
    album: str = ""
    date: str = ""
    comment: str = ""

    def as_args(self) -> list[str]:
        args: list[str] = []
        for key, value in (
            ("title", self.title),
            ("artist", self.artist),
            ("album", self.album),
            ("date", self.date),
            ("comment", self.comment),
        ):
            if value:
                args += ["-metadata", f"{key}={value}"]
        return args


# Контейнеры семейства QuickTime/MP4: им нужен +faststart и субтитры
# mov_text. Один набор на все вопросы — раньше их было два, и .m4v получал
# mov_text, но не faststart.
MP4_FAMILY = frozenset({".mp4", ".mov", ".m4v"})
WEBM_FAMILY = frozenset({".webm"})


# ---------------------------------------------------------------- ролик для комнаты

# HDR-исходник нельзя просто записать восемью битами: яркости в нём
# считаны по другой кривой, и обрезка даёт выцветшую серую картинку.
# Проверено на настоящем фильме — «Тайна Коко», HDR10: без этой цепочки
# средняя насыщенность кадра 5,9, с ней 10,9, то есть цвета вдвое меньше.
#
# Цена — ноль: минута 4K занимает те же девятнадцать секунд с цепочкой и
# без неё, потому что упирается в декодирование, а не в фильтр.
TONEMAP = (
    "zscale=t=linear:npl=100,format=gbrpf32le,zscale=p=bt709,"
    "tonemap=hable:desat=0,zscale=t=bt709:m=bt709:r=tv,format=yuv420p"
)


def _scale_filter(landscape_w: int, landscape_h: int) -> str:
    """Ограничить размер кадра, не увеличивая маленькие исходники."""
    portrait_w, portrait_h = landscape_h, landscape_w
    return (
        "scale="
        f"w='if(gt(iw,ih),min(iw,{landscape_w}),min(iw,{portrait_w}))':"
        f"h='if(gt(iw,ih),min(ih,{landscape_h}),min(ih,{portrait_h}))':"
        "force_original_aspect_ratio=decrease:force_divisible_by=2"
    )


def video_filter(landscape_w: int, landscape_h: int, *, hdr: bool) -> str:
    """Цепочка фильтров: размер кадра и, для HDR, приведение к обычному."""
    scale = _scale_filter(landscape_w, landscape_h)
    return f"{scale},{TONEMAP}" if hdr else scale


def _room_input_arguments(source: Path, audio_map: str, subtitle_map: str | None) -> list[str]:
    """Читать звук независимо от окончания редких субтитров.

    У старого MKV с H.264/VFW FFmpeg 9 завершал AAC на последнем коротком
    ASS-событии: полтора часа видео уходили с 30 секундами звука, код
    возврата был нулевым. Отдельный demuxer для субтитров сохраняет полный
    звук и при копировании видео, и при его перекодировании.
    """
    return [
        "-i", str(source),
        *(["-i", str(source)] if subtitle_map else []),
        "-map", "0:v:0", "-map", audio_map,
        *(["-map", subtitle_map.replace("0:", "1:", 1)] if subtitle_map else []),
    ]


def room_remux_arguments(
    source: Path,
    output: Path,
    *,
    audio_map: str,
    subtitle_map: str | None,
    copy_audio: bool,
    audio_kbps: int = 160,
) -> list[str]:
    """Переложить ролик для комнаты: видео байт в байт, лишнее убрать.

    Звук, если он не совместим, сводится в стерео: шесть каналов E-AC-3 у
    слабого ПК булькают и в копии. Текст перекладывается в MP4 как есть:
    ни одного лишнего кадра, ни одной секунды кодирования.
    """
    return [
        *_room_input_arguments(source, audio_map, subtitle_map),
        "-c:v", "copy",
        *(["-c:a", "copy"] if copy_audio else ["-c:a", "aac", "-ac", "2", "-b:a", f"{audio_kbps}k"]),
        *(["-c:s", "mov_text"] if subtitle_map else []),
        "-movflags", "+faststart",
        str(output),
    ]


def room_encode_arguments(
    source: Path,
    output: Path,
    *,
    audio_map: str,
    subtitle_map: str | None,
    width: int,
    height: int,
    video_kbps: int,
    audio_kbps: int,
    hdr: bool,
    encoder: str,
    copy_audio: bool = False,
) -> list[str]:
    """Пережать ролик под потолок комнаты выбранным кодировщиком.

    Одно место на аргументы FFmpeg для комнаты: пока их собирала сама
    подготовка ролика, она не знала про аппаратные кодировщики и всегда
    кодировала процессором. Совместимый звук копируется, если бюджет
    позволяет; остальной приводится к AAC stereo с рассчитанным битрейтом.
    """
    return [
        *_room_input_arguments(source, audio_map, subtitle_map),
        *(["-c:s", "mov_text"] if subtitle_map else []),
        "-vf", video_filter(width, height, hdr=hdr),
        "-fpsmax", "30",
        "-c:v", encoder,
        *HardwareEncoderDetector.bitrate_args(encoder, video_kbps),
        "-pix_fmt", "yuv420p",
        *(["-c:a", "copy"] if copy_audio else
          ["-c:a", "aac", "-ac", "2", "-b:a", f"{audio_kbps}k" if audio_kbps else "96k"]),
        "-movflags", "+faststart",
        str(output),
    ]


class Converter:
    """Все операции перекодирования и преобразования."""

    def __init__(
        self,
        ffmpeg: FFmpegService,
        ffprobe: FFprobeService | None = None,
        detector: HardwareEncoderDetector | None = None,
    ) -> None:
        self._ffmpeg = ffmpeg
        self._ffprobe = ffprobe or LocalMediaProbe()
        self._detector = detector or detector_for(ffmpeg.path)

    # ------------------------------------------------------------ раздельные дорожки

    def merge_to_longest_track(
        self,
        video: Path,
        audio: Path,
        output_path: Path,
        *,
        on_progress: ProgressCallback | None = None,
    ) -> ConvertResult:
        """Склеить раздельные дорожки, повторяя короткую до длины длинной.

        Coub хранит короткую видеопетлю и полную музыкальную дорожку
        отдельными файлами. Обычная склейка ``-c copy`` оставляет их как
        есть: после десяти секунд картинка замирает, а музыка продолжается.

        Повторяется та дорожка, что короче: музыка длиннее — крутится видео,
        видео длиннее — крутится музыка. Ролик выходит длиной в длинную
        дорожку, и обрезанных среди них нет. Круг короткой обрывается на
        середине: ``-shortest`` останавливает результат на единственном
        конечном входе — той самой длинной дорожке. Перекодирования
        нет ни у одной из них.
        """
        if not video.is_file():
            return ConvertResult(False, error=missing_file(video))
        if not audio.is_file():
            return ConvertResult(False, error=missing_file(audio))

        video_probe = self._ffprobe.probe(video)
        audio_probe = self._ffprobe.probe(audio)
        video_duration = video_probe.duration if video_probe else 0.0
        audio_duration = audio_probe.duration if audio_probe else 0.0
        # При неизвестной длительности повторяется видео: у Coub петля
        # короче музыки, а -shortest в любом случае оставляет результат
        # конечным. Крутить оба входа нельзя: остановиться будет негде.
        known = video_duration > 0 and audio_duration > 0
        loop_video = not known or audio_duration > video_duration
        loop_audio = known and video_duration > audio_duration
        loop = ["-stream_loop", "-1"]

        log.info(
            "Склейка раздельных дорожек: видео %.3f с, звук %.3f с, повтор: %s",
            video_duration,
            audio_duration,
            "видео" if loop_video else "звук" if loop_audio else "не нужен",
        )
        args = [
            *(loop if loop_video else []),
            "-i", str(video),
            *(loop if loop_audio else []),
            "-i", str(audio),
            "-map", "0:v:0",
            "-map", "1:a:0",
            "-c", "copy",
            "-shortest",
        ]
        if output_path.suffix.lower() in MP4_FAMILY:
            args += ["-movflags", "+faststart"]
        args.append(str(output_path))
        output_path.parent.mkdir(parents=True, exist_ok=True)

        expected_bytes = None
        if known:
            expected_bytes = int(
                video.stat().st_size * max(1.0, audio_duration / video_duration)
                + audio.stat().st_size * max(1.0, video_duration / audio_duration)
            )

        result = self._ffmpeg.run(
            args,
            duration=max(video_duration, audio_duration),
            stage="Склейка видео и звука",
            on_progress=on_progress,
            output_path=output_path,
            expected_output_bytes=expected_bytes,
        )
        return ConvertResult.of(result, output_path)

    # ------------------------------------------------------------ масштабирование

    def scale_video(
        self,
        source: Path,
        output_path: Path,
        target_width: int,
        target_height: int,
        *,
        add_padding: bool = False,
        allow_upscale: bool = False,
        hardware: str = "auto",
        codec: str = "h264",
        quality: int = 21,
        copy_audio: bool = True,
        faststart: bool = True,
        on_progress: ProgressCallback | None = None,
        probe: ProbeResult | None = None,
    ) -> ConvertResult:
        """Уменьшить разрешение с сохранением пропорций.

        ``probe`` принимается, чтобы повтор на процессоре не спрашивал
        FFprobe о том же файле второй раз.
        """
        if not source.is_file():
            return ConvertResult(False, error=missing_file(source))

        probe = probe if probe is not None else self._ffprobe.probe(source)
        duration = probe.duration if probe else 0.0

        if probe and probe.video and not allow_upscale:
            src_w = probe.video.width or 0
            src_h = probe.video.height or 0
            if src_w and src_h and (target_width > src_w or target_height > src_h):
                return ConvertResult(
                    False,
                    error=(
                        f"Исходное разрешение {format_resolution(src_w, src_h)} меньше "
                        f"запрошенного {format_resolution(target_width, target_height)}. "
                        "Увеличение отключено в настройках."
                    ),
                )

        encoder, warning = self._detector.resolve(hardware, codec)
        if warning:
            log.warning(warning)

        # decrease + divisible_by=2: не растягиваем, не обрезаем, размеры чётные.
        scale = (
            f"scale={target_width}:{target_height}"
            ":force_original_aspect_ratio=decrease:force_divisible_by=2"
        )
        filters = [scale]
        if add_padding:
            filters.append(
                f"pad={target_width}:{target_height}:(ow-iw)/2:(oh-ih)/2:color=black"
            )

        args: list[str] = [
            "-i", str(source),
            "-vf", ",".join(filters),
            "-c:v", encoder,
            *self._detector.quality_args(encoder, quality),
            "-pix_fmt", "yuv420p",
        ]

        if copy_audio and probe and probe.has_audio:
            args += ["-c:a", "copy"]
        elif probe and probe.has_audio:
            args += ["-c:a", "aac", "-b:a", "192k"]
        else:
            args += ["-an"]

        if output_path.suffix.lower() in MP4_FAMILY and faststart:
            args += ["-movflags", "+faststart"]

        args.append(str(output_path))
        output_path.parent.mkdir(parents=True, exist_ok=True)

        result = self._ffmpeg.run(
            args,
            duration=duration,
            stage="Изменение разрешения",
            on_progress=on_progress,
            output_path=output_path,
        )

        failed = not result.cancelled and not result.success
        if failed and not result.no_space and not self._detector.is_software(encoder):
            # Аппаратный энкодер мог отказать на конкретном материале.
            log.warning(CPU_FALLBACK_NOTE)
            return self.scale_video(
                source, output_path, target_width, target_height,
                add_padding=add_padding, allow_upscale=allow_upscale,
                hardware="cpu", codec=codec, quality=quality,
                copy_audio=copy_audio, faststart=faststart, on_progress=on_progress,
                probe=probe,
            )
        return ConvertResult.of(result, output_path, warning=warning)

    def fit_container(
        self,
        source: Path,
        output_path: Path,
        *,
        target_width: int | None = None,
        target_height: int | None = None,
        add_padding: bool = False,
        allow_upscale: bool = False,
        hardware: str = "auto",
        quality: int = 21,
        faststart: bool = True,
        on_progress: ProgressCallback | None = None,
        probe: ProbeResult | None = None,
        protected_video: bool = False,
    ) -> ConvertResult:
        """Привести кодеки к контейнеру, при необходимости изменив размер.

        Это отдельная операция от обычного remux: несовместимый H.264/MP3
        нельзя сначала записать в WebM, а затем исправить. Исходник приходит
        в промежуточном MKV, видео и звук перекодируются только когда этого
        требует контейнер. Известные битрейты сохраняются. При `protected_video`
        поддерживаемые кодировщики пишут в изолированный каталог задачи.
        """
        if not source.is_file():
            return ConvertResult(False, error=missing_file(source))
        probe = probe if probe is not None else self._ffprobe.probe(source)
        if probe is None or probe.video is None:
            return ConvertResult(False, error="Не удалось определить видеодорожку")

        target = output_path.suffix.lower().lstrip(".")
        allowed_video = CONTAINER_VIDEO_CODECS.get(target, frozenset())
        allowed_audio = CONTAINER_AUDIO_CODECS.get(target, frozenset())
        video_codec = (probe.video.codec or "").split(".", 1)[0].lower()
        audio_codec = (
            (probe.audio.codec or "").split(".", 1)[0].lower()
            if probe.audio is not None else ""
        )
        scaling = bool(target_width and target_height)
        transcode_video = scaling or bool(
            allowed_video and video_codec not in allowed_video
        )
        transcode_audio = bool(
            probe.audio is not None and allowed_audio and audio_codec not in allowed_audio
        )

        if scaling and not allow_upscale:
            source_width = probe.video.width or 0
            source_height = probe.video.height or 0
            if (
                source_width and source_height
                and target_width is not None and target_height is not None
                and (target_width > source_width or target_height > source_height)
            ):
                return ConvertResult(
                    False,
                    error=(
                        f"Исходное разрешение {format_resolution(source_width, source_height)} "
                        f"меньше запрошенного {format_resolution(target_width, target_height)}. "
                        "Увеличение отключено в настройках."
                    ),
                )

        args: list[str] = ["-i", str(source), "-map", "0:v:0", "-map", "0:a:0?"]
        warning = ""
        encoder = ""
        if transcode_video:
            if target == "webm":
                encoder = "libvpx-vp9"
            else:
                encoder, warning = self._detector.resolve(hardware, "h264")
                if warning:
                    log.warning(warning)
            if scaling:
                scale = (
                    f"scale={target_width}:{target_height}"
                    ":force_original_aspect_ratio=decrease:force_divisible_by=2"
                )
                filters = [scale]
                if add_padding:
                    filters.append(
                        f"pad={target_width}:{target_height}:"
                        "(ow-iw)/2:(oh-ih)/2:color=black"
                    )
                args += ["-vf", ",".join(filters)]
            args += ["-c:v", encoder]
            if probe.video.bitrate:
                args += ["-b:v", str(probe.video.bitrate)]
            elif target == "webm":
                args += ["-crf", str(quality), "-b:v", "0"]
            else:
                args += self._detector.quality_args(encoder, quality)
            args += ["-pix_fmt", "yuv420p"]
        else:
            args += ["-c:v", "copy"]

        if probe.audio is None:
            args += ["-an"]
        elif transcode_audio:
            audio_encoder = "libopus" if target == "webm" else "aac"
            args += ["-c:a", audio_encoder]
            args += ["-b:a", str(probe.audio.bitrate or 192_000)]
        else:
            args += ["-c:a", "copy"]

        if output_path.suffix.lower() in MP4_FAMILY and faststart:
            args += ["-movflags", "+faststart"]
        args.append(str(output_path))
        output_path.parent.mkdir(parents=True, exist_ok=True)

        stage = "Преобразование контейнера"
        software_encode = encoder in ("libx264", "libvpx-vp9") or (not encoder and transcode_audio)
        if protected_video and target in VIDEO_MUXER_FOR_FORMAT and (software_encode or supports_isolated_amf(encoder)):
            result = self._ffmpeg.run_task_encode(
                args, source=source, output=output_path, duration=probe.duration,
                stage=stage, on_progress=on_progress,
            )
        else:
            result = self._ffmpeg.run(
                args, duration=probe.duration, stage=stage,
                on_progress=on_progress, output_path=output_path,
            )
        if (
            not result.cancelled
            and not result.success
            and not result.no_space
            and encoder
            and target != "webm"
            and not self._detector.is_software(encoder)
        ):
            log.warning(CPU_FALLBACK_NOTE)
            return self.fit_container(
                source,
                output_path,
                target_width=target_width,
                target_height=target_height,
                add_padding=add_padding,
                allow_upscale=allow_upscale,
                hardware="cpu",
                quality=quality,
                faststart=faststart,
                on_progress=on_progress,
                probe=probe,
                protected_video=protected_video,
            )
        return ConvertResult.of(result, output_path, warning=warning)

    # ------------------------------------------------------------ аудио

    def extract_audio(
        self,
        source: Path,
        output_path: Path,
        *,
        audio_format: str = "mp3",
        bitrate: str = "original",
        normalize: bool = False,
        tags: MediaTags | None = None,
        cover_path: Path | None = None,
        on_progress: ProgressCallback | None = None,
        probe: ProbeResult | None = None,
        protected_audio: bool | Literal["task"] = False,
    ) -> ConvertResult:
        """Извлечь звук с публикацией в файл задачи или в зарезервированный inode."""
        if not source.is_file():
            return ConvertResult(False, error=missing_file(source))

        if audio_format not in AUDIO_CODEC_FOR_FORMAT and audio_format != "original":
            return ConvertResult(False, error=f"Формат аудио не поддерживается: {audio_format}")

        probe = probe if probe is not None else self._ffprobe.probe(source)
        if probe is not None and not probe.has_audio:
            return ConvertResult(False, error=NO_AUDIO)
        duration = probe.duration if probe else 0.0
        source_bitrate = probe.audio.bitrate_kbps if probe and probe.audio else None

        warning = ""
        args: list[str] = ["-i", str(source)]

        # Обложка добавляется вторым входом (только для форматов, где это работает).
        embed_cover = (
            cover_path is not None
            and cover_path.is_file()
            and audio_format in {"mp3", "m4a", "aac", "flac"}
        )
        if protected_audio and embed_cover:
            return ConvertResult(False, error="Защищённое извлечение звука требует одного входного файла")
        if embed_cover:
            args += ["-i", str(cover_path)]

        args += ["-vn"] if not embed_cover else []

        if audio_format == "original" and not normalize:
            args += ["-c:a", "copy"]
        else:
            effective_format = audio_format
            if effective_format == "original":
                effective_format = output_path.suffix.lstrip(".").lower()
                if effective_format == "mp4":
                    effective_format = "m4a"
            codec = AUDIO_CODEC_FOR_FORMAT.get(effective_format)
            if codec is None:
                original_codec = probe.audio.codec if probe and probe.audio else ""
                codec = {
                    "mp3": "libmp3lame", "opus": "libopus", "vorbis": "libvorbis",
                    "flac": "flac", "alac": "alac", "pcm_s16le": "pcm_s16le",
                }.get(original_codec, "aac")
            args += ["-c:a", codec]

            if audio_format not in LOSSLESS_AUDIO_FORMATS and bitrate != "original":
                warning = pointless_upscale(source_bitrate, bitrate, audio_format)
                args += ["-b:a", f"{requested_bitrate(bitrate)}k"]
            elif audio_format not in LOSSLESS_AUDIO_FORMATS:
                args += ["-q:a", "0"]

        if normalize:
            # EBU R128 в один проход — достаточно для выравнивания громкости.
            args += ["-af", "loudnorm=I=-16:TP=-1.5:LRA=11"]

        if embed_cover:
            args += [
                "-map", "0:a:0",
                "-map", "1:v:0",
                "-c:v", "copy",
                "-disposition:v:0", "attached_pic",
            ]
            if audio_format == "mp3":
                args += ["-id3v2_version", "3"]

        if tags is not None:
            args += tags.as_args()

        args.append(str(output_path))
        output_path.parent.mkdir(parents=True, exist_ok=True)

        expected_bytes = None
        if duration > 0:
            audio = probe.audio if probe else None
            if audio_format in LOSSLESS_AUDIO_FORMATS and audio is not None:
                # Верхняя оценка PCM32 вместо размера сжатого исходника:
                # WAV/FLAC могут быть во много раз больше MP3/AAC.
                rate = audio.sample_rate or 48_000
                channels = audio.channels or 2
                expected_bytes = int(duration * rate * channels * 4)
            elif bitrate != "original":
                expected_bytes = int(duration * max(1, requested_bitrate(bitrate)) * 1000 / 8)
            elif audio is not None and audio.bitrate and not normalize:
                expected_bytes = int(duration * audio.bitrate / 8)

        if protected_audio == "task":
            result = self._ffmpeg.run_task_encode(
                args, source=source, output=output_path, duration=duration, stage=AUDIO_EXTRACTION_STAGE,
                on_progress=on_progress, audio_only=True, expected_output_bytes=expected_bytes,
            )
        elif protected_audio:
            result = self._ffmpeg.run_audio_file(args, source=source, output=output_path, duration=duration,
                                                 on_progress=on_progress, expected_output_bytes=expected_bytes)
        else:
            result = self._ffmpeg.run(args, duration=duration, stage=AUDIO_EXTRACTION_STAGE, on_progress=on_progress,
                                      output_path=output_path, expected_output_bytes=expected_bytes)

        if not result.cancelled and not result.success and not result.no_space and embed_cover:
            log.warning("Не удалось встроить обложку, повтор без неё")
            return self.extract_audio(
                source, output_path, audio_format=audio_format, bitrate=bitrate,
                normalize=normalize, tags=tags, cover_path=None, on_progress=on_progress,
                probe=probe,
            )
        return ConvertResult.of(result, output_path, warning=warning)

    # ------------------------------------------------------------ метаданные

    def embed_metadata(
        self,
        source: Path,
        output_path: Path,
        tags: MediaTags,
        *,
        cover_path: Path | None = None,
        on_progress: ProgressCallback | None = None,
    ) -> ConvertResult:
        """Записать теги и обложку копированием потоков (без потери качества)."""
        args: list[str] = ["-i", str(source)]
        has_cover = cover_path is not None and cover_path.is_file()

        if has_cover:
            # Номер обложки считается среди видеопотоков **выхода**. У
            # звукового файла своего видеопотока нет, и обложка становится
            # нулевой; жёсткая единица не совпадала ни с чем, а несовпавший
            # спецификатор FFmpeg молча пропускает: `attached_pic` не
            # ставился, мультиплексор MP4 отвергал mjpeg целиком, и человек
            # получал файл без обложки и без тегов — при обоих включённых
            # переключателях.
            probed = self._ffprobe.probe(source)
            cover_stream = 1 if probed is not None and probed.has_video else 0
            args += ["-i", str(cover_path), "-map", "0", "-map", "1", "-c", "copy",
                     f"-disposition:v:{cover_stream}", "attached_pic"]
        else:
            args += ["-map", "0", "-c", "copy"]

        args += tags.as_args()
        args.append(str(output_path))

        result = self._ffmpeg.run(
            args, stage="Запись метаданных", on_progress=on_progress, output_path=output_path
        )

        # Тот же повтор, что у извлечения звука: контейнер может не принять
        # картинку (WebM не принимает её вовсе), и тогда вместе с обложкой
        # терялись бы теги — а их человек просил отдельной настройкой.
        if not result.cancelled and not result.success and not result.no_space and has_cover:
            log.warning("Не удалось встроить обложку, повтор без неё")
            return self.embed_metadata(
                source, output_path, tags, cover_path=None, on_progress=on_progress
            )
        return ConvertResult.of(result, output_path)

    # ------------------------------------------------------------ субтитры

    def embed_subtitles(
        self,
        source: Path,
        subtitle_paths: list[Path],
        output_path: Path,
        *,
        on_progress: ProgressCallback | None = None,
    ) -> ConvertResult:
        """Встроить субтитры отдельными дорожками (контейнер MKV/MP4).

        Язык каждой дорожки берётся из имени её файла. Список языков в
        порядке выбора человека здесь ни к чему: файлы приходят в другом
        порядке, и дорожка ``en`` получала подпись ``ru``.
        """
        existing = [p for p in subtitle_paths if p.is_file()]
        if not existing:
            return ConvertResult(False, error="Файлы субтитров не найдены")

        args: list[str] = ["-i", str(source)]
        for path in existing:
            args += ["-i", str(path)]

        args += ["-map", "0"]
        for index in range(len(existing)):
            args += ["-map", str(index + 1)]

        args += ["-c", "copy"]
        # Уже лежащие в исходнике дорожки копируем как есть, а кодек
        # задаём только новым. Глобальный `-c:s` пытался превратить PGS в
        # текст и заодно подписывал языком новой дорожки старую.
        existing_count = 0
        try:
            probed = self._ffprobe.probe(source)
            existing_count = len(probed.subtitles) if probed is not None else 0
        except AttributeError:
            # Простая тестовая/внешняя реализация FFprobe может не иметь
            # probe; отсутствие числа безопаснее выдуманного.
            pass

        # MP4 понимает mov_text, WebM — WebVTT, MKV — SRT/ASS.
        target = output_path.suffix.lower()
        subtitle_codec = (
            "mov_text" if target in MP4_FAMILY
            else "webvtt" if target in WEBM_FAMILY
            else "srt"
        )

        for index, path in enumerate(existing):
            output_index = existing_count + index
            # Matroska carries ASS natively. Converting it to SRT drops the
            # script resolution, coordinates and styles, changing placement
            # and apparent font size even though the video is byte-identical.
            codec = (
                "ass" if target not in MP4_FAMILY | WEBM_FAMILY
                and path.suffix.lower() in {".ass", ".ssa"} else subtitle_codec
            )
            args += [f"-c:s:{output_index}", codec]
            language = subtitle_language(path)
            if target in MP4_FAMILY:
                # MP4 и MOV пишут язык тремя буквами, двухбуквенный молча
                # выбрасывают — дорожки оставались без подписи вовсе.
                language = three_letter_language(language)
            if language:
                args += [f"-metadata:s:s:{output_index}", f"language={language}"]

        args.append(str(output_path))

        result = self._ffmpeg.run(
            args, stage="Встраивание субтитров", on_progress=on_progress, output_path=output_path
        )
        return ConvertResult.of(result, output_path)

    def burn_subtitles(
        self,
        source: Path,
        subtitle_path: Path,
        output_path: Path,
        *,
        hardware: str = "auto",
        quality: int = 20,
        on_progress: ProgressCallback | None = None,
        probe: ProbeResult | None = None,
    ) -> ConvertResult:
        """Наложить субтитры на изображение (требует перекодирования)."""
        if not subtitle_path.is_file():
            return ConvertResult(False, error="Файл субтитров не найден")

        probe = probe if probe is not None else self._ffprobe.probe(source)
        duration = probe.duration if probe else 0.0
        webm = output_path.suffix.lower() in WEBM_FAMILY
        if webm:
            # H.264 и скопированный AAC в WebM недопустимы. Это сочетание
            # получалось из штатных настроек «WebM + наложить субтитры» и
            # гарантированно завершалось ошибкой.
            encoder, warning = "libvpx-vp9", ""
        else:
            encoder, warning = self._detector.resolve(hardware, "h264")

        # Путь субтитров экранируется для синтаксиса фильтров FFmpeg.
        # Апостроф обязателен наравне с двоеточием: он закрывает кавычку
        # в разборе фильтра, и у пользователя с именем вида «O'Brien»
        # наложение падало на каждом ролике с невнятной ошибкой разбора.
        escaped = (
            str(subtitle_path)
            .replace("\\", "/")
            .replace(":", "\\:")
            # У фильтрграфа два слоя разбора. Апостроф закрывает внешнюю
            # цитату, три слеша проводят сам знак через оба слоя, затем
            # цитата открывается снова. Обычный \' просто съедал знак и
            # FFmpeg искал другой, несуществующий файл.
            .replace("'", r"'\\\''")
            .replace(",", r"\,")
            .replace(";", r"\;")
            .replace("[", r"\[")
            .replace("]", r"\]")
        )

        if webm:
            video_args = ["-c:v", encoder, "-crf", str(quality), "-b:v", "0"]
            if probe and probe.has_audio:
                audio_codec = str(getattr(probe.audio, "codec", "") or "").lower()
                audio_args = ["-c:a", "copy"] if audio_codec in {"opus", "vorbis"} else [
                    "-c:a", "libopus", "-b:a", "192k",
                ]
            else:
                audio_args = ["-an"]
        else:
            video_args = [
                "-c:v", encoder,
                *self._detector.quality_args(encoder, quality),
            ]
            audio_args = ["-c:a", "copy"]

        args = [
            "-i", str(source),
            "-vf", f"subtitles='{escaped}'",
            *video_args,
            "-pix_fmt", "yuv420p",
            *audio_args,
            str(output_path),
        ]

        result = self._ffmpeg.run(
            args, duration=duration, stage="Наложение субтитров",
            on_progress=on_progress, output_path=output_path,
        )
        if (
            not webm
            and not result.cancelled
            and not result.success
            and not result.no_space
            and not self._detector.is_software(encoder)
        ):
            # Тот же отказ аппаратного кодировщика, что лечится у масштабирования:
            # без повтора субтитры молча оставались за бортом.
            log.warning(CPU_FALLBACK_NOTE)
            return self.burn_subtitles(
                source, subtitle_path, output_path, hardware="cpu", quality=quality,
                on_progress=on_progress, probe=probe,
            )
        return ConvertResult.of(result, output_path, warning=warning)

    # ------------------------------------------------------------ прочее

    def repack(
        self,
        source: Path,
        output_path: Path,
        *,
        faststart: bool = True,
        on_progress: ProgressCallback | None = None,
    ) -> ConvertResult:
        """Переложить видео и звук в контейнер по расширению, не перекодируя.

        Дорожка, которой в новом контейнере нет места, даёт отказ, а не
        перекодирование: решение перекодировать принимает человек
        («Разрешить преобразование»), а не эта операция.
        """
        args = ["-i", str(source), "-map", "0:v", "-map", "0:a?", "-c", "copy"]
        if output_path.suffix.lower() in MP4_FAMILY and faststart:
            args += ["-movflags", "+faststart"]
        args.append(str(output_path))
        probe = self._ffprobe.probe(source)
        result = self._ffmpeg.run(
            args, duration=probe.duration if probe else 0.0, stage="Смена контейнера",
            on_progress=on_progress, output_path=output_path
        )
        return ConvertResult.of(result, output_path)

    def remux_plain(self, source: Path, output_path: Path) -> ConvertResult:
        """Файл в файл, формат — по расширению: субтитры VTT ↔ SRT, обложка WebP → JPEG.

        Одна команда на все такие переводы. Воркер загрузки собирал её сам
        для обложки — прямой вызов FFmpeg из downloader/, которого слой не
        должен знать.
        """
        result = self._ffmpeg.run(["-i", str(source), str(output_path)], output_path=output_path)
        return ConvertResult.of(result, output_path)

    def strip_audio(
        self, source: Path, output_path: Path, *, on_progress: ProgressCallback | None = None
    ) -> ConvertResult:
        """Удалить звуковую дорожку без перекодирования видео."""
        args = ["-i", str(source), "-map", "0:v", "-c", "copy", "-an", str(output_path)]
        result = self._ffmpeg.run(
            args, stage="Удаление звука", on_progress=on_progress, output_path=output_path
        )
        return ConvertResult.of(result, output_path)
