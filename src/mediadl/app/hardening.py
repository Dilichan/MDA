"""Защита процесса от внедрения чужого кода.

Счётчики кадров и подобные надстройки показывают свои значения поверх чужих
окон так: ставят глобальный перехватчик через ``SetWindowsHookEx``, и Windows
загружает их библиотеку **в каждый процесс**, у которого есть окно. Дальше
она лезет в вывод графики, и при малейшем расхождении процесс падает
обращением к чужой памяти.

Журнал Windows показал ровно это::

    Faulting module name: fps-mon64.dll
    Exception code: 0xc0000005

Windows умеет запрещать такие внедрения для отдельного процесса —
``ProcessExtensionPointDisablePolicy``. Запрет закрывает устаревшие точки
входа: ``AppInit_DLLs``, глобальные перехватчики и устаревшие раскладки
ввода. Современный ввод (TSF) и обычные библиотеки не затрагиваются.

У FPS Monitor есть ещё один, современный путь внедрения, которого эта
политика не закрывает. У него предусмотрен собственный ``blacklist.txt``;
MDA добавляет туда своё имя до создания первого окна. Пока FPS Monitor
работает, интерфейс на этот запуск всё равно переходит на программную
отрисовку: его помощники держат прежний список в памяти, а чужому
D3D-перехватчику нельзя давать ещё одну возможность упасть.

Запрет ставится один раз и не снимается — так задумано в Windows.
Вызывать нужно до создания окна, иначе перехватчик успеет войти.
"""

from __future__ import annotations

import ctypes
import logging
import os
import sys
from ctypes import wintypes
from pathlib import Path

from mediadl import APP_NAME

# Значение из перечисления PROCESS_MITIGATION_POLICY.
PROCESS_EXTENSION_POINT_DISABLE_POLICY = 6

# Единственный бит структуры PROCESS_MITIGATION_EXTENSION_POINT_DISABLE_POLICY.
DISABLE_EXTENSION_POINTS = 0x1

# Снимок процессов для CreateToolhelp32Snapshot.
TH32CS_SNAPPROCESS = 0x00000002
MAX_PATH = 260

# Эти процессы входят в одну установку FPS Monitor. На разных версиях
# главный интерфейс и внедряющие помощники запускаются разным набором.
_FPS_MONITOR_PROCESSES = frozenset({"fpsmonitor.exe", "fps-mon32.exe", "fps-mon64.exe"})
_MDA_EXECUTABLE = f"{APP_NAME}.exe".casefold()

# Чем закончилась попытка. Запрет ставится раньше, чем настроен журнал,
# поэтому итог запоминается и попадает в файл позже — через report().
_result = "не выполнялся"
_fps_monitor_result = "не проверен"
_software_graphics_required = False


class _ProcessEntry32W(ctypes.Structure):
    """PROCESSENTRY32W из Toolhelp32 API."""

    _fields_ = [
        ("dwSize", wintypes.DWORD),
        ("cntUsage", wintypes.DWORD),
        ("th32ProcessID", wintypes.DWORD),
        ("th32DefaultHeapID", ctypes.c_size_t),
        ("th32ModuleID", wintypes.DWORD),
        ("cntThreads", wintypes.DWORD),
        ("th32ParentProcessID", wintypes.DWORD),
        ("pcPriClassBase", wintypes.LONG),
        ("dwFlags", wintypes.DWORD),
        ("szExeFile", wintypes.WCHAR * MAX_PATH),
    ]


def log_report(target: logging.Logger) -> None:
    """Записать в журнал, чем закончились обе ступени защиты процесса.

    Пишут её оба процесса — приложение и проигрыватель. Одинаковые начала
    строк позволяют найти результат политики Windows и исключения FPS
    Monitor в обоих журналах.
    """
    target.info("Запрет внедрений: %s", report())
    target.info("Защита от FPS Monitor: %s", _fps_monitor_result)


def report() -> str:
    """Чем закончился запрет внедрений — строкой для журнала."""
    return _result


def requires_software_graphics() -> bool:
    """Нужна ли безопасная отрисовка только для нынешнего запуска."""
    return _software_graphics_required


def _fps_monitor_blacklist_path() -> Path:
    root = os.environ.get("PROGRAMDATA") or r"C:\ProgramData"
    return Path(root) / "FPSMonitor" / "blacklist.txt"


def _fps_monitor_running() -> bool:
    """Работает ли сейчас интерфейс или внедряющий помощник FPS Monitor."""
    if sys.platform != "win32":
        return False

    try:
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        snapshot = kernel32.CreateToolhelp32Snapshot
        first = kernel32.Process32FirstW
        following = kernel32.Process32NextW
        close = kernel32.CloseHandle
    except (AttributeError, OSError):
        return False

    snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
    snapshot.restype = wintypes.HANDLE
    first.argtypes = [wintypes.HANDLE, ctypes.POINTER(_ProcessEntry32W)]
    first.restype = wintypes.BOOL
    following.argtypes = [wintypes.HANDLE, ctypes.POINTER(_ProcessEntry32W)]
    following.restype = wintypes.BOOL
    close.argtypes = [wintypes.HANDLE]
    close.restype = wintypes.BOOL

    handle = snapshot(TH32CS_SNAPPROCESS, 0)
    if handle in (None, wintypes.HANDLE(-1).value):
        return False

    entry = _ProcessEntry32W()
    entry.dwSize = ctypes.sizeof(entry)
    try:
        available = bool(first(handle, ctypes.byref(entry)))
        while available:
            if entry.szExeFile.casefold() in _FPS_MONITOR_PROCESSES:
                return True
            available = bool(following(handle, ctypes.byref(entry)))
    finally:
        close(handle)
    return False


def _protect_from_fps_monitor() -> None:
    """Исключить MDA штатным списком FPS Monitor до появления окна.

    Добавление выполняется через дозапись, а не перезапись всего файла:
    параллельное сохранение настроек FPS Monitor не должно потерять его
    список. Активная надстройка всегда включает безопасную отрисовку на
    этот сеанс: работающий помощник перечитывает список лишь после своего
    перезапуска.
    """
    global _fps_monitor_result, _software_graphics_required

    _software_graphics_required = False
    if sys.platform != "win32":
        _fps_monitor_result = "не нужна вне Windows"
        return

    running = _fps_monitor_running()
    blacklist = _fps_monitor_blacklist_path()
    if not blacklist.parent.is_dir():
        _fps_monitor_result = "установка отсутствует"
        _software_graphics_required = running
        if running:
            _fps_monitor_result = "активен, штатный список исключений не найден"
        return

    try:
        contents = blacklist.read_bytes() if blacklist.is_file() else b""
        if contents.startswith(b"\xff\xfe"):
            # FPS Monitor 6 хранит список как UTF-16 LE с BOM. Дозапись
            # ASCII-байтов делает хвост нечитаемым и ломает исключение.
            text = contents.decode("utf-16")
            addition_encoding = "utf-16-le"
        elif contents.startswith(b"\xfe\xff"):
            text = contents.decode("utf-16")
            addition_encoding = "utf-16-be"
        else:
            text = contents.decode("utf-8-sig", errors="ignore")
            addition_encoding = "utf-8"
        entries = {
            line.strip().casefold()
            for line in text.splitlines()
        }
        if _MDA_EXECUTABLE in entries:
            _fps_monitor_result = "MDA уже в списке исключений"
            # Запущенные помощники FPS Monitor держат прежний список в
            # памяти: проверка на настоящей версии 6.0.0.5520 показала,
            # что DLL продолжает входить в новый процесс до их перезапуска.
            _software_graphics_required = running
            return

        prefix = "" if not text or text.endswith(("\r", "\n")) else "\r\n"
        addition = f"{prefix}{_MDA_EXECUTABLE}\r\n".encode(addition_encoding)
        with blacklist.open("ab") as stream:
            stream.write(addition)
        _fps_monitor_result = "MDA добавлена в список исключений"
        # Работающий помощник мог прочесть список раньше. Отрисовка
        # интерфейса остаётся программной, а после перезапуска помощника
        # исключение дополнительно защитит отдельный процесс плеера.
        _software_graphics_required = running
    except (OSError, UnicodeError) as exc:
        _fps_monitor_result = f"список исключений недоступен: {exc}"
        _software_graphics_required = running


def block_foreign_injections(*, update_fps_monitor: bool = True) -> bool:
    """Запретить загрузку чужих библиотек через устаревшие точки входа.

    Возвращает ``True``, если запрет установлен. Неудача не повод падать:
    без запрета приложение работает как раньше. Native child устанавливает
    только собственную mitigation policy: список FPS Monitor ведёт родитель.
    """
    global _result, _fps_monitor_result

    if update_fps_monitor:
        _protect_from_fps_monitor()
    else:
        _fps_monitor_result = "список исключений настраивает основное приложение"

    if sys.platform != "win32":
        _result = "не нужен вне Windows"
        return False

    try:
        # use_last_error: иначе код ошибки затрётся вызовами самого ctypes.
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        set_policy = kernel32.SetProcessMitigationPolicy
    except (AttributeError, OSError):
        # Windows 7: политики ещё нет.
        _result = "недоступен в этой версии Windows"
        return False

    set_policy.restype = wintypes.BOOL
    set_policy.argtypes = [ctypes.c_int, ctypes.c_void_p, ctypes.c_size_t]

    value = wintypes.DWORD(DISABLE_EXTENSION_POINTS)
    ok = set_policy(
        PROCESS_EXTENSION_POINT_DISABLE_POLICY,
        ctypes.byref(value),
        ctypes.sizeof(value),
    )

    if ok:
        _result = "установлен"
        return True

    _result = f"не установлен, ошибка {ctypes.get_last_error()}"
    return False
