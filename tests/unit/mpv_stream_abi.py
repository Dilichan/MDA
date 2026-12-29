"""Independent libmpv stream ABI oracle; never loads a native library.

Layout and callbacks follow mpv v0.35.1 libmpv/stream_cb.h, including the
cancel callback added in client API 1.106. Pointer-bearing fields are invoked
through this independent declaration rather than a production structure.
"""
from __future__ import annotations

import ctypes
from collections.abc import Callable

Read = ctypes.CFUNCTYPE(ctypes.c_int64, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_uint64)
Seek = ctypes.CFUNCTYPE(ctypes.c_int64, ctypes.c_void_p, ctypes.c_int64)
Size = ctypes.CFUNCTYPE(ctypes.c_int64, ctypes.c_void_p)
Close = ctypes.CFUNCTYPE(None, ctypes.c_void_p)
Cancel = ctypes.CFUNCTYPE(None, ctypes.c_void_p)


class StreamInfo(ctypes.Structure):
    _fields_ = [
        ("cookie", ctypes.c_void_p), ("read", Read), ("seek", Seek),
        ("size", Size), ("close", Close), ("cancel", Cancel),
    ]


Open = ctypes.CFUNCTYPE(ctypes.c_int, ctypes.c_void_p, ctypes.c_char_p, ctypes.POINTER(StreamInfo))


class Function:
    """A callable function with the attributes assigned by ctypes binding."""

    def __init__(self, name: str, events: list, result=0, action: Callable | None = None):
        self.name, self.events, self.result, self.action = name, events, result, action
        self.restype = self.argtypes = None

    def __call__(self, *args):
        self.events.append((self.name, args))
        return self.action(*args) if self.action is not None else self.result


class Library:
    """Capture a real registered callback pointer, not the implementation's object."""

    def __init__(self, *, api: int = 0x20005, registration_result: int = 0, symbol: bool = True):
        self.events: list = []
        self.options: dict[str, str] = {}
        self.registration = None
        self.on_destroy: Callable | None = None
        for name, result in (
            ("mpv_create", 0x123456789), ("mpv_initialize", 0),
            ("mpv_terminate_destroy", None), ("mpv_request_log_messages", 0),
            ("mpv_set_property_string", 0), ("mpv_get_property_string", 0),
            ("mpv_free", None), ("mpv_set_property", 0), ("mpv_get_property", -10),
            ("mpv_command", 0), ("mpv_wait_event", None),
            ("mpv_client_api_version", api), ("mpv_error_string", b"synthetic library refusal"),
        ):
            setattr(self, name, Function(name, self.events, result))
        self.mpv_set_option_string = Function("mpv_set_option_string", self.events, action=self._option)
        self.mpv_terminate_destroy.action = self._destroy
        if symbol:
            self.mpv_stream_cb_add_ro = Function(
                "mpv_stream_cb_add_ro", self.events,
                action=lambda *args: self._register(registration_result, *args),
            )

    def _option(self, _handle, name, value):
        self.options[name.decode()] = value.decode()
        return 0

    def _register(self, result, handle, protocol, userdata, callback):
        pointer = ctypes.cast(callback, ctypes.c_void_p).value
        assert pointer and handle == 0x123456789
        self.registration = (handle, protocol, userdata, Open(pointer))
        return result

    def _destroy(self, handle):
        assert handle == 0x123456789
        if self.on_destroy is not None:
            self.on_destroy()

    def open(self, uri: str) -> tuple[int, StreamInfo]:
        assert self.registration is not None, "libmpv has no registered stream protocol"
        _handle, protocol, userdata, callback = self.registration
        assert protocol == b"mda"
        info = StreamInfo()
        result = callback(userdata, uri.encode("utf-8"), ctypes.byref(info))
        return result, info
