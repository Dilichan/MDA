"""Observer-side facts about the player's private IPC channel on the real OS.

Read-only helpers for tests: what the parent's end is (a named single-instance
pipe on Windows, an unnamed AF_UNIX socketpair end on Linux), whether another
opener can attach to it, and which loopback TCP endpoints a process holds.
Nothing here connects to the player except the explicit open attempts.
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

PIPE_ROOT = "\\\\.\\pipe\\"
PIPE_PREFIX = "mda-player-"
# ACCESS_DENIED, PIPE_BUSY: a refused opener; FILE_NOT_FOUND once the pipe is gone.
REFUSED = {5, 231, 2}


def _kernel():
    import ctypes
    from ctypes import wintypes

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.GetFileInformationByHandleEx.restype = wintypes.BOOL
    kernel.GetFileInformationByHandleEx.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p,
                                                    wintypes.DWORD]
    kernel.CreateFileW.restype = wintypes.HANDLE
    kernel.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
                                   wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
    kernel.CloseHandle.restype = wintypes.BOOL
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    return kernel


def pipe_name(descriptor: int) -> str:
    """Full ``\\\\.\\pipe\\...`` name of a Windows pipe handle (FileNameInfo)."""
    import ctypes

    kernel = _kernel()
    buffer = ctypes.create_string_buffer(4 + 2 * 1024)
    if not kernel.GetFileInformationByHandleEx(descriptor, 2, buffer, len(buffer)):
        raise ctypes.WinError(ctypes.get_last_error())
    length = int.from_bytes(buffer.raw[:4], "little")
    return PIPE_ROOT + buffer.raw[4:4 + length].decode("utf-16-le").lstrip("\\")


def open_pipe(name: str) -> dict:
    """One foreign-style open of ``name``; the handle is closed at once if it opened."""
    import ctypes
    from ctypes import wintypes

    kernel = _kernel()
    handle = kernel.CreateFileW(name, 0xC0000000, 0, None, 3, 0, None)
    error = ctypes.get_last_error()
    opened = handle not in (None, 0, wintypes.HANDLE(-1).value)
    if opened:
        kernel.CloseHandle(handle)
    return {"name": name.rsplit("\\", 1)[-1], "opened": opened, "error": None if opened else error}


def listed_player_pipes() -> set[str]:
    """Names of the player pipes this session can see (listing never connects)."""
    if sys.platform != "win32":
        return set()
    names = os.listdir(PIPE_ROOT)  # noqa: PTH208 - the pipe namespace is listed by name only
    return {PIPE_ROOT + name for name in names if name.startswith(PIPE_PREFIX)}


def pipe_dacl(descriptor: int) -> str:
    """SDDL of the pipe's DACL as Windows reports it for this handle."""
    import ctypes
    from ctypes import wintypes

    advapi = ctypes.WinDLL("advapi32", use_last_error=True)
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    advapi.GetSecurityInfo.restype = wintypes.DWORD
    advapi.GetSecurityInfo.argtypes = [wintypes.HANDLE, ctypes.c_int, wintypes.DWORD, wintypes.LPVOID,
                                       wintypes.LPVOID, ctypes.POINTER(wintypes.LPVOID), wintypes.LPVOID,
                                       ctypes.POINTER(wintypes.LPVOID)]
    advapi.ConvertSecurityDescriptorToStringSecurityDescriptorW.restype = wintypes.BOOL
    advapi.ConvertSecurityDescriptorToStringSecurityDescriptorW.argtypes = [
        wintypes.LPVOID, wintypes.DWORD, wintypes.DWORD, ctypes.POINTER(wintypes.LPWSTR), wintypes.LPVOID]
    kernel.LocalFree.restype = wintypes.HLOCAL
    kernel.LocalFree.argtypes = [wintypes.HLOCAL]
    dacl, descriptor_out = wintypes.LPVOID(), wintypes.LPVOID()
    status = advapi.GetSecurityInfo(descriptor, 6, 4, None, None, ctypes.byref(dacl), None,
                                    ctypes.byref(descriptor_out))  # SE_KERNEL_OBJECT, DACL
    if status:
        raise ctypes.WinError(status)
    text = wintypes.LPWSTR()
    try:
        if not advapi.ConvertSecurityDescriptorToStringSecurityDescriptorW(
                descriptor_out, 1, 4, ctypes.byref(text), None):
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            return str(text.value)
        finally:
            kernel.LocalFree(ctypes.cast(text, wintypes.LPVOID))
    finally:
        kernel.LocalFree(descriptor_out)


def pipe_instances(descriptor: int) -> dict:
    """Maximum and current instances of the pipe behind a server handle."""
    import ctypes
    from ctypes import wintypes

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.GetNamedPipeInfo.restype = wintypes.BOOL
    kernel.GetNamedPipeInfo.argtypes = [wintypes.HANDLE] + [ctypes.POINTER(wintypes.DWORD)] * 4
    kernel.GetNamedPipeHandleStateW.restype = wintypes.BOOL
    kernel.GetNamedPipeHandleStateW.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD),
                                                ctypes.POINTER(wintypes.DWORD), wintypes.LPVOID,
                                                wintypes.LPVOID, wintypes.LPWSTR, wintypes.DWORD]
    flags, out_size, in_size, maximum = (wintypes.DWORD() for _ in range(4))
    if not kernel.GetNamedPipeInfo(descriptor, ctypes.byref(flags), ctypes.byref(out_size),
                                   ctypes.byref(in_size), ctypes.byref(maximum)):
        raise ctypes.WinError(ctypes.get_last_error())
    state, current = wintypes.DWORD(), wintypes.DWORD()
    if not kernel.GetNamedPipeHandleStateW(descriptor, ctypes.byref(state), ctypes.byref(current),
                                           None, None, None, 0):
        raise ctypes.WinError(ctypes.get_last_error())
    return {"max": int(maximum.value), "current": int(current.value)}


def unix_socket_paths(descriptor: int) -> list[str]:
    """Linux: filesystem/abstract paths bound to this socket's inode (/proc/net/unix)."""
    inode = os.fstat(descriptor).st_ino
    paths = []
    with Path("/proc/net/unix").open(encoding="ascii", errors="replace") as table:
        next(table)
        for row in table:
            fields = row.split()
            if len(fields) >= 7 and fields[6] == str(inode) and len(fields) >= 8:
                paths.append(fields[7])
    return paths


def unnamed_local_stream(descriptor: int) -> bool:
    """Linux: the end is an AF_UNIX stream socket without any address."""
    import socket

    probe = socket.socket(fileno=os.dup(descriptor))
    try:
        return (probe.family == socket.AF_UNIX and probe.type == socket.SOCK_STREAM
                and probe.getsockname() in ("", b"") and probe.getpeername() in ("", b""))
    finally:
        probe.close()


def foreign_open_refused(player) -> bool:
    """Another opener cannot attach to the current private channel.

    Windows: the single pipe instance is already connected to its own
    client, so opening its name fails. Linux: a socketpair end has no name
    at all, and its only peer is the child's end.
    """
    descriptor = int(player._socket.socketDescriptor())
    if sys.platform == "win32":
        name = pipe_name(descriptor)
        assert name.startswith(PIPE_ROOT + PIPE_PREFIX), name
        attempt = open_pipe(name)
        return not attempt["opened"] and attempt["error"] in REFUSED
    return unnamed_local_stream(descriptor)


def tcp_endpoints(pid: int | None = None) -> dict[str, set]:
    """LISTEN and ESTABLISHED TCP endpoints of ``pid`` (default: this process)."""
    import psutil

    process = psutil.Process(pid or os.getpid())
    query = getattr(process, "net_connections", None) or process.connections
    found: dict[str, set] = {"listen": set(), "established": set()}
    for connection in query(kind="tcp"):
        local = (connection.laddr.ip, connection.laddr.port) if connection.laddr else None
        remote = (connection.raddr.ip, connection.raddr.port) if connection.raddr else None
        if connection.status == psutil.CONN_LISTEN:
            found["listen"].add(local)
        elif connection.status == psutil.CONN_ESTABLISHED:
            found["established"].add((local, remote))
    return found
