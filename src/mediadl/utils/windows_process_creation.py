"""Atomic Win32 creation for the existing Job owner, with no reaper of its own.

CPython's Windows Popen exposes only HANDLE_LIST. JOB_LIST must be part of
CreateProcessW itself: assigning a suspended child afterwards leaves a gap
when its creator dies. Both ordinary tools and the LPAC media policy use
these same native structures, attribute lifetime and creation cleanup.
"""

from __future__ import annotations

import ctypes
import inspect
import os
import subprocess
import sys
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from ctypes import wintypes
from typing import Any, cast

SUSPENDED = 0x00000004
UNICODE_ENVIRONMENT = 0x00000400
EXTENDED_STARTUPINFO = 0x00080000
HANDLE_LIST = 0x00020002
JOB_LIST = 0x0002000D
_EXECUTE_PARAMETERS = (
    "self", "args", "executable", "preexec_fn", "close_fds", "pass_fds", "cwd", "env",
    "startupinfo", "creationflags", "shell", "p2cread", "p2cwrite", "c2pread", "c2pwrite",
    "errread", "errwrite", "unused_restore_signals", "unused_gid", "unused_gids",
    "unused_uid", "unused_umask", "unused_start_new_session", "unused_process_group",
)


class StartupInfo(ctypes.Structure):
    _fields_ = [
        ("cb", wintypes.DWORD), ("reserved", wintypes.LPWSTR),
        ("desktop", wintypes.LPWSTR), ("title", wintypes.LPWSTR),
        *[(name, wintypes.DWORD) for name in ("x", "y", "width", "height", "chars_x", "chars_y", "fill", "flags")],
        ("show", wintypes.WORD), ("reserved_size", wintypes.WORD),
        ("reserved_bytes", ctypes.POINTER(ctypes.c_byte)),
        ("stdin", wintypes.HANDLE), ("stdout", wintypes.HANDLE), ("stderr", wintypes.HANDLE),
    ]


class StartupInfoEx(ctypes.Structure):
    _fields_ = [("startup", StartupInfo), ("attributes", wintypes.LPVOID)]


class ProcessInfo(ctypes.Structure):
    _fields_ = [("process", wintypes.HANDLE), ("thread", wintypes.HANDLE),
                ("pid", wintypes.DWORD), ("tid", wintypes.DWORD)]


class WindowsCreation:
    def __init__(self) -> None:
        if sys.platform != "win32" or sys.version_info[:2] != (3, 12):
            raise OSError("Native process creation requires Windows and CPython 3.12")
        if tuple(inspect.signature(cast(Any, subprocess.Popen)._execute_child).parameters) != _EXECUTE_PARAMETERS:
            raise OSError("Unsupported Popen creation contract")
        self.kernel = ctypes.WinDLL("kernel32", use_last_error=True, winmode=0x800)
        pointer = wintypes.LPVOID
        size_pointer = ctypes.POINTER(ctypes.c_size_t)
        self._bind(self.kernel, "CloseHandle", [wintypes.HANDLE], wintypes.BOOL)
        self._bind(self.kernel, "TerminateProcess", [wintypes.HANDLE, wintypes.UINT], wintypes.BOOL)
        self._bind(self.kernel, "WaitForSingleObject", [wintypes.HANDLE, wintypes.DWORD], wintypes.DWORD)
        self._bind(self.kernel, "CompareStringOrdinal", [wintypes.LPCWSTR, ctypes.c_int,
                   wintypes.LPCWSTR, ctypes.c_int, wintypes.BOOL], ctypes.c_int)
        self._bind(self.kernel, "InitializeProcThreadAttributeList",
                   [pointer, wintypes.DWORD, wintypes.DWORD, size_pointer], wintypes.BOOL)
        self._bind(self.kernel, "UpdateProcThreadAttribute", [pointer, wintypes.DWORD, ctypes.c_size_t,
                   pointer, ctypes.c_size_t, pointer, size_pointer], wintypes.BOOL)
        self._bind(self.kernel, "DeleteProcThreadAttributeList", [pointer], None)
        self._bind(self.kernel, "CreateProcessW", [wintypes.LPCWSTR, wintypes.LPWSTR,
                   pointer, pointer, wintypes.BOOL, wintypes.DWORD, pointer, wintypes.LPCWSTR,
                   ctypes.POINTER(StartupInfoEx), ctypes.POINTER(ProcessInfo)], wintypes.BOOL)

    @staticmethod
    def _bind(library: Any, name: str, arguments: list[Any], result: Any) -> None:
        function = getattr(library, name)
        function.argtypes, function.restype = arguments, result

    @staticmethod
    def checked(ok: Any) -> None:
        if not ok:
            raise ctypes.WinError(ctypes.get_last_error())

    @contextmanager
    def attribute_list(self, values: list[tuple[int, Any]]) -> Iterator[Any]:
        size = ctypes.c_size_t()
        self.kernel.InitializeProcThreadAttributeList(None, len(values), 0, ctypes.byref(size))
        if ctypes.get_last_error() != 122 or not size.value:
            raise ctypes.WinError(ctypes.get_last_error())
        storage = ctypes.create_string_buffer(size.value)
        self.checked(self.kernel.InitializeProcThreadAttributeList(storage, len(values), 0, ctypes.byref(size)))
        try:
            # values and their backing arrays remain alive through creation.
            for key, value in values:
                self.checked(self.kernel.UpdateProcThreadAttribute(storage, 0, key, ctypes.byref(value),
                                                                    ctypes.sizeof(value), None, None))
            yield storage
        finally:
            self.kernel.DeleteProcThreadAttributeList(storage)

    @contextmanager
    def created(self, executable: str | None, command: str, *, flags: int,
                environment: str | None, directory: str | None, attributes: Any,
                stdio: tuple[int, int, int] | None, inherit_handles: bool) -> Iterator[ProcessInfo]:
        startup, process = StartupInfoEx(), ProcessInfo()
        startup.startup.cb = ctypes.sizeof(startup)
        startup.attributes = ctypes.cast(attributes, wintypes.LPVOID)
        if stdio is not None:
            startup.startup.flags = 0x100  # STARTF_USESTDHANDLES
            startup.startup.stdin, startup.startup.stdout, startup.startup.stderr = stdio
        command_buffer = ctypes.create_unicode_buffer(command)
        env_buffer = ctypes.create_unicode_buffer(environment) if environment is not None else None
        try:
            self.checked(self.kernel.CreateProcessW(executable, command_buffer, None, None, inherit_handles,
                flags | EXTENDED_STARTUPINFO | UNICODE_ENVIRONMENT, env_buffer, directory,
                ctypes.byref(startup), ctypes.byref(process)))
            yield process
        finally:
            if process.thread:
                self.kernel.CloseHandle(process.thread)
            # Only untransferred creation failures are ours. After transfer,
            # Popen and the pre-existing Job owner own cancellation and reap.
            if process.process:
                self.kernel.TerminateProcess(process.process, 1)
                self.kernel.WaitForSingleObject(process.process, 5000)
                self.kernel.CloseHandle(process.process)

    @staticmethod
    def transfer(process: ProcessInfo, target: subprocess.Popen[Any]) -> None:
        handle = cast(Any, subprocess).Handle(process.process)
        cast(Any, target)._handle = handle
        target.pid = int(process.pid)
        cast(Any, target)._child_created = True
        process.process = None


def _environment(values: Mapping[Any, Any] | None, api: WindowsCreation) -> str | None:
    if values is None:
        return None  # Let Windows inherit the caller's environment unchanged.
    import _winapi

    entries: list[tuple[str, str]] = []
    for raw_key, raw_value in values.items():
        key, value = os.fsdecode(raw_key), os.fsdecode(raw_value)
        if not key or "\0" in key or "=" in key[1:] or "\0" in value:
            raise ValueError("Invalid process environment entry")
        entries.append((key, value))
    # Match CPython 3.12's CreateProcess environment normalization: stable
    # invariant-case ordering, then keep the last case-insensitive duplicate.
    # Python upper/casefold can merge names Windows distinguishes (e.g. ß/ss).
    entries.sort(key=lambda entry: _winapi.LCMapStringEx(
        _winapi.LOCALE_NAME_INVARIANT, _winapi.LCMAP_UPPERCASE, entry[0]))
    normalized = []
    for index, (key, value) in enumerate(entries):
        if index + 1 < len(entries):
            comparison = api.kernel.CompareStringOrdinal(key, -1, entries[index + 1][0], -1, True)
            api.checked(comparison)
            if comparison == 2:  # CSTR_EQUAL: the later entry wins.
                continue
        normalized.append(f"{key}={value}")
    return "\0".join(normalized) + "\0\0"


class _AtomicPopen(subprocess.Popen[Any]):
    def __init__(self, *args: Any, _owned_job: int, **kwargs: Any) -> None:
        if type(_owned_job) is not int or _owned_job <= 0:
            raise ValueError("Atomic creation requires the existing Job handle")
        self._creation = WindowsCreation()
        self._job = _owned_job
        super().__init__(*args, **kwargs)

    def _execute_child(self, args: Any, executable: Any, preexec_fn: Any, close_fds: bool,
                       pass_fds: Any, cwd: Any, env: Any, startupinfo: Any, creationflags: int,
                       shell: bool, p2cread: Any, p2cwrite: Any, c2pread: Any, c2pwrite: Any,
                       errread: Any, errwrite: Any, unused_restore_signals: Any, unused_gid: Any,
                       unused_gids: Any, unused_uid: Any, unused_umask: Any,
                       unused_start_new_session: Any, unused_process_group: Any) -> None:
        del unused_restore_signals, unused_gid, unused_gids, unused_uid, unused_umask
        del unused_start_new_session, unused_process_group
        try:
            if shell or preexec_fn is not None or pass_fds or not close_fds or startupinfo is not None:
                raise ValueError("Owned tools require a closed standard-handle launch")
            if not creationflags & SUSPENDED or creationflags & (0x3 | 0x01000000):
                raise ValueError("Owned tools require suspended creation without debug or breakaway")
            command = args if isinstance(args, str) else subprocess.list2cmdline(
                [args] if isinstance(args, (bytes, os.PathLike)) else args)
            binary = os.fsdecode(executable) if executable is not None else None
            directory = os.fsdecode(cwd) if cwd is not None else None
            if len(command) >= 32767 or any("\0" in text for text in (command, binary or "", directory or "")):
                raise ValueError("Invalid process command or directory")
            stdio = (int(p2cread), int(c2pwrite), int(errwrite))
            use_stdio = -1 not in stdio
            handles = self._filter_handle_list(list(stdio)) if use_stdio else []  # type: ignore[attr-defined]
            values = [(JOB_LIST, (wintypes.HANDLE * 1)(self._job))]
            if handles:
                values.append((HANDLE_LIST, (wintypes.HANDLE * len(handles))(*handles)))
            environment = _environment(env, self._creation)
            sys.audit("subprocess.Popen", binary, command, directory, env)
            with self._creation.attribute_list(values) as attributes, self._creation.created(
                binary, command, flags=creationflags, environment=environment, directory=directory,
                attributes=attributes, stdio=stdio if use_stdio else None, inherit_handles=bool(handles),
            ) as process:
                self._creation.transfer(process, self)
        finally:
            cast(Any, self)._close_pipe_fds(p2cread, p2cwrite, c2pread, c2pwrite, errread, errwrite)


def popen(*args: Any, **kwargs: Any) -> subprocess.Popen[Any]:
    """Creation factory only; the caller supplies and retains its existing Job."""
    return _AtomicPopen(*args, **kwargs)
