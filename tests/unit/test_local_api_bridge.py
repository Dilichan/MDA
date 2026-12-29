"""Разрешительный API Decky не открывает произвольные методы контроллеров."""

from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import uuid
from pathlib import Path
from types import SimpleNamespace
from typing import ClassVar

import pytest
from PySide6.QtCore import QCoreApplication, QEvent
from PySide6.QtNetwork import QLocalSocket

from mediadl.ui.bridge import API_VERSION, LocalApiBridge


class Queue:
    activeCount = 1
    paused = False
    totalSpeedText = "1 МБ/с"
    model = SimpleNamespace(items=[{"id": "one", "title": "Ролик"}])

    def addUrl(self, url):
        return "task" if url else ""

    def pauseTask(self, _task): return True
    def resumeTask(self, _task): return True
    def cancel(self, _task): return True
    def retry(self, _task): return True
    def remove(self, _task): return True
    def togglePauseAll(self): self.paused = not self.paused


class Watch:
    servers: ClassVar[list] = []
    connected = False
    status = "не подключено"
    roomCode = ""
    inRoom = False
    isHost = False
    canControl = False
    canStartAnyway = False
    members: ClassVar[list] = []
    queue: ClassVar[list] = []
    roomRunning = False
    playbackReady = False
    position = 0.0
    duration = 0.0
    volume = 60
    downloading = False
    downloadProgress = -1.0
    downloadText = ""
    browserPlayerUrl = ""
    fullscreenExitRevision = 0
    overlayVisible = False
    roomPrivate = False
    publicRooms: ClassVar[list] = []
    forgottenServers: ClassVar[list[str]] = []

    def __init__(self):
        self.roomReserved = False
        self.create_result = True
        self.calls: list[tuple] = []

    def addServer(self, _link): return True
    def selectServer(self, _id): return None
    def forgetServer(self, server_id): self.forgottenServers.append(server_id)
    def createRoom(self):
        self.calls.append(("create",))
        return self.create_result

    def setRoomPrivate(self, value):
        self.calls.append(("privacy", value))
        self.roomPrivate = value

    def joinPublicRoom(self, server, code):
        self.calls.append(("join_public", server, code))

    def refreshServerLoad(self): return None
    def joinRoom(self, code): self.calls.append(("join", code))
    def leaveRoom(self): return None
    def queueLink(self, _url): return True
    def togglePlayback(self): return None
    def seekTo(self, _position): return None
    def setVolume(self, value): self.volume = value
    def cancelDownload(self): return None
    def retryDownload(self): return None


def make_bridge() -> LocalApiBridge:
    return LocalApiBridge({"queue": Queue(), "watch": Watch()})  # type: ignore[arg-type]


def assert_server_accepts(name: str, server) -> None:
    client = QLocalSocket()
    try:
        client.connectToServer(name)
        assert client.waitForConnected(1000)
        assert server.waitForNewConnection(1000)
    finally:
        client.abort()


@pytest.mark.skipif(sys.platform == "win32", reason="Unix socket ownership")
def test_close_without_start_keeps_another_bridge_socket(qapp, monkeypatch, tmp_path):
    from mediadl.ui import bridge as bridge_module

    name = str(tmp_path / "control.sock")
    monkeypatch.setattr(bridge_module, "socket_name", lambda: name)
    owner = make_bridge()
    idle = make_bridge()
    try:
        assert owner.start()
        idle.close()
        assert Path(name).exists()
        assert_server_accepts(name, owner._server)
    finally:
        idle.close()
        owner.close()


@pytest.mark.skipif(sys.platform == "win32", reason="Unix socket ownership")
def test_second_bridge_cannot_take_a_live_socket(qapp, monkeypatch, tmp_path):
    from mediadl.ui import bridge as bridge_module

    name = str(tmp_path / "control.sock")
    monkeypatch.setattr(bridge_module, "socket_name", lambda: name)
    owner = make_bridge()
    contender = make_bridge()
    try:
        assert owner.start()
        assert Path(name).exists()
        assert_server_accepts(name, owner._server)
        assert contender.start() is False
        contender.close()
        assert Path(name).exists()
        assert_server_accepts(name, owner._server)
    finally:
        contender.close()
        owner.close()


@pytest.mark.skipif(sys.platform == "win32", reason="Unix socket ownership")
def test_bridge_reclaims_stale_unix_socket(qapp, monkeypatch, tmp_path):
    from mediadl.ui import bridge as bridge_module

    name = str(tmp_path / "control.sock")
    monkeypatch.setattr(bridge_module, "socket_name", lambda: name)
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as stale:
        stale.bind(name)
    assert Path(name).exists()

    bridge = make_bridge()
    try:
        assert bridge.start()
        assert_server_accepts(name, bridge._server)
    finally:
        bridge.close()


@pytest.mark.skipif(sys.platform == "win32", reason="Unix socket ownership")
def test_owner_close_removes_only_its_bound_endpoint(qapp, monkeypatch, tmp_path):
    from mediadl.ui import bridge as bridge_module

    names = [str(tmp_path / "owner.sock"), str(tmp_path / "foreign.sock")]
    current = [names[0]]
    monkeypatch.setattr(bridge_module, "socket_name", lambda: current[0])
    owner = make_bridge()
    foreign = make_bridge()
    try:
        assert owner.start()
        current[0] = names[1]
        assert foreign.start()

        owner.close()

        assert not Path(names[0]).exists()
        assert Path(names[1]).exists()
        assert_server_accepts(names[1], foreign._server)
    finally:
        owner.close()
        foreign.close()


class Sink:
    def __init__(self) -> None:
        self.data = bytearray()

    def write(self, data: bytes) -> int:
        self.data.extend(data)
        return len(data)

    def flush(self) -> bool:
        return True


def test_sleep_drops_old_decky_client_but_keeps_local_api_listening(qapp, monkeypatch, tmp_path):
    from mediadl.ui import bridge as bridge_module

    name = str(tmp_path / "sleep-control.sock")
    monkeypatch.setattr(bridge_module, "socket_name", lambda: name)
    bridge = make_bridge()
    first = QLocalSocket()
    second = QLocalSocket()
    try:
        assert bridge.start()
        first.connectToServer(name)
        assert first.waitForConnected(1000)
        assert bridge._server.waitForNewConnection(1000)
        bridge._accept()
        assert len(bridge._sockets) == 1

        bridge.reset_clients()
        qapp.processEvents()
        assert not bridge._sockets
        assert not bridge._buffers
        assert bridge._server.isListening()

        second.connectToServer(name)
        assert second.waitForConnected(1000)
        assert bridge._server.waitForNewConnection(1000)
        bridge._accept()
        assert len(bridge._sockets) == 1
    finally:
        first.abort()
        second.abort()
        bridge.close()


@pytest.fixture
def bridge(qapp, monkeypatch, tmp_path):
    from mediadl.ui import bridge as bridge_module

    monkeypatch.setattr(bridge_module, "socket_name", lambda: str(tmp_path / "control.sock"))
    instance = make_bridge()
    yield instance
    instance.close()
    instance.deleteLater()
    QCoreApplication.sendPostedEvents(instance, QEvent.Type.DeferredDelete)
    qapp.processEvents()


def test_snapshot_contains_ready_words_and_models(bridge):
    state = bridge.snapshot()
    assert state["api"] == API_VERSION
    assert state["downloads"]["items"][0]["title"] == "Ролик"
    assert state["room"]["status"] == "не подключено"


def test_snapshot_exposes_confirmed_browser_fullscreen_exit(bridge):
    watch = bridge._controllers["watch"]
    watch.fullscreenExitRevision = 4

    assert bridge.snapshot()["room"]["fullscreenExitRevision"] == 4


def test_snapshot_exposes_reservation_before_room_is_confirmed(bridge):
    watch = bridge._controllers["watch"]
    watch.roomReserved = True
    watch.inRoom = False

    room = bridge.snapshot()["room"]

    assert room["inRoom"] is False
    assert room["reserved"] is True


@pytest.mark.parametrize(
    ("method", "params"),
    [
        ("room.create", {"private": True}),
        ("room.join", {"code": "ABC-123"}),
        ("room.join_public", {"server": "other", "code": "ABC-123"}),
    ],
)
def test_qam_cannot_replace_a_reserved_room(bridge, method, params):
    watch = bridge._controllers["watch"]
    watch.roomReserved = True
    watch.inRoom = False
    socket = Sink()
    raw = json.dumps({
        "version": API_VERSION, "id": 7, "method": method, "params": params,
    }).encode()

    bridge._handle(socket, raw)  # type: ignore[arg-type]

    assert json.loads(socket.data) == {
        "id": 7, "ok": False, "error": "already_in_room",
    }
    assert watch.calls == []
    assert watch.roomPrivate is False


def test_local_api_create_and_join_report_real_result_when_room_is_free(bridge):
    watch = bridge._controllers["watch"]

    assert bridge.call("room.create", {"private": True}) is True
    assert watch.calls == [("privacy", True), ("create",)]
    assert watch.roomPrivate is True

    watch.create_result = False
    assert bridge.call("room.create", {"private": False}) is False
    assert bridge.call("room.join", {"code": "ABC-123"}) is True
    assert bridge.call("room.join_public", {"server": "other", "code": "XYZ-789"}) is True
    assert watch.calls[-4:] == [
        ("privacy", False), ("create",),
        ("join", "ABC-123"), ("join_public", "other", "XYZ-789"),
    ]


def test_unknown_method_is_rejected(bridge):
    with pytest.raises(ValueError, match="unknown_method"):
        bridge.call("python.eval", {"code": "anything"})


@pytest.mark.parametrize("quit_case", ["reply", "peer-close", "duplicate"])
@pytest.mark.parametrize("repeat", range(3))
def test_quit_answer_reaches_socket_before_about_to_quit_closes_api(tmp_path, quit_case, repeat):
    """Use an actual Qt event loop and local socket; quit ends that loop."""
    name = ("mda-quit-" + uuid.uuid4().hex if sys.platform == "win32"
            else str(tmp_path / "quit.sock"))
    script = r'''
import json
import sys
from PySide6.QtCore import QCoreApplication, QTimer
from PySide6.QtNetwork import QLocalSocket
from mediadl.ui import bridge as bridge_module

app = QCoreApplication([])
bridge_module.socket_name = lambda: sys.argv[1]
bridge = bridge_module.LocalApiBridge({"queue": object(), "watch": object()})
assert bridge.start()
app.aboutToQuit.connect(bridge.close)
client = QLocalSocket()
received = bytearray()
client.readyRead.connect(lambda: received.extend(bytes(client.readAll())))
def request_quit():
    request = json.dumps({"version": bridge_module.API_VERSION, "id": 9,
                          "method": "app.quit", "params": {}}).encode() + b'\n'
    client.write(request * (2 if sys.argv[2] == 'duplicate' else 1))
    if sys.argv[2] == 'peer-close':
        client.disconnectFromServer()
client.connected.connect(request_quit)
client.connectToServer(sys.argv[1])
watchdog = QTimer()
watchdog.setSingleShot(True)
watchdog.timeout.connect(app.quit)
watchdog.start(1500)
app.exec()
received.extend(bytes(client.readAll()))
assert watchdog.isActive(), "app.quit did not stop the application"
if sys.argv[2] != 'peer-close':
    assert received, "the service closed its API before replying"
    assert json.loads(received.splitlines()[0]) == {"id": 9, "ok": True, "result": True}
'''
    env = os.environ.copy()
    root = Path(__file__).resolve().parents[2]
    env["PYTHONPATH"] = str(root / "src") + os.pathsep + env.get("PYTHONPATH", "")
    result = subprocess.run(
        [sys.executable, "-c", script, name, quit_case], capture_output=True, text=True,
        env=env, timeout=5, check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr


def test_decky_can_forget_an_unreachable_server_without_vps_credentials(bridge):
    """Gaming Mode убирает локальную запись, не изображая SSH-снятие.

    У пользователя может уже не быть ни машины, ни пароля. Поэтому вызов
    принимает только идентификатор сохранённого сервера и идёт напрямую в
    тот же ``removeServer``, что обычный интерфейс приложения.
    """
    watch = bridge._controllers["watch"]
    watch.forgottenServers = []

    assert bridge.call("server.remove", {"id": "dead-vps"}) is True
    assert watch.forgottenServers == ["dead-vps"]


@pytest.mark.parametrize("method", ["room.create", "room.private"])
def test_privacy_parameter_must_be_a_real_boolean(bridge, method):
    with pytest.raises(ValueError, match="private_not_boolean"):
        bridge.call(method, {"private": "false"})


def test_socket_rejects_another_api_version(bridge):
    socket = Sink()
    raw = json.dumps({"version": 999, "id": 7, "method": "state"}).encode()
    bridge._handle(socket, raw)  # type: ignore[arg-type]
    response = json.loads(socket.data)
    assert response == {"id": 7, "ok": False, "error": "unsupported_api"}
