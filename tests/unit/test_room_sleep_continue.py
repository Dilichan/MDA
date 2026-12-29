"""A server permission drives desktop, local API and the actual room wire."""

from __future__ import annotations

import asyncio
from collections import deque
from pathlib import Path

import pytest
from PySide6.QtCore import QCoreApplication

from mediadl.ui.bridge import API_VERSION, LocalApiBridge
from mediadl.watch import protocol
from mediadl.watch.room_client import RoomClient, _MembershipPhase, _RoomRequest
from mediadl.watch.session import WatchSession

from .test_local_api_bridge import Queue, Watch
from .test_room_waiting import playing
from .test_watch_controller_lifecycle import make_controller
from .test_watch_session import FakePlayer


def room_snapshot(*, code="ACD-EFG", source=7, revision=12, intent=4):
    return protocol.message(protocol.ROOM, code=code, host="host", private=False,
        source={"kind": protocol.SOURCE_URL, "url": "https://example.invalid/clip.mp4",
                "title": "Clip", "revision": source, "owner": ""},
        playback={"position": 30.0, "paused": True, "at_ms": 1000,
                  "intent": intent, "revision": revision, "pending": True, "auto_resume": False},
        members=[{"id": "me", "name": "Remaining", "download": protocol.DOWNLOAD_READY,
                  "bufferIntent": intent, "canStartAnyway": True, "canControl": False,
                  "awaited": False}], queue=[], queue_revision=0,
    )


def accept(client, snapshot):
    client._want_connection = True
    client._greeted = True
    client._peer_id = "me"
    client._membership.phase = _MembershipPhase.ENTERING
    client._membership.request = _RoomRequest(protocol.JOIN_ROOM, code=snapshot["code"])
    client._handle_room(snapshot)


def test_override_wire_captures_accepted_room_source_and_playback_identity(monkeypatch):
    QCoreApplication.instance() or QCoreApplication([])
    client = RoomClient()
    monkeypatch.setattr(RoomClient, "transport_connected", property(lambda _self: True))
    sent = []
    client._send = lambda frame: sent.append(frame) or True
    try:
        accept(client, room_snapshot())
        assert client.buffer_override(4) is True
        assert sent[-1] == {"t": protocol.BUFFER_OVERRIDE, "room": "ACD-EFG",
                            "source_revision": 7, "revision": 12, "intent": 4, "start": False}
        assert client.buffer_override(4, start=True) is True
        assert sent[-1] == {**sent[-2], "start": True}
        # A late frame must not replace the identity captured from the accepted snapshot.
        client._on_message(protocol.encode(protocol.message(protocol.PLAYBACK,
            action=protocol.SEEK, by="host", source_revision=7,
            position=99, paused=True, at_ms=1001, intent=3, revision=11,
            pending=True, auto_resume=False)))
        client.buffer_override(4, start=True)
        assert sent[-1]["revision"] == 12
        client._on_message(protocol.encode(protocol.message(protocol.SOURCE,
            **room_snapshot(source=8, revision=13, intent=5)["source"],
            playback=room_snapshot(source=8, revision=13, intent=5)["playback"])))
        client.buffer_override(5, start=True)
        assert sent[-1] == {"t": protocol.BUFFER_OVERRIDE, "room": "ACD-EFG",
                            "source_revision": 8, "revision": 13, "intent": 5, "start": True}
    finally:
        client.close()


def test_member_permission_survives_room_and_changes_on_progress_without_download_change():
    QCoreApplication.instance() or QCoreApplication([])
    client = RoomClient()
    changes = []
    client.membersChanged.connect(lambda rows: changes.append([dict(row) for row in rows]))
    try:
        snapshot = room_snapshot()
        accept(client, snapshot)
        assert client.members[0].get("canStartAnyway") is True
        fresh = {**snapshot["members"][0], "canStartAnyway": False}
        client._handle_peers_state(protocol.message(protocol.PEERS_STATE, peers=[fresh]))
        assert client.members[0].get("canStartAnyway") is False
        assert changes[-1][0]["canStartAnyway"] is False
        client._handle_peer_joined(protocol.message(protocol.PEER_JOINED, peer={
            **fresh, "id": "another", "canStartAnyway": True,
        }))
        assert client.members[-1].get("canStartAnyway") is True
    finally:
        client.close()


@pytest.mark.parametrize("gate", ["allowed", "denied", "offline", "outside", "empty"])
def test_controller_follows_its_server_permission_and_sends_one_atomic_action(
    monkeypatch, settings, gate,
):
    controller = make_controller(monkeypatch, settings)
    playing(controller)
    room = controller._room
    room._peer_id = "me"
    monkeypatch.setattr(type(room), "connected", property(lambda _self: gate != "offline"))
    monkeypatch.setattr(type(room), "in_room", property(lambda _self: gate != "outside"))
    monkeypatch.setattr(type(room), "is_host", property(lambda _self: False))
    controller._members = [{"id": "me", "canStartAnyway": gate != "denied"}]
    if gate == "empty":
        controller._session.source_url = ""
    sent = []
    monkeypatch.setattr(room, "buffer_override", lambda intent, *, start=False:
                        sent.append((intent, start)) or True)
    try:
        allowed = gate == "allowed"
        assert getattr(controller, "canStartAnyway", None) is allowed
        assert controller.startAnyway() is allowed
        assert sent == ([(controller._session.anchor.intent, True)] if allowed else [])
        assert controller._session.controls == [], "desktop sent a second CONTROL after atomic start"
    finally:
        controller.shutdown()


def test_controller_returns_transport_refusal_and_does_not_start_local_player(monkeypatch, settings):
    controller = make_controller(monkeypatch, settings)
    playing(controller)
    room = controller._room
    room._peer_id = "me"
    monkeypatch.setattr(type(room), "connected", property(lambda _self: True))
    monkeypatch.setattr(type(room), "in_room", property(lambda _self: True))
    controller._members = [{"id": "me", "canStartAnyway": True}]
    monkeypatch.setattr(room, "buffer_override", lambda _intent, **_kwargs: False)
    try:
        assert controller.startAnyway() is False
        assert controller._session.controls == [] and controller._player.paused
    finally:
        controller.shutdown()


def test_connection_loss_notifies_qml_and_revokes_stale_server_permission(monkeypatch, settings):
    controller = make_controller(monkeypatch, settings)
    playing(controller)
    room = controller._room
    room._peer_id = "me"
    room._greeted = True
    room._room_code = "ACD-EFG"
    room._membership.phase = _MembershipPhase.JOINED
    monkeypatch.setattr(type(room), "transport_connected", property(lambda _self: True))
    monkeypatch.setattr(type(room), "connected", property(lambda self: self._greeted))
    controller._members = [{"id": "me", "canStartAnyway": True}]
    changes = []
    controller.membersChanged.connect(lambda: changes.append(True))
    try:
        assert getattr(controller, "canStartAnyway", None) is True
        room._greeted = False
        room.connectionChanged.emit()
        assert controller.canStartAnyway is False
        assert changes, "QML kept an enabled continuation after losing the connection"
    finally:
        controller.shutdown()


def test_local_api_exposes_permission_and_honest_action_result():
    class Continuable(Watch):
        canStartAnyway = True

        def startAnyway(self):
            self.calls.append(("start_anyway",))
            return self.canStartAnyway

    watch = Continuable()
    bridge = LocalApiBridge({"queue": Queue(), "watch": watch})
    try:
        assert bridge.snapshot()["room"].get("canStartAnyway") is True
        assert bridge.call("room.start_anyway", {}) is True
        watch.canStartAnyway = False
        with pytest.raises(ValueError, match=r"^continue_unavailable$"):
            bridge.call("room.start_anyway", {})
        assert watch.calls == [("start_anyway",), ("start_anyway",)]
    finally:
        bridge.close()


def test_protocol_api_and_samples_describe_the_new_contract():
    import json

    root = Path(__file__).resolve().parents[2]
    assert protocol.PROTOCOL_VERSION == 23
    assert (root / "src/mediadl/watch/protocol.py").read_bytes() == (root / "server/app/protocol.py").read_bytes()
    assert API_VERSION == 4
    assert "API_VERSION = 4" in (root / "linux/decky/main.py").read_text(encoding="utf-8")
    frames = json.loads((root / "tests/fixtures/room_frames.json").read_text(encoding="utf-8"))
    assert frames["hello"]["version"] == 23
    override = frames["buffer_override"]
    assert set(override) == {"t", "room", "source_revision", "revision", "intent", "start"}
    assert type(override["start"]) is bool
    for row in [frames["peer_joined"]["peer"], *frames["room"]["members"], *frames["peers_state"]["peers"]]:
        assert type(row["canStartAnyway"]) is bool


def test_real_api_controller_client_server_continue_once_and_fence_replayed_context(
    tmp_path, monkeypatch, settings,
):
    """Real owners share one room; only the WebSocket transport is queued JSON."""
    QCoreApplication.instance() or QCoreApplication([])
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2] / "server"))
    from app import main as server

    controller = make_controller(monkeypatch, settings)
    assert controller._ensure_ready()
    room_client = controller._room
    controller._session = WatchSession(room_client, FakePlayer())
    controller._session.sourceChanged.connect(controller._on_session_source)
    monkeypatch.setattr(RoomClient, "transport_connected", property(lambda _self: True))
    monkeypatch.setattr(RoomClient, "connected", property(lambda self: self._greeted))
    bridge = LocalApiBridge({"queue": Queue(), "watch": controller})

    async def scenario():
        app = server.create_app(upload_root=tmp_path / "media", diagnostics_root=tmp_path / "reports",
                                storage_options={"free_reserve_bytes": 1})
        inbound, outbound, commands = deque(), deque(), []

        class Socket:
            closed = False

            async def send_str(self, raw):
                inbound.append(raw)

            async def close(self, **_kwargs):
                self.closed = True

        contexts = [server.Connection(app, Socket()) for _ in range(2)]
        for context in contexts:
            context.greeted = True
            app[server.REGISTRY_KEY].add_peer(context.peer)
            app[server.SOCKETS_KEY][context.peer.id] = context.socket
        host, guest = contexts
        registry = app[server.REGISTRY_KEY]
        room = registry.create(host.peer)
        registry.join(room.code, guest.peer)
        room.set_source(protocol.SOURCE_URL, "https://example.invalid/clip.mp4", "Clip")
        room.restart_playback(server.server_time_ms())
        for context in contexts:
            context.peer.download_state = protocol.DOWNLOAD_READY
            context.peer.buffer_intent = room.playback.intent
        registry.detach(host.peer.id)
        app[server.SOCKETS_KEY].pop(host.peer.id)
        room_client._peer_id = guest.peer.id
        room_client._greeted = room_client._want_connection = True
        room_client._membership.phase = _MembershipPhase.ENTERING
        room_client._membership.request = _RoomRequest(protocol.JOIN_ROOM, code=room.code)
        monkeypatch.setattr(room_client._socket, "sendTextMessage",
            lambda raw: outbound.append(raw) or len(raw.encode("utf-8")))

        def deliver():
            while inbound:
                room_client._on_message(inbound.popleft())

        async def pump():
            for _ in range(30):
                deliver()
                if not outbound:
                    return
                raw = outbound.popleft()
                commands.append(protocol.decode(raw))
                await guest.dispatch(raw)
            pytest.fail("room protocol did not settle")

        try:
            inbound.append(protocol.encode(protocol.message(protocol.ROOM,
                **room.payload({c.peer.id: c.peer for c in contexts}))))
            deliver()
            # Ignore the initial download report caused by the genuine ROOM callback.
            await pump()
            commands.clear()
            assert bridge.call("room.start_anyway", {}) is True
            assert len(outbound) == 1
            original = protocol.decode(outbound[0])
            await pump()
            assert not room.playback.paused and not room.playback.pending
            assert [c["t"] for c in commands] == [protocol.BUFFER_OVERRIDE]
            assert original["start"] is True and original["room"] == room.code
            assert original["source_revision"] == room.source.revision
            assert not room.can_control(guest.peer) and room.host_id == host.peer.id
            assert bridge.snapshot()["room"]["canStartAnyway"] is False
            with pytest.raises(ValueError, match=r"^continue_unavailable$"):
                bridge.call("room.start_anyway", {})
            before = room.playback.payload()
            await guest.dispatch_decoded(original)
            assert room.playback.payload() == before
            assert room_client._members[0]["download"] == protocol.DOWNLOAD_READY
        finally:
            await server.close_sockets(app)
            await server.stop_background(app)

    try:
        asyncio.run(scenario())
    finally:
        bridge.close()
        controller.shutdown()
