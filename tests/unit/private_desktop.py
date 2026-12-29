"""Свой рабочий стол Windows для настоящих окон проверки.

Окна потока создаются на том рабочем столе, к которому привязан поток.
Свой стол в той же WinSta0 нигде не показывается: ни окна, ни кнопки на
панели задач человека — панель живёт на его столе «Default». Привязать
можно только поток без окон и хуков, поэтому вызывать до первого окна и до
`QCoreApplication` (у него скрытое окно сообщений).

Чего такой стол не повторяет: оболочки на нём нет, и свёрнутые окна
Windows раскладывает у нижнего края, а не прячет на (-32000, -32000).
Для проверок места свёрнутого окна он не годится
(см. `test_minimized_window.py`).
"""

from __future__ import annotations

import ctypes
import os
import uuid
from ctypes import wintypes

GENERIC_ALL = 0x10000000
DESKTOP_READOBJECTS = 0x0001
DESKTOP_ENUMERATE = 0x0040
PERSON_DESKTOP = "Default"


def _user32() -> ctypes.WinDLL:
    """Свой экземпляр user32: типы аргументов живут на объекте функции."""
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    user32.CreateDesktopW.restype = wintypes.HANDLE
    user32.CreateDesktopW.argtypes = [wintypes.LPCWSTR, wintypes.LPCWSTR, ctypes.c_void_p,
                                      wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p]
    user32.OpenDesktopW.restype = wintypes.HANDLE
    user32.OpenDesktopW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.BOOL,
                                    wintypes.DWORD]
    user32.SetThreadDesktop.argtypes = [wintypes.HANDLE]
    user32.GetThreadDesktop.restype = wintypes.HANDLE
    user32.GetThreadDesktop.argtypes = [wintypes.DWORD]
    user32.CloseDesktop.argtypes = [wintypes.HANDLE]
    return user32


def enter_private_desktop() -> tuple[int, str]:
    """Привязать текущий поток к новому столу: (дескриптор, ошибка)."""
    user32 = _user32()
    name = f"mda-test-{os.getpid()}-{uuid.uuid4().hex[:8]}"
    desktop = user32.CreateDesktopW(name, None, None, 0, GENERIC_ALL, None)
    if not desktop:
        return 0, f"CreateDesktopW: ошибка {ctypes.get_last_error()}"
    if not user32.SetThreadDesktop(desktop):
        error = ctypes.get_last_error()
        user32.CloseDesktop(desktop)
        return 0, f"SetThreadDesktop: ошибка {error}"
    if user32.GetThreadDesktop(ctypes.windll.kernel32.GetCurrentThreadId()) != desktop:
        return 0, "поток остался на прежнем рабочем столе"
    return int(desktop), ""


def desktop_windows(desktop: int) -> set[int]:
    """Верхние окна рабочего стола."""
    found: set[int] = set()
    callback = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)(
        lambda handle, _param: found.add(int(handle or 0)) or True
    )
    _user32().EnumDesktopWindows(wintypes.HANDLE(desktop), callback, 0)
    return found


def on_person_desktop(handle: int) -> bool | None:
    """Стоит ли окно на столе человека. ``None`` — стол не открыть."""
    user32 = _user32()
    person = user32.OpenDesktopW(PERSON_DESKTOP, 0, False,
                                 DESKTOP_READOBJECTS | DESKTOP_ENUMERATE)
    if not person:
        return None
    try:
        return handle in desktop_windows(person)
    finally:
        user32.CloseDesktop(person)
