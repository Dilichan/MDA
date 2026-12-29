"""Дочерний процесс с проигрывателем.

Запускается приложением и делает всю работу с mpv у себя. Смысл в том,
чтобы чужой код, который в него влезет, падал здесь: счётчики кадров и
драйверы видеокарты внедряются в процессы, где рисуют графику, и роняют их
обращением к чужой памяти. Приложение при этом остаётся живым и поднимает
проигрыватель заново.

На Windows окно создаёт mpv: передача HWND другого процесса связала бы
очереди сообщений. На Linux дочерний процесс создаёт окно Qt и рисует в
него через render API libmpv; основной процесс отделён от видеодрайвера.

Запуск (сам, руками, не нужно)::

    MDA.exe --player-host stdio <пропуск> <абсолютный путь libmpv>
"""

from __future__ import annotations

import ctypes
import logging
import os
import signal
import sys
from ctypes import wintypes
from pathlib import Path
from typing import Any

from PySide6.QtCore import QCoreApplication, QObject, QRect, Qt, QTimer, Signal
from PySide6.QtGui import QGuiApplication
from PySide6.QtNetwork import QLocalSocket

from mediadl.utils.logging import install_excepthook
from mediadl.watch import player_channel
from mediadl.watch import player_ipc as ipc
from mediadl.watch.linux_window import LinuxOverlayWindow
from mediadl.watch.overlay import (
    MonitorGeometry,
    fits_on_screens,
    full_screen_rect,
    use_win32_monitor_geometry,
)
from mediadl.watch.player import MpvError, MpvPlayer
from mediadl.watch.player_diagnostics import PlayerLogHandler
from mediadl.watch.player_media import MediaClient, MediaError

log = logging.getLogger(__name__)

def _guard_linux_parent() -> bool:
    """Tie the player to its launcher even if Qt or libmpv hangs on exit.

    A lost IPC connection normally lets the child close itself. If native
    teardown blocks, however, a killed GUI cannot run ``PlayerProcess.stop``
    to enforce its deadline. Linux then delivers SIGTERM to this process as
    soon as its *direct* parent exits. Check the parent again after ``prctl``
    to close the race where it disappears during setup.
    """
    if not sys.platform.startswith("linux"):
        return True
    expected_raw = os.environ.pop("MDA_PLAYER_PARENT_PID", "")
    parent = os.getppid()
    if expected_raw:
        try:
            expected = int(expected_raw)
        except ValueError:
            expected = 0
        if expected <= 0 or parent != expected:
            log.error("Родитель проигрывателя завершился до установки защиты")
            return False
    try:
        libc = ctypes.CDLL(None, use_errno=True)
        prctl = libc.prctl
        prctl.argtypes = [ctypes.c_int, ctypes.c_ulong, ctypes.c_ulong,
                          ctypes.c_ulong, ctypes.c_ulong]
        prctl.restype = ctypes.c_int
        # PR_SET_PDEATHSIG = 1. The child is a separate process group, so a
        # group signal from the terminal cannot serve as this safeguard.
        if prctl(1, signal.SIGTERM, 0, 0, 0) != 0:
            log.error("Не удалось связать проигрыватель с родителем: %s",
                      os.strerror(ctypes.get_errno()))
            return False
    except (AttributeError, OSError) as exc:
        log.error("Не удалось связать проигрыватель с родителем: %s", exc)
        return False
    if os.getppid() != parent:
        log.error("Родитель проигрывателя завершился при установке защиты")
        return False
    return True

# Как часто докладывать приложению позицию. Во время воспроизведения пять
# раз в секунду нужны синхронизации комнаты. На паузе достаточно двух, а
# без источника — одного редкого heartbeat: раньше пустой скрытый процесс
# будил оба процесса примерно двенадцать раз в секунду.
STATE_INTERVAL_MS = 200
PAUSED_STATE_INTERVAL_MS = 500
IDLE_STATE_INTERVAL_MS = 2000


def state_interval(*, ready: bool, loading: bool, paused: bool) -> int:
    """Как часто докладывать состояние. Одна таблица на все случаи.

    Раньше три ветки обработчика команд задавали интервал по своим
    укороченным версиям этого правила, а доклад через тик пересчитывал его
    по полной — и на один тик они отвечали по-разному.
    """
    if not ready and not loading:
        return IDLE_STATE_INTERVAL_MS
    if ready and paused:
        return PAUSED_STATE_INTERVAL_MS
    return STATE_INTERVAL_MS


def fit_video_geometry(
    old: dict[str, int], aspect: float, base_width: int,
    area: tuple[int, int, int, int],
) -> dict[str, int]:
    """Подогнать окно к кадру, сохранив выбранный нижний правый угол."""
    left, top, area_width, area_height = area
    max_width = max(240, round(area_width * 0.8))
    max_height = max(135, round(area_height * 0.8))
    width = min(base_width, max_width)
    height = max(1, round(width / aspect))
    if height > max_height:
        height = max_height
        width = max(1, round(height * aspect))
    width = max(240, min(width, area_width))
    height = max(135, min(height, area_height))
    right = old["x"] + old["width"]
    bottom = old["y"] + old["height"]
    return {
        "x": max(left, min(right - width, left + area_width - width)),
        "y": max(top, min(bottom - height, top + area_height - height)),
        "width": width, "height": height,
    }

# Окно mpv появляется не мгновенно — ищем его несколько раз.
WINDOW_SEARCH_INTERVAL_MS = 100
WINDOW_SEARCH_ATTEMPTS = 50

# Опции mpv для окна, которым распоряжаемся мы, а не пользователь.
WINDOW_OPTIONS: dict[str, str] = {
    "force-window": "yes",
    # На Windows окно mpv создаётся свёрнутым и не успевает мигнуть
    # между запуском libmpv и поиском HWND. На Linux Qt создаёт своё
    # скрытое окно, и этот параметр убирается перед запуском libmpv.
    "window-minimized": "yes",
    "border": "no",
    "ontop": "yes",
    # Размером окна распоряжается пользователь, а не файл. Без этих двух
    # опций mpv подгоняет окно под каждое открытое видео и держит его
    # пропорции: оверлей на четверть экрана превращался в узкую полоску
    # под соотношение ролика, а заданный размер применялся лишь частично.
    "auto-window-resize": "no",
    "keepaspect-window": "no",
    "taskbar-progress": "no",
    "title": "MDA — совместный просмотр",
    # Своих горячих клавиш у mpv быть не должно: их обрабатывает приложение.
    "input-default-bindings": "no",
    "input-vo-keyboard": "no",
}

GWL_EXSTYLE = -20
GWL_STYLE = -16
GWL_WNDPROC = -4
WS_EX_TRANSPARENT = 0x00000020
WS_EX_LAYERED = 0x00080000
WS_EX_NOACTIVATE = 0x08000000
LWA_ALPHA = 0x00000002
WS_CAPTION = 0x00C00000
WS_THICKFRAME = 0x00040000
SWP_NOSIZE = 0x0001
SWP_NOMOVE = 0x0002
SWP_NOZORDER = 0x0004
SWP_NOACTIVATE = 0x0010
SWP_FRAMECHANGED = 0x0020
SWP_SHOWWINDOW = 0x0040
SWP_HIDEWINDOW = 0x0080
HWND_TOP = 0
HWND_TOPMOST = -1
WM_WINDOWPOSCHANGING = 0x0046
WM_NCHITTEST = 0x0084
WM_GETMINMAXINFO = 0x0024

# Пользователь тянет край окна. Windows отдаёт будущий прямоугольник и
# позволяет его поправить — этим и держим пропорции кадра.
WM_SIZING = 0x0214

# Человек взялся за окно мышью. Пока идёт этот цикл, окно принадлежит
# ему целиком: возвращать его на место в это время значит драться с рукой.
WM_ENTERSIZEMOVE = 0x0231

# Человек отпустил окно после перетаскивания или изменения размера.
# Windows шлёт это сообщение в конце своего цикла перемещения — того
# самого, который начинается нажатием мыши на окне. Программное
# MoveWindow этого цикла не запускает и такого сообщения не даёт.
WM_EXITSIZEMOVE = 0x0232

# Двойной щелчок по окну. Приходит двумя разными сообщениями: середина
# окна отвечает на проверку попадания «это заголовок», и щелчок по ней
# Windows считает нечистым — WM_NCLBUTTONDBLCLK. По краям, когда окно
# ловит мышь как обычное, приходит WM_LBUTTONDBLCLK.
WM_LBUTTONDBLCLK = 0x0203
WM_NCLBUTTONDBLCLK = 0x00A3

# Нажатие клавиши в окне и код Esc. Из полного экрана выходят им не
# задумываясь — раньше всего остального.
WM_KEYDOWN = 0x0100
VK_ESCAPE = 0x1B
VK_BACK = 0x08
VK_BROWSER_BACK = 0xA6

# Колесо мыши над окном: громкость. В старших шестнадцати битах wparam —
# знаковый шаг, кратный 120.
WM_MOUSEWHEEL = 0x020A

# Класс окна обязан просить у Windows двойные щелчки: без этого бита
# приходят два обычных нажатия, и двойного щелчка не существует.
GCL_STYLE = -26
CS_DBLCLKS = 0x0008

# Какую сторону тянут. Нужны, чтобы двигать именно её: при растягивании за
# левый край подгонять полагается левый, иначе окно уезжает из-под курсора.
WMSZ_LEFT, WMSZ_RIGHT = 1, 2
WMSZ_TOP, WMSZ_TOPLEFT, WMSZ_TOPRIGHT = 3, 4, 5
WMSZ_BOTTOM, WMSZ_BOTTOMLEFT, WMSZ_BOTTOMRIGHT = 6, 7, 8
# Виртуальный экран: все мониторы вместе. Через него и решается, куда
# окну можно расти и не уехало ли оно с глаз долой.
SM_XVIRTUALSCREEN = 76
SM_YVIRTUALSCREEN = 77
SM_CXVIRTUALSCREEN = 78
SM_CYVIRTUALSCREEN = 79
MONITORINFOF_PRIMARY = 1
DPI_AWARENESS_PER_MONITOR_AWARE = 2
DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2 = ctypes.c_void_p(-4)

# Меньше этого окно не бывает: в нём уже ничего не разглядеть. Пределы
# общие с приложением — в player_ipc, чтобы не разойтись по сторонам провода.
MIN_WINDOW_WIDTH = ipc.MIN_WINDOW_WIDTH
MIN_WINDOW_HEIGHT = ipc.MIN_WINDOW_HEIGHT

HTCLIENT = 1
HTCAPTION = 2
HTLEFT = 10
HTRIGHT = 11
HTTOP = 12
HTTOPLEFT = 13
HTTOPRIGHT = 14
HTBOTTOM = 15
HTBOTTOMLEFT = 16
HTBOTTOMRIGHT = 17
RESIZE_BORDER_PX = 8


def wants_full_screen(message: int, click_through: bool) -> bool:
    """Двойной щелчок по окну — «во весь экран и обратно».

    Из полного экрана нужно чем-то выйти: кнопка живёт в окне приложения,
    а его в этот момент закрывает сам плеер. Горячая клавиша есть, но
    двойной щелчок по видео — то, что пробуют первым.

    Сквозное окно мышь не ловит вовсе: щелчок уходит в игру под ним, и
    решать тут нечего.
    """
    return not click_through and message in (WM_LBUTTONDBLCLK, WM_NCLBUTTONDBLCLK)


def wheel_direction(message: int, wparam: int, click_through: bool) -> int:
    """Куда крутят колесо над окном: +1 громче, −1 тише, 0 — не колесо.

    Обещание «колесо мыши над окном меняет громкость» жило в протоколе и
    в контроллере с самого рождения отдельного процесса, а отправителя у
    него не было ни одного дня: mpv свой ввод не разбирает
    (``input-vo-keyboard: no``), и сообщение просто умирало в окне.

    Сквозное окно колесо не ловит — оно уходит в игру под ним.
    """
    if click_through or message != WM_MOUSEWHEEL:
        return 0
    step = ctypes.c_short((int(wparam) >> 16) & 0xFFFF).value
    return 1 if step > 0 else -1 if step < 0 else 0


def wants_out_of_full_screen(
    message: int, key: int, click_through: bool
) -> bool:
    """Esc в окне плеера — «выйти из полного экрана».

    Только выйти: войти в него Esc не должен, иначе клавиша означала бы
    два разных действия в зависимости от того, где окно сейчас.

    Условие то же, что у двойного щелчка: сквозное окно не ловит ни мышь,
    ни клавиши — они уходят в игру под ним.
    """
    return (
        not click_through and message == WM_KEYDOWN
        and key in (VK_ESCAPE, VK_BACK, VK_BROWSER_BACK)
    )


def window_hit_test(
    rect: tuple[int, int, int, int], x: int, y: int, border: int = RESIZE_BORDER_PX
) -> int:
    """Невидимые зоны перемещения/resize у безрамочного окна Windows."""
    left, top, right, bottom = rect
    near_left = x < left + border
    near_right = x >= right - border
    near_top = y < top + border
    near_bottom = y >= bottom - border
    if near_top and near_left:
        return HTTOPLEFT
    if near_top and near_right:
        return HTTOPRIGHT
    if near_bottom and near_left:
        return HTBOTTOMLEFT
    if near_bottom and near_right:
        return HTBOTTOMRIGHT
    if near_left:
        return HTLEFT
    if near_right:
        return HTRIGHT
    if near_top:
        return HTTOP
    if near_bottom:
        return HTBOTTOM
    return HTCAPTION


def user_finished_moving(message: int) -> bool:
    """Человек отпустил окно: место выбрано им, и его надо запомнить.

    Раньше двоих — mpv и человека — различали по времени: полторы секунды
    после открытия файла окном распоряжается mpv, дальше пользователь.
    Крупный файл открывается дольше, и всё, что mpv делал с окном после
    этого срока, приложение считало выбором человека: окно уезжало в угол
    mpv, а приложение запоминало этот угол как желанный.

    Windows отвечает на этот вопрос точно. Перетаскивание и растягивание
    мышью — это цикл сообщений, который кончается ``WM_EXITSIZEMOVE``.
    Программное ``MoveWindow``, которым двигает окно mpv (и мы сами), его
    не порождает.
    """
    return message == WM_EXITSIZEMOVE


def user_started_moving(message: int) -> bool:
    """Человек взялся за окно мышью — до тех пор оно его."""
    return message == WM_ENTERSIZEMOVE


def out_of_place(
    actual: tuple[int, int, int, int], wanted: tuple[int, int, int, int]
) -> bool:
    """Окно стоит не там, куда его поставило приложение."""
    return bool(wanted) and all(value is not None for value in wanted) and actual != wanted


def should_keep_in_place(
    actual: tuple[int, int, int, int],
    wanted: tuple[int, int, int, int],
    *,
    user_moving: bool,
) -> bool:
    """Возвращать ли окно туда, куда его поставило приложение.

    Пока человек держит окно мышью — нет: проверка идёт четыре раза в
    секунду и вырывала бы окно из-под руки.
    """
    return not user_moving and out_of_place(actual, wanted)


# Куда ставится окно, которое mpv показал, пока приложение держит его
# скрытым: туда же Windows убирает свёрнутые окна. Ни на одном мониторе его
# не видно, а для mpv оно видимо.
PARKING_SPOT = (-32000, -32000)


def keep_out_of_sight(
    flags: int, x: int, y: int, *, wanted: bool, shown: bool, iconic: bool
) -> tuple[int, int, int]:
    """Не дать mpv показать человеку окно, которое приложение спрятало.

    mpv поднимает свой HWND при готовности первого кадра и при каждом
    пересоздании вывода. Приложение об этом не знает, а человек видит, как
    плеер сам выскакивает поверх игры. Windows разрешает поправить
    ``WINDOWPOS`` до применения — правим, но **показ не запрещаем**.

    Запрещал прежний сторож, и это роняло проигрыватель. mpv после показа
    проверяет, видно ли окно, и, не видя, показывает снова и вызывает
    себя же — «ещё один принудительный ресайз» (``window_resize`` в
    ``video/out/w32_common.c``). Запрещённый показ делал круг вечным: около
    семи тысяч вложенных вызовов, конец стека потока окна и ``0xC0000005``
    в USER32.dll — все дампы 2–5 октября 2026.

    Поэтому окно, которое станет или останется видимым, пока его не хотят
    (``wanted``), ставится на стоянку за экранами. Скрыть его по-настоящему
    — дело явного ``SW_HIDE`` (``_set_visible``, ``_hide_if_not_wanted``).
    Свёрнутое окно и так за экранами, скрываемое — и так не видно.

    Возвращает (флаги, x, y) для ``WINDOWPOS``.
    """
    becomes_visible = bool(flags & SWP_SHOWWINDOW) or (shown and not flags & SWP_HIDEWINDOW)
    if wanted or iconic or not becomes_visible:
        return int(flags), int(x), int(y)
    return int(flags) & ~SWP_NOMOVE, *PARKING_SPOT


class _MinMaxInfo(ctypes.Structure):
    """MINMAXINFO: пределы размера окна, которые спрашивает Windows."""

    _fields_ = [
        ("ptReserved", wintypes.POINT),
        ("ptMaxSize", wintypes.POINT),
        ("ptMaxPosition", wintypes.POINT),
        ("ptMinTrackSize", wintypes.POINT),
        ("ptMaxTrackSize", wintypes.POINT),
    ]


class _WindowPos(ctypes.Structure):
    """WINDOWPOS: будущие положение, размер и видимость окна."""

    _fields_ = [
        ("hwnd", wintypes.HWND),
        ("hwndInsertAfter", wintypes.HWND),
        ("x", ctypes.c_int),
        ("y", ctypes.c_int),
        ("cx", ctypes.c_int),
        ("cy", ctypes.c_int),
        ("flags", wintypes.UINT),
    ]


class _MonitorInfo(ctypes.Structure):
    _fields_ = [
        ("size", wintypes.DWORD),
        ("bounds", wintypes.RECT),
        ("work_area", wintypes.RECT),
        ("flags", wintypes.DWORD),
    ]


def _enable_per_monitor_dpi() -> bool:
    """Keep coordinates in physical pixels on the Qt and mpv threads."""
    user32 = ctypes.windll.user32
    set_awareness = user32.SetProcessDpiAwarenessContext
    set_awareness.argtypes = [ctypes.c_void_p]
    set_awareness.restype = wintypes.BOOL
    if set_awareness(DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2):
        return True

    # A process manifest can already have established DPI awareness.
    thread_context = user32.GetThreadDpiAwarenessContext
    thread_context.argtypes = []
    thread_context.restype = ctypes.c_void_p
    get_awareness = user32.GetAwarenessFromDpiAwarenessContext
    get_awareness.argtypes = [ctypes.c_void_p]
    get_awareness.restype = ctypes.c_int
    return get_awareness(thread_context()) == DPI_AWARENESS_PER_MONITOR_AWARE


def _win32_monitor_layout() -> list[MonitorGeometry]:
    """Read the desktop layout, including taskbar insets and negative origins."""
    user32 = ctypes.windll.user32
    get_info = user32.GetMonitorInfoW
    get_info.argtypes = [wintypes.HANDLE, ctypes.POINTER(_MonitorInfo)]
    get_info.restype = wintypes.BOOL
    callback_type = ctypes.WINFUNCTYPE(
        wintypes.BOOL, wintypes.HANDLE, wintypes.HDC, ctypes.POINTER(wintypes.RECT), wintypes.LPARAM,
    )
    monitors: list[MonitorGeometry] = []

    def rectangle(rect: wintypes.RECT) -> QRect:
        return QRect(rect.left, rect.top, rect.right - rect.left, rect.bottom - rect.top)

    @callback_type
    def collect(handle, _dc, _rect, _data):
        info = _MonitorInfo()
        info.size = ctypes.sizeof(info)
        if get_info(handle, ctypes.byref(info)):
            monitors.append(MonitorGeometry(
                rectangle(info.bounds),
                rectangle(info.work_area),
                bool(info.flags & MONITORINFOF_PRIMARY),
            ))
        return True

    enumerate_monitors = user32.EnumDisplayMonitors
    enumerate_monitors.argtypes = [wintypes.HDC, ctypes.POINTER(wintypes.RECT), callback_type, wintypes.LPARAM]
    enumerate_monitors.restype = wintypes.BOOL
    return monitors if enumerate_monitors(None, None, collect, 0) else []


def virtual_screen() -> tuple[int, int, int, int]:
    """Прямоугольник всех мониторов вместе: (x, y, ширина, высота)."""
    if sys.platform != "win32":
        return (0, 0, 1920, 1080)
    metrics = ctypes.windll.user32.GetSystemMetrics
    return (
        int(metrics(SM_XVIRTUALSCREEN)),
        int(metrics(SM_YVIRTUALSCREEN)),
        max(1, int(metrics(SM_CXVIRTUALSCREEN))),
        max(1, int(metrics(SM_CYVIRTUALSCREEN))),
    )


class _WindowPlacement(ctypes.Structure):
    """`WINDOWPLACEMENT`: место окна, включая то, куда оно развернётся."""

    _fields_ = (
        ("length", wintypes.UINT),
        ("flags", wintypes.UINT),
        ("showCmd", wintypes.UINT),
        ("ptMinPosition", wintypes.POINT),
        ("ptMaxPosition", wintypes.POINT),
        ("rcNormalPosition", wintypes.RECT),
    )


def window_place(handle: int) -> tuple[int, int, int, int] | None:
    """Где окно стоит сейчас: (x, y, ширина, высота). Пусто — не спросить.

    У **свёрнутого** окна `GetWindowRect` отдаёт (-32000, -32000) и
    служебный размер 160×28. Это не «за экраном» — это «свёрнуто», и
    настоящее место Windows хранит отдельно, в `rcNormalPosition`.

    Мимо этого не пройти: окно mpv создаётся свёрнутым, чтобы не мигнуть
    поверх игры. Проверка «не потерялось ли окно» спрашивала место до
    разворачивания, принимала служебный размер за выбор человека, ставила
    окно по центру и записывала этот размер в настройки. У человека
    каждый запуск начинался с окна 240×135 — нижнего предела приложения.
    """
    if sys.platform != "win32" or not handle:
        return None

    user32 = ctypes.windll.user32
    if not user32.IsIconic(wintypes.HWND(handle)):
        rect = wintypes.RECT()
        if not user32.GetWindowRect(wintypes.HWND(handle), ctypes.byref(rect)):
            return None
        return (rect.left, rect.top, rect.right - rect.left, rect.bottom - rect.top)

    placement = _WindowPlacement()
    placement.length = ctypes.sizeof(_WindowPlacement)
    if not user32.GetWindowPlacement(wintypes.HWND(handle), ctypes.byref(placement)):
        return None
    normal = placement.rcNormalPosition
    return (
        normal.left,
        normal.top,
        normal.right - normal.left,
        normal.bottom - normal.top,
    )


def on_screen(
    window: tuple[int, int, int, int], screen: tuple[int, int, int, int]
) -> bool:
    """Видно ли окно хоть краем. На входе (x, y, ширина, высота).

    Часть окна за краем — обычное дело; целиком за краем — потерянное
    окно, и вернуть его человеку нечем: «Показать» показывает там же,
    где оно и было.
    """
    x, y, width, height = window
    left, top, screen_width, screen_height = screen
    # Полоса, за которую окно должно заходить, чтобы его можно было
    # поймать мышью. Совсем впритык мало: у безрамочного окна края и есть
    # зоны перетаскивания.
    margin = 80
    return (
        x + width > left + margin
        and x < left + screen_width - margin
        and y + height > top + margin
        and y < top + screen_height - margin
    )


def bring_onto_screen(
    window: tuple[int, int, int, int], screen: tuple[int, int, int, int]
) -> tuple[int, int, int, int]:
    """Поставить окно посередине экрана, сохранив размер."""
    _x, _y, width, height = window
    left, top, screen_width, screen_height = screen
    width = min(width, screen_width)
    height = min(height, screen_height)
    return (
        left + max(0, (screen_width - width) // 2),
        top + max(0, (screen_height - height) // 2),
        width,
        height,
    )


def find_own_window() -> int:
    """Дескриптор окна mpv среди окон этого процесса."""
    if sys.platform != "win32":
        return 0

    user32 = ctypes.windll.user32
    kernel32 = ctypes.windll.kernel32
    own_pid = kernel32.GetCurrentProcessId()
    found: list[int] = []

    callback_type = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

    def visit(handle: int, _param: int) -> bool:
        pid = wintypes.DWORD()
        user32.GetWindowThreadProcessId(handle, ctypes.byref(pid))
        if pid.value == own_pid and user32.IsWindowVisible(handle):
            found.append(int(handle))
            return False
        return True

    user32.EnumWindows(callback_type(visit), 0)
    return found[0] if found else 0


def apply_window_style(handle: int, *, click_through: bool, opacity: float) -> None:
    """Сквозные клики и прозрачность — средствами Windows.

    mpv умеет держать окно поверх других и убирать рамку, но пропускать
    клики насквозь и менять прозрачность — нет.
    """
    if sys.platform != "win32" or not handle:
        return

    user32 = ctypes.windll.user32
    user32.GetWindowLongW.restype = ctypes.c_long
    user32.GetWindowLongW.argtypes = [wintypes.HWND, ctypes.c_int]
    user32.SetWindowLongW.restype = ctypes.c_long
    user32.SetWindowLongW.argtypes = [wintypes.HWND, ctypes.c_int, ctypes.c_long]

    style = user32.GetWindowLongW(wintypes.HWND(handle), GWL_EXSTYLE)
    style |= WS_EX_LAYERED

    if click_through:
        style |= WS_EX_TRANSPARENT | WS_EX_NOACTIVATE
    else:
        style &= ~WS_EX_TRANSPARENT
        style &= ~WS_EX_NOACTIVATE

    user32.SetWindowLongW(wintypes.HWND(handle), GWL_EXSTYLE, ctypes.c_long(style))

    alpha = max(0, min(255, int(opacity * 255)))
    user32.SetLayeredWindowAttributes(wintypes.HWND(handle), 0, alpha, LWA_ALPHA)


def fit_to_aspect(
    rect: tuple[int, int, int, int], edge: int, aspect: float
) -> tuple[int, int, int, int]:
    """Подогнать растягиваемый прямоугольник под соотношение сторон кадра.

    Возвращает ``(left, top, right, bottom)``. ``aspect`` — ширина, делённая
    на высоту; ноль или отрицательное значение оставляет прямоугольник как
    есть (размер кадра ещё неизвестен).

    Без этого окно жило своей жизнью, а кадр — своей: mpv вписывал картинку
    внутрь и добивал разницу чёрными полосами. Пользователю приходилось
    подгонять окно под ролик на глаз, и после каждой смены ролика заново.

    Двигается та сторона, которую тянут. За угол правится высота: так
    указатель остаётся на углу, а окно не прыгает.
    """
    left, top, right, bottom = rect
    if aspect <= 0:
        return rect

    width = max(1, right - left)
    height = max(1, bottom - top)

    if edge in (WMSZ_LEFT, WMSZ_RIGHT):
        # Тянут по горизонтали — высоту считаем от ширины.
        bottom = top + max(1, round(width / aspect))
    elif edge in (WMSZ_TOP, WMSZ_BOTTOM):
        # Тянут по вертикали — ширину считаем от высоты.
        right = left + max(1, round(height * aspect))
    else:
        wanted = max(1, round(width / aspect))
        if edge in (WMSZ_TOPLEFT, WMSZ_TOPRIGHT):
            top = bottom - wanted
        else:
            bottom = top + wanted

    return left, top, right, bottom


def wmsz_for_edges(edges: Qt.Edge) -> int:
    """Тянутые края окна Qt в код края ``WM_SIZING`` для ``fit_to_aspect``."""
    left = bool(edges & Qt.Edge.LeftEdge)
    right = bool(edges & Qt.Edge.RightEdge)
    if edges & Qt.Edge.TopEdge:
        return WMSZ_TOPLEFT if left else WMSZ_TOPRIGHT if right else WMSZ_TOP
    if edges & Qt.Edge.BottomEdge:
        return WMSZ_BOTTOMLEFT if left else WMSZ_BOTTOMRIGHT if right else WMSZ_BOTTOM
    return WMSZ_LEFT if left else WMSZ_RIGHT if right else 0


def apply_borderless_resize_style(handle: int) -> None:
    """Оставить системный resize-механизм, не возвращая заголовок."""
    if sys.platform != "win32" or not handle:
        return
    user32 = ctypes.windll.user32
    style = user32.GetWindowLongW(wintypes.HWND(handle), GWL_STYLE)
    style = (style | WS_THICKFRAME) & ~WS_CAPTION
    user32.SetWindowLongW(wintypes.HWND(handle), GWL_STYLE, style)
    user32.SetWindowPos(
        wintypes.HWND(handle),
        0,
        0,
        0,
        0,
        SWP_NOMOVE | SWP_NOSIZE | SWP_NOZORDER | SWP_NOACTIVATE | SWP_FRAMECHANGED,
    )


class PlayerHost(QObject):
    """Выполняет команды приложения и докладывает состояние."""

    # Мост из потока окна. Обработчик окна mpv исполняется в потоке mpv,
    # а сокет и таймеры живут в потоке Qt. Сигнал — единственный
    # разрешённый переход между ними: Qt перевозит его своей очередью
    # событий. Всё остальное из чужого потока молча не работает:
    # QTimer.singleShot без цикла событий не срабатывает вовсе, а запись
    # в QLocalSocket не уходит и портит буфер. Ровно так окно возвращалось
    # на старое место после перетаскивания, а двойной щелчок и Esc
    # не доходили до приложения.
    _userMovedWindow = Signal()
    _fullScreenAsked = Signal()
    _leaveFullScreenAsked = Signal()
    _wheelTurned = Signal(int)

    def __init__(self, channel: int, token: str, parent: QObject | None = None,
                 *, media_client: MediaClient | None = None, library_path: Path | None = None) -> None:
        super().__init__(parent)
        self._media_client = media_client
        self._library_path = library_path

        self._token = token
        self._buffer = b""
        self._player: MpvPlayer | None = None
        self._linux_window: LinuxOverlayWindow | None = None
        self._window = 0
        self._visible = False
        self._click_through = True
        self._opacity = 0.9
        self._attempts = 0
        self._geometry: dict[str, int] = {}
        self._auto_size_enabled = False
        self._auto_base_width = 960
        self._fitted_aspect = 0.0
        # Соотношение сторон кадра. Обновляется опросом состояния, читается
        # обработчиком окна: спрашивать mpv из потока сообщений нельзя.
        self._aspect = 0.0
        self._original_wndproc = 0
        self._wndproc_callback: Any = None
        # Номер последней применённой команды приложения.
        self._applied = 0
        self._load_number = 0
        self._last_logged_speed: float | None = None
        # Человек держит окно мышью: место в это время не наше.
        self._user_moving = False

        self._userMovedWindow.connect(self._on_user_moved_window)
        self._fullScreenAsked.connect(self._on_full_screen_asked)
        self._leaveFullScreenAsked.connect(self._on_leave_full_screen_asked)
        self._wheelTurned.connect(self._on_wheel_turned)

        self._socket = QLocalSocket(self)
        self._socket.setReadBufferSize(ipc.MAX_SOCKET_BYTES)
        self._read_budget = ipc.ReadBudget()
        self._read_timer = QTimer(self)
        self._read_timer.setSingleShot(True)
        self._read_timer.timeout.connect(self._on_ready_read)
        self._socket.readyRead.connect(self._on_ready_read)
        self._socket.disconnected.connect(self._on_disconnected)

        self._state_timer = QTimer(self)
        self._state_timer.setInterval(STATE_INTERVAL_MS)
        self._state_timer.timeout.connect(self._send_state)

        self._window_timer = QTimer(self)
        self._window_timer.setInterval(WINDOW_SEARCH_INTERVAL_MS)
        self._window_timer.timeout.connect(self._look_for_window)

        # Канал уже соединён родителем: подключаться некуда и ждать нечего.
        # Не принят — сразу уходим, окно без связи пользователь не закроет.
        if not self._socket.setSocketDescriptor(channel):
            raise OSError("Канал приложения не принят")
        QTimer.singleShot(0, self._on_connected)

    # ------------------------------------------------------------ связь

    def _on_connected(self) -> None:
        self._send(ipc.HELLO, token=self._token)

        try:
            options = WINDOW_OPTIONS.copy()
            window_id: int | None = None
            application = QCoreApplication.instance()
            platform = application.platformName() if isinstance(application, QGuiApplication) else ""
            if sys.platform.startswith("linux") and platform != "xcb":
                raise RuntimeError(
                    "Окно проигрывателя требует доступный X11/XWayland (Qt xcb)"
                )
            if sys.platform.startswith("linux") and platform == "xcb":
                window = LinuxOverlayWindow(
                    WINDOW_OPTIONS["title"], render=True,
                    fit_resize=lambda rect, edges: fit_to_aspect(
                        rect, wmsz_for_edges(edges), self._video_aspect()
                    ),
                )
                self._linux_window = window
                self._window = int(window.winId())
                window.userGeometryChanged.connect(self._capture_linux_geometry)
                window.geometrySettled.connect(self._on_user_moved_window)
                window.fullScreenAsked.connect(self._on_full_screen_asked)
                window.leaveFullScreenAsked.connect(self._on_leave_full_screen_asked)
                window.wheelTurned.connect(self._on_wheel_turned)
                window.renderFailed.connect(self._on_render_failed)
                self._restyle()
                options.pop("window-minimized", None)
                options.pop("force-window", None)
                # Поставляемая libmpv не имеет X11-контекста. Render API
                # рисует в Qt XWayland-окно, которым можно управлять целиком.
                options["vo"] = "libmpv"
            self._player = MpvPlayer(
                window_id, self, media_client=self._media_client,
                library_path=self._library_path, **options,
            )
            if platform == "xcb" and self._linux_window is not None:
                handle = self._player._mpv._handle
                if handle is None:
                    raise MpvError("libmpv закрылась до создания окна")
                self._linux_window.attach_player(
                    self._player._mpv._library, handle,
                )
        except (MpvError, OSError, RuntimeError) as exc:
            log.error("Проигрыватель не запустился: %s", exc)
            if self._linux_window is not None:
                self._linux_window.detach_player()
            if self._player is not None:
                self._player.shutdown()
                self._player = None
            if self._linux_window is not None:
                self._linux_window.shutdown()
                self._linux_window = None
            self._send(ipc.FAILED, message=str(exc))
            QCoreApplication.exit(0)
            return

        self._player.failed.connect(
            lambda message: self._send(
                ipc.FAILED, message=message, **{ipc.LOAD_NUMBER: self._load_number}
            )
        )
        self._player.chaptersChanged.connect(self._send_chapters)

        if self._linux_window is None:
            self._window_timer.start()
        self._state_timer.start()
        self._send(ipc.READY, window=self._window)

    def _on_render_failed(self, message: str) -> None:
        log.error("Вывод кадра остановлен: %s", message)
        self._send(ipc.FAILED, message=message, **{ipc.LOAD_NUMBER: self._load_number})
        QCoreApplication.exit(0)

    def _on_disconnected(self) -> None:
        """Приложение закрылось — закрываться и нам, окно не должно остаться."""
        self._read_timer.stop()
        log.info("Приложение отключилось, завершаюсь")
        # На живом XWayland обработчик вернулся после quit(), но app.exec()
        # продолжал жить без aboutToQuit. Этот слот выполняется в GUI-потоке,
        # поэтому exit() может прервать цикл непосредственно.
        QCoreApplication.exit(0)

    def _on_ready_read(self) -> None:
        chunk = bytes(self._socket.read(ipc.MAX_READ_BYTES).data())
        if not self._read_budget.admit(chunk):
            log.warning("Приложение превысило частоту входящего IPC")
            self._socket.abort()
            return
        messages, self._buffer, broken = ipc.read_messages(self._buffer, chunk, sender="приложение")
        if broken:
            self._socket.abort()
            return
        for message in messages:
            if self._socket.state() != QLocalSocket.LocalSocketState.ConnectedState:
                break
            self._handle(message)
        if self._socket.bytesAvailable() and not self._read_timer.isActive():
            self._read_timer.start(0)

    def _send(self, kind: str, **fields: Any) -> None:
        if self._socket.state() == QLocalSocket.LocalSocketState.ConnectedState:
            line = ipc.encode_line(kind, **fields)
            if (self._socket.bytesToWrite() + len(line) > ipc.MAX_PENDING_BYTES
                    or self._socket.write(line) != len(line)):
                log.warning("Буфер ответов проигрывателя переполнен; закрываю связь")
                self._socket.abort()

    # ------------------------------------------------------------ команды

    def _handle(self, message: dict[str, Any]) -> None:
        # Номер команды возвращается в каждом докладе: по нему приложение
        # видит, знает ли доклад о том, чем оно только что распорядилось.
        number = int(ipc.clean_number(message.get(ipc.COMMAND_NUMBER), 0))
        if number > self._applied:
            self._applied = number
        kind = message.get("t")
        player = self._player

        if kind == ipc.QUIT:
            # На XWayland quit() мог вернуться, не завершив app.exec().
            # Родитель ждёт завершения перед закрытием сокета; обработчик
            # разрыва, где уже стоит exit(), тогда никогда не срабатывает.
            QCoreApplication.exit(0)
            return

        if player is None:
            return

        if kind == ipc.LOAD:
            self._load_number = number
            if self._media_client is not None:
                try:
                    self._media_client.configure(message.get("sources", []))
                except MediaError:
                    self._send(ipc.FAILED, message="Недопустимый источник видео", **{ipc.LOAD_NUMBER: number})
                    return
            # Формат нового ролика может отличаться от предыдущего.
            # Linux сохраняет ручной прямоугольник; Windows сохраняет место
            # и ширину, а высоту подгоняет по готовым параметрам нового кадра.
            # Полный экран в обоих случаях остаётся полным.
            if self._auto_size_enabled and not self._geometry_is_full_screen():
                self._auto_base_width = self._geometry.get("width", self._auto_base_width)
            self._fitted_aspect = 0.0
            player.load(
                str(message.get("url") or ""),
                str(message.get("audio") or ""),
                ipc.clean_number(message.get("start")),
                subtitles=message.get("subtitles", []),
            )
            # Открывая файл, mpv распоряжается окном по-своему: показывает
            # его и подгоняет размер под видео. Возвращаем то, что решило
            # приложение, — и сразу, и когда появится первый кадр. Дальше
            # за местом следит опрос состояния, и ждать чего-то полторы
            # секунды больше не нужно.
            for delay in (0, 250, 500, 1000):
                QTimer.singleShot(delay, self._restore_window_state)
            # Частоту докладов решает state_interval при ближайшем докладе;
            # здесь только убеждаемся, что таймер идёт.
            self._state_timer.start()
        elif kind == ipc.UNLOAD:
            self._load_number = 0
            player.unload()
            self._state_timer.start()
        elif kind == ipc.PAUSE:
            player.set_paused(bool(message.get("paused", True)))
        elif kind == ipc.SEEK:
            player.seek(
                ipc.clean_number(message.get("position")),
                exact=bool(message.get("exact")),
            )
        elif kind == ipc.SPEED:
            player.set_speed(ipc.clean_number(message.get("speed"), 1.0))
        elif kind == ipc.LOG_LEVEL:
            level = "DEBUG" if message.get("level") == "DEBUG" else "INFO"
            logging.getLogger().setLevel(getattr(logging, level))
            log.info("Уровень журнала проигрывателя: %s", level)
        elif kind == ipc.VOLUME:
            player.set_volume(int(ipc.clean_number(message.get("volume"), 60)))
        elif kind == ipc.SUBTITLES:
            player.set_subtitle_track(ipc.track_from_wire(message.get("track")))
        elif kind == ipc.AUDIO_TRACK:
            player.set_audio_track(ipc.track_from_wire(message.get("track")))
        elif kind == ipc.AUDIO_DEVICE:
            player.set_audio_device(str(message.get("device") or ""))
        elif kind == ipc.LIST_AUDIO:
            self._send(ipc.AUDIO_LIST, devices=player.audio_devices())
        elif kind == ipc.GEOMETRY:
            self._apply_geometry(message)
            if sys.platform == "win32" and player.ready:
                self._fit_windows_video()
        elif kind == ipc.CLICKS:
            self._click_through = bool(message.get("click_through", True))
            self._restyle()
        elif kind == ipc.OPACITY:
            self._opacity = ipc.clean_number(message.get("opacity"), 0.9)
            self._restyle()
        elif kind == ipc.VISIBLE:
            self._visible = bool(message.get("visible", True))
            # Пока окно было спрятано, mpv мог подогнать его размер под видео.
            # Показываем там же и таким же, каким пользователь его оставил.
            self._restore_window_state()

    def _apply_geometry(self, message: dict[str, Any]) -> None:
        if self._player is None:
            return

        x, y, width, height = geometry = ipc.clean_geometry(message)
        self._geometry = geometry.fields()
        if "auto_size" in message:
            self._auto_size_enabled = bool(message["auto_size"])
            if self._auto_size_enabled:
                self._auto_base_width = width
                self._fitted_aspect = 0.0

        if self._linux_window is not None:
            self._linux_window.set_requested_geometry(x, y, width, height)
        elif sys.platform == "win32" and self._window:
            ctypes.windll.user32.MoveWindow(
                wintypes.HWND(self._window), x, y, width, height, True
            )
        else:
            self._player.set_geometry_option(f"{width}x{height}+{x}+{y}")

    def _set_visible(self, visible: bool) -> None:
        self._visible = bool(visible)
        if self._linux_window is not None:
            self._linux_window.setVisible(self._visible)
            self._linux_window.sync_video_input()
            return
        if sys.platform != "win32" or not self._window:
            return

        user32 = ctypes.windll.user32
        if self._visible:
            window = self._window_rect()
            if self._geometry and window is not None and window[:2] == PARKING_SPOT:
                # Окно стоит там, куда его убрал сторож (``keep_out_of_sight``):
                # возвращаем на место, которое выбрал человек, а не на
                # середину экрана, куда вернул бы ``_return_to_screen``.
                self._apply_geometry(self._geometry)
            self._return_to_screen()
        # 4 = SW_SHOWNOACTIVATE (восстановить, не забирая фокус), 0 = SW_HIDE.
        handle = wintypes.HWND(self._window)
        user32.ShowWindow(handle, 4 if self._visible else 0)
        if not self._visible:
            return

        # Окно mpv создаётся свёрнутым, чтобы не мигнуть поверх игры раньше
        # времени. Windows разворачивает свёрнутое окно там, где ему удобно,
        # и «поверх всех», выставленное при создании, теряется: окно уезжает
        # под игру, и поднять его можно было только переключением на него.
        # Сначала закрепляем слой topmost, затем поднимаем окно внутри него.
        # При Qt offscreen одного HWND_TOPMOST может не хватить, если в
        # этом слое уже есть окно, например панель задач.
        flags = SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE
        if user32.SetWindowPos(handle, wintypes.HWND(HWND_TOPMOST), 0, 0, 0, 0, flags):
            user32.SetWindowPos(handle, wintypes.HWND(HWND_TOP), 0, 0, 0, 0, flags)

    def _return_to_screen(self) -> None:
        """Если окна не видно ни на одном мониторе — вернуть его на экран.

        Так оно и терялось: человек отключил второй монитор или окно
        уехало за край, «Показать окно» честно показывало его там же, и
        достать его удавалось только «свернуть всё / развернуть всё».
        """
        if sys.platform != "win32":
            return
        window = self._window_rect()
        if window is None:
            return
        screen = virtual_screen()
        if on_screen(window, screen):
            return

        x, y, width, height = bring_onto_screen(window, screen)
        log.info("Окно плеера было за экраном — возвращаю на видное место")
        ctypes.windll.user32.MoveWindow(
            wintypes.HWND(self._window), x, y, width, height, True
        )
        self._geometry = {"x": x, "y": y, "width": width, "height": height}

    def _video_aspect(self) -> float:
        """Соотношение сторон кадра, каким его запомнил обычный опрос.

        Спрашивать mpv отсюда нельзя. Это значение читает обработчик окна,
        а он работает в потоке сообщений Windows — том самом, которого
        libmpv ждёт, пока рисует кадр. Синхронный вопрос из него сцеплял
        оба потока намертво: окно переставало отвечать при первом же
        растягивании, сторож замечал молчание и убивал проигрыватель.
        """
        return self._aspect

    def _refresh_aspect(self) -> None:
        """Обновить размер кадра. Зовётся из обычного цикла, не из окна.

        Берём ``dwidth``/``dheight``: это размер уже после поворота и
        коррекции пикселей, то есть ровно то, что видно на экране.
        """
        player = self._player
        if player is None or not player._mpv.alive:
            return

        width = player._mpv.integer("dwidth")
        height = player._mpv.integer("dheight")
        if width > 0 and height > 0:
            self._aspect = width / height
            if player.ready:
                self._fit_linux_video()
                if sys.platform == "win32":
                    self._fit_windows_video()

    def _geometry_is_full_screen(self) -> bool:
        if not self._geometry:
            return False
        rect = QRect(
            self._geometry["x"], self._geometry["y"],
            self._geometry["width"], self._geometry["height"],
        )
        if self._linux_window is not None:
            screen = self._linux_window.screen()
            whole = screen.geometry() if screen is not None else QRect()
        elif sys.platform == "win32":
            whole = full_screen_rect(rect)
        else:
            return False
        return all(
            abs(a - b) <= 2
            for a, b in zip(
                (rect.x(), rect.y(), rect.width(), rect.height()),
                (whole.x(), whole.y(), whole.width(), whole.height()),
                strict=True,
            )
        )

    def _fit_linux_video(self) -> None:
        window = self._linux_window
        if (
            window is None or not self._auto_size_enabled or not self._geometry
            or self._geometry_is_full_screen()
            or abs(self._aspect - self._fitted_aspect) < 0.01
        ):
            return
        screen = window.screen()
        if screen is None:
            return
        area = screen.availableGeometry()
        wanted = fit_video_geometry(
            self._geometry, self._aspect, self._auto_base_width,
            (area.x(), area.y(), area.width(), area.height()),
        )
        self._fitted_aspect = self._aspect
        if wanted != self._geometry:
            self._geometry = wanted
            window.set_requested_geometry(
                wanted["x"], wanted["y"], wanted["width"], wanted["height"]
            )
            log.info("Окно Linux подогнано под кадр %.3f: %s", self._aspect, wanted)

    def _fit_windows_video(self) -> None:
        if (
            sys.platform != "win32" or not self._window or not self._geometry
            or self._user_moving or self._aspect <= 0
            or self._geometry_is_full_screen()
        ):
            return
        rect = QRect(
            self._geometry["x"], self._geometry["y"],
            self._geometry["width"], self._geometry["height"],
        )
        whole = full_screen_rect(rect)
        # Сохранённое место не выключает формат кадра. Берём текущую ширину,
        # не factory width и не 80% экрана; уменьшаем только если новый кадр
        # не помещается. Сравниваем итоговый rect, а не только aspect: выход
        # из fullscreen может вернуть старую высоту при том же aspect.
        width = rect.width()
        height = max(1, round(width / self._aspect))
        if not fits_on_screens(QRect(rect.x(), rect.y(), width, height)):
            # Широкое окно может законно занимать несколько мониторов.
            # Ограничение одного экрана нужно только для формы, которой
            # действительно не хватает места в подключённой раскладке.
            width = min(width, whole.width())
            height = max(1, round(width / self._aspect))
            if height > whole.height():
                height = whole.height()
                width = max(1, round(height * self._aspect))
        wanted = ipc.clean_geometry({"width": width, "height": height}).fields()
        self._fitted_aspect = self._aspect
        if (wanted["width"], wanted["height"]) == (rect.width(), rect.height()):
            # Движение окна не является сменой формата. Если кадр уже
            # помещается, его положение выбрал человек, в том числе на
            # стыке мониторов. Иначе каждый STATE/конец жеста отбрасывал
            # окно обратно внутрь одного экрана, не давая перенести его.
            return
        wanted["x"], wanted["y"] = rect.x(), rect.y()
        if not fits_on_screens(QRect(
            rect.x(), rect.y(), wanted["width"], wanted["height"]
        )):
            wanted["x"] = max(whole.x(), min(rect.x(), whole.right() + 1 - wanted["width"]))
            wanted["y"] = max(whole.y(), min(rect.y(), whole.bottom() + 1 - wanted["height"]))
        if wanted != self._geometry:
            self._apply_geometry(wanted)
            log.info("Окно Windows подогнано под кадр %.3f: %s", self._aspect, wanted)

    def _restore_window_state(self) -> None:
        """Вернуть окну то, что решило приложение: место и видимость."""
        if self._user_moving:
            # Окно в руке человека: отложенные после LOAD возвраты не
            # должны вырывать его. Место доедет обычной слежкой, когда
            # рука отпустит.
            return
        if self._geometry:
            self._apply_geometry(self._geometry)
        self._set_visible(self._visible)

    def _hide_if_not_wanted(self) -> None:
        """Сторож против окна, которое mpv показал по своему усмотрению.

        Окно возникает не только при открытии файла: mpv поднимает его и
        когда готов первый кадр, и когда пересоздаёт вывод. Приложение об
        этом не знает, а пользователь видит, как плеер сам выскакивает
        поверх всего — например, сразу при входе в комнату.

        Обратной проверки нет намеренно: если окно показать просили, оно
        принадлежит пользователю, и спорить с ним о размере и положении
        мы не будем.
        """
        if sys.platform != "win32" or not self._window or self._visible:
            return
        user32 = ctypes.windll.user32
        if user32.IsWindowVisible(wintypes.HWND(self._window)):
            user32.ShowWindow(wintypes.HWND(self._window), 0)  # SW_HIDE

    def _restyle(self) -> None:
        if self._linux_window is not None:
            self._linux_window.set_click_through(self._click_through)
            self._linux_window.set_alpha(self._opacity)
            return
        apply_window_style(
            self._window, click_through=self._click_through, opacity=self._opacity
        )

    # ------------------------------------------------------------ окно

    def _look_for_window(self) -> None:
        self._attempts += 1
        handle = find_own_window()

        if handle:
            self._window = handle
            self._window_timer.stop()
            apply_borderless_resize_style(handle)
            self._install_window_hit_test()
            self._restyle()
            if self._geometry:
                self._apply_geometry(self._geometry)
            self._set_visible(self._visible)
            log.info("Окно проигрывателя готово: %s", handle)
            self._send(ipc.READY, window=handle)
        elif self._attempts >= WINDOW_SEARCH_ATTEMPTS:
            self._window_timer.stop()
            log.warning("Окно проигрывателя не найдено")

    def shutdown(self) -> None:
        self._read_timer.stop()
        self._state_timer.stop()
        self._window_timer.stop()
        if self._media_client is not None:
            self._media_client.close()
        self._restore_window_hit_test()
        if self._linux_window is not None:
            self._linux_window.detach_player()
        if self._player is not None:
            self._player.shutdown()
            self._player = None
        if self._linux_window is not None:
            self._linux_window.shutdown()
            self._linux_window = None

    def _install_window_hit_test(self) -> None:
        """Подменить только WM_NCHITTEST, сохранив штатный обработчик mpv."""
        if sys.platform != "win32" or not self._window or self._original_wndproc:
            return
        user32 = ctypes.windll.user32
        callback_type = ctypes.WINFUNCTYPE(
            ctypes.c_ssize_t,
            wintypes.HWND,
            wintypes.UINT,
            wintypes.WPARAM,
            wintypes.LPARAM,
        )
        user32.SetWindowLongPtrW.restype = ctypes.c_ssize_t
        user32.SetWindowLongPtrW.argtypes = [wintypes.HWND, ctypes.c_int, ctypes.c_void_p]
        user32.GetWindowLongPtrW.restype = ctypes.c_ssize_t
        user32.GetWindowLongPtrW.argtypes = [wintypes.HWND, ctypes.c_int]
        user32.CallWindowProcW.restype = ctypes.c_ssize_t
        user32.CallWindowProcW.argtypes = [
            ctypes.c_void_p,
            wintypes.HWND,
            wintypes.UINT,
            wintypes.WPARAM,
            wintypes.LPARAM,
        ]

        def procedure(handle: int, message: int, wparam: int, lparam: int) -> int:
            if message == WM_WINDOWPOSCHANGING and lparam:
                # Не дать самовольному показу дойти до экрана раньше, чем
                # Windows нарисует хоть один кадр (``keep_out_of_sight``).
                # Опрос состояния ниже прячет такое окно по-настоящему.
                # Сначала даём mpv обработать сообщение, потом правим итог:
                # иначе его WndProc вправе вернуть своё место обратно.
                position = ctypes.cast(
                    ctypes.c_void_p(lparam), ctypes.POINTER(_WindowPos)
                ).contents
                result = int(user32.CallWindowProcW(
                    ctypes.c_void_p(self._original_wndproc),
                    wintypes.HWND(handle),
                    message,
                    wparam,
                    lparam,
                ))
                if not self._visible:
                    window = wintypes.HWND(handle)
                    position.flags, position.x, position.y = keep_out_of_sight(
                        int(position.flags), position.x, position.y,
                        wanted=False,
                        shown=bool(user32.IsWindowVisible(window)),
                        iconic=bool(user32.IsIconic(window)),
                    )
                return result

            if message == WM_SIZING:
                # Прямоугольник правится на месте: Windows читает его обратно
                # после возврата. Так растягивание идёт строго по формату
                # кадра, и чёрных полос по краям не остаётся.
                dragged = ctypes.cast(
                    ctypes.c_void_p(lparam), ctypes.POINTER(wintypes.RECT)
                ).contents
                fitted = fit_to_aspect(
                    (dragged.left, dragged.top, dragged.right, dragged.bottom),
                    int(wparam),
                    self._video_aspect(),
                )
                dragged.left, dragged.top, dragged.right, dragged.bottom = fitted
                return 1

            if message == WM_GETMINMAXINFO:
                # Windows по умолчанию не даёт растянуть окно шире
                # главного монитора: предел берётся из него, а не из
                # того, где окно стоит. На втором мониторе окно упиралось
                # в невидимую стену, а на большом экране не разворачивалось
                # целиком. Считаем предел по всем мониторам сразу.
                left, top, width, height = virtual_screen()
                info = ctypes.cast(
                    ctypes.c_void_p(lparam), ctypes.POINTER(_MinMaxInfo)
                ).contents
                info.ptMinTrackSize.x = MIN_WINDOW_WIDTH
                info.ptMinTrackSize.y = MIN_WINDOW_HEIGHT
                info.ptMaxTrackSize.x = width
                info.ptMaxTrackSize.y = height
                info.ptMaxPosition.x = left
                info.ptMaxPosition.y = top
                info.ptMaxSize.x = width
                info.ptMaxSize.y = height
                return 0

            if user_started_moving(message):
                # Флаг ставится прямо здесь, из потока окна: он должен
                # быть виден раньше первого же тика слежки за местом, а
                # очередь событий Qt доставила бы его позже.
                self._user_moving = True

            if user_finished_moving(message):
                # Место окна выбирает человек мышью — и только он.
                # Прочитать место и доложить — работа потока Qt; флаг
                # `_user_moving` снимет он же, уже запомнив место. Снять
                # флаг здесь значило бы открыть щель, в которую слежка
                # успевает вернуть окно на старое место.
                self._userMovedWindow.emit()

            if wants_out_of_full_screen(message, int(wparam), self._click_through):
                # Решает приложение: оно помнит, каким окно было до
                # разворота, и знает, развёрнуто ли оно вообще.
                self._leaveFullScreenAsked.emit()
                return 0

            if wants_full_screen(message, self._click_through):
                # Ответ придёт назад командой: полным экраном распоряжается
                # приложение — оно знает про мониторы и помнит, каким окно
                # было до разворота.
                self._fullScreenAsked.emit()
                return 0

            step = wheel_direction(message, int(wparam), self._click_through)
            if step:
                # Громкостью распоряжается приложение: у него и настройка,
                # и ползунок на странице, и предел в сто.
                self._wheelTurned.emit(step)
                return 0

            if message == WM_NCHITTEST and not self._click_through:
                packed = int(lparam) & 0xFFFFFFFF
                x = ctypes.c_short(packed & 0xFFFF).value
                y = ctypes.c_short((packed >> 16) & 0xFFFF).value
                rect = wintypes.RECT()
                if user32.GetWindowRect(wintypes.HWND(handle), ctypes.byref(rect)):
                    return window_hit_test(
                        (rect.left, rect.top, rect.right, rect.bottom), x, y
                    )
            return int(user32.CallWindowProcW(
                ctypes.c_void_p(self._original_wndproc),
                wintypes.HWND(handle),
                message,
                wparam,
                lparam,
            ))

        # Двойные щелчки просим у класса окна: не попросив, получишь два
        # одиночных нажатия и ни одного двойного.
        user32.GetClassLongPtrW.restype = ctypes.c_ssize_t
        user32.GetClassLongPtrW.argtypes = [wintypes.HWND, ctypes.c_int]
        user32.SetClassLongPtrW.restype = ctypes.c_ssize_t
        user32.SetClassLongPtrW.argtypes = [wintypes.HWND, ctypes.c_int, ctypes.c_ssize_t]
        style = int(user32.GetClassLongPtrW(wintypes.HWND(self._window), GCL_STYLE))
        if not style & CS_DBLCLKS:
            user32.SetClassLongPtrW(
                wintypes.HWND(self._window), GCL_STYLE, style | CS_DBLCLKS
            )

        original = user32.GetWindowLongPtrW(wintypes.HWND(self._window), GWL_WNDPROC)
        if not original:
            log.warning("Не удалось прочитать обработчик окна mpv")
            return
        self._original_wndproc = int(original)
        self._wndproc_callback = callback_type(procedure)
        previous = user32.SetWindowLongPtrW(
            wintypes.HWND(self._window),
            GWL_WNDPROC,
            ctypes.cast(self._wndproc_callback, ctypes.c_void_p),
        )
        if not previous:
            self._original_wndproc = 0
            self._wndproc_callback = None
            log.warning("Не удалось включить невидимые зоны управления окном")

    def _restore_window_hit_test(self) -> None:
        if sys.platform != "win32" or not self._window or not self._original_wndproc:
            return
        user32 = ctypes.windll.user32
        if user32.IsWindow(wintypes.HWND(self._window)):
            user32.SetWindowLongPtrW(
                wintypes.HWND(self._window),
                GWL_WNDPROC,
                ctypes.c_void_p(self._original_wndproc),
            )
        self._original_wndproc = 0
        self._wndproc_callback = None

    # ------------------------------------------------------------ состояние

    def _send_state(self) -> None:
        for handler in logging.getLogger().handlers:
            if isinstance(handler, PlayerLogHandler):
                handler.flush()
        player = self._player
        if player is None:
            return

        if self._linux_window is not None:
            # mpv создаёт и иногда пересоздаёт дочернее X11-окно после LOAD.
            # Входную форму нового окна надо снять, чтобы Qt получил жесты.
            self._linux_window.sync_video_input()
        self._hide_if_not_wanted()
        self._refresh_aspect()

        observed_speed = player.effective_speed
        if (
            self._last_logged_speed is None
            or abs(observed_speed - self._last_logged_speed) >= 0.0001
        ):
            log.debug(
                "Проигрыватель подтвердил темп %.4f; команда=%s, метка=%s мс",
                observed_speed, self._applied, player.sample_mono_ms,
            )
            self._last_logged_speed = observed_speed

        self._send(
            ipc.STATE,
            position=player.position,
            sample_mono_ms=player.sample_mono_ms,
            effective_speed=player.effective_speed,
            duration=player.duration,
            paused=player.paused,
            ready=player.ready,
            finished=player.finished,
            buffering=player.buffering,
            seeking=player.seeking,
            seekable=player.seekable,
            cache_duration=player.cache_duration,
            cache_known=getattr(player, "buffer_sample", None) is not None,
            cache_speed=player.cache_speed,
            # Сколько в файле текстовых дорожек субтитров. По этому числу
            # приложение решает, спрашивать ли человека: разбирать файл
            # второй раз ради того же ответа незачем.
            subtitles=player.text_subtitles,
            tracks=getattr(player, "observed_tracks", {}),
            **{ipc.APPLIED_NUMBER: self._applied},
        )
        self._keep_window_in_place()

        wanted_interval = state_interval(
            ready=player.ready, loading=player.loading, paused=player.paused
        )
        if self._state_timer.interval() != wanted_interval:
            self._state_timer.setInterval(wanted_interval)

    def _send_chapters(self) -> None:
        """Главы открытого файла — отдельным сообщением, один раз на файл.

        Номер применённой команды — тот же, что в докладе: главы прочитаны
        у файла, который открыт сейчас, и приложение по номеру отличит их
        от глав прежнего файла.
        """
        player = self._player
        if player is None:
            return
        self._send(
            ipc.CHAPTERS,
            chapters=[chapter.fields() for chapter in player.chapters],
            **{ipc.APPLIED_NUMBER: self._applied},
        )

    def _keep_window_in_place(self) -> None:
        """Вернуть окно туда, куда его поставило приложение.

        Двигать окно вправе только человек мышью — про это приходит
        отдельное сообщение (:func:`user_finished_moving`). Всё остальное
        — самодеятельность mpv при открытии файла и смене вывода, и её
        видно как расхождение с тем, что мы просили.
        """
        if sys.platform != "win32" or not self._window or not self._geometry:
            return

        actual = self._window_rect()
        wanted = (
            self._geometry.get("x"),
            self._geometry.get("y"),
            self._geometry.get("width"),
            self._geometry.get("height"),
        )
        if actual is not None and should_keep_in_place(
            actual, wanted, user_moving=self._user_moving  # type: ignore[arg-type]
        ):
            self._apply_geometry(self._geometry)

    def _on_user_moved_window(self) -> None:
        """Жест закончился; сигнал довёз нас в поток Qt.

        Сначала запомнить место, потом снять флаг — в этом порядке. В
        обратном слежка за местом успевала бы вернуть окно туда, где оно
        стояло до жеста, раньше, чем место будет запомнено.
        """
        self._remember_user_geometry()
        self._user_moving = False

    def _capture_linux_geometry(self) -> None:
        """Принять каждое движение сразу, чтобы LOAD не отыграл его назад."""
        actual = self._window_rect()
        if actual is not None:
            self._auto_size_enabled = False
            self._geometry = {
                "x": actual[0], "y": actual[1],
                "width": actual[2], "height": actual[3],
            }
            self._user_moving = True

    def _on_full_screen_asked(self) -> None:
        self._send(ipc.FULL_SCREEN)

    def _on_leave_full_screen_asked(self) -> None:
        self._send(ipc.LEAVE_FULL_SCREEN)

    def _on_wheel_turned(self, direction: int) -> None:
        self._send(ipc.WHEEL, direction=direction)

    def _remember_user_geometry(self) -> None:
        """Человек отпустил окно — это и есть его выбор.

        Место уходит приложению: оно хранит его в настройках и вернёт
        окно сюда же при следующем ролике и при следующем запуске.
        """
        actual = self._window_rect()
        if actual is None:
            return
        self._auto_size_enabled = False
        self._geometry = {
            "x": actual[0], "y": actual[1],
            "width": actual[2], "height": actual[3],
        }
        # Место уже захвачено в Qt. Только теперь снимаем guard и применяем
        # последний готовый aspect, если LOAD пришёл во время жеста. Один
        # WINDOW сообщает приложению уже окончательный прямоугольник.
        self._user_moving = False
        if sys.platform == "win32" and self._player is not None and self._player.ready:
            self._fit_windows_video()
        log.info("Окно передвинуто человеком: %s", self._geometry)
        self._send(ipc.WINDOW, **self._geometry)

    def _window_rect(self) -> tuple[int, int, int, int] | None:
        """Где окно стоит сейчас — с поправкой на свёрнутое состояние."""
        if self._linux_window is not None:
            geometry = self._linux_window.geometry()
            return geometry.x(), geometry.y(), geometry.width(), geometry.height()
        return window_place(self._window)


def setup_player_logging() -> PlayerLogHandler:
    """Send bounded diagnostics to the parent's pipe, without opening data files."""
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    handler = PlayerLogHandler()
    root.addHandler(handler)
    install_excepthook(root)
    return handler


def main(argv: list[str] | None = None) -> int:
    """Точка входа дочернего процесса."""
    arguments = list(argv if argv is not None else sys.argv[1:])

    if len(arguments) not in {2, 3} or arguments[0] != player_channel.CHANNEL_ARGUMENT:
        print(f"Использование: --player-host {player_channel.CHANNEL_ARGUMENT} "
              "<пропуск> [абсолютный путь libmpv]", file=sys.stderr)
        return 2

    token = arguments[1]
    library_path = Path(arguments[2]) if len(arguments) == 3 else None
    if library_path is not None and not library_path.is_absolute():
        print("Путь к libmpv должен быть абсолютным", file=sys.stderr)
        return 2

    handler = setup_player_logging()
    try:
        try:
            # Первым делом: ничто больше не должно читать stdin-канал.
            channel = player_channel.take_child_channel()
            try:
                media_channel = player_channel.take_child_channel(1)
            except BaseException:
                player_channel.close_parent(channel)
                raise
        except OSError as exc:
            log.error("Канал приложения недоступен: %s", exc)
            return 2
        media_client = MediaClient(player_channel.Duplex(media_channel))
        try:
            return _run_player(channel, token, media_client, library_path=library_path)
        finally:
            media_client.close()
    except Exception:
        # Persist through the parent before closing the only diagnostic
        # channel; the global excepthook runs too late after this finally.
        log.critical("Процесс проигрывателя завершился с ошибкой", exc_info=True)
        return 1
    finally:
        logging.getLogger().removeHandler(handler)
        handler.close()


def _run_player(
    channel: int, token: str, media_client: MediaClient, *, library_path: Path | None = None,
) -> int:

    from mediadl.app import hardening

    # Only this process's mitigation, before any window. FPS Monitor's
    # blacklist and process scan belong to the ordinary parent application.
    hardening.block_foreign_injections(update_fps_monitor=False)
    log.info("Процесс проигрывателя запущен")
    hardening.log_report(log)

    if not _guard_linux_parent():
        return 1

    qt_arguments: list[str] = []
    if sys.platform == "win32":
        if not _enable_per_monitor_dpi():
            log.error("Не удалось включить масштабирование Windows для каждого монитора")
            return 1
        use_win32_monitor_geometry(_win32_monitor_layout)
        # mpv owns the HWND, D3D11 and WASAPI. Loading Qt's Windows platform
        # alongside them can crash in qwindows' WinRT cleanup on exit.
        qt_arguments = [sys.argv[0], "-platform", "offscreen"]
    elif sys.platform.startswith("linux"):
        if os.environ.get("DISPLAY"):
            # Qt и mpv должны говорить с одним X-сервером: wid на Wayland
            # является другим типом дескриптора. DISPLAY даёт XWayland в
            # сеансе Wayland и обычный X11 в альтернативной X11-сессии.
            if os.environ.get("QT_QPA_PLATFORM") not in {"offscreen", "minimal"}:
                os.environ["QT_QPA_PLATFORM"] = "xcb"
                # XWayland нужен только Qt. libmpv сама окон не создаёт.
                os.environ.pop("WAYLAND_DISPLAY", None)
        else:
            # Даже если родитель был на Wayland, без XWayland Qt-окно с
            # X11 wid невозможно. Offscreen позволит доставить FAILED по
            # IPC, не падая при загрузке отсутствующего Wayland-плагина.
            os.environ["QT_QPA_PLATFORM"] = "offscreen"
    application = QGuiApplication(qt_arguments)
    application.setQuitOnLastWindowClosed(False)
    host = PlayerHost(channel, token, media_client=media_client, library_path=library_path)
    application.aboutToQuit.connect(host.shutdown)
    code = application.exec()
    log.info("Процесс проигрывателя завершается, код %s", code)
    return code
