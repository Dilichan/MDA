"""Ordinary stop shares Qt, physical resource drain and source-copy ownership.

The real native proxy, browser HTTP server and controllers run together. Only
the OS child and the slow physical release boundaries are controlled. No real
player child is launched on either platform.
"""

from __future__ import annotations

import json
import subprocess
import threading
import time
import types
from pathlib import Path

import pytest
import shiboken6
from PySide6.QtCore import QCoreApplication, QEvent, QRect, QTimer
from PySide6.QtNetwork import QLocalSocket

import mediadl
from mediadl.services import background_jobs
from mediadl.services.cookies import CookieService
from mediadl.ui.controllers import playback_controller as playback_module
from mediadl.ui.controllers.player_controller import PlayerController
from mediadl.ui.controllers.watch_controller import WatchController
from mediadl.watch import browser_player, local_copy, player_proxy
from mediadl.watch import player_ipc as ipc
from tests.unit.player_fakes import CapturedPlayerPipe, OwnedProcesses, wait_for_media_load


class Child(CapturedPlayerPipe):
    """poll is the sole physical exit acknowledgement, including after kill."""

    def __init__(self, rig):
        self.rig = rig
        self.returncode = None
        self.pid = 10000 + len(rig.children)
        self.exited = threading.Event()
        self.kills = 0

    def poll(self):
        if self.exited.is_set():
            self.returncode = 0
        return self.returncode

    def wait(self, timeout=None):
        self.rig.blocking.append(("Popen.wait", threading.get_ident()))
        if not self.exited.wait(min(timeout or 0.01, self.rig.wait_delay)):
            raise subprocess.TimeoutExpired("controlled-player", timeout)
        return self.poll()

    def kill(self):
        self.kills += 1

    terminate = kill


class Wire(QLocalSocket):
    def __init__(self, parent, rig):
        super().__init__(parent)
        self.rig = rig
        self.messages = []

    def state(self):
        return QLocalSocket.LocalSocketState.ConnectedState

    def write(self, data):
        self.messages.append(json.loads(data))
        return len(data)

    def flush(self):
        return True

    def waitForBytesWritten(self, _timeout):
        self.rig.blocking.append(("waitForBytesWritten", threading.get_ident()))
        time.sleep(self.rig.wait_delay)
        return True


class Lab:
    def __init__(self, root, settings, qtbot):
        self.root, self.settings, self.qtbot = root, settings, qtbot
        self.gui = threading.get_ident()
        self.children, self.owners, self.copies, self.gates = [], [], [], []
        self.blocking, self.release_sources, self.servers = [], [], []
        self.wait_delay = 0.0
        self.release_entered, self.release_gate = self.gate()
        self.epilogue_entered, self.epilogue_gate = self.gate()
        self.epilogue_gate.set()
        self.release_gate.set()
        self.held_job = None
        self.paths = [root / f"episode-{letter}.mp4" for letter in "ABC"]
        for path in self.paths:
            path.write_bytes(b"controlled local media")

    def gate(self):
        entered, release = threading.Event(), threading.Event()
        self.gates.append(release)
        return entered, release

    def controller(self, backend="native", watch=False):
        cls = WatchController if watch else PlayerController
        owner = cls(self.settings, CookieService(self.settings), object())
        self.owners.append(owner)
        if watch:
            assert owner._ensure_ready()
        else:
            for path in self.paths:
                owner._playlist.add_file(path)
            owner.playItem(owner.playlist[0]["id"])
            self.wait(lambda: owner._player is not None
                      and owner._player.analytics_sample.source == str(self.paths[0]))
        if backend == "native" and owner._player._process is not None:
            self.connect(owner._player)
        return owner

    def connect(self, player):
        wire = Wire(player, self)
        player._socket = wire
        player._handle({"t": ipc.HELLO, "token": player._token})
        player._handle({"t": ipc.READY})
        wait_for_media_load(player)
        return wire

    def wait(self, predicate, timeout=3000):
        self.qtbot.waitUntil(predicate, timeout=timeout)

    def pulse(self):
        beats = []
        timer = QTimer()
        timer.setInterval(2)
        timer.timeout.connect(lambda: beats.append(threading.get_ident()))
        timer.start()
        self.wait(lambda: len(beats) >= 2)
        return timer, beats


@pytest.fixture(scope="session")
def retirement_qt():
    return QCoreApplication.instance() or QCoreApplication([])


@pytest.fixture
def lab(tmp_path, settings, monkeypatch, retirement_qt, qtbot):
    expected = Path(__file__).resolve().parents[2] / "src/mediadl"
    assert Path(mediadl.__file__).resolve().parent == expected
    for module in (player_proxy, browser_player, local_copy):
        assert Path(module.__file__).resolve().parent == expected / "watch"
    assert Path(playback_module.__file__).resolve().parent == expected / "ui/controllers"
    monkeypatch.delenv("MDA_BROWSER_PLAYER", raising=False)
    library = tmp_path / "libmpv-2.dll"
    library.touch()
    monkeypatch.setattr(playback_module.components, "mpv_library_path", lambda: library)
    monkeypatch.setattr(playback_module.PlaybackController, "_install_hotkeys", lambda _self: None)
    monkeypatch.setattr(playback_module, "saved_geometry", lambda _watch: QRect(10, 20, 480, 270))
    monkeypatch.setattr(local_copy, "copies_root", lambda: tmp_path / "copies")
    monkeypatch.setattr(local_copy, "partials_root", lambda: tmp_path / "partials")
    instance = Lab(tmp_path, settings, qtbot)

    def popen(*_args, **_kwargs):
        child = Child(instance)
        instance.children.append(child)
        return child

    isolated_subprocess = types.SimpleNamespace(**vars(subprocess))
    isolated_subprocess.Popen = popen
    monkeypatch.setattr(player_proxy, "subprocess", isolated_subprocess)
    # Launch and strict tree retirement belong to the common owner; its
    # double keeps exit physical: poll() alone, set by the scenario.
    instance.owned = OwnedProcesses(popen).install(monkeypatch, player_proxy)

    def release_file(source):
        instance.blocking.append(("file-release probe", threading.get_ident()))
        instance.release_sources.append(source)
        instance.release_entered.set()
        # A broken synchronous baseline is bounded independently of Qt.
        if threading.get_ident() == instance.gui:
            instance.release_gate.wait(0.18)
        else:
            assert instance.release_gate.wait(5), "test did not release file probe"

    monkeypatch.setattr(player_proxy, "_wait_for_windows_file_release", release_file)
    real_run = background_jobs._LatestTask.run

    def task_run(task):
        real_run(task)
        if task.owner is instance.held_job:
            instance.epilogue_entered.set()
            assert instance.epilogue_gate.wait(5), "test did not release worker epilogue"

    monkeypatch.setattr(background_jobs._LatestTask, "run", task_run)
    native_server_init = browser_player.BoundedHTTPServer.__init__

    def server_init(server, *args, **kwargs):
        native_server_init(server, *args, **kwargs)
        instance.servers.append(server)

    monkeypatch.setattr(browser_player.BoundedHTTPServer, "__init__", server_init)
    yield instance
    for gate in instance.gates:
        gate.set()
    for child in instance.children:
        child.exited.set()
    for owner in instance.owners:
        owner.shutdown()
    for copy in instance.copies:
        copy.shutdown()
    instance.wait(lambda: all(owner.drained for owner in instance.owners)
                  and all(copy.drained for copy in instance.copies), timeout=5000)
    assert all(child.poll() is not None for child in instance.children)
    assert all(server.drained for server in instance.servers)
    assert instance.owned.qt_thread_calls() == []
    for owner in [*instance.owners, *instance.copies]:
        owner.deleteLater()
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    assert retirement_qt is QCoreApplication.instance()


def hold_browser_close(lab, monkeypatch, player):
    entered, release = lab.gate()
    native_close = player._server.shutdown

    def close():
        lab.blocking.append(("HTTP shutdown", threading.get_ident()))
        entered.set()
        if threading.get_ident() == lab.gui:
            release.wait(0.18)
        else:
            assert release.wait(5), "test did not release HTTP close"
        native_close()

    monkeypatch.setattr(player._server, "shutdown", close)
    lab.held_job = player._close_jobs
    return entered, release


@pytest.mark.parametrize("boundary", ["process", "file"])
def test_native_ordinary_stop_leaves_qt_alive_through_child_and_file_release(lab, boundary):
    owner = lab.controller()
    old, child = owner._player, lab.children[0]
    lab.wait_delay = 0.06
    lab.release_gate.clear()
    if boundary == "file":
        child.exited.set()
    timer, beats = lab.pulse()
    before = len(beats)
    began = time.monotonic()
    try:
        owner.stop()
        elapsed = time.monotonic() - began
        lab.wait(lambda: len(beats) >= before + 3)
        assert elapsed < 0.09, "ordinary Stop blocked the Qt thread on physical teardown"
        assert not [(name, ident) for name, ident in lab.blocking if ident == lab.gui], (
            "ordinary Stop performed a blocking socket/process/file operation on Qt"
        )
        assert shiboken6.isValid(old) and not old.drained
        owner.stop()
        owner.begin_shutdown()
        assert not owner.drained and len(lab.children) == 1
        child.exited.set()
        lab.wait(lab.release_entered.is_set)
        assert not owner.drained and shiboken6.isValid(old)
        lab.release_gate.set()
        lab.wait(lambda: owner.drained)
        assert all(ident == lab.gui for ident in beats)
        assert lab.release_sources == [str(lab.paths[0])]
    finally:
        timer.stop()


@pytest.mark.parametrize("backend", ["native", "browser"])
def test_stop_then_B_then_C_keeps_only_last_load_until_physical_resource_and_ack(
    lab, monkeypatch, backend,
):
    if backend == "browser":
        monkeypatch.setenv("MDA_BROWSER_PLAYER", "1")
    owner = lab.controller(backend)
    old = owner._player
    if backend == "native":
        lab.release_gate.clear()
        lab.held_job = old._release_jobs
        entered, release = lab.release_entered, lab.release_gate
    else:
        entered, release = hold_browser_close(lab, monkeypatch, old)
    lab.epilogue_gate.clear()
    timer, beats = lab.pulse()
    try:
        # AutoConnection genuinely queues the old owner's reports into Qt.
        def old_events():
            old.finished.emit()
            old.volumeStep.emit(1)
            old.geometryChanged.emit(999, 888, 777, 666)

        sender = threading.Thread(target=old_events, name="retired-player-reports")
        sender.start()
        sender.join(timeout=1)
        assert not sender.is_alive()
        owner.stop()
        if backend == "browser":
            assert not [(name, ident) for name, ident in lab.blocking if ident == lab.gui], (
                "ordinary Stop synchronously closed the HTTP server on Qt"
            )
        owner.playItem(owner.playlist[1]["id"])
        owner.playItem(owner.playlist[2]["id"])
        target = owner.playlist[2]["id"]
        def count():
            return len(lab.children) if backend == "native" else len(lab.servers)
        assert count() == 1, "replacement created a second resource before old owner drained"
        lab.wait(lambda: len(beats) >= 4)
        assert owner._playlist.current_id == target
        assert lab.settings.watch.overlay_x != 999
        if backend == "native":
            lab.children[0].exited.set()
        lab.wait(entered.is_set)
        assert shiboken6.isValid(old) and not old.drained
        assert count() == 1
        release.set()
        lab.wait(lab.epilogue_entered.is_set)
        # Queued ACK has already run, but the native runnable still owns work.
        lab.qtbot.wait(35)
        assert shiboken6.isValid(old) and not old.drained
        assert count() == 1, "Qt completion ACK alone started the next resource"
        lab.epilogue_gate.set()
        lab.wait(lambda: count() == 2)
        current = owner._player
        assert current is not old
        assert owner._playlist.current_id == target
        if backend == "native":
            wire = lab.connect(current)
            loads = [message["url"] for message in wire.messages if message["t"] == ipc.LOAD]
            assert len(loads) == 1 and loads[0].startswith("mda://"), "drain replayed an intermediate or lost the final LOAD"
            assert current._url == str(lab.paths[2])
            assert lab.owned.sources[-1][0] == str(lab.paths[2])
        else:
            assert current.media_path() == lab.paths[2]
            assert current.page_url
        assert all(ident == lab.gui for ident in beats)
    finally:
        timer.stop()


@pytest.mark.parametrize("backend", ["native", "browser"])
def test_repeated_stop_then_quit_cancels_pending_load_and_waits_every_owner(lab, monkeypatch, backend):
    if backend == "browser":
        monkeypatch.setenv("MDA_BROWSER_PLAYER", "1")
    owner = lab.controller(backend)
    old = owner._player
    if backend == "native":
        lab.release_gate.clear()
        entered, release = lab.release_entered, lab.release_gate
    else:
        entered, release = hold_browser_close(lab, monkeypatch, old)
    owner.stop()
    if backend == "browser":
        assert not [(name, ident) for name, ident in lab.blocking if ident == lab.gui], (
            "ordinary Stop synchronously closed the HTTP server on Qt"
        )
    owner.playItem(owner.playlist[1]["id"])
    owner.stop()
    owner.begin_shutdown()
    owner.begin_shutdown()
    def count():
        return len(lab.children) if backend == "native" else len(lab.servers)
    assert count() == 1, "stop/quit resurrected a pending player"
    assert not owner.drained and shiboken6.isValid(old)
    if backend == "native":
        lab.children[0].exited.set()
    lab.wait(entered.is_set)
    assert not owner.drained
    release.set()
    lab.wait(lambda: owner.drained)
    lab.qtbot.wait(50)
    assert count() == 1


@pytest.mark.parametrize("backend", ["native", "browser"])
def test_session_LOAD_lease_keeps_A_while_LocalCopy_downloads_B_and_leave_quit_drains(
    lab, monkeypatch, backend,
):
    if backend == "browser":
        monkeypatch.setenv("MDA_BROWSER_PLAYER", "1")
    url_a, url_b = "https://example.invalid/A", "https://example.invalid/B"
    prepared = local_copy.keep_as_copy(url_a, lab.paths[0], "A")
    assert prepared is not None
    found = local_copy.find_copy(url_a)
    assert found is not None
    owner = lab.controller(backend, watch=True)
    owner._copy.fetch(url_a)
    lab.wait(lambda: owner._player.has_source)
    old = owner._player
    if backend == "native":
        wire = lab.connect(old)
        assert any(message.get("url", "").startswith("mda://") for message in wire.messages)
        assert lab.owned.sources[-1][0] == str(found.file)
        old._handle({
            "t": ipc.STATE, ipc.APPLIED_NUMBER: old._commands,
            "ready": True, "paused": True, "duration": 30.0,
            "position": 0.0, "seekable": True,
        })
        lab.release_gate.clear()
        entered, release = lab.release_entered, lab.release_gate
        lab.held_job = old._release_jobs
    else:
        assert old.media_path() == found.file
        report = old.web_state()
        old.accept_report({
            "sourceRevision": report["sourceRevision"], "command": report["command"],
            "ready": True, "paused": True, "duration": 30.0, "position": 0.0,
        })
        entered, release = hold_browser_close(lab, monkeypatch, old)
    assert old.ready_to_play, "copy A must be physically opened, rather than only selected"
    lab.epilogue_gate.clear()
    downloading, download_release = lab.gate()
    folders = []

    def attempt(task, *_args):
        folders.append(task._target)
        task._target.mkdir(parents=True, exist_ok=True)
        (task._target / "B.part").write_bytes(b"B's accepted bytes")
        downloading.set()
        assert download_release.wait(5), "test did not release download B"
        return True

    monkeypatch.setattr(local_copy._FetchTask, "_attempt", attempt)
    owner._copy.fetch(url_b)
    lab.wait(downloading.is_set)
    folder_b = folders[0]
    # A belongs to the loaded player now; LocalCopy owns only B. A second
    # real copy owner keeps B across A's entire teardown.
    b_owner = local_copy.LocalCopy(lab.settings)
    lab.copies.append(b_owner)
    b_owner._hold_folder(folder_b)
    local_copy.trim_cache(keep=0)
    held_before_leave = found.file.is_file()
    if backend == "browser":
        assert held_before_leave, "A lost its LOAD lease when LocalCopy switched to B"
    owner._stop_session()
    local_copy.trim_cache(keep=0)
    held_after_leave = found.file.is_file()
    b_survived_leave = (folder_b / "B.part").read_bytes() == b"B's accepted bytes"
    owner._stop_session()
    owner.shutdown()
    assert not owner.drained
    if backend == "native":
        lab.children[0].exited.set()
    lab.wait(entered.is_set)
    local_copy.trim_cache(keep=0)
    held_at_probe = found.file.is_file()
    release.set()
    lab.wait(lab.epilogue_entered.is_set)
    lab.qtbot.wait(35)
    local_copy.trim_cache(keep=0)
    held_at_ack = found.file.is_file()
    assert not owner.drained
    lab.epilogue_gate.set()
    download_release.set()
    lab.wait(lambda: owner.drained)
    local_copy.trim_cache(keep=0)
    assert held_before_leave, "A lost its LOAD lease when LocalCopy switched to B"
    assert held_after_leave, "session cancel/release removed A before physical player exit"
    assert held_at_probe and held_at_ack, "A lease ended before physical file release and job return"
    assert b_survived_leave and (folder_b / "B.part").is_file(), "teardown of A removed B"
    assert not found.folder.exists(), "A lease remained after its physical player owner drained"
    if backend == "native":
        assert lab.release_sources == [str(found.file)]
        assert len(lab.children) == 1
    else:
        assert len(lab.servers) == 1


@pytest.mark.parametrize("backend", ["native", "browser"])
def test_new_LOAD_applied_without_ready_does_not_release_the_previously_open_copy(
    lab, monkeypatch, backend,
):
    if backend == "browser":
        monkeypatch.setenv("MDA_BROWSER_PLAYER", "1")
    urls = [f"https://example.invalid/confirmed-{name}" for name in "AB"]
    copies = []
    for url, source in zip(urls, lab.paths, strict=False):
        assert local_copy.keep_as_copy(url, source, source.stem) is not None
        copies.append(local_copy.find_copy(url))
    assert all(copy is not None for copy in copies)
    owner = lab.controller(backend, watch=True)
    owner._copy.fetch(urls[0])
    lab.wait(lambda: owner._player.has_source)
    player = owner._player
    wire = lab.connect(player) if backend == "native" else None

    def report(ready):
        state = {
            "ready": ready, "paused": True, "duration": 30.0,
            "position": 0.0, "seekable": True,
        }
        if backend == "native":
            player._handle({"t": ipc.STATE, ipc.APPLIED_NUMBER: player._commands, **state})
        else:
            current = player.web_state()
            player.accept_report({
                "sourceRevision": current["sourceRevision"],
                "command": current["command"], **state,
            })

    report(True)
    assert player.ready_to_play
    owner._copy.fetch(urls[1])
    if backend == "native":
        lab.wait(lambda: player._url == str(copies[1].file))
        wait_for_media_load(player)
        assert wire.messages[-1]["t"] == ipc.PAUSE
        assert lab.owned.sources[-1][0] == str(copies[1].file)
    else:
        lab.wait(lambda: player.media_path() == copies[1].file)
    report(False)  # LOAD accepted is not confirmation that old file A closed.
    local_copy.trim_cache(keep=0)
    assert copies[0].file.is_file(), "ordinary APPLIED released A before B was ready"
    assert copies[1].file.is_file()
    report(True)
    assert player.ready_to_play
    if backend == "native":
        assert player._media_confirmation == player._url
        # READY revokes the old byte source; its worker and the lease timer
        # must acknowledge physical close before the ordinary cache sweep.
        lab.wait(lambda: not player._media_timer.isActive())
    local_copy.trim_cache(keep=0)
    assert not copies[0].folder.exists(), "confirmed replacement retained the old source lease"
    owner._copy.release()
    local_copy.trim_cache(keep=0)
    assert copies[1].file.is_file(), "current ready source lost its own player lease"
