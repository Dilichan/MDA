"""Буфер обмена: чтение, запись и необязательный мониторинг (раздел 20 ТЗ).

Приложение только предлагает проанализировать найденную ссылку — никакая
загрузка без согласия пользователя не начинается. Повторное срабатывание на
одну и ту же ссылку исключено.

Обращаться к буферу мимо этого модуля нельзя. Мониторинг делал это
осторожно — проверял живое приложение и ловил `RuntimeError` от снесённого
объекта, — а три контроллера звали Qt напрямую и без единой проверки.
Правило одно: буфера может не быть, и это не повод падать.
"""

from __future__ import annotations

import logging
from collections import deque

from PySide6.QtCore import Property, QObject, QTimer, Signal, Slot
from PySide6.QtGui import QGuiApplication

from mediadl.config.settings import AppSettings
from mediadl.utils.url_parser import detect_platform, extract_first_url, normalize_url

log = logging.getLogger(__name__)

# Что говорят человеку, положив ссылку в буфер. Строка одна: «История» и
# «Загрузки» делают одно и то же дело.
COPIED = "Ссылка скопирована"
# Что бы ни скопировали кнопкой — код комнаты, подробности ошибки, — об
# этом говорит сам буфер. Страницы своих карточек не показывают: у одной
# была своя, у двух других — никакой.
COPIED_TEXT = "Скопировано в буфер обмена"


def current_text() -> str:
    """Что сейчас в буфере. Пусто — и когда буфера нет, и когда он пуст."""
    if QGuiApplication.instance() is None:
        return ""
    clipboard = QGuiApplication.clipboard()
    if clipboard is None:
        return ""
    try:
        return clipboard.text() or ""
    except RuntimeError:
        return ""


def set_text(text: str) -> bool:
    """Положить в буфер. `False` — не вышло, буфера нет.

    Ответ важен: сказать «скопировано» и оставить человека с пустым
    буфером хуже, чем промолчать.
    """
    if QGuiApplication.instance() is None:
        return False
    clipboard = QGuiApplication.clipboard()
    if clipboard is None:
        return False
    try:
        clipboard.setText(text)
    except RuntimeError:
        return False
    return True


class ClipboardMonitor(QObject):
    """Следит за буфером обмена и сообщает о новых ссылках."""

    # Что-то скопировали кнопкой — показать карточку.
    copied = Signal(str)

    linkDetected = Signal(str, str)   # url, platform
    activeChanged = Signal()

    def __init__(self, settings: AppSettings, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._settings = settings
        self._active = False
        self._recent: deque[str] = deque(maxlen=30)
        self._last_raw = ""

        # Опрос вместо сигнала dataChanged: он не приходит, когда окно неактивно.
        self._timer = QTimer(self)
        self._timer.setInterval(1200)
        self._timer.timeout.connect(self._check)

    # ------------------------------------------------------------ управление

    @Slot()
    def start(self) -> None:
        if self._active:
            return
        # Текущее содержимое не показываем — иначе подсказка выскочит при запуске.
        self._last_raw = current_text()
        url = extract_first_url(self._last_raw)
        if url:
            self._recent.append(normalize_url(url))

        self._active = True
        self._timer.start()
        self.activeChanged.emit()
        log.info("Мониторинг буфера обмена включён")

    @Slot()
    def stop(self) -> None:
        if not self._active:
            return
        self._timer.stop()
        self._active = False
        self.activeChanged.emit()
        log.info("Мониторинг буфера обмена выключен")

    @Slot(bool)
    def setActive(self, value: bool) -> None:
        self.start() if value else self.stop()

    def _get_active(self) -> bool:
        return self._active

    active = Property(bool, _get_active, notify=activeChanged)

    # ------------------------------------------------------------ проверка

    def _check(self) -> None:
        if not self._settings.download.monitor_clipboard:
            self.stop()
            return

        text = current_text()
        if not text or text == self._last_raw:
            return
        self._last_raw = text

        if len(text) > 8000:  # большой текст — вряд ли ссылка
            return

        url = extract_first_url(text)
        if not url:
            return

        key = normalize_url(url)
        if key in self._recent:
            return
        self._recent.append(key)

        platform = detect_platform(url)
        log.info("В буфере обмена найдена ссылка: %s", platform)
        self.linkDetected.emit(url, platform)

    @Slot(str)
    def remember(self, url: str) -> None:
        """Отметить ссылку как обработанную — подсказка по ней больше не появится."""
        if url:
            self._recent.append(normalize_url(url))

    @Slot(result=str)
    def currentText(self) -> str:
        """Текущее содержимое буфера — для кнопки «Вставить»."""
        return current_text()

    @Slot(str)
    def setText(self, text: str) -> None:
        set_text(text)
        self.copied.emit(COPIED_TEXT)
