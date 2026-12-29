"""Monitor transfers use Win32 pixels and remain the user's placement.

The controller, IPC, PlayerHost and threaded window procedure are real.
Only QScreen discovery, user32, media properties and transport are doubles;
no HWND, visible window or native player process is started.
"""

from __future__ import annotations

import ctypes
import sys
from ctypes import wintypes
from types import SimpleNamespace

import pytest
from PySide6.QtCore import QRect

from mediadl.ui.controllers import playback_controller
from mediadl.watch import overlay, player_host
from tests.unit.test_windows_video_aspect_lifecycle import (  # noqa: F401
    controller,
    scene,
    season,
)

pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="Windows native geometry contract")

_screen_area = overlay.screen_area
_screen_areas = overlay.screen_areas
_full_screen_rect = overlay.full_screen_rect


class Screen:
    """Qt on Windows keeps physical origins but reports logical sizes.

    https://doc.qt.io/qt-6.8/highdpi.html#device-independent-screen-geometry
    Insets are logical offsets relative to that unchanged screen origin.
    """

    def __init__(self, physical, ratio=1.0, top_inset=0):
        self.physical = QRect(*physical)
        self.ratio = ratio
        self.top_inset = top_inset

    def geometry(self):
        rect = self.physical
        return QRect(rect.x(), rect.y(), round(rect.width() / self.ratio),
                     round(rect.height() / self.ratio))

    def availableGeometry(self):
        rect = self.geometry()
        return rect.adjusted(0, self.top_inset, 0, 0)

    def devicePixelRatio(self):
        return self.ratio


@pytest.fixture
def monitors(scene, monkeypatch):  # noqa: F811
    screens = [Screen((0, 0, 1920, 1080)), Screen((1920, -240, 2560, 1440), 1.25)]
    monkeypatch.setattr(overlay, "QGuiApplication", SimpleNamespace(
        screens=lambda: screens, primaryScreen=lambda: screens[0],
    ))
    monkeypatch.setattr(overlay, "screen_area", _screen_area)
    monkeypatch.setattr(overlay, "screen_areas", _screen_areas)
    monkeypatch.setattr(player_host, "full_screen_rect", _full_screen_rect)
    monkeypatch.setattr(playback_controller, "full_screen_rect", _full_screen_rect)

    def virtual_screen():
        rect = QRect(screens[0].physical)
        for screen in screens[1:]:
            rect = rect.united(screen.physical)
        return rect.getRect()

    monkeypatch.setattr(player_host, "virtual_screen", virtual_screen)

    def move(process, place):
        scene.native(process, player_host.WM_ENTERSIZEMOVE)
        scene.user32.current = place
        scene.tick(process, (1920, 1080))
        assert scene.user32.current == place, "poll interfered before the drag completed"
        scene.native(process, player_host.WM_EXITSIZEMOVE)

    return SimpleNamespace(scene=scene, screens=screens, move=move)


@pytest.mark.parametrize("secondary,ratio,place", [
    ((1920, -240, 2560, 1440), 1.0, (1740, 100, 640, 360)),
    ((1920, -240, 2560, 1440), 1.25, (2000, 100, 640, 360)),
    ((-1920, 120, 1920, 1080), 1.5, (-240, 200, 640, 360)),
    ((-1920, 120, 1920, 1080), 1.5, (-1650, 200, 640, 360)),
    ((160, -1440, 2560, 1440), 1.25, (300, -180, 640, 360)),
    ((160, -1440, 2560, 1440), 1.25, (300, -1100, 640, 360)),
])
def test_drag_across_physical_monitor_boundary_is_not_clamped(monitors, secondary, ratio, place):
    s = monitors.scene
    monitors.screens[1] = Screen(secondary, ratio)
    process = s.start()
    s.tick(process, (1920, 1080))
    s.restore()
    monitors.move(process, place)
    assert s.user32.current == place, "releasing a move snapped the video back to one monitor"
    for _ in range(4):
        s.tick(process, (1920, 1080))
    assert s.user32.current == place, "steady state polling moved the user's window"
    assert (s.settings.watch.overlay_x, s.settings.watch.overlay_y) == place[:2]


def test_new_source_after_boundary_move_changes_shape_without_moving_origin(monitors):
    s = monitors.scene
    process = s.start()
    s.tick(process, (1920, 1080))
    s.restore()
    place = (1740, 100, 640, 360)
    monitors.move(process, place)
    s.controller.playNext()
    s.tick(process, (1440, 1080))
    s.restore()
    assert s.user32.current == (1740, 100, 640, 480)


def test_resize_spanning_boundary_keeps_native_aspect_and_origin(monitors):
    s = monitors.scene
    process = s.start()
    s.tick(process, (1920, 1080))
    s.restore()
    s.native(process, player_host.WM_ENTERSIZEMOVE)
    dragged = wintypes.RECT(1740, 100, 2540, 400)
    reads = process.host._player._mpv.reads.copy()
    s.native(process, player_host.WM_SIZING, player_host.WMSZ_RIGHT, ctypes.addressof(dragged))
    assert (dragged.left, dragged.top, dragged.right, dragged.bottom) == (1740, 100, 2540, 550)
    assert process.host._player._mpv.reads == reads
    s.user32.current = (1740, 100, 800, 450)
    s.native(process, player_host.WM_EXITSIZEMOVE)
    assert s.user32.current == (1740, 100, 800, 450)


def test_window_wider_than_one_screen_keeps_size_when_covered_by_two(monitors):
    s = monitors.scene
    process = s.start()
    s.tick(process, (3000, 1000))
    s.restore()
    s.native(process, player_host.WM_ENTERSIZEMOVE)
    s.user32.current = (500, 0, 3000, 1000)
    s.native(process, player_host.WM_EXITSIZEMOVE)
    assert s.user32.current == (500, 0, 3000, 1000)
    s.tick(process, (3000, 1000))
    assert s.user32.current == (500, 0, 3000, 1000)


@pytest.mark.parametrize("place", [(2000, 100, 640, 360), (1740, 100, 640, 360)])
def test_fullscreen_uses_actual_second_monitor_and_restores_boundary_placement(monitors, place):
    s = monitors.scene
    process = s.start()
    s.tick(process, (1920, 1080))
    s.restore()
    monitors.move(process, place)
    s.controller.toggleFullScreen()
    assert s.user32.current == monitors.screens[1].physical.getRect()
    process.host._on_leave_full_screen_asked()
    assert not s.controller.fullScreen
    assert s.user32.current == place


def test_saved_window_on_removed_monitor_is_recovered(monitors):
    s = monitors.scene
    monitors.screens.pop()
    process = s.start(place=(2600, 200, 640, 360))
    s.tick(process, (1920, 1080))
    s.restore()
    assert monitors.screens[0].physical.contains(QRect(*s.user32.current))
    assert s.user32.current[2:] == (640, 360)


def test_hide_then_disconnect_second_monitor_recovers_window_on_show(monitors):
    s = monitors.scene
    process = s.start()
    s.tick(process, (1920, 1080))
    s.restore()
    monitors.move(process, (2500, 100, 640, 360))
    process.host._set_visible(False)
    monitors.screens.pop()
    process.host._set_visible(True)
    assert monitors.screens[0].physical.contains(QRect(*s.user32.current))
    assert s.user32.current[2:] == (640, 360)


def test_display_scale_changes_do_not_move_existing_physical_window(monitors):
    s = monitors.scene
    process = s.start()
    s.tick(process, (1920, 1080))
    s.restore()
    place = (2500, 100, 640, 360)
    monitors.move(process, place)
    for ratio in (1.0, 1.5, 2.0, 1.25):
        monitors.screens[1].ratio = ratio
        s.tick(process, (1920, 1080))
        assert s.user32.current == place
        assert overlay.full_screen_rect(QRect(*place)) == monitors.screens[1].physical


def test_saved_boundary_geometry_survives_restore_and_another_load(monitors, tmp_path):
    from mediadl.config.settings import AppSettings

    s = monitors.scene
    place = (1740, 100, 640, 360)
    process = s.start()
    s.tick(process, (1920, 1080))
    s.restore()
    monitors.move(process, place)
    path = tmp_path / "chosen-geometry.json"
    s.settings.save(path)
    reloaded = AppSettings.load(path)
    assert reloaded.watch.model_dump() == s.settings.watch.model_dump()
    restored = overlay.saved_geometry(reloaded.watch)
    assert restored == QRect(*place), "restoring saved geometry moved it to one monitor"
    process.set_geometry(*restored.getRect())
    s.controller.playNext()
    s.tick(process, (1920, 1080))
    s.restore()
    assert s.user32.current == place


def test_saved_geometry_does_not_treat_gap_between_screens_as_display_area(monitors):
    s = monitors.scene
    monitors.screens[1] = Screen((2240, 0, 2560, 1440), 1.25)
    across_gap = QRect(1740, 100, 640, 360)
    overlay.remember_geometry(s.settings.watch, across_gap)
    restored = overlay.saved_geometry(s.settings.watch)
    assert restored != across_gap
    assert any(screen.physical.contains(restored) for screen in monitors.screens)


@pytest.mark.parametrize("physical,ratio", [
    ((1920, -240, 2560, 1440), 1.25),
    ((-1920, 120, 1920, 1080), 1.5),
    ((160, -1440, 2560, 1440), 1.25),
])
def test_screen_mapping_scales_size_but_not_physical_origin(monitors, physical, ratio):
    monitors.screens[:] = [Screen((0, 0, 1920, 1080)), Screen(physical, ratio)]
    expected = QRect(*physical)
    assert overlay.screen_areas()[1] == expected
    assert overlay.full_screen_rect(QRect(expected.x() + 100, expected.y() + 100, 400, 300)) == expected


def test_available_area_scales_taskbar_inset_relative_to_screen_origin(monitors):
    monitors.screens[:] = [Screen((1920, -240, 2560, 1440), 1.25, top_inset=32)]
    expected = QRect(1920, -200, 2560, 1400)
    assert overlay.screen_area() == expected
    assert overlay.screen_areas() == [expected]
