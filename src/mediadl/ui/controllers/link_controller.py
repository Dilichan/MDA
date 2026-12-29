"""Контроллер главного экрана: разбор ссылок, анализ, списки форматов."""

from __future__ import annotations

import logging
from threading import Event
from typing import TYPE_CHECKING, Any

from PySide6.QtCore import Property, QLocale, QObject, Signal, Slot

from mediadl.config.settings import AppSettings
from mediadl.core.models import DownloadMode, MediaInfo
from mediadl.downloader.exceptions import DownloadError, classify
from mediadl.downloader.format_selector import FormatSelector, QualityOption, audio_languages
from mediadl.media.converter import pointless_upscale
from mediadl.services import clipboard
from mediadl.ui.controllers.background import LatestJob
from mediadl.ui.models.list_models import (
    FormatListModel,
    PlaylistListModel,
    SubtitleListModel,
)
from mediadl.utils import paths
from mediadl.utils.formatting import format_date, format_size, plural
from mediadl.utils.languages import language_tag
from mediadl.utils.url_parser import ParsedUrl, detect_platform, parse_many

if TYPE_CHECKING:
    from mediadl.app.bootstrap import BootstrapResult
    from mediadl.downloader.metadata_service import MetadataService

log = logging.getLogger(__name__)


class _AnalysisTask:
    """Фоновое получение метаданных — интерфейс не блокируется."""

    def __init__(self, controller: LinkController, url: str, token: int) -> None:
        self._controller = controller
        self._url = url
        self._token = token

    def run(self, stop: Event) -> None:
        try:
            if stop.is_set():
                return
            info = self._controller.metadata.fetch(self._url, cancelled=stop.is_set)
        except DownloadError as exc:
            if not stop.is_set():
                self._controller.analysisFailedInternal.emit(self._token, exc.to_dict())
            return
        except Exception as exc:
            if not stop.is_set():
                self._controller.analysisFailedInternal.emit(self._token, classify(exc, self._url).to_dict())
            return
        if not stop.is_set():
            self._controller.analysisReadyInternal.emit(self._token, info)


class LinkController(QObject):
    """Разбор ссылок и подготовка параметров загрузки."""

    # Внешние сигналы для QML
    analyzingChanged = Signal()
    mediaChanged = Signal()
    # заголовок, сообщение, детали, код, подсказка из единого каталога ошибок
    analysisFailed = Signal(str, str, str, str, str, bool)
    playlistDetected = Signal(int, str)
    notice = Signal(str, str)                     # текст, вид
    foundUrlsChanged = Signal()
    optionsChanged = Signal()
    linkTextChanged = Signal()

    # Внутренние сигналы (из фонового потока в поток интерфейса)
    analysisReadyInternal = Signal(int, object)
    analysisFailedInternal = Signal(int, dict)

    def __init__(
        self,
        metadata: MetadataService,
        settings: AppSettings,
        boot: BootstrapResult,
        parent: QObject | None = None,
    ) -> None:
        super().__init__(parent)
        self.metadata = metadata
        self._settings = settings
        self._boot = boot

        self._jobs = LatestJob(self)
        self._closing = False

        self._link_text = ""
        self._analyzing = False
        self._token = 0
        self._info: MediaInfo | None = None
        self._found: list[ParsedUrl] = []

        self._format_model = FormatListModel(self)
        self._playlist_model = PlaylistListModel(self)
        self._subtitle_model = SubtitleListModel(self)

        # Текущий выбор пользователя.
        self._mode = DownloadMode.VIDEO_AUDIO
        self._quality_key = "original"
        self._container = settings.video.container
        self._audio_format = settings.audio.format
        self._audio_bitrate = settings.audio.bitrate
        self._audio_language = ""
        self._allow_transcode = settings.video.allow_transcode

        self.analysisReadyInternal.connect(self._on_analysis_ready)
        self.analysisFailedInternal.connect(self._on_analysis_failed)

    # ------------------------------------------------------------ модели

    @Property(QObject, constant=True)
    def formatModel(self) -> FormatListModel:
        return self._format_model

    @Property(QObject, constant=True)
    def playlistModel(self) -> PlaylistListModel:
        return self._playlist_model

    @Property(QObject, constant=True)
    def subtitleModel(self) -> SubtitleListModel:
        return self._subtitle_model

    # ------------------------------------------------------------ поле ссылки

    def _get_link_text(self) -> str:
        return self._link_text

    def _set_link_text(self, value: str) -> None:
        if value == self._link_text:
            return
        self._link_text = value
        self._invalidate_analysis()
        self.linkTextChanged.emit()
        self._refresh_found_urls()

    linkText = Property(str, _get_link_text, _set_link_text, notify=linkTextChanged)

    def _refresh_found_urls(self) -> None:
        self._found = parse_many(self._link_text)
        self.foundUrlsChanged.emit()

    @Property("QVariantList", notify=foundUrlsChanged)
    def foundUrls(self) -> list[dict[str, Any]]:
        return [
            {"url": item.url, "platform": item.platform, "domain": item.domain}
            for item in self._found
        ]

    @Property(int, notify=foundUrlsChanged)
    def foundCount(self) -> int:
        return len(self._found)

    @Property(str, notify=foundUrlsChanged)
    def foundSummary(self) -> str:
        count = len(self._found)
        if count <= 1:
            return ""
        word = plural(count, "ссылка", "ссылки", "ссылок")
        return f"Найдено {count} {word}"

    @Slot(int, result=str)
    def itemsWord(self, count: int) -> str:
        """«элемент», «элемента», «элементов» — для окна плейлиста."""
        return plural(count, "элемент", "элемента", "элементов")

    @Slot()
    def pasteFromClipboard(self) -> None:
        text = clipboard.current_text()
        if not text.strip():
            self.notice.emit("В буфере обмена нет текста", "warning")
            return

        self._set_link_text(text.strip())
        if len(self._found) == 1:
            self.analyzeUrl(self._found[0].url)
        elif len(self._found) > 1:
            self.notice.emit(self.foundSummary + ". Выберите нужную или добавьте все.", "info")
        else:
            self.notice.emit("В тексте не найдено ссылок", "warning")

    @Slot()
    def clearLink(self) -> None:
        self._set_link_text("")

    def _invalidate_analysis(self) -> None:
        self._token += 1
        self._jobs.cancel()
        if self._analyzing:
            self._analyzing = False
            self.analyzingChanged.emit()
        self._info = None
        self._audio_language = ""
        # Через _populate_formats, а не clear(): очистка списка тоже обязана
        # дойти до интерфейса, иначе «Примерный размер» и предупреждения
        # останутся от стёртой ссылки.
        self._populate_formats()
        self._playlist_model.clear()
        self._subtitle_model.clear()
        self.mediaChanged.emit()

    @Slot(str)
    def setDroppedText(self, text: str) -> None:
        """Перетаскивание текста в окно."""
        self._set_link_text(text.strip())
        if len(self._found) == 1:
            self.analyzeUrl(self._found[0].url)

    @Slot(str, result=bool)
    def importUrlsFromFile(self, path: str) -> bool:
        """Импорт списка ссылок из TXT-файла."""
        file_path = paths.local_path(path)
        if not file_path.is_file():
            self.notice.emit("Файл не найден", "error")
            return False
        if file_path.stat().st_size > 4 * 1024 * 1024:
            self.notice.emit("Файл слишком большой", "error")
            return False

        try:
            content = file_path.read_text(encoding="utf-8", errors="replace")
        except OSError as exc:
            self.notice.emit(f"Не удалось прочитать файл: {exc}", "error")
            return False

        self._set_link_text(content)
        if not self._found:
            self.notice.emit("В файле не найдено ссылок", "warning")
            return False

        self.notice.emit(f"Импортировано ссылок: {len(self._found)}", "success")
        return True

    # ------------------------------------------------------------ анализ

    def _get_analyzing(self) -> bool:
        return self._analyzing

    analyzing = Property(bool, _get_analyzing, notify=analyzingChanged)

    @Slot()
    @Slot(str)
    def analyze(self, url: str = "") -> None:
        target = url or (self._found[0].url if self._found else self._link_text.strip())
        self.analyzeUrl(target)

    @Slot(str)
    def analyzeUrl(self, url: str) -> None:
        if self._closing:
            return
        url = (url or "").strip()
        if not url:
            self._invalidate_analysis()
            self.notice.emit("Введите ссылку на видео или аудио", "warning")
            return

        if not self._found or self._found[0].url != url:
            self._set_link_text(url)

        self._invalidate_analysis()
        self._analyzing = True
        self.analyzingChanged.emit()
        log.info("Запуск анализа: %s", detect_platform(url))

        self._jobs.submit(_AnalysisTask(self, url, self._token).run)

    def seal_shutdown(self) -> None:
        self._closing = True

    def shutdown(self) -> None:
        self.seal_shutdown()
        self._invalidate_analysis()
        self._jobs.shutdown()

    @Slot(int, object)
    def _on_analysis_ready(self, token: int, info: object) -> None:
        if token != self._token or not isinstance(info, MediaInfo):
            return  # результат устаревшего запроса

        self._analyzing = False
        self._info = info
        languages = audio_languages(info)
        self._audio_language = next((tag for tag in languages if tag == "ru"), "")
        if not self._audio_language:
            self._audio_language = next((tag for tag in languages if tag.startswith("ru-")), "")
        self.analyzingChanged.emit()

        if token != self._token or self._info is not info:
            return
        self._populate_formats()
        self._populate_subtitles()
        self.mediaChanged.emit()

        if info.is_playlist and info.playlist_count > 1:
            self._populate_playlist()
            self.playlistDetected.emit(info.playlist_count, info.playlist_title or info.title)

        if info.is_live and not info.was_live:
            self.notice.emit("Это прямой эфир. Запись может быть неполной.", "warning")

    @Slot(int, dict)
    def _on_analysis_failed(self, token: int, error: dict[str, Any]) -> None:
        if token != self._token:
            return
        self._analyzing = False
        self.analyzingChanged.emit()

        self.analysisFailed.emit(
            str(error.get("title") or "Ошибка"),
            str(error.get("message") or ""),
            str(error.get("details") or ""),
            str(error.get("code") or "unknown"),
            str(error.get("hint") or ""),
            bool(error.get("needsCookies")),
        )

    # ------------------------------------------------------------ сведения о медиа

    @Property(bool, notify=mediaChanged)
    def hasMedia(self) -> bool:
        return self._info is not None

    @Property("QVariantMap", notify=mediaChanged)
    def media(self) -> dict[str, Any]:
        info = self._info
        if info is None:
            return {}

        width, height = info.source_resolution
        return {
            "title": info.title,
            "author": info.author,
            "platform": info.platform,
            "webpageUrl": info.webpage_url,
            "thumbnail": info.thumbnail_url,
            "duration": info.duration or 0,
            "durationText": info.duration_text if info.duration else "",
            "uploadDate": format_date(info.upload_date),
            "description": info.short_description,
            "width": width or 0,
            "height": height or 0,
            "resolutionText": info.resolution_text,
            "orientation": info.orientation,
            "orientationText": info.orientation_text,
            "fps": info.fps or 0,
            "isLive": info.is_live,
            "isPlaylist": info.is_playlist,
            "playlistCount": info.playlist_count,
            "playlistTitle": info.playlist_title,
            "hasAudio": info.has_audio_stream,
            "hasVideo": bool(info.video_formats),
            "formatCount": len(info.formats),
            "subtitleCount": len(info.subtitles),
            "aspect": (width / height) if width and height else 16 / 9,
        }

    # ------------------------------------------------------------ форматы

    def _populate_formats(self) -> None:
        """Пересобрать список качеств и сообщить интерфейсу о новом наборе.

        Сигнал испускается всегда, а не только при потере выбранного ключа. На
        нём держатся «Примерный размер», предупреждения, подпись качества и
        синхронизация выпадающего списка: он берёт номер строки по ключу
        контроллера. Без сигнала после успешного анализа список показывал одно
        качество, а скачивалось другое — размер же оставался от прошлой ссылки
        и не менялся никогда, потому что ключ по умолчанию есть в любом
        наборе и ветка «ключ потерян» не срабатывала.
        """
        info = self._info
        previous = self._current_option()
        options: list[QualityOption] = []
        if info is not None:
            selector = FormatSelector(
                info, audio_language=self._audio_language if self._mode != DownloadMode.VIDEO_ONLY else "",
            )
            if self._mode == DownloadMode.AUDIO_ONLY:
                options = selector.audio_options()
            else:
                options = selector.video_options(allow_transcode=self._allow_transcode)

        self._format_model.reset([option.to_dict() for option in options])

        # Сохранить выбор пользователя, если он ещё доступен.
        if self._format_model.index_of("key", self._quality_key) < 0:
            equivalent = next((option for option in options
                               if previous and previous.get("width") and previous.get("height")
                               and option.width == previous["width"]
                               and option.height == previous["height"]), None)
            self._quality_key = equivalent.key if equivalent else (options[0].key if options else "original")

        self.optionsChanged.emit()

    @Property("QVariantList", notify=optionsChanged)
    def audioLanguageChoices(self) -> list[dict[str, str]]:
        return self._audio_language_choices()

    def _audio_language_choices(self) -> list[dict[str, str]]:
        choices: list[dict[str, str]] = [{"value": "", "label": "Как у источника"}]
        if self._info is not None:
            for tag in audio_languages(self._info):
                name = QLocale(tag).nativeLanguageName()
                label = name[:1].upper() + name[1:] if name else tag
                if "-" in tag and name:
                    label += f" ({tag})"
                choices.append({"value": tag, "label": label})
        return choices

    @Property(str, notify=optionsChanged)
    def audioLanguage(self) -> str:
        return self._audio_language

    @Property(int, notify=optionsChanged)
    def audioLanguageRow(self) -> int:
        return next((index for index, item in enumerate(self._audio_language_choices())
                     if item["value"] == self._audio_language), 0)

    @Slot(str)
    def setAudioLanguage(self, value: str) -> None:
        value = language_tag(value)
        if self._closing or value == self._audio_language:
            return
        if not any(item["value"] == value for item in self._audio_language_choices()):
            return
        self._audio_language = value
        self._populate_formats()

    def _populate_subtitles(self) -> None:
        info = self._info
        if info is None:
            self._subtitle_model.clear()
            return

        preferred = set(self._settings.subtitles.languages)
        self._subtitle_model.reset(
            [
                {
                    "language": track.language,
                    "name": track.name,
                    "displayName": track.display_name,
                    "isAutomatic": track.is_automatic,
                    "selected": (
                        track.language in preferred
                        and (
                            not track.is_automatic
                            or self._settings.subtitles.include_automatic
                        )
                    ),
                }
                for track in info.subtitles
            ]
        )

    def _populate_playlist(self) -> None:
        info = self._info
        if info is None:
            return
        self._playlist_model.reset(
            [
                {
                    "index": entry.index,
                    "id": entry.id,
                    "title": entry.title,
                    "url": entry.url,
                    "durationText": entry.duration_text,
                    "selected": entry.selected,
                    "status": entry.status,
                    "quality": "",
                    "sizeText": "—",
                }
                for entry in info.playlist_entries
            ]
        )

    # ------------------------------------------------------------ выбор пользователя

    @Property(str, notify=optionsChanged)
    def mode(self) -> str:
        return self._mode.value

    @Slot(str)
    def setMode(self, value: str) -> None:
        try:
            mode = DownloadMode(value)
        except ValueError:
            return
        if mode == self._mode:
            return
        self._mode = mode
        self._quality_key = "original"
        self._populate_formats()   # он же испустит optionsChanged

    @Property(str, notify=optionsChanged)
    def qualityKey(self) -> str:
        return self._quality_key

    @Slot(str)
    def setQualityKey(self, value: str) -> None:
        if value and value != self._quality_key:
            self._quality_key = value
            self.optionsChanged.emit()

    @Property(str, notify=optionsChanged)
    def container(self) -> str:
        return self._container

    @Slot(str)
    def setContainer(self, value: str) -> None:
        if value and value != self._container:
            self._container = value
            self.optionsChanged.emit()

    @Property(str, notify=optionsChanged)
    def audioFormat(self) -> str:
        return self._audio_format

    @Slot(str)
    def setAudioFormat(self, value: str) -> None:
        if value and value != self._audio_format:
            self._audio_format = value
            self.optionsChanged.emit()

    @Property(str, notify=optionsChanged)
    def audioBitrate(self) -> str:
        return self._audio_bitrate

    @Slot(str)
    def setAudioBitrate(self, value: str) -> None:
        if value and value != self._audio_bitrate:
            self._audio_bitrate = value
            self.optionsChanged.emit()

    @Property(bool, notify=optionsChanged)
    def allowTranscode(self) -> bool:
        return self._allow_transcode

    @Slot(bool)
    def setAllowTranscode(self, value: bool) -> None:
        if value == self._allow_transcode:
            return
        self._allow_transcode = value
        self._populate_formats()   # он же испустит optionsChanged

    # ------------------------------------------------------------ предупреждения

    def _current_option(self) -> Any:
        """Строка выбранного качества — одно место на все свойства, что её читают."""
        row = self._format_model.index_of("key", self._quality_key)
        return self._format_model.get(row) if row >= 0 else None

    @Property("QVariantList", notify=optionsChanged)
    def warnings(self) -> list[str]:
        """Предупреждения о выбранном сочетании параметров."""
        info = self._info
        if info is None:
            return []

        messages: list[str] = []
        option = self._current_option()

        if self._mode != DownloadMode.AUDIO_ONLY and option:
            # Слова — те же, что получит задача: их пишет выбор формата, а не
            # страница. Иначе до загрузки и после неё человек читал бы разное,
            # а «трансляция не завершена» доезжала только после старта.
            selection = FormatSelector(
                info, audio_language=self._audio_language if self._mode != DownloadMode.VIDEO_ONLY else "",
            ).select(
                self._mode,
                quality_key=self._quality_key,
                container=self._container,
                allow_transcode=self._allow_transcode,
            )
            messages.extend(selection.warnings)

        if self._mode == DownloadMode.AUDIO_ONLY:
            selected = FormatSelector(info, audio_language=self._audio_language).select(
                DownloadMode.AUDIO_ONLY, quality_key=self._quality_key,
            )
            best = selected.audio or selected.video
            if best:
                upscale = pointless_upscale(best.audio_bitrate, self._audio_bitrate, self._audio_format)
                if upscale:
                    messages.append(upscale)

        if not self._boot.ffmpeg_available:
            if self._mode == DownloadMode.AUDIO_ONLY and self._audio_format != "original":
                messages.append("FFmpeg не найден — преобразование звука недоступно.")
            elif option and option.get("requiresMerge"):
                messages.append("FFmpeg не найден — объединить видео и звук не получится.")

        return messages

    @Property(str, notify=optionsChanged)
    def estimatedSizeText(self) -> str:
        option = self._current_option()
        if not option:
            return "—"
        return str(option.get("sizeText") or "—")

    @Property(str, notify=optionsChanged)
    def qualityDetail(self) -> str:
        option = self._current_option()
        return str(option.get("detail") or "") if option else ""

    @Property(int, notify=optionsChanged)
    def qualityRow(self) -> int:
        return int(self._format_model.index_of("key", self._quality_key))

    @Property(str, notify=optionsChanged)
    def qualityLabel(self) -> str:
        option = self._current_option()
        return str(option.get("label") or "") if option else ""

    # ------------------------------------------------------------ параметры для очереди

    @Slot(result="QVariantMap")
    def buildOverrides(self) -> dict[str, Any]:
        """Собрать параметры выбранной загрузки для менеджера очереди."""
        option = self._current_option()

        overrides: dict[str, Any] = {
            "mode": self._mode.value,
            "container": self._container,
            "audio_format": self._audio_format,
            "audio_bitrate": self._audio_bitrate,
            "audio_language": self._audio_language if self._mode != DownloadMode.VIDEO_ONLY else "",
            "allow_transcode": self._allow_transcode,
            "original_quality": bool(option and option.get("isOriginal")),
            "quality_label": str(option.get("label")) if option else "",
            "quality_key": self._quality_key,
        }

        if option:
            overrides["video_format_id"] = str(option.get("videoFormatId") or "")
            overrides["audio_format_id"] = str(option.get("audioFormatId") or "")
            if option.get("requiresTranscode"):
                overrides["target_width"] = int(option.get("width") or 0) or None
                overrides["target_height"] = int(option.get("height") or 0) or None
                overrides["allow_transcode"] = True

        manual_languages = self._subtitle_model.selectedManualLanguages()
        automatic_languages = self._subtitle_model.selectedAutomaticLanguages()
        languages = list(dict.fromkeys([*manual_languages, *automatic_languages]))
        overrides["subtitles_enabled"] = bool(languages)
        overrides["subtitle_languages"] = languages
        overrides["subtitle_manual_languages"] = manual_languages
        overrides["subtitle_automatic_languages"] = automatic_languages
        overrides["subtitle_write_manual"] = bool(manual_languages)
        # Настройка определяет только начальные галочки. После показа списка
        # окончательный выбор принадлежит человеку: снятая автоматическая
        # строка не должна включаться обратно скрытым OR с настройкой.
        overrides["subtitle_write_automatic"] = bool(automatic_languages)

        return overrides

    @Property("QVariant", notify=mediaChanged)
    def mediaInfoObject(self) -> MediaInfo | None:
        """Готовые метаданные — очередь не запрашивает их повторно."""
        return self._info

    def take_media_info(self) -> MediaInfo | None:
        return self._info

    @Slot(result="QVariantList")
    def allUrls(self) -> list[str]:
        return [item.url for item in self._found]

    @Slot(result="QVariantList")
    def selectedPlaylistUrls(self) -> list[str]:
        """Ссылки выбранных элементов плейлиста."""
        info = self._info
        if info is None:
            return []
        chosen = set(self._playlist_model.selectedIndices())
        result: list[str] = []
        for entry in info.playlist_entries:
            if entry.index in chosen and entry.url:
                result.append(entry.url)
        return result

    @Property(str, constant=True)
    def defaultDirectory(self) -> str:
        return str(self._settings.general.resolved_download_dir())

    @Slot(float, result=str)
    def formatSize(self, value: float) -> str:
        return format_size(value)
