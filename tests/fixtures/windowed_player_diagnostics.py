"""Actual product diagnostic helper inside a disposable Windows GUI binary."""
import ctypes
import json
import logging
import os
import sys
from ctypes import wintypes
from pathlib import Path

from mediadl.utils import processes
from mediadl.watch.player_diagnostics import PlayerLogHandler

kernel = ctypes.WinDLL("kernel32", use_last_error=True)
kernel.GetConsoleWindow.restype = wintypes.HWND
kernel.GetStdHandle.argtypes = [wintypes.DWORD]
kernel.GetStdHandle.restype = wintypes.HANDLE
kernel.WriteFile.argtypes = [wintypes.HANDLE, ctypes.c_void_p, wintypes.DWORD,
                            ctypes.POINTER(wintypes.DWORD), ctypes.c_void_p]
kernel.WriteFile.restype = wintypes.BOOL
kernel.GetCurrentProcess.restype = wintypes.HANDLE
kernel.GetProcessHandleCount.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
kernel.GetProcessHandleCount.restype = wintypes.BOOL
mode = sys.argv[1]
if mode == "nonpipe":
    try:
        descriptor = processes.stderr_pipe_descriptor()
    except OSError:
        print("owned nonpipe refused", flush=True)
        raise SystemExit(0) from None
    os.close(descriptor)
    raise SystemExit(90)


def handles():
    count = wintypes.DWORD()
    if not kernel.GetProcessHandleCount(kernel.GetCurrentProcess(), ctypes.byref(count)):
        raise ctypes.WinError(ctypes.get_last_error())
    return count.value


if mode == "setup-failure":
    import msvcrt
    original = msvcrt.open_osfhandle
    before = handles()

    def refused(*_arguments):
        raise OSError(50, "owned descriptor adoption refused")

    msvcrt.open_osfhandle = refused
    try:
        for _ in range(8):
            try:
                processes.stderr_pipe_descriptor()
            except OSError:
                pass
            else:
                raise SystemExit(91)
    finally:
        msvcrt.open_osfhandle = original
    if handles() != before:
        raise SystemExit(92)

handler = PlayerLogHandler()
logger = logging.getLogger("owned.windowed.product")
logger.setLevel(logging.DEBUG)
logger.propagate = False
logger.addHandler(handler)
logger.warning("owned product windowed кириллица " + json.dumps({
    "frozen": bool(getattr(sys, "frozen", False)),
    "console": bool(kernel.GetConsoleWindow()),
    "inheritable": os.get_inheritable(handler._descriptor),
    "source_module": str(processes.__file__),
    "mode": mode,
}))
data = b"owned native WriteFile before GUI\n"
written = wintypes.DWORD()
if not kernel.WriteFile(kernel.GetStdHandle((-12) & 0xffffffff), data, len(data),
                        ctypes.byref(written), None) or written.value != len(data):
    raise SystemExit(93)
native = ctypes.CDLL(str(Path(sys._MEIPASS) / "NativeStderr.dll"))
native.fixture_fprintf.restype = ctypes.c_int
if native.fixture_fprintf() <= 0:
    raise SystemExit(94)
from PySide6.QtCore import qWarning  # noqa: E402 -- prove native output before Qt import

qWarning("owned Qt warning before QGuiApplication")
if mode == "crash":
    def early_exception(kind, value, tb):
        logger.error("owned early frozen exception", exc_info=(kind, value, tb))
        handler.flush()
        os._exit(23)
    sys.excepthook = early_exception
    raise RuntimeError("owned product early crash")
if mode == "flood":
    for number in range(1000):
        logger.warning("owned frozen flood %s %s", number, "x" * 2000)
handler.flush()
handler.close()
