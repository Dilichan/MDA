"""Новый отпечаток сервера при том же адресе — новое доверие.

Сохранённый сервер получил другой pin: его переустановили или прислали
свежую ссылку. Живой сокет к тому же адресу проверен по прежнему
отпечатку, и пользоваться им дальше значит верить тому, от чего человек
уже отказался. Пропуск (resume/upload), идентификатор и комната выданы
тем, прежним узлом — новому они не принадлежат.

Первая половина проверок идёт на заглушке сокета, вторая — на настоящем
QWebSocket по TLS с локальным сервером комнаты. Заглушка повторяет то,
что делает живой сокет Qt 6.9 (снято пробой на Windows и в контейнере
Linux):

- `abort()` сразу переводит сокет в Unconnected и синхронно испускает
  `disconnected` — и в Connecting, и в Connected;
- на чужой сертификат `sslErrors` приходит в Connecting. Слот, вызвавший
  `abort()`, получает `errorOccurred(SslHandshakeFailedError)` уже после
  себя; слот, который ошибки не простил и не оборвал, — тот же отказ, а
  затем `disconnected`;
- сертификат от признанного центра не вызывает `sslErrors` вовсе: сразу
  `connected`;
- `sendTextMessage` вне Connected ничего не отправляет.
"""

from __future__ import annotations

import datetime as dt
import time
from dataclasses import dataclass, field
from typing import Any

import pytest
from PySide6.QtCore import QByteArray, QObject, QUrl, Signal
from PySide6.QtNetwork import (
    QAbstractSocket,
    QHostAddress,
    QSsl,
    QSslCertificate,
    QSslConfiguration,
    QSslError,
    QSslKey,
    QSslSocket,
)
from PySide6.QtWebSockets import QWebSocket, QWebSocketServer

from mediadl.watch import protocol, room_client, servers
from mediadl.watch.room_client import FAILED_WRONG_SERVER, RoomClient
from tests.unit.room_client_state import CurrentSocket

URL = "wss://203.0.113.7:8443/watch/ws"
ROOM_CODE = "ACD-34F"

State = QAbstractSocket.SocketState
HANDSHAKE_FAILED = QAbstractSocket.SocketError.SslHandshakeFailedError


# ---------------------------------------------------------------- сертификаты


@dataclass(frozen=True)
class Certificate:
    """Самоподписанный сертификат — такой же, как выписывает установщик."""

    der: bytes
    pem: bytes
    key_pem: bytes

    @property
    def pin(self) -> str:
        return servers.certificate_fingerprint(self.der)

    def qt(self) -> QSslCertificate:
        return QSslCertificate(QByteArray(self.der), QSsl.EncodingFormat.Der)

    def server_configuration(self) -> QSslConfiguration:
        configuration = QSslConfiguration.defaultConfiguration()
        configuration.setLocalCertificate(
            QSslCertificate(QByteArray(self.pem), QSsl.EncodingFormat.Pem)
        )
        configuration.setPrivateKey(
            QSslKey(QByteArray(self.key_pem), QSsl.KeyAlgorithm.Rsa, QSsl.EncodingFormat.Pem)
        )
        # Сертификат клиента серверу комнат не нужен.
        configuration.setPeerVerifyMode(QSslSocket.PeerVerifyMode.VerifyNone)
        return configuration


def self_signed() -> Certificate:
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import rsa
    from cryptography.x509.oid import NameOID

    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "127.0.0.1")])
    now = dt.datetime.now(dt.UTC)
    built = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - dt.timedelta(days=1))
        .not_valid_after(now + dt.timedelta(days=2))
        .sign(key, hashes.SHA256())
    )
    return Certificate(
        der=built.public_bytes(serialization.Encoding.DER),
        pem=built.public_bytes(serialization.Encoding.PEM),
        key_pem=key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        ),
    )


@dataclass(frozen=True)
class Pair:
    old: Certificate
    new: Certificate


@pytest.fixture(scope="module")
def pair() -> Pair:
    """Прежний сертификат сервера и тот, на который человек сменил pin."""
    return Pair(old=self_signed(), new=self_signed())


# ---------------------------------------------------------------- заглушка сокета


@dataclass
class Link:
    """Одна попытка соединения: что клиент записал в неё и чем она кончилась."""

    url: str
    written: list[dict[str, Any]] = field(default_factory=list)
    presented: bytes = b""
    forgiven: bool = False
    ended: str = ""

    def kinds(self) -> list[str]:
        return [frame["t"] for frame in self.written]


class _PeerConfiguration:
    """Та часть QSslConfiguration, которую читает qt_pinning.peer_trusted."""

    def __init__(self, certificate: QSslCertificate) -> None:
        self._certificate = certificate

    def peerCertificate(self) -> QSslCertificate:
        return self._certificate


class TlsWebSocket(QObject):
    """QWebSocket по TLS: одна попытка — одна `Link`, порядок сигналов как у Qt."""

    connected = Signal()
    disconnected = Signal()
    textMessageReceived = Signal(str)
    errorOccurred = Signal(QAbstractSocket.SocketError)
    sslErrors = Signal(list)

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self._state = State.UnconnectedState
        self._peer = QSslCertificate()
        self.links: list[Link] = []
        self.aborts = 0

    # --- то, что вызывает RoomClient

    def setMaxAllowedIncomingMessageSize(self, _size: int) -> None:
        pass

    def setMaxAllowedIncomingFrameSize(self, _size: int) -> None:
        pass

    def state(self) -> QAbstractSocket.SocketState:
        return self._state

    def bytesToWrite(self) -> int:
        return 0

    def errorString(self) -> str:
        return "SSL handshake failed"

    def sslConfiguration(self) -> _PeerConfiguration:
        return _PeerConfiguration(self._peer)

    def ignoreSslErrors(self, _errors: list) -> None:
        self.links[-1].forgiven = True

    def open(self, url: QUrl) -> None:
        self.links.append(Link(url.toString()))
        self._peer = QSslCertificate()
        self._state = State.ConnectingState

    def sendTextMessage(self, text: str) -> int:
        if self._state != State.ConnectedState:
            return 0
        self.links[-1].written.append(protocol.decode(text))
        return len(text.encode("utf-8"))

    def flush(self) -> bool:
        # Записанное заглушка учитывает сразу; доставку по сети и потерю
        # буфера при abort() проверяет настоящий сокет ниже.
        return self._state == State.ConnectedState

    def abort(self) -> None:
        if self._state == State.UnconnectedState:
            return
        self.aborts += 1
        self.links[-1].ended = "abort"
        self._state = State.UnconnectedState
        self.disconnected.emit()

    def close(self) -> None:
        if self._state == State.UnconnectedState:
            return
        self.links[-1].ended = "close"
        self._state = State.UnconnectedState
        self.disconnected.emit()

    # --- то, что делает сеть и сервер

    def handshake(self, certificate: Certificate, *, ca_valid: bool = False) -> None:
        """TLS: сервер предъявил сертификат; апгрейд WebSocket ещё впереди."""
        assert self._state == State.ConnectingState
        link = self.links[-1]
        link.presented = certificate.der
        self._peer = certificate.qt()
        if ca_valid:
            return
        self.sslErrors.emit([QSslError(QSslError.SslError.SelfSignedCertificate, self._peer)])
        if self._state == State.UnconnectedState:
            # Слот сам оборвал рукопожатие — отказ Qt сообщает после него.
            self.errorOccurred.emit(HANDSHAKE_FAILED)
            return
        if not link.forgiven:
            self.errorOccurred.emit(HANDSHAKE_FAILED)
            link.ended = "handshake"
            self._state = State.UnconnectedState
            self.disconnected.emit()

    def upgrade(self) -> None:
        """Сервер принял апгрейд: WebSocket открыт."""
        if self._state != State.ConnectingState:
            return
        self._state = State.ConnectedState
        self.connected.emit()

    def accept(self, certificate: Certificate, *, ca_valid: bool = False) -> None:
        self.handshake(certificate, ca_valid=ca_valid)
        self.upgrade()

    def server_sends(self, frame: dict[str, Any]) -> None:
        assert self._state == State.ConnectedState
        self.textMessageReceived.emit(protocol.encode(frame))

    def server_drops(self) -> None:
        """Связь оборвалась со стороны сети."""
        self.links[-1].ended = "dropped"
        self._state = State.UnconnectedState
        self.disconnected.emit()


def welcome(number: int) -> dict[str, Any]:
    return protocol.message(
        protocol.WELCOME,
        peer_id=f"peer-{number}",
        upload_token=f"upload-{number}",
        resume_token=f"resume-{number}",
    )


def room_snapshot(number: int) -> dict[str, Any]:
    return protocol.message(
        protocol.ROOM,
        code=ROOM_CODE,
        host=f"peer-{number}",
        private=False,
        members=[{"id": f"peer-{number}", "name": "Аня", "host": True}],
        queue=[],
        queue_revision=1,
        source={},
        playback={},
    )


@pytest.fixture
def stub(qapp, monkeypatch):
    """Клиент комнаты, у которого вместо сокета — заглушка по договору Qt."""
    sockets = []
    def factory(**kwargs):
        socket = TlsWebSocket(**kwargs)
        sockets.append(socket)
        return socket
    monkeypatch.setattr(room_client, "QWebSocket", factory)
    client = RoomClient()
    client._jitter = lambda low, _high: low
    failures: list[str] = []
    client.failed.connect(lambda title, _text, _detail: failures.append(title))
    socket = CurrentSocket(client, sockets)
    yield client, socket, failures
    client._want_connection = False
    for timer in (client._reconnect_timer, client._ping_timer, client._report_timer):
        timer.stop()


def enter_room(client: RoomClient, socket: TlsWebSocket, certificate: Certificate, pin: str):
    """Живое соединение, проверенное по `pin`, пропуск и подтверждённая комната."""
    client.open(URL, "Аня", pin)
    # Без pin сертификат проверяет система: значит, он от признанного центра.
    socket.accept(certificate, ca_valid=not pin)
    socket.server_sends(welcome(1))
    client.join_room(ROOM_CODE)
    socket.server_sends(room_snapshot(1))
    assert client.in_room and client.connected
    assert client._resume_token == "resume-1"


def assert_identity_forgotten(client: RoomClient) -> None:
    assert client.peer_id == ""
    assert client.upload_token == ""
    assert client._resume_token == ""
    assert client._membership.resume_requested is False
    assert client.room_code == ""
    assert not client.in_room
    assert not client.room_reserved
    assert client.members == []
    assert client.queue == []


def spaced(pin: str) -> str:
    """Тот же отпечаток так, как его вставляют руками: крупно и с пробелами."""
    upper = pin.upper()
    return f"  {upper[:20]} {upper[20:40]} {upper[40:]} "


# ---------------------------------------------------------------- заглушка: новый pin


class TestNewPinDropsTheOldTransport:
    @pytest.mark.parametrize(
        ("before", "after"),
        [("old", "new"), ("old", ""), ("", "old")],
        ids=["pin A→B", "pin A→без pin", "без pin→pin A"],
    )
    def test_a_live_connection_is_abandoned_with_its_pass_and_room(self, stub, pair, before, after):
        """Смена доверия в любую сторону — тот же узел больше не «тот же сервер»."""
        client, socket, _failures = stub
        pin_before = getattr(pair, before).pin if before else ""
        pin_after = getattr(pair, after).pin if after else ""
        enter_room(client, socket, pair.old, pin_before)
        rooms_seen: list[str] = []
        client.roomChanged.connect(lambda: rooms_seen.append(client.room_code))

        client.open(URL, "Аня", pin_after)

        assert len(socket.links) == 2, "новое соединение не открыто: живёт прежний транспорт"
        old, fresh = socket.links
        assert old.ended == "abort", "прежний транспорт продолжает жить"
        assert fresh.url == URL
        assert socket.state() == State.ConnectingState
        assert client.fingerprint == pin_after
        assert not client.connected
        assert_identity_forgotten(client)
        assert rooms_seen and rooms_seen[-1] == "", "экран не узнал, что комнаты больше нет"
        # LEAVE закрывает участника прежнего узла и пишется только туда.
        # Дошёл ли он по сети — проверяет настоящий сокет ниже.
        assert old.kinds()[-1] == protocol.LEAVE_ROOM
        assert fresh.written == []

    def test_the_fresh_transport_greets_without_the_old_pass(self, stub, pair):
        client, socket, failures = stub
        enter_room(client, socket, pair.old, pair.old.pin)

        client.open(URL, "Аня", pair.new.pin)
        assert len(socket.links) == 2, "новое соединение не открыто: живёт прежний транспорт"
        socket.accept(pair.new)

        fresh = socket.links[-1]
        assert fresh.forgiven, "самоподписанный сертификат с новым pin не принят"
        hello = fresh.written[0]
        assert hello["t"] == protocol.HELLO
        assert "resume_token" not in hello
        assert "handoff" not in hello

        socket.server_sends(welcome(2))

        assert fresh.kinds() == [protocol.HELLO, protocol.PING], (
            "в новое соединение ушло действие прежней комнаты"
        )
        assert client.peer_id == "peer-2"
        assert client.upload_token == "upload-2"
        assert client.room_code == ""
        assert failures == []


# ---------------------------------------------------------------- заглушка: тот же pin


class TestTheSamePinKeepsTheConnection:
    def test_a_live_room_survives_reopening_with_the_same_pin(self, stub, pair):
        """Сторож от лишних переподключений: тот же сервер — тот же сокет."""
        client, socket, _failures = stub
        enter_room(client, socket, pair.old, pair.old.pin)
        rooms_seen: list[str] = []
        client.roomChanged.connect(lambda: rooms_seen.append(client.room_code))

        client.open(URL, "Аня", pair.old.pin)
        client.open(f"  {URL} ", "Аня", spaced(pair.old.pin))

        assert len(socket.links) == 1
        assert socket.aborts == 0
        assert socket.links[0].ended == ""
        assert protocol.LEAVE_ROOM not in socket.links[0].kinds()
        assert client.connected and client.in_room
        assert client.room_code == ROOM_CODE
        assert client.peer_id == "peer-1"
        assert client.upload_token == "upload-1"
        assert client._resume_token == "resume-1"
        assert client.fingerprint == pair.old.pin
        assert rooms_seen == []

    @pytest.mark.parametrize(
        "stage", ["поиск адреса", "подключение", "рукопожатие прощено, ждём апгрейд"]
    )
    def test_a_connection_in_progress_is_not_restarted(self, stub, pair, stage):
        client, socket, _failures = stub
        client.open(URL, "Аня", pair.old.pin)
        if stage == "поиск адреса":
            socket._state = State.HostLookupState
        if stage == "рукопожатие прощено, ждём апгрейд":
            socket.handshake(pair.old)

        client.open(URL, "Аня", spaced(pair.old.pin))

        assert len(socket.links) == 1
        assert socket.aborts == 0
        socket._state = State.ConnectingState
        if stage != "рукопожатие прощено, ждём апгрейд":
            socket.handshake(pair.old)
        socket.upgrade()
        assert socket.links[0].kinds() == [protocol.HELLO]


# ---------------------------------------------------------------- заглушка: во время подключения


class TestPinChangesWhileConnecting:
    def test_between_reconnect_attempts_the_old_pass_stays_home(self, stub, pair):
        """Обрыв в комнате, ждём повтора — и тут человек сменил pin."""
        client, socket, failures = stub
        enter_room(client, socket, pair.old, pair.old.pin)
        socket.server_drops()
        assert client._reconnect_timer.isActive()
        assert client.room_reserved and client._membership.resume_requested

        client.open(URL, "Аня", pair.new.pin)

        assert len(socket.links) == 2
        assert_identity_forgotten(client)
        socket.accept(pair.new)
        hello = socket.links[-1].written[0]
        assert hello["t"] == protocol.HELLO
        assert "resume_token" not in hello, "пропуск прежнего узла ушёл новому"
        socket.server_sends(welcome(2))
        assert socket.links[-1].kinds() == [protocol.HELLO, protocol.PING]
        # Таймер повтора, поставленный обрывом, не открывает второй сокет.
        client._reconnect()
        assert len(socket.links) == 2
        assert failures == []

    def test_a_reconnect_in_flight_is_restarted_under_the_new_pin(self, stub, pair):
        client, socket, failures = stub
        enter_room(client, socket, pair.old, pair.old.pin)
        socket.server_drops()
        client._reconnect()
        assert len(socket.links) == 2
        assert socket.state() == State.ConnectingState

        client.open(URL, "Аня", pair.new.pin)

        assert len(socket.links) == 3, "подключение, начатое при прежнем pin, продолжилось"
        assert socket.links[1].ended == "abort"
        assert socket.links[1].written == []
        assert_identity_forgotten(client)
        socket.accept(pair.new)
        hello = socket.links[-1].written[0]
        assert "resume_token" not in hello
        socket.server_sends(welcome(3))
        assert socket.links[-1].kinds() == [protocol.HELLO, protocol.PING]
        assert failures == []

    def test_a_handshake_forgiven_under_the_old_pin_is_discarded(self, stub, pair):
        """Ошибки сертификата уже прощены по A, апгрейд в пути — pin стал B.

        Такой транспорт не доводят до апгрейда в надежде на вторую сверку в
        `_on_connected`: его бросают и подключаются заново под новым pin.
        """
        client, socket, failures = stub
        client.open(URL, "Аня", pair.old.pin)
        socket.handshake(pair.old)
        assert socket.links[0].forgiven

        client.open(URL, "Аня", pair.new.pin)

        assert socket.links[0].ended == "abort", "транспорт, прощённый по прежнему pin, жив"
        assert socket.links[0].written == []
        assert len(socket.links) == 2
        # Новая попытка снова встречает прежний сертификат и обязана отказать.
        socket.accept(pair.old)
        assert socket.links[1].forgiven is False
        assert socket.links[1].written == []
        assert failures == [FAILED_WRONG_SERVER]


# ---------------------------------------------------------------- заглушка: прежний сертификат


class TestTheOldCertificateIsRefused:
    @pytest.mark.parametrize("ca_valid", [False, True], ids=["самоподписанный", "от центра"])
    def test_the_old_certificate_is_refused_after_the_pin_changes(self, stub, pair, ca_valid):
        """Сертификат от центра не вызывает sslErrors — сверка обязана быть и до HELLO."""
        client, socket, failures = stub
        enter_room(client, socket, pair.old, pair.old.pin)

        client.open(URL, "Аня", pair.new.pin)
        assert len(socket.links) == 2, (
            "новое соединение не открыто: прежний транспорт, проверенный по старому pin, жив"
        )
        socket.accept(pair.old, ca_valid=ca_valid)

        refused = socket.links[-1]
        assert refused.presented == pair.old.der
        assert refused.forgiven is False
        assert refused.written == [], "узлу с прежним сертификатом ушло сообщение"
        assert refused.ended == "abort"
        # Один понятный отказ: последующий errorOccurred не добавляет «нет связи».
        assert failures == [FAILED_WRONG_SERVER]
        assert client._want_connection is False
        assert not client._reconnect_timer.isActive()
        assert_identity_forgotten(client)
        client._reconnect()
        assert len(socket.links) == 2


# ---------------------------------------------------------------- настоящий TLS


class PinnedRoomServer(QObject):
    """Сервер комнаты на настоящем локальном WebSocket по TLS.

    Сертификат можно сменить: новые рукопожатия получают новый, уже
    открытые соединения остаются с прежним — как после переустановки,
    пока старый сокет не оборвался.
    """

    def __init__(self, certificate: Certificate) -> None:
        super().__init__()
        self.server = QWebSocketServer("pin-change-test", QWebSocketServer.SslMode.SecureMode)
        self.present(certificate)
        assert self.server.listen(QHostAddress.SpecialAddress.LocalHost, 0)
        self.server.newConnection.connect(self._accept)
        self.sockets: list[QWebSocket] = []
        self.messages: list[tuple[int, dict[str, Any]]] = []
        self.closed: set[int] = set()

    @property
    def url(self) -> str:
        return f"wss://127.0.0.1:{self.server.serverPort()}/watch/ws"

    def present(self, certificate: Certificate) -> None:
        self.server.setSslConfiguration(certificate.server_configuration())

    def close(self) -> None:
        for socket in self.sockets:
            socket.abort()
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
        socket.disconnected.connect(lambda owner=index: self.closed.add(owner))

    def _receive(self, index: int, socket: QWebSocket, raw: str) -> None:
        data = protocol.decode(raw)
        self.messages.append((index, data))
        number = index + 1
        if data["t"] == protocol.HELLO:
            socket.sendTextMessage(protocol.encode(welcome(number)))
        elif data["t"] == protocol.JOIN_ROOM:
            socket.sendTextMessage(protocol.encode(room_snapshot(number)))
        elif data["t"] == protocol.PING:
            now = time.monotonic_ns() // 1_000_000
            socket.sendTextMessage(protocol.encode(protocol.message(
                protocol.PONG, seq=data["seq"], t1=data["t1"], t2=now, t3=now,
            )))


@pytest.fixture
def tls_room(qtbot, pair):
    server = PinnedRoomServer(pair.old)
    client = RoomClient()
    failures: list[str] = []
    client.failed.connect(lambda title, _text, _detail: failures.append(title))
    try:
        client.open(server.url, "Аня", pair.old.pin)
        client.join_room(ROOM_CODE)
        qtbot.waitUntil(lambda: client.in_room, timeout=5000)
        assert client.peer_id == "peer-1"
        assert client._resume_token == "resume-1"
        yield server, client, failures
    finally:
        client.close()
        server.close()


def wait_for_quiet_welcome(qtbot, server: PinnedRoomServer, index: int) -> None:
    """Дождаться второго PING по соединению `index`.

    WELCOME сразу шлёт PING, а следом — отложенный вход в комнату, если он
    остался. Второй PING уходит лишь после ответа на первый, а порядок
    сообщений в одном WebSocket сохраняется: всё, что клиент отправил в
    ответ на WELCOME, сервер к этому моменту уже получил.
    """
    qtbot.waitUntil(lambda: len(server.messages_for(index, protocol.PING)) >= 2, timeout=5000)


class TestOnARealTlsSocket:
    def test_a_new_pin_moves_to_a_freshly_verified_transport(self, qtbot, tls_room, pair):
        server, client, failures = tls_room
        server.present(pair.new)

        client.open(server.url, "Аня", pair.new.pin)

        qtbot.waitUntil(lambda: bool(server.messages_for(1, protocol.HELLO)), timeout=5000)
        qtbot.waitUntil(lambda: 0 in server.closed, timeout=5000)
        wait_for_quiet_welcome(qtbot, server, 1)
        hello = server.messages_for(1, protocol.HELLO)[0]
        assert "resume_token" not in hello, "пропуск прежнего узла ушёл по новому соединению"
        assert "handoff" not in hello
        assert server.messages_for(1, protocol.JOIN_ROOM) == []
        assert server.messages_for(1, protocol.LEAVE_ROOM) == []
        assert client.peer_id == "peer-2"
        assert client.room_code == ""
        assert client.fingerprint == pair.new.pin
        assert failures == []

    def test_the_same_pin_keeps_the_verified_transport(self, qtbot, tls_room, pair):
        server, client, failures = tls_room

        client.open(server.url, "Аня", pair.old.pin)
        client.open(server.url, "Аня", spaced(pair.old.pin))
        assert client.connected and client.in_room
        client.set_room_private(True)

        # Сообщение после повторного open пришло по тому же соединению.
        qtbot.waitUntil(
            lambda: bool(server.messages_for(0, protocol.SET_ROOM_PRIVATE)), timeout=5000
        )
        assert len(server.sockets) == 1
        assert 0 not in server.closed
        assert server.messages_for(0, protocol.LEAVE_ROOM) == []
        assert client.room_code == ROOM_CODE
        assert client._resume_token == "resume-1"
        assert failures == []

    def test_a_pin_change_after_a_drop_never_resumes_with_the_old_pass(
        self, qtbot, tls_room, pair
    ):
        server, client, failures = tls_room
        server.present(pair.new)
        server.sockets[0].close()
        qtbot.waitUntil(lambda: not client.transport_connected, timeout=5000)
        assert client.room_reserved, "обрыв сам по себе комнату не отпускает"

        client.open(server.url, "Аня", pair.new.pin)

        qtbot.waitUntil(lambda: bool(server.messages_for(1, protocol.HELLO)), timeout=5000)
        wait_for_quiet_welcome(qtbot, server, 1)
        hello = server.messages_for(1, protocol.HELLO)[0]
        assert "resume_token" not in hello, "пропуск прежнего узла ушёл по новому соединению"
        assert server.messages_for(1, protocol.JOIN_ROOM) == []
        assert client.peer_id == "peer-2"
        assert client.room_code == ""
        assert len(server.sockets) == 2
        assert failures == []

    def test_a_server_still_holding_the_old_certificate_is_refused(
        self, qtbot, tls_room, pair
    ):
        server, client, failures = tls_room

        client.open(server.url, "Аня", pair.new.pin)

        qtbot.waitUntil(lambda: FAILED_WRONG_SERVER in failures, timeout=5000)
        qtbot.waitUntil(lambda: 0 in server.closed, timeout=5000)
        # Отказ случился на рукопожатии: апгрейда, а значит и HELLO, не было.
        assert len(server.sockets) == 1
        assert failures == [FAILED_WRONG_SERVER]
        assert client._want_connection is False
        assert client.room_code == ""
        assert client.peer_id == ""
        assert client._resume_token == ""

    def test_leave_reaches_the_old_server_before_its_transport_is_dropped(
        self, qtbot, tls_room, pair
    ):
        """Без LEAVE прежний участник висит в комнате призраком весь grace-период.

        Записанное в сокет лежит в буфере до цикла событий; `abort()` этот
        буфер выбрасывает. Отправить LEAVE и сразу оборвать — то же самое,
        что не отправлять.
        """
        server, client, _failures = tls_room
        server.present(pair.new)

        client.open(server.url, "Аня", pair.new.pin)

        qtbot.waitUntil(lambda: 0 in server.closed, timeout=5000)
        assert server.messages_for(0, protocol.LEAVE_ROOM), (
            "LEAVE записан в прежний сокет, но сервер его не получил"
        )
