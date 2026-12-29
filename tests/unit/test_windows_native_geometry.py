"""Exercise the production Windows bootstrap and geometry owner with real HWNDs.

Only the media engine and IPC reporting are doubles. Screens, DPI, window
messages, resizing, placement and z-order use Windows on a private desktop.
There is no Explorer taskbar on that desktop and no libmpv is started.
"""

from __future__ import annotations

import ctypes
import importlib.util
import json
import logging
import os
import subprocess
import sys
from ctypes import wintypes
from pathlib import Path
from types import SimpleNamespace
from xml.etree import ElementTree

import pytest

from tests.unit.isolated_child import REPORT_NAME, run_isolated_child

pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="real Windows geometry")
ROOT = Path(__file__).resolve().parents[2]
CHILD = "MDA_WINDOWS_NATIVE_GEOMETRY_CHILD"
SOURCE = "MDA_WINDOWS_NATIVE_GEOMETRY_SOURCE"


def _isolated(request, tmp_path, record_property) -> bool:
    if os.environ.get(CHILD) == request.node.name:
        source = os.environ.get(SOURCE)
        if source:
            import mediadl.watch

            for name in ("overlay", "player_host"):
                qualified = f"mediadl.watch.{name}"
                spec = importlib.util.spec_from_file_location(qualified, Path(source) / f"{name}.py")
                assert spec and spec.loader
                module = importlib.util.module_from_spec(spec)
                sys.modules[qualified] = module
                setattr(mediadl.watch, name, module)
                spec.loader.exec_module(module)
        return False
    env = dict(os.environ, **{CHILD: request.node.name, "QT_QPA_PLATFORM": "windows"})
    revision = request.config.getoption("--player-baseline-revision")
    if revision:
        sources = tmp_path / "immutable-sources"
        sources.mkdir()
        for name in ("overlay", "player_host"):
            result = subprocess.run(
                ["git", "show", f"{revision}:src/mediadl/watch/{name}.py"],
                cwd=ROOT, check=True, capture_output=True,
            )
            (sources / f"{name}.py").write_bytes(result.stdout)
        env[SOURCE] = str(sources)
    record_property("source_revision", revision or "working-tree")
    try:
        run_isolated_child(
            __file__, request.node.name, tmp_path, timeout=45, env=env,
            pytest_args=("-c", str(ROOT / "pyproject.toml"), "-o", "junit_family=xunit1"), cwd=ROOT,
        )
    finally:
        report = tmp_path / REPORT_NAME
        if report.is_file():
            for prop in ElementTree.parse(report).findall(".//property"):
                record_property(prop.get("name", "child"), prop.get("value", ""))
    return True


def _windows():
    """Physical monitor rectangles independent of Qt's screen discovery."""
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    user32.SetProcessDpiAwarenessContext.argtypes = [ctypes.c_void_p]
    user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))
    user32.GetThreadDpiAwarenessContext.restype = ctypes.c_void_p
    user32.GetAwarenessFromDpiAwarenessContext.argtypes = [ctypes.c_void_p]
    user32.GetWindowDpiAwarenessContext.argtypes = [wintypes.HWND]
    user32.GetWindowDpiAwarenessContext.restype = ctypes.c_void_p
    user32.CreateWindowExW.restype = wintypes.HWND
    user32.CreateWindowExW.argtypes = [
        wintypes.DWORD, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD,
        ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
        wintypes.HWND, wintypes.HMENU, wintypes.HINSTANCE, wintypes.LPVOID,
    ]
    user32.SetWindowPos.argtypes = [
        wintypes.HWND, wintypes.HWND, ctypes.c_int, ctypes.c_int,
        ctypes.c_int, ctypes.c_int, wintypes.UINT,
    ]
    user32.SendMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
    user32.SendMessageW.restype = ctypes.c_ssize_t
    user32.GetWindow.argtypes = [wintypes.HWND, wintypes.UINT]
    user32.GetWindow.restype = wintypes.HWND
    user32.DestroyWindow.argtypes = [wintypes.HWND]

    class MonitorInfo(ctypes.Structure):
        _fields_ = [("size", wintypes.DWORD), ("screen", wintypes.RECT),
                    ("work", wintypes.RECT), ("flags", wintypes.DWORD)]

    user32.GetMonitorInfoW.argtypes = [wintypes.HANDLE, ctypes.POINTER(MonitorInfo)]
    monitors = []

    def collect(handle, _dc, _rect, _data):
        info = MonitorInfo()
        info.size = ctypes.sizeof(info)
        assert user32.GetMonitorInfoW(handle, ctypes.byref(info))

        def xywh(rect):
            return (rect.left, rect.top, rect.right - rect.left, rect.bottom - rect.top)

        monitors.append({"screen": xywh(info.screen), "work": xywh(info.work),
                         "primary": bool(info.flags & 1)})
        return True

    callback = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HANDLE, wintypes.HDC,
                                  ctypes.POINTER(wintypes.RECT), wintypes.LPARAM)(collect)
    assert user32.EnumDisplayMonitors(None, None, callback, 0)
    assert monitors, "Windows enumerated no monitors"
    return user32, monitors


def _bootstrap(monkeypatch, record_property, scenario):
    from tests.unit.private_desktop import enter_private_desktop, on_person_desktop

    user32, monitors = _windows()
    desktop, problem = enter_private_desktop()
    assert desktop, problem
    from PySide6.QtCore import QCoreApplication, QTimer

    from mediadl.watch import player_host

    errors = []
    original = player_host.PlayerHost

    class Probe(original):
        def _on_connected(self):
            pass  # No application conversation and no decoder: geometry only.

        def __init__(self, channel, token, *, media_client=None, library_path=None):
            assert library_path is None
            super().__init__(channel, token, media_client=media_client, library_path=library_path)
            self._socket.blockSignals(True)
            self._socket.abort()
            self._send = lambda *_args, **_fields: None
            self._player = SimpleNamespace(ready=True, shutdown=lambda: None)
            self._visible = True
            self._click_through = False
            self._aspect = 16 / 9

            def exercise():
                application = QCoreApplication.instance()
                try:
                    record_property("application", type(application).__name__)
                    record_property("native_monitors", json.dumps(monitors))
                    record_property("dpi_awareness", str(user32.GetAwarenessFromDpiAwarenessContext(
                        user32.GetThreadDpiAwarenessContext(),
                    )))
                    record_property("system_dpi", str(user32.GetDpiForSystem()))
                    from PySide6.QtGui import QGuiApplication

                    record_property("qt_screens", json.dumps([
                        {"logical": screen.geometry().getRect(),
                         "work": screen.availableGeometry().getRect(),
                         "dpr": screen.devicePixelRatio()}
                        for screen in QGuiApplication.screens()
                    ]))
                    scenario(self, application, user32, monitors, desktop, on_person_desktop)
                except BaseException as exc:
                    errors.append(exc)
                finally:
                    self.shutdown()
                    application.quit()

            QTimer.singleShot(0, exercise)

    from tests.unit.player_fakes import application_channel

    monkeypatch.setattr(player_host, "PlayerHost", Probe)
    monkeypatch.setattr(player_host, "setup_player_logging", logging.NullHandler)
    # The isolated child's stdin is not a player channel; the host gets an
    # actual private channel whose application end this test holds.
    channel = player_host.player_channel
    monkeypatch.setattr(player_host, "player_channel", SimpleNamespace(
        CHANNEL_ARGUMENT=channel.CHANNEL_ARGUMENT,
        take_child_channel=lambda _standard=0: application_channel(),
        close_parent=channel.close_parent, Duplex=channel.Duplex))
    assert player_host.main([channel.CHANNEL_ARGUMENT, "geometry-probe"]) == 0
    if errors:
        raise errors[0]


def _window(host, user32, on_person_desktop):
    # A real native window on our private desktop, with the production WndProc.
    handle = user32.CreateWindowExW(
        0x08000080, "STATIC", "MDA native geometry test", 0x80000000,
        -25000, -25000, 640, 360, None, None, None, None,
    )
    assert handle
    assert on_person_desktop(int(handle)) is False
    host._window = int(handle)
    host._install_window_hit_test()
    assert host._original_wndproc
    return wintypes.HWND(handle)


def _rect(user32, window):
    rect = wintypes.RECT()
    assert user32.GetWindowRect(window, ctypes.byref(rect))
    return rect.left, rect.top, rect.right - rect.left, rect.bottom - rect.top


def test_bootstrap_discovers_real_monitor_geometry(request, tmp_path, record_property, monkeypatch):
    if _isolated(request, tmp_path, record_property):
        return

    def scenario(_host, _app, _user32, monitors, _desktop, _on_person):
        from PySide6.QtCore import QRect

        from mediadl.watch import overlay

        for monitor in monitors:
            expected = QRect(*monitor["screen"])
            current = QRect(expected.x() + 40, expected.y() + 40, 640, 360)
            assert overlay.full_screen_rect(current) == expected
        assert sorted(rect.getRect() for rect in overlay.screen_areas()) == sorted(
            tuple(monitor["work"]) for monitor in monitors
        )

    _bootstrap(monkeypatch, record_property, scenario)


def test_native_fullscreen_survives_new_video_aspect(request, tmp_path, record_property, monkeypatch):
    if _isolated(request, tmp_path, record_property):
        return

    def scenario(host, _app, user32, monitors, _desktop, on_person):
        window = _window(host, user32, on_person)
        obstruction = user32.CreateWindowExW(
            0x08000088, "STATIC", "MDA topmost obstruction test", 0x80000000,
            -25000, -25000, 640, 48, None, None, None, None,
        )
        assert obstruction
        try:
            for monitor in monitors:
                expected = tuple(monitor["screen"])
                left, top, width, height = expected
                # A real competing topmost window occupies the taskbar band.
                # This exercises native coverage and pairwise z-order; Explorer
                # and its automatic taskbar behavior are outside this desktop.
                assert user32.SetWindowPos(
                    obstruction, wintypes.HWND(-1), left, top + height - 48,
                    width, 48, 0x0010 | 0x0040,
                )
                host._apply_geometry(dict(zip(("x", "y", "width", "height"), expected, strict=True)))
                host._set_visible(True)
                assert _rect(user32, window) == expected
                for aspect in (4 / 3, 9 / 16, 16 / 9):
                    host._aspect = aspect
                    host._fit_windows_video()
                    host._keep_window_in_place()
                    assert _rect(user32, window) == expected, "poll shrank a genuine fullscreen window"
                assert user32.GetWindowLongW(window, -20) & 0x8, "fullscreen lost WS_EX_TOPMOST"
                above = user32.GetWindow(window, 3)  # GW_HWNDPREV: towards the top of z-order.
                while above:
                    assert above != obstruction, "competing topmost band remained above fullscreen"
                    above = user32.GetWindow(above, 3)
        finally:
            host._restore_window_hit_test()
            assert user32.DestroyWindow(obstruction)
            assert user32.DestroyWindow(window)
            assert not user32.IsWindow(window)

    _bootstrap(monkeypatch, record_property, scenario)


def test_native_user_resize_survives_poll_and_fullscreen_return(request, tmp_path, record_property, monkeypatch):
    if _isolated(request, tmp_path, record_property):
        return

    def scenario(host, app, user32, monitors, _desktop, on_person):
        from mediadl.watch import player_host

        window = _window(host, user32, on_person)
        try:
            limits = player_host._MinMaxInfo()
            user32.SendMessageW(window, player_host.WM_GETMINMAXINFO, 0, ctypes.addressof(limits))
            desktop = player_host.virtual_screen()
            assert (limits.ptMaxTrackSize.x, limits.ptMaxTrackSize.y) == desktop[2:]
            for monitor in monitors:
                left, top, width, height = monitor["work"]
                # Exercise physical space which a hard-coded 1920x1080 would exclude.
                chosen_width = min(2200, width - 100)
                chosen_height = min(round(chosen_width * 9 / 16), height - 100)
                chosen_width = round(chosen_height * 16 / 9)
                chosen = (left + width - chosen_width - 40, top + height - chosen_height - 40,
                          chosen_width, chosen_height)
                host._apply_geometry({"x": left + 20, "y": top + 20, "width": 640, "height": 360})
                host._set_visible(True)
                user32.SendMessageW(window, player_host.WM_ENTERSIZEMOVE, 0, 0)
                assert host._user_moving
                dragged = wintypes.RECT(chosen[0], chosen[1], chosen[0] + chosen[2], chosen[1] + 200)
                user32.SendMessageW(window, player_host.WM_SIZING, player_host.WMSZ_RIGHT,
                                    ctypes.addressof(dragged))
                assert dragged.bottom - dragged.top == chosen[3]
                assert user32.MoveWindow(window, *chosen, True)
                user32.SendMessageW(window, player_host.WM_EXITSIZEMOVE, 0, 0)
                app.processEvents()
                assert not host._user_moving
                host._aspect = 16 / 9
                for _ in range(3):
                    host._fit_windows_video()
                    host._keep_window_in_place()
                assert _rect(user32, window) == chosen, "poll snapped the user's resized window back"
                fullscreen = dict(zip(("x", "y", "width", "height"), monitor["screen"], strict=True))
                host._apply_geometry(fullscreen)
                host._aspect = 4 / 3
                host._fit_windows_video()
                restored = dict(zip(("x", "y", "width", "height"), chosen, strict=True))
                host._apply_geometry(restored)
                host._aspect = 16 / 9
                host._fit_windows_video()
                assert _rect(user32, window) == chosen, "fullscreen exit changed the remembered native placement"
        finally:
            host._restore_window_hit_test()
            assert user32.DestroyWindow(window)
            assert not user32.IsWindow(window)

    _bootstrap(monkeypatch, record_property, scenario)
