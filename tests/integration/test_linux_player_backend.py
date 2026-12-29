"""Linux player selects Qt xcb and renders libmpv inside that window."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from mediadl.watch import player_host


def _source_env() -> dict[str, str]:
    env = os.environ.copy()
    env["PYTHONPATH"] = os.pathsep.join((
        str(Path(player_host.__file__).resolve().parents[2]),
        env.get("PYTHONPATH", ""),
    ))
    return env


@pytest.mark.integration
@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Linux Qt backend only")
def test_non_xcb_gui_backend_fails_before_starting_unmanaged_mpv():
    """In a Wayland session without XWayland, playback reports failure instead of READY."""
    code = """
from PySide6.QtGui import QGuiApplication
from mediadl.watch import player_host
from mediadl.watch import player_ipc as ipc

app = QGuiApplication([])
assert app.platformName() == "offscreen"
launched = []

class FakePlayer:
    def __init__(self, *args, **kwargs):
        launched.append((args, kwargs))
        self.failed = type("Signal", (), {"connect": lambda self, slot: None})()
        self.chaptersChanged = type("Signal", (), {"connect": lambda self, slot: None})()

player_host.MpvPlayer = FakePlayer
player_host.QCoreApplication.quit = staticmethod(lambda: None)

class Host:
    _token = "token"
    _player = None
    _media_client = None
    _library_path = None
    _linux_window = None
    _window = 0
    _connect_timer = type("Timer", (), {"stop": lambda self: None})()
    _window_timer = type("Timer", (), {"start": lambda self: None})()
    _state_timer = type("Timer", (), {"start": lambda self: None})()

    def __init__(self):
        self.sent = []

    def _send(self, kind, **fields):
        self.sent.append((kind, fields))

    def _send_chapters(self, *_args):
        pass

host = Host()
player_host.PlayerHost._on_connected(host)
assert not launched, "mpv was launched without a managed Qt/X11 window"
assert len(host.sent) == 2, host.sent
assert host.sent[0][0] == ipc.HELLO, host.sent
assert host.sent[1][0] == ipc.FAILED, host.sent
assert host.sent[1][1].get("message"), host.sent
assert not any(kind == ipc.READY for kind, _ in host.sent), host.sent
"""
    env = _source_env()
    env["QT_QPA_PLATFORM"] = "offscreen"
    env.pop("DISPLAY", None)
    env.pop("WAYLAND_DISPLAY", None)
    result = subprocess.run(
        [sys.executable, "-c", code], env=env, capture_output=True, text=True,
        timeout=15, check=False,
    )
    assert result.returncode == 0, (result.stdout, result.stderr)


@pytest.mark.integration
@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Linux Qt backend only")
def test_xcb_host_attaches_libmpv_renderer_even_with_wayland_display():
    """An xcb Qt window owns the render surface; mpv gets no X11 wid."""
    if not shutil.which("xvfb-run") and not os.environ.get("DISPLAY"):
        pytest.skip("X11 display is required")
    code = """
from types import SimpleNamespace

from PySide6.QtGui import QGuiApplication
from mediadl.watch import player_host
from mediadl.watch import player_ipc as ipc

app = QGuiApplication([])
assert app.platformName() == "xcb"
launched = []
attached = []

class Signal:
    def connect(self, slot):
        pass

class FakePlayer:
    def __init__(self, window_id, parent, **options):
        launched.append((window_id, options))
        self.failed = Signal()
        self.chaptersChanged = Signal()
        self._mpv = SimpleNamespace(_library=object(), _handle=17)

    def shutdown(self):
        pass

player_host.MpvPlayer = FakePlayer
player_host.LinuxOverlayWindow.attach_player = lambda self, *args: attached.append(args)

class Host:
    _token = "token"
    _player = None
    _media_client = None
    _library_path = None
    _linux_window = None
    _window = 0
    _connect_timer = type("Timer", (), {"stop": lambda self: None})()
    _window_timer = type("Timer", (), {"start": lambda self: None})()
    _state_timer = type("Timer", (), {"start": lambda self: None})()
    _capture_linux_geometry = lambda self: None
    _on_user_moved_window = lambda self: None
    _on_full_screen_asked = lambda self: None
    _on_leave_full_screen_asked = lambda self: None
    _on_wheel_turned = lambda self, delta: None
    _send_chapters = lambda self, *args: None
    _restyle = lambda self: None
    _on_render_failed = lambda self, message: None

    def __init__(self):
        self.sent = []

    def _send(self, kind, **fields):
        self.sent.append((kind, fields))

host = Host()
try:
    player_host.PlayerHost._on_connected(host)
    assert len(launched) == 1, launched
    window_id, options = launched[0]
    assert window_id is None
    assert options["library_path"] is None
    assert options.get("vo") == "libmpv", options
    assert "gpu-context" not in options, options
    assert len(attached) == 1, attached
    assert any(kind == ipc.READY for kind, _ in host.sent), host.sent
finally:
    if host._linux_window is not None:
        host._linux_window.shutdown()
"""
    env = _source_env()
    env["QT_QPA_PLATFORM"] = "xcb"
    env["WAYLAND_DISPLAY"] = "wayland-999"
    command = [sys.executable, "-c", code]
    if shutil.which("xvfb-run"):
        command = ["xvfb-run", "-a", *command]
    result = subprocess.run(
        command, env=env, capture_output=True, text=True, timeout=20, check=False,
    )
    assert result.returncode == 0, (result.stdout, result.stderr)


@pytest.mark.integration
@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Linux Qt backend only")
@pytest.mark.parametrize(
    ("wayland", "display", "expected_platform"),
    [
        (True, True, "xcb"),
        (True, False, "offscreen"),
        (False, True, "xcb"),
        (False, False, "offscreen"),
    ],
)
def test_player_host_main_selects_backend_inside_child_process(
    wayland, display, expected_platform,
):
    """DISPLAY selects xcb even when Qt's parent session is Wayland."""
    code = """
import logging
import os
from mediadl.app import hardening
from mediadl.watch import player_host

class Signal:
    def connect(self, slot):
        pass

class App:
    def __init__(self, args):
        assert os.environ["QT_QPA_PLATFORM"] == os.environ["EXPECTED_PLATFORM"]
        if os.environ["EXPECTED_PLATFORM"] == "xcb":
            assert "WAYLAND_DISPLAY" not in os.environ
        self.aboutToQuit = Signal()

    def setQuitOnLastWindowClosed(self, value):
        assert value is False

    def exec(self):
        return 0

class Host:
    def __init__(self, channel, token, *, media_client=None, library_path=None):
        assert (channel, token) == (23456, "token")
        assert media_client.channel == 23457
        assert library_path is None

    def shutdown(self):
        pass

player_host.setup_player_logging = logging.NullHandler
hardening.log_report = lambda logger: None
player_host.QCoreApplication = App
player_host.QGuiApplication = App
player_host.PlayerHost = Host
# The private channel is taken from stdin first; this probe has none.
class MediaClient:
    def __init__(self, channel): self.channel = channel
    def close(self): pass
player_host.MediaClient = MediaClient
player_host.player_channel.Duplex = lambda descriptor: descriptor
player_host.player_channel.take_child_channel = lambda standard=0: 23456 + standard
assert player_host.main(["stdio", "token"]) == 0
"""
    env = _source_env()
    if display:
        env["DISPLAY"] = ":777"
    else:
        env.pop("DISPLAY", None)
    if wayland:
        env["WAYLAND_DISPLAY"] = "wayland-777"
    else:
        env.pop("WAYLAND_DISPLAY", None)
    env["XDG_SESSION_TYPE"] = "wayland" if wayland else "x11"
    env["EXPECTED_PLATFORM"] = expected_platform
    if wayland:
        env["QT_QPA_PLATFORM"] = "wayland"
    else:
        env.pop("QT_QPA_PLATFORM", None)
    result = subprocess.run(
        [sys.executable, "-c", code], env=env, capture_output=True, text=True,
        timeout=15, check=False,
    )
    assert result.returncode == 0, (result.stdout, result.stderr)
