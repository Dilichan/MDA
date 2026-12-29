"""Разреженный файл: дыра в нём не занимает диска. Всё платформенное — здесь.

Ролик комнаты качается фрагментами в один файл-подложку, и первыми идут
начало и конец файла. На Linux дыра до конца файла места не
занимает сама. NTFS без признака «разреженный» при записи последнего
фрагмента выделяет и обнуляет весь файл до него: 2,2 с на гигабайт на
быстром диске и в разы дольше на HDD, — и всё это время окно старта стоит.

Модуль платформенный намеренно и вписан в список таких модулей в
``scripts/check_conventions.py``: слои ниже интерфейса о системе не
знают, а он — знает за них.
"""

from __future__ import annotations

import logging
import sys
from typing import BinaryIO

log = logging.getLogger(__name__)

# Код запроса «сделать файл разреженным» (winioctl.h).
_FSCTL_SET_SPARSE = 0x000900C4


def mark_sparse(output: BinaryIO) -> None:
    """Пометить открытый файл разреженным, пока в нём ничего не записано.

    Отказ не ошибка: файл остаётся обычным и загрузка идёт — медленнее
    только у первого фрагмента в конце файла. Так бывает на FAT32 и exFAT:
    у флешек признака нет вовсе. На чужой системе делать нечего.
    """
    if sys.platform != "win32":
        return
    try:
        import ctypes
        import msvcrt
        from ctypes import wintypes

        # Своя копия библиотеки: типы, заданные на общей `windll.kernel32`,
        # достались бы и чужим вызовам той же функции.
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        control = kernel32.DeviceIoControl
        control.argtypes = [
            wintypes.HANDLE, wintypes.DWORD, wintypes.LPVOID, wintypes.DWORD,
            wintypes.LPVOID, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD), wintypes.LPVOID,
        ]
        control.restype = wintypes.BOOL
        handle = msvcrt.get_osfhandle(output.fileno())
        returned = wintypes.DWORD(0)
        if not control(
            handle, _FSCTL_SET_SPARSE, None, 0, None, 0, ctypes.byref(returned), None
        ):
            log.info(
                "Файл-подложка не стал разреженным, код Windows %s", ctypes.get_last_error()
            )
    except (OSError, AttributeError, ValueError) as error:
        log.info("Файл-подложка не стал разреженным: %s", error)
