"""Independent client checks for the Desktop/Gaming room handoff."""

from __future__ import annotations

import json
import os
import threading
from types import SimpleNamespace

import pytest
from PySide6.QtCore import QObject, QTimer, Signal
from PySide6.QtNetwork import QAbstractSocket
from PySide6.QtQml import QJSEngine

from mediadl.ui.controllers.watch_controller import WatchController
from mediadl.utils.paths import qml_root
from mediadl.watch import handoff, protocol, room_client
from mediadl.watch.room_client import RoomClient, _MembershipPhase
from tests.unit.room_client_state import CurrentSocket, joined_room, transport_ready

ROOM_CODE = "ACD-34F"
PEER_ID = "peer-stable"
TOKEN = "previous-one-time-token"


@pytest.fixture
def handoff_controllers(settings, qapp, qtbot):
    from mediadl.services.background_jobs import LatestJob
    from mediadl.services.cookies import CookieService

    owners = []

    def create(client=None):
        controller = WatchController(settings, CookieService(settings), object())
        owners.append(controller)
        if client is not None:
            controller._room.close()
            controller._room = client
            client.handoffRestored.connect(controller._on_handoff_restored)
            client.handoffFailed.connect(controller._on_handoff_failed)
        return controller

    def idle(controller):
        qtbot.waitUntil(lambda: all(job.idle for job in controller.findChildren(LatestJob)), timeout=3000)

    yield create, idle
    for controller in owners:
        controller.shutdown()
    for controller in owners:
        qtbot.waitUntil(lambda controller=controller: controller.drained, timeout=3000)



def _restore_client(monkeypatch) -> tuple[RoomClient, list[dict]]:
    client = RoomClient()
    sent: list[dict] = []
    monkeypatch.setattr(client, "open", lambda *_args: setattr(client, "_want_connection", True))
    monkeypatch.setattr(client, "_send", lambda frame: sent.append(frame) or True)
    assert client.restore_handoff(
        "wss://room.example.invalid/ws", "Хозяин", "", PEER_ID, TOKEN, ROOM_CODE
    )
    return client, sent


def _welcome(peer_id: str = PEER_ID) -> dict:
    return protocol.message(
        protocol.WELCOME, peer_id=peer_id, version=protocol.PROTOCOL_VERSION,
        resume_token="rotated-one-time-token", upload_token="new-upload-token",
    )


def _room(code: str = ROOM_CODE) -> dict:
    return protocol.message(
        protocol.ROOM, code=code, host=PEER_ID, private=False,
        members=[{"id": PEER_ID, "host": True, "canControl": True}],
        queue=[], queue_revision=1,
        source={
            "kind": protocol.SOURCE_URL, "url": "https://example.invalid/film.mp4",
            "title": "Фильм", "revision": 3, "owner": PEER_ID,
        },
        playback={"paused": True, "position": 47.25, "intent": 2},
    )


def test_prepare_requires_ack_then_closes_without_leave(qapp, monkeypatch):
    client = RoomClient()
    transport_ready(client)
    client._membership.phase = _MembershipPhase.JOINED
    client._room_code = ROOM_CODE
    client._peer_id = PEER_ID
    client._resume_token = TOKEN
    monkeypatch.setattr(RoomClient, "connected", property(lambda _self: True))
    sent: list[dict] = []

    def send(frame: dict) -> bool:
        sent.append(frame)
        if frame["t"] == protocol.HANDOFF_PREPARE:
            QTimer.singleShot(0, lambda: client._on_message(
                protocol.encode(protocol.message(protocol.HANDOFF_READY))
            ))
        return True

    monkeypatch.setattr(client, "_send", send)
    identity = client.prepare_handoff()
    assert identity == {
        "peer_id": PEER_ID, "resume_token": TOKEN, "room_code": ROOM_CODE,
    }
    assert [frame["t"] for frame in sent] == [protocol.HANDOFF_PREPARE]
    client.close_for_handoff()
    assert all(frame["t"] != protocol.LEAVE_ROOM for frame in sent)


def test_missing_ack_refuses_ticket_and_normal_close_leaves(qapp, monkeypatch):
    client = RoomClient()
    transport_ready(client)
    client._membership.phase = _MembershipPhase.JOINED
    client._room_code = ROOM_CODE
    client._peer_id = PEER_ID
    client._resume_token = TOKEN
    monkeypatch.setattr(RoomClient, "connected", property(lambda _self: True))
    monkeypatch.setattr(room_client, "HANDOFF_ACK_LIMIT_MS", 20)
    sent: list[dict] = []
    monkeypatch.setattr(client, "_send", lambda frame: sent.append(frame) or True)
    assert client.prepare_handoff() is None
    client.close_for_handoff()
    assert [frame["t"] for frame in sent] == [
        protocol.HANDOFF_PREPARE, protocol.HANDOFF_CANCEL, protocol.PING, protocol.LEAVE_ROOM,
    ]


def test_restore_keeps_peer_role_source_pause_and_rotates_token(qapp, monkeypatch):
    client, sent = _restore_client(monkeypatch)
    restored: list[bool] = []
    sources: list[dict] = []
    client.handoffRestored.connect(lambda: restored.append(True))
    client.sourceReceived.connect(sources.append)

    client._on_connected()
    assert sent[0]["resume_token"] == TOKEN
    assert sent[0]["handoff"] is True
    client._handle_welcome(_welcome())
    client._handle_room(_room())

    assert restored == [True]
    assert client.in_room and client.is_host
    assert client.room_code == ROOM_CODE
    assert client._resume_token == "rotated-one-time-token"
    assert sources[0]["url"] == "https://example.invalid/film.mp4"
    assert sources[0]["playback"]["paused"] is True
    assert sources[0]["playback"]["position"] == 47.25
    assert all(frame["t"] != protocol.JOIN_ROOM for frame in sent)
    client.close()


def test_refused_resume_never_falls_back_to_join(qapp, monkeypatch):
    client, sent = _restore_client(monkeypatch)
    failures: list[bool] = []
    client.handoffFailed.connect(lambda: failures.append(True))
    client._on_connected()
    client._handle_welcome(_welcome("new-peer"))
    assert failures == [True]
    assert not client.room_reserved
    assert not client._want_connection
    assert all(frame["t"] != protocol.JOIN_ROOM for frame in sent)


def test_wrong_room_and_version_refusal_clear_handoff(qapp, monkeypatch):
    for refusal in ("room", "version"):
        client, sent = _restore_client(monkeypatch)
        failures: list[bool] = []
        client.handoffFailed.connect(lambda result=failures: result.append(True))
        client._on_connected()
        client._handle_welcome(_welcome())
        if refusal == "room":
            client._handle_room(_room("BCD-45E"))
        else:
            client._handle_error(protocol.error_message(protocol.ERR_VERSION))
        assert failures == [True]
        assert not client.room_reserved
        assert not client._want_connection
        assert all(frame["t"] != protocol.JOIN_ROOM for frame in sent)


def test_reconnect_during_restore_does_not_send_unconfirmed_join(qapp, monkeypatch):
    client, sent = _restore_client(monkeypatch)
    client._on_connected()
    client._handle_welcome(_welcome())
    client._on_disconnected()
    assert client._membership.request.action == protocol.JOIN_ROOM
    assert client._handoff_restore_expected
    assert client._membership.resume_requested
    assert all(frame["t"] != protocol.JOIN_ROOM for frame in sent)
    client.close()


def test_normal_exit_revokes_prepared_or_restored_ticket(
    monkeypatch, handoff_controllers, tmp_path, qtbot, request,
):
    from mediadl.services.background_jobs import _LatestTask

    create, idle = handoff_controllers
    native_clear, native_run = handoff.clear, _LatestTask.run
    gates, current = [], []
    request.addfinalizer(lambda: [gate.set() for gate in gates])
    # Windows exercises the actual unlink under this Linux-only capability;
    # the bytes and syscall stay real, within the test's private directory.
    ticket_os = dict(vars(os))
    if not hasattr(os, "getuid"):
        ticket_os["getuid"] = lambda: 1
    monkeypatch.setattr(handoff, "os", SimpleNamespace(**ticket_os))

    def run(task):
        data = current[0]
        owned = task.owner is data["job"]
        if owned:
            assert data["queue"].wait(3), "test did not admit its queued file runnable"
        native_run(task)
        if owned:
            data["epilogue"].set()
            assert data["exit"].wait(3), "test did not release its physical file runnable"

    monkeypatch.setattr(_LatestTask, "run", run)
    for saved, restored in ((True, False), (False, True)):
        for order in ("disk-first", "server-first"):
            folder = tmp_path / f"{saved}-{order}"
            folder.mkdir(mode=0o700)
            monkeypatch.setattr(handoff, "_directory", lambda folder=folder: folder)
            assert handoff.save(_ticket(TOKEN))
            location = folder / "room-handoff.json"
            controller = create()
            transport_ready(controller._room)
            joined_room(controller._room, ROOM_CODE)
            controller._room._handoff_prepared = saved
            controller._handoff_saved = saved
            controller._handoff_recovery_active = restored
            controller._handoff_ticket = {"resume_token": TOKEN}
            data = {
                "job": controller._handoff_file._jobs,
                "queue": threading.Event(), "exit": threading.Event(),
                "epilogue": threading.Event(), "cleared": threading.Event(),
                "events": [], "revoke": [], "cancel": [],
            }
            gates.extend((data["queue"], data["exit"]))
            current[:] = [data]
            if order == "disk-first":
                data["queue"].set()

            def clear(data=data):
                # Native clear has no dependency on the server cancellation.
                result = native_clear()
                data["revoke"].append(result)
                data["events"].append("disk")
                data["cleared"].set()
                return result

            def send(frame, data=data, controller=controller, order=order):
                if frame["t"] == protocol.HANDOFF_CANCEL:
                    # Model command acceptance independently of disk ACK.
                    # A fast worker can finish before an external call returns;
                    # a queued worker can begin after the command is accepted.
                    if order == "disk-first":
                        qtbot.waitUntil(data["cleared"].is_set, timeout=3000)
                    assert not controller._handoff_saved
                    assert not controller._handoff_recovery_active
                    assert controller._handoff_ticket is None
                    data["cancel"].append(frame)
                    data["events"].append("server")
                    data["queue"].set()
                return True

            monkeypatch.setattr(handoff, "clear", clear)
            monkeypatch.setattr(controller._room, "_send", send)
            controller.cancel_handoff()
            qtbot.waitUntil(data["epilogue"].is_set, timeout=3000)
            assert not location.exists()
            assert data["revoke"] == [True]
            assert len(data["cancel"]) == 1
            assert data["events"] == (["disk", "server"] if order == "disk-first" else ["server", "disk"])
            assert not controller._handoff_saved
            assert not controller._handoff_recovery_active
            assert controller._handoff_ticket is None
            assert not controller._room._handoff_prepared
            controller.shutdown()
            qtbot.wait(20)
            assert not controller.drained, "file ACK hid a still-running physical pool owner"
            data["exit"].set()
            idle(controller)
            qtbot.waitUntil(lambda controller=controller: controller.drained, timeout=3000)
            assert data["revoke"] == [True]
            assert len(data["cancel"]) == 1


def _ticket(token: str) -> dict[str, str | int]:
    return {
        "protocol": protocol.PROTOCOL_VERSION,
        "server_id": "saved-server", "server_binding": "a" * 64,
        "peer_id": PEER_ID, "resume_token": token, "room_code": ROOM_CODE,
    }


def test_handoff_complete_follows_atomic_save_of_rotated_ticket(tmp_path, monkeypatch, handoff_controllers):
    monkeypatch.setattr(handoff, "_directory", lambda: tmp_path)
    assert handoff.save(_ticket(TOKEN))
    location = tmp_path / "room-handoff.json"
    events: list[str] = []
    actual_save = handoff.save

    def save(ticket: dict[str, str | int]) -> bool:
        events.append("save-start")
        result = actual_save(ticket)
        events.append("save-done")
        return result

    client, sent = _restore_client(monkeypatch)
    monkeypatch.setattr(RoomClient, "connected", property(lambda _self: True))

    def send(frame: dict) -> bool:
        if frame["t"] == protocol.HANDOFF_COMPLETE:
            events.append("complete")
            assert json.loads(location.read_text(encoding="utf-8"))["resume_token"] == (
                "rotated-one-time-token"
            )
        sent.append(frame)
        return True

    monkeypatch.setattr(client, "_send", send)
    create, idle = handoff_controllers
    controller = create(client)
    controller._handoff_ticket = _ticket(TOKEN)
    monkeypatch.setattr(handoff, "save", save)

    client._on_connected()
    client._handle_welcome(_welcome())
    assert events == []
    client._handle_room(_room())
    idle(controller)

    assert events == ["save-start", "save-done", "complete"]
    assert [frame["t"] for frame in sent if frame["t"] != protocol.PING] == [
        protocol.HELLO, protocol.HANDOFF_COMPLETE,
    ]
    assert controller._handoff_recovery_active
    assert controller._handoff_ticket is None
    client.close()


def test_failed_atomic_save_keeps_old_ticket_and_sends_no_complete(tmp_path, monkeypatch, handoff_controllers):
    monkeypatch.setattr(handoff, "_directory", lambda: tmp_path)
    assert handoff.save(_ticket(TOKEN))
    location = tmp_path / "room-handoff.json"
    before = location.read_bytes()
    client, sent = _restore_client(monkeypatch)
    monkeypatch.setattr(RoomClient, "connected", property(lambda _self: True))
    create, idle = handoff_controllers
    controller = create(client)
    controller._handoff_ticket = _ticket(TOKEN)
    monkeypatch.setattr(handoff.os, "fsync", lambda _fd: (_ for _ in ()).throw(OSError("disk")))

    client._on_connected()
    client._handle_welcome(_welcome())
    client._handle_room(_room())
    idle(controller)

    assert [frame["t"] for frame in sent if frame["t"] != protocol.PING] == [
        protocol.HELLO,
    ]
    assert not controller._handoff_recovery_active
    assert location.read_bytes() == before
    assert not list(tmp_path.glob(".handoff-*"))
    client.close()


def test_normal_reconnect_hello_does_not_claim_cold_handoff(qapp, monkeypatch):
    client = RoomClient()
    client._want_connection = True
    client._peer_id = PEER_ID
    client._resume_token = TOKEN
    client._room_code = ROOM_CODE
    joined_room(client, ROOM_CODE)
    sent: list[dict] = []
    monkeypatch.setattr(client, "_send", lambda frame: sent.append(frame) or True)
    client._on_disconnected()
    client._on_connected()

    assert sent[0]["resume_token"] == TOKEN
    assert "handoff" not in sent[0]
    client.close()


def test_room_client_sends_complete_only_after_confirmed_room(qapp, monkeypatch):
    client = RoomClient()
    sent: list[dict] = []
    monkeypatch.setattr(RoomClient, "connected", property(lambda _self: True))
    monkeypatch.setattr(client, "_send", lambda frame: sent.append(frame) or True)
    client.complete_handoff()
    assert sent == []
    client._membership.phase = _MembershipPhase.JOINED
    client._room_code = ROOM_CODE
    client.complete_handoff()
    assert sent == [protocol.message(protocol.HANDOFF_COMPLETE)]


def test_qml_normal_quit_cancels_transfer_but_session_handoff_keeps_it(qapp):
    source = (qml_root() / "Main.qml").read_text(encoding="utf-8")
    start = source.index("function forceQuit(preserveRoom) {")
    end = source.index("\n    }\n\n    onClosing:", start) + len("\n    }")
    engine = QJSEngine()
    script = (
        "var events=[]; var window={_quitting:false};"
        "var appController={cancelSessionHandoff:function(){events.push('cancel');}};"
        "var Qt={quit:function(){events.push('quit');}};"
        + source[start:end]
        + "forceQuit(true); var first=events.slice();"
        "events=[]; window._quitting=false; forceQuit();"
        "JSON.stringify({session:first,normal:events});"
    )
    result = engine.evaluate(script)
    assert not result.isError(), result.toString()
    assert result.toString() == '{"session":["quit"],"normal":["cancel","quit"]}'


OLD_SERVER = "wss://old.example.invalid/ws"
NEW_SERVER = "wss://new.example.invalid/ws"
OLD_PIN = "sha256:" + "a" * 64
NEW_PIN = "sha256:" + "b" * 64
NEW_PEER = "peer-of-new-server"
NEW_SERVER_TOKEN = "token-of-new-server"


class _RoomSocket(QObject):
    """Сокет без сети вместо QWebSocket.

    Настоящий ``open()`` проходит с ним свой путь целиком: прервать прежнее
    подключение, открыть новое, отправить HELLO. Сокет помнит, к какому
    серверу открыт каждый кадр и сколько раз соединение закрыли.
    """

    disconnected = Signal()
    connected = Signal()
    textMessageReceived = Signal(str)
    errorOccurred = Signal(object)
    sslErrors = Signal(list)

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self.current = QAbstractSocket.SocketState.UnconnectedState
        self.opened: list[str] = []
        self.closed = 0
        self.frames: list[tuple[str, dict]] = []
        self.answer = None

    def setMaxAllowedIncomingMessageSize(self, _size):
        pass

    def setMaxAllowedIncomingFrameSize(self, _size):
        pass

    def state(self):
        return self.current

    def bytesToWrite(self) -> int:
        return 0

    def open(self, url) -> None:
        self.opened.append(url.toString())
        self.current = QAbstractSocket.SocketState.ConnectingState

    def abort(self) -> None:
        self.current = QAbstractSocket.SocketState.UnconnectedState

    def close(self) -> None:
        self.closed += 1
        self.current = QAbstractSocket.SocketState.UnconnectedState

    def flush(self) -> bool:
        return True

    def sslConfiguration(self) -> None:
        return None

    def errorString(self) -> str:
        return ""

    def sendTextMessage(self, text: str) -> int:
        frame = json.loads(text)
        self.frames.append((self.opened[-1], frame))
        if self.answer is not None:
            self.answer(frame)
        return len(text.encode("utf-8"))

    def accept(self) -> None:
        """Сервер принял TCP и TLS; HELLO ещё впереди."""
        self.current = QAbstractSocket.SocketState.ConnectedState

    def drop(self) -> None:
        self.current = QAbstractSocket.SocketState.UnconnectedState

    def sent(self, server: str, kind: str) -> list[dict]:
        return [
            frame for address, frame in self.frames
            if address == server and frame["t"] == kind
        ]


class TestServerChangeDuringRestore:
    """Смена сервера, пока восстановление передачи ждёт WELCOME.

    Билет передачи — пропуск того же участника на прежнем сервере. Человек,
    который до ответа выбрал другой сервер (другой адрес или тот же адрес с
    другим отпечатком), от прежней комнаты отказался. Новый сервер выдаёт
    новый peer_id, и это не отказ передачи: раньше ожидание восстановления
    переживало смену сервера, и первый же WELCOME нового сервера закрывал
    только что открытое соединение и выключал переподключение.
    """

    @staticmethod
    def _client(socket: _RoomSocket, monkeypatch) -> tuple[RoomClient, dict[str, list], CurrentSocket]:
        sockets = []
        def factory(**kwargs):
            current = socket if not sockets else _RoomSocket(**kwargs)
            if sockets:
                current.answer = sockets[-1].answer
            sockets.append(current)
            return current
        monkeypatch.setattr(room_client, "QWebSocket", factory)
        client = RoomClient()
        # Проверка отпечатка — не предмет этих проверок: сертификат каждого
        # сервера считаем совпавшим с тем, что передан в open().
        monkeypatch.setattr(room_client.qt_pinning, "peer_trusted", lambda _config, _pin: True)
        events: dict[str, list] = {"failed": [], "restored": [], "sources": []}
        client.handoffFailed.connect(lambda: events["failed"].append(True))
        client.handoffRestored.connect(lambda: events["restored"].append(True))
        client.sourceReceived.connect(events["sources"].append)
        return client, events, CurrentSocket(client, sockets)

    @staticmethod
    def _welcome_of_new_server() -> str:
        return protocol.encode(protocol.message(
            protocol.WELCOME, peer_id=NEW_PEER, version=protocol.PROTOCOL_VERSION,
            resume_token=NEW_SERVER_TOKEN, upload_token="upload-of-new-server",
        ))

    @pytest.mark.parametrize(
        ("server", "pin"),
        [(NEW_SERVER, OLD_PIN), (OLD_SERVER, NEW_PIN)],
        ids=["другой адрес", "тот же адрес с другим отпечатком"],
    )
    def test_new_server_welcome_keeps_the_new_connection(
        self, qapp, monkeypatch, server, pin
    ):
        socket = _RoomSocket()
        client, events, socket = self._client(socket, monkeypatch)
        try:
            assert client.restore_handoff(
                OLD_SERVER, "Хозяин", OLD_PIN, PEER_ID, TOKEN, ROOM_CODE
            )
            client.open(server, "Хозяин", pin)
            socket.accept()
            client._on_connected()
            client._on_message(self._welcome_of_new_server())

            assert socket.opened == [OLD_SERVER, server]
            assert events["failed"] == [], "смена сервера названа отказом передачи"
            assert socket.closed == 0, "только что открытое соединение закрыто"
            assert client._want_connection, "переподключение к новому серверу выключено"
            assert client.connected
            assert client.peer_id == NEW_PEER
            # Комнаты прежнего сервера на новом нет и показывать её нельзя.
            assert not client.room_reserved
            assert not client.in_room
            assert client.room_code == ""
            assert events["restored"] == [] and events["sources"] == []
            hello = socket.sent(server, protocol.HELLO)
            assert len(hello) == 1
            assert "resume_token" not in hello[0]
            assert "handoff" not in hello[0]

            # Обрыв без членства не требует resume; прежний билет остаётся дома.
            socket.drop()
            client._on_disconnected()
            client._reconnect_timer.stop()
            client._reconnect()
            socket.accept()
            client._on_connected()
            hello = socket.sent(server, protocol.HELLO)
            assert "resume_token" not in hello[-1]
            assert "handoff" not in hello[-1]
            client._on_message(self._welcome_of_new_server())

            assert events["failed"] == []
            assert client.connected and client._want_connection
            assert all(TOKEN not in json.dumps(frame) for _address, frame in socket.frames)
            assert all(frame["t"] != protocol.JOIN_ROOM for _address, frame in socket.frames)
        finally:
            client.close()

    @pytest.mark.parametrize("moment", ["подключается", "ждёт WELCOME"])
    def test_same_server_open_keeps_restoring_the_room(self, qapp, monkeypatch, moment):
        """Повторный open() того же сервера (адрес и отпечаток) — не отказ.

        Например, человек нажал «Подключиться», пока восстановление шло.
        Билет и признак передачи уходят тому же серверу, и тот же peer
        возвращается в свою комнату, как без этого нажатия.
        """
        socket = _RoomSocket()
        client, events, socket = self._client(socket, monkeypatch)
        try:
            assert client.restore_handoff(
                OLD_SERVER, "Хозяин", OLD_PIN, PEER_ID, TOKEN, ROOM_CODE
            )
            if moment == "подключается":
                client.open(OLD_SERVER, "Хозяин", OLD_PIN)
                socket.accept()
                client._on_connected()
            else:
                socket.accept()
                client._on_connected()
                client.open(OLD_SERVER, "Хозяин", OLD_PIN)

            assert socket.opened == [OLD_SERVER]
            hello = socket.sent(OLD_SERVER, protocol.HELLO)
            assert len(hello) == 1
            assert hello[0]["resume_token"] == TOKEN
            assert hello[0]["handoff"] is True

            client._on_message(protocol.encode(_welcome()))
            client._on_message(protocol.encode(_room()))

            assert events["failed"] == []
            assert events["restored"] == [True]
            assert socket.closed == 0
            assert client.in_room and client.is_host
            assert client.room_code == ROOM_CODE
            assert client._resume_token == "rotated-one-time-token"
            assert events["sources"][0]["playback"]["position"] == 47.25
            assert all(frame["t"] != protocol.JOIN_ROOM for _address, frame in socket.frames)
        finally:
            client.close()

    def test_close_still_cancels_the_restore(self, qapp, monkeypatch):
        """Явное отключение отменяет восстановление, как и раньше.

        Подключившись после него заново, человек приходит новым участником:
        билета в HELLO нет, а новый peer_id не называется отказом передачи.
        """
        socket = _RoomSocket()
        client, events, socket = self._client(socket, monkeypatch)
        try:
            assert client.restore_handoff(
                OLD_SERVER, "Хозяин", OLD_PIN, PEER_ID, TOKEN, ROOM_CODE
            )
            client.close()

            assert not client._want_connection
            assert not client.room_reserved

            client.open(OLD_SERVER, "Хозяин", OLD_PIN)
            socket.accept()
            client._on_connected()
            hello = socket.sent(OLD_SERVER, protocol.HELLO)
            assert len(hello) == 1
            assert "resume_token" not in hello[0]
            assert "handoff" not in hello[0]

            client._on_message(self._welcome_of_new_server())

            assert events["failed"] == []
            assert events["restored"] == []
            assert client.connected and client._want_connection
            assert client.peer_id == NEW_PEER
            assert client.room_code == ""
        finally:
            client.close()

    def test_prepared_handoff_of_old_server_does_not_skip_leave_on_new_one(
        self, qapp, monkeypatch
    ):
        """Подтверждённая передача относится к комнате прежнего сервера.

        Если после неё человек ушёл на другой сервер и вошёл там в комнату,
        закрытие «для передачи» не вправе оставить нового участника
        призраком: билета для него нет, и LEAVE_ROOM обязан уйти.
        """
        socket = _RoomSocket()
        client, _events, socket = self._client(socket, monkeypatch)

        def answer(frame: dict) -> None:
            if frame["t"] == protocol.HANDOFF_PREPARE:
                client._on_message(protocol.encode(protocol.message(protocol.HANDOFF_READY)))

        socket.answer = answer
        try:
            client.open(OLD_SERVER, "Хозяин", OLD_PIN)
            socket.accept()
            client._on_connected()
            client._on_message(protocol.encode(_welcome()))
            client.join_room(ROOM_CODE)
            client._on_message(protocol.encode(_room()))
            assert client.prepare_handoff() is not None

            client.open(NEW_SERVER, "Хозяин", "")
            socket.accept()
            client._on_connected()
            client._on_message(self._welcome_of_new_server())
            client.join_room("KLM-679")
            client._on_message(protocol.encode(protocol.message(
                protocol.ROOM, code="KLM-679", host=NEW_PEER, private=False,
                members=[{"id": NEW_PEER, "host": True, "canControl": True}],
                queue=[], queue_revision=1,
            )))
            assert client.in_room and client.room_code == "KLM-679"

            client.close_for_handoff()

            assert len(socket.sent(NEW_SERVER, protocol.LEAVE_ROOM)) == 1, (
                "участник нового сервера оставлен призраком"
            )
        finally:
            client.close()
