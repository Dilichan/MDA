"""Настоящий QWebSocket: reconnect RoomClient без сброса состояния комнаты."""

from __future__ import annotations

from typing import Any

from PySide6.QtCore import QObject, QTimer
from PySide6.QtNetwork import QHostAddress
from PySide6.QtWebSockets import QWebSocket, QWebSocketServer

from mediadl.watch import protocol
from mediadl.watch.room_client import RoomClient

ROOM_CODE = "ACD-34F"

# Настоящий сервер отвечает на вход в комнату не мгновенно. Снимок с
# задержкой — ровно тот случай, на котором проверка гадала: новый пропуск
# после обрыва уже пришёл, а «в комнате» ещё нет. Под нагрузкой полного
# прогона так и выходило.
ROOM_REPLY_DELAY_MS = 150


class ResumeServer(QObject):
    """Минимальный сервер протокола на реальном локальном WebSocket."""

    def __init__(self) -> None:
        super().__init__()
        self.server = QWebSocketServer(
            "room-client-test",
            QWebSocketServer.SslMode.NonSecureMode,
        )
        assert self.server.listen(QHostAddress.SpecialAddress.LocalHost, 0)
        self.server.newConnection.connect(self._accept)
        self.sockets: list[QWebSocket] = []
        self.messages: list[tuple[int, dict[str, Any]]] = []

    @property
    def url(self) -> str:
        return f"ws://127.0.0.1:{self.server.serverPort()}"

    def close(self) -> None:
        for socket in self.sockets:
            socket.close()
        self.server.close()

    def messages_for(self, index: int, kind: str) -> list[dict[str, Any]]:
        return [data for owner, data in self.messages if owner == index and data["t"] == kind]

    def _accept(self) -> None:
        socket = self.server.nextPendingConnection()
        index = len(self.sockets)
        self.sockets.append(socket)
        socket.textMessageReceived.connect(
            lambda raw, owner=index, current=socket: self._receive(owner, current, raw)
        )

    def _receive(self, index: int, socket: QWebSocket, raw: str) -> None:
        data = protocol.decode(raw)
        self.messages.append((index, data))
        if data["t"] == protocol.HELLO:
            suffix = index + 1
            socket.sendTextMessage(protocol.encode(protocol.message(
                protocol.WELCOME,
                peer_id="peer-stable",
                name="Аня",
                upload_token=f"upload-{suffix}",
                resume_token=f"resume-{suffix}",
            )))
            if data.get("resume_token"):
                QTimer.singleShot(ROOM_REPLY_DELAY_MS, socket, lambda: self._send_room(socket))
        elif data["t"] == protocol.JOIN_ROOM:
            # Хозяин отложенного ответа — сам сокет: закрытый до ответа
            # сокет ответа не получит, и вызов не придёт в удалённый объект.
            QTimer.singleShot(ROOM_REPLY_DELAY_MS, socket, lambda: self._send_room(socket))

    def _send_room(self, socket: QWebSocket) -> None:
        socket.sendTextMessage(protocol.encode(protocol.message(
            protocol.ROOM,
            code=ROOM_CODE,
            host="peer-stable",
            private=False,
            members=[{"id": "peer-stable", "name": "Аня", "host": True}],
            queue=[{
                "id": "0123456789ab",
                "kind": protocol.ITEM_PERSONAL,
                "owner": "peer-stable",
                "owner_name": "Аня",
                "title": "Фильм",
                "state": protocol.ITEM_WAITING,
                "progress": 0.25,
                "size": 0,
            }],
            source={},
            playback={},
        )))


def test_real_websocket_reconnect_rotates_tokens_and_never_clears_room(qtbot):
    server = ResumeServer()
    client = RoomClient()
    client._reconnect_timer.setInterval(10)
    observed_rooms: list[str] = []
    observed_membership: list[bool] = []
    client.roomChanged.connect(lambda: observed_rooms.append(client.room_code))
    client.roomChanged.connect(lambda: observed_membership.append(client.in_room))

    try:
        client.open(server.url, "Аня")
        client.join_room(ROOM_CODE)
        qtbot.waitUntil(lambda: client.room_code == ROOM_CODE, timeout=3000)

        first_hello = server.messages_for(0, protocol.HELLO)[0]
        assert "resume_token" not in first_hello
        assert client.peer_id == "peer-stable"
        assert client.upload_token == "upload-1"
        assert client._resume_token == "resume-1"
        assert client.is_host
        assert client.queue[0]["mine"] is True

        server.sockets[0].close()
        qtbot.waitUntil(
            lambda: bool(server.messages_for(1, protocol.HELLO)),
            timeout=5000,
        )
        qtbot.waitUntil(lambda: client.upload_token == "upload-2", timeout=3000)
        # Пропуск приходит раньше снимка комнаты, а «в комнате» возвращает
        # только снимок. Ждём его, а не гадаем, успел ли он.
        qtbot.waitUntil(
            lambda: False in observed_membership and observed_membership[-1] is True,
            timeout=3000,
        )

        second_hello = server.messages_for(1, protocol.HELLO)[0]
        assert second_hello["resume_token"] == "resume-1"
        assert server.messages_for(1, protocol.JOIN_ROOM) == []
        assert client.peer_id == "peer-stable"
        assert client._resume_token == "resume-2"
        assert client.room_code == ROOM_CODE
        assert client.members[0]["id"] == "peer-stable"
        assert client.queue[0]["id"] == "0123456789ab"
        # ROOM приходит повторно как снимок. Сколько именно снимков успеет
        # прийти — дело случая и нагрузки на машине, а вот гарантия жёсткая:
        # код комнаты не обнулялся ни разу, а членство пропадало ровно на
        # время обрыва и вернулось. Сравнение со списком фиксированной длины
        # разваливалось на полном прогоне, когда снимков приходило больше.
        assert observed_rooms and all(code == ROOM_CODE for code in observed_rooms)
        assert observed_membership[0] is True
        assert observed_membership[-1] is True
        assert False in observed_membership, "обрыв не был замечен"
    finally:
        client.close()
        server.close()


def test_real_websocket_leave_cancels_resume_token_on_next_connection(qtbot):
    server = ResumeServer()
    client = RoomClient()
    client._reconnect_timer.setInterval(10)

    try:
        client.open(server.url, "Аня")
        client.join_room(ROOM_CODE)
        qtbot.waitUntil(lambda: client.room_code == ROOM_CODE, timeout=3000)

        client.leave_room()
        qtbot.waitUntil(
            lambda: bool(server.messages_for(0, protocol.LEAVE_ROOM)),
            timeout=3000,
        )
        server.sockets[0].close()
        qtbot.waitUntil(lambda: bool(server.messages_for(1, protocol.HELLO)), timeout=5000)

        hello = server.messages_for(1, protocol.HELLO)[0]
        assert "resume_token" not in hello
        assert server.messages_for(1, protocol.JOIN_ROOM) == []
        assert client.room_code == ""
    finally:
        client.close()
        server.close()


def test_real_websocket_close_sends_leave_and_never_reconnects(qtbot):
    server = ResumeServer()
    client = RoomClient()
    client._reconnect_timer.setInterval(10)

    try:
        client.open(server.url, "Аня")
        client.join_room(ROOM_CODE)
        qtbot.waitUntil(lambda: client.room_code == ROOM_CODE, timeout=3000)

        client.close()
        qtbot.waitUntil(
            lambda: bool(server.messages_for(0, protocol.LEAVE_ROOM)),
            timeout=3000,
        )
        qtbot.wait(100)

        assert len(server.sockets) == 1
        assert client.room_code == ""
        assert client.peer_id == ""
        assert client._resume_token == ""
    finally:
        client.close()
        server.close()
