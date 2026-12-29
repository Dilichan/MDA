"""Модели списков для QML.

Используется ``QAbstractListModel`` со словарями — это даёт виртуализацию
(``ListView`` создаёт делегаты только для видимых элементов), что важно для
больших плейлистов и длинной истории (раздел 33 ТЗ).
"""

from __future__ import annotations

from typing import Any, ClassVar

from PySide6.QtCore import (
    Property,
    QAbstractListModel,
    QByteArray,
    QModelIndex,
    QObject,
    QPersistentModelIndex,
    Qt,
    Signal,
    Slot,
)


class DictListModel(QAbstractListModel):
    """Список словарей с именованными ролями для QML."""

    countChanged = Signal()

    def __init__(
        self,
        roles: list[str],
        parent: QObject | None = None,
        *,
        primary_key: str | None = None,
    ) -> None:
        super().__init__(parent)
        self._items: list[dict[str, Any]] = []
        self._role_names = list(roles)
        self._primary_key = primary_key
        # Частые обновления прогресса приходят по id. Линейный поиск каждой
        # строки превращал один кадр очереди в O(changed * rows); хеш-индекс
        # оставляет O(1), а редкие структурные изменения чинят только хвост.
        self._row_by_primary: dict[Any, int] = {}
        # Роли начинаются после UserRole, чтобы не конфликтовать со встроенными.
        self._roles: dict[int, QByteArray] = {
            int(Qt.ItemDataRole.UserRole) + index + 1: QByteArray(name.encode())
            for index, name in enumerate(self._role_names)
        }
        self._role_by_name = {
            name: int(Qt.ItemDataRole.UserRole) + index + 1
            for index, name in enumerate(self._role_names)
        }
        # Обратное соответствие: role -> имя. Используется в data() на каждую
        # ячейку, поэтому держим готовые строки, а не QByteArray.
        self._name_by_role = {role: name for name, role in self._role_by_name.items()}

    # ------------------------------------------------------------ Qt API

    def rowCount(self, parent: QModelIndex | QPersistentModelIndex = QModelIndex()) -> int:
        return 0 if parent.isValid() else len(self._items)

    def data(
        self, index: QModelIndex | QPersistentModelIndex, role: int = Qt.ItemDataRole.DisplayRole
    ) -> Any:
        if not index.isValid() or not 0 <= index.row() < len(self._items):
            return None
        name = self._name_by_role.get(role)
        if name is None:
            return None
        return self._items[index.row()].get(name)

    def roleNames(self) -> dict[int, QByteArray]:
        return self._roles

    # ------------------------------------------------------------ операции

    def reset(self, items: list[dict[str, Any]]) -> None:
        self.beginResetModel()
        self._items = [dict(item) for item in items]
        self._reindex()
        self.endResetModel()
        self.countChanged.emit()

    def append(self, item: dict[str, Any]) -> None:
        position = len(self._items)
        self.beginInsertRows(QModelIndex(), position, position)
        saved = dict(item)
        self._items.append(saved)
        self._index_row(position, saved)
        self.endInsertRows()
        self.countChanged.emit()

    def insert(self, position: int, item: dict[str, Any]) -> None:
        position = max(0, min(position, len(self._items)))
        self.beginInsertRows(QModelIndex(), position, position)
        self._items.insert(position, dict(item))
        self._reindex(position)
        self.endInsertRows()
        self.countChanged.emit()

    def update_at(self, row: int, item: dict[str, Any]) -> None:
        if not 0 <= row < len(self._items):
            return
        current = self._items[row]
        different = {
            name: value for name, value in item.items() if current.get(name) != value
        }
        if not different:
            return
        if self._primary_key in different:
            old_key = current.get(self._primary_key)
            try:
                if self._row_by_primary.get(old_key) == row:
                    self._row_by_primary.pop(old_key, None)
            except TypeError:
                pass
        current.update(different)
        if self._primary_key in different:
            self._index_row(row, current)
        changed = [
            self._role_by_name[name] for name in different if name in self._role_by_name
        ]
        if not changed:
            return
        model_index = self.index(row, 0)
        # Не будить все привязки строки: прогресс не меняет заголовок,
        # миниатюру и два десятка остальных ролей. Особенно заметно это в
        # трее и на закрытой странице, где кадра вообще быть не должно.
        self.dataChanged.emit(model_index, model_index, changed)

    def remove_at(self, row: int) -> bool:
        if not 0 <= row < len(self._items):
            return False
        self.beginRemoveRows(QModelIndex(), row, row)
        self._items.pop(row)
        self._reindex(row)
        self.endRemoveRows()
        self.countChanged.emit()
        return True

    def clear(self) -> None:
        if not self._items:
            return
        self.beginResetModel()
        self._items.clear()
        self._row_by_primary.clear()
        self.endResetModel()
        self.countChanged.emit()

    # ------------------------------------------------------------ поиск

    def index_of(self, key: str, value: Any) -> int:
        if key == self._primary_key:
            try:
                return self._row_by_primary.get(value, -1)
            except TypeError:
                # QML вправе передать список/объект; прежний линейный поиск
                # умел сравнить его и остаётся безопасным запасным путём.
                pass
        for row, item in enumerate(self._items):
            if item.get(key) == value:
                return row
        return -1

    def _index_row(self, row: int, item: dict[str, Any]) -> None:
        if self._primary_key is None:
            return
        value = item.get(self._primary_key)
        try:
            self._row_by_primary[value] = row
        except TypeError:
            return

    def _reindex(self, start: int = 0) -> None:
        if self._primary_key is None:
            return
        if start <= 0:
            self._row_by_primary.clear()
            start = 0
        else:
            # Удаляем только прежние номера изменившегося хвоста. Начало
            # остаётся валидным и не требует повторного хеширования.
            for value, row in tuple(self._row_by_primary.items()):
                if row >= start:
                    del self._row_by_primary[value]
        for row in range(start, len(self._items)):
            self._index_row(row, self._items[row])

    @Slot(int, result="QVariant")
    def get(self, row: int) -> dict[str, Any] | None:
        if 0 <= row < len(self._items):
            return dict(self._items[row])
        return None

    @Slot(str, "QVariant", result=int)
    def indexOf(self, key: str, value: Any) -> int:
        return self.index_of(key, value)

    def __len__(self) -> int:
        """Для Python. В QML — свойство ``count`` ниже."""
        return len(self._items)

    @Property(int, notify=countChanged)
    def count(self) -> int:
        """Число элементов для QML.

        Свойством, а не методом: у привязки на вызове метода нет
        зависимости, и она считается один раз — на пустой модели при
        создании страницы. Так «Загрузки» и «История» перестали
        показывать списки: пользователь добавлял загрузку и видел
        «Очередь пуста», пока файл качался.
        """
        return len(self._items)

    @property
    def items(self) -> list[dict[str, Any]]:
        return self._items


class FormatListModel(DictListModel):
    """Список доступных форматов."""

    ROLES: ClassVar[list[str]] = [
        "key", "label", "detail", "sizeText", "width", "height",
        "isOriginal", "requiresTranscode", "requiresMerge", "hasAudio",
        "isHdr", "container", "videoCodec", "audioCodec", "note",
        "videoFormatId", "audioFormatId",
    ]

    def __init__(self, parent: QObject | None = None) -> None:
        super().__init__(self.ROLES, parent, primary_key="key")


class QueueListModel(DictListModel):
    """Список задач очереди."""

    ROLES: ClassVar[list[str]] = [
        "id", "url", "title", "author", "platform", "thumbnail",
        "status", "statusLabel", "stage", "stageLabel", "progress",
        "speedText", "etaText", "sizeText", "downloadedText", "totalText",
        "qualityText", "modeLabel", "resolution", "outputPath", "extraPaths",
        "error", "errorDetails", "errorCode",
        "canPause", "canResume", "canRetry", "canRemove", "isFinished", "hasFile",
        "isActive", "isQueued", "isFailed", "isCompleted", "showsProgress",
    ]

    def __init__(self, parent: QObject | None = None) -> None:
        super().__init__(self.ROLES, parent, primary_key="id")


class HistoryListModel(DictListModel):
    """Записи истории загрузок."""

    ROLES: ClassVar[list[str]] = [
        "id", "title", "author", "platform", "mediaType", "quality",
        "resolution", "filePath", "fileName", "sizeText", "durationText",
        "status", "statusLabel", "createdAt", "thumbnail", "sourceUrl",
        "fileExists", "error", "isAudio", "isCompleted", "isFailed",
    ]

    def __init__(self, parent: QObject | None = None) -> None:
        super().__init__(self.ROLES, parent, primary_key="id")


class PlaylistListModel(DictListModel):
    """Элементы плейлиста в диалоге выбора."""

    ROLES: ClassVar[list[str]] = ["index", "id", "title", "url", "durationText", "selected", "status", "quality", "sizeText"]

    selectionChanged = Signal()

    def __init__(self, parent: QObject | None = None) -> None:
        super().__init__(self.ROLES, parent, primary_key="id")

    def reset(self, items: list[dict[str, Any]]) -> None:
        super().reset(items)
        self.selectionChanged.emit()

    @Slot(int, bool)
    def setSelected(self, row: int, value: bool) -> None:
        self.update_at(row, {"selected": bool(value)})
        self.selectionChanged.emit()

    @Slot(bool)
    def setAllSelected(self, value: bool) -> None:
        if not self._items:
            return
        for item in self._items:
            item["selected"] = bool(value)
        top = self.index(0, 0)
        bottom = self.index(len(self._items) - 1, 0)
        self.dataChanged.emit(top, bottom, list(self._roles.keys()))
        self.selectionChanged.emit()

    @Slot(result="QVariantList")
    def selectedIndices(self) -> list[int]:
        return [int(item["index"]) for item in self._items if item.get("selected")]

    @Property(int, notify=selectionChanged)
    def selectedCount(self) -> int:
        """Сколько отмечено. Свойством: на нём держится счётчик в диалоге
        и доступность кнопки «Скачать выбранное»."""
        return sum(1 for item in self._items if item.get("selected"))


class SubtitleListModel(DictListModel):
    """Доступные субтитры."""

    ROLES: ClassVar[list[str]] = ["language", "name", "displayName", "isAutomatic", "selected"]

    def __init__(self, parent: QObject | None = None) -> None:
        super().__init__(self.ROLES, parent)

    @Slot(int, bool)
    def setSelected(self, row: int, value: bool) -> None:
        self.update_at(row, {"selected": bool(value)})

    @Slot(result="QVariantList")
    def selectedLanguages(self) -> list[str]:
        # Ручная и автоматическая дорожки одного языка — разные строки,
        # но yt-dlp язык нужен один раз. Порядок первого выбора сохраняем.
        return list(dict.fromkeys(
            str(item["language"]) for item in self._items if item.get("selected")
        ))

    @Slot(result=bool)
    def selectedManual(self) -> bool:
        return any(
            item.get("selected") and not item.get("isAutomatic")
            for item in self._items
        )

    @Slot(result=bool)
    def selectedAutomatic(self) -> bool:
        return any(
            item.get("selected") and item.get("isAutomatic")
            for item in self._items
        )

    @Slot(result="QVariantList")
    def selectedManualLanguages(self) -> list[str]:
        return list(dict.fromkeys(
            str(item["language"])
            for item in self._items
            if item.get("selected") and not item.get("isAutomatic")
        ))

    @Slot(result="QVariantList")
    def selectedAutomaticLanguages(self) -> list[str]:
        return list(dict.fromkeys(
            str(item["language"])
            for item in self._items
            if item.get("selected") and item.get("isAutomatic")
        ))
