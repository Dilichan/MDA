"""Контроллер истории загрузок для QML."""

from __future__ import annotations

import logging
from dataclasses import dataclass, replace
from pathlib import Path
from threading import Event
from typing import TYPE_CHECKING, Any

from PySide6.QtCore import Property, QCoreApplication, QObject, Signal, Slot

from mediadl.config.settings import AppSettings
from mediadl.core.models import NO_TITLE, DownloadMode, TaskStatus
from mediadl.database.history_repository import RECORD_NOT_FOUND, HistoryFilter, HistoryRepository
from mediadl.services import clipboard
from mediadl.ui.controllers.background import LatestJob
from mediadl.ui.models.list_models import HistoryListModel
from mediadl.utils.formatting import format_duration, format_size

if TYPE_CHECKING:
    from mediadl.queue.manager import QueueManager

log = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class _Snapshot:
    rows: tuple[dict[str, Any], ...]
    count: int
    size: int
    platforms: tuple[str, ...]


class HistoryController(QObject):
    """Список, фильтрация и действия над записями истории."""

    filtersChanged = Signal()
    statsChanged = Signal()
    notice = Signal(str, str)
    platformsChanged = Signal()
    actionBusyChanged = Signal()
    _readReady = Signal(object, object, str)
    _actionReady = Signal(object, str, object, str)

    def __init__(self, settings: AppSettings, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._settings = settings
        self._repository = HistoryRepository()
        self._total_count = 0
        self._total_size = 0
        self._platforms: tuple[str, ...] = ()
        self._model = HistoryListModel(self)
        self._reads = LatestJob(self)
        self._actions = LatestJob(self)
        self._read_token = object()
        self._action: object | None = None
        self._closing = False
        self._shutdown_started = False
        self._readReady.connect(self._on_read)
        self._actionReady.connect(self._on_action)
        app = QCoreApplication.instance()
        if app is not None:
            app.aboutToQuit.connect(self.shutdown)

        self._search = ""
        self._platform = ""
        self._media_type = ""
        self._status = ""
        self._date_from = ""
        self._date_to = ""
        self._only_existing = False

        self.refresh()

    # ------------------------------------------------------------ отборы

    @Property("QVariantList", constant=True)
    def mediaTypeFilters(self) -> list[dict[str, str]]:
        """Виды записей для отбора. Подписи берутся у модели.

        Разметка держала свой список — и он разошёлся: у той же записи в
        отборе было «Отдельные дорожки», а в самой строке истории «Видео
        и аудио отдельными файлами».
        """
        return [{"value": "", "label": "Любой тип"}] + [
            {"value": mode.value, "label": mode.label} for mode in DownloadMode
        ]

    @Property("QVariantList", constant=True)
    def statusFilters(self) -> list[dict[str, str]]:
        """Состояния для отбора: в истории лежит только законченное."""
        return [{"value": "", "label": "Любой статус"}] + [
            {"value": status.value, "label": status.label}
            for status in (TaskStatus.COMPLETED, TaskStatus.FAILED)
        ]

    # ------------------------------------------------------------ модель

    @Property(QObject, constant=True)
    def model(self) -> HistoryListModel:
        return self._model

    # ------------------------------------------------------------ обновление

    def follow(self, queue: QueueManager) -> None:
        """Читать историю после подтверждения её записи, включая ошибки."""
        queue.historyPersisted.connect(self.refresh)

    @Slot()
    def refresh(self) -> None:
        if self._closing:
            return
        token = self._read_token = object()
        self._reads.cancel()
        # A refresh during a deletion uses the newest filters after its ACK.
        # A pre-deletion snapshot must never put a deleted row back on screen.
        if self._action is not None:
            return
        criteria = HistoryFilter(
            search=self._search,
            platform=self._platform,
            media_type=self._media_type,
            status=self._status,
            date_from=self._date_from,
            date_to=self._date_to,
            only_existing=self._only_existing,
            limit=1000,
        )

        repository = self._repository

        def read(stop: Event) -> None:
            try:
                records, count, size, platforms = repository.snapshot(
                    replace(criteria, only_existing=False)
                )
                rows = []
                for record in records:
                    if stop.is_set():
                        return
                    view = self._to_view(record)
                    if not criteria.only_existing or view["fileExists"]:
                        rows.append(view)
                snapshot = _Snapshot(tuple(rows), count, size, tuple(platforms))
            except Exception:
                log.exception("Не удалось прочитать историю")
                if not stop.is_set():
                    self._readReady.emit(token, None, "Не удалось прочитать историю")
            else:
                if not stop.is_set():
                    self._readReady.emit(token, snapshot, "")

        self._reads.submit(read)

    @Slot(object, object, str)
    def _on_read(self, token: object, snapshot: object, error: str) -> None:
        if self._closing or token is not self._read_token or self._action is not None:
            return
        if error:
            self.notice.emit(error, "error")
            return
        if not isinstance(snapshot, _Snapshot):
            return
        self._total_count, self._total_size = snapshot.count, snapshot.size
        self._platforms = snapshot.platforms
        self._model.reset(list(snapshot.rows))
        if self._closing or token is not self._read_token:
            return
        self.statsChanged.emit()
        if not self._closing and token is self._read_token:
            self.platformsChanged.emit()

    @staticmethod
    def _to_view(record: Any) -> dict[str, Any]:
        mode: DownloadMode | None
        try:
            mode = DownloadMode(record.media_type)
        except ValueError:
            mode = None
        mode_label = mode.label if mode is not None else (record.media_type or "—")

        try:
            status_label = TaskStatus(record.status).label
        except ValueError:
            status_label = record.status

        file_path = Path(record.file_path) if record.file_path else None
        return {
            "id": record.id,
            "title": record.title or NO_TITLE,
            "author": record.author,
            "platform": record.platform,
            "mediaType": mode_label,
            # Разметка не решает по подписи: иконка — по режиму, а не по «удио».
            "isAudio": mode is DownloadMode.AUDIO_ONLY,
            "isCompleted": record.status == TaskStatus.COMPLETED.value,
            "isFailed": record.status == TaskStatus.FAILED.value,
            "quality": record.selected_format,
            "resolution": record.resolution,
            "filePath": record.file_path,
            "fileName": file_path.name if file_path else "",
            # Неизвестное — пустая строка, а не прочерк: разметка проверяет
            # «есть ли», а не сравнивает с символом из utils/formatting.
            "sizeText": format_size(record.file_size) if record.file_size else "",
            "durationText": format_duration(record.duration) if record.duration else "",
            "status": record.status,
            "statusLabel": status_label,
            "createdAt": record.created_at,
            "thumbnail": record.thumbnail_path,
            "sourceUrl": record.source_url,
            "fileExists": record.file_exists,
            "error": record.error,
        }

    # ------------------------------------------------------------ фильтры

    def _get_search(self) -> str:
        return self._search

    def _set_search(self, value: str) -> None:
        if not self._closing and value != self._search:
            self._search = value
            self.refresh()
            self.filtersChanged.emit()

    search = Property(str, _get_search, _set_search, notify=filtersChanged)

    def _get_platform(self) -> str:
        return self._platform

    def _set_platform(self, value: str) -> None:
        if not self._closing and value != self._platform:
            self._platform = value
            self.refresh()
            self.filtersChanged.emit()

    platformFilter = Property(str, _get_platform, _set_platform, notify=filtersChanged)

    def _get_media_type(self) -> str:
        return self._media_type

    def _set_media_type(self, value: str) -> None:
        if not self._closing and value != self._media_type:
            self._media_type = value
            self.refresh()
            self.filtersChanged.emit()

    mediaTypeFilter = Property(str, _get_media_type, _set_media_type, notify=filtersChanged)

    def _get_status(self) -> str:
        return self._status

    def _set_status(self, value: str) -> None:
        if not self._closing and value != self._status:
            self._status = value
            self.refresh()
            self.filtersChanged.emit()

    statusFilter = Property(str, _get_status, _set_status, notify=filtersChanged)

    @Slot(str, str)
    def setDateRange(self, date_from: str, date_to: str) -> None:
        if self._closing:
            return
        self._date_from = date_from
        self._date_to = date_to
        self.refresh()
        self.filtersChanged.emit()

    def _get_only_existing(self) -> bool:
        return self._only_existing

    def _set_only_existing(self, value: bool) -> None:
        if not self._closing and value != self._only_existing:
            self._only_existing = value
            self.refresh()
            self.filtersChanged.emit()

    onlyExisting = Property(bool, _get_only_existing, _set_only_existing, notify=filtersChanged)

    @Slot()
    def resetFilters(self) -> None:
        if self._closing:
            return
        self._search = ""
        self._platform = ""
        self._media_type = ""
        self._status = ""
        self._date_from = ""
        self._date_to = ""
        self._only_existing = False
        self.refresh()
        self.filtersChanged.emit()

    @Property("QStringList", notify=platformsChanged)
    def platforms(self) -> list[str]:
        return list(self._platforms)

    # ------------------------------------------------------------ действия

    @Slot(int)
    def deleteRecord(self, record_id: int) -> None:
        """Request deletion; the success notice follows its database ACK."""
        self._start_action("delete", record_id)

    @Slot(int)
    def deleteRecordWithFile(self, record_id: int) -> None:
        """Удалить запись вместе с файлом — только после подтверждения пользователя."""
        self._start_action("delete_file", record_id)

    @Slot()
    def clearHistory(self) -> None:
        self._start_action("clear", 0)

    @Property(bool, notify=actionBusyChanged)
    def actionBusy(self) -> bool:
        return self._action is not None

    def _start_action(self, action: str, record_id: int) -> None:
        # Writes cannot use latest-wins semantics: never replace an accepted
        # destructive command. One command at a time, with no pending queue.
        if self._closing or self._action is not None:
            return
        token = self._action = object()
        self._read_token = object()
        self._reads.cancel()
        repository = self._repository

        def mutate(stop: Event) -> None:
            if stop.is_set():
                return
            try:
                error = ""
                if action == "clear":
                    result: object = repository.clear()
                elif action == "delete_file":
                    result, error = repository.delete_with_file(record_id)
                else:
                    result = repository.delete(record_id)
            except Exception:
                log.exception("Не удалось изменить историю (%s)", action)
                result, error = False, "Не удалось изменить историю"
            # Once the transaction begins, let it commit/roll back. Closing
            # drops the UI reply; it does not pretend to undo a committed write.
            self._actionReady.emit(token, action, result, error)

        self._actions.submit(mutate)
        self.actionBusyChanged.emit()

    @Slot(object, str, object, str)
    def _on_action(self, token: object, action: str, result: object, error: str) -> None:
        if self._closing or token is not self._action:
            return
        self._action = None
        self.refresh()
        self.actionBusyChanged.emit()
        if self._closing:
            return
        if action == "clear" and not error:
            self.notice.emit(
                f"История очищена: удалено записей — {result}. Файлы сохранены.", "info"
            )
        elif not result:
            self.notice.emit(error or RECORD_NOT_FOUND, "error")
        elif error:
            self.notice.emit(error, "warning")
        else:
            self.notice.emit(
                "Запись и файл удалены" if action == "delete_file" else
                "Запись удалена из истории. Файл сохранён на диске.", "info"
            )

    @Slot(int, result=str)
    def sourceUrl(self, record_id: int) -> str:
        return str(self.record(record_id).get("sourceUrl", ""))

    @Slot(int)
    def copyUrl(self, record_id: int) -> None:
        url = self.sourceUrl(record_id)
        if not url:
            return
        if clipboard.set_text(url):
            self.notice.emit(clipboard.COPIED, "success")

    @Slot(int, result="QVariantMap")
    def record(self, record_id: int) -> dict[str, Any]:
        row = self._model.index_of("id", record_id)
        found = self._model.get(row) if row >= 0 else None
        return dict(found) if found is not None else {}

    def seal_shutdown(self) -> None:
        self._closing = True

    @Slot()
    def shutdown(self) -> None:
        if self._shutdown_started:
            return
        self._shutdown_started = True
        self.seal_shutdown()
        self._read_token = object()
        self._action = None
        self._reads.shutdown()
        self._actions.shutdown()

    # ------------------------------------------------------------ статистика

    @Property(int, notify=statsChanged)
    def totalCount(self) -> int:
        return self._total_count

    @Property(str, notify=statsChanged)
    def totalSizeText(self) -> str:
        return format_size(self._total_size) if self._total_size else "—"

    @Property(int, notify=statsChanged)
    def visibleCount(self) -> int:
        return len(self._model)
