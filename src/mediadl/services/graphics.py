"""Выбор способа отрисовки — под чужое железо и чужие драйверы.

Приложение жёстко требовало Direct3D 11. На машине разработчика это
лучший вариант, но у пользователя бывает иначе: сеанс удалённого рабочего
стола, виртуальная машина без видеокарты, старый драйвер Intel, политика
предприятия. Qt в таком случае не показывает окно вовсе — процесс
завершается до первой строки в журнале, и пользователь видит, что
«ничего не произошло».

Отсюда лестница вариантов:

1. Direct3D 11 — быстро, годится почти везде;
2. OpenGL — когда драйвер D3D сломан, а OpenGL работает;
3. программная отрисовка — работает всегда, без видеокарты вообще.

**Спуск должен быть редким событием, а не случайностью.** Ложный спуск
хуже отсутствия лестницы: исправная видеокарта простаивает, а виноватого
не найти. Поэтому признак неисправности здесь один и строгий — запуск,
который не дожил ни до первого кадра, ни до чистого выхода. Такие запуски
считаются подряд, и спуск происходит только со второго: снятый процесс,
выключение компьютера и нетерпеливый пользователь не должны менять
настройку отрисовки. Промежуток между записью отметки и первым кадром —
около двух секунд от исходников и дольше в собранном приложении, так что
случайно попасть в него нетрудно.

Выбранная ступень закрепляется: иначе машина со сломанным драйвером
качалась бы между вариантами — два падения, один удачный запуск, снова
два падения. Вернуться наверх можно, удалив файл состояния или задав
``MDA_GRAPHICS``.
"""

from __future__ import annotations

import contextlib
import ctypes
import json
import logging
import os
import sys
import tempfile
import threading
from collections.abc import Callable
from ctypes import wintypes
from functools import wraps
from pathlib import Path
from typing import Final

from mediadl.utils import state_file

log = logging.getLogger(__name__)

_STATE_LOCK = threading.RLock()


def _state_transaction[**Args, Result](
    function: Callable[Args, Result],
) -> Callable[Args, Result]:
    @wraps(function)
    def apply(*args: Args.args, **kwargs: Args.kwargs) -> Result:
        with _STATE_LOCK:
            return function(*args, **kwargs)
    return apply

DIRECT3D = "d3d11"
OPENGL = "opengl"
SOFTWARE = "software"

# Порядок спуска: от быстрого к тому, что работает всегда.
LADDER = (DIRECT3D, OPENGL, SOFTWARE)

# Сколько запусков подряд должны кончиться ничем, чтобы спуститься.
# Единицы мало: один снятый процесс — не приговор видеокарте.
FAILURES_BEFORE_STEP_DOWN = 2

# Модули драйверов видеокарт. Падение внутри них — не наша ошибка, но и
# не случайность: тот же драйвер с тем же приложением ляжет снова.
# Проверять по имени приходится потому, что других признаков Windows не
# даёт: в журнале есть только имя модуля и код исключения.
DRIVER_MODULES: Final = (
    "amdxx", "amdvlk", "amdihk", "atidx", "aticfx", "atiumd",     # AMD
    "nvoglv", "nvwgf2um", "nvd3dum", "nvldumd", "nvcuda",         # NVIDIA
    "igd", "igdumd", "igxelpicd", "ig9icd", "igc64",              # Intel
    "d3d11", "d3d9", "dxgi", "opengl32", "vulkan-1",              # общие
)

# Сколько падений в драйвере терпеть до спуска. Одно бывает случайным —
# чужой оверлей, обновление драйвера на ходу; два подряд означают, что на
# этой машине выбранный способ отрисовки не работает.
DRIVER_CRASHES_BEFORE_STEP_DOWN: Final = 2

_OVERRIDE = "MDA_GRAPHICS"
_STATE = "graphics.json"

# Номер правила, по которому считались падения драйвера. Меняется вместе с
# самим правилом: записи, сделанные по прежнему, отбрасываются целиком —
# иначе накопленный неверным счётом приговор пережил бы починку.
#
# 3: попытку отрисовки засчитывали и запускам без окна — службе Gaming Mode
# и второму запуску, — и Steam Deck застрял на программной отрисовке.
COUNTING_RULE: Final = 3


def _release(pointer: ctypes.c_void_p) -> None:
    """Отпустить COM-объект: третий метод таблицы — Release."""
    if not pointer:
        return
    table = ctypes.cast(pointer, ctypes.POINTER(ctypes.c_void_p))[0]
    slot = ctypes.cast(table, ctypes.POINTER(ctypes.c_void_p))[2]
    release = ctypes.CFUNCTYPE(ctypes.c_ulong, ctypes.c_void_p)(slot)
    release(pointer)


def _probe_direct3d() -> bool:
    """Создаётся ли устройство Direct3D 11 прямо сейчас."""
    if sys.platform != "win32":
        return False
    try:
        d3d11 = ctypes.windll.d3d11
    except OSError:
        log.warning("d3d11.dll недоступна")
        return False

    create = d3d11.D3D11CreateDevice
    create.restype = ctypes.c_long
    device = ctypes.c_void_p()
    level = ctypes.c_uint()
    context = ctypes.c_void_p()
    try:
        result = create(
            None,                      # адаптер по умолчанию
            wintypes.UINT(1),          # D3D_DRIVER_TYPE_HARDWARE
            None, wintypes.UINT(0),    # без программного модуля и флагов
            None, wintypes.UINT(0),    # уровни возможностей по умолчанию
            wintypes.UINT(7),          # D3D11_SDK_VERSION
            ctypes.byref(device), ctypes.byref(level), ctypes.byref(context),
        )
    except OSError as exc:
        log.warning("Проба Direct3D 11 не удалась: %s", exc)
        return False

    _release(context)
    _release(device)
    return result >= 0


# ---------------------------------------------------------------- состояние


def _state_path():
    from mediadl.utils import paths

    return paths.app_data_dir() / _STATE


def _read_state() -> dict:
    """Что известно о прошлых запусках. Испорченный файл — как пустой.

    Счёт падений драйвера однажды был неверным — одни и те же события
    Windows считались заново при каждом запуске, — и приложение
    закреплялось на программной отрисовке навсегда: обратной дороги у
    лестницы нет. Записи, сделанные по прежнему правилу, не годятся:
    читаем их как пустые и начинаем сверху.
    """
    try:
        path = _state_path()
        if not path.is_file():
            return {}
        loaded = json.loads(state_file.read_text(path))
        if not isinstance(loaded, dict):
            return {}
        if _count(loaded, "counting") != COUNTING_RULE:
            log.info("Прежний счёт падений драйвера отброшен — лестница начинается сверху")
            return {}
        return loaded
    except (OSError, ValueError) as exc:
        log.debug("Состояние отрисовки прочитать не удалось: %s", exc)
        return {}


def _count(state: dict, key: str) -> int:
    """Счётчик из файла состояния. Всё, что не целое и не ноль-плюс, — ноль.

    Одна санитизация на все счётчики: пока их было четыре, падение
    драйвера записывало «failures» как есть, и строка "3" из испорченного
    файла уезжала в JSON, а выбор способа отрисовки читал её как ноль.
    """
    value = state.get(key)
    return value if isinstance(value, int) and value >= 0 else 0


def _write_state(state: dict, api: str, failures: int, **extra: object) -> None:
    """Записать решение. ``state`` — то, что вызывающий только что прочёл.

    Файл не перечитывается: два чтения на одну запись — лишний обход
    диска на пути запуска, а при гонке двух экземпляров до замка ещё и
    два разных снимка в одной записи.
    """
    temporary: Path | None = None
    try:
        path = _state_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        # Отметки о падениях драйвера переживают запись счётчика запусков:
        # это разные события, и обнулять одно другим нельзя.
        record: dict[str, object] = {"api": api, "failures": failures,
                                     "counting": COUNTING_RULE}
        for key in ("driver_failures", "last_driver_crash"):
            if key in state:
                record[key] = state[key]
        record.update(extra)
        descriptor, name = tempfile.mkstemp(prefix=".graphics-", dir=path.parent)
        temporary = Path(name)
        with os.fdopen(descriptor, "w", encoding="utf-8") as saved:
            json.dump(record, saved, ensure_ascii=False)
            saved.flush()
            os.fsync(saved.fileno())
        state_file.replace(temporary, path)
    except OSError as exc:
        log.debug("Состояние отрисовки записать не удалось: %s", exc)
    finally:
        if temporary is not None:
            with contextlib.suppress(OSError):
                temporary.unlink(missing_ok=True)


def blames_driver(module: str) -> bool:
    """Похоже ли имя модуля на драйвер видеокарты."""
    name = (module or "").lower()
    return any(part in name for part in DRIVER_MODULES)


@_state_transaction
def note_driver_crash(module: str, moment: str) -> bool:
    """Запомнить падение внутри драйвера. ``True`` — если это новое падение.

    Windows отдаёт журнал за сутки, поэтому одно и то же падение видно при
    каждом запуске. Учитывается только то, что **новее** самого свежего
    уже учтённого: сравнения на равенство мало.

    Журнал приходит от нового к старому, и при сравнении с последним
    записанным каждое падение считалось заново на каждом запуске: три
    настоящих сбоя за вечер превратились в девять, отрисовка уехала до
    программной, и у человека пропали половина меню и содержимое страниц.
    Метки вида «2026-09-01 15:13:35» сравниваются как строки — это тот же
    порядок, что и по времени.
    """
    if not blames_driver(module):
        return False

    state = _read_state()
    last = str(state.get("last_driver_crash") or "")
    if moment <= last:
        return False

    counted = _count(state, "driver_failures")
    api = state.get("api")
    api = api if api in LADDER else LADDER[0]
    _write_state(state, api, _count(state, "failures"),
                 driver_failures=counted + 1, last_driver_crash=moment)
    log.warning(
        "Падение внутри драйвера видеокарты (%s). Таких падений подряд: %s; "
        "на %s приложение перейдёт на запасной способ отрисовки",
        module, counted + 1, DRIVER_CRASHES_BEFORE_STEP_DOWN,
    )
    return True


def _next_after(api: str) -> str:
    """Следующая ступень лестницы. Ниже программной отрисовки нет."""
    if api not in LADDER:
        return LADDER[0]
    return LADDER[min(LADDER.index(api) + 1, len(LADDER) - 1)]


# ---------------------------------------------------------------- решение


@_state_transaction
def choose() -> tuple[str, str]:
    """Каким способом рисовать и почему. Возвращает (вариант, причина)."""
    forced = os.environ.get(_OVERRIDE, "").strip().lower()
    if forced in LADDER:
        return forced, f"задан переменной {_OVERRIDE}"

    state = _read_state()
    api = state.get("api")
    failures = _count(state, "failures")
    if api not in LADDER:
        api = None

    driver_failures = _count(state, "driver_failures")

    if api and driver_failures >= DRIVER_CRASHES_BEFORE_STEP_DOWN:
        lower = _next_after(api)
        if lower != api:
            # Счёт начинается заново: у новой ступени свой драйвер и свои
            # шансы, а старые падения к ней отношения не имеют.
            _write_state(state, lower, 0, driver_failures=0,
                         last_driver_crash=state.get("last_driver_crash", ""))
            return lower, (
                f"падений в драйвере видеокарты: {driver_failures}, "
                f"спуск с «{api}»"
            )
        return api, "ниже спускаться некуда"

    if api and failures >= FAILURES_BEFORE_STEP_DOWN:
        lower = _next_after(api)
        if lower != api:
            return lower, (
                f"запусков подряд без единого кадра: {failures}, "
                f"спуск с «{api}»"
            )
        return api, "ниже спускаться некуда"

    if api:
        # Ступень закреплена прошлым спуском — пробу спрашивать незачем.
        if api != DIRECT3D:
            return api, "закреплён прошлым спуском"
        return (DIRECT3D, "Direct3D 11 доступен") if _probe_direct3d() else (
            OPENGL, "Direct3D 11 недоступен"
        )

    if sys.platform != "win32":
        # Direct3D есть только у Windows. Вне её лестница начинается с
        # OpenGL, а после сбоев спускается к программной отрисовке так же.
        return OPENGL, "основной способ вне Windows"
    if _probe_direct3d():
        return DIRECT3D, "Direct3D 11 доступен"
    return OPENGL, "Direct3D 11 недоступен"


@_state_transaction
def remember_attempt(api: str) -> None:
    """Отметить попытку до создания окна.

    Счётчик растёт на каждом запуске и обнуляется первым кадром или
    чистым выходом. Расти он может, только если приложение исчезает,
    не сделав ни того ни другого.
    """
    state = _read_state()
    previous = _count(state, "failures")
    if state.get("api") != api:
        previous = 0          # сменили ступень — счёт начинается заново
    _write_state(state, api, previous + 1)


@_state_transaction
def confirm_working() -> None:
    """Приложение работает: показан кадр или дело дошло до чистого выхода."""
    state = _read_state()
    api = state.get("api")
    if api in LADDER and state.get("failures"):
        _write_state(state, api, 0)


def applied() -> str:
    """Чем Qt рисует в этом процессе — по его же настройке, а не по файлу.

    После спуска файл состояния ещё хранит прежнюю ступень: новую он узнаёт
    только из `remember_attempt`, которому её и отдают отсюда. Пустая строка
    — ступень не выставлена (`apply` не звали): засчитывать нечего.
    """
    from PySide6.QtQuick import QQuickWindow, QSGRendererInterface

    if os.environ.get("QT_QUICK_BACKEND") == "software":
        return SOFTWARE
    api = QQuickWindow.graphicsApi()
    if api == QSGRendererInterface.GraphicsApi.Direct3D11:
        return DIRECT3D
    if api == QSGRendererInterface.GraphicsApi.OpenGL:
        return OPENGL
    return SOFTWARE if api == QSGRendererInterface.GraphicsApi.Software else ""


def apply(api: str) -> None:
    """Сказать Qt, чем рисовать. Вызывается до создания приложения."""
    from PySide6.QtQuick import QQuickWindow, QSGRendererInterface

    if api == SOFTWARE:
        # Программная отрисовка включается только переменной среды:
        # это не графический интерфейс RHI, а другой узел сцены целиком.
        os.environ["QT_QUICK_BACKEND"] = "software"
        return

    os.environ.pop("QT_QUICK_BACKEND", None)
    graphics = {
        DIRECT3D: QSGRendererInterface.GraphicsApi.Direct3D11,
        OPENGL: QSGRendererInterface.GraphicsApi.OpenGL,
    }[api]
    QQuickWindow.setGraphicsApi(graphics)
