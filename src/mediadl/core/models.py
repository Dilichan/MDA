"""Модели данных приложения (раздел 36 ТЗ).

Модели строятся на Pydantic v2 и служат единым контрактом между слоями:
yt-dlp → выбор формата → очередь → интерфейс → база данных.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from enum import StrEnum
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, computed_field

from mediadl.config.defaults import ORIGINAL_QUALITY
from mediadl.utils.formatting import (
    format_bitrate,
    format_duration,
    format_resolution,
    format_resolution_labeled,
    format_size,
    orientation_label,
    orientation_of,
)

# Как называется ролик, у которого названия нет. Так пишут и разбор
# ссылки, когда сайт не дал заголовка, и история, когда его не сохранили.
NO_TITLE = "Без названия"


class Orientation(StrEnum):
    VERTICAL = "vertical"
    HORIZONTAL = "horizontal"
    SQUARE = "square"
    UNKNOWN = "unknown"


class DownloadMode(StrEnum):
    """Режим скачивания (раздел 9 ТЗ)."""

    VIDEO_AUDIO = "video_audio"          # видео со звуком
    VIDEO_ONLY = "video_only"            # видео без звука
    AUDIO_ONLY = "audio_only"            # только аудио
    SEPARATE_TRACKS = "separate_tracks"  # оригинальные дорожки двумя файлами

    @property
    def label(self) -> str:
        return {
            DownloadMode.VIDEO_AUDIO: "Видео со звуком",
            DownloadMode.VIDEO_ONLY: "Видео без звука",
            DownloadMode.AUDIO_ONLY: "Только аудио",
            DownloadMode.SEPARATE_TRACKS: "Видео и аудио отдельными файлами",
        }[self]


class TaskStatus(StrEnum):
    QUEUED = "queued"
    RUNNING = "running"
    PAUSED = "paused"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"

    @property
    def label(self) -> str:
        return {
            TaskStatus.QUEUED: "В очереди",
            TaskStatus.RUNNING: "Выполняется",
            TaskStatus.PAUSED: "Приостановлено",
            TaskStatus.COMPLETED: "Завершено",
            TaskStatus.FAILED: "Ошибка",
            TaskStatus.CANCELLED: "Отменено",
        }[self]

    @property
    def is_final(self) -> bool:
        return self in (TaskStatus.COMPLETED, TaskStatus.FAILED, TaskStatus.CANCELLED)


class TaskStage(StrEnum):
    """Этапы обработки задачи (раздел 17 ТЗ)."""

    WAITING = "waiting"
    FETCHING_INFO = "fetching_info"
    DOWNLOADING_VIDEO = "downloading_video"
    DOWNLOADING_AUDIO = "downloading_audio"
    MERGING = "merging"
    CONVERTING = "converting"
    SAVING = "saving"
    DONE = "done"
    ERROR = "error"
    CANCELLED = "cancelled"

    @property
    def label(self) -> str:
        return {
            TaskStage.WAITING: "Ожидание",
            TaskStage.FETCHING_INFO: "Получение информации",
            TaskStage.DOWNLOADING_VIDEO: "Скачивание видео",
            TaskStage.DOWNLOADING_AUDIO: "Скачивание аудио",
            TaskStage.MERGING: "Объединение",
            TaskStage.CONVERTING: "Преобразование",
            TaskStage.SAVING: "Сохранение",
            TaskStage.DONE: "Завершено",
            TaskStage.ERROR: "Ошибка",
            TaskStage.CANCELLED: "Отменено",
        }[self]


class MediaFormat(BaseModel):
    """Один доступный вариант скачивания, полученный от yt-dlp."""

    model_config = ConfigDict(populate_by_name=True)

    format_id: str
    extension: str = ""
    container: str = ""
    width: int | None = None
    height: int | None = None
    fps: float | None = None
    video_codec: str | None = None
    audio_codec: str | None = None
    video_bitrate: float | None = None   # кбит/с
    audio_bitrate: float | None = None   # кбит/с
    total_bitrate: float | None = None   # кбит/с
    file_size: int | None = None         # точный размер, если известен
    estimated_size: int | None = None    # приблизительный размер
    has_video: bool = False
    has_audio: bool = False
    is_hdr: bool = False
    dynamic_range: str | None = None
    quality_label: str = ""
    language: str | None = None
    protocol: str | None = None
    format_note: str | None = None

    @computed_field  # type: ignore[prop-decorator]
    @property
    def orientation(self) -> str:
        return orientation_of(self.width, self.height)

    @computed_field  # type: ignore[prop-decorator]
    @property
    def size_bytes(self) -> int | None:
        return self.file_size or self.estimated_size

    @computed_field  # type: ignore[prop-decorator]
    @property
    def size_text(self) -> str:
        value = self.file_size or self.estimated_size
        if value is None:
            return "—"
        prefix = "" if self.file_size else "≈ "
        return prefix + format_size(value)

    @computed_field  # type: ignore[prop-decorator]
    @property
    def resolution_text(self) -> str:
        return format_resolution_labeled(self.width, self.height)

    @computed_field  # type: ignore[prop-decorator]
    @property
    def bitrate_text(self) -> str:
        return format_bitrate(self.total_bitrate or self.video_bitrate or self.audio_bitrate)

    @property
    def is_video_only(self) -> bool:
        return self.has_video and not self.has_audio

    @property
    def is_audio_only(self) -> bool:
        return self.has_audio and not self.has_video

    @property
    def is_combined(self) -> bool:
        return self.has_video and self.has_audio

    @property
    def pixels(self) -> int:
        return (self.width or 0) * (self.height or 0)



class SubtitleTrack(BaseModel):
    language: str
    name: str = ""
    is_automatic: bool = False
    extensions: list[str] = Field(default_factory=list)

    @property
    def display_name(self) -> str:
        base = self.name or self.language
        return f"{base} (авто)" if self.is_automatic else base


class PlaylistEntry(BaseModel):
    """Элемент плейлиста в диалоге выбора (раздел 16 ТЗ)."""

    index: int
    id: str = ""
    title: str = ""
    url: str = ""
    duration: float | None = None
    selected: bool = True
    status: str = "Ожидание"

    @computed_field  # type: ignore[prop-decorator]
    @property
    def duration_text(self) -> str:
        return format_duration(self.duration)


def video_rank(fmt: MediaFormat) -> tuple[int, float, float, int]:
    """Порядок «лучше» для видео — один на сортировку, «лучший формат» и подбор источника.

    Размер — последний довод, как и у самого yt-dlp: у форматов без
    названного разрешения и битрейта все прочие ключи равны нулю, и без
    него «лучшим» оказывался просто первый в списке. Пока правило жило в
    трёх местах, они совпадали только потому, что ``max`` берёт первый из
    равных в уже отсортированном списке.
    """
    return (fmt.pixels, fmt.fps or 0, fmt.video_bitrate or 0, fmt.size_bytes or 0)


def audio_rank(fmt: MediaFormat) -> tuple[float, int]:
    """Порядок «лучше» для звука."""
    return (fmt.audio_bitrate or 0, fmt.size_bytes or 0)


class MediaInfo(BaseModel):
    """Метаданные найденного медиа (раздел 8 ТЗ)."""

    model_config = ConfigDict(populate_by_name=True)

    id: str = ""
    url: str = ""
    webpage_url: str = ""
    platform: str = ""
    extractor: str = ""
    title: str = ""
    author: str = ""
    description: str = ""
    thumbnail_url: str = ""
    thumbnail_path: str = ""
    duration: float | None = None
    upload_date: str = ""
    width: int | None = None
    height: int | None = None
    fps: float | None = None
    is_live: bool = False
    was_live: bool = False
    is_playlist: bool = False
    playlist_title: str = ""
    playlist_count: int = 0
    playlist_entries: list[PlaylistEntry] = Field(default_factory=list)
    formats: list[MediaFormat] = Field(default_factory=list)
    audio_formats: list[MediaFormat] = Field(default_factory=list)
    subtitles: list[SubtitleTrack] = Field(default_factory=list)
    requires_cookies: bool = False
    age_limit: int = 0

    @computed_field  # type: ignore[prop-decorator]
    @property
    def orientation(self) -> str:
        if self.width and self.height:
            return orientation_of(self.width, self.height)
        best = self.best_video_format
        if best:
            return orientation_of(best.width, best.height)
        return Orientation.UNKNOWN.value

    @computed_field  # type: ignore[prop-decorator]
    @property
    def orientation_text(self) -> str:
        return orientation_label(self.orientation)

    @computed_field  # type: ignore[prop-decorator]
    @property
    def duration_text(self) -> str:
        return format_duration(self.duration)

    @computed_field  # type: ignore[prop-decorator]
    @property
    def resolution_text(self) -> str:
        width, height = self.source_resolution
        return format_resolution_labeled(width, height)

    @property
    def source_resolution(self) -> tuple[int | None, int | None]:
        """Реальное исходное разрешение — из метаданных или лучшего формата."""
        if self.width and self.height:
            return self.width, self.height
        best = self.best_video_format
        if best:
            return best.width, best.height
        return None, None

    @property
    def video_formats(self) -> list[MediaFormat]:
        return [f for f in self.formats if f.has_video]

    @property
    def best_video_format(self) -> MediaFormat | None:
        candidates = self.video_formats
        if not candidates:
            return None
        return max(candidates, key=video_rank)

    @property
    def best_audio_format(self) -> MediaFormat | None:
        candidates = self.audio_formats or [f for f in self.formats if f.is_audio_only]
        if not candidates:
            return None
        return max(candidates, key=audio_rank)

    @property
    def has_audio_stream(self) -> bool:
        return bool(self.audio_formats) or any(f.has_audio for f in self.formats)

    @property
    def short_description(self) -> str:
        text = " ".join((self.description or "").split())
        return text[:300] + "…" if len(text) > 300 else text


class DownloadOptions(BaseModel):
    """Пользовательский выбор для конкретной задачи."""

    mode: DownloadMode = DownloadMode.VIDEO_AUDIO
    video_format_id: str = ""       # пусто = автоматический выбор
    audio_format_id: str = ""
    audio_language: str = ""       # пусто = выбор источника; иначе точный тег языка
    original_quality: bool = True   # режим «Оригинальное качество»
    target_height: int | None = None
    target_width: int | None = None
    container: str = "mp4"          # mp4 / mkv / webm / mov / original
    audio_format: str = "mp3"       # mp3 / m4a / opus / ogg / wav / flac / aac / original
    audio_bitrate: str = "original"  # original / 320 / 256 / 192 / 128 / 96
    allow_transcode: bool = False
    allow_upscale: bool = False
    add_padding: bool = False
    embed_thumbnail: bool = True
    embed_metadata: bool = True
    write_thumbnail: bool = False
    write_description: bool = False
    subtitles_enabled: bool = False
    subtitle_languages: list[str] = Field(default_factory=list)
    subtitle_format: str = "srt"
    subtitle_embed: bool = False
    subtitle_burn_in: bool = False
    # Ручные и автоматические дорожки — разные строки на главном экране.
    # Одного общего списка языков недостаточно: человек может выбрать
    # ручные ru и автоматические en либо обе дорожки одного языка.
    subtitle_manual_languages: list[str] = Field(default_factory=list)
    subtitle_automatic_languages: list[str] = Field(default_factory=list)
    # Флаги оставлены для чтения задач прошлой версии. Новые задачи несут
    # точные списки выше, и воркер восстанавливает старую форму только если
    # оба списка пусты.
    subtitle_write_manual: bool = True
    subtitle_write_automatic: bool = False
    normalize_audio: bool = False
    hardware_acceleration: str = "auto"
    output_directory: str = ""
    conflict_policy: str = "rename"
    playlist_items: list[int] = Field(default_factory=list)
    quality_label: str = ORIGINAL_QUALITY
    # Ключ качества, выбранный на «Главной» (`original`, `src:<id>`,
    # `scale:<w>x<h>`). Едет с задачей: воркер не восстанавливает выбор из
    # полей заново. Пусто — задача сохранена прежней версией, ключ
    # восстанавливает format_selector.quality_key_of.
    quality_key: str = ""




class DownloadTask(BaseModel):
    """Задача очереди (раздел 36 ТЗ)."""

    model_config = ConfigDict(arbitrary_types_allowed=True)

    id: str = Field(default_factory=lambda: uuid.uuid4().hex[:12])
    url: str
    normalized_url: str = ""
    platform: str = ""
    media_info: MediaInfo | None = None
    options: DownloadOptions = Field(default_factory=DownloadOptions)
    status: TaskStatus = TaskStatus.QUEUED
    stage: TaskStage = TaskStage.WAITING
    progress: float = 0.0
    speed: float | None = None
    eta: float | None = None
    downloaded_bytes: int = 0
    total_bytes: int | None = None
    output_path: str = ""
    extra_paths: list[str] = Field(default_factory=list)
    created_at: datetime = Field(default_factory=datetime.now)
    started_at: datetime | None = None
    completed_at: datetime | None = None
    error: str = ""
    error_details: str = ""
    error_code: str = ""
    retry_count: int = 0
    history_id: int | None = None

    @property
    def title(self) -> str:
        if self.media_info and self.media_info.title:
            return self.media_info.title
        return self.url

    @property
    def thumbnail(self) -> str:
        if self.media_info:
            return self.media_info.thumbnail_path or self.media_info.thumbnail_url
        return ""

    @property
    def duration(self) -> float | None:
        return self.media_info.duration if self.media_info else None

    def to_history_row(self) -> dict[str, Any]:
        """Представление задачи для таблицы истории."""
        info = self.media_info
        width, height = info.source_resolution if info else (None, None)
        return {
            "source_url": self.url,
            "normalized_url": self.normalized_url,
            "title": self.title,
            "author": info.author if info else "",
            "platform": self.platform or (info.platform if info else ""),
            "media_type": self.options.mode.value,
            "selected_format": self.options.quality_label,
            "resolution": format_resolution(width, height),
            "file_path": self.output_path,
            "file_size": self._output_size(),
            "duration": self.duration,
            "status": self.status.value,
            "thumbnail_path": info.thumbnail_path if info else "",
        }

    def _output_size(self) -> int:
        from pathlib import Path

        total = 0
        for path_str in [self.output_path, *self.extra_paths]:
            if not path_str:
                continue
            path = Path(path_str)
            if path.is_file():
                total += path.stat().st_size
        return total
