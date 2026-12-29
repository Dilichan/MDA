"""Что за машина у пользователя — строками в журнал.

Жалобы приходят про связку, а не про приложение: «чёрные полосы на
втором мониторе», «окно не растягивается», «видео дёргается». Разбирать
такое без сведений о машине нечем — а спрашивать их у человека долго и
всё равно неточно.

Поэтому при запуске в журнал уходит короткая справка: система, процессор,
память, видеокарта и мониторы с их масштабом. Имени пользователя и путей
к его файлам там нет: журнал он присылает целиком, и лишнего в нём быть
не должно.

Модуль знает про Windows: реестр и `GlobalMemoryStatusEx` — оттуда. На
чужой системе он молчит, а вызывающий работает дальше: справка полезна,
но без неё приложение прекрасно живёт.
"""

from __future__ import annotations

import ctypes
import logging
import os
import platform
import sys
from typing import Any

from mediadl.utils.formatting import format_size

log = logging.getLogger(__name__)

# Где Windows держит название процессора и описание видеокарты.
CPU_KEY = r"HARDWARE\DESCRIPTION\System\CentralProcessor\0"
DISPLAY_KEY = r"SYSTEM\CurrentControlSet\Control\Class\{4d36e968-e325-11ce-bfc1-08002be10318}"

# Сколько видеокарт перечисляем. Больше двух не бывает даже у ноутбука с
# двумя чипами, а перебирать весь класс устройств незачем.
MAX_ADAPTERS = 2


def system_line() -> str:
    """Система и её сборка."""
    if sys.platform != "win32":
        return f"{platform.system()} {platform.release()}"
    version = sys.getwindowsversion()
    edition = platform.win32_edition() or ""
    build = f"{version.major}.{version.minor}.{version.build}"
    return f"Windows {edition} {build}".replace("  ", " ").strip()


def processor_line() -> str:
    """Название процессора и число потоков."""
    threads = os.cpu_count() or 0
    name = _registry_value(CPU_KEY, "ProcessorNameString") or platform.processor()
    return f"{name.strip()} · потоков {threads}" if name else f"потоков {threads}"


def memory_line() -> str:
    """Сколько памяти всего и сколько свободно."""
    if sys.platform != "win32":
        return ""

    class Status(ctypes.Structure):
        _fields_ = [
            ("dwLength", ctypes.c_ulong),
            ("dwMemoryLoad", ctypes.c_ulong),
            ("ullTotalPhys", ctypes.c_ulonglong),
            ("ullAvailPhys", ctypes.c_ulonglong),
            ("ullTotalPageFile", ctypes.c_ulonglong),
            ("ullAvailPageFile", ctypes.c_ulonglong),
            ("ullTotalVirtual", ctypes.c_ulonglong),
            ("ullAvailVirtual", ctypes.c_ulonglong),
            ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
        ]

    status = Status()
    status.dwLength = ctypes.sizeof(Status)
    try:
        if not ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status)):
            return ""
    except OSError:
        return ""
    return (
        f"{format_size(status.ullTotalPhys)} всего, "
        f"свободно {format_size(status.ullAvailPhys)}"
    )


def video_lines() -> list[str]:
    """Видеокарты и версии их драйверов.

    Драйвер здесь не для полноты: почти все жалобы на картинку — про
    него. Версия сразу отвечает, обновлялся ли он вообще.
    """
    if sys.platform != "win32":
        return []
    found: list[str] = []
    for index in range(MAX_ADAPTERS):
        branch = f"{DISPLAY_KEY}\\{index:04d}"
        name = _registry_value(branch, "DriverDesc")
        if not name:
            continue
        version = _registry_value(branch, "DriverVersion")
        date = _registry_value(branch, "DriverDate")
        tail = " · ".join(part for part in (version, date) if part)
        found.append(f"{name} · драйвер {tail}" if tail else name)
    return found


def screen_lines(screens: list[Any]) -> list[str]:
    """Мониторы: разрешение, масштаб, частота и кто из них главный.

    Именно здесь ломается размер окна плеера: на втором мониторе другой
    масштаб и другое разрешение, а размер под формат кадра считался по
    главному — отсюда и чёрные поля.
    """
    lines: list[str] = []
    for number, screen in enumerate(screens, start=1):
        size = screen.geometry()
        scale = round(float(screen.devicePixelRatio()) * 100)
        rate = float(screen.refreshRate() or 0.0)
        mark = " (главный)" if number == 1 else ""
        lines.append(
            f"монитор {number}{mark}: {size.width()}×{size.height()} "
            f"в точке ({size.x()}, {size.y()}) · масштаб {scale}% · {rate:.0f} Гц"
        )
    return lines


def describe() -> list[str]:
    """Справка о машине без Qt: система, процессор, память, видеокарта."""
    lines = [f"Система: {system_line()}", f"Процессор: {processor_line()}"]
    memory = memory_line()
    if memory:
        lines.append(f"Память: {memory}")
    lines.extend(f"Видео: {line}" for line in video_lines())
    return lines


def _registry_value(branch: str, name: str) -> str:
    """Значение из реестра или пусто. Отсутствие ключа — обычное дело."""
    if sys.platform != "win32":
        return ""
    try:
        import winreg

        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, branch) as key:
            value, _kind = winreg.QueryValueEx(key, name)
        return str(value)
    except OSError:
        return ""
