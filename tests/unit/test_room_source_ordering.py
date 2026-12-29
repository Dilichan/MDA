"""Old room frames must not restore a clip after a newer source arrived."""

from __future__ import annotations

from mediadl.watch import protocol
from mediadl.watch.room_client import RoomClient
from tests.unit.room_client_state import awaiting_room, joined_room, transport_ready


def source(revision: int, name: str) -> dict:
    return protocol.message(
        protocol.SOURCE,
        kind=protocol.SOURCE_URL,
        url=f"https://media.example.invalid/{name}.mp4" if name else "",
        title=name,
        revision=revision,
        owner="peer-host" if name else "",
        playback={"position": 0.0, "paused": True},
    )


def room_snapshot(revision: int, name: str) -> dict:
    return protocol.message(
        protocol.ROOM,
        code="ACD-34F",
        private=False,
        host="peer-host",
        members=[],
        queue=[],
        source={
            key: value
            for key, value in source(revision, name).items()
            if key not in {"t", "playback"}
        },
        playback={"position": 0.0, "paused": True},
    )


def playback(
    revision: int,
    source_revision: int,
    *,
    paused: bool,
) -> dict:
    return protocol.message(
        protocol.PLAYBACK,
        action=protocol.PAUSE if paused else protocol.PLAY,
        by="peer-host",
        position=12.0,
        paused=paused,
        at_ms=1_000 + revision,
        intent=1,
        revision=revision,
        source_revision=source_revision,
    )


def test_older_source_cannot_restore_a_clip_after_clear(qapp) -> None:
    del qapp
    client = RoomClient()
    transport_ready(client)
    joined_room(client)
    seen: list[tuple[int, str]] = []
    client.sourceReceived.connect(lambda frame: seen.append((frame["revision"], frame["url"])))
    try:
        client._on_message(protocol.encode(source(1, "first")))
        client._on_message(protocol.encode(source(3, "")))
        client._on_message(protocol.encode(source(2, "second")))
        client._on_message(protocol.encode(source(4, "third")))

        assert seen == [
            (1, "https://media.example.invalid/first.mp4"),
            (3, ""),
            (4, "https://media.example.invalid/third.mp4"),
        ]
        assert client._source_revision == 4
    finally:
        client.close()


def test_old_room_snapshot_cannot_reset_session_before_its_source(qapp) -> None:
    del qapp
    client = RoomClient()
    transport_ready(client)
    joined_room(client)
    entered: list[int] = []
    sources: list[str] = []
    client.roomEntered.connect(lambda frame: entered.append(frame["source"]["revision"]))
    client.sourceReceived.connect(lambda frame: sources.append(frame["url"]))
    awaiting_room(client)
    try:
        client._handle_room(room_snapshot(1, "first"))
        client._on_message(protocol.encode(source(2, "second")))
        client._handle_room(room_snapshot(1, "first"))

        assert entered == [1]
        assert sources == [
            "https://media.example.invalid/first.mp4",
            "https://media.example.invalid/second.mp4",
        ]
        assert client._source_revision == 2
    finally:
        client.close()


def test_older_playback_cannot_reverse_a_newer_pause(qapp) -> None:
    del qapp
    client = RoomClient()
    transport_ready(client)
    joined_room(client)
    seen: list[tuple[int, bool]] = []
    client.playbackReceived.connect(
        lambda frame: seen.append((frame["revision"], frame["paused"]))
    )
    awaiting_room(client)
    try:
        client._handle_room(room_snapshot(2, "second"))
        client._on_message(protocol.encode(playback(7, 2, paused=True)))
        client._on_message(protocol.encode(playback(6, 2, paused=False)))

        assert seen == [(7, True)]
    finally:
        client.close()


def test_playback_of_previous_source_cannot_control_new_clip(qapp) -> None:
    del qapp
    client = RoomClient()
    transport_ready(client)
    joined_room(client)
    seen: list[int] = []
    client.playbackReceived.connect(lambda frame: seen.append(frame["source_revision"]))
    awaiting_room(client)
    try:
        client._handle_room(room_snapshot(1, "first"))
        client._on_message(protocol.encode(source(2, "second")))
        client._on_message(protocol.encode(playback(8, 1, paused=False)))
        client._on_message(protocol.encode(playback(9, 2, paused=True)))

        assert seen == [2]
    finally:
        client.close()


def test_playback_for_future_clip_waits_until_its_source(qapp) -> None:
    del qapp
    client = RoomClient()
    transport_ready(client)
    joined_room(client)
    events: list[tuple[str, int]] = []
    client.sourceReceived.connect(lambda frame: events.append(("source", frame["revision"])))
    client.playbackReceived.connect(
        lambda frame: events.append(("playback", frame["revision"]))
    )
    try:
        client._on_message(protocol.encode(source(1, "first")))
        client._on_message(protocol.encode(playback(7, 2, paused=True)))
        client._on_message(protocol.encode(playback(6, 2, paused=False)))
        assert events == [("source", 1)]

        client._on_message(protocol.encode(source(2, "second")))
        assert events == [("source", 1), ("source", 2), ("playback", 7)]
    finally:
        client.close()


def test_new_server_epoch_accepts_lower_source_revision(qapp) -> None:
    del qapp
    client = RoomClient()
    transport_ready(client)
    joined_room(client)
    sources: list[int] = []
    client.sourceReceived.connect(lambda frame: sources.append(frame["revision"]))
    try:
        awaiting_room(client)
        client._server_epoch = "old-epoch"
        client._peer_id = "peer-host"
        client._handle_room(room_snapshot(5, "old"))
        client._on_disconnected()
        client._handle_welcome(protocol.message(
            protocol.WELCOME,
            peer_id="peer-host",
            server_epoch="new-epoch",
            upload_token="new-upload",
            resume_token="new-resume",
        ))
        client._handle_room(room_snapshot(1, "new"))

        assert sources == [5, 1]
        assert client._source_revision == 1
    finally:
        client.close()
