"""Состояние клиента комнаты при обрывах и недоверенном сервере."""

from __future__ import annotations

import re
from pathlib import Path

import pytest
from PySide6.QtCore import QCoreApplication, QObject
from PySide6.QtNetwork import QAbstractSocket

from mediadl.watch import protocol
from mediadl.watch.room_client import RoomClient, _MembershipPhase, _RoomRequest
from tests.unit.room_client_state import awaiting_room, joined_room, transport_ready


def make_client() -> RoomClient:
    QCoreApplication.instance() or QCoreApplication([])
    return RoomClient()


def test_transport_rejects_an_oversized_frame_before_python_buffers_it():
    client = make_client()

    assert client._socket.maxAllowedIncomingMessageSize() == protocol.MAX_MESSAGE_BYTES
    assert client._socket.maxAllowedIncomingFrameSize() == protocol.MAX_MESSAGE_BYTES


def test_reconnect_room_restores_source_owner_before_queue_and_source_changes_reset_it():
    client = make_client()
    client._peer_id = "a1b2c3d4"
    client._want_connection = True
    client._resume_token = "resume-token"
    owner_at_queue: list[str] = []
    client.queueChanged.connect(
        lambda _items: owner_at_queue.append(getattr(client, "source_owner_id", ""))
    )
    snapshot = protocol.message(
        protocol.ROOM, code="ACD-34F", host="a1b2c3d4", private=False,
        members=[], queue=[], queue_revision=1,
        source={
            "kind": protocol.ITEM_PERSONAL, "url": "https://media.example.invalid/one",
            "title": "Серия", "revision": 1, "owner": "a1b2c3d4",
        },
    )
    awaiting_room(client)
    transport_ready(client)
    try:
        client._handle_room(snapshot)
        assert client.source_owner_id == client.peer_id
        assert owner_at_queue[-1] == client.peer_id

        client._on_disconnected()
        client._handle_room(snapshot)
        assert client.source_owner_id == client.peer_id
        assert owner_at_queue[-1] == client.peer_id

        client._on_message(protocol.encode(protocol.message(
            protocol.SOURCE, kind=protocol.ITEM_PERSONAL,
            url="https://media.example.invalid/two", title="Другая",
            revision=2, owner="e5f6a7b8",
        )))
        assert client.source_owner_id == "e5f6a7b8"

        client._on_message(protocol.encode(protocol.message(
            protocol.SOURCE, kind="", url="", title="", revision=3, owner="",
        )))
        assert client.source_owner_id == ""

        # A delayed ROOM snapshot cannot restore the owner of an older clip.
        queue_events_before_stale = len(owner_at_queue)
        client._handle_room(snapshot)
        assert client.source_owner_id == ""
        assert len(owner_at_queue) == queue_events_before_stale
        client.leave_room()
        assert client.source_owner_id == ""

        # A fresh explicit enter owns the new snapshot after leave.
        awaiting_room(client)
        client._handle_room(snapshot)
        assert client.source_owner_id == client.peer_id
    finally:
        client._reconnect_timer.stop()
        client._report_timer.stop()


def capture_sends(client: RoomClient) -> list[dict]:
    sent: list[dict] = []
    client._send = lambda frame: sent.append(frame) or True
    return sent


def test_sleep_invalidates_socket_immediately_and_resumes_only_old_server(monkeypatch):
    """Сон не должен оставлять призрачную связь или переносить resume token."""
    client = make_client()

    class SleepingSocket(QObject):
        def __init__(self):
            super().__init__()
            self.current = QAbstractSocket.SocketState.ConnectedState
            self.opened: list[str] = []
            self.aborted = 0

        def state(self):
            return self.current

        def abort(self):
            self.aborted += 1
            self.current = QAbstractSocket.SocketState.UnconnectedState

        def open(self, url):
            self.opened.append(url.toString())
            self.current = QAbstractSocket.SocketState.ConnectingState

    socket = SleepingSocket()
    client._socket = socket
    client._server_url = "wss://old.example/ws"
    client._want_connection = True
    client._greeted = True
    client._membership.phase = _MembershipPhase.JOINED
    client._room_code = "ABC-123"
    client._resume_token = "resume-old"
    client._upload_token = "upload-old"
    changes: list[bool] = []
    client.connectionChanged.connect(lambda: changes.append(client.connected))

    client.system_suspend()

    assert socket.aborted == 1
    assert changes == [False]
    assert not client.connected
    assert client.room_code == "ABC-123"
    assert client._resume_token == "resume-old"
    assert client.upload_token == ""
    assert socket.opened == []

    resumed_socket = SleepingSocket()
    monkeypatch.setattr(client, "_new_socket", lambda: resumed_socket)
    client.system_resume()
    QCoreApplication.processEvents()
    assert socket.opened == []
    assert resumed_socket.opened == ["wss://old.example/ws"]
    sent = capture_sends(client)
    client._want_connection = True
    client._on_connected()
    assert sent[0].get("resume_token") == "resume-old"

    client._reconnect_timer.stop()


def test_sleep_then_server_switch_never_sends_old_resume_token():
    client = make_client()

    class OfflineSocket(QObject):
        def __init__(self):
            super().__init__()
            self.opened: list[str] = []

        def state(self):
            return QAbstractSocket.SocketState.UnconnectedState

        def abort(self):
            pass

        def open(self, url):
            self.opened.append(url.toString())

    socket = OfflineSocket()
    client._socket = socket
    client._server_url = "wss://old.example/ws"
    client._want_connection = True
    client._room_code = "ABC-123"
    client._resume_token = "old-secret"
    client.system_suspend()

    client.open("wss://new.example/ws", "Guest")
    client.system_resume()
    QCoreApplication.processEvents()
    sent = capture_sends(client)
    client._want_connection = True
    client._on_connected()

    assert "wss://old.example/ws" not in socket.opened
    assert sent[0].get("resume_token") is None
    assert client.room_code == ""
    client._reconnect_timer.stop()


def test_missing_room_after_reconnect_clears_stale_room():
    client = make_client()
    client._room_code = "ABC-123"
    client._membership.phase = _MembershipPhase.ENTERING
    client._membership.request = _RoomRequest(protocol.JOIN_ROOM, "ABC-123")

    client._handle_error(protocol.error_message(protocol.ERR_NO_ROOM))

    assert client.room_code == ""
    assert client.members == []
    assert not client.room_reserved


def test_confirmed_room_stays_reserved_until_explicit_leave_during_reconnect():
    client = make_client()
    client._room_code = "ACD-34F"
    client._membership.phase = _MembershipPhase.JOINED
    client._want_connection = True
    client._resume_token = "resume-token"
    try:
        client._on_disconnected()

        assert not client.in_room
        assert client.room_reserved
        assert client._membership.request.action == protocol.JOIN_ROOM
        assert client._membership.request.code == "ACD-34F"
        assert client.create_room(private=True) is False
        assert client._membership.request.action == protocol.JOIN_ROOM
        assert client._membership.request.code == "ACD-34F"

        client.leave_room()
        assert not client.room_reserved
        client._want_connection = False
        assert client.create_room(private=True) is True
        assert client.room_reserved
    finally:
        client._reconnect_timer.stop()


@pytest.mark.parametrize("action", (protocol.CREATE_ROOM, protocol.JOIN_ROOM))
def test_pending_create_and_join_remain_reserved_across_disconnect(action):
    client = make_client()
    try:
        if action == protocol.CREATE_ROOM:
            assert client.create_room(private=True) is True
            original_request = client._membership.request.request_id
            assert original_request
        else:
            client.join_room("ACD-34F")
            original_request = ""

        assert client.room_reserved and not client.in_room
        client._want_connection = True
        client._on_disconnected()
        assert client.room_reserved and not client.in_room
        assert client.create_room(private=False) is False
        assert client._membership.request.action == action
        assert client._membership.request.request_id == original_request
        if action == protocol.CREATE_ROOM:
            assert client._membership.request.private is True
        else:
            assert client._membership.request.code == "ACD-34F"

        client.leave_room()
        assert not client.room_reserved
    finally:
        client._reconnect_timer.stop()


@pytest.mark.parametrize("action", (protocol.CREATE_ROOM, protocol.JOIN_ROOM))
@pytest.mark.parametrize("error_code", (protocol.ERR_RATE_LIMIT, protocol.ERR_BAD_MESSAGE))
def test_rejected_unconfirmed_room_request_releases_reservation(action, error_code):
    client = make_client()
    try:
        if action == protocol.CREATE_ROOM:
            assert client.create_room(private=True) is True
            previous_request_id = client._membership.request.request_id
        else:
            client.join_room("ACD-34F")
            previous_request_id = ""
        assert client.room_reserved and not client.in_room

        client._handle_error(protocol.error_message(error_code))

        assert not client.room_reserved
        assert client._membership.request is None
        assert client.create_room(private=False) is True
        assert client.room_reserved
        assert client._membership.request.request_id != previous_request_id
    finally:
        client._reconnect_timer.stop()


def test_failed_switch_keeps_the_current_room():
    client = make_client()
    joined_room(client, "ABC-123")
    sent = capture_sends(client)
    client.join_room("ACD-34F")
    assert client._membership.request is None
    assert not any(frame["t"] == protocol.JOIN_ROOM for frame in sent)

    client._handle_error(protocol.error_message(protocol.ERR_NO_ROOM))
    assert client.room_code == "ABC-123"


def test_leaving_cancels_queued_join():
    client = make_client()
    client._membership.phase = _MembershipPhase.ENTERING
    client._membership.request = _RoomRequest(protocol.JOIN_ROOM, "ACD-34F")

    client.leave_room()

    assert client._membership.request is None


def test_members_from_server_are_bounded_sanitized_and_unique():
    raw = [
        {"id": "one", "name": "Аня\n", "host": True},
        {"id": "one", "name": "Дубликат"},
        {"id": "two", "name": ""},
        "не объект",
    ]
    raw += [
        {"id": f"peer-{index}", "name": "я" * 200}
        for index in range(20)
    ]
    members = RoomClient._clean_members(raw)

    assert len(members) <= protocol.MAX_ROOM_MEMBERS
    assert len({member["id"] for member in members}) == len(members)
    assert members[0]["name"] == "Аня"
    assert members[1]["name"] == "Гость"
    assert all(len(member["name"]) <= protocol.MAX_NAME_LENGTH for member in members)


class TestPeersStateReachesTheMembers:
    """Доли загрузки и права перемотки приходят сводкой ``peers_state``.

    Без переноса сводки в список участников комната навсегда показывала бы
    состояние на момент входа: «Ждём…» не сходило бы с экрана, а выданное
    хозяином право перемотки не доходило бы до гостя.
    """

    def make_client_with_members(self) -> RoomClient:
        client = make_client()
        client._members = [
            {"id": "one", "name": "Аня", "host": True,
             "download": protocol.DOWNLOAD_READY, "downloadShare": 1.0, "canControl": True,
             "awaited": False, "canStartAnyway": False},
            {"id": "two", "name": "Боря", "host": False,
             "download": protocol.DOWNLOAD_RUNNING, "downloadShare": 0.2, "canControl": False,
             "awaited": False, "canStartAnyway": False},
        ]
        return client

    def snapshot(self, **two_fields) -> dict:
        return protocol.message(protocol.PEERS_STATE, peers=[
            {"id": "one", "name": "Аня",
             "download": protocol.DOWNLOAD_READY, "downloadShare": 1.0, "canControl": True},
            {"id": "two", "name": "Боря", **two_fields},
        ])

    def test_download_share_and_seek_right_are_merged_by_id(self):
        client = self.make_client_with_members()
        told: list[list] = []
        client.membersChanged.connect(told.append)

        client._handle_peers_state(self.snapshot(
            download=protocol.DOWNLOAD_RUNNING, downloadShare=0.75, canControl=True,
        ))

        assert told, "интерфейсу не сообщили об изменении"
        theirs = next(m for m in client.members if m["id"] == "two")
        assert theirs["downloadShare"] == 0.75
        assert theirs["canControl"] is True
        # Флага хозяина в сводке нет — он не должен затираться.
        assert next(m for m in client.members if m["id"] == "one")["host"] is True

    def test_unchanged_snapshot_stays_quiet(self):
        """Сводка идёт каждые две секунды; на каждый сигнал QML пересобирает
        строки участников — вместе с галочкой, по которой кликает хозяин."""
        client = self.make_client_with_members()
        told: list[list] = []
        client.membersChanged.connect(told.append)

        client._handle_peers_state(self.snapshot(
            download=protocol.DOWNLOAD_RUNNING, downloadShare=0.2, canControl=False,
            position=12.5, paused=False,
        ))

        assert told == []
        assert next(m for m in client.members if m["id"] == "two")["position"] == 12.5

    def test_unknown_peer_in_snapshot_is_not_added(self):
        """Входы и выходы приходят отдельными событиями, сводка их не заменяет."""
        client = self.make_client_with_members()

        client._handle_peers_state(protocol.message(protocol.PEERS_STATE, peers=[
            {"id": "ghost", "name": "Чужой", "download": protocol.DOWNLOAD_READY},
        ]))

        assert [m["id"] for m in client.members] == ["one", "two"]


def test_new_connection_discards_old_clock_samples():
    client = make_client()
    client.clock.observe(1000, 1000, 1000)
    assert client.clock.samples

    client._want_connection = True
    client._on_connected()

    assert client.clock.samples == []


def test_initial_hello_never_sends_stored_token_without_reconnect_intent():
    client = make_client()
    client._resume_token = "secret-from-an-old-session"
    sent = capture_sends(client)

    client._want_connection = True
    client._on_connected()

    assert sent[0] == protocol.message(
        protocol.HELLO,
        version=protocol.PROTOCOL_VERSION,
        name="Гость",
    )


def test_transient_disconnect_resumes_identity_then_requests_room_snapshot():
    client = make_client()
    client._want_connection = True
    client._peer_id = "peer-old"
    client._resume_token = "resume-old"
    client._upload_token = "upload-old"
    client._room_code = "ABC-123"
    joined_room(client, "ABC-123")
    client._host_id = "peer-old"
    client._members = [{"id": "peer-old", "name": "Аня", "host": True}]
    client._queue = [{"id": "item", "state": protocol.ITEM_WAITING}]
    room_changes: list[bool] = []
    client.roomChanged.connect(lambda: room_changes.append(True))

    client._on_disconnected()

    assert client.room_code == "ABC-123"
    assert client.is_host
    assert client.members[0]["id"] == "peer-old"
    assert client.queue[0]["id"] == "item"
    assert client._resume_token == "resume-old"
    assert client.upload_token == ""
    assert client._membership.resume_requested is True
    assert client._membership.request.action == protocol.JOIN_ROOM
    assert client._membership.request.code == "ABC-123"
    assert room_changes == [True]

    sent = capture_sends(client)
    client._want_connection = True
    client._on_connected()
    assert sent == [protocol.message(
        protocol.HELLO,
        version=protocol.PROTOCOL_VERSION,
        name="Гость",
        resume_token="resume-old",
    )]

    sent.clear()
    client._want_connection = True
    client._handle_welcome(protocol.message(
        protocol.WELCOME,
        peer_id="peer-old",
        upload_token="upload-rotated",
        resume_token="resume-rotated",
    ))

    assert client.peer_id == "peer-old"
    assert client.upload_token == "upload-rotated"
    assert client._resume_token == "resume-rotated"
    assert client._membership.resume_requested is False
    assert [message["t"] for message in sent] == [protocol.PING]
    assert not any(frame["t"] == protocol.JOIN_ROOM for frame in sent)
    assert client.room_code == "ABC-123"
    assert client.members[0]["id"] == "peer-old"
    assert client.queue[0]["id"] == "item"
    assert room_changes == [True]


def test_rejected_resume_still_joins_room_with_new_credentials():
    client = make_client()
    client._want_connection = True
    client._peer_id = "peer-old"
    client._resume_token = "resume-old"
    client._room_code = "ABC-123"
    joined_room(client, "ABC-123")
    client._on_disconnected()
    sent = capture_sends(client)

    client._want_connection = True
    client._handle_welcome(protocol.message(
        protocol.WELCOME,
        peer_id="peer-new",
        upload_token="upload-new",
        resume_token="resume-new",
    ))

    assert client.peer_id == "peer-new"
    assert client.upload_token == "upload-new"
    assert client._resume_token == "resume-new"
    assert [message["t"] for message in sent] == [protocol.JOIN_ROOM, protocol.PING]
    assert client.room_code == "ABC-123"


def test_disconnect_after_join_request_resumes_identity_and_retries_join():
    """Обрыв между JOIN и ROOM не оставляет старого двойника в комнате."""
    client = make_client()
    client._want_connection = True
    client._peer_id = "peer-old"
    client._resume_token = "resume-old"
    client._membership.phase = _MembershipPhase.ENTERING
    client._membership.request = _RoomRequest(protocol.JOIN_ROOM, "ACD-34F")

    client._on_disconnected()

    assert client._membership.resume_requested is True
    assert client._membership.request.action == protocol.JOIN_ROOM
    sent = capture_sends(client)
    client._want_connection = True
    client._handle_welcome(protocol.message(
        protocol.WELCOME,
        peer_id="peer-old",
        upload_token="upload-new",
        resume_token="resume-new",
    ))
    assert [message["t"] for message in sent] == [protocol.PING]
    assert not any(frame["t"] == protocol.JOIN_ROOM for frame in sent)

    client._handle_room(protocol.message(
        protocol.ROOM,
        code="ACD-34F",
        host="peer-old",
        private=False,
        members=[],
        queue=[],
    ))
    assert client._membership.request is None


def test_disconnect_after_create_request_reuses_its_id_until_room_arrives():
    """Повтор CREATE после потерянного ответа остаётся одной операцией."""
    client = make_client()
    client.create_room(private=True)
    request_id = client._membership.request.request_id
    client._want_connection = True
    client._peer_id = "peer-old"
    client._resume_token = "resume-old"

    client._on_disconnected()

    assert client._membership.resume_requested is True
    assert client._membership.request.action == protocol.CREATE_ROOM
    assert client._membership.request.request_id == request_id
    sent = capture_sends(client)
    client._want_connection = True
    client._handle_welcome(protocol.message(
        protocol.WELCOME,
        peer_id="peer-old",
        upload_token="upload-new",
        resume_token="resume-new",
    ))
    assert [message["t"] for message in sent] == [protocol.PING]
    assert not any(frame["t"] == protocol.CREATE_ROOM for frame in sent)

    client._handle_room(protocol.message(
        protocol.ROOM,
        code="ACD-34F",
        host="peer-old",
        members=[],
        queue=[],
        request_id=request_id,
        private=True,
    ))
    assert client._membership.request is None
    assert client.room_private is True


def test_live_privacy_change_updates_room_and_ignores_malformed_value():
    client = make_client()
    client._room_code = "ACD-34F"
    changes: list[bool] = []
    client.roomChanged.connect(lambda: changes.append(client.room_private))

    client._handle_room_privacy(
        protocol.message(protocol.ROOM_PRIVACY, private=True)
    )
    client._handle_room_privacy(
        protocol.message(protocol.ROOM_PRIVACY, private="да")
    )

    assert client.room_private is True
    assert changes == [True]


def test_room_without_explicit_privacy_is_rejected():
    client = make_client()
    awaiting_room(client)
    failures: list[tuple[str, str, str]] = []
    client.failed.connect(lambda *args: failures.append(args))

    client._handle_room(protocol.message(
        protocol.ROOM,
        code="ACD-34F",
        host="peer",
        members=[],
        queue=[],
    ))

    assert client.room_code == ""
    assert failures and "приватности" in failures[0][2]


def test_welcome_always_replaces_rotated_and_upload_tokens():
    client = make_client()
    client._resume_token = "old-resume"
    client._upload_token = "old-upload"
    capture_sends(client)

    client._want_connection = True
    client._handle_welcome(protocol.message(
        protocol.WELCOME,
        peer_id="peer",
        resume_token="new-resume",
        upload_token="new-upload",
    ))
    assert client._resume_token == "new-resume"
    assert client.upload_token == "new-upload"

    client._want_connection = True
    client._on_disconnected()
    client._handle_welcome(protocol.message(protocol.WELCOME, peer_id="peer-2"))
    assert client._resume_token == ""
    assert client.upload_token == ""


def test_new_credentials_are_announced_only_after_room_confirmation():
    client = make_client()
    capture_sends(client)
    changes: list[bool] = []
    client.credentialsChanged.connect(lambda: changes.append(True))

    client._want_connection = True
    client._handle_welcome(protocol.message(
        protocol.WELCOME,
        peer_id="peer",
        resume_token="resume",
        upload_token="upload",
    ))
    assert changes == []

    awaiting_room(client)
    room = protocol.message(
        protocol.ROOM,
        code="ACD-34F",
        host="peer",
        private=False,
        members=[],
        queue=[],
    )
    client._handle_room(room)
    client._handle_room(room)

    assert changes == [True]


def test_failed_resume_into_full_room_clears_stale_ui():
    client = make_client()
    client._room_code = "ACD-34F"
    client._membership.phase = _MembershipPhase.ENTERING
    client._membership.request = _RoomRequest(protocol.JOIN_ROOM, "ACD-34F")
    client._members = [{"id": "old", "name": "Аня", "host": True}]
    client._queue = [{"id": "item"}]

    client._handle_error(protocol.error_message(protocol.ERR_ROOM_FULL))

    assert client.room_code == ""
    assert client.members == []
    assert client.queue == []


def test_stale_queue_revision_cannot_resurrect_removed_item():
    client = make_client()
    client._peer_id = "me"
    changes: list[list[dict]] = []
    client.queueChanged.connect(lambda items: changes.append(items))

    client._handle_queue(protocol.message(
        protocol.QUEUE,
        revision=2,
        items=[],
    ))
    client._handle_queue(protocol.message(
        protocol.QUEUE,
        revision=1,
        items=[{
            "id": "0123456789ab",
            "kind": protocol.ITEM_PERSONAL,
            "owner": "me",
            "state": protocol.ITEM_WAITING,
        }],
    ))

    assert client.queue == []
    assert changes == [[]]


def test_stale_room_snapshot_cannot_replace_newer_queue():
    client = make_client()
    client._room_code = "ACD-34F"
    awaiting_room(client)
    client._queue_revision = 3
    client._queue = [{"id": "newer"}]

    client._handle_room(protocol.message(
        protocol.ROOM,
        code="ACD-34F",
        host="peer",
        private=False,
        members=[],
        queue_revision=2,
        queue=[{
            "id": "0123456789ab",
            "kind": protocol.ITEM_LINK,
            "owner": "peer",
            "state": protocol.ITEM_READY,
        }],
    ))

    assert client._queue_revision == 3
    assert client.queue == [{"id": "newer"}]


def test_queue_ack_and_error_preserve_request_correlation():
    client = make_client()
    joined_room(client)
    added: list[tuple[str, str]] = []
    rejected: list[tuple[str, str, str]] = []
    client.queueItemAdded.connect(lambda item, request: added.append((item, request)))
    client.queueAddRejected.connect(
        lambda request, code, message: rejected.append((request, code, message))
    )
    request_id = "a" * 32

    client._handle_queue(protocol.message(
        protocol.QUEUE,
        revision=1,
        items=[],
        added="b" * 12,
        added_request_id=request_id,
    ))
    client._handle_error(protocol.error_message(
        protocol.ERR_QUEUE_FULL,
        request_id=request_id,
    ))

    assert added == [("b" * 12, request_id)]
    assert rejected == [(
        request_id,
        protocol.ERR_QUEUE_FULL,
        protocol.ERROR_MESSAGES[protocol.ERR_QUEUE_FULL],
    )]


def test_connected_requires_welcome_not_only_tcp(monkeypatch):
    client = make_client()
    state = client._socket.state().__class__.ConnectedState
    monkeypatch.setattr(client._socket, "state", lambda: state)

    assert client.transport_connected is True
    assert client.connected is False

    client._greeted = True
    assert client.connected is True


def test_welcome_notifies_ui_that_authenticated_connection_is_ready(monkeypatch):
    client = make_client()
    state = client._socket.state().__class__.ConnectedState
    monkeypatch.setattr(client._socket, "state", lambda: state)
    states: list[bool] = []
    client.connectionChanged.connect(lambda: states.append(client.connected))

    client._want_connection = True
    client._handle_welcome(protocol.message(
        protocol.WELCOME,
        peer_id="peer",
        upload_token="upload",
    ))

    assert states == [True]


def test_disconnect_invalidates_confirmed_room_and_notifies_ui():
    client = make_client()
    client._room_code = "ABC-123"
    client._membership.phase = _MembershipPhase.JOINED
    states: list[bool] = []
    client.roomChanged.connect(lambda: states.append(client.in_room))

    client._on_disconnected()

    # Код хранится для resume, но UI больше не считает вход подтверждённым.
    assert client.room_code == "ABC-123"
    assert client.in_room is False
    assert states == [False]


def test_room_commands_wait_for_welcome_and_confirmed_room(monkeypatch):
    client = make_client()
    client._room_code = "ABC-123"  # stale code, который нужен для resume
    sent: list[dict] = []
    monkeypatch.setattr(
        type(client),
        "transport_connected",
        property(lambda _self: True),
    )
    def queue_text(raw):
        sent.append(protocol.decode(raw))
        return len(raw.encode("utf-8"))

    monkeypatch.setattr(client._socket, "sendTextMessage", queue_text)

    client.queue_add_link("https://example.test/before-welcome")
    assert sent == []

    client._greeted = True
    client.queue_add_link("https://example.test/before-room")
    assert sent == []

    client._membership.phase = _MembershipPhase.JOINED
    client.queue_add_link("https://example.test/ready")
    assert sent == [protocol.message(
        protocol.QUEUE_ADD,
        kind=protocol.ITEM_LINK,
        url="https://example.test/ready",
        title="",
    )]


def test_reconnect_backoff_grows_caps_and_notifies_once(monkeypatch):
    client = make_client()
    client._want_connection = True
    client._jitter = lambda _low, high: high
    starts: list[int] = []
    monkeypatch.setattr(client._reconnect_timer, "start", starts.append)
    notices: list[str] = []
    client.failed.connect(lambda title, _message, _details: notices.append(title))
    monkeypatch.setattr(client._socket, "errorString", lambda: "offline")

    for _ in range(12):
        client._on_disconnected()
        client._on_socket_error()

    assert starts[:4] == [1000, 2000, 4000, 8000]
    assert starts[-1] == 30_000
    assert notices == ["Нет связи с сервером"]


def test_version_refusal_stops_knocking(monkeypatch):
    """Ключевое требование: отказ по версии прекращает переподключение.

    Он не проходит сам собой — обновиться должен человек. Пока это не
    учитывалось, приложение стучалось каждые пятнадцать секунд: 289
    отказов за час с небольшим, столько же сообщений пользователю и 65
    соединений за полчаса на стороне сервера.
    """
    client = make_client()
    client._want_connection = True
    client._membership.phase = _MembershipPhase.ENTERING
    client._membership.request = _RoomRequest(protocol.JOIN_ROOM, "ABC-123")
    starts: list[int] = []
    monkeypatch.setattr(client._reconnect_timer, "start", starts.append)
    said: list[str] = []
    client.failed.connect(lambda _title, message, _details: said.append(message))

    client._handle_error(protocol.message(
        protocol.ERROR,
        code=protocol.ERR_VERSION,
        message=protocol.ERROR_MESSAGES[protocol.ERR_VERSION],
        details="сервер говорит на версии 4, клиент на 3",
    ))
    client._on_disconnected()

    assert client._want_connection is False
    assert starts == [], "приложение снова полезло на сервер"
    assert len(said) == 1
    assert "Обнов" in said[0], said[0]


def test_a_room_that_is_gone_is_still_worth_reconnecting(monkeypatch):
    """Остальные отказы связь не рвут: комната исчезла, сервер на месте."""
    client = make_client()
    client._want_connection = True
    starts: list[int] = []
    monkeypatch.setattr(client._reconnect_timer, "start", starts.append)

    client._handle_error(protocol.message(
        protocol.ERROR, code=protocol.ERR_NO_ROOM, message="Комнаты нет", details="",
    ))
    client._on_disconnected()

    assert client._want_connection is True
    assert starts, "переподключение отменили там, где оно нужно"


def test_explicit_leave_cancels_pending_resume_and_does_not_send_token():
    client = make_client()
    client._want_connection = True
    client._peer_id = "peer-old"
    client._resume_token = "resume-old"
    client._room_code = "ABC-123"
    joined_room(client, "ABC-123")
    client._on_disconnected()
    sent = capture_sends(client)

    client.leave_room()

    # Транспорт уже закрыт: отправлять LEAVE некуда, но и следующий HELLO
    # не должен возрождать старый логический peer.
    assert sent == []
    assert client.room_code == ""
    assert client._membership.request is None
    assert client._membership.resume_requested is False

    sent.clear()
    client._want_connection = True
    client._on_connected()
    assert sent[0]["t"] == protocol.HELLO
    assert "resume_token" not in sent[0]


def test_leave_keeps_token_for_a_later_room_on_the_same_live_peer():
    client = make_client()
    client._want_connection = True
    client._resume_token = "same-peer-token"
    capture_sends(client)
    client.leave_room()

    client._membership.phase = _MembershipPhase.IDLE
    client.join_room("ACD-34F")
    client._handle_room(protocol.message(
        protocol.ROOM, code="ACD-34F", host="peer", private=False, members=[], queue=[],
    ))
    client._on_disconnected()

    assert client._membership.resume_requested is True
    assert client._membership.request.code == "ACD-34F"
    assert client._resume_token == "same-peer-token"


def test_explicit_close_forgets_identity_and_cannot_resume():
    client = make_client()
    client._want_connection = True
    client._peer_id = "peer-old"
    client._resume_token = "resume-old"
    client._membership.resume_requested = True
    client._upload_token = "upload-old"
    client._room_code = "ABC-123"

    client.close()

    assert client._want_connection is False
    assert client.peer_id == ""
    assert client.upload_token == ""
    assert client._resume_token == ""
    assert client._membership.resume_requested is False
    assert client.room_code == ""

    sent = capture_sends(client)
    client._on_connected()
    assert sent == []


def test_explicit_close_sends_leave_before_forgetting_identity(monkeypatch):
    client = make_client()
    client._greeted = True
    client._room_code = "ACD-34F"
    client._peer_id = "peer"
    sent = capture_sends(client)
    monkeypatch.setattr(type(client), "connected", property(lambda _self: True))

    client.close()

    assert sent == [protocol.message(protocol.LEAVE_ROOM)]
    assert client.peer_id == ""
    assert client.room_code == ""


class TestTheQueueOfAStrangeServer:
    """Комнату держит чужая машина, и её ответ — недоверенный ввод.

    Долю выполнения чистили в трёх местах: `protocol.clean_share`, своя
    копия на сервере и своя здесь. Копии разошлись — здесь длинное число
    роняло разбор всей очереди, а не только своей строки.
    """

    def item(self, **fields: object) -> dict:
        return {
            "id": "ab12",
            "kind": protocol.ITEM_PERSONAL,
            "state": protocol.ITEM_UPLOADING,
            "owner": "cd34",
            "title": "Ролик",
            **fields,
        }

    def test_a_long_number_leaves_the_queue_readable(self):
        client = make_client()

        items = client._clean_queue([self.item(progress=int("9" * 400))])

        assert [item["progress"] for item in items] == [-1.0]

    def test_negative_progress_means_unknown(self):
        client = make_client()

        items = client._clean_queue([self.item(progress=-0.5)])

        assert [item["progress"] for item in items] == [-1.0]


class TestTheProtocolListsAreTheContract:
    """CLIENT_MESSAGES и SERVER_MESSAGES — договор, и приложение его держит.

    Списки в protocol.py никто не читал программно, и они отстали от кода.
    Теперь обе стороны сверяются с ними: сервер — таблицу обработчиков,
    приложение — что шлёт и что разбирает.
    """

    SOURCE = Path(__file__).resolve().parents[2] / "src" / "mediadl" / "watch" / "room_client.py"

    def test_everything_the_server_sends_is_handled(self):
        """Ключевое требование: каждому сообщению сервера — ветка разбора."""
        source = self.SOURCE.read_text(encoding="utf-8")
        handled = {
            getattr(protocol, name)
            for name in re.findall(r"kind == protocol\.([A-Z_]+)", source)
        }

        assert handled == protocol.SERVER_MESSAGES

    def test_everything_the_client_sends_is_accepted(self):
        """Ключевое требование: клиент не шлёт того, чего нет в договоре."""
        source = self.SOURCE.read_text(encoding="utf-8")
        sent = {
            getattr(protocol, name)
            for name in re.findall(
                r"self\._send\(protocol\.message\(\s*protocol\.([A-Z_]+)", source
            )
        }

        assert sent, "клиент ничего не шлёт?"
        assert sent <= protocol.CLIENT_MESSAGES, sent - protocol.CLIENT_MESSAGES


def test_the_guest_name_comes_from_the_protocol():
    """«Гость» подставляли шесть мест в двух программах; теперь — protocol.clean_name."""
    source = Path(__file__).resolve().parents[2] / "src" / "mediadl" / "watch" / "room_client.py"

    assert '"Гость"' not in source.read_text(encoding="utf-8")
    assert protocol.clean_peer_name(None) == protocol.DEFAULT_NAME
