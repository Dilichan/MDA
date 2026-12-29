"""Real Qt players keep report outcomes with their source and current owner.

The native child alone is a controllable Popen double. Browser POSTs use the
real loopback server and deliberately leave Qt delivery pending while a new
intent or a new controller owner is selected.
"""

from __future__ import annotations

import json
import subprocess
import threading
import time
import types
import urllib.request
from collections.abc import Callable
from pathlib import Path

import pytest
from PySide6.QtCore import QCoreApplication, QEvent, QObject, QRect, QThread, Slot
from PySide6.QtNetwork import QLocalSocket

import mediadl
from mediadl.services.cookies import CookieService
from mediadl.ui.controllers import playback_controller as playback_module
from mediadl.ui.controllers.player_controller import PlayerController
from mediadl.watch import player_ipc as ipc
from mediadl.watch import player_proxy
from mediadl.watch.browser_player import BrowserPlayer
from mediadl.watch.player_proxy import PlayerProcess
from tests.unit.player_fakes import CapturedPlayerPipe, OwnedProcesses, wait_for_media_load


class NativeChild(CapturedPlayerPipe):
    """No OS child: wait/poll confirm exit and expose forgotten owners."""

    def __init__(self) -> None:
        self.returncode: int | None = None

    def poll(self) -> int | None:
        return self.returncode

    def wait(self, timeout: float | None = None) -> int:
        self.returncode = 0
        return self.returncode

    def terminate(self) -> None:
        self.returncode = 0

    def kill(self) -> None:
        self.returncode = -9


class CommandSocket(QLocalSocket):
    """A connected Qt socket which records the real proxy command encoder."""

    def __init__(self, parent: QObject) -> None:
        super().__init__(parent)
        self.messages: list[dict] = []

    def state(self):
        return QLocalSocket.LocalSocketState.ConnectedState

    def write(self, data: bytes) -> int:
        self.messages.append(json.loads(data))
        return len(data)

    def flush(self) -> bool:
        return True

    def waitForBytesWritten(self, _timeout: int = 30_000) -> bool:
        return True


class Reports(QObject):
    """Bound QObject slots retain Qt's actual automatic queued delivery."""

    def __init__(self, player) -> None:
        super().__init__()
        self.events: list[str] = []
        self.threads: list[QThread] = []
        player.stateChanged.connect(self.state)
        player.ready.connect(self.ready)
        player.finished.connect(self.finished)

    def record(self, event: str) -> None:
        self.events.append(event)
        self.threads.append(QThread.currentThread())

    @Slot()
    def state(self) -> None:
        self.record("state")

    @Slot()
    def ready(self) -> None:
        self.record("ready")

    @Slot()
    def finished(self) -> None:
        self.record("finished")


def flush_qt() -> None:
    # A delivery can itself post a signal to another participant in this same
    # QCore context. Process every hop without waiting on a wall-clock guess.
    for _ in range(8):
        QCoreApplication.processEvents()


def await_condition(condition: Callable[[], bool], timeout: float = 5.0) -> None:
    deadline = time.monotonic() + timeout
    while not condition():
        QCoreApplication.processEvents()
        if time.monotonic() >= deadline:
            raise AssertionError("owned Qt resources did not drain")
        time.sleep(0.001)


class Rig:
    def __init__(self, root: Path, settings) -> None:
        self.root, self.settings = root, settings
        self.players: list = []
        self.controllers: list[PlayerController] = []
        self.children: list[NativeChild] = []
        self.paths = []
        for index in range(3):
            path = root / f"episode-{index}.mp4"
            path.write_bytes(b"local video fixture")
            self.paths.append(path)

    def native(self) -> PlayerProcess:
        player = PlayerProcess()
        self.players.append(player)
        assert player.start()
        connect_native(player)
        player.load(str(self.paths[0]))
        wait_for_media_load(player)
        return player

    def browser(self, *, start: bool = False) -> BrowserPlayer:
        player = BrowserPlayer()
        self.players.append(player)
        if start:
            assert player.start()
        player.load(str(self.paths[0]))
        return player

    def controller(self) -> PlayerController:
        controller = PlayerController(self.settings, CookieService(self.settings), object())
        self.controllers.append(controller)
        for path in self.paths:
            assert controller._playlist.add_file(path) is not None
        controller.playItem(controller.playlist[0]["id"])
        await_condition(lambda: controller._player is not None
                        and controller._player.analytics_sample.source == str(self.paths[0]))
        return controller

    def close(self) -> None:
        for controller in self.controllers:
            controller.begin_shutdown()
        for player in self.players:
            player.begin_shutdown()
        await_condition(lambda: all(c.drained for c in self.controllers)
                        and all(p.drained for p in self.players))
        assert all(child.poll() is not None for child in self.children)
        for controller in self.controllers:
            controller.deleteLater()
        for player in self.players:
            player.deleteLater()
        QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
        flush_qt()


@pytest.fixture(scope="session")
def report_core_app():
    # Keep the singleton alive after this module finishes, including when the
    # next module starts pytest-qt's nested event loops for real TCP sockets.
    return QCoreApplication.instance() or QCoreApplication([])


@pytest.fixture
def rig(tmp_path, monkeypatch, settings, report_core_app):
    app = report_core_app
    # This also proves a worktree gate did not silently import main's editable
    # package. No vendor, pth file, or production module is copied for RED.
    expected = Path(__file__).resolve().parents[2] / "src" / "mediadl"
    assert Path(mediadl.__file__).resolve().parent == expected
    assert Path(player_proxy.__file__).resolve().parent == expected / "watch"
    monkeypatch.delenv("MDA_BROWSER_PLAYER", raising=False)
    library = tmp_path / "libmpv-2.dll"
    library.touch()
    monkeypatch.setattr(playback_module.components, "mpv_library_path", lambda: library)
    monkeypatch.setattr(PlayerController, "_install_hotkeys", lambda _self: None)
    monkeypatch.setattr(playback_module, "saved_geometry", lambda _watch: QRect(10, 20, 480, 270))
    monkeypatch.setattr(playback_module, "full_screen_rect", lambda _rect: QRect(0, 0, 1280, 720))
    instance = Rig(tmp_path, settings)

    def popen(*_args, **_kwargs):
        child = NativeChild()
        instance.children.append(child)
        return child

    isolated = types.SimpleNamespace(**vars(subprocess))
    isolated.Popen = popen
    monkeypatch.setattr(player_proxy, "subprocess", isolated)
    owned = OwnedProcesses(popen).install(monkeypatch, player_proxy)
    yield instance
    instance.close()
    assert owned.qt_thread_calls() == []
    assert app is QCoreApplication.instance()


def connect_native(player: PlayerProcess) -> None:
    # A replacement can already own the latest source while its backend waits
    # for the previous HTTP/PID owner. Authenticate only after actual start.
    await_condition(lambda: player._process is not None)
    player._socket = CommandSocket(player)
    player._handle({"t": ipc.HELLO, "token": player._token})
    player._handle({"t": ipc.READY})
    wait_for_media_load(player)


def native_report(player: PlayerProcess, *, ended: bool = False, subtitles: int = 0) -> dict:
    return {
        "t": ipc.STATE, ipc.APPLIED_NUMBER: player._commands,
        "position": 29.0, "duration": 30.0, "paused": True,
        "ready": True, "seekable": True, "finished": ended,
        "subtitles": subtitles,
    }


def browser_report(player: BrowserPlayer, *, ended: bool = False) -> dict:
    state = player.web_state()
    return {
        "sourceRevision": state["sourceRevision"], "command": state["command"],
        "position": 29.0, "duration": 30.0, "paused": True,
        "ready": True, "ended": ended,
    }


def post_report(player: BrowserPlayer, *, ended: bool = True) -> None:
    request = urllib.request.Request(
        player.page_url.replace("/room/", "/report/").rstrip("/"),
        data=json.dumps(browser_report(player, ended=ended)).encode(),
        headers={"Content-Type": "application/json"}, method="POST",
    )
    with urllib.request.urlopen(request, timeout=2) as response:
        assert response.status == 200
        json.load(response)


@pytest.mark.parametrize("signal", ["subtitlesFound", "stateChanged"])
@pytest.mark.parametrize("replacement", ["same", "different", "unload", "preconnect-same"])
def test_native_reentrant_source_selection_rejects_old_state_tail(rig, signal, replacement):
    player = rig.native()
    reports = Reports(player)
    observed: list[bool] = []

    def replace() -> None:
        if observed:
            return
        observed.append(player.ready_to_play)
        if replacement == "unload":
            player.unload()
        else:
            if replacement == "preconnect-same":
                # The old report is already being handled; its callback retires
                # the connection before LOAD is cached for the next handshake.
                player._dispose_socket(player._socket)
            path = rig.paths[1 if replacement == "different" else 0]
            player.load(str(path))

    getattr(player, signal).connect(replace)
    player._handle(native_report(player, ended=True, subtitles=1))

    assert observed == [True], "external callback must see the fully applied snapshot"
    assert not player.ready_to_play, "old STATE made the replacement source ready"
    assert "finished" not in reports.events, "old EOF escaped after a new source intent"
    assert player.has_source is (replacement != "unload")
    # A legitimate report of the new source must still get its one EOF.
    if replacement == "unload":
        player.load(str(rig.paths[0]))
    if player._socket is None:
        player._authorised = False
        connect_native(player)
    wait_for_media_load(player)
    player._handle(native_report(player))
    player._handle(native_report(player, ended=True))
    player._handle(native_report(player, ended=True))
    assert reports.events.count("finished") == 1


@pytest.mark.parametrize("signal", ["subtitlesFound", "stateChanged"])
@pytest.mark.parametrize("command", ["seek", "stop", "suspend"])
def test_native_reentrant_transport_intent_rejects_old_eof(rig, signal, command):
    player = rig.native()
    player._handle(native_report(player))
    reports = Reports(player)
    done = []

    def act() -> None:
        if done:
            return
        done.append(True)
        if command == "seek":
            assert player.seek(7.0)
        elif command == "stop":
            player.stop()
        else:
            player.system_suspend()

    getattr(player, signal).connect(act)
    player._handle(native_report(player, ended=True, subtitles=1))

    assert done == [True]
    assert "finished" not in reports.events, "old EOF survived seek/stop/suspend"
    if command == "seek":
        assert player.position == 7.0
        player._handle(native_report(player, ended=True, subtitles=1))
        player._handle(native_report(player, ended=True, subtitles=1))
        assert reports.events.count("finished") == 1, "seek consumed the next valid EOF"


@pytest.mark.parametrize("signal", ["subtitlesFound", "stateChanged"])
@pytest.mark.parametrize("command", ["volume", "speed"])
def test_native_small_callback_commands_preserve_current_eof_once(rig, signal, command):
    player = rig.native()
    reports = Reports(player)
    done = []

    def act() -> None:
        if done:
            return
        done.append(True)
        player.set_volume(41) if command == "volume" else player.set_speed(1.25)

    getattr(player, signal).connect(act)
    player._handle(native_report(player, ended=True, subtitles=1))
    player._handle(native_report(player, ended=True, subtitles=1))

    assert player.ready_to_play
    assert reports.events.count("finished") == 1


@pytest.mark.parametrize("signal", ["stateChanged", "ready"])
@pytest.mark.parametrize("command", ["same", "different", "unload", "seek", "suspend", "stop", "quit"])
def test_browser_reentrant_intent_rejects_old_ready_and_eof(rig, signal, command):
    player = rig.browser()
    reports = Reports(player)
    done = []

    def act() -> None:
        if done:
            return
        done.append(True)
        if command in {"same", "different"}:
            player.load(str(rig.paths[command == "different"]))
        elif command == "seek":
            assert player.seek(7.0)
        elif command == "suspend":
            player.system_suspend()
        elif command == "stop":
            player.stop()
        elif command == "quit":
            player.begin_shutdown()
        else:
            player.unload()

    getattr(player, signal).connect(act)
    player.accept_report(browser_report(player, ended=True))

    assert done == [True]
    assert reports.events.count("finished") == 0, "old browser EOF escaped reentrant intent"
    assert reports.events.count("ready") == (signal == "ready"), "stale ready escaped state callback"
    if command == "seek":
        assert player.position == 7.0
        player.accept_report(browser_report(player, ended=True))
        player.accept_report(browser_report(player, ended=True))
        assert reports.events.count("finished") == 1, "seek consumed the next valid browser EOF"
    elif command != "suspend":
        assert not player.ready_to_play


@pytest.mark.parametrize("signal", ["stateChanged", "ready"])
@pytest.mark.parametrize("command", ["volume", "speed"])
def test_browser_small_callback_commands_preserve_ready_and_eof_once(rig, signal, command):
    player = rig.browser()
    reports = Reports(player)
    done = []

    def act() -> None:
        if done:
            return
        done.append(True)
        player.set_volume(41) if command == "volume" else player.set_speed(1.25)

    getattr(player, signal).connect(act)
    player.accept_report(browser_report(player, ended=True))
    player.accept_report(browser_report(player, ended=True))

    assert player.ready_to_play
    assert reports.events.count("ready") == 1
    assert reports.events.count("finished") == 1


@pytest.mark.parametrize("command", ["same", "different", "unload", "seek", "suspend", "stop", "quit"])
def test_http_report_waiting_for_qt_cannot_outlive_source_or_command(rig, command):
    player = rig.browser(start=True)
    # SEEK has a valid ready source before the late HTTP report is admitted.
    player.accept_report(browser_report(player))
    reports = Reports(player)
    post_report(player)
    assert reports.events == [], "HTTP worker must leave delivery to the QObject thread"

    if command in {"same", "different"}:
        player.load(str(rig.paths[command == "different"]))
    elif command == "seek":
        assert player.seek(7.0)
    elif command == "suspend":
        player.system_suspend()
    elif command == "stop":
        player.stop()
    elif command == "quit":
        player.begin_shutdown()
    else:
        player.unload()
    reports.events.clear()  # Only signals delivered after the new intent count.
    flush_qt()

    assert reports.events == [], "admitted HTTP report emitted after its intent expired"
    if command == "seek":
        assert player.position == 7.0
    else:
        assert not player.ready_to_play


@pytest.mark.parametrize("command", ["volume", "speed"])
def test_http_non_source_command_does_not_permanently_consume_current_eof(rig, command):
    player = rig.browser(start=True)
    reports = Reports(player)
    post_report(player)
    player.set_volume(41) if command == "volume" else player.set_speed(1.25)
    flush_qt()
    post_report(player)
    flush_qt()
    post_report(player)
    flush_qt()

    assert player.ready_to_play
    assert reports.events.count("ready") == 1
    assert reports.events.count("finished") == 1
    assert all(thread is player.thread() for thread in reports.threads)


SIGNALS = [
    ("finished", ()), ("stateChanged", ()), ("volumeStep", (1,)),
    ("failed", ("retired source failed",)), ("crashed", (False,)),
    ("geometryChanged", (111, 222, 777, 444)), ("fullScreenRequested", ()),
    ("fullScreenLeft", ()), ("audioDevicesChanged", ([{"name": "old", "description": "old"}],)),
    ("chaptersChanged", ()),
]


@pytest.mark.parametrize(("signal", "args"), SIGNALS, ids=[item[0] for item in SIGNALS])
def test_controller_queued_retired_signal_cannot_touch_new_native_owner(rig, signal, args):
    controller = rig.controller()
    old = controller._player
    initial = (controller.volume, controller.fullScreen, controller.audioDevices,
               rig.settings.watch.overlay_x, rig.settings.watch.overlay_y,
               rig.settings.watch.overlay_width, rig.settings.watch.overlay_height)
    errors = []

    def emit_old() -> None:
        try:
            getattr(old, signal).emit(*args)
        except BaseException as error:
            errors.append(error)

    thread = threading.Thread(target=emit_old, name="queued-old-player-signal")
    thread.start()
    thread.join(timeout=2)
    assert not thread.is_alive() and not errors
    controller.stop()
    target = controller.playlist[1]["id"]
    controller.playItem(target)
    await_condition(lambda: controller._player is not None and controller._player is not old
                    and controller._player.analytics_sample.source == str(rig.paths[1]))
    assert initial == (controller.volume, controller.fullScreen, controller.audioDevices,
                       rig.settings.watch.overlay_x, rig.settings.watch.overlay_y,
                       rig.settings.watch.overlay_width, rig.settings.watch.overlay_height), (
        "retired event changed state while the replacement file was resolving")
    current = controller._player
    assert current is not old
    connect_native(current)
    if signal == "fullScreenLeft":
        controller.toggleFullScreen()
    before = (
        controller.volume, controller.fullScreen, controller.audioDevices,
        rig.settings.watch.overlay_x, rig.settings.watch.overlay_y,
        rig.settings.watch.overlay_width, rig.settings.watch.overlay_height,
    )
    notices, notifications = [], []
    controller.notice.connect(lambda *values: notices.append(values))
    controller.playbackChanged.connect(lambda: notifications.append("playback"))
    controller.chaptersChanged.connect(lambda: notifications.append("chapters"))
    controller.overlayChanged.connect(lambda: notifications.append("overlay"))
    controller.audioDevicesChanged.connect(lambda: notifications.append("audio"))
    flush_qt()

    assert controller._player is current
    assert controller._playlist.current_id == target, "retired EOF advanced the new playlist"
    assert before == (
        controller.volume, controller.fullScreen, controller.audioDevices,
        rig.settings.watch.overlay_x, rig.settings.watch.overlay_y,
        rig.settings.watch.overlay_width, rig.settings.watch.overlay_height,
    ), "retired event changed the current owner's state"
    assert notices == []
    assert notifications == [], "retired event still reached controller subscribers"

    # The very same signal from the exact current owner must remain connected.
    getattr(current, signal).emit(*args)
    flush_qt()
    if signal == "finished":
        assert controller._playlist.current_id == controller.playlist[2]["id"]
    elif signal == "volumeStep":
        assert controller.volume > before[0]
    elif signal in {"failed", "crashed"}:
        assert notices
    elif signal in {"fullScreenRequested", "fullScreenLeft"}:
        assert controller.fullScreen is not before[1]
    elif signal == "geometryChanged":
        assert rig.settings.watch.overlay_x == args[0]
    elif signal == "audioDevicesChanged":
        assert controller.audioDevices != before[2]
    else:
        assert notifications


def test_browser_http_retirement_and_native_replacement_share_one_qt_context(rig, monkeypatch):
    monkeypatch.setenv("MDA_BROWSER_PLAYER", "1")
    controller = rig.controller()
    old = controller._player
    assert isinstance(old, BrowserPlayer)
    reports = Reports(old)
    post_report(old)
    assert reports.events == []
    controller.stop()
    monkeypatch.delenv("MDA_BROWSER_PLAYER")
    target = controller.playlist[1]["id"]
    controller.playItem(target)
    await_condition(lambda: controller._player is not None and controller._player is not old
                    and controller._player.analytics_sample.source == str(rig.paths[1]))
    current = controller._player
    assert isinstance(current, PlayerProcess)
    connect_native(current)
    current._handle(native_report(current))
    flush_qt()

    assert controller.thread() is current.thread() is reports.thread()
    assert controller._player is current
    assert controller._playlist.current_id == target
    assert current.ready_to_play
    assert controller.playing
    # Legitimate current EOF advances exactly one item after the old HTTP EOF
    # has been dropped. Native callbacks also change pause during this report.
    current._handle(native_report(current, ended=True))
    assert controller._playlist.current_id == controller.playlist[2]["id"]
