"""Blocking child-side peer of the player IPC for disposable actor processes.

Stdlib only: actors may run on the base interpreter. Tests copy this file next
to their actor script. ``Peer("stdio")`` takes the actual private channel from
stdin with the production ``player_channel.take_child_channel()`` and speaks
over it (Windows: overlapped I/O on the pipe handle, Linux: the socketpair
end). ``Peer("<port>")`` connects to an immutable TCP baseline instead, so
the same scenario runs against either transport and fails by behaviour.
"""
from __future__ import annotations

import atexit
import contextlib
import os
import socket
import stat
import struct
import sys

# BROKEN_PIPE, NO_DATA, PIPE_NOT_CONNECTED, OPERATION_ABORTED: end of stream.
_ENDED = {109, 232, 233, 995}


class MediaReader:
    """A controlled actor's independent reader of the actual byte channel.

    The header layout is declared here from the wire contract, not imported
    from the broker. An immutable pre-media-channel actor has stdout=NUL and
    continues reading its direct file, the behaviour that revision shipped.
    """

    header = struct.Struct("<BIIQI")

    def __init__(self):
        from mediadl.watch import player_channel

        self.channel = None
        self.next_stream = 0
        try:
            descriptor = player_channel.take_child_channel(1)
        except (OSError, TypeError):
            return  # The old product has no inherited media endpoint.
        self.channel = player_channel.Duplex(descriptor)
        atexit.register(self.channel.close)

    def read_prefix(self, message: dict) -> bytes:
        url = message.get("url", "")
        if not url.startswith("mda://"):
            from pathlib import Path

            return Path(url).read_bytes()[:64]
        assert self.channel is not None, "opaque LOAD without the inherited media channel"
        descriptions = {item["url"]: item["size"] for item in message["sources"]}
        size = descriptions[url]
        assert isinstance(size, int) and size >= 0
        self.next_stream += 1
        stream = self.next_stream
        identifier = url.removeprefix("mda://").split("/", 1)[0].encode("ascii")
        assert len(identifier) == 32
        self.channel.write_all(self.header.pack(1, stream, 0, 0, 32) + identifier)
        count = min(size, 64)
        self.channel.write_all(self.header.pack(2, stream, 1, 0, count or 1))
        kind, actual_stream, sequence, offset, length = self.header.unpack(
            self.channel.read_exact(self.header.size))
        assert (kind, actual_stream, sequence, offset) == (5, stream, 1, 0)
        assert length == count
        payload = self.channel.read_exact(length)
        self.channel.write_all(self.header.pack(4, stream, 0, 0, 0))
        return payload


def stdin_facts() -> dict:
    """What fd 0 / the standard input handle is, without reading it."""
    facts: dict = {}
    if sys.platform == "win32":
        import ctypes
        from ctypes import wintypes

        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.GetStdHandle.restype = wintypes.HANDLE
        kernel.GetStdHandle.argtypes = [wintypes.DWORD]
        kernel.GetFileType.restype = wintypes.DWORD
        kernel.GetFileType.argtypes = [wintypes.HANDLE]
        handle = kernel.GetStdHandle(0xFFFFFFF6)
        # 1 disk, 2 character device (NUL), 3 pipe.
        facts["std_handle_type"] = int(kernel.GetFileType(handle)) if handle else None
        try:
            import msvcrt

            facts["fd0_type"] = int(kernel.GetFileType(msvcrt.get_osfhandle(0)))
        except OSError:
            facts["fd0_type"] = None
        facts["channel"] = facts["std_handle_type"] == 3
        return facts
    try:
        mode = os.fstat(0).st_mode
    except OSError:
        facts.update(fd0=None, channel=False)
        return facts
    facts.update(fd0="socket" if stat.S_ISSOCK(mode) else "char" if stat.S_ISCHR(mode)
                 else "fifo" if stat.S_ISFIFO(mode) else "other")
    facts["channel"] = facts["fd0"] == "socket"
    return facts


def stdin_reads_eof() -> bool:
    """fd 0 reads end of file at once (the null device), never channel bytes."""
    return os.read(0, 4096) == b"" and sys.stdin.read() == ""


def _kernel():
    import ctypes
    from ctypes import wintypes

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateFileW.restype = wintypes.HANDLE
    kernel.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
                                   wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
    kernel.CloseHandle.restype = wintypes.BOOL
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel.GetHandleInformation.restype = wintypes.BOOL
    kernel.GetHandleInformation.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
    kernel.GetFileType.restype = wintypes.DWORD
    kernel.GetFileType.argtypes = [wintypes.HANDLE]
    kernel.GetFileInformationByHandleEx.restype = wintypes.BOOL
    kernel.GetFileInformationByHandleEx.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p,
                                                    wintypes.DWORD]
    kernel.WriteFile.restype = wintypes.BOOL
    kernel.WriteFile.argtypes = [wintypes.HANDLE, ctypes.c_char_p, wintypes.DWORD,
                                 ctypes.POINTER(wintypes.DWORD), wintypes.LPVOID]
    return kernel


def _pipe_name(kernel, handle: int) -> str | None:
    import ctypes

    buffer = ctypes.create_string_buffer(4 + 2 * 1024)
    if not kernel.GetFileInformationByHandleEx(handle, 2, buffer, len(buffer)):  # FileNameInfo
        return None
    length = int.from_bytes(buffer.raw[:4], "little")
    return buffer.raw[4:4 + length].decode("utf-16-le", errors="replace")


def inherited_channels(gui_pid: int) -> list[dict]:
    """Handles/fds of this process that are a player channel of ``gui_pid``.

    Windows: every valid pipe handle whose name is a ``mda-player-`` pipe (an
    anonymous stderr pipe of the same parent is not a channel). Linux: every
    socket fd whose peer credentials name ``gui_pid`` (a socketpair records
    its creator).
    """
    found: list[dict] = []
    if sys.platform == "win32":
        import ctypes
        from ctypes import wintypes

        kernel = _kernel()
        flags = wintypes.DWORD()
        for value in range(4, 1 << 16, 4):
            if not kernel.GetHandleInformation(value, ctypes.byref(flags)):
                continue
            if kernel.GetFileType(value) != 3:
                continue
            name = _pipe_name(kernel, value)
            if name and name.lstrip("\\").startswith("mda-player-"):
                found.append({"handle": value, "name": name})
        return found
    import struct

    for entry in os.listdir("/proc/self/fd"):  # noqa: PTH208 - descriptor numbers, not files
        descriptor = int(entry)
        try:
            if not stat.S_ISSOCK(os.fstat(descriptor).st_mode):
                continue
            probe = socket.socket(fileno=os.dup(descriptor))
        except OSError:
            continue
        try:
            if probe.family != socket.AF_UNIX:
                continue
            credentials = probe.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i"))
            pid, _uid, _gid = struct.unpack("3i", credentials)
            if pid == gui_pid:
                found.append({"fd": descriptor, "peer_pid": pid})
        except OSError:
            continue
        finally:
            probe.close()
    return found


def reach(endpoints: dict) -> list[dict]:
    """Every way a same-user process could try to reach the GUI's player IPC.

    ``endpoints``: ``token`` (as readable from the player's argv), ``pipes``
    (listed ``\\\\.\\pipe\\mda-player-*`` names), ``tcp`` (loopback LISTEN
    endpoints of the GUI) and ``paths`` (Linux ``/proc/<gui>/fd/<n>``). An
    opened endpoint also receives HELLO with the token and a forged STATE.
    """
    import json

    hello = (json.dumps({"t": "hello", "token": endpoints.get("token", "")}) + "\n").encode()
    forged = b'{"t":"state","position":999.0,"duration":1000.0,"ready":true,"paused":false,"applied":999999}\n'
    results: list[dict] = []
    for name in endpoints.get("pipes", []):
        if sys.platform != "win32":
            continue
        import ctypes
        from ctypes import wintypes

        kernel = _kernel()
        handle = kernel.CreateFileW(name, 0xC0000000, 0, None, 3, 0, None)
        error = ctypes.get_last_error()
        opened = handle not in (None, 0, wintypes.HANDLE(-1).value)
        if opened:
            written = wintypes.DWORD()
            kernel.WriteFile(handle, hello + forged, len(hello + forged), ctypes.byref(written), None)
            kernel.CloseHandle(handle)
        results.append({"pipe": name.rsplit("\\", 1)[-1], "opened": opened, "error": None if opened else error})
    for host, port in endpoints.get("tcp", []):
        try:
            connection = socket.create_connection((host, int(port)), timeout=2)
        except OSError as error:
            results.append({"tcp": int(port), "opened": False, "error": error.errno})
            continue
        try:
            with contextlib.suppress(OSError):
                connection.sendall(hello + forged)
            results.append({"tcp": int(port), "opened": True, "error": None})
        finally:
            connection.close()
    for path in endpoints.get("paths", []):
        try:
            descriptor = os.open(path, os.O_RDWR)
        except OSError as error:
            results.append({"path": path, "opened": False, "error": error.errno})
            continue
        with contextlib.suppress(OSError):
            os.write(descriptor, hello + forged)
        os.close(descriptor)
        results.append({"path": path, "opened": True, "error": None})
    return results


class Peer:
    def __init__(self, transport: str) -> None:
        self.transport = transport
        self.handle: int | None = None
        self.sock: socket.socket | None = None
        self._reading = None
        if transport == "stdio":
            from mediadl.watch import player_channel

            descriptor = player_channel.take_child_channel()
            if sys.platform == "win32":
                self.handle = descriptor
            else:
                self.sock = socket.socket(fileno=descriptor)
        else:
            self.sock = socket.create_connection(("127.0.0.1", int(transport)), timeout=10)
        atexit.register(self.close)

    def send(self, data: bytes, timeout: float | None = None) -> int:
        """Write ``data``; the count written before ``timeout`` (None: all)."""
        if self.sock is not None:
            self.sock.settimeout(timeout)
            sent = 0
            try:
                while sent < len(data):
                    sent += self.sock.send(data[sent:])
            except (TimeoutError, BlockingIOError):
                pass
            return sent
        import _winapi

        overlapped, error = _winapi.WriteFile(self.handle, data, overlapped=True)
        if error == _winapi.ERROR_IO_PENDING:
            wait = _winapi.INFINITE if timeout is None else max(0, int(timeout * 1000))
            if _winapi.WaitForSingleObject(overlapped.event, wait) != 0:
                overlapped.cancel()
        written, _error = overlapped.GetOverlappedResult(True)
        return written

    def send_all(self, data: bytes) -> None:
        try:
            written = self.send(data)
        except OSError as error:
            raise BrokenPipeError("player channel closed") from error
        if written != len(data):
            raise BrokenPipeError("player channel accepted a partial frame")

    def recv(self, timeout: float | None) -> bytes | None:
        """Bytes; ``b""`` at end of stream; ``None`` when nothing came in time."""
        if self.sock is not None:
            self.sock.settimeout(timeout)
            try:
                return self.sock.recv(65536)
            except TimeoutError:
                return None
            except (ConnectionResetError, BrokenPipeError):
                return b""
        import _winapi

        try:
            if self._reading is None:
                self._reading, error = _winapi.ReadFile(self.handle, 65536, overlapped=True)
                pending = error == _winapi.ERROR_IO_PENDING
            else:
                pending = True
            if pending:
                wait = _winapi.INFINITE if timeout is None else max(0, int(timeout * 1000))
                if _winapi.WaitForSingleObject(self._reading.event, wait) != 0:
                    return None
            reading, self._reading = self._reading, None
            reading.GetOverlappedResult(True)
            return bytes(reading.getbuffer())
        except OSError as error:
            self._reading = None
            if getattr(error, "winerror", None) in _ENDED:
                return b""
            raise

    def close(self) -> None:
        if self.sock is not None:
            self.sock.close()
            self.sock = None
        if self.handle is not None:
            import _winapi

            if self._reading is not None:
                self._reading.cancel()
                with contextlib.suppress(OSError):
                    self._reading.GetOverlappedResult(True)
                self._reading = None
            _winapi.CloseHandle(self.handle)
            self.handle = None
