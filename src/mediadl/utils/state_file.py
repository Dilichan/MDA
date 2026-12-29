"""Чтение и атомарная замена маленьких файлов состояния без гонки Windows.

На Linux ``os.replace`` атомарен, и читатель видит старый или новый файл.
На Windows обе стороны отказывали при одновременной работе (замер
20.10.2026, NTFS): переименование держит дескриптор с доступом DELETE, а
``open()`` Python не разрешает ``FILE_SHARE_DELETE``. Читатель получал
``PermissionError`` примерно в 10% чтений, а писатель — ошибку 5 или 32,
пока файл открыт. Приложение считало первое пустым состоянием, второе
теряло запись.

Здесь, как в Rust ``std::fs::rename``, замена идёт с
``FILE_RENAME_FLAG_POSIX_SEMANTICS`` (Windows 10 1607+, если файловая
система умеет ``FileRenameInfoEx``), а чтение — с ``FILE_SHARE_DELETE``:
в пробе это 0 отказов с обеих сторон. Чужой читатель с обычным ``open()``
всё ещё может держать файл, поэтому, как ``cmd/go/internal/robustio`` в
Go, временные ошибки совместного доступа повторяются. Повторяются только
они, срок — предохранитель: последний отказ поднимается как есть.
Отсутствующий файл не повторяется: это законное состояние первого запуска.
"""

from __future__ import annotations

import os
import sys
import time
from collections.abc import Callable
from pathlib import Path
from typing import BinaryIO

# Предохранитель, а не ожидание: обычная гонка длится миллисекунды
# (худшее чтение в пробе — 31 мс).
_RETRY_LIMIT_SECONDS = 2.0
_FIRST_DELAY = 0.001
_LONGEST_DELAY = 0.05


def _with_retry[T](action: Callable[[], T], transient: Callable[[OSError], bool]) -> T:
    deadline = time.monotonic() + _RETRY_LIMIT_SECONDS
    delay = _FIRST_DELAY
    while True:
        try:
            return action()
        except OSError as error:
            if not transient(error) or time.monotonic() + delay > deadline:
                raise
        time.sleep(delay)
        delay = min(delay * 2, _LONGEST_DELAY)


if sys.platform == "win32":
    import ctypes
    import msvcrt
    from ctypes import wintypes

    # Свой экземпляр kernel32: типы аргументов живут на объекте функции, а
    # общий ``ctypes.windll.kernel32`` один на процесс (см. checks/metrics).
    _kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    _create_file = _kernel.CreateFileW
    _create_file.argtypes = [
        wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p,
        wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE,
    ]
    _create_file.restype = wintypes.HANDLE
    _set_information = _kernel.SetFileInformationByHandle
    _set_information.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
    _set_information.restype = wintypes.BOOL
    _close_handle = _kernel.CloseHandle
    _close_handle.argtypes = [wintypes.HANDLE]
    _close_handle.restype = wintypes.BOOL
    _get_attributes = _kernel.GetFileAttributesW
    _get_attributes.argtypes = [wintypes.LPCWSTR]
    _get_attributes.restype = wintypes.DWORD

    _GENERIC_READ = 0x80000000
    _DELETE = 0x00010000
    _SHARE_ALL = 0x1 | 0x2 | 0x4  # READ | WRITE | DELETE
    _OPEN_EXISTING = 3
    # Как Rust при переименовании: каталог открывается только с
    # BACKUP_SEMANTICS, а ссылка переименовывается сама, не её цель —
    # так же, как ``os.replace``.
    _RENAME_FLAGS = 0x02000000 | 0x00200000  # BACKUP_SEMANTICS | OPEN_REPARSE_POINT
    _INVALID_HANDLE = wintypes.HANDLE(-1).value
    _INVALID_ATTRIBUTES = 0xFFFFFFFF
    _READONLY_OR_DIRECTORY = 0x1 | 0x10
    _FILE_RENAME_INFO_EX = 22
    _REPLACE_IF_EXISTS = 0x1
    _POSIX_SEMANTICS = 0x2
    _ACCESS_DENIED = 5
    _SHARING_VIOLATION = 32
    # Файловая система или Windows не знают FileRenameInfoEx: FAT, часть
    # сетевых дисков, Windows до 10 1607. Тогда — обычный os.replace.
    _UNSUPPORTED = frozenset({1, 50, 87})  # INVALID_FUNCTION, NOT_SUPPORTED, INVALID_PARAMETER

    def _transient(error: OSError, path: Path, *, foreign_reader_denies: bool) -> bool:
        """Отказ совместного доступа, который пройдёт сам, а не настоящий.

        32 — чужой дескриптор без нужного совместного доступа: временно.
        5 одинакова у каталога, ACL, «только чтения» и у файла, который
        как раз удаляется при замене (NTSTATUS 0xC00000BA, 0xC0000022 и
        0xC0000056 в замере). Различает их сам путь: у удаляемого файла
        Windows не отдаёт и атрибуты (тоже 5), у остальных атрибуты
        читаются. Каталог и «только чтение» постоянны всегда. Остальное
        при атрибутах на месте — ACL, кроме обычного ``os.replace``: там
        чужой читатель тоже даёт 5, и отличить его от ACL нельзя.
        """
        code = getattr(error, "winerror", None)
        if code == _SHARING_VIOLATION:
            return True
        if code != _ACCESS_DENIED:
            return False
        attributes = _get_attributes(str(path))
        if attributes == _INVALID_ATTRIBUTES:
            return ctypes.get_last_error() == _ACCESS_DENIED
        if attributes & _READONLY_OR_DIRECTORY:
            return False
        return foreign_reader_denies

    def _open_handle(path: Path, access: int, flags: int = 0) -> int:
        handle = _create_file(str(path), access, _SHARE_ALL, None, _OPEN_EXISTING, flags, None)
        if handle == _INVALID_HANDLE:
            code = ctypes.get_last_error()
            raise OSError(None, ctypes.FormatError(code), str(path), code)
        return int(handle)

    def _read_once(path: Path) -> bytes:
        with open_read(path) as stream:
            return stream.read()

    def open_read(path: Path) -> BinaryIO:
        """Open an exact readonly file while allowing publication/rename."""
        handle = _open_handle(path, _GENERIC_READ)
        try:
            descriptor = msvcrt.open_osfhandle(handle, os.O_RDONLY | os.O_BINARY)
        except BaseException:
            _close_handle(handle)
            raise
        try:
            return os.fdopen(descriptor, "rb")
        except BaseException:
            os.close(descriptor)
            raise

    def _posix_rename(source: Path, target: Path) -> bool:
        """``False`` — POSIX-замена здесь не поддерживается."""
        name = str(target)
        # Длина — в единицах UTF-16, а не в символах Python: символ вне BMP
        # (эмодзи в профиле) занимает две, и иначе имя обрезалось бы или
        # Windows дочитывала бы его за концом буфера.
        units = len(name.encode("utf-16-le")) // 2

        class _RenameInfo(ctypes.Structure):
            _fields_ = [
                ("Flags", wintypes.DWORD),
                ("RootDirectory", wintypes.HANDLE),
                ("FileNameLength", wintypes.DWORD),
                ("FileName", wintypes.WCHAR * (units + 1)),
            ]

        info = _RenameInfo(_REPLACE_IF_EXISTS | _POSIX_SEMANTICS, None, units * 2, name)
        handle = _open_handle(source, _DELETE, _RENAME_FLAGS)
        try:
            if _set_information(handle, _FILE_RENAME_INFO_EX, ctypes.byref(info), ctypes.sizeof(info)):
                return True
            code = ctypes.get_last_error()
        finally:
            _close_handle(handle)
        if code in _UNSUPPORTED:
            return False
        raise OSError(None, ctypes.FormatError(code), str(source), code, str(target))

    def read_bytes(path: Path) -> bytes:
        """Прочитать файл, который другой процесс может как раз заменять."""
        return _with_retry(
            lambda: _read_once(path),
            lambda error: _transient(error, path, foreign_reader_denies=False),
        )

    def replace(source: Path, target: Path) -> None:
        """Атомарно поставить ``source`` на место ``target``."""
        posix = True

        def once() -> None:
            nonlocal posix
            if posix:
                if _posix_rename(source, target):
                    return
                posix = False
            source.replace(target)

        _with_retry(
            once,
            lambda error: _transient(error, target, foreign_reader_denies=not posix),
        )

else:

    def open_read(path: Path) -> BinaryIO:
        """Open an exact readonly file while allowing publication/rename."""
        # A regular-file caller must be able to fstat/reject a replaced FIFO
        # without waiting for a writer before it obtains the descriptor.
        descriptor = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
        try:
            return os.fdopen(descriptor, "rb")
        except BaseException:
            os.close(descriptor)
            raise

    def read_bytes(path: Path) -> bytes:
        """Прочитать файл, который другой процесс может как раз заменять."""
        return path.read_bytes()

    def replace(source: Path, target: Path) -> None:
        """Атомарно поставить ``source`` на место ``target``."""
        source.replace(target)


def read_text(path: Path, encoding: str = "utf-8") -> str:
    return read_bytes(path).decode(encoding)
