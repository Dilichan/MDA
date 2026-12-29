"""A playing personal item remains inside its owner's queue quota."""

from __future__ import annotations

import pytest
from app import protocol, rooms

HOST = "a1b2c3d4"
GUEST = "e5f6a7b8"


def _room_with_personal_source(owner: str) -> rooms.Room:
    room = rooms.Room(code="ACD-34F", host_id=HOST)
    room.member_ids = [HOST, GUEST]
    item = room.add_item(owner, protocol.ITEM_PERSONAL, "Текущий")
    item.url = "https://media.example.invalid/current.mp4"
    item.state = protocol.ITEM_READY
    room.start_source(item)
    return room


def _fill(room: rooms.Room, owner: str, count: int) -> None:
    for index in range(count):
        room.add_item(owner, protocol.ITEM_PERSONAL, f"Очередной {index}")


def test_server_room_and_source_frames_identify_the_playing_owner() -> None:
    room = _room_with_personal_source(HOST)
    peers = {
        HOST: rooms.Peer(id=HOST, name="Аня"),
        GUEST: rooms.Peer(id=GUEST, name="Боря"),
    }

    assert room.payload(peers, for_peer=HOST)["source"]["owner"] == HOST
    source_frame = protocol.message(protocol.SOURCE, **room.source_payload())
    assert source_frame["owner"] == HOST
    assert source_frame["revision"] == room.source.revision


def test_server_counts_playing_personal_item_as_one_of_thirty() -> None:
    full = _room_with_personal_source(HOST)
    _fill(full, HOST, 29)

    with pytest.raises(rooms.RoomError) as refusal:
        full.add_item(HOST, protocol.ITEM_PERSONAL, "Тридцать первый")
    assert refusal.value.code == protocol.ERR_QUEUE_FULL

    room = _room_with_personal_source(HOST)
    _fill(room, HOST, 28)
    room.add_item(HOST, protocol.ITEM_PERSONAL, "Тридцатый")
    with pytest.raises(rooms.RoomError):
        room.add_item(HOST, protocol.ITEM_PERSONAL, "Лишний")


def test_foreign_source_does_not_consume_our_slot_and_switch_releases_owners_slot() -> None:
    foreign = _room_with_personal_source(GUEST)
    _fill(foreign, HOST, 29)
    foreign.add_item(HOST, protocol.ITEM_PERSONAL, "Наш тридцатый")

    own = _room_with_personal_source(HOST)
    _fill(own, HOST, 29)
    own.clear_source()
    assert own.source_payload()["owner"] == ""
    own.add_item(HOST, protocol.ITEM_PERSONAL, "Наш тридцатый")
