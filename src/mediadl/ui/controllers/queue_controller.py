"""Контроллер очереди загрузок для QML."""

from __future__ import annotations

import logging
from typing import Any

from PySide6.QtCore import Property, QObject, QTimer, Signal, Slot

from mediadl.config.settings import AppSettings
from mediadl.core.models import MediaInfo
from mediadl.queue.manager import QueueManager
from mediadl.queue.task import task_to_view
from mediadl.services import clipboard
from mediadl.services.power import PACE_ACTIVE, PACE_BACKGROUND, PACE_OFFSCREEN
from mediadl.ui.models.list_models import QueueListModel
from mediadl.utils.filename import ConflictPolicy
from mediadl.utils.formatting import format_speed

log = logging.getLogger(__name__)

# Интерфейс обновляется пачками, а не на каждое событие воркера. Как
# часто — зависит от того, смотрит ли кто-нибудь: в фоне и в трее список
# обновлять четыре раза в секунду незачем, а перерисовка окна стоит
# заметно дороже самого обновления.
_REFRESH_BY_PACE = {
    PACE_ACTIVE: 250,
    PACE_BACKGROUND: 500,
    PACE_OFFSCREEN: 2000,
}
_REFRESH_INTERVAL_MS = _REFRESH_BY_PACE[PACE_ACTIVE]

# Сколько задач показывает сводка на главном экране.
_HOME_PREVIEW = 3

# Что интерфейс вправе ответить на вопрос о совпавшем имени файла.
_CONFLICT_ACTIONS = frozenset(ConflictPolicy.ANSWERS)


class QueueController(QObject):
    """Мост между менеджером очереди и списком задач в интерфейсе."""

    activeCountChanged = Signal()
    pausedChanged = Signal()
    statsChanged = Signal()
    duplicateDetected = Signal(str, str, str)     # task_id, заголовок, объяснение
    taskFailedNotice = Signal(str, str)           # заголовок, сообщение
    taskCompletedNotice = Signal(str, str)        # заголовок, путь
    queueNotice = Signal(str, str)                # сообщение, вид
    conflictDetected = Signal(str, str)           # task_id, имя файла
    conflictDismissed = Signal(str)               # task_id: вопрос снят без ответа

    def __init__(
        self, manager: QueueManager, settings: AppSettings, parent: QObject | None = None
    ) -> None:
        super().__init__(parent)
        self._manager = manager
        self._settings = settings
        self._model = QueueListModel(self)
        self._preview = QueueListModel(self)
        self._dirty: set[str] = set()
        self._full_refresh = False
        # Вопросы о занятых именах: окно одно, поэтому задаём по очереди.
        self._conflicts: list[tuple[str, str]] = []
        self._conflict_active = ""
        # Предупреждение от синхронного add() должно остаться последним toast:
        # сообщение об успехе сразу после него скрывало отказ записи SQLite.
        self._warning_generation = 0
        # Модели нужны только на «Главной» и «Загрузках». Пока открыта
        # другая страница, состояние задач продолжает жить в QueueManager,
        # а QML-снимок догоняет его одним обновлением при возвращении.
        self._presented = True

        manager.taskAdded.connect(self._on_task_added)
        manager.taskUpdated.connect(self._on_task_updated)
        manager.taskRemoved.connect(self._on_task_removed)
        manager.taskFinished.connect(self._on_task_finished)
        manager.taskFailed.connect(self._on_task_failed)
        manager.queueChanged.connect(self._on_queue_changed)
        manager.duplicateFound.connect(self.duplicateDetected)
        manager.warningRaised.connect(self._on_warning)
        manager.conflictRaised.connect(self._on_conflict)
        manager.conflictSettled.connect(self._on_conflict_settled)
        manager.pausedChanged.connect(self.pausedChanged)
        manager.restoreFinished.connect(self._on_restored)

        # Таймер сглаживает поток обновлений прогресса. Запускается, когда
        # появляется что обновлять, и останавливается, когда обновлять
        # нечего: иначе процесс просыпается четыре раза в секунду всю свою
        # жизнь, даже с пустой очередью.
        self._timer = QTimer(self)
        self._timer.setInterval(_REFRESH_INTERVAL_MS)
        self._timer.timeout.connect(self._flush)

    # ------------------------------------------------------------ модель

    @Property(QObject, constant=True)
    def model(self) -> QueueListModel:
        return self._model

    # ------------------------------------------------------------ обновления

    def _sync_preview(self) -> None:
        """Свести сводку главного экрана с очередью.

        Обновлением строк, а не заменой списка целиком. Замена списка
        заставляет Repeater пересоздать все карточки заново — на четырёх
        обновлениях в секунду это стоило до 7% ядра, причём и тогда, когда
        «Главная» закрыта: привязки считаются независимо от видимости.
        """
        top = self._model.items[:_HOME_PREVIEW]
        for row, item in enumerate(top):
            if row < len(self._preview):
                self._preview.update_at(row, item)
            else:
                self._preview.append(item)
        while len(self._preview) > len(top):
            self._preview.remove_at(len(self._preview) - 1)

    @Slot(str)
    def _on_task_added(self, task_id: str) -> None:
        task = self._manager.task(task_id)
        if task is None:
            return
        if not self._presented:
            self.activeCountChanged.emit()
            return
        self._model.append(task_to_view(task))
        self._sync_preview()
        self.activeCountChanged.emit()
        self.statsChanged.emit()

    @Slot(str)
    def _on_task_updated(self, task_id: str) -> None:
        self._dirty.add(task_id)
        if self._presented and not self._timer.isActive():
            self._timer.start()

    @Slot(bool)
    def setPresented(self, presented: bool) -> None:
        """Показываются ли сейчас модели очереди хотя бы на одной странице."""
        value = bool(presented)
        if value == self._presented:
            return
        self._presented = value
        if not value:
            self._timer.stop()
            return

        # Пока страница была закрыта, добавления/удаления и смена состояния
        # могли обойти модель. Один снимок дешевле и надёжнее воспроизведения
        # накопленной цепочки событий.
        self._refresh_all()

    def _refresh_all(self) -> None:
        self._model.reset([task_to_view(task) for task in self._manager.tasks])
        self._dirty.clear()
        self._sync_preview()
        self.activeCountChanged.emit()
        self.statsChanged.emit()

    @Slot(str)
    def setPace(self, pace: str) -> None:
        """Как часто обновлять список. Режим задаёт ``PowerSaver``."""
        self._timer.setInterval(_REFRESH_BY_PACE.get(pace, _REFRESH_INTERVAL_MS))

    @Slot(str)
    def _on_task_removed(self, task_id: str) -> None:
        if not self._presented:
            self._dirty.discard(task_id)
            self.activeCountChanged.emit()
            return
        row = self._model.index_of("id", task_id)
        if row >= 0:
            self._model.remove_at(row)
        self._dirty.discard(task_id)
        self._sync_preview()
        self.activeCountChanged.emit()
        self.statsChanged.emit()

    @Slot()
    def _on_queue_changed(self) -> None:
        self.activeCountChanged.emit()
        if self._presented:
            self.statsChanged.emit()

    def _flush(self) -> None:
        """Применить накопленные обновления одной пачкой."""
        if not self._presented:
            self._timer.stop()
            return
        if not self._dirty:
            self._timer.stop()
            return
        pending, self._dirty = self._dirty, set()

        for task_id in pending:
            task = self._manager.task(task_id)
            if task is None:
                continue
            row = self._model.index_of("id", task_id)
            if row >= 0:
                self._model.update_at(row, task_to_view(task))
            else:
                self._model.append(task_to_view(task))

        self._sync_preview()
        self.statsChanged.emit()

    @Slot(str)
    def _on_task_finished(self, task_id: str) -> None:
        task = self._manager.task(task_id)
        if task is None:
            return
        self._flush()
        self.taskCompletedNotice.emit(task.title, task.output_path)
        self.activeCountChanged.emit()

    @Slot(str, dict)
    def _on_task_failed(self, task_id: str, error: dict[str, Any]) -> None:
        task = self._manager.task(task_id)
        self._flush()
        title = task.title if task else "Задача"
        self.taskFailedNotice.emit(title[:60], str(error.get("message") or "Ошибка"))
        self.activeCountChanged.emit()

    @Slot(str, str)
    def _on_warning(self, task_id: str, message: str) -> None:
        self._warning_generation += 1
        self.queueNotice.emit(message, "warning")

    # ------------------------------------------------------------ добавление

    @Slot(str, result=str)
    @Slot(str, "QVariantMap", result=str)
    def addUrl(self, url: str, overrides: dict[str, Any] | None = None) -> str:
        warnings_before = self._warning_generation
        task_id, error = self._manager.add(url, overrides=overrides or {})
        if error and not task_id:
            self.queueNotice.emit(error, "warning")
        elif task_id and self._warning_generation == warnings_before:
            self.queueNotice.emit("Задача добавлена в очередь", "success")
        return task_id

    @Slot("QVariantMap", "QVariant", result=str)
    def addFromAnalysis(self, overrides: dict[str, Any], mediaInfo: Any = None) -> str:
        """Добавить задачу с уже полученными метаданными — повторный анализ не нужен."""
        url = str(overrides.get("url") or "")
        if not url:
            self.queueNotice.emit("Не указана ссылка", "warning")
            return ""

        info = mediaInfo if isinstance(mediaInfo, MediaInfo) else None
        quality_label = str(overrides.pop("quality_label", ""))
        overrides.pop("url", None)

        warnings_before = self._warning_generation
        task_id, error = self._manager.add(
            url, media_info=info, overrides=overrides, quality_label=quality_label
        )
        if error and not task_id:
            self.queueNotice.emit(error, "warning")
        elif task_id and self._warning_generation == warnings_before:
            self.queueNotice.emit("Задача добавлена в очередь", "success")
        return task_id

    @Slot("QVariantList", "QVariantMap", result=int)
    def addMany(self, urls: list[str], overrides: dict[str, Any] | None = None) -> int:
        warnings_before = self._warning_generation
        added, skipped = self._manager.add_many(list(urls), overrides=overrides or {})
        if self._warning_generation != warnings_before:
            return added
        if added and skipped:
            self.queueNotice.emit(
                f"Добавлено задач: {added}, пропущено дубликатов: {skipped}", "info"
            )
        elif added:
            self.queueNotice.emit(f"Добавлено задач: {added}", "success")
        elif skipped:
            self.queueNotice.emit("Все ссылки уже в очереди", "warning")
        return added

    # ------------------------------------------------------------ действия

    @Slot(str, result=bool)
    def cancel(self, task_id: str) -> bool:
        return self._manager.cancel(task_id)

    @Slot(str, str)
    def resolveConflict(self, task_id: str, action: str) -> None:
        """Ответ пользователя на вопрос о совпавшем имени файла.

        Задача ждёт его перед скачиванием: байты ещё не качались, поэтому
        «пропустить» не тратит ни трафика, ни времени.
        """
        if action not in _CONFLICT_ACTIONS:
            log.warning("Неизвестный ответ о конфликте имён: %s", action)
            return
        self._manager.answer_conflict(task_id, action)
        if task_id == self._conflict_active:
            self._conflict_active = ""
            self._ask_about_next_conflict()

    def _on_conflict(self, task_id: str, file_name: str) -> None:
        """Вопросы о занятых именах задаются по одному.

        Окно вопроса одно на всё приложение: две задачи, начавшиеся разом,
        затирали бы вопрос друг друга, и первая ждала бы ответа до
        истечения срока — а пользователь его уже не увидит.
        """
        self._conflicts.append((task_id, file_name))
        self._ask_about_next_conflict()

    def _on_conflict_settled(self, task_id: str) -> None:
        """Задача больше не ждёт ответа: срок вышел или её отменили.

        Открытое окно закрывается, иначе оно висело бы над задачей, которой
        уже всё равно, а вопросы других задач ждали бы за ним.
        """
        self._conflicts = [(task, name) for task, name in self._conflicts if task != task_id]
        if task_id == self._conflict_active:
            self._conflict_active = ""
            self.conflictDismissed.emit(task_id)
            self._ask_about_next_conflict()

    def _ask_about_next_conflict(self) -> None:
        if self._conflict_active or not self._conflicts:
            return
        task_id, file_name = self._conflicts.pop(0)
        self._conflict_active = task_id
        self.conflictDetected.emit(task_id, file_name)

    @Slot(str, result=bool)
    def retry(self, task_id: str) -> bool:
        return self._manager.retry(task_id)

    @Slot(str, result=bool)
    def remove(self, task_id: str) -> bool:
        return self._manager.remove(task_id)

    @Slot(str, result=bool)
    def pauseTask(self, task_id: str) -> bool:
        return self._manager.pause_task(task_id)

    @Slot(str, result=bool)
    def resumeTask(self, task_id: str) -> bool:
        return self._manager.resume_task(task_id)

    @Slot(str)
    def toggleTask(self, task_id: str) -> None:
        task = self._manager.task(task_id)
        if task is None:
            return
        if task.status.value == "paused":
            self._manager.resume_task(task_id)
        elif task.status.value == "queued":
            self._manager.pause_task(task_id)
        elif task.status.value == "running":
            self._manager.cancel(task_id)

    @Slot()
    def togglePauseAll(self) -> None:
        self._manager.toggle_pause()

    @Slot(result=int)
    def clearFinished(self) -> int:
        count = self._manager.clear_finished()
        if count:
            self.queueNotice.emit(f"Удалено завершённых задач: {count}", "info")
        return count

    @Slot(str)
    def copyUrl(self, task_id: str) -> None:
        task = self._manager.task(task_id)
        if task is None:
            return
        if clipboard.set_text(task.url):
            self.queueNotice.emit(clipboard.COPIED, "success")

    @Slot(str, result=str)
    def outputPath(self, task_id: str) -> str:
        task = self._manager.task(task_id)
        return task.output_path if task else ""

    @Slot(str, result="QVariantMap")
    def taskDetails(self, task_id: str) -> dict[str, Any]:
        task = self._manager.task(task_id)
        return task_to_view(task) if task else {}

    # ------------------------------------------------------------ состояние

    @Property(int, notify=activeCountChanged)
    def activeCount(self) -> int:
        return self._manager.active_count

    @Property(int, notify=statsChanged)
    def runningCount(self) -> int:
        return self._manager.running_count

    @Property(int, notify=statsChanged)
    def totalCount(self) -> int:
        return len(self._model)

    @Property(QObject, constant=True)
    def previewModel(self) -> QueueListModel:
        """Первые задачи очереди — для сводки на главном экране."""
        return self._preview

    @Property(bool, notify=pausedChanged)
    def paused(self) -> bool:
        return self._manager.paused

    @Property(str, notify=statsChanged)
    def totalSpeedText(self) -> str:
        total = sum(
            task.speed or 0
            for task in self._manager.tasks
            if task.status.value == "running"
        )
        return format_speed(total) if total else ""

    @Property(bool, notify=statsChanged)
    def hasFinished(self) -> bool:
        return any(task.status.is_final for task in self._manager.tasks)

    @Slot()
    def restorePending(self) -> None:
        self._manager.restore_pending()

    @Slot(int)
    def _on_restored(self, count: int) -> None:
        if count:
            self.queueNotice.emit(
                f"Восстановлено незавершённых задач: {count}. Очередь на паузе.", "info"
            )
