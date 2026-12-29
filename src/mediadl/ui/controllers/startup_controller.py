"""Окно ожидания: что приложение делает прямо сейчас и сколько осталось.

Одно окно на всё ожидание — подготовку, обновление компонентов и сборку
интерфейса. Экранов было три: пустота на несколько секунд, отдельное окно
обновления и, наконец, главное окно. Человек в это время не знает, идёт
ли что-нибудь вообще.

Решений здесь нет: что качать и годно ли скачанное, решает служба
`services/component_update`. Здесь — слова, которые он читает, и рабочий
поток, чтобы окно не замирало на время работы.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from threading import Event

from PySide6.QtCore import Property, QCoreApplication, QObject, Signal, Slot

from mediadl.services import component_update
from mediadl.ui.controllers.background import LatestJob

log = logging.getLogger(__name__)

# Что человек читает на каждом этапе. Одно место на все слова окна
# ожидания: разойдись они — и на экране рядом окажутся две разные строки
# про одно и то же.
PREPARING = "Готовим приложение"
CHECKING = "Проверяем обновления компонентов"
OPENING = "Собираем интерфейс"
READY = "Готово"

# Насколько сделано к началу каждого этапа. Полоса обязана двигаться
# вперёд: замершая на месте выглядит как зависшее приложение, а ради этого
# окно и показывают.
SHARE_PREPARING = 0.08
SHARE_CHECKING = 0.2
SHARE_UPDATES = (0.25, 0.8)
SHARE_OPENING = 0.85
SHARE_READY = 1.0

# Чем занять глаза, пока идёт ожидание. Меняются по кругу — человеку
# видно, что приложение живо, а не замерло.
PHRASES: tuple[str, ...] = (
    "Будим кодеки",
    "Раскладываем кнопки по местам",
    "Считаем пиксели, все до одного",
    "Спрашиваем у видеокарты, как настроение",
    "Проверяем, на месте ли интернет",
    "Заводим yt-dlp с полоборота",
    "Протираем ползунки",
    "Ищем, куда положили FFmpeg",
    "Согреваем тёмную тему",
    "Выравниваем поля по линеечке",
)


def downloading(name: str, version: str) -> str:
    return f"{name} {version} — загрузка"


def outcome(name: str, version: str, installed: bool) -> str:
    """Чем кончилась установка. «Готово» о невставшем компоненте — неправда."""
    return f"{name} {version} — " + ("готово" if installed else "не вышло, остаётся прежний")


class StartupController(QObject):
    """Что показывает окно ожидания и чем оно занято."""

    changed = Signal()
    finished = Signal()
    _message = Signal(object, str, object)
    _completed = Signal(object, object)

    def __init__(self, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._what = PREPARING
        self._share = SHARE_PREPARING
        self._failed = False
        self._jobs = LatestJob(self)
        self._closing = False
        self._shutdown_started = False
        self._generation: object | None = None
        self.result: object = None
        self._message.connect(self._apply_message)
        self._completed.connect(self._finish_work)

    @Property(str, notify=changed)
    def what(self) -> str:
        """Что происходит прямо сейчас — словами."""
        return self._what

    @Property(float, notify=changed)
    def share(self) -> float:
        """Доля сделанного, от нуля до единицы. Идёт только вперёд."""
        return self._share

    @Property(bool, notify=changed)
    def failed(self) -> bool:
        """Главное окно не дало первого кадра; человеку нужен явный выход."""
        return self._failed

    @Property("QVariantList", constant=True)
    def phrases(self) -> list:
        """Чем занять глаза. Разметка меняет их по кругу, но не сочиняет."""
        return list(PHRASES)

    def say(self, what: str, share: float | None = None, *, stop: Event | None = None) -> None:
        """Показать этап. Зовётся и из главного потока, и из рабочего.

        Долю не назвали — оставляем прежнюю. Полоса обязана идти вперёд, а
        умолчание, роняющее её в ноль, однажды это нарушит.
        """
        self._message.emit(stop, what, share)

    @Slot(object, str, object)
    def _apply_message(self, stop: Event | None, what: str, share: float | None) -> None:
        if self._closing or (stop is not None and stop.is_set()):
            return
        self._what = what
        if what == READY:
            self._failed = False
        if share is not None:
            self._share = share
        self.changed.emit()

    def fail(self, message: str) -> None:
        """Показать отказ отрисовки, не закрывая окно ожидания вслепую."""
        if self._closing:
            return
        self._what = message
        self._failed = True
        self.changed.emit()

    @Slot()
    def requestExit(self) -> None:
        """Закрыть приложение по явному действию в окне отказа."""
        QCoreApplication.quit()

    def start(self, work: Callable[[Event], object]) -> None:
        """Сделать долгое дело, не морозя окно: `finished` придёт в конце."""
        if self._closing:
            return
        generation = self._generation = object()
        self.result = None

        def run(stop: Event) -> None:
            result = None
            try:
                result = work(stop)
            except Exception:
                if not stop.is_set():
                    log.exception("Работа на запуске сорвалась")
            finally:
                self._completed.emit(generation, result)

        self._jobs.submit(run)

    @Slot(object, object)
    def _finish_work(self, generation: object, result: object) -> None:
        if self._closing or self._generation is not generation:
            return
        self.result = result
        self._generation = None
        self.finished.emit()

    def seal_shutdown(self) -> None:
        self._closing = True

    def shutdown(self) -> None:
        if self._shutdown_started:
            return
        self._shutdown_started = True
        self.seal_shutdown()
        self._generation = None
        self._jobs.shutdown()
        # A caller may be in the startup nested event loop during quit.
        self.finished.emit()

    def install(self, releases: list, *, stop: Event | None = None) -> None:
        """Поставить всё, что вышло. Зовётся из рабочего потока."""
        total = len(releases)
        if not total:
            return
        start, end = SHARE_UPDATES
        step = (end - start) / total
        for number, release in enumerate(releases, start=1):
            if stop is not None and stop.is_set():
                return
            self.say(downloading(release.name, release.version),
                     start + step * (number - 1), stop=stop)
            installed = component_update.install(release, stop=stop)
            # Возврат читаем: «готово» о невставшем компоненте — неправда,
            # которую человек видит своими глазами, пока в журнале лежит
            # причина отказа. Отказ не останавливает остальных: не встал
            # проигрыватель — yt-dlp всё равно нужно обновить.
            self.say(outcome(release.name, release.version, installed), start + step * number,
                     stop=stop)
