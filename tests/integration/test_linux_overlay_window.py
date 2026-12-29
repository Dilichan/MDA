"""Linux overlay contracts with the real Qt/X11 window and libmpv."""

from __future__ import annotations

import ctypes
import ctypes.util
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

pytestmark = pytest.mark.skipif(not sys.platform.startswith("linux"), reason="X11/Linux only")


def _spin(app, predicate, seconds=5):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        app.processEvents()
        if predicate():
            return True
        time.sleep(.02)
    app.processEvents()
    return predicate()


def _run_window_case(name):
    # Most unit tests create QCoreApplication. A QWindow in that process
    # aborts Qt before pytest can report a failure; use a fresh GUI process.
    root = Path(__file__).resolve().parents[2]
    env = os.environ.copy()
    # The standard Linux test image defaults to offscreen even under
    # xvfb-run. X11/XWayland behavior needs Qt's xcb backend explicitly.
    env["QT_QPA_PLATFORM"] = "xcb"
    env["PYTHONPATH"] = os.pathsep.join((
        str(root), str(root / "src"), env.get("PYTHONPATH", ""),
    ))
    result = subprocess.run(
        [sys.executable, "-c", (
            "from tests.integration import test_linux_overlay_window as checks; "
            f"checks.{name}()"
        )],
        env=env, capture_output=True, text=True, timeout=40, check=False,
    )
    if result.returncode:
        print(result.stderr)
    assert result.returncode == 0, (result.stdout, result.stderr)


@pytest.mark.integration
def test_host_fullscreen_is_native_and_restores_manual_geometry_after_escape():
    """The physical screen needs Qt fullscreen state so Plasma hides its panel."""
    if not os.environ.get("DISPLAY"):
        pytest.skip("X11 display is required")
    _run_window_case("_exercise_host_native_fullscreen")


def _exercise_host_native_fullscreen():
    from PySide6.QtCore import Qt
    from PySide6.QtGui import QGuiApplication

    from mediadl.watch.linux_window import LinuxOverlayWindow
    from mediadl.watch.player_host import PlayerHost
    from tests.unit.player_fakes import detached_host

    app = QGuiApplication.instance() or QGuiApplication([])
    window = LinuxOverlayWindow()
    host = detached_host("test", PlayerHost)
    host._player = object()
    host._linux_window = window
    host._window = int(window.winId())
    screen = window.screen().geometry()
    manual = (screen.x() + 90, screen.y() + 75, 383, 203)
    screen_rect = screen.getRect()
    native_id = int(window.winId())
    try:
        assert window.type() == Qt.WindowType.Tool
        window.set_click_through(True)
        assert window.flags() & Qt.WindowType.WindowTransparentForInput
        host._apply_geometry(dict(zip(("x", "y", "width", "height"), manual, strict=True)))
        host._set_visible(True)
        assert _spin(app, lambda: window.geometry().getRect() == manual)
        host._apply_geometry(dict(zip(("x", "y", "width", "height"), screen_rect,
                                      strict=True)))
        assert _spin(app, lambda: bool(window.windowState() & Qt.WindowState.WindowFullScreen)), (
            "full-screen geometry was applied without Qt/X11 fullscreen state"
        )
        assert window.type() == Qt.WindowType.Window, (
            "KWin ignores fullscreen requests from Qt.Tool windows"
        )
        assert int(window.winId()) == native_id, "type change recreated the libmpv target"
        assert _spin(app, lambda: window.geometry().getRect() == screen_rect)

        host._set_visible(False)
        assert _spin(app, lambda: not window.isVisible())
        host._set_visible(True)
        assert _spin(app, lambda: window.isVisible())
        assert window.windowState() & Qt.WindowState.WindowFullScreen
        assert window.type() == Qt.WindowType.Window
        assert int(window.winId()) == native_id
        assert window.geometry().getRect() == screen_rect

        host._apply_geometry(dict(zip(("x", "y", "width", "height"), manual, strict=True)))
        assert _spin(app, lambda: not window.windowState() & Qt.WindowState.WindowFullScreen)
        assert _spin(app, lambda: window.geometry().getRect() == manual), (
            "leaving fullscreen did not restore the manually chosen geometry"
        )
        assert window.type() == Qt.WindowType.Tool
        assert int(window.winId()) == native_id
        assert window.flags() & Qt.WindowType.WindowTransparentForInput
    finally:
        window.shutdown()


@pytest.mark.integration
def test_fullscreen_restores_the_whole_clickable_input_region_after_overlay_mode():
    """A native double-click must reach video outside the old manual rectangle."""
    if not os.environ.get("DISPLAY"):
        pytest.skip("X11 display is required")
    _run_window_case("_exercise_fullscreen_input_shape")


def _exercise_fullscreen_input_shape():
    from PySide6.QtCore import QEvent, QObject, Qt
    from PySide6.QtGui import QGuiApplication

    from mediadl.watch.linux_window import LinuxOverlayWindow

    app = QGuiApplication.instance() or QGuiApplication([])
    x11 = _X11()
    window = LinuxOverlayWindow()
    input_trace = []

    class InputTrace(QObject):
        def eventFilter(self, watched, event):
            if event.type() in (
                QEvent.Type.MouseButtonPress, QEvent.Type.MouseButtonRelease,
                QEvent.Type.MouseButtonDblClick,
            ):
                input_trace.append((event.type().name, event.timestamp(),
                                    event.position().toTuple(), str(event.button())))
            return False

    observer = InputTrace(window)
    window.installEventFilter(observer)
    screen = window.screen().geometry()
    manual = (screen.x() + 90, screen.y() + 75, 383, 203)
    screen_rect = screen.getRect()
    hit_x = screen.x() + screen.width() - 50
    hit_y = screen.y() + screen.height() - 50
    native_id = int(window.winId())
    double_clicks = []
    window.fullScreenAsked.connect(lambda: double_clicks.append(True))
    try:
        window.set_requested_geometry(*manual)
        window.show()
        assert _spin(app, window.isVisible)
        window.set_click_through(True)
        assert _spin(app, lambda: not x11.input_regions(native_id))

        window.set_click_through(False)
        assert _spin(app, lambda: bool(x11.input_regions(native_id)))
        window.set_requested_geometry(*screen_rect)
        assert _spin(app, lambda: bool(window.windowState() & Qt.WindowState.WindowFullScreen))
        assert int(window.winId()) == native_id
        assert _spin(app, lambda: window.geometry().getRect() == screen_rect)
        assert _spin(app, lambda: x11.input_contains(
            native_id, hit_x - screen.x(), hit_y - screen.y(),
        )), (
            "fullscreen is visible but its X11 Input Shape still has the manual size"
        )
        assert x11.pointer_target(hit_x, hit_y) == native_id
        if x11.xtst is not None:
            x11.double_click(hit_x, hit_y)
            assert _spin(app, lambda: bool(double_clicks)), (
                "native double-click did not reach the fullscreen QWindow; "
                f"received mouse events: {input_trace!r}"
            )
            press_times = {
                stamp for kind, stamp, *_rest in input_trace
                if kind in ("MouseButtonPress", "MouseButtonDblClick")
            }
            assert len(press_times) >= 2, "the native input fixture reused one timestamp for both clicks"
        window.hide()
        assert _spin(app, lambda: not window.isVisible())
        window.show()
        assert _spin(app, window.isVisible)
        assert _spin(app, lambda: x11.input_contains(
            native_id, hit_x - screen.x(), hit_y - screen.y(),
        ))

        window.set_requested_geometry(*manual)
        assert _spin(app, lambda: window.geometry().getRect() == manual)
        window.set_click_through(True)
        assert _spin(app, lambda: not x11.input_regions(native_id))
        window.set_click_through(False)
        assert _spin(app, lambda: bool(x11.input_regions(native_id)))
        window.set_requested_geometry(*screen_rect)
        assert _spin(app, lambda: window.geometry().getRect() == screen_rect)
        assert _spin(app, lambda: x11.input_contains(
            native_id, hit_x - screen.x(), hit_y - screen.y(),
        )), (
            "a second fullscreen entry kept the previous manual Input Shape"
        )
        assert int(window.winId()) == native_id
    finally:
        window.shutdown()
        x11.close()


class _XRectangle(ctypes.Structure):
    _fields_ = [("x", ctypes.c_short), ("y", ctypes.c_short),
                ("width", ctypes.c_ushort), ("height", ctypes.c_ushort)]


class _X11:
    def __init__(self):
        self.lib = ctypes.CDLL(ctypes.util.find_library("X11"))
        self.shape = ctypes.CDLL(ctypes.util.find_library("Xext"))
        self.lib.XOpenDisplay.argtypes = [ctypes.c_char_p]
        self.lib.XOpenDisplay.restype = ctypes.c_void_p
        self.display = self.lib.XOpenDisplay(None)
        assert self.display
        self.lib.XQueryTree.argtypes = [ctypes.c_void_p, ctypes.c_ulong,
                                        ctypes.POINTER(ctypes.c_ulong),
                                        ctypes.POINTER(ctypes.c_ulong),
                                        ctypes.POINTER(ctypes.POINTER(ctypes.c_ulong)),
                                        ctypes.POINTER(ctypes.c_uint)]
        self.lib.XFree.argtypes = [ctypes.c_void_p]
        self.shape.XShapeGetRectangles.argtypes = [ctypes.c_void_p, ctypes.c_ulong,
                                                   ctypes.c_int, ctypes.POINTER(ctypes.c_int),
                                                   ctypes.POINTER(ctypes.c_int)]
        self.shape.XShapeGetRectangles.restype = ctypes.c_void_p
        self.lib.XDefaultRootWindow.argtypes = [ctypes.c_void_p]
        self.lib.XDefaultRootWindow.restype = ctypes.c_ulong
        self.lib.XWarpPointer.argtypes = [ctypes.c_void_p, ctypes.c_ulong,
                                          ctypes.c_ulong, ctypes.c_int, ctypes.c_int,
                                          ctypes.c_uint, ctypes.c_uint,
                                          ctypes.c_int, ctypes.c_int]
        self.lib.XQueryPointer.argtypes = [ctypes.c_void_p, ctypes.c_ulong,
                                           ctypes.POINTER(ctypes.c_ulong),
                                           ctypes.POINTER(ctypes.c_ulong),
                                           ctypes.POINTER(ctypes.c_int),
                                           ctypes.POINTER(ctypes.c_int),
                                           ctypes.POINTER(ctypes.c_int),
                                           ctypes.POINTER(ctypes.c_int),
                                           ctypes.POINTER(ctypes.c_uint)]
        self.lib.XSync.argtypes = [ctypes.c_void_p, ctypes.c_int]
        self.lib.XMoveResizeWindow.argtypes = [ctypes.c_void_p, ctypes.c_ulong,
                                               ctypes.c_int, ctypes.c_int,
                                               ctypes.c_uint, ctypes.c_uint]
        self.lib.XFlush.argtypes = [ctypes.c_void_p]
        xtst_library = ctypes.util.find_library("Xtst")
        self.xtst = ctypes.CDLL(xtst_library) if xtst_library else None
        if self.xtst is not None:
            self.xtst.XTestFakeButtonEvent.argtypes = [ctypes.c_void_p, ctypes.c_uint,
                                                       ctypes.c_int, ctypes.c_ulong]

    def children(self, window):
        root = ctypes.c_ulong()
        parent = ctypes.c_ulong()
        children = ctypes.POINTER(ctypes.c_ulong)()
        count = ctypes.c_uint()
        assert self.lib.XQueryTree(self.display, window, ctypes.byref(root),
                                   ctypes.byref(parent), ctypes.byref(children),
                                   ctypes.byref(count))
        result = [children[i] for i in range(count.value)]
        if children:
            self.lib.XFree(children)
        return result

    def input_regions(self, window):
        count = ctypes.c_int()
        ordering = ctypes.c_int()
        # ShapeInput = 2. An empty list means the window cannot consume pointer events.
        rectangles = self.shape.XShapeGetRectangles(self.display, window, 2,
                                                    ctypes.byref(count), ctypes.byref(ordering))
        regions = []
        if rectangles:
            values = ctypes.cast(rectangles, ctypes.POINTER(_XRectangle))
            regions = [(values[index].x, values[index].y,
                        values[index].width, values[index].height)
                       for index in range(count.value)]
            self.lib.XFree(rectangles)
        return regions

    def input_rectangles(self, window):
        return len(self.input_regions(window))

    def input_contains(self, window, x, y):
        return any(left <= x < left + width and top <= y < top + height
                   for left, top, width, height in self.input_regions(window))

    def double_click(self, x, y):
        assert self.xtst is not None
        root = self.lib.XDefaultRootWindow(self.display)
        self.lib.XWarpPointer(self.display, 0, root, 0, 0, 0, 0, x, y)
        self.lib.XSync(self.display, 0)
        for _ in range(2):
            # XTest delay=0 can stamp all four transitions with the same
            # millisecond; Qt then sees presses but cannot form a double-click.
            # Let the X server generate distinct, human-speed transitions.
            self.xtst.XTestFakeButtonEvent(self.display, 1, 1, 20)
            self.xtst.XTestFakeButtonEvent(self.display, 1, 0, 20)
        self.lib.XSync(self.display, 0)

    def pointer_target(self, x, y):
        root = self.lib.XDefaultRootWindow(self.display)
        self.lib.XWarpPointer(self.display, 0, root, 0, 0, 0, 0, x, y)
        self.lib.XSync(self.display, 0)
        root_out = ctypes.c_ulong()
        child = ctypes.c_ulong()
        x_root = ctypes.c_int()
        y_root = ctypes.c_int()
        x_window = ctypes.c_int()
        y_window = ctypes.c_int()
        mask = ctypes.c_uint()
        assert self.lib.XQueryPointer(self.display, root, ctypes.byref(root_out),
                                      ctypes.byref(child), ctypes.byref(x_root),
                                      ctypes.byref(y_root), ctypes.byref(x_window),
                                      ctypes.byref(y_window), ctypes.byref(mask))
        return child.value

    def move_resize(self, window, geometry):
        self.lib.XMoveResizeWindow(self.display, window, *geometry)
        self.lib.XFlush(self.display)

    def close(self):
        self.lib.XCloseDisplay.argtypes = [ctypes.c_void_p]
        self.lib.XCloseDisplay(self.display)


@pytest.mark.integration
def test_real_libmpv_renders_inside_qt_window_and_window_controls_remain_live():
    """A video frame reaches Qt's native XID while geometry and styles remain controllable."""
    if not os.environ.get("DISPLAY"):
        pytest.skip("X11 display is required")
    library = ctypes.util.find_library("mpv")
    if not library:
        pytest.skip("libmpv is required")
    _run_window_case("_exercise_legacy_x11_window")


def _exercise_legacy_x11_window():

    from PySide6.QtGui import QGuiApplication, QWindow

    from mediadl.watch.linux_window import LinuxOverlayWindow
    from mediadl.watch.player import MpvHandle

    app = QGuiApplication.instance() or QGuiApplication([])
    x11 = _X11()
    underlay = QWindow()
    underlay.setGeometry(80, 90, 450, 275)
    underlay.show()
    window = LinuxOverlayWindow()
    playback = None
    try:
        native_id = int(window.winId())
        window.set_requested_geometry(85, 95, 320, 180)
        window.set_click_through(False)
        window.show()
        assert _spin(app, lambda: window.isVisible())

        playback = MpvHandle(native_id, vo="x11", ao="null", pause="yes",
                             **{"force-window": "yes"})
        playback.command("loadfile", "av://lavfi:testsrc=duration=3:size=320x180:rate=10")
        assert _spin(app, lambda: bool(playback.events()) and bool(x11.children(native_id)), 10), (
            "real libmpv did not create an X11 child inside the Qt window"
        )
        window.sync_video_input()

        screen = window.screen()
        def video_is_coloured():
            image = screen.grabWindow(native_id).toImage()
            if image.isNull() or image.width() < 100 or image.height() < 100:
                return False
            # testsrc has distinct colour bars; a blank Qt surface can also be white.
            y = image.height() // 2
            samples = [image.pixelColor(image.width() * x // 4, y).getRgb()[:3]
                       for x in (1, 2, 3)]
            return len(set(samples)) > 1 and max(max(rgb) - min(rgb) for rgb in samples) > 50

        assert _spin(app, video_is_coloured, 8), "libmpv did not paint into the Qt X11 window"
        assert _spin(app, lambda: bool(x11.children(native_id))), "libmpv did not create its X11 child"
        for child in x11.children(native_id):
            assert x11.input_rectangles(child) == 0, "libmpv child intercepts pointer input"
        assert x11.input_rectangles(native_id) > 0, "interactive overlay cannot receive pointer input"
        assert x11.pointer_target(200, 170) == native_id, "pointer bypasses interactive overlay"
        window.hide()
        assert _spin(app, lambda: not window.isVisible())
        window.set_requested_geometry(115, 125, 400, 225)
        window.set_click_through(True)
        window.set_alpha(.45)
        assert _spin(app, lambda: x11.input_rectangles(native_id) == 0), (
            "click-through overlay still intercepts pointer input"
        )
        assert _spin(app, lambda: x11.pointer_target(200, 170) == int(underlay.winId())), (
            "pointer does not reach the underlying window"
        )
        assert abs(window.opacity() - .45) < .001
        assert int(window.winId()) == native_id, "style change invalidated libmpv's wid"
        window.show()
        assert _spin(app, lambda: window.isVisible())
        assert window.geometry().getRect() == (115, 125, 400, 225)
        assert _spin(app, video_is_coloured, 4), "video was lost after hide/show and style change"
    finally:
        if playback is not None:
            playback.close()
        window.hide()
        window.destroy()
        underlay.destroy()
        x11.close()


@pytest.mark.integration
def test_real_libmpv_render_api_keeps_video_in_one_controllable_qt_window():
    """Exercise the production libmpv VO, rather than the legacy X11 wid path."""
    if not os.environ.get("DISPLAY"):
        pytest.skip("X11 display is required")
    if not ctypes.util.find_library("mpv"):
        pytest.skip("libmpv is required")
    _run_window_case("_exercise_real_libmpv_render_api")


def _exercise_real_libmpv_render_api():
    """Run the GL and X11 assertions with a fresh QGuiApplication singleton."""

    from PySide6.QtCore import QEvent, QPointF, Qt
    from PySide6.QtGui import QGuiApplication, QKeyEvent, QMouseEvent, QWindow

    from mediadl.watch.linux_window import LinuxOverlayWindow
    from mediadl.watch.player import MpvHandle

    app = QGuiApplication.instance() or QGuiApplication([])
    x11 = _X11()
    underlay = QWindow()
    underlay.setGeometry(80, 90, 450, 275)
    underlay.show()
    window = LinuxOverlayWindow(render=True)
    playback = None
    try:
        native_id = int(window.winId())
        initial_children = x11.children(native_id)
        window.set_requested_geometry(85, 95, 320, 180)
        window.set_click_through(False)
        window.show()
        assert _spin(app, lambda: window.isExposed())

        playback = MpvHandle(None, vo="libmpv", ao="null", pause="no")
        window.attach_player(playback._library, playback._handle)
        playback.command("loadfile", "av://lavfi:testsrc=duration=5:size=320x180:rate=10")

        def video_is_coloured():
            image = window.screen().grabWindow(native_id).toImage()
            if image.isNull() or image.width() < 100 or image.height() < 100:
                return False
            middle = image.height() // 2
            samples = [image.pixelColor(image.width() * x // 4, middle).getRgb()[:3]
                       for x in (1, 2, 3)]
            return len(set(samples)) > 1 and max(max(rgb) - min(rgb) for rgb in samples) > 50

        assert _spin(app, video_is_coloured, 10), "render API did not paint a video frame"
        assert x11.children(native_id) == initial_children, "libmpv created a second X11 window"
        assert x11.pointer_target(200, 170) == native_id

        full_screen_requests = []
        leave_requests = []
        window.fullScreenAsked.connect(lambda: full_screen_requests.append(True))
        window.leaveFullScreenAsked.connect(lambda: leave_requests.append(True))
        double_click = QMouseEvent(
            QEvent.Type.MouseButtonDblClick, QPointF(80, 60),
            Qt.MouseButton.LeftButton, Qt.MouseButton.LeftButton,
            Qt.KeyboardModifier.NoModifier,
        )
        window.mouseDoubleClickEvent(double_click)
        window.keyPressEvent(QKeyEvent(
            QEvent.Type.KeyPress, Qt.Key.Key_Escape, Qt.KeyboardModifier.NoModifier,
        ))
        assert full_screen_requests == [True] and leave_requests == [True]
        window.showFullScreen()
        assert _spin(app, lambda: bool(window.windowState() & Qt.WindowState.WindowFullScreen))
        assert int(window.winId()) == native_id
        window.showNormal()
        assert _spin(app, lambda: not window.windowState() & Qt.WindowState.WindowFullScreen)

        window.hide()
        assert _spin(app, lambda: not window.isVisible())
        window.set_requested_geometry(115, 125, 400, 225)
        window.set_alpha(.4)
        window.set_click_through(True)
        window.show()
        assert _spin(app, lambda: window.isExposed())
        assert _spin(app, lambda: x11.input_rectangles(native_id) == 0)
        assert _spin(app, lambda: x11.pointer_target(200, 170) == int(underlay.winId()))
        assert int(window.winId()) == native_id
        assert window.geometry().getRect() == (115, 125, 400, 225)
        assert abs(window.opacity() - .4) < .001
        assert _spin(app, video_is_coloured, 5), "video disappeared after hide/show"
        window.set_click_through(False)
        assert _spin(app, lambda: x11.pointer_target(200, 170) == native_id)
    finally:
        window.detach_player()
        if playback is not None:
            playback.close()
        window.hide()
        window.shutdown()
        underlay.destroy()
        x11.close()


@pytest.mark.integration
def test_legacy_qcore_player_host_path_does_not_abort_subprocess():
    """The existing in-process player tests use QCoreApplication, not QGuiApplication."""
    code = """
from PySide6.QtCore import QCoreApplication
from mediadl.watch import player_host
from mediadl.watch.player import MpvError
app = QCoreApplication([])
class FakePlayer:
    def __init__(self, *args, **kwargs):
        raise MpvError('controlled failure')
player_host.MpvPlayer = FakePlayer
class Host:
    _token = 'token'
    _media_client = None
    _library_path = None
    _player = None
    _linux_window = None
    _window = 0
    _connect_timer = type('Timer', (), {'stop': lambda self: None})()
    def _send(self, *args, **kwargs):
        pass
host = Host()
player_host.PlayerHost._on_connected(host)
print('survived', flush=True)
"""
    result = subprocess.run([sys.executable, "-c", code], capture_output=True,
                            text=True, timeout=10)
    assert result.returncode == 0, (result.stdout, result.stderr)
    assert "survived" in result.stdout


@pytest.mark.integration
def test_program_geometry_is_not_reported_as_user_move_but_real_x11_move_survives_load():
    """Only a real X11 move updates host state, before the settle timer and later LOAD callbacks."""
    if not os.environ.get("DISPLAY"):
        pytest.skip("X11 display is required")
    _run_window_case("_exercise_real_x11_geometry")


def _exercise_real_x11_geometry():

    from PySide6.QtCore import QEvent, QPointF, Qt
    from PySide6.QtGui import QGuiApplication, QMouseEvent

    from mediadl.watch import player_host
    from mediadl.watch import player_ipc as ipc
    from mediadl.watch.linux_window import LinuxOverlayWindow

    class FakePlayer:
        def __init__(self):
            self.loaded = []

        def load(self, *args, **kwargs):
            self.loaded.append(args)

    class HostProbe:
        _apply_geometry = player_host.PlayerHost._apply_geometry
        _capture_linux_geometry = player_host.PlayerHost._capture_linux_geometry
        _on_user_moved_window = player_host.PlayerHost._on_user_moved_window
        _remember_user_geometry = player_host.PlayerHost._remember_user_geometry
        _window_rect = player_host.PlayerHost._window_rect
        _restore_window_state = player_host.PlayerHost._restore_window_state
        _geometry_is_full_screen = getattr(
            player_host.PlayerHost, "_geometry_is_full_screen", lambda _self: False,
        )
        _set_visible = player_host.PlayerHost._set_visible
        _handle = player_host.PlayerHost._handle

        def __init__(self, window):
            self._linux_window = window
            self._media_client = None
            self._player = FakePlayer()
            self._window = int(window.winId())
            self._geometry = {}
            self._visible = True
            self._user_moving = False
            self._auto_size_enabled = False
            self._auto_base_width = 360
            self._fitted_aspect = 0.0
            self._applied = 0
            self._state_timer = type("Timer", (), {"start": lambda _: None})()
            self.sent = []

        def _send(self, *args, **kwargs):
            self.sent.append((args, kwargs))

    app = QGuiApplication.instance() or QGuiApplication([])
    x11 = _X11()
    window = LinuxOverlayWindow()
    host = HostProbe(window)
    settled = []
    window.userGeometryChanged.connect(host._capture_linux_geometry)
    window.geometrySettled.connect(lambda: settled.append(True))
    window.geometrySettled.connect(host._on_user_moved_window)
    try:
        window.show()
        assert _spin(app, lambda: window.isVisible())
        programmed = (120, 130, 360, 220)
        host._handle(dict(zip(("t", "x", "y", "width", "height"),
                              (ipc.GEOMETRY, *programmed), strict=True)))
        assert _spin(app, lambda: window.geometry().getRect() == programmed)
        _spin(app, lambda: False, .4)
        assert not settled, "delayed X11 events made program geometry look like a user gesture"
        assert not any(args[0] == ipc.WINDOW for args, _ in host.sent)
        assert host._geometry == dict(zip(("x", "y", "width", "height"),
                                          programmed, strict=True))

        # A late compositor/X11 move can arrive after setGeometry returns.
        # Without an active pointer gesture, it must not become a saved choice.
        stale = (145, 155, 380, 230)
        x11.move_resize(int(window.winId()), stale)
        assert _spin(app, lambda: window.geometry().getRect() == stale)
        _spin(app, lambda: False, .4)
        assert host._geometry == dict(zip(("x", "y", "width", "height"),
                                          programmed, strict=True))
        assert not settled and not any(args[0] == ipc.WINDOW for args, _ in host.sent)
        host._restore_window_state()
        assert _spin(app, lambda: window.geometry().getRect() == programmed)

        # A real user move starts with Qt's move gesture and is captured
        # immediately, before the delayed X11 settle notification.
        window.startSystemMove = lambda: True
        press = QMouseEvent(
            QEvent.Type.MouseButtonPress, QPointF(180, 110),
            Qt.MouseButton.LeftButton, Qt.MouseButton.LeftButton,
            Qt.KeyboardModifier.NoModifier,
        )
        window.mousePressEvent(press)
        assert press.isAccepted()
        moved = (175, 185, 400, 245)
        x11.move_resize(int(window.winId()), moved)
        assert _spin(app, lambda: host._geometry == dict(zip(
            ("x", "y", "width", "height"), moved, strict=True)), .2), (
            "host did not capture a real move before the 250 ms settle timer"
        )
        assert not settled, "geometry was persisted before the user gesture settled"
        release = QMouseEvent(
            QEvent.Type.MouseButtonRelease, QPointF(180, 110),
            Qt.MouseButton.LeftButton, Qt.MouseButton.NoButton,
            Qt.KeyboardModifier.NoModifier,
        )
        window.mouseReleaseEvent(release)
        host._handle({"t": ipc.LOAD, "url": "video.mp4"})
        assert host._player.loaded
        assert _spin(app, lambda: bool(settled), 1)
        _spin(app, lambda: False, 1.1)
        assert window.geometry().getRect() == moved, "LOAD restored stale program geometry"
        windows = [fields for args, fields in host.sent if args[0] == ipc.WINDOW]
        assert windows == [dict(zip(("x", "y", "width", "height"), moved, strict=True))]
    finally:
        window.shutdown()
        x11.close()

