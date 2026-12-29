"""Финальный критик 1, блок 1: кадры сервера влезают в предел клиента.

Desktop-клиенты (`room_client.py:97-98`) принимают кадр
не длиннее `protocol.MAX_MESSAGE_BYTES` — 64 КиБ — и рвут соединение на
большем. Значит, сервер не вправе строить из допустимых данных кадр
больше этого предела: иначе комната ломается у всех сразу.
"""

from __future__ import annotations

from app import protocol, rooms


def _full_room_of_long_titles(character: str) -> tuple[rooms.Room, dict[str, rooms.Peer]]:
    """Полная комната с полной очередью — тем же путём, что `handle_queue_add`."""
    members = [
        rooms.Peer(
            id=f"{index:032x}",
            name=protocol.clean_peer_name(character * protocol.MAX_NAME_LENGTH),
        )
        for index in range(protocol.MAX_ROOM_MEMBERS)
    ]
    peers = {peer.id: peer for peer in members}
    room = rooms.Room(code="ACD-34F", host_id=members[0].id)
    room.member_ids = [peer.id for peer in members]
    owners = iter(
        peer.id for peer in members for _ in range(protocol.MAX_QUEUE_PER_PEER)
    )
    number = 0
    while len(room.queue) < protocol.MAX_QUEUE_ITEMS:
        number += 1
        room.add_item(
            next(owners),
            protocol.ITEM_LINK,
            protocol.clean_text(character * 500, protocol.MAX_TITLE_LENGTH),
            protocol.clean_url("https://example.com/watch?v=x"),
            protocol.clean_id(f"{number:032x}"),
        )
    return room, peers


def test_full_queue_of_long_titles_still_reaches_the_clients():
    """CF1-7. Ключевое требование: полная очередь с длинными названиями не рвёт комнату.

    Что видят люди: в открытой комнате (теперь её видно в списке сервера
    любому) участники набивают очередь роликами с длинными названиями
    иероглифами или эмодзи — 90 элементов по 200 знаков, ровно в пределах
    протокола. На очередном добавлении у всех пропадает связь, и при каждом
    переподключении снимок ROOM снова рвёт соединение: комнатой нельзя
    пользоваться, пока сервер не перезапустят.

    Причина: предел названия считается в символах (`protocol.clean_text`,
    `server/app/protocol.py:540`, `MAX_TITLE_LENGTH = 200`), а предел кадра
    у клиента — в байтах UTF-8 (`MAX_MESSAGE_BYTES = 64 * 1024`). Эмодзи —
    4 байта, CJK — 3: кадр QUEUE/ROOM доходит до 79–100 КБ.
    `test_protocol_depth.full_room` проверяет только ASCII-названия.
    """
    for character, script in (("字", "CJK"), ("😀", "эмодзи")):
        room, peers = _full_room_of_long_titles(character)
        viewer = room.member_ids[0]
        queue = protocol.message(
            protocol.QUEUE,
            items=room.queue_payload(peers, for_peer=viewer),
            revision=room.queue_revision,
            added=room.queue[-1].id,
            added_request_id=room.queue[-1].request_id,
        )
        snapshot = protocol.message(
            protocol.ROOM, **room.payload(peers, for_peer=viewer)
        )
        for kind, frame in (("QUEUE", queue), ("ROOM", snapshot)):
            size = len(protocol.encode(frame).encode("utf-8"))
            assert size <= protocol.MAX_MESSAGE_BYTES, (
                f"кадр {kind} с названиями ({script}) занимает {size} байт — "
                f"клиент примет не больше {protocol.MAX_MESSAGE_BYTES} и разорвёт связь"
            )
