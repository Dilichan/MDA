"""The local copy owns completeness; a guest's buffer request owns no controls."""

from __future__ import annotations

import asyncio
from collections import deque
from pathlib import Path
from types import SimpleNamespace

import pytest
from PySide6.QtCore import QCoreApplication

from mediadl.watch import protocol
from mediadl.watch import room_client as client_module
from mediadl.watch import session as session_module
from mediadl.watch.room_client import RoomClient, _MembershipPhase
from mediadl.watch.session import WatchSession
from mediadl.watch.sync import BufferSample
from tests.unit.test_watch_controller_lifecycle import make_controller
from tests.unit.test_watch_session import FakePlayer


def test_buffer_request_only_carries_loaded_source_and_barrier_intent(monkeypatch):
    QCoreApplication.instance() or QCoreApplication([])
    client = RoomClient()
    client._want_connection = True
    client.set_loaded_revision(7)
    sent = []
    monkeypatch.setattr(type(client), "transport_connected", property(lambda _self: True))
    monkeypatch.setattr(
        client._socket, "sendTextMessage",
        lambda text: sent.append(text) or len(text.encode("utf-8")),
    )
    assert client.request_buffer(3) is False
    assert sent == []
    client._greeted = True
    assert client.request_buffer(3) is False
    assert sent == []
    client._room_code = "ACD-EFG"
    client._membership.phase = _MembershipPhase.JOINED
    assert client.request_buffer(3) is True
    assert len(sent) == 1
    assert protocol.decode(sent[0]) == {
        "t": protocol.BUFFER_NEEDED, "revision": 7, "intent": 3,
    }


def test_copy_completeness_reaches_session_without_deriving_seconds_from_bytes(
    monkeypatch, settings,
):
    controller = make_controller(monkeypatch, settings)
    assert controller._ensure_ready()
    states = []
    controller._session.set_media_complete = states.append
    try:
        controller._copy.download_map.complete = False
        controller._play_local("http://127.0.0.1:12345/token/media")
        assert states[-1] is False
        controller._copy.download_map.complete = True
        controller._on_copy_complete("ready.mp4", "Ready")
        assert states[-1] is True
        controller._copy.download_map.complete = False
        controller._play_local("http://127.0.0.1:12345/next/media")
        assert states[-1] is False, "previous full copy leaked into a new partial source"
    finally:
        controller.shutdown()


def test_real_client_session_and_server_share_runtime_barrier_with_manual_pause(
    tmp_path, monkeypatch,
):
    """Only the transport is queued JSON; neither side manufactures replies."""
    pytest.importorskip("aiohttp")
    QCoreApplication.instance() or QCoreApplication([])
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2] / "server"))
    from app import main as server
    from app import rooms as server_rooms

    now_ms = [100_000]
    monkeypatch.setattr(server, "server_time_ms", lambda: now_ms[0])
    monkeypatch.setattr(server, "server_mono_ms", lambda: now_ms[0])
    monkeypatch.setattr(client_module, "monotonic_ms", lambda: now_ms[0])
    clock = SimpleNamespace(
        time=lambda: now_ms[0] / 1_000,
        monotonic=lambda: now_ms[0] / 1_000,
        monotonic_ns=lambda: now_ms[0] * 1_000_000,
    )
    monkeypatch.setattr(session_module, "time", clock)
    monkeypatch.setattr(server_rooms, "time", clock)
    monkeypatch.setattr(RoomClient, "transport_connected", property(lambda _self: True))
    monkeypatch.setattr(RoomClient, "connected", property(lambda self: self._greeted))

    async def scenario():
        app = server.create_app(
            upload_root=tmp_path / "uploads", diagnostics_root=tmp_path / "reports",
            storage_options={"free_reserve_bytes": 1},
        )
        outbound, inbound = deque(), deque()
        received = []

        class EncodedSocket:
            closed = False

            def __init__(self, client):
                self.client = client

            async def send_str(self, raw):
                received.append(protocol.decode(raw))
                inbound.append((self.client, raw))

            async def close(self, **_kwargs):
                self.closed = True

        def endpoint(name):
            client, player = RoomClient(), FakePlayer()
            client._want_connection = True
            socket = EncodedSocket(client)
            connection = server.Connection(app, socket, remote_ip="local-test")
            app[server.REGISTRY_KEY].add_peer(connection.peer)
            app[server.SOCKETS_KEY][connection.peer.id] = socket
            app[server.TOKENS_KEY][connection.upload_token] = connection.peer.id
            monkeypatch.setattr(
                client._socket, "sendTextMessage",
                lambda raw: outbound.append((connection, raw)) or len(raw.encode("utf-8")),
            )
            session = WatchSession(client, player)
            return SimpleNamespace(
                name=name, client=client, player=player, session=session,
                connection=connection,
            )

        host, guest = endpoint("Host"), endpoint("Guest")
        people = (host, guest)

        def deliver():
            while inbound:
                client, raw = inbound.popleft()
                client._on_message(raw)

        async def pump():
            for _ in range(100):
                deliver()
                if not outbound:
                    return
                connection, raw = outbound.popleft()
                await connection.dispatch_decoded(protocol.decode(raw))
            raise AssertionError("the common room transport did not settle")

        def report(person, intent, share):
            person.client.report_download(
                protocol.DOWNLOAD_PLAYABLE, share,
                downloaded=int(100_000_000 * share), total=100_000_000,
                speed=500_000, intent=intent,
            )

        try:
            for person in people:
                person.client._send(protocol.message(
                    protocol.HELLO, version=protocol.PROTOCOL_VERSION, name=person.name,
                ))
            await pump()
            for person in people:
                person.client.clock.observe(99_000, 99_000, 99_000)
                person.client.clock.observe(100_000, 100_000, 100_000)
            host.client.create_room(private=False)
            await pump()
            guest.client.join_room(host.client.room_code)
            await pump()
            host.client.set_source("https://media.example.invalid/one.mp4", "One")
            await pump()
            registry = app[server.REGISTRY_KEY]
            room = registry.require_room(host.connection.peer)
            for person in people:
                person.client.set_loaded_revision(room.source.revision)
                report(person, room.playback.intent, 0.1)
            await pump()
            host.session.host_play()
            await pump()
            assert room.playback.start_at_mono_ms > now_ms[0]
            now_ms[0] = room.playback.start_at_mono_ms
            for person in people:
                person.session._run_scheduled_start()
                assert not person.player.paused
            original_intent = room.playback.intent

            # A sustainable speed cap is not a runtime shortage. An actual
            # buffering event requests the barrier; leave its server reply
            # queued so a manual PAUSE can cross it.
            host.player.drift_to(host.session.room_position - 0.5)
            host.player.seeks.clear()
            for _ in range(20):
                host.player.buffer_sample = BufferSample(0.03, now_ms[0] / 1_000)
                host.session.tick()
                host.player.drift_to(host.player.position + 0.5)
                now_ms[0] += 500
            assert not outbound, "a speed cap alone requested a room pause"
            host.player.buffering = True
            host.session.tick()
            host.player.buffering = False
            assert len(outbound) == 1, {
                "in_room": host.client.in_room, "stopped": host.session._stopped,
                "sleeping": host.session._sleeping,
                "anchor": host.session.anchor,
                "drift": host.session.drift, "player": host.player.position,
                "regulator": host.session._speed_regulator,
            }
            connection, old_request = outbound.popleft()
            assert protocol.decode(old_request)["t"] == protocol.BUFFER_NEEDED
            authoritative = (room.playback.position
                             + (now_ms[0] - room.playback.at_mono_ms) / 1_000)
            await connection.dispatch_decoded(protocol.decode(old_request))
            assert room.playback.pending and room.playback.auto_resume
            assert room.playback.position == pytest.approx(authoritative)
            assert room.playback.intent > original_intent
            assert inbound, "server did not emit its authoritative barrier"
            report(guest, original_intent, 0.11)  # Late numeric progress at the old window.
            host.session.host_pause()
            assert len(host.session._local_controls) == 1
            deliver()
            assert len(host.session._local_controls) == 1
            assert host.player.seeks == [authoritative]
            assert host.player.exact_seeks[-1] is True
            await pump()  # Old progress and manual PAUSE now reach the same server.
            assert not host.session._local_controls
            assert room.playback.pending and not room.playback.auto_resume

            play_count = sum(frame.get("t") == protocol.PLAYBACK
                             and frame.get("action") == protocol.PLAY for frame in received)
            for person in people:
                report(person, room.playback.intent, 0.3)
            await pump()
            assert sum(frame.get("t") == protocol.PLAYBACK
                       and frame.get("action") == protocol.PLAY
                       for frame in received) == play_count
            assert all(person.player.paused for person in people)

            host.session.host_play()
            await pump()
            assert not room.playback.pending
            assert room.playback.start_at_mono_ms > now_ms[0]
            now_ms[0] = room.playback.start_at_mono_ms
            for person in people:
                person.session._run_scheduled_start()
            host.player.buffer_sample = BufferSample(4.0, now_ms[0] / 1_000)
            host.session.tick()
            assert not host.player.paused
            assert host.session.room_position - host.player.position == pytest.approx(0.0)

            # Replace the source before an old BUFFER_NEEDED can arrive.
            host.client.set_source("https://media.example.invalid/two.mp4", "Two")
            await pump()
            changed = (room.source.revision, room.playback.intent, room.playback.revision)
            assert changed[0] > protocol.decode(old_request)["revision"]
            before = len(received)
            await connection.dispatch_decoded(protocol.decode(old_request))
            deliver()
            assert (room.source.revision, room.playback.intent, room.playback.revision) == changed
            assert not any(frame.get("t") == protocol.PLAYBACK for frame in received[before:])
            assert all(person.client._source_revision == room.source.revision for person in people)
        finally:
            for person in people:
                person.session.stop()
                person.client.close()
            await app[server.MEMBER_PROGRESS_KEY].close()
            await server.close_sockets(app)
            assert not app[server.MEMBER_PROGRESS_KEY].tasks

    asyncio.run(scenario())
