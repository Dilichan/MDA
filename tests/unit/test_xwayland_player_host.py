"""XWayland player renders into its Qt-owned window without an mpv wid."""

from __future__ import annotations

import sys
from types import SimpleNamespace
from typing import ClassVar

import pytest
from PySide6.QtCore import QTimer

from mediadl.watch import player_host
from mediadl.watch import player_ipc as ipc

pytestmark = pytest.mark.skipif(
    not sys.platform.startswith("linux"), reason="Linux player backend only",
)


class Signal:
    def connect(self, slot):
        self.slot = slot

    def emit(self, *args):
        self.slot(*args)


class FakeGuiApplication:
    platform = "xcb"

    def platformName(self):
        return self.platform


class FakeWindow:
    instances: ClassVar[list[FakeWindow]] = []
    attach_error = None
    events: ClassVar[list[str]] = []

    def __init__(self, title, *, render=False, fit_resize=None):
        self.title = title
        self.render = render
        # Подгонка растягивания рукой: окно зовёт её на каждом шаге.
        self.fit_resize = fit_resize
        self.closed = False
        self.detached = False
        self.attached = []
        self.visibility = []
        self.geometry_requests = []
        self.input_syncs = 0
        self.userGeometryChanged = Signal()
        self.geometrySettled = Signal()
        self.fullScreenAsked = Signal()
        self.leaveFullScreenAsked = Signal()
        self.wheelTurned = Signal()
        self.renderFailed = Signal()
        self.instances.append(self)

    def winId(self):
        return 431

    def set_click_through(self, value):
        self.click_through = value

    def set_alpha(self, value):
        self.alpha = value

    def setVisible(self, value):
        self.visibility.append(value)

    def sync_video_input(self):
        self.input_syncs += 1

    def set_requested_geometry(self, *geometry):
        self.geometry_requests.append(geometry)

    def attach_player(self, *args):
        self.attached.append(args)
        self.events.append("attach")
        if self.attach_error is not None:
            raise self.attach_error

    def detach_player(self):
        self.detached = True
        self.events.append("detach")

    def shutdown(self):
        self.closed = True
        self.events.append("window_shutdown")


class FakePlayer:
    instances: ClassVar[list[FakePlayer]] = []

    def __init__(self, window_id, parent, **options):
        self.window_id = window_id
        self.options = options
        self.failed = Signal()
        self.chaptersChanged = Signal()
        self._mpv = SimpleNamespace(_library=object(), _handle=17)
        self.closed = False
        self.instances.append(self)

    def shutdown(self):
        self.closed = True
        FakeWindow.events.append("player_shutdown")


class Host:
    _token = "token"
    _player = None
    _linux_window = None
    _window = 0
    _connect_timer = SimpleNamespace(stop=lambda: None)
    _window_timer = SimpleNamespace(start=lambda: None, stop=lambda: None)
    _state_timer = SimpleNamespace(start=lambda: None, stop=lambda: None)
    _click_through = True
    _opacity = 0.9
    _load_number = 0
    _media_client = None
    _library_path = None
    _original_wndproc = 0
    _visible = False
    _aspect = 0.0

    def __init__(self):
        self.sent = []

    def _video_aspect(self):
        return player_host.PlayerHost._video_aspect(self)

    def _capture_linux_geometry(self):
        pass

    def _on_user_moved_window(self):
        pass

    def _on_full_screen_asked(self):
        pass

    def _on_leave_full_screen_asked(self):
        pass

    def _on_wheel_turned(self, _delta):
        pass

    def _send_chapters(self, *_args):
        pass

    def _restyle(self):
        player_host.PlayerHost._restyle(self)

    def _restore_window_hit_test(self):
        pass

    def _on_render_failed(self, message):
        player_host.PlayerHost._on_render_failed(self, message)

    def _send(self, kind, **fields):
        self.sent.append((kind, fields))


@pytest.fixture
def xcb_host(monkeypatch, qapp):
    app = FakeGuiApplication()
    exit_calls = []
    fake_core = type("FakeCore", (), {
        "instance": staticmethod(lambda: app),
        "exit": staticmethod(lambda code=0: exit_calls.append(code)),
    })
    monkeypatch.setattr(player_host, "QCoreApplication", fake_core)
    monkeypatch.setattr(player_host, "QGuiApplication", FakeGuiApplication)
    monkeypatch.setattr(player_host, "LinuxOverlayWindow", FakeWindow)
    monkeypatch.setattr(player_host, "MpvPlayer", FakePlayer)
    FakeWindow.instances = []
    FakeWindow.attach_error = None
    FakeWindow.events = []
    FakePlayer.instances = []
    host = Host()
    host._read_timer = QTimer(qapp)
    try:
        yield host, app, exit_calls
    finally:
        host._read_timer.stop()
        host._read_timer.deleteLater()


def test_xcb_host_uses_libmpv_render_api_without_wid_or_gpu_context(xcb_host):
    host, _app, exit_calls = xcb_host

    player_host.PlayerHost._on_connected(host)

    assert len(FakeWindow.instances) == 1
    window = FakeWindow.instances[0]
    assert window.render is True
    assert len(FakePlayer.instances) == 1
    player = FakePlayer.instances[0]
    assert player.window_id is None
    assert player.options["library_path"] is None
    assert player.options["vo"] == "libmpv"
    assert "gpu-context" not in player.options
    assert len(window.attached) == 1
    assert window.click_through is True
    assert window.alpha == 0.9
    assert [kind for kind, _ in host.sent] == [ipc.HELLO, ipc.READY]
    assert not exit_calls


def test_xcb_window_fits_each_resize_step_to_the_frame_like_wm_sizing(xcb_host):
    """Растягивание окна Linux подгоняет хост — тем же расчётом, что `WM_SIZING`.

    KWin 6 пропорций X11-окна не держит, поэтому окно тянет себя само, а
    каждый шаг подгоняет `fit_to_aspect` по формату кадра, который знает
    опрос сейчас (`_video_aspect`), а не в момент создания окна.
    """
    from PySide6.QtCore import Qt

    host, _app, _exit_calls = xcb_host
    player_host.PlayerHost._on_connected(host)
    fit = FakeWindow.instances[0].fit_resize
    assert callable(fit), "окно Linux растягивает KWin: формат кадра шагам никто не задаёт"

    host._aspect = 4 / 3
    for rect, edges, wm_sizing_edge in [
        ((100, 100, 740, 460), Qt.Edge.RightEdge, 2),
        ((100, 100, 740, 460), Qt.Edge.BottomEdge, 6),
        ((60, 40, 700, 460), Qt.Edge.TopEdge | Qt.Edge.LeftEdge, 4),
    ]:
        assert fit(rect, edges) == player_host.fit_to_aspect(rect, wm_sizing_edge, 4 / 3), edges
    # Формат ещё не известен: подгонки нет, окно тянется свободно.
    host._aspect = 0.0
    assert fit((100, 100, 740, 460), Qt.Edge.RightEdge) == (100, 100, 740, 460)


def test_xcb_render_setup_failure_reports_failed_and_cleans_up(xcb_host):
    host, _app, exit_calls = xcb_host
    FakeWindow.attach_error = RuntimeError("render setup failed")

    player_host.PlayerHost._on_connected(host)

    assert len(FakeWindow.instances) == 1
    assert FakeWindow.instances[0].closed
    assert FakeWindow.instances[0].detached
    assert len(FakePlayer.instances) == 1
    assert FakePlayer.instances[0].closed
    assert FakeWindow.events.index("detach") < FakeWindow.events.index("player_shutdown")
    assert FakeWindow.events.index("player_shutdown") < FakeWindow.events.index("window_shutdown")
    assert [kind for kind, _ in host.sent] == [ipc.HELLO, ipc.FAILED]
    assert host.sent[-1][1]["message"]
    assert exit_calls == [0]


def test_xcb_draw_failure_reports_current_load(xcb_host):
    host, _app, exit_calls = xcb_host
    player_host.PlayerHost._on_connected(host)
    host._load_number = 29

    FakeWindow.instances[0].renderFailed.emit("draw failed")

    assert host.sent[-1] == (
        ipc.FAILED, {"message": "draw failed", ipc.LOAD_NUMBER: 29},
    )
    assert exit_calls == [0]


def test_xcb_show_hide_geometry_and_shutdown_use_same_window(xcb_host):
    host, _app, exit_calls = xcb_host
    host._read_timer.start(60_000)

    player_host.PlayerHost._on_connected(host)
    window = FakeWindow.instances[0]
    player_host.PlayerHost._apply_geometry(
        host, {"x": 12, "y": 34, "width": 800, "height": 450},
    )
    player_host.PlayerHost._set_visible(host, True)
    player_host.PlayerHost._set_visible(host, False)
    player_host.PlayerHost.shutdown(host)
    assert not host._read_timer.isActive(), "shutdown retained its queued IPC read continuation"

    assert len(FakeWindow.instances) == 1
    assert window.geometry_requests == [(12, 34, 800, 450)]
    assert window.visibility == [True, False]
    assert window.input_syncs == 2
    assert window.detached and window.closed
    assert FakePlayer.instances[0].closed
    assert FakeWindow.events.index("detach") < FakeWindow.events.index("player_shutdown")
    assert FakeWindow.events.index("player_shutdown") < FakeWindow.events.index("window_shutdown")
    assert host._linux_window is None and host._player is None
    assert [kind for kind, _ in host.sent] == [ipc.HELLO, ipc.READY]
    assert not exit_calls


def test_offscreen_backend_fails_before_mpv_without_xwayland(xcb_host):
    host, app, exit_calls = xcb_host
    app.platform = "offscreen"

    player_host.PlayerHost._on_connected(host)

    assert FakeWindow.instances == []
    assert FakePlayer.instances == []
    assert [kind for kind, _ in host.sent] == [ipc.HELLO, ipc.FAILED]
    assert "X11/XWayland" in host.sent[-1][1]["message"]
    assert exit_calls == [0]
