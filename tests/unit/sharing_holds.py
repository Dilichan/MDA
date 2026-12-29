"""Чужие дескрипторы и неудобные пути для проверок файлов состояния.

Заглушек нет: каждое удержание — дескриптор той же файловой системы, на
которой работает приложение.

* ``plain_reader`` — читатель на обычном ``open()``: другой экземпляр MDA
  старой версии, антивирус, индексатор. На Windows Python не передаёт
  ``FILE_SHARE_DELETE``, и замена файла отказывает, пока он открыт.
* ``replace_in_progress`` (Windows) — дескриптор с доступом DELETE без
  совместного доступа: таким файл видит читатель, пока его заменяют.
* ``rename_in_progress`` (Windows) — дескриптор с доступом DELETE и полным
  совместным доступом: обычный ``open()`` отказывает, удаление проходит.
* ``sharing_reader`` (Windows) — читатель с ``FILE_SHARE_DELETE``, как
  чтение самого приложения.

``released_after`` отпускает удержание из другого потока по таймеру и
обязательно — при выходе. Длинный таймер служит сторожем: если удержание
ещё не отпущено, когда вызов вернулся, вызов не ждал освобождения.
"""

from __future__ import annotations

import contextlib
import os
import sys
import threading
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import BinaryIO

# Сторож: дольше этого ни одна проверка удержания не ждёт.
WATCHDOG_SECONDS = 10.0


class Hold:
    """Чужой дескриптор, который отпускается ровно один раз из любого потока."""

    def __init__(self, close: Callable[[], None]) -> None:
        self._close = close
        self._lock = threading.Lock()
        self.released_at: float | None = None

    @property
    def held(self) -> bool:
        return self.released_at is None

    def release(self) -> None:
        with self._lock:
            if self.released_at is not None:
                return
            self._close()
            self.released_at = time.monotonic()


@contextlib.contextmanager
def released_after(hold: Hold, seconds: float) -> Iterator[Hold]:
    timer = threading.Timer(seconds, hold.release)
    timer.daemon = True
    timer.start()
    try:
        yield hold
    finally:
        timer.cancel()
        timer.join()
        hold.release()


def plain_reader(path: Path) -> Hold:
    stream = path.open("rb")
    return Hold(stream.close)


def non_bmp_targets(base: Path, name: str = "graphics.json") -> Iterator[Path]:
    """Пути с символами вне BMP при каждом остатке длины пути по модулю 4.

    В UTF-16 такой символ занимает две единицы, а в ``len`` строки — одну.
    Портативная сборка в «D:\\Игры 🎮\\MDA» или профиль с эмодзи дают такой
    путь к файлу состояния. Каталоги не создаются.
    """
    for wide in (1, 2):
        for residue in range(4):
            pad = 0
            while True:
                folder = base / f"{'🎮' * wide}{'x' * pad}-{wide}"
                if len(str(folder / name)) % 4 == residue:
                    break
                pad += 1
            yield folder / name


if sys.platform == "win32":
    import ctypes
    import msvcrt
    from ctypes import wintypes

    # Свои экземпляры библиотек: типы аргументов живут на объекте функции.
    _kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    _advapi = ctypes.WinDLL("advapi32", use_last_error=True)
    _create_file = _kernel.CreateFileW
    _create_file.argtypes = [
        wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p,
        wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE,
    ]
    _create_file.restype = wintypes.HANDLE
    _close_handle = _kernel.CloseHandle
    _close_handle.argtypes = [wintypes.HANDLE]
    _close_handle.restype = wintypes.BOOL
    _local_free = _kernel.LocalFree
    _local_free.argtypes = [ctypes.c_void_p]
    _local_free.restype = ctypes.c_void_p
    _to_descriptor = _advapi.ConvertStringSecurityDescriptorToSecurityDescriptorW
    _to_descriptor.argtypes = [
        wintypes.LPCWSTR, wintypes.DWORD, ctypes.POINTER(ctypes.c_void_p), ctypes.c_void_p,
    ]
    _to_descriptor.restype = wintypes.BOOL
    _set_security = _advapi.SetFileSecurityW
    _set_security.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, ctypes.c_void_p]
    _set_security.restype = wintypes.BOOL

    _GENERIC_READ = 0x80000000
    _DELETE = 0x00010000
    _SHARE_ALL = 0x1 | 0x2 | 0x4
    _OPEN_EXISTING = 3
    _INVALID_HANDLE = wintypes.HANDLE(-1).value
    _DACL_SECURITY_INFORMATION = 0x4

    def _open(path: Path, access: int, share: int) -> int:
        handle = _create_file(str(path), access, share, None, _OPEN_EXISTING, 0, None)
        if handle == _INVALID_HANDLE:
            raise ctypes.WinError(ctypes.get_last_error())
        return int(handle)

    def replace_in_progress(path: Path) -> Hold:
        handle = _open(path, _DELETE, 0)
        return Hold(lambda: _close_handle(handle))

    def rename_in_progress(path: Path) -> Hold:
        """Дескриптор DELETE с полным совместным доступом.

        Так источник держит переименование с POSIX-семантикой (как
        ``state_file.replace`` другого процесса). Обычный ``open()`` Python
        получает ошибку 32, а чтение с ``FILE_SHARE_DELETE``, удаление и
        переименование файла проходят.
        """
        handle = _open(path, _DELETE, _SHARE_ALL)
        return Hold(lambda: _close_handle(handle))

    def sharing_reader(path: Path) -> tuple[Hold, BinaryIO]:
        descriptor = msvcrt.open_osfhandle(_open(path, _GENERIC_READ, _SHARE_ALL), os.O_RDONLY)
        stream = os.fdopen(descriptor, "rb")
        return Hold(stream.close), stream

    def _set_dacl(path: Path, sddl: str) -> None:
        descriptor = ctypes.c_void_p()
        if not _to_descriptor(sddl, 1, ctypes.byref(descriptor), None):
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            if not _set_security(str(path), _DACL_SECURITY_INFORMATION, descriptor):
                raise ctypes.WinError(ctypes.get_last_error())
        finally:
            _local_free(descriptor)

    @contextlib.contextmanager
    def read_data_denied(path: Path) -> Iterator[None]:
        """Защищённый DACL: всем запрещено читать данные; прочее, включая удаление, можно."""
        _set_dacl(path, "D:P(D;;0x1;;;WD)(A;;FA;;;WD)")
        try:
            yield
        finally:
            _set_dacl(path, "D:P(A;;FA;;;WD)")
