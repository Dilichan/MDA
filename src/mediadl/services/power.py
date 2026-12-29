"""Расход интерфейса по обстоятельствам.

Свёрнутое в трей приложение продолжало держать всё, что нужно для
отрисовки: сцену, устройство Direct3D и три десятка потоков графического
драйвера. Замер до правки — 190 МБ рабочего набора и 45 потоков в трее
против 141 МБ и 9 потоков до первого показа окна.

Отсюда две меры, обе на время, пока окна не видно:

* сцена и устройство отрисовки освобождаются (``setPersistentGraphics``);
* рабочий набор возвращается системе.

Возврат рабочего набора — не освобождение памяти: выделенное остаётся за
процессом, но страницы уходят из оперативной памяти в резерв, и другие
программы получают их немедленно. Приложение, которое висит в трее часами,
именно этого и должно делать.

Отсюда же режимы частоты. Своего драйвера анимаций поставить нельзя —
PySide6 не выводит ``QAnimationDriver``, — но частоту перерисовки задаёт
не он, а две вещи: как часто меняются данные и сглаживаются ли переходы.
Обе управляются отсюда.
"""

from __future__ import annotations

import ctypes
import logging
import sys
from collections.abc import Callable
from ctypes import wintypes

from PySide6.QtCore import Property, QObject, QTimer, Signal, Slot
from PySide6.QtGui import QWindow

log = logging.getLogger(__name__)

# Пауза перед возвратом памяти: Qt освобождает сцену не в тот же миг, и
# возвращать набор раньше — значит тут же получить его обратно.
_TRIM_DELAY_MS = 2000

# Режимы частоты интерфейса.
PACE_ACTIVE = "active"          # окно на экране и в нём работают
PACE_BACKGROUND = "background"  # окно видно, но работают в другом месте
PACE_OFFSCREEN = "offscreen"    # трей или панель задач — смотреть некому

# Свёрнутое и скрытое окно не рисуется вовсе: в первом случае Windows
# показывает не окно, а его миниатюру.
_OFFSCREEN = (QWindow.Visibility.Hidden, QWindow.Visibility.Minimized)


def release_working_set() -> bool:
    """Вернуть системе оперативную память процесса. ``False`` — не вышло."""
    if sys.platform == "win32":
        return _trim_working_set()
    if sys.platform.startswith("linux"):
        return _trim_heap()
    return False


def _trim_heap() -> bool:
    """Отдать системе свободные страницы кучи glibc.

    Рабочего набора, как у Windows, у Linux нет: освобождённое остаётся за
    процессом в куче, пока ``malloc_trim`` его не вернёт. У musl и других
    libc этой функции нет — тогда честно ничего не делаем.
    """
    try:
        trim = ctypes.CDLL("libc.so.6").malloc_trim
    except (OSError, AttributeError):
        return False
    trim.argtypes = [ctypes.c_size_t]
    trim.restype = ctypes.c_int
    # 1 — память отдана, 0 — отдавать было нечего.
    return bool(trim(0))


def _trim_working_set() -> bool:
    if sys.platform != "win32":
        return False
    kernel = ctypes.windll.kernel32
    handle = kernel.GetCurrentProcess
    handle.restype = wintypes.HANDLE
    trim = kernel.SetProcessWorkingSetSize
    trim.argtypes = [wintypes.HANDLE, ctypes.c_size_t, ctypes.c_size_t]
    trim.restype = wintypes.BOOL
    # -1 в обоих пределах — «забери всё, что сможешь».
    return bool(trim(handle(), ctypes.c_size_t(-1), ctypes.c_size_t(-1)))


class PowerSaver(QObject):
    """Отдаёт системе то, что не нужно свёрнутому приложению.

    И сообщает остальным, с какой частотой стоит работать: обновлять
    список загрузок четыре раза в секунду имеет смысл, только когда на
    него смотрят.
    """

    paceChanged = Signal(str)

    def __init__(
        self,
        window: QObject | None = None,
        parent: QObject | None = None,
        trim: Callable[[], bool] | None = None,
    ) -> None:
        super().__init__(parent)
        self._window: QObject | None = None
        self._trim = trim if trim is not None else release_working_set
        self._pace = PACE_ACTIVE

        self._delay = QTimer(self)
        self._delay.setSingleShot(True)
        self._delay.setInterval(_TRIM_DELAY_MS)
        self._delay.timeout.connect(self._release)

        if window is not None:
            self.attach(window)

    def attach(self, window: QObject) -> None:
        """Взять окно под наблюдение.

        Отдельно от создания: разметка читает ``visibleNow`` с первой
        строки, а окно появляется только после её загрузки.
        """
        self._window = window

        # Сцена и устройство отрисовки живут, только пока окно видно.
        for name in ("setPersistentGraphics", "setPersistentSceneGraph"):
            method = getattr(window, name, None)
            if method is None:
                log.debug("Окно не умеет %s — освобождение графики недоступно", name)
                continue
            method(False)

        # Три сигнала на три случая: закрыли, свернули, ушли в другое окно.
        for signal in ("visibleChanged", "visibilityChanged", "activeChanged"):
            source = getattr(window, signal, None)
            if source is not None:
                source.connect(self._reconsider)

    # ------------------------------------------------------------ режим

    @property
    def pace(self) -> str:
        return self._pace

    @Property(bool, notify=paceChanged)
    def visibleNow(self) -> bool:
        """Видно ли окно прямо сейчас — одно правило на всё приложение.

        Разметка берёт его отсюда для анимаций (``Theme.visibleNow``),
        очередь — для частоты снимков (``pace``). Пока правило было
        записано дважды, Python и QML разошлись бы на первом уточнении:
        анимации встали бы, а снимки шли бы четыре раза в секунду.
        """
        return self._pace == PACE_ACTIVE

    def _measure(self) -> str:
        if self._window is None:
            return PACE_ACTIVE
        if not self._window.property("visible"):
            return PACE_OFFSCREEN
        if self._window.property("visibility") in _OFFSCREEN:
            return PACE_OFFSCREEN
        return PACE_ACTIVE if self._window.property("active") else PACE_BACKGROUND

    @Slot()
    def _reconsider(self) -> None:
        pace = self._measure()
        if pace == self._pace:
            return
        self._pace = pace
        self.paceChanged.emit(pace)

        if pace == PACE_OFFSCREEN:
            self._delay.start()
        else:
            # Возврат памяти не должен догнать уже открытое окно.
            self._delay.stop()

    def _release(self) -> None:
        if self._measure() != PACE_OFFSCREEN:
            return
        if self._trim():
            log.info("Окна не видно: память возвращена системе")
