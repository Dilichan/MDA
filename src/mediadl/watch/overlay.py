"""Положение и размер окна проигрывателя.

Само окно создаёт процесс-проигрыватель: приложение только помнит, где оно
стояло, и говорит куда встать. Так сделано потому, что окно живёт в другом
процессе — там, где падают чужие оверлеи.

Здесь остались чистые функции: где показать окно в первый раз и как не дать
ему уехать за пределы экрана. Ни Qt-окон, ни Win32 — они переехали
в :mod:`player_host`.
"""

from __future__ import annotations

import logging
import sys
from collections.abc import Callable
from dataclasses import dataclass

from PySide6.QtCore import QRect
from PySide6.QtGui import QGuiApplication, QRegion

from mediadl.config.defaults import OVERLAY_MIN_HEIGHT, OVERLAY_MIN_WIDTH
from mediadl.config.settings import WatchSettings

log = logging.getLogger(__name__)

# Отступ от края экрана для положения по умолчанию.
SCREEN_MARGIN = 24

# Пределы размера — те же, что у процесса проигрывателя и у настроек.
MIN_WIDTH = OVERLAY_MIN_WIDTH
MIN_HEIGHT = OVERLAY_MIN_HEIGHT


@dataclass(frozen=True, slots=True)
class MonitorGeometry:
    bounds: QRect
    work_area: QRect
    primary: bool


_native_monitor_layout: Callable[[], list[MonitorGeometry]] | None = None


def use_win32_monitor_geometry(discover: Callable[[], list[MonitorGeometry]]) -> None:
    """Select the native monitor inventory for the Windows player process."""
    global _native_monitor_layout
    _native_monitor_layout = discover


def to_native_pixels(rect: QRect, ratio: float) -> QRect:
    """Прямоугольник Qt, логические пиксели — в физические пиксели Windows.

    Qt после масштабирования отдаёт геометрию экранов в логических
    пикселях, а окно плеера живёт в другом процессе и разговаривает с
    Windows напрямую — в физических. Смешение единиц было молчаливым:
    на масштабе 100 % они совпадают, и ни один тест разницы не видел.
    На 125 % «весь экран» в логических пикселях накрывал четыре пятых
    настоящего, а пределы «не дать окну уехать» были меньше экрана на
    ту же долю.
    """
    if ratio == 1.0:
        return QRect(rect)
    return QRect(
        round(rect.x() * ratio),
        round(rect.y() * ratio),
        round(rect.width() * ratio),
        round(rect.height() * ratio),
    )


def _window_pixels(rect: QRect, ratio: float, screen_rect: QRect) -> QRect:
    """Единицы backend: Win32 — физические, QWindow Linux — логические.

    Команды, события окна и сохранённая геометрия используют одни единицы.
    DPR буфера render API к геометрии QWindow отношения не имеет.
    В Windows Qt уменьшает размер экрана, но сохраняет физическое начало.
    Поэтому масштабируем только локальное смещение (включая панель задач)
    и размер; умножение начала второго экрана создавало невидимый разрыв.
    """
    if sys.platform != "win32":
        return QRect(rect)
    origin = screen_rect.topLeft()
    return to_native_pixels(rect.translated(-origin), ratio).translated(origin)


def _monitor_layout() -> list[MonitorGeometry]:
    if _native_monitor_layout is not None:
        layout = _native_monitor_layout()
    else:
        layout = []
        primary = QGuiApplication.primaryScreen()
        for screen in QGuiApplication.screens():
            bounds = screen.geometry()
            ratio = float(screen.devicePixelRatio())
            layout.append(MonitorGeometry(
                _window_pixels(bounds, ratio, bounds),
                _window_pixels(screen.availableGeometry(), ratio, bounds),
                screen == primary,
            ))
    if not layout:
        fallback = QRect(0, 0, 1920, 1080)
        layout.append(MonitorGeometry(fallback, fallback, primary=True))
    return layout


def _primary_monitor(layout: list[MonitorGeometry]) -> MonitorGeometry:
    return next((monitor for monitor in layout if monitor.primary), layout[0])


def screen_area() -> QRect:
    """Рабочая область основного экрана в единицах окна, без панели задач."""
    return _primary_monitor(_monitor_layout()).work_area


def screen_areas() -> list[QRect]:
    """Рабочие области всех подключённых экранов в единицах окна."""
    return [monitor.work_area for monitor in _monitor_layout()]


def _area_for(rect: QRect) -> QRect:
    """Экран, на котором лежит большая часть окна, либо основной."""
    candidates = screen_areas()
    overlaps = [
        (
            max(0, rect.intersected(area).width())
            * max(0, rect.intersected(area).height()),
            area,
        )
        for area in candidates
    ]
    amount, best = max(overlaps, key=lambda item: item[0])
    return best if amount > 0 else screen_area()


def fits_on_screens(rect: QRect) -> bool:
    """Окно целиком доступно, в том числе на стыке нескольких мониторов.

    Bounding rect не годится: в раскладке экранов могут быть пустые области.
    Проверяем покрытие настоящими рабочими областями, без этих промежутков.
    """
    remaining = QRegion(rect)
    for area in screen_areas():
        remaining -= QRegion(area)
    return remaining.isEmpty()


def default_geometry(width: int, height: int) -> QRect:
    """Правый нижний угол — там оверлей мешает меньше всего."""
    area = screen_area()
    return QRect(
        # QRect.right()/bottom() включают последний пиксель. Без ``+ 1``
        # окно шириной ровно с экран сдвигалось на -1 и сохраняло формально
        # заэкранную координату.
        area.right() - width + 1 - SCREEN_MARGIN,
        area.bottom() - height + 1 - SCREEN_MARGIN,
        width,
        height,
    )


def fit_to_screen(rect: QRect) -> QRect:
    """Не дать окну уехать за пределы экрана.

    Настройки могли остаться от другого монитора: после отключения второго
    экрана окно оказалось бы недоступно совсем.
    """
    if rect.width() >= MIN_WIDTH and rect.height() >= MIN_HEIGHT and fits_on_screens(rect):
        return QRect(rect)
    area = _area_for(rect)

    width = max(MIN_WIDTH, min(rect.width(), area.width()))
    height = max(MIN_HEIGHT, min(rect.height(), area.height()))

    x = min(max(rect.x(), area.left()), area.right() - width + 1)
    y = min(max(rect.y(), area.top()), area.bottom() - height + 1)

    return QRect(x, y, width, height)


def full_screen_rect(current: QRect) -> QRect:
    """Весь экран, на котором сейчас окно, — вместе с панелью задач.

    Не рабочая область: окно и так рисуется поверх всего, и полоса задач
    поверх фильма — это не «на весь экран».

    Вход и выход — в единицах backend окна: ``current`` приходит из
    настроек, куда его доложил процесс плеера.
    """
    middle = current.center()
    layout = _monitor_layout()
    for monitor in layout:
        if monitor.bounds.contains(middle):
            return monitor.bounds
    return _primary_monitor(layout).bounds


def is_full_screen(rect: QRect) -> bool:
    """Занимает ли окно целиком экран, на котором стоит."""
    return rect == full_screen_rect(rect)


def saved_geometry(watch: WatchSettings) -> QRect:
    """Где показать окно: запомненное место или угол по умолчанию."""
    width = max(MIN_WIDTH, watch.overlay_width)
    height = max(MIN_HEIGHT, watch.overlay_height)

    # Координаты второго монитора слева или сверху от основного законно
    # отрицательные. Только пара (-1, -1) означает «место ещё не выбрано».
    if (watch.overlay_x, watch.overlay_y) != (-1, -1):
        return fit_to_screen(QRect(watch.overlay_x, watch.overlay_y, width, height))

    return fit_to_screen(default_geometry(width, height))


def remember_geometry(watch: WatchSettings, rect: QRect) -> None:
    """Запомнить положение окна в настройках."""
    watch.overlay_x = rect.x()
    watch.overlay_y = rect.y()
    watch.overlay_width = max(MIN_WIDTH, rect.width())
    watch.overlay_height = max(MIN_HEIGHT, rect.height())
