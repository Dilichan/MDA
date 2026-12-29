"""Мост между наборами оформления и QML.

Регистрируется синглтоном, а не свойством контекста: `Theme.qml` — тоже
синглтон, и до свойств контекста он не дотягивается. Через синглтон
значения видны и в нём, и в любом компоненте.

Логики здесь нет: разбор, слияние и проверка набора лежат в
`config/theme.py`.
"""

from __future__ import annotations

import hashlib
import logging
import os
import sys
from pathlib import Path
from typing import ClassVar

from PySide6.QtCore import Property, QObject, Signal, Slot
from PySide6.QtGui import QFontDatabase, QGuiApplication

from mediadl.config.settings import AppSettings
from mediadl.config.theme import (
    BUILTIN_NAME,
    available_packs,
    load_pack,
    publish_guide,
)
from mediadl.utils import paths

log = logging.getLogger(__name__)


class ThemeController(QObject):
    """Токены текущего набора и переключение между наборами."""

    tokensChanged = Signal()
    packsChanged = Signal()
    _registered_fonts: ClassVar[dict[str, tuple[int, set[object]]]] = {}

    def __init__(self, settings: AppSettings, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._settings = settings
        self._closing = False
        self._tokens: dict = {}
        self._packs: list[dict] = []
        self._font_owner = object()
        self._font_keys: set[str] = set()
        owner, keys = self._font_owner, self._font_keys
        # Do not capture self in its destroyed callback.
        self.destroyed.connect(lambda: ThemeController._release_fonts(keys, owner))
        # Папка наборов не должна встречать художника пустотой.
        publish_guide()
        self._load()

    def _load(self) -> None:
        pack = load_pack(self._settings.general.theme_pack)
        self._tokens = pack.tokens()
        self._packs = available_packs()
        self._register_fonts(pack.fontFiles)
        if pack.name != self._settings.general.theme_pack:
            # Набор пропал или сломался — запоминаем то, что показано на самом
            # деле, иначе настройка врала бы про оформление.
            self._settings.general.theme_pack = pack.name
            self._settings.request_save()
        log.info("Набор оформления: %s (доступно: %d)", pack.name, len(self._packs))

    def _register_fonts(self, urls: list[str]) -> None:
        """Отдать Qt шрифты, приложенные к набору.

        До загрузки интерфейса: `Theme.pick()` спрашивает у Qt список
        установленных семейств один раз, и незарегистрированный шрифт
        молча заменился бы запасным.
        """
        active: set[str] = set()
        for url in urls:
            path = str(paths.local_path(url))
            # У Windows-плагина offscreen нет системных шрифтов. Если
            # зарегистрировать там один лишь иконочный шрифт без цифр, Qt
            # назначит его запасным и сломает пиксельные тесты обычного
            # текста. Это ограничение только тестовой платформы: настоящее
            # приложение на Windows и Linux обязано загрузить Material.
            if (
                sys.platform == "win32"
                and os.environ.get("QT_QPA_PLATFORM", "").lower() == "offscreen"
                and path.endswith("material-symbols-outlined.ttf")
            ):
                continue
            resolved = Path(path).resolve()
            try:
                font_data = resolved.read_bytes()
            except OSError:
                log.warning("Файл шрифта недоступен при регистрации: %s", path)
                continue
            # A timestamp-only edit or the same font in another pack must not
            # allocate another native registration of identical font bytes.
            key = hashlib.sha256(font_data).hexdigest()
            if key not in self._registered_fonts:
                # Qt owns immutable bytes even when the pack author replaces
                # the source file before all controllers switch versions.
                font_id = QFontDatabase.addApplicationFontFromData(font_data)
                if font_id < 0:
                    log.warning("Шрифт набора не принят Qt: %s", path)
                    continue
                self._registered_fonts[key] = (font_id, set())
            self._registered_fonts[key][1].add(self._font_owner)
            active.add(key)
        # Register replacements before releasing the old pack. Other live
        # controllers retain their independent ownership of shared fonts.
        self._release_fonts(self._font_keys - active, self._font_owner)
        self._font_keys.clear()
        self._font_keys.update(active)

    @classmethod
    def _release_fonts(cls, keys: set[str], owner: object) -> None:
        for key in tuple(keys):
            record = cls._registered_fonts.get(key)
            if record is None:
                continue
            font_id, owners = record
            owners.discard(owner)
            if not owners:
                cls._registered_fonts.pop(key, None)
                if (not isinstance(QGuiApplication.instance(), QGuiApplication)
                        or QGuiApplication.closingDown()):
                    continue
                try:
                    QFontDatabase.removeApplicationFont(font_id)
                except RuntimeError:
                    log.debug("Шрифт освобождён после завершения Qt")

    def _get_tokens(self) -> dict:
        return self._tokens

    tokens = Property("QVariantMap", _get_tokens, notify=tokensChanged)

    def _get_packs(self) -> list:
        return self._packs

    packs = Property("QVariantList", _get_packs, notify=packsChanged)

    def _get_pack(self) -> str:
        return self._settings.general.theme_pack

    def _set_pack(self, name: str) -> None:
        if self._closing or not name or name == self._settings.general.theme_pack:
            return
        self._settings.general.theme_pack = name
        self._settings.request_save()
        self._load()
        self.tokensChanged.emit()
        self.packsChanged.emit()

    pack = Property(str, _get_pack, _set_pack, notify=tokensChanged)

    @Slot()
    def reload(self) -> None:
        """Перечитать наборы с диска.

        Нужно тому, кто оформление делает: правка в theme.json видна сразу,
        без перезапуска приложения.
        """
        if self._closing:
            return
        self._load()
        self.tokensChanged.emit()
        self.packsChanged.emit()

    @Slot(result=str)
    def builtinName(self) -> str:
        return BUILTIN_NAME

    def seal_shutdown(self) -> None:
        self._closing = True

    @Slot(result=str)
    def folder(self) -> str:
        """Куда класть свой набор."""
        return str(paths.themes_dir())
