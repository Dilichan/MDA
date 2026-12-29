"""Образцы кадров комнаты для действующих desktop-клиента и сервера.

Действующий протокол живёт в `src/mediadl/watch/protocol.py` и
`server/app/protocol.py`.

Согласованность копий дополнительно закреплена образцами:
`tests/fixtures/room_frames.json`. Кадры в нём
собраны НАСТОЯЩИМ кодом сервера, а не руками, — самодельный образец проверял
бы только то, что разборщик согласен сам с собой.

Эта проверка следит, что файл не отстал от действующего серверного кода.
"""
from __future__ import annotations

import json
from pathlib import Path

from app import protocol, rooms

FIXTURE = Path(__file__).resolve().parents[2] / "tests" / "fixtures" / "room_frames.json"


def build_frames() -> dict[str, dict]:
    """Собрать кадры тем же кодом, которым сервер их шлёт."""
    host = rooms.Peer(id="a1b2c3d4", name="Хозяин")
    guest = rooms.Peer(id="e5f6a7b8", name="Гость с длинным именем")
    guest.position = 137.25
    guest.paused = False
    guest.download_state = protocol.DOWNLOAD_RUNNING
    guest.download_share = 0.42

    room = rooms.Room(code="ACD-34F", host_id=host.id)
    room.member_ids = [host.id, guest.id]
    peers = {host.id: host, guest.id: guest}
    playing = rooms.Room(code="BCD-45E", host_id=host.id)
    current = playing.add_item(host.id, protocol.ITEM_PERSONAL, "Личное видео")
    # SOURCE includes its exact queue identity; fixture construction must not
    # generate fresh random bytes on every comparison.
    current.id = "c0ffee12"
    current.url = "https://media.example.invalid/current.mp4"
    current.state = protocol.ITEM_READY
    playing.start_source(current)

    return {
        "hello": protocol.message(
            protocol.HELLO, version=protocol.PROTOCOL_VERSION, name="Телефон"
        ),
        "hello_handoff": protocol.message(
            protocol.HELLO,
            version=protocol.PROTOCOL_VERSION,
            name="Телефон",
            resume_token="fedcba9876543210",
            handoff=True,
        ),
        "join_room": protocol.message(protocol.JOIN_ROOM, code="ACD-34F"),
        "leave_room": protocol.message(protocol.LEAVE_ROOM),
        "handoff_prepare": protocol.message(protocol.HANDOFF_PREPARE),
        "handoff_cancel": protocol.message(protocol.HANDOFF_CANCEL),
        "handoff_complete": protocol.message(protocol.HANDOFF_COMPLETE),
        "handoff_ready": protocol.message(protocol.HANDOFF_READY),
        "report_state": protocol.message(
            protocol.REPORT_STATE, position=137.25, paused=False
        ),
        "buffer_needed": protocol.message(protocol.BUFFER_NEEDED, revision=1, intent=3),
        "buffer_override": protocol.message(
            protocol.BUFFER_OVERRIDE, room=playing.code,
            source_revision=playing.source.revision,
            revision=playing.playback.revision, intent=playing.playback.intent,
            start=True,
        ),
        "welcome": protocol.message(
            protocol.WELCOME,
            peer_id=host.id,
            name=host.name,
            server_ms=1788512400000,
            version=protocol.PROTOCOL_VERSION,
            upload_token="0123456789abcdef",
            resume_token="fedcba9876543210",
        ),
        "room": protocol.message(
            protocol.ROOM, **room.payload(peers, for_peer=host.id)
        ),
        "source": protocol.message(
            protocol.SOURCE, **playing.source_payload(),
            playback=playing.playback.payload(),
        ),
        "room_privacy": protocol.message(protocol.ROOM_PRIVACY, private=True),
        "peers_state": protocol.message(
            protocol.PEERS_STATE,
            server_ms=1788512401000,
            peers=[room.peer_state(peer, {guest.id}) for peer in (host, guest)],
        ),
        "peer_joined": protocol.message(
            protocol.PEER_JOINED,
            peer=room.member(guest, {guest.id}),
        ),
        "peer_left": protocol.message(
            protocol.PEER_LEFT, peer_id=guest.id, host=room.host_id, members=1
        ),
        "error_version": protocol.error_message(protocol.ERR_VERSION),
        "error_no_room": protocol.error_message(protocol.ERR_NO_ROOM),
    }


def test_fixture_matches_the_code():
    """Ключевое требование: образцы не отстали от кода.

    Отстанут — клиент будет разбирать кадры, которых сервер больше не шлёт,
    и узнается это только у человека в комнате.
    """
    saved = json.loads(FIXTURE.read_text(encoding="utf-8"))

    assert saved == build_frames(), (
        "образцы кадров разошлись с кодом. Пересобрать:\n"
        "  python -c \"import json,sys; sys.path.insert(0,'server');"
        " from tests.test_room_frames import build_frames, FIXTURE;"
        " FIXTURE.write_text(json.dumps(build_frames(), ensure_ascii=False,"
        " indent=2, sort_keys=True) + chr(10), encoding='utf-8')\""
    )


def test_fixture_covers_every_frame_the_desktop_must_understand():
    """Desktop-клиент обязан разбирать каждое серверное сообщение из договора.

    Список `SERVER_MESSAGES` — договор, а не справка. Забытый в образцах тип
    означал бы, что проверка телефона его не касается вовсе.
    """
    saved = json.loads(FIXTURE.read_text(encoding="utf-8"))
    kinds = {frame["t"] for frame in saved.values()}

    # Эти кадры покрыты отдельными сценариями; общий fixture хранит базовые
    # сообщения комнаты. Исключения перечислены явно, чтобы новый тип кадра
    # не исчез из проверки незаметно.
    later = {protocol.PLAYBACK, protocol.QUEUE, protocol.PONG}

    assert protocol.SERVER_MESSAGES - kinds == later, (
        "в образцах не хватает серверных сообщений: "
        f"{sorted(protocol.SERVER_MESSAGES - kinds - later)}"
    )
