"""Сведения о ролике: разбор ответа yt-dlp в модели приложения.

Сам yt-dlp запускается отдельным процессом через ``ytdlp_cli`` —
внутренностей библиотеки здесь нет, она обновляется без нас.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

from mediadl.config.settings import AppSettings
from mediadl.core.models import (
    NO_TITLE,
    MediaFormat,
    MediaInfo,
    PlaylistEntry,
    SubtitleTrack,
    audio_rank,
    video_rank,
)
from mediadl.downloader import ytdlp_cli
from mediadl.downloader.exceptions import (
    DownloadError,
    ErrorCode,
)
from mediadl.services.cookies import CookieService
from mediadl.utils import numbers
from mediadl.utils.bitrate import bytes_for
from mediadl.utils.logging import safe_url_for_log
from mediadl.utils.url_parser import (
    EMPTY_URL,
    detect_platform,
    is_single_video_url,
    is_supported_scheme,
)

log = logging.getLogger(__name__)

# Чем yt-dlp обозначает отсутствующую дорожку. Всё остальное, включая
# пустое место, — «кодек неизвестен», а не «дорожки нет».
_NO_TRACK = frozenset({"none", "null"})


class MetadataService:
    """Извлечение сведений о медиа."""

    def __init__(self, settings: AppSettings, cookies: CookieService | None = None) -> None:
        self._settings = settings
        # cookies могут отсутствовать: разбор готового ответа сети не требует.
        self._cookies = cookies

    # ------------------------------------------------------------ публичное API

    def fetch(
        self,
        url: str,
        *,
        task_id: str = "-",
        flat_playlist: bool = True,
        ffmpeg_path: Path | None = None,
        cancelled: Callable[[], bool] | None = None,
    ) -> MediaInfo:
        """Получить сведения о ссылке. Бросает ``DownloadError`` при неудаче."""
        if not url or not url.strip():
            raise DownloadError(ErrorCode.INVALID_URL, EMPTY_URL)

        url = url.strip()
        if not is_supported_scheme(url):
            raise DownloadError(
                ErrorCode.INVALID_URL, f"Недопустимая схема ссылки: {url[:80]}", url=url
            )

        # Ссылка на конкретный ролик разбирается как ролик, даже если в ней
        # остался `list`. Иначе yt-dlp отдаёт плоский список из двухсот
        # элементов без форматов, и скачивать оказывается нечего.
        single_video = is_single_video_url(url)

        # Ключи под конкретный вопрос. Общее — ограничения сети, cookies,
        # путь к FFmpeg — добавит сам `ytdlp_cli`.
        options: list[str] = ["--playlist-items", "1-200"]
        if flat_playlist and not single_video:
            options += ["--yes-playlist", "--flat-playlist"]

        log.info(
            "Анализ ссылки: %s",
            safe_url_for_log(url),
            extra={"task": task_id, "stage": "analyze"},
        )

        def analyse(prepared: Sequence[str]) -> dict[str, Any]:
            return ytdlp_cli.describe_link(
                url,
                self._settings,
                self._cookies,
                extra=prepared,
                task_id=task_id,
                ffmpeg_path=ffmpeg_path,
                cancelled=cancelled,
            )

        try:
            raw = ytdlp_cli.answer_or_explain(options, analyse, cookies=self._cookies, url=url)
        except DownloadError as error:
            log.warning(
                "Не удалось получить сведения (%s): %s",
                error.code.value,
                error.details[:300],
                extra={"task": task_id, "stage": "analyze"},
            )
            raise error

        if not raw:
            raise DownloadError(ErrorCode.UNKNOWN, ytdlp_cli.EMPTY_ANSWER, url=url)

        info = self._build_media_info(raw, url)
        log.info(
            "Получено: «%s» · %s · форматов: %s",
            info.title,
            info.resolution_text,
            len(info.formats),
            extra={"task": task_id, "stage": "analyze"},
        )
        return info

    def _build_media_info(self, raw: dict[str, Any], source_url: str) -> MediaInfo:
        is_playlist = raw.get("_type") == "playlist" or "entries" in raw

        if is_playlist:
            entries = self._extract_entries(raw)
            first = self._first_real_entry(raw)
            base = first if first else raw
        else:
            entries = []
            base = raw

        formats, audio_formats = self._extract_formats(base)
        width, height = self._resolve_dimensions(base, formats)

        info = MediaInfo(
            id=str(base.get("id") or ""),
            url=source_url,
            webpage_url=str(base.get("webpage_url") or raw.get("webpage_url") or source_url),
            platform=detect_platform(source_url),
            extractor=str(base.get("extractor_key") or raw.get("extractor_key") or ""),
            title=str(base.get("title") or raw.get("title") or NO_TITLE),
            author=str(
                base.get("uploader")
                or base.get("channel")
                or base.get("creator")
                or base.get("artist")
                or raw.get("uploader")
                or ""
            ),
            description=str(base.get("description") or ""),
            thumbnail_url=self._best_thumbnail(base),
            duration=numbers.as_float(base.get("duration")),
            upload_date=str(base.get("upload_date") or ""),
            width=width,
            height=height,
            fps=numbers.as_float(base.get("fps")),
            is_live=bool(base.get("is_live")),
            was_live=bool(base.get("was_live")),
            is_playlist=is_playlist,
            playlist_title=str(raw.get("title") or "") if is_playlist else "",
            playlist_count=len(entries) if is_playlist else 0,
            playlist_entries=entries,
            formats=formats,
            audio_formats=audio_formats,
            subtitles=self._extract_subtitles(base),
            age_limit=int(base.get("age_limit") or 0),
        )

        info.requires_cookies = bool(base.get("age_limit")) or _mentions_login(base)
        return info

    @staticmethod
    def _first_real_entry(raw: dict[str, Any]) -> dict[str, Any] | None:
        for entry in raw.get("entries") or []:
            if isinstance(entry, dict) and entry.get("formats"):
                return entry
        for entry in raw.get("entries") or []:
            if isinstance(entry, dict):
                return entry
        return None

    @staticmethod
    def _extract_entries(raw: dict[str, Any]) -> list[PlaylistEntry]:
        entries: list[PlaylistEntry] = []
        for index, item in enumerate(raw.get("entries") or [], start=1):
            if not isinstance(item, dict):
                continue
            entries.append(
                PlaylistEntry(
                    index=index,
                    id=str(item.get("id") or ""),
                    title=str(item.get("title") or f"Элемент {index}"),
                    url=str(item.get("url") or item.get("webpage_url") or ""),
                    duration=numbers.as_float(item.get("duration")),
                    selected=True,
                )
            )
        return entries

    def _extract_formats(
        self, raw: dict[str, Any]
    ) -> tuple[list[MediaFormat], list[MediaFormat]]:
        """Разделить форматы на видео (включая совмещённые) и чисто аудио."""
        video: list[MediaFormat] = []
        audio: list[MediaFormat] = []
        duration = numbers.as_float(raw.get("duration")) or 0.0

        for item in raw.get("formats") or []:
            if not isinstance(item, dict):
                continue

            has_video = _track_is_there(item.get("vcodec"))
            has_audio = _track_is_there(item.get("acodec"))

            if not has_video and not has_audio:
                continue

            fmt = self._make_format(item, has_video, has_audio, duration)
            if has_video:
                video.append(fmt)
            else:
                audio.append(fmt)

        # Совмещённый формат без разбиения (некоторые сайты отдают только его).
        if not video and not audio and _is_media_entry(raw):
            video.append(self._make_format(raw, True, True, duration))

        video.sort(key=video_rank, reverse=True)
        audio.sort(key=audio_rank, reverse=True)

        return video, audio

    @staticmethod
    def _make_format(
        item: dict[str, Any], has_video: bool, has_audio: bool, duration: float
    ) -> MediaFormat:
        vcodec = _clean_codec(item.get("vcodec")) or None
        acodec = _clean_codec(item.get("acodec")) or None
        ext = str(item.get("ext") or "")
        tbr = numbers.as_float(item.get("tbr"))
        vbr = numbers.as_float(item.get("vbr")) or (tbr if has_video and not has_audio else None)
        abr = numbers.as_float(item.get("abr")) or (tbr if has_audio and not has_video else None)

        file_size = numbers.as_int(item.get("filesize"))
        estimated = numbers.as_int(item.get("filesize_approx"))
        if file_size is None and estimated is None and tbr and duration:
            estimated = bytes_for(tbr, duration)

        dynamic_range = str(item.get("dynamic_range") or "")
        is_hdr = bool(dynamic_range) and dynamic_range.upper() not in {"SDR", ""}

        return MediaFormat(
            format_id=str(item.get("format_id") or ""),
            extension=ext,
            container=str(item.get("container") or ext).replace("_dash", ""),
            width=numbers.as_int(item.get("width")),
            height=numbers.as_int(item.get("height")),
            fps=numbers.as_float(item.get("fps")),
            video_codec=vcodec if has_video else None,
            audio_codec=acodec if has_audio else None,
            video_bitrate=vbr,
            audio_bitrate=abr,
            total_bitrate=tbr,
            file_size=file_size,
            estimated_size=estimated,
            has_video=has_video,
            has_audio=has_audio,
            is_hdr=is_hdr,
            dynamic_range=dynamic_range or None,
            quality_label=str(item.get("format_note") or item.get("quality_label") or ""),
            language=str(item.get("language") or "") or None,
            protocol=str(item.get("protocol") or "") or None,
            format_note=str(item.get("format_note") or "") or None,
        )

    @staticmethod
    def _resolve_dimensions(
        raw: dict[str, Any], formats: list[MediaFormat]
    ) -> tuple[int | None, int | None]:
        """Реальное разрешение источника — не предполагаем 1080×1920 по умолчанию."""
        width = numbers.as_int(raw.get("width"))
        height = numbers.as_int(raw.get("height"))
        if width and height:
            return width, height

        for fmt in formats:
            if fmt.width and fmt.height:
                return fmt.width, fmt.height

        # Разрешение известно только по высоте — ширину не выдумываем.
        return width, height

    @staticmethod
    def _best_thumbnail(raw: dict[str, Any]) -> str:
        thumbnails = raw.get("thumbnails")
        if isinstance(thumbnails, list) and thumbnails:
            def score(item: Any) -> tuple[int, int]:
                if not isinstance(item, dict):
                    return (0, 0)
                return (
                    numbers.as_int(item.get("preference")) or 0,
                    (numbers.as_int(item.get("width")) or 0) * (numbers.as_int(item.get("height")) or 0),
                )

            best = max(thumbnails, key=score)
            if isinstance(best, dict) and best.get("url"):
                return str(best["url"])

        return str(raw.get("thumbnail") or "")

    @staticmethod
    def _extract_subtitles(raw: dict[str, Any]) -> list[SubtitleTrack]:
        tracks: list[SubtitleTrack] = []
        seen: set[tuple[str, bool]] = set()

        for source, automatic in ((raw.get("subtitles"), False), (raw.get("automatic_captions"), True)):
            if not isinstance(source, dict):
                continue
            for raw_language, variants in source.items():
                language = str(raw_language or "").strip()
                if not language:
                    continue
                key = (language, automatic)
                if key in seen:
                    continue
                seen.add(key)
                # Ответ приходит от внешней программы. У повреждённой
                # записи вместо списка встречается словарь/строка; доступ
                # `variants[0]` тогда ронял весь разбор ссылки только из-за
                # одного необязательного блока субтитров.
                rows = variants if isinstance(variants, list) else []
                extensions = sorted(
                    {
                        str(v.get("ext"))
                        for v in rows
                        if isinstance(v, dict) and v.get("ext")
                    }
                )
                name = ""
                first = next((item for item in rows if isinstance(item, dict)), None)
                if first is not None:
                    name = str(first.get("name") or "")
                tracks.append(
                    SubtitleTrack(
                        language=language,
                        name=name or language,
                        is_automatic=automatic,
                        extensions=extensions,
                    )
                )

        tracks.sort(key=lambda t: (t.is_automatic, t.language))
        return tracks


# ---------------------------------------------------------------- утилиты




def _is_media_entry(raw: dict[str, Any]) -> bool:
    """Отличить настоящий поток от заглушки элемента плейлиста.

    В плоском режиме элемент плейлиста тоже содержит ``url``, но это адрес
    страницы, а не потока. Собранный из него «формат» получал пустой
    ``format_id``, приложение отдавало yt-dlp пустую строку ``-f``, и тот
    отвечал «Requested format is not available» вместо скачивания.
    """
    if not raw.get("url"):
        return False
    if str(raw.get("_type") or "") in {"url", "url_transparent"}:
        return False
    return bool(
        raw.get("format_id") or raw.get("ext") or raw.get("vcodec") or raw.get("acodec")
    )


def _clean_codec(value: Any) -> str:
    if not value:
        return ""
    text = str(value).strip().lower()
    return "" if text in _NO_TRACK else text


def _track_is_there(codec: Any) -> bool:
    """Есть ли у формата такая дорожка — по договору yt-dlp.

    Дорожки нет только там, где так и написано: ``"none"``. Пустое поле,
    отсутствующий ключ и ``null`` означают «кодек неизвестен», и сам
    yt-dlp такой формат считает годным — он везде спрашивает
    ``vcodec != 'none'``, а не «кодек назван».

    Приложение спрашивало обратное — «кодек назван» — и выбрасывало все
    форматы Coub: тот кодек видео не называет вовсе. Оставшись без
    форматов, приложение просило ``best``, а у Coub нет ни одного файла
    со звуком внутри, и человек получал «Формат недоступен» на ролике,
    который yt-dlp скачивает сам по себе.
    """
    if codec is None:
        return True
    return str(codec).strip().lower() not in _NO_TRACK


def _mentions_login(raw: dict[str, Any]) -> bool:
    text = f"{raw.get('title', '')} {raw.get('description', '')}".lower()
    return bool(re.search(r"(sign in|log in|войдите|авторизуйтесь)", text))


def build_media_info_from_raw(raw: dict[str, Any], source_url: str, settings: AppSettings) -> MediaInfo:
    """Собрать ``MediaInfo`` из готового словаря.

    Сеть не используется, поэтому cookies не нужны. Применяется воркером
    загрузки и тестами.
    """
    return MetadataService(settings, cookies=None)._build_media_info(raw, source_url)
