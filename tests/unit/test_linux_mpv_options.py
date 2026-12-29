"""Опции сборки mpv без Lua: совместимость Linux не меняет Windows."""

from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from mediadl.watch import player


@pytest.mark.parametrize("platform", ["linux", "win32"])
def test_handle_omits_unsupported_options_only_on_linux(monkeypatch, platform):
    """Полный путь конструктора посылает в ABI только поддерживаемые опции."""
    library = SimpleNamespace(**{
        name: Mock(return_value=0) for name in (
            "mpv_initialize", "mpv_terminate_destroy", "mpv_request_log_messages",
            "mpv_set_property_string", "mpv_get_property_string", "mpv_free",
            "mpv_set_property", "mpv_get_property", "mpv_command", "mpv_wait_event",
            "mpv_client_api_version",
        )
    })
    library.mpv_create = Mock(return_value=1)
    library.mpv_error_string = Mock(return_value=b"option not found")
    options = {}
    unsupported = {"ytdl", "osc", "auto-window-resize"}
    rejected = []

    def set_option(_handle, name, value):
        key = name.decode()
        options[key] = value.decode()
        if platform == "linux" and key in unsupported:
            rejected.append(key)
            return -5
        return 0

    library.mpv_set_option_string = Mock(side_effect=set_option)
    monkeypatch.setattr(player, "_load_library", lambda: library)
    monkeypatch.setattr(player.sys, "platform", platform)
    handle = player.MpvHandle(**{
        "ytdl": "no", "osc": "no", "auto-window-resize": "no",
        "volume": "37", "keep-open": "yes", "terminal": "no",
    })
    try:
        assert not rejected, f"Linux libmpv отвергла ненужные опции: {rejected}"
        if platform == "linux":
            assert unsupported.isdisjoint(options)
        else:
            assert {key: options[key] for key in unsupported} == dict.fromkeys(unsupported, "no")
        assert options["volume"] == "37"
        assert options["keep-open"] == "yes"
        assert options["terminal"] == "no"
        assert options["cache"] == "yes"
        library.mpv_initialize.assert_called_once_with(1)
    finally:
        handle.close()
