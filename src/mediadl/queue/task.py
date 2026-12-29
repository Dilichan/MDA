"""Фабрика задач очереди и сериализация для восстановления после перезапуска."""

from __future__ import annotations

import logging
import uuid
from types import UnionType
from typing import Any, Union, get_args, get_origin

from mediadl.config.settings import AppSettings
from mediadl.core.models import (
    NO_TITLE,
    DownloadMode,
    DownloadOptions,
    DownloadTask,
    MediaInfo,
    TaskStatus,
)
from mediadl.utils.coercion import coerce_value
from mediadl.utils.url_parser import detect_platform, normalize_url

log = logging.getLogger(__name__)


def build_options(settings: AppSettings, overrides: dict[str, Any] | None = None) -> DownloadOptions:
    """Опции по умолчанию из настроек, поверх которых ложится выбор пользователя."""
    options = DownloadOptions(
        mode=DownloadMode.VIDEO_AUDIO,
        original_quality=settings.video.prefer_original,
        target_height=settings.video.default_height or None,
        container=settings.video.container,
        audio_format=settings.audio.format,
        audio_bitrate=settings.audio.bitrate,
        allow_transcode=settings.video.allow_transcode,
        allow_upscale=settings.video.allow_upscale,
        add_padding=settings.video.add_padding,
        embed_thumbnail=settings.audio.embed_cover,
        embed_metadata=settings.download.embed_metadata,
        write_thumbnail=settings.download.write_thumbnail,
        write_description=settings.download.write_description,
        subtitles_enabled=settings.subtitles.enabled,
        subtitle_languages=list(settings.subtitles.languages),
        subtitle_format=settings.subtitles.format,
        subtitle_embed=settings.subtitles.embed,
        # Старый settings.json мог содержать оба флага. До первого
        # переключения сохраняем прежний приоритет встраивания, но не
        # отправляем воркеру противоречивую задачу.
        subtitle_burn_in=settings.subtitles.burn_in and not settings.subtitles.embed,
        subtitle_manual_languages=list(settings.subtitles.languages),
        subtitle_automatic_languages=(
            list(settings.subtitles.languages)
            if settings.subtitles.include_automatic else []
        ),
        subtitle_write_manual=True,
        subtitle_write_automatic=settings.subtitles.include_automatic,
        normalize_audio=settings.audio.normalize,
        hardware_acceleration=settings.video.hardware_acceleration,
        output_directory=str(settings.general.resolved_download_dir()),
        conflict_policy=settings.download.conflict_policy,
    )

    if overrides:
        apply_overrides(options, overrides)
    return options


def _target_types(annotation: Any) -> tuple[type, ...]:
    """Типы, допустимые для поля, без ``None``.

    Тип берётся из аннотации модели, а не из текущего значения: у полей
    вроде ``target_height: int | None`` значение по умолчанию — ``None``,
    и по нему тип не определить.
    """
    origin = get_origin(annotation)
    if origin is UnionType or origin is Union:
        return tuple(arg for arg in get_args(annotation) if arg is not type(None))
    if origin is not None:
        return (origin,)
    return (annotation,) if isinstance(annotation, type) else ()


def apply_overrides(options: DownloadOptions, overrides: dict[str, Any]) -> DownloadOptions:
    """Применить словарь из QML к опциям, приводя типы.

    QML передаёт числа и флаги строками, поэтому значения приводятся к типу
    поля модели.
    """
    fields = DownloadOptions.model_fields

    for key, value in overrides.items():
        if value is None or key not in fields:
            continue

        if key == "mode":
            try:
                options.mode = DownloadMode(str(value))
            except ValueError:
                log.warning("Неизвестный режим загрузки: %s", value)
            continue

        types = _target_types(fields[key].annotation)

        kind = next((k for k in (bool, int, float, list) if k in types), str)
        try:
            coerced = coerce_value(value, kind)
        except (TypeError, ValueError):
            log.warning("Некорректное значение параметра %s: %r", key, value)
            continue

        setattr(options, key, coerced)

    return options


def create_task(
    url: str,
    settings: AppSettings,
    *,
    media_info: MediaInfo | None = None,
    overrides: dict[str, Any] | None = None,
    quality_label: str = "",
    options: DownloadOptions | None = None,
) -> DownloadTask:
    """Создать задачу очереди из ссылки и выбранных параметров.

    Готовые ``options`` принимаются, чтобы менеджер не собирал их дважды —
    для проверки на повтор и для самой задачи.
    """
    options = options if options is not None else build_options(settings, overrides)
    if quality_label:
        options.quality_label = quality_label

    task = DownloadTask(
        url=url.strip(),
        normalized_url=normalize_url(url),
        platform=detect_platform(url),
        media_info=media_info,
        options=options,
        status=TaskStatus.QUEUED,
    )
    return task


def task_to_state(task: DownloadTask, position: int) -> dict[str, Any]:
    """Представление задачи для сохранения в SQLite."""
    info = task.media_info
    media: dict[str, Any] | None = None
    if info is not None:
        # Подписанные адреса дорожек истекают между запусками. Сохраняем
        # сведения для UI, а запуск восстановленной задачи обновит форматы.
        media = info.model_dump(mode="json", exclude={"formats", "audio_formats"})
        media["width"], media["height"] = info.source_resolution
    return {
        "task_id": task.id,
        "url": task.url,
        "normalized_url": task.normalized_url,
        "platform": task.platform,
        "title": task.title,
        "options": task.options.model_dump(mode="json"),
        "media": media,
        "status": task.status.value,
        "position": position,
    }


def task_from_state(state: dict[str, Any], settings: AppSettings) -> DownloadTask | None:
    """Восстановить задачу из сохранённого состояния."""
    url = str(state.get("url") or "")
    if not url:
        return None

    try:
        options = DownloadOptions.model_validate(state.get("options") or {})
    except Exception as exc:
        log.warning("Не удалось восстановить параметры задачи: %s", exc)
        options = build_options(settings)

    media_info: MediaInfo | None = None
    raw_media = state.get("media")
    if raw_media:
        try:
            media_info = MediaInfo.model_validate(raw_media)
        except (ValueError, TypeError) as exc:
            # Сведения о ролике не прочитались — задача переспросит их у
            # сервиса. Молчать нельзя: иначе смену схемы никто не увидит.
            log.warning("Сведения о ролике не восстановлены, будут запрошены заново: %s", exc)
            media_info = None

    title = str(state.get("title") or "")
    if media_info is None and title:
        media_info = MediaInfo(title=title)
    elif media_info is not None:
        # Читаем также прежний локальный формат с сохранёнными stream URL.
        media_info.width, media_info.height = media_info.source_resolution
        media_info.formats = []
        media_info.audio_formats = []
        if not media_info.title:
            media_info.title = title

    task = DownloadTask(
        id=str(state.get("task_id") or "") or uuid.uuid4().hex[:12],
        url=url,
        # Старый ключ терял scheme/port; восстановить их можно только из
        # исходной ссылки, а не из сохранённой неоднозначной нормализации.
        normalized_url=normalize_url(url),
        platform=str(state.get("platform") or detect_platform(url)),
        media_info=media_info,
        options=options,
        status=TaskStatus.QUEUED,
    )
    return task


def task_to_view(task: DownloadTask) -> dict[str, Any]:
    """Словарь для модели интерфейса."""
    from mediadl.utils.formatting import (
        format_eta,
        format_resolution,
        format_size,
        format_speed,
    )

    info = task.media_info
    width, height = info.source_resolution if info else (None, None)

    return {
        "id": task.id,
        "url": task.url,
        "title": task.title or NO_TITLE,
        "author": info.author if info else "",
        "platform": task.platform,
        "thumbnail": task.thumbnail,
        "status": task.status.value,
        "statusLabel": task.status.label,
        "stage": task.stage.value,
        "stageLabel": task.stage.label,
        "progress": task.progress,
        "speedText": format_speed(task.speed) if task.speed else "",
        "etaText": format_eta(task.eta) if task.eta else "",
        "downloadedText": format_size(task.downloaded_bytes),
        "totalText": format_size(task.total_bytes) if task.total_bytes else "—",
        "sizeText": (
            f"{format_size(task.downloaded_bytes)} из {format_size(task.total_bytes)}"
            if task.total_bytes
            else format_size(task.downloaded_bytes)
        ),
        "qualityText": task.options.quality_label,
        "modeLabel": task.options.mode.label,
        "resolution": format_resolution(width, height) if width and height else "",
        "outputPath": task.output_path,
        "extraPaths": task.extra_paths,
        "error": task.error,
        "errorDetails": task.error_details,
        "errorCode": task.error_code,
        "canPause": task.status is TaskStatus.RUNNING,
        "canResume": task.status is TaskStatus.PAUSED,
        "canRetry": task.status in {TaskStatus.FAILED, TaskStatus.CANCELLED},
        "isFinished": task.status.is_final,
        # Убрать можно всё, что не качается прямо сейчас: восстановленная
        # после перезапуска задача «на паузе» иначе возвращалась бы при
        # каждом запуске, держа недокачанное во временной папке.
        "canRemove": task.status is not TaskStatus.RUNNING,
        # Карточка задачи не сравнивает статус со словами: что показать,
        # решено здесь.
        "isActive": task.status is TaskStatus.RUNNING,
        "isQueued": task.status is TaskStatus.QUEUED,
        "isFailed": task.status is TaskStatus.FAILED,
        "isCompleted": task.status is TaskStatus.COMPLETED,
        "showsProgress": not task.status.is_final,
        "hasFile": bool(task.output_path),
    }
