"""Сообщения настоящего ABI libmpv проходят через общий защищённый журнал."""

import ctypes
import io
import logging
from types import SimpleNamespace

import pytest

from mediadl.utils.logging import SecretFilter
from mediadl.watch import player


class NativeLogMessage(ctypes.Structure):
    """mpv_event_log_message из client.h, включая завершающее log_level."""

    _fields_ = [
        ("prefix", ctypes.c_char_p), ("level", ctypes.c_char_p),
        ("text", ctypes.c_char_p), ("log_level", ctypes.c_int),
    ]


@pytest.mark.parametrize("severity,expected", [(b"warn", "WARNING"), (b"error", "ERROR"), (b"fatal", "ERROR")])
def test_native_mpv_log_event_is_logged_and_filtered_not_returned(severity, expected):
    """Событие типа 2 даёт диагностику, а FILE_LOADED остаётся обычным событием."""
    message = NativeLogMessage(b"ffmpeg", severity, b"failed https://example.test/private-key?token=access123\n", 30)
    events = [
        player._MpvEvent(2, 0, 0, ctypes.cast(ctypes.pointer(message), ctypes.c_void_p)),
        player._MpvEvent(player.MPV_EVENT_FILE_LOADED, 0, 0, None),
        player._MpvEvent(0, 0, 0, None),
    ]
    pending = iter(events)
    handle = player.MpvHandle.__new__(player.MpvHandle)
    handle._handle = 1
    handle._library = SimpleNamespace(mpv_wait_event=lambda *_args: ctypes.pointer(next(pending)))
    output = io.StringIO()
    handler = logging.StreamHandler(output)
    handler.setFormatter(logging.Formatter("%(levelname)s %(message)s"))
    handler.addFilter(SecretFilter())
    player.log.addHandler(handler)
    try:
        result = handle.events()
    finally:
        player.log.removeHandler(handler)
        handler.close()
        handle._handle = None
    assert result == [player.MPV_EVENT_FILE_LOADED]
    text = output.getvalue()
    assert expected in text and "ffmpeg" in text and "failed" in text
    assert "private-key" not in text and "access123" not in text


def test_null_mpv_log_payload_does_not_stop_event_drain():
    """Отсутствующее data не разыменовывается и не скрывает следующие события."""
    events = iter([player._MpvEvent(2, 0, 0, None), player._MpvEvent(8, 0, 0, None), player._MpvEvent(0, 0, 0, None)])
    handle = player.MpvHandle.__new__(player.MpvHandle)
    handle._handle = 1
    handle._library = SimpleNamespace(mpv_wait_event=lambda *_args: ctypes.pointer(next(events)))
    try:
        assert handle.events() == [8]
    finally:
        handle._handle = None
