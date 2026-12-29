"""Auto fitting the Linux player must not overwrite a user's chosen geometry."""

from __future__ import annotations

import sys

import pytest
from PySide6.QtCore import QRect

from mediadl.watch.player_host import PlayerHost

pytestmark = pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Linux only")


class _Screen:
    def geometry(self):
        return QRect(0, 0, 1920, 1080)

    def availableGeometry(self):
        return QRect(100, 50, 1000, 700)


class _Window:
    def __init__(self):
        self.requests = []

    def screen(self):
        return _Screen()

    def set_requested_geometry(self, *geometry):
        self.requests.append(geometry)


class _Mpv:
    alive = True

    def __init__(self):
        self.size = (1920, 1080)

    def integer(self, name):
        return self.size[0 if name == "dwidth" else 1]


class _Player:
    ready = True

    def __init__(self):
        self._mpv = _Mpv()


class _Host:
    _apply_geometry = PlayerHost._apply_geometry
    _refresh_aspect = PlayerHost._refresh_aspect
    _capture_linux_geometry = PlayerHost._capture_linux_geometry
    _geometry_is_full_screen = PlayerHost._geometry_is_full_screen

    def _fit_linux_video(self):
        return PlayerHost._fit_linux_video(self)

    def __init__(self):
        self._player = _Player()
        self._linux_window = _Window()
        self._geometry = {}
        self._auto_size_enabled = False
        self._auto_base_width = 960
        self._fitted_aspect = 0.0
        self._aspect = 0.0
        self._window = 0
        self._user_moving = False
        self.actual_geometry = None

    def _window_rect(self):
        return self.actual_geometry


def test_default_geometry_fits_actual_video_aspect_within_screen_bounds():
    host = _Host()
    host._apply_geometry({
        "x": 850, "y": 620, "width": 960, "height": 540, "auto_size": True,
    })

    host._refresh_aspect()

    assert host._geometry == {"x": 300, "y": 300, "width": 800, "height": 450}
    assert host._linux_window.requests[-1] == (300, 300, 800, 450)
    assert host._geometry["width"] / host._geometry["height"] == pytest.approx(16 / 9, rel=0.01)


def test_new_video_aspect_refits_only_until_geometry_is_manually_moved():
    host = _Host()
    host._apply_geometry({
        "x": 120, "y": 100, "width": 960, "height": 540, "auto_size": True,
    })
    host._refresh_aspect()
    first = host._geometry.copy()
    request_count = len(host._linux_window.requests)
    host._refresh_aspect()
    assert host._geometry == first
    assert len(host._linux_window.requests) == request_count

    host._player._mpv.size = (1440, 1080)
    host._refresh_aspect()
    assert host._geometry["height"] <= 560
    assert host._geometry["width"] / host._geometry["height"] == pytest.approx(4 / 3, rel=0.01)
    assert len(host._linux_window.requests) == request_count + 1

    host.actual_geometry = (150, 100, 500, 300)
    host._capture_linux_geometry()
    assert host._geometry == {"x": 150, "y": 100, "width": 500, "height": 300}
    host._player._mpv.size = (1080, 1080)
    host._refresh_aspect()
    assert host._geometry == {"x": 150, "y": 100, "width": 500, "height": 300}
    assert len(host._linux_window.requests) == request_count + 1


def test_explicit_manual_geometry_disables_auto_fit():
    host = _Host()
    host._apply_geometry({
        "x": 120, "y": 100, "width": 960, "height": 540, "auto_size": True,
    })
    host._refresh_aspect()
    host._apply_geometry({
        "x": 200, "y": 150, "width": 500, "height": 350, "auto_size": False,
    })
    requests = host._linux_window.requests.copy()

    host._player._mpv.size = (1080, 1080)
    host._refresh_aspect()

    assert host._geometry == {"x": 200, "y": 150, "width": 500, "height": 350}
    assert host._linux_window.requests == requests


def test_fullscreen_does_not_refit_when_video_aspect_changes():
    host = _Host()
    host._apply_geometry({
        "x": 0, "y": 0, "width": 1920, "height": 1080, "auto_size": True,
    })
    requests = host._linux_window.requests.copy()

    host._player._mpv.size = (1440, 1080)
    host._refresh_aspect()

    assert host._geometry == {"x": 0, "y": 0, "width": 1920, "height": 1080}
    assert host._linux_window.requests == requests
