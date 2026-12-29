"""Windows keeps origin/width; Linux preserves the chosen manual rectangle."""

from __future__ import annotations

import sys
from types import SimpleNamespace
from typing import Any

import pytest
from PySide6.QtCore import QRect

from mediadl.watch import player_host
from mediadl.watch import player_ipc as ipc


class _Timer:
    def start(self) -> None:
        pass


class _Player:
    def __init__(self) -> None:
        self.loaded: list[str] = []

    def load(self, url: str, _audio: str, _start: float, *, subtitles=None) -> None:
        self.loaded.append(url)


class _Host:
    _handle = player_host.PlayerHost._handle
    _capture_linux_geometry = player_host.PlayerHost._capture_linux_geometry
    _fit_linux_video = player_host.PlayerHost._fit_linux_video
    _geometry_is_full_screen = getattr(
        player_host.PlayerHost, "_geometry_is_full_screen", lambda _self: False,
    )
    _fit_windows_video = getattr(
        player_host.PlayerHost, "_fit_windows_video", lambda _self: None,
    )

    def __init__(self) -> None:
        self._player = _Player()
        self._media_client = None
        self._linux_window: Any = None
        self._window = 123
        self._geometry = {"x": 100, "y": 100, "width": 960, "height": 540}
        self._auto_size_enabled = False
        self._auto_base_width = 960
        self._fitted_aspect = 16 / 9
        self._aspect = 16 / 9
        self._user_moving = False
        self._state_timer = _Timer()
        self._applied = 0
        self._load_number = 0
        self.applied: list[dict[str, int]] = []

    def _apply_geometry(self, fields: dict[str, int]) -> None:
        self._geometry = fields.copy()
        self.applied.append(fields.copy())

    def _restore_window_state(self) -> None:
        pass


def test_load_keeps_factory_auto_fit_but_preserves_fullscreen(
    qapp, monkeypatch,
) -> None:
    del qapp
    monkeypatch.setattr(
        player_host, "full_screen_rect", lambda _rect: QRect(0, 0, 1920, 1080),
        raising=False,
    )
    host = _Host()
    host._auto_size_enabled = True
    host._handle({"t": ipc.LOAD, ipc.COMMAND_NUMBER: 1, "url": "first.mp4"})
    assert host._player.loaded == ["first.mp4"]
    assert host._auto_size_enabled
    assert host._auto_base_width == 960
    assert host._fitted_aspect == 0

    host._geometry = {"x": 0, "y": 0, "width": 1920, "height": 1080}
    host._linux_window = SimpleNamespace(
        screen=lambda: SimpleNamespace(geometry=lambda: QRect(0, 0, 1920, 1080)),
    )
    host._auto_size_enabled = False
    host._fitted_aspect = 16 / 9
    host._handle({"t": ipc.LOAD, ipc.COMMAND_NUMBER: 2, "url": "second.mp4"})
    assert host._player.loaded[-1] == "second.mp4"
    assert not host._auto_size_enabled
    assert host._geometry == {"x": 0, "y": 0, "width": 1920, "height": 1080}


def test_saved_manual_size_survives_different_video_aspects(qapp) -> None:
    del qapp
    requested = []
    host = _Host()
    host._geometry = {"x": 200, "y": 100, "width": 383, "height": 203}
    host._linux_window = SimpleNamespace(
        screen=lambda: SimpleNamespace(
            geometry=lambda: QRect(0, 0, 1920, 1080),
            availableGeometry=lambda: QRect(0, 0, 1920, 1080),
        ),
        set_requested_geometry=lambda *geometry: requested.append(geometry),
    )
    for number, url, aspect in ((1, "four-three.mp4", 4 / 3),
                                (2, "wide.mp4", 16 / 9)):
        host._handle({"t": ipc.LOAD, ipc.COMMAND_NUMBER: number, "url": url})
        host._aspect = aspect
        host._fit_linux_video()
        assert not host._auto_size_enabled
        assert host._geometry == {"x": 200, "y": 100, "width": 383, "height": 203}
    assert host._player.loaded == ["four-three.mp4", "wide.mp4"]
    assert requested == []


def test_user_gesture_disables_fit_through_next_load(qapp) -> None:
    del qapp
    requested = []
    host = _Host()
    host._auto_size_enabled = True
    host._window_rect = lambda: (200, 100, 383, 203)
    host._capture_linux_geometry()
    assert host._user_moving
    assert not host._auto_size_enabled
    host._user_moving = False
    host._linux_window = SimpleNamespace(
        screen=lambda: SimpleNamespace(
            geometry=lambda: QRect(0, 0, 1920, 1080),
            availableGeometry=lambda: QRect(0, 0, 1920, 1080),
        ),
        set_requested_geometry=lambda *geometry: requested.append(geometry),
    )
    host._handle({"t": ipc.LOAD, ipc.COMMAND_NUMBER: 1, "url": "four-three.mp4"})
    host._aspect = 4 / 3
    host._fit_linux_video()
    assert not host._auto_size_enabled
    assert host._geometry == {"x": 200, "y": 100, "width": 383, "height": 203}
    assert requested == []


def test_factory_auto_size_refits_each_video_aspect(qapp) -> None:
    del qapp
    requested = []
    host = _Host()
    host._auto_size_enabled = True
    host._linux_window = SimpleNamespace(
        screen=lambda: SimpleNamespace(
            geometry=lambda: QRect(0, 0, 1920, 1080),
            availableGeometry=lambda: QRect(0, 0, 1920, 1080),
        ),
        set_requested_geometry=lambda *geometry: requested.append(geometry),
    )
    for number, url, aspect, height in ((1, "four-three.mp4", 4 / 3, 720),
                                        (2, "wide.mp4", 16 / 9, 540)):
        host._handle({"t": ipc.LOAD, ipc.COMMAND_NUMBER: number, "url": url})
        host._aspect = aspect
        host._fit_linux_video()
        assert host._auto_size_enabled
        assert host._geometry["width"] == 960
        assert host._geometry["height"] == height
    assert len(requested) == 2


def test_fit_preserves_lower_right_corner_within_available_screen() -> None:
    old = {"x": 1450, "y": 780, "width": 960, "height": 540}
    result = player_host.fit_video_geometry(old, 4 / 3, 960, (100, 50, 1000, 700))
    assert result == {"x": 353, "y": 190, "width": 747, "height": 560}
    assert result["width"] / result["height"] == pytest.approx(4 / 3, rel=0.001)


@pytest.mark.skipif(sys.platform != "win32", reason="native Windows host branch")
def test_windows_refits_video_then_waits_during_drag(qapp, monkeypatch) -> None:
    del qapp
    monkeypatch.setattr(
        player_host, "full_screen_rect", lambda _rect: QRect(0, 0, 1920, 1080),
        raising=False,
    )
    host = _Host()
    host._auto_size_enabled = True
    host._aspect = 4 / 3
    host._fit_windows_video()
    assert host.applied == [{"x": 100, "y": 100, "width": 960, "height": 720}]
    assert host._fitted_aspect == 4 / 3

    host._user_moving = True
    host._aspect = 1.0
    host._fit_windows_video()
    assert len(host.applied) == 1
    host._user_moving = False
    host._fit_windows_video()
    assert host.applied[-1] == {"x": 100, "y": 100, "width": 960, "height": 960}
    assert len(host.applied) == 2

    host._auto_size_enabled = False
    host._aspect = 16 / 9
    host._fit_windows_video()
    assert host.applied[-1] == {"x": 100, "y": 100, "width": 960, "height": 540}
    assert not host._auto_size_enabled
    assert len(host.applied) == 3

    host._geometry = {"x": 0, "y": 0, "width": 1920, "height": 1080}
    host._auto_size_enabled = True
    host._aspect = 4 / 3
    host._fitted_aspect = 0
    host._fit_windows_video()
    assert host._geometry == {"x": 0, "y": 0, "width": 1920, "height": 1080}
    assert len(host.applied) == 3
