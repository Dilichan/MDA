"""New video shape travels through controller, IPC, host polling and Win32.

No native player, HWND, font or GUI is created. Only the mpv property port,
socket transport, scheduler and user32 boundary are doubles; the geometry
owners and their commands, state polling and window procedure are real.
"""

from __future__ import annotations

import ctypes
import sys
import threading
from ctypes import wintypes
from types import SimpleNamespace

import pytest
from PySide6.QtCore import QRect

from mediadl.ui.controllers import playback_controller as playback_module
from mediadl.watch import overlay, player_host, player_proxy
from mediadl.watch import player_ipc as ipc
from tests.unit.test_player_controller import controller, season  # noqa: F401
from tests.unit.test_watch_controller_lifecycle import FakeProcess

pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="Windows host geometry")

SCREEN = QRect(0, 0, 1920, 1080)
PLACE = (180, 100, 640, 360)


class _Signal:
    def connect(self, _slot):
        pass


class _User32:
    def __init__(self):
        self.current = PLACE
        self.moves = []
        self.GetClassLongPtrW = lambda *_args: player_host.CS_DBLCLKS
        self.SetClassLongPtrW = lambda *_args: 1
        self.GetWindowLongPtrW = lambda *_args: 4321
        self.SetWindowLongPtrW = lambda *_args: 4321
        self.CallWindowProcW = lambda *_args: 0
        self.IsWindow = lambda *_args: True
        self.IsWindowVisible = lambda *_args: True
        self.IsIconic = lambda *_args: False
        self.ShowWindow = lambda *_args: 1
        self.SetWindowPos = lambda *_args: 1

    def MoveWindow(self, _handle, x, y, width, height, _repaint):
        self.current = (x, y, width, height)
        self.moves.append(self.current)
        return True


class _Mpv:
    alive = True

    def __init__(self):
        self.size = (0, 0)
        self.reads = []

    def integer(self, name):
        self.reads.append(name)
        return self.size[0 if name == "dwidth" else 1]


class _Player:
    effective_speed = 1.0
    sample_mono_ms = 1
    position = duration = cache_duration = cache_speed = 0.0
    paused = seekable = True
    ready = loading = finished = buffering = seeking = False
    text_subtitles = 0

    def __init__(self):
        self._mpv = _Mpv()
        self.loaded = []

    def load(self, url, _audio, _start, *, subtitles=None):
        self.loaded.append(url)
        # A new LOAD can still expose the previous file's dimensions.
        self.ready, self.loading = False, True

    def shutdown(self):
        self._mpv.alive = False


@pytest.fixture
def scene(controller, season, settings, monkeypatch, qtbot):  # noqa: F811
    user32, callbacks, incoming, outgoing = _User32(), [], [], []
    socket_state = player_host.QLocalSocket.LocalSocketState

    class Timer:
        def __init__(self, *_args):
            self.timeout = _Signal()
            self._interval = 0

        def setInterval(self, interval):
            self._interval = interval

        def interval(self):
            return self._interval

        def start(self):
            pass

        def stop(self):
            pass

        def setSingleShot(self, _value):
            pass

        @staticmethod
        def singleShot(delay, action):
            callbacks.append((delay, action))

    class Socket:
        LocalSocketState = socket_state

        def __init__(self, *_args):
            self.connected = self.readyRead = self.disconnected = _Signal()
            self.process = None
            self._read_limit = 0

        def setReadBufferSize(self, limit):
            self._read_limit = limit

        def bytesToWrite(self):
            # This wire delivers the complete frame synchronously in write;
            # unlike a real asynchronous socket, it retains no queued bytes.
            return 0

        def setSocketDescriptor(self, _descriptor):
            return True  # The private channel arrives already connected.

        def state(self):
            return socket_state.ConnectedState

        def write(self, raw):
            frame = ipc.decode_line(raw)
            outgoing.append(frame)
            if frame["t"] == ipc.WINDOW:
                self.process.geometryChanged.emit(*(frame[k] for k in ("x", "y", "width", "height")))
            elif frame["t"] == ipc.LEAVE_FULL_SCREEN:
                self.process.fullScreenLeft.emit()
            elif frame["t"] == ipc.FULL_SCREEN:
                self.process.fullScreenRequested.emit()
            return len(raw)

    class CtypesPort:
        windll = SimpleNamespace(user32=user32)

        def __getattr__(self, name):
            return getattr(ctypes, name)

    monkeypatch.setattr(player_host, "ctypes", CtypesPort())
    monkeypatch.setattr(player_host, "QLocalSocket", Socket)
    monkeypatch.setattr(player_host, "QTimer", Timer)
    monkeypatch.setattr(player_host, "window_place", lambda _handle: user32.current)
    monkeypatch.setattr(player_host, "virtual_screen", lambda: SCREEN.getRect())
    monkeypatch.setattr(player_host, "full_screen_rect", lambda _rect: QRect(SCREEN))
    monkeypatch.setattr(playback_module, "full_screen_rect", lambda _rect: QRect(SCREEN))
    monkeypatch.setattr(overlay, "screen_area", lambda: QRect(SCREEN))
    monkeypatch.setattr(overlay, "screen_areas", lambda: [QRect(SCREEN)])

    class Process(FakeProcess):
        set_geometry = player_proxy.PlayerProcess.set_geometry

        def __init__(self, parent=None):
            super().__init__(parent)
            self.number = 0
            self.host = player_host.PlayerHost(0, "geometry-test")
            # This scene stands in for the decoder itself (`_player` below):
            # the host's own connect step would create the real one.
            callbacks[:] = [pair for pair in callbacks if pair[1] != self.host._on_connected]
            self.host._socket.process = self
            self.host._player = _Player()
            self.host._window = 123
            self.host._visible = True
            self.host._install_window_hit_test()

        def _send(self, kind, **fields):
            self.number += 1
            frame = ipc.decode_line(ipc.encode_line(kind, **fields, **{ipc.COMMAND_NUMBER: self.number}))
            incoming.append(frame)
            self.host._handle(frame)

        def load(self, url, audio_url=""):
            super().load(url, audio_url)
            self._send(ipc.LOAD, url=url, audio=audio_url)

    monkeypatch.setattr(playback_module, "PlayerProcess", Process)

    def start(*, default=False, place=PLACE):
        watch = settings.watch
        watch.overlay_x, watch.overlay_y = (-1, -1) if default else place[:2]
        watch.overlay_width, watch.overlay_height = place[2:]
        controller.addFolder(season.as_uri())
        return controller._player

    def tick(process, size, *, ready=True):
        player = process.host._player
        player._mpv.size = size
        player.ready, player.loading = ready, not ready
        process.host._send_state()

    def restore_callbacks():
        pending = callbacks.copy()
        callbacks.clear()
        for _delay, action in sorted(pending, key=lambda pair: pair[0]):
            action()

    def native_message(process, message, wparam=0, lparam=0):
        failures = []

        def deliver():
            try:
                process.host._wndproc_callback(123, message, wparam, lparam)
            except BaseException as error:
                failures.append(error)

        thread = threading.Thread(target=deliver, name="aspect-window-message")
        thread.start()
        thread.join(3)
        assert not thread.is_alive() and not failures
        if message == player_host.WM_EXITSIZEMOVE:
            qtbot.waitUntil(lambda: not process.host._user_moving, timeout=3000)

    yield SimpleNamespace(
        controller=controller, settings=settings, user32=user32, start=start,
        tick=tick, restore=restore_callbacks, native=native_message,
        incoming=incoming, outgoing=outgoing,
    )
    for process in FakeProcess.instances:
        if isinstance(process, Process):
            process.host.shutdown()
            process.host.deleteLater()
    callbacks.clear()


def test_native_resize_already_uses_current_cached_aspect_without_querying_mpv(scene):
    process = scene.start()
    scene.tick(process, (1440, 1080))
    scene.native(process, player_host.WM_ENTERSIZEMOVE)
    dragged = wintypes.RECT(180, 100, 820, 460)
    reads = process.host._player._mpv.reads.copy()
    scene.native(process, player_host.WM_SIZING, player_host.WMSZ_RIGHT, ctypes.addressof(dragged))
    assert (dragged.right - dragged.left, dragged.bottom - dragged.top) == (640, 480)
    assert process.host._player._mpv.reads == reads
    scene.user32.current = (dragged.left, dragged.top, 640, 480)
    scene.native(process, player_host.WM_EXITSIZEMOVE)
    assert (scene.settings.watch.overlay_width, scene.settings.watch.overlay_height) == (640, 480)


@pytest.mark.parametrize("placement", ["saved", "manual", "default"])
def test_new_video_fits_at_the_chosen_origin_and_current_width(scene, placement):
    process = scene.start(default=placement == "default")
    scene.tick(process, (1920, 1080))
    scene.restore()
    if placement == "manual":
        scene.native(process, player_host.WM_ENTERSIZEMOVE)
        scene.user32.current = (420, 150, 800, 450)
        scene.native(process, player_host.WM_EXITSIZEMOVE)
        assert (scene.settings.watch.overlay_x, scene.settings.watch.overlay_width) == (420, 800)
    before = scene.user32.current
    scene.controller.playNext()
    assert len(process.host._player.loaded) == 2
    size = (2560, 720) if placement == "default" else (1440, 1080)
    scene.tick(process, size)
    scene.restore()
    expected = (*before[:3], round(before[2] * size[1] / size[0]))
    assert scene.user32.current == expected, "new video changed the chosen origin/width or retained the old height"
    assert process.host._player._mpv.reads[-2:] == ["dwidth", "dheight"]


def test_late_positive_parameters_wait_for_current_ready_then_fit(scene):
    process = scene.start()
    scene.tick(process, (1920, 1080))
    scene.restore()
    scene.controller.playNext()
    before = scene.user32.current
    scene.tick(process, (1440, 1080), ready=False)
    scene.restore()
    assert scene.user32.current == before
    scene.tick(process, (0, 1080), ready=True)
    assert scene.user32.current == before
    scene.tick(process, (1440, 1080), ready=True)
    assert scene.user32.current == (*before[:3], 480)


def test_load_during_native_drag_waits_and_release_applies_only_latest_shape(scene):
    process = scene.start()
    scene.tick(process, (1920, 1080))
    scene.restore()
    scene.native(process, player_host.WM_ENTERSIZEMOVE)
    scene.user32.current = (430, 180, 600, 338)
    scene.controller.playNext()
    scene.tick(process, (720, 1280))
    scene.controller.playNext()
    scene.tick(process, (1920, 800))
    count = len(scene.user32.moves)
    scene.restore()
    assert len(scene.user32.moves) == count
    assert scene.user32.current == (430, 180, 600, 338), "LOAD pulled the window out of the drag"
    scene.native(process, player_host.WM_EXITSIZEMOVE)
    assert len(process.host._player.loaded) == 3
    assert scene.user32.current == (430, 180, 600, 250), "release left the previous video's shape"
    assert any(frame["t"] == ipc.WINDOW for frame in scene.outgoing)


def test_load_in_fullscreen_preserves_screen_then_exit_fits_latest_source(scene):
    process = scene.start()
    scene.tick(process, (1920, 1080))
    scene.restore()
    scene.controller.toggleFullScreen()
    assert scene.user32.current == SCREEN.getRect()
    scene.controller.playNext()
    scene.tick(process, (720, 1280))
    scene.controller.playNext()
    scene.tick(process, (1440, 1080))
    scene.restore()
    assert scene.user32.current == SCREEN.getRect()
    process.host._on_leave_full_screen_asked()
    # Host -> real IPC LEAVE_FULL_SCREEN -> controller -> GEOMETRY.
    assert not scene.controller.fullScreen
    assert scene.user32.current == (180, 100, 640, 480)


def test_geometry_cannot_restore_wrong_height_when_current_aspect_is_already_fitted(scene):
    process = scene.start(default=True)
    scene.tick(process, (1440, 1080))
    scene.restore()
    assert scene.user32.current[2:] == (640, 480)
    process.set_geometry(180, 100, 640, 360)
    scene.tick(process, (1440, 1080))
    assert scene.user32.current == (180, 100, 640, 480)


@pytest.mark.parametrize("place,size", [
    ((50, 100, 1700, 300), (2500, 500)),
    ((900, 480, 1000, 562), (1440, 1080)),
    ((300, 100, 1200, 675), (720, 1280)),
])
def test_screen_limits_apply_only_when_the_new_shape_would_leave_the_screen(scene, place, size):
    process = scene.start(place=place)
    scene.tick(process, size)
    scene.restore()
    x, y, width, height = scene.user32.current
    assert width / height == pytest.approx(size[0] / size[1], rel=0.002)
    assert 0 <= x <= 1920 - width and 0 <= y <= 1080 - height
    if place[2] / (size[0] / size[1]) <= 1080:
        assert (x, width) == (place[0], place[2])
        assert y == min(place[1], 1080 - height)
    else:
        assert height >= 1079, "an already visible window was reduced by an arbitrary screen fraction"
