"""Private duplex IPC channel between the GUI and its player host.

It replaces the loopback TCP port. The parent creates one connected pair and
passes the child end as the player's stdin: nothing listens, no other
process can connect, and end of stream on either side means the peer is
gone. The control pair uses stdin and QLocalSocket; the separate media pair
uses stdout and cancellable worker I/O. The child takes and neutralises
both standard streams before starting libmpv. Stderr remains diagnostics.
The JSON contract, HELLO token and limits of ``player_ipc`` are unchanged.

Windows: a single-instance duplex overlapped byte pipe with a random name,
remote clients rejected and a protected owner-only DACL. The parent opens
the client end itself and requires the connected client to be its own
process before use, so a squatter fails closed. Linux: an AF_UNIX
socketpair. Process creation is unchanged: the owned launchers already pass
exactly the three stdio handles, which future OS isolation keeps as well.
"""

from __future__ import annotations

import os
import secrets
import socket
import stat
import sys
import threading
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from typing import Any, NamedTuple

# argv marker in place of the former TCP port: the channel is on stdin.
CHANNEL_ARGUMENT = "stdio"

_BUFFER_BYTES = 64 * 1024


class ChannelPair(NamedTuple):
    """``parent`` is owned by the caller until a socket adopts it;
    ``child`` is a CRT descriptor for ``Popen(stdin=...)``, closed after spawn."""

    parent: int
    child: int


class PeerClosedError(EOFError):
    """The peer closed before any bytes of the requested frame arrived."""


def create_pair() -> ChannelPair:
    if sys.platform == "win32":
        return _create_windows_pair()
    parent, child = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
    # PEP 446: both are non-inheritable; Popen dups the child end onto fd 0.
    return ChannelPair(parent.detach(), child.detach())


def close_parent(descriptor: int) -> None:
    """Close a parent end that no socket has adopted."""
    if sys.platform == "win32":
        import _winapi

        _winapi.CloseHandle(descriptor)
    else:
        os.close(descriptor)


def take_child_channel(standard: int = 0) -> int:
    """Take the selected stdio channel and point that stream at the null device.

    Returns a non-inheritable descriptor for ``QLocalSocket``. Anything that
    is not the expected stream refuses the start.
    """
    if standard not in (0, 1):
        raise ValueError("Player channels use stdin or stdout only")
    if sys.platform == "win32":
        return _take_windows_channel(standard)
    descriptor = os.dup(standard)  # Non-inheritable by default.
    try:
        if not stat.S_ISSOCK(os.fstat(descriptor).st_mode):
            raise OSError("Player channel is not a socket")
        probe = socket.socket(fileno=descriptor)
        try:
            if probe.family != socket.AF_UNIX or probe.type != socket.SOCK_STREAM:
                raise OSError("Player channel is not a local stream socket")
        finally:
            probe.detach()
        _neutralise_standard(standard)
    except BaseException:
        os.close(descriptor)
        raise
    return descriptor


def _neutralise_standard(standard: int) -> None:
    null = os.open(os.devnull, os.O_RDONLY if standard == 0 else os.O_WRONLY)
    try:
        os.dup2(null, standard)
    finally:
        os.close(null)


# ---------------------------------------------------------------- Windows

_PIPE_ACCESS_DUPLEX = 0x00000003
_FILE_FLAG_OVERLAPPED = 0x40000000
_FILE_FLAG_FIRST_PIPE_INSTANCE = 0x00080000
_PIPE_REJECT_REMOTE_CLIENTS = 0x00000008  # Byte type, byte read mode, blocking.
_PIPE_EOF_ERRORS = frozenset({109, 232, 233})  # BROKEN_PIPE, NO_DATA, PIPE_NOT_CONNECTED
_GENERIC_READ_WRITE = 0x80000000 | 0x40000000
_OPEN_EXISTING = 3
_FILE_TYPE_PIPE = 3
_DUPLICATE_SAME_ACCESS = 0x00000002
_STD_INPUT_HANDLE = 0xFFFFFFF6  # (DWORD)-10
# Owner Rights only, protected from inheritance: the default pipe DACL
# would also give Everyone read access while the pipe exists.
_OWNER_ONLY = "D:P(A;;GA;;;OW)"


def _windows_api() -> tuple[Any, Any]:
    if sys.platform != "win32":
        raise OSError("Windows player channel only")
    import ctypes
    from ctypes import wintypes

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    advapi = ctypes.WinDLL("advapi32", use_last_error=True)
    kernel.CreateNamedPipeW.restype = wintypes.HANDLE
    kernel.CreateNamedPipeW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.DWORD,
                                        wintypes.DWORD, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID]
    kernel.CreateFileW.restype = wintypes.HANDLE
    kernel.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
                                   wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
    kernel.GetNamedPipeClientProcessId.restype = wintypes.BOOL
    kernel.GetNamedPipeClientProcessId.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.ULONG)]
    kernel.GetStdHandle.restype = wintypes.HANDLE
    kernel.GetStdHandle.argtypes = [wintypes.DWORD]
    kernel.SetStdHandle.restype = wintypes.BOOL
    kernel.SetStdHandle.argtypes = [wintypes.DWORD, wintypes.HANDLE]
    kernel.GetFileType.restype = wintypes.DWORD
    kernel.GetFileType.argtypes = [wintypes.HANDLE]
    kernel.GetCurrentProcess.restype = wintypes.HANDLE
    kernel.DuplicateHandle.restype = wintypes.BOOL
    kernel.DuplicateHandle.argtypes = [wintypes.HANDLE, wintypes.HANDLE, wintypes.HANDLE,
                                       ctypes.POINTER(wintypes.HANDLE), wintypes.DWORD, wintypes.BOOL,
                                       wintypes.DWORD]
    kernel.CloseHandle.restype = wintypes.BOOL
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel.LocalFree.restype = wintypes.HLOCAL
    kernel.LocalFree.argtypes = [wintypes.HLOCAL]
    advapi.ConvertStringSecurityDescriptorToSecurityDescriptorW.restype = wintypes.BOOL
    advapi.ConvertStringSecurityDescriptorToSecurityDescriptorW.argtypes = [
        wintypes.LPCWSTR, wintypes.DWORD, ctypes.POINTER(wintypes.LPVOID), wintypes.LPVOID]
    return kernel, advapi


def _invalid(handle: int | None) -> bool:
    import ctypes

    # HANDLE results arrive as int or None; INVALID_HANDLE_VALUE is all ones.
    return handle is None or handle in (0, (1 << (8 * ctypes.sizeof(ctypes.c_void_p))) - 1)


def _create_windows_pair() -> ChannelPair:
    if sys.platform != "win32":
        raise OSError("Windows player channel only")
    import _winapi
    import ctypes
    import msvcrt
    from ctypes import wintypes

    kernel, advapi = _windows_api()

    class SecurityAttributes(ctypes.Structure):
        _fields_ = [("length", wintypes.DWORD), ("descriptor", wintypes.LPVOID),
                    ("inherit", wintypes.BOOL)]

    descriptor = wintypes.LPVOID()
    if not advapi.ConvertStringSecurityDescriptorToSecurityDescriptorW(
            _OWNER_ONLY, 1, ctypes.byref(descriptor), None):
        raise ctypes.WinError(ctypes.get_last_error())
    name = rf"\\.\pipe\mda-player-{secrets.token_hex(16)}"
    try:
        attributes = SecurityAttributes(ctypes.sizeof(SecurityAttributes), descriptor, False)
        server = kernel.CreateNamedPipeW(
            name, _PIPE_ACCESS_DUPLEX | _FILE_FLAG_OVERLAPPED | _FILE_FLAG_FIRST_PIPE_INSTANCE,
            _PIPE_REJECT_REMOTE_CLIENTS, 1, _BUFFER_BYTES, _BUFFER_BYTES, 0, ctypes.byref(attributes))
        error = ctypes.get_last_error()
    finally:
        kernel.LocalFree(descriptor)
    if _invalid(server):
        raise ctypes.WinError(error)
    client: int | None = None
    try:
        client = kernel.CreateFileW(
            name, _GENERIC_READ_WRITE, 0, None, _OPEN_EXISTING, _FILE_FLAG_OVERLAPPED, None)
        if _invalid(client):
            client = None
            raise ctypes.WinError(ctypes.get_last_error())
        overlapped = _winapi.ConnectNamedPipe(server, overlapped=True)
        _transferred, error = overlapped.GetOverlappedResult(True)
        if error:
            raise OSError(error, "Player channel did not connect")
        peer = wintypes.ULONG()
        if not kernel.GetNamedPipeClientProcessId(server, ctypes.byref(peer)):
            raise ctypes.WinError(ctypes.get_last_error())
        if peer.value != os.getpid():
            raise OSError("Player channel was connected by another process")
        child = msvcrt.open_osfhandle(client, 0)  # The descriptor now owns the handle.
    except BaseException:
        if client is not None:
            kernel.CloseHandle(client)
        kernel.CloseHandle(server)
        raise
    return ChannelPair(int(server), child)


def _take_windows_channel(standard: int = 0) -> int:
    if sys.platform != "win32":
        raise OSError("Windows player channel only")
    import ctypes
    import msvcrt
    from ctypes import wintypes

    kernel, _advapi = _windows_api()
    slot = _STD_INPUT_HANDLE if standard == 0 else 0xFFFFFFF5
    raw = kernel.GetStdHandle(slot)
    if _invalid(raw) or kernel.GetFileType(raw) != _FILE_TYPE_PIPE:
        raise OSError("Player channel is not a pipe")
    current = kernel.GetCurrentProcess()
    own = wintypes.HANDLE()
    if not kernel.DuplicateHandle(current, raw, current, ctypes.byref(own),
                                  0, False, _DUPLICATE_SAME_ACCESS):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        try:
            crt_handle: int | None = msvcrt.get_osfhandle(standard)
        except OSError:
            crt_handle = None  # A GUI executable may have no CRT descriptor 0.
        _neutralise_standard(standard)  # Closes the CRT descriptor and its handle.
        if not kernel.SetStdHandle(slot, msvcrt.get_osfhandle(standard)):
            raise ctypes.WinError(ctypes.get_last_error())
        if crt_handle != raw:
            kernel.CloseHandle(raw)
    except BaseException:
        kernel.CloseHandle(own)
        raise
    if own.value is None:
        raise OSError("Player channel handle is unavailable")
    return int(own.value)


class Duplex:
    """A worker-only channel with independently cancellable reads and writes.

    Closing requests cancellation without waiting on an I/O thread. The exact
    descriptor remains owned until the last registered operation finishes, so
    cancellation cannot act on a recycled Windows handle or Linux descriptor.
    """

    def __init__(self, descriptor: int) -> None:
        self._descriptor: int | None = descriptor
        self._socket = None if sys.platform == "win32" else socket.socket(fileno=descriptor)
        self._lock = threading.Lock()
        self._reading = threading.Lock()
        self._writing = threading.Lock()
        self._closed = False
        self._active = 0
        self._pending: set[Any] = set()

    @contextmanager
    def _operation(self) -> Iterator[int]:
        with self._lock:
            if self._closed or self._descriptor is None:
                raise OSError("Player media channel is closed")
            descriptor = self._descriptor
            self._active += 1
        try:
            yield descriptor
        finally:
            with self._lock:
                self._active -= 1
                self._close_if_idle()

    def _overlapped(self, descriptor: int, value: int | bytes) -> bytes | int:
        import _winapi
        import ctypes

        with self._lock:
            if self._closed:
                raise OSError("Player media channel is closed")
            if isinstance(value, int):
                operation, _status = _winapi.ReadFile(descriptor, value, overlapped=True)
            else:
                operation, _status = _winapi.WriteFile(descriptor, value, overlapped=True)
            self._pending.add(operation)
        try:
            count, error = operation.GetOverlappedResult(True)
            if error:
                raise ctypes.WinError(error)
            if isinstance(value, int):
                buffer = operation.getbuffer()
                return bytes(buffer)[:count] if buffer is not None else b""
            return count
        finally:
            with self._lock:
                self._pending.discard(operation)

    def read_exact(self, count: int) -> bytes:
        if type(count) is not int or not 0 <= count <= 1024 * 1024 + 128:
            raise ValueError("Player media read exceeds its frame budget")
        with self._reading, self._operation() as descriptor:
            result = bytearray()
            while len(result) < count:
                amount = min(64 * 1024, count - len(result))
                try:
                    block = (self._socket.recv(amount) if self._socket is not None
                             else self._overlapped(descriptor, amount))
                except OSError as error:
                    if self._socket is not None or getattr(error, "winerror", None) not in _PIPE_EOF_ERRORS:
                        raise
                    block = b""
                if not isinstance(block, bytes):
                    raise OSError("Player media channel did not return bytes")
                if not block:
                    if result:
                        raise EOFError("Player media channel ended inside a frame")
                    raise PeerClosedError("Player media channel closed")
                result.extend(block)
            return bytes(result)

    def write_all(self, data: bytes) -> None:
        if len(data) > 1024 * 1024 + 128:
            raise ValueError("Player media write exceeds its frame budget")
        with self._writing, self._operation() as descriptor:
            offset = 0
            while offset < len(data):
                block = data[offset:offset + 64 * 1024]
                count = (self._socket.send(block) if self._socket is not None
                         else self._overlapped(descriptor, block))
                if not isinstance(count, int) or count <= 0:
                    raise OSError("Player media channel did not write a frame")
                offset += count

    def _close_if_idle(self) -> None:
        if not self._closed or self._active or self._descriptor is None:
            return
        if self._socket is not None:
            self._socket.close()
        else:
            close_parent(self._descriptor)
        self._descriptor = None

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            if self._socket is not None:
                with suppress(OSError):
                    self._socket.shutdown(socket.SHUT_RDWR)
            for operation in self._pending:
                with suppress(OSError):
                    operation.cancel()
            self._close_if_idle()

    @property
    def drained(self) -> bool:
        with self._lock:
            return self._descriptor is None
