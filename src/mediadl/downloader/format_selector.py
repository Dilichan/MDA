"""Построение списка вариантов скачивания и выбор дорожек (разделы 9–14 ТЗ).

Ключевые принципы:

* показываются реальные разрешения конкретного ролика, а не фиксированный набор;
* «Оригинальное качество» берёт лучшие дорожки и не перекодирует их;
* перекодированный файл никогда не называется оригиналом;
* уменьшение разрешения возможно только с явного согласия пользователя.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field

from mediadl.config.defaults import (
    CONTAINER_AUDIO_CODECS,
    CONTAINER_VIDEO_CODECS,
    profiles_for_orientation,
)
from mediadl.core.models import DownloadMode, DownloadOptions, MediaFormat, MediaInfo, video_rank
from mediadl.downloader.exceptions import DownloadError, ErrorCode
from mediadl.utils.formatting import (
    format_bitrate,
    format_resolution,
    format_size,
    orientation_of,
)
from mediadl.utils.languages import language_tag

log = logging.getLogger(__name__)


@dataclass(slots=True)
class QualityOption:
    """Вариант качества для выпадающего списка интерфейса."""

    key: str                        # уникальный ключ (original / 1080x1920 / fmt:248)
    label: str                      # «Оригинал — 1080 × 1920»
    detail: str = ""                # «H.264 · 30 FPS · MP4 · ≈ 24,1 МБ»
    width: int | None = None
    height: int | None = None
    fps: float | None = None
    video_format_id: str = ""
    audio_format_id: str = ""
    size_bytes: int | None = None
    is_original: bool = False
    requires_transcode: bool = False   # источник не содержит такого разрешения
    requires_merge: bool = False       # нужно объединить видео и аудио
    has_audio: bool = False
    is_hdr: bool = False
    container: str = ""
    video_codec: str = ""
    audio_codec: str = ""
    note: str = ""

    def to_dict(self) -> dict[str, object]:
        return {
            "key": self.key,
            "label": self.label,
            "detail": self.detail,
            "width": self.width or 0,
            "height": self.height or 0,
            "videoFormatId": self.video_format_id,
            "audioFormatId": self.audio_format_id,
            "sizeText": format_size(self.size_bytes) if self.size_bytes else "—",
            "isOriginal": self.is_original,
            "requiresTranscode": self.requires_transcode,
            "requiresMerge": self.requires_merge,
            "hasAudio": self.has_audio,
            "isHdr": self.is_hdr,
            "container": self.container,
            "videoCodec": self.video_codec,
            "audioCodec": self.audio_codec,
            "note": self.note,
        }


# Чем просить файл, когда разобрать форматы не вышло. Дословно то, что
# yt-dlp выбирает без всяких ключей: сперва лучшее видео со звуком
# отдельно, и только потом готовый файл со звуком внутри.
#
# Раньше здесь стояло просто `best` — «готовый файл со звуком». У сайтов,
# которые держат видео и звук порознь (Coub, часть DASH-источников),
# такого файла нет ни одного, и загрузка отказывала на ролике, который
# yt-dlp скачивает сам собой.
WHATEVER_YTDLP_PICKS = "bestvideo*+bestaudio/best"


@dataclass(slots=True)
class Selection:
    """Итог выбора: какие дорожки скачивать и что делать дальше."""

    video: MediaFormat | None = None
    audio: MediaFormat | None = None
    needs_merge: bool = False
    needs_transcode: bool = False
    target_width: int | None = None
    target_height: int | None = None
    container: str = "mp4"
    warnings: list[str] = field(default_factory=list)

    @property
    def format_selector(self) -> str:
        """Строка ``-f`` для yt-dlp."""
        if self.video and self.audio:
            return f"{self.video.format_id}+{self.audio.format_id}"
        if self.video:
            return self.video.format_id
        if self.audio:
            return self.audio.format_id
        return WHATEVER_YTDLP_PICKS

    @property
    def estimated_size(self) -> int | None:
        total = 0
        known = False
        for fmt in (self.video, self.audio):
            if fmt and fmt.size_bytes:
                total += fmt.size_bytes
                known = True
        return total if known else None


def audio_languages(info: MediaInfo) -> list[str]:
    """Known audible tracks, including sources with only combined files."""
    return sorted({tag for fmt in [*info.formats, *info.audio_formats]
                   if fmt.has_audio and (tag := language_tag(fmt.language))})


class FormatSelector:
    """Строит варианты качества и подбирает конкретные дорожки."""

    def __init__(self, info: MediaInfo, *, audio_language: str = "") -> None:
        self._source_info = info
        self._audio_language = language_tag(audio_language)
        if self._audio_language:
            # A combined file already contains its own language. It cannot
            # stand in for another track merely because its video ranks higher.
            formats = [f for f in info.formats if not f.has_audio
                       or language_tag(f.language) == self._audio_language]
            audio = [f for f in info.audio_formats
                     if language_tag(f.language) == self._audio_language]
            if not audio and not any(f.is_audio_only for f in formats):
                # Without a separate audible track only a matching combined
                # file is usable; a higher silent video must not win the rank.
                formats = [f for f in formats if f.has_audio]
            video = max((f for f in formats if f.has_video), key=video_rank, default=None)
            info = info.model_copy(update={
                "formats": formats, "audio_formats": audio,
                "width": video.width if video else None,
                "height": video.height if video else None,
            })
        self._info = info

    # ------------------------------------------------------------ списки для UI

    def video_options(self, *, allow_transcode: bool = False) -> list[QualityOption]:
        """Варианты для режимов «Видео со звуком» и «Видео без звука»."""
        info = self._info
        options: list[QualityOption] = []

        best_video = info.best_video_format
        best_audio = info.best_audio_format

        if best_video is None:
            return options

        # 1. Оригинальное качество.
        source_w, source_h = info.source_resolution
        original_size = (best_video.size_bytes or 0) + (best_audio.size_bytes or 0 if best_audio else 0)
        options.append(
            QualityOption(
                key="original",
                label=f"Оригинал — {format_resolution(source_w, source_h)}",
                detail=self._describe(best_video, best_audio),
                width=source_w,
                height=source_h,
                fps=best_video.fps,
                video_format_id=best_video.format_id,
                audio_format_id=best_audio.format_id if best_audio else "",
                size_bytes=original_size or None,
                is_original=True,
                requires_merge=best_video.is_video_only and best_audio is not None,
                has_audio=best_video.has_audio or best_audio is not None,
                is_hdr=best_video.is_hdr,
                container=best_video.container or best_video.extension,
                video_codec=best_video.video_codec or "",
                audio_codec=(best_audio.audio_codec if best_audio else best_video.audio_codec) or "",
                note="Максимальное доступное качество без перекодирования",
            )
        )

        # 2. Реальные разрешения источника (по одному на каждое разрешение).
        seen: set[tuple[int | None, int | None]] = {(source_w, source_h)}
        for fmt in info.video_formats:
            key = (fmt.width, fmt.height)
            if key in seen or not fmt.height:
                continue
            seen.add(key)

            audio_for = None if fmt.has_audio else best_audio
            size = (fmt.size_bytes or 0) + (audio_for.size_bytes or 0 if audio_for else 0)

            options.append(
                QualityOption(
                    key=f"src:{fmt.format_id}",
                    label=format_resolution(fmt.width, fmt.height),
                    detail=self._describe(fmt, audio_for),
                    width=fmt.width,
                    height=fmt.height,
                    fps=fmt.fps,
                    video_format_id=fmt.format_id,
                    audio_format_id=audio_for.format_id if audio_for else "",
                    size_bytes=size or None,
                    requires_merge=fmt.is_video_only and audio_for is not None,
                    has_audio=fmt.has_audio or audio_for is not None,
                    is_hdr=fmt.is_hdr,
                    container=fmt.container or fmt.extension,
                    video_codec=fmt.video_codec or "",
                    audio_codec=(audio_for.audio_codec if audio_for else fmt.audio_codec) or "",
                )
            )

        # 3. Профили уменьшения — только если пользователь разрешил преобразование.
        if allow_transcode and source_w and source_h:
            orientation = orientation_of(source_w, source_h)
            available_heights = {f.height for f in info.video_formats if f.height}

            for profile_w, profile_h in profiles_for_orientation(orientation):
                if profile_h in available_heights or profile_h >= (source_h or 0):
                    continue
                scaled_w, scaled_h = scale_preserving_aspect(source_w, source_h, profile_w, profile_h)
                if (scaled_w, scaled_h) in seen:
                    continue
                seen.add((scaled_w, scaled_h))

                options.append(
                    QualityOption(
                        key=f"scale:{scaled_w}x{scaled_h}",
                        label=f"{format_resolution(scaled_w, scaled_h)} — преобразование",
                        detail="Скачивается ближайшее качество и уменьшается через FFmpeg",
                        width=scaled_w,
                        height=scaled_h,
                        video_format_id="",
                        audio_format_id=best_audio.format_id if best_audio else "",
                        requires_transcode=True,
                        has_audio=best_audio is not None,
                        note="Пропорции сохраняются, изображение не обрезается",
                    )
                )

        return options

    def audio_options(self) -> list[QualityOption]:
        """Варианты для режима «Только аудио»."""
        info = self._info
        options: list[QualityOption] = []

        candidates = info.audio_formats or [f for f in info.formats if f.has_audio]
        if not candidates:
            return options

        best = info.best_audio_format
        if best:
            options.append(
                QualityOption(
                    key="original",
                    label="Оригинальная дорожка",
                    detail=self._describe_audio(best),
                    audio_format_id=best.format_id,
                    size_bytes=best.size_bytes,
                    is_original=True,
                    has_audio=True,
                    container=best.container or best.extension,
                    audio_codec=best.audio_codec or "",
                    note="Без перекодирования — максимальное качество",
                )
            )

        seen = {best.format_id if best else ""}
        for fmt in candidates:
            if fmt.format_id in seen:
                continue
            seen.add(fmt.format_id)
            options.append(
                QualityOption(
                    key=f"src:{fmt.format_id}",
                    label=self._audio_label(fmt),
                    detail=self._describe_audio(fmt),
                    audio_format_id=fmt.format_id,
                    size_bytes=fmt.size_bytes,
                    has_audio=True,
                    container=fmt.container or fmt.extension,
                    audio_codec=fmt.audio_codec or "",
                )
            )
        return options

    # ------------------------------------------------------------ выбор дорожек

    def select(
        self,
        mode: DownloadMode,
        *,
        quality_key: str = "original",
        container: str = "mp4",
        allow_transcode: bool = False,
        target_height: int | None = None,
    ) -> Selection:
        """Определить дорожки и необходимые операции FFmpeg."""
        if mode == DownloadMode.VIDEO_ONLY and self._audio_language:
            return FormatSelector(self._source_info).select(
                mode, quality_key=quality_key, container=container,
                allow_transcode=allow_transcode, target_height=target_height,
            )
        info = self._info

        if self._audio_language and not info.has_audio_stream:
            raise DownloadError(
                ErrorCode.FORMAT_UNAVAILABLE,
                "Выбранный язык звука недоступен. Обновите сведения о ролике и выберите дорожку.",
            )

        if mode == DownloadMode.AUDIO_ONLY:
            return self._validate_language_selection(self._select_audio(quality_key))

        video, audio, option = self._resolve_video(quality_key, mode, target_height)

        if video is None:
            if self._audio_language:
                raise DownloadError(
                    ErrorCode.FORMAT_UNAVAILABLE,
                    "У источника нет видео с выбранным языком звука.",
                )
            return Selection(warnings=["У источника нет видеодорожек"], container=container)

        if self._audio_language and not video.has_audio and audio is None:
            raise DownloadError(ErrorCode.FORMAT_UNAVAILABLE, "Выбранная звуковая дорожка недоступна.")

        selection = Selection(
            video=video,
            audio=audio,
            container=container,
        )

        if mode == DownloadMode.VIDEO_ONLY:
            selection.audio = None

        selection.needs_merge = selection.video is not None and selection.audio is not None

        # Уменьшение разрешения.
        if option and option.requires_transcode and option.width and option.height:
            if not allow_transcode:
                selection.warnings.append(
                    "Такого разрешения нет у источника. Включите «Разрешить преобразование»."
                )
            else:
                selection.needs_transcode = True
                selection.target_width = option.width
                selection.target_height = option.height
                selection.warnings.append(
                    "Такого разрешения нет у источника — файл будет уменьшен через FFmpeg. "
                    "Это перекодирование, а не оригинал."
                )

        # Совместимость контейнера и кодеков.
        target = container if container != "original" else (video.container or video.extension)
        selection.container = target
        compat_warnings, needs_transcode = check_container_compatibility(
            target, video, selection.audio
        )
        selection.warnings.extend(compat_warnings)
        if needs_transcode and allow_transcode:
            selection.needs_transcode = True

        if info.is_live and not info.was_live:
            selection.warnings.append("Трансляция ещё не завершена — запись может быть неполной")

        return self._validate_language_selection(selection)

    def _validate_language_selection(self, selection: Selection) -> Selection:
        if self._audio_language:
            audible = selection.audio or (selection.video if selection.video and selection.video.has_audio else None)
            if audible is None or language_tag(audible.language) != self._audio_language:
                raise DownloadError(ErrorCode.FORMAT_UNAVAILABLE, "Выбранная звуковая дорожка недоступна.")
            if any(not fmt.format_id for fmt in (selection.video, selection.audio) if fmt is not None):
                # An empty -f can mean the source default. Do not turn a
                # precise language choice into an unrestricted download.
                raise DownloadError(
                    ErrorCode.FORMAT_UNAVAILABLE,
                    "Источник не указал идентификатор дорожки. Обновите сведения о ролике.",
                )
        return selection

    def _select_audio(self, quality_key: str) -> Selection:
        info = self._info
        audio: MediaFormat | None = None

        if quality_key.startswith("src:"):
            wanted = quality_key[4:]
            audio = next((f for f in info.audio_formats if f.format_id == wanted), None)

        if audio is None:
            audio = info.best_audio_format

        if audio is None:
            # Аудио внутри совмещённого формата — извлечём его FFmpeg-ом.
            combined = next((f for f in info.formats if f.has_audio), None)
            if combined is None:
                return Selection(warnings=["У источника нет звуковой дорожки"])
            return Selection(
                video=combined,
                audio=None,
                needs_transcode=True,
            )

        return Selection(audio=audio)

    def _resolve_video(
        self, quality_key: str, mode: DownloadMode, target_height: int | None
    ) -> tuple[MediaFormat | None, MediaFormat | None, QualityOption | None]:
        info = self._info
        best_audio = info.best_audio_format

        options = self.video_options(allow_transcode=True)
        option = next((o for o in options if o.key == quality_key), None)

        if option is None and target_height:
            option = self._closest_option(options, target_height)

        if option is None:
            option = options[0] if options else None

        if option is None:
            return None, None, None

        if option.requires_transcode:
            # Нужен исходник не ниже целевого разрешения.
            source = self._closest_source_above(option.height or 0)
            video = source or info.best_video_format
        elif option.video_format_id:
            video = next(
                (f for f in info.video_formats if f.format_id == option.video_format_id),
                info.best_video_format,
            )
        else:
            video = info.best_video_format

        if video is None:
            return None, None, option

        audio: MediaFormat | None = None
        if mode != DownloadMode.VIDEO_ONLY and not video.has_audio:
            audio = best_audio

        return video, audio, option

    def _closest_option(
        self, options: list[QualityOption], target_height: int
    ) -> QualityOption | None:
        candidates = [o for o in options if o.height and not o.requires_transcode]
        if not candidates:
            return None
        # Ближайшее не превышающее целевое; если такого нет — минимальное доступное.
        below = [o for o in candidates if (o.height or 0) <= target_height]
        pool = below or candidates
        return min(pool, key=lambda o: abs((o.height or 0) - target_height))

    def _closest_source_above(self, height: int) -> MediaFormat | None:
        """Ближайший формат не ниже нужной высоты — чтобы не увеличивать картинку."""
        above = [f for f in self._info.video_formats if (f.height or 0) >= height]
        if above:
            lowest = min((f.height or 0) for f in above)
            return max((f for f in above if (f.height or 0) == lowest), key=video_rank)
        return self._info.best_video_format

    # ------------------------------------------------------------ описания

    @staticmethod
    def _describe(video: MediaFormat, audio: MediaFormat | None) -> str:
        parts: list[str] = []
        if video.fps:
            parts.append(f"{int(video.fps)} FPS")
        if video.video_codec:
            parts.append(_codec_name(video.video_codec))
        if video.is_hdr:
            parts.append("HDR")
        else:
            parts.append("SDR")
        container = (video.container or video.extension).upper()
        if container:
            parts.append(container)

        audio_codec = audio.audio_codec if audio else video.audio_codec
        if audio_codec:
            parts.append(_codec_name(audio_codec))
        elif not video.has_audio and audio is None:
            parts.append("без звука")

        size = (video.size_bytes or 0) + (audio.size_bytes or 0 if audio else 0)
        if size:
            parts.append(format_size(size))

        bitrate = video.video_bitrate or video.total_bitrate
        if bitrate:
            parts.append(format_bitrate(bitrate))

        return " · ".join(parts)

    @staticmethod
    def _describe_audio(fmt: MediaFormat) -> str:
        parts: list[str] = []
        if fmt.audio_codec:
            parts.append(_codec_name(fmt.audio_codec))
        if fmt.audio_bitrate:
            parts.append(format_bitrate(fmt.audio_bitrate))
        container = (fmt.container or fmt.extension).upper()
        if container:
            parts.append(container)
        if fmt.size_bytes:
            parts.append(format_size(fmt.size_bytes))
        if fmt.language:
            parts.append(fmt.language)
        return " · ".join(parts)

    @staticmethod
    def _audio_label(fmt: MediaFormat) -> str:
        codec = _codec_name(fmt.audio_codec or "")
        bitrate = format_bitrate(fmt.audio_bitrate) if fmt.audio_bitrate else ""
        container = (fmt.container or fmt.extension).upper()
        pieces = [p for p in (container, codec, bitrate) if p]
        return " · ".join(pieces) or fmt.format_id


# ---------------------------------------------------------------- утилиты


def scale_preserving_aspect(
    source_w: int, source_h: int, box_w: int, box_h: int
) -> tuple[int, int]:
    """Вписать в рамку с сохранением пропорций, размеры кратны двум.

    Соответствует ``force_original_aspect_ratio=decrease`` и
    ``force_divisible_by=2`` в FFmpeg — картинка не растягивается и не обрезается.
    """
    if source_w <= 0 or source_h <= 0:
        return box_w, box_h

    ratio = min(box_w / source_w, box_h / source_h)
    width = max(2, round(source_w * ratio))
    height = max(2, round(source_h * ratio))
    return width - (width % 2), height - (height % 2)


def quality_key_of(options: DownloadOptions) -> str:
    """Ключ качества задачи — тот, что выбрали на «Главной».

    Ключ едет с задачей. Задачи, сохранённые прежними версиями, ключа не
    несут — для них он восстанавливается из полей выбора здесь, а не в
    воркере: грамматика ключей (`original`, `src:<id>`, `scale:<w>x<h>`)
    живёт в одном модуле с тем, кто её разбирает.
    """
    if options.quality_key:
        return options.quality_key
    if options.mode is DownloadMode.AUDIO_ONLY:
        return f"src:{options.audio_format_id}" if options.audio_format_id else "original"
    if options.original_quality:
        return "original"
    if options.allow_transcode and options.target_width and options.target_height:
        return f"scale:{options.target_width}x{options.target_height}"
    if options.video_format_id:
        return f"src:{options.video_format_id}"
    return "original"


def check_container_compatibility(
    container: str, video: MediaFormat | None, audio: MediaFormat | None
) -> tuple[list[str], bool]:
    """Проверить, поместятся ли кодеки в контейнер без перекодирования."""
    warnings: list[str] = []
    container = (container or "").lower()

    if container in {"", "original", "mkv"}:
        return warnings, False

    allowed_video = CONTAINER_VIDEO_CODECS.get(container)
    allowed_audio = CONTAINER_AUDIO_CODECS.get(container)
    needs_transcode = False

    if video and allowed_video and video.video_codec:
        base = _codec_base(video.video_codec)
        if base and base not in allowed_video:
            warnings.append(
                f"Контейнер {container.upper()} не поддерживает видеокодек "
                f"{_codec_name(video.video_codec)} — потребуется перекодирование "
                f"или сохранение в MKV."
            )
            needs_transcode = True

    if audio and allowed_audio and audio.audio_codec:
        base = _codec_base(audio.audio_codec)
        if base and base not in allowed_audio:
            warnings.append(
                f"Контейнер {container.upper()} не поддерживает аудиокодек "
                f"{_codec_name(audio.audio_codec)} — звук будет перекодирован."
            )
            needs_transcode = True

    return warnings, needs_transcode


_CODEC_NAMES = {
    "avc1": "H.264", "avc": "H.264", "h264": "H.264",
    "hev1": "H.265", "hvc1": "H.265", "hevc": "H.265", "h265": "H.265",
    "av01": "AV1", "av1": "AV1",
    "vp9": "VP9", "vp09": "VP9", "vp8": "VP8",
    "mp4a": "AAC", "aac": "AAC",
    "opus": "Opus", "vorbis": "Vorbis", "mp3": "MP3",
    "flac": "FLAC", "alac": "ALAC", "ac3": "AC-3", "eac3": "E-AC-3",
}


def _codec_base(codec: str) -> str:
    return codec.split(".")[0].strip().lower()


def _codec_name(codec: str) -> str:
    if not codec:
        return ""
    return _CODEC_NAMES.get(_codec_base(codec), _codec_base(codec).upper())
