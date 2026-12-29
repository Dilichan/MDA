"""Сервер комнат отвергает слишком глубокую вложенность — своим пределом.

Сервер работает на Linux, а там предел рекурсии Python 3.12 пропускает
JSON с вложенностью до 9997 уровней (на Windows — до 2997). Разбор кадра
глубину не мерил и полагался на интерпретатор: кадр в тысячи уровней от
любого подключившегося проходил `protocol.decode` целиком. Предел нужен
свой, одинаковый на любом Python — и на 3.10 боевого сервера тоже.

Настоящие кадры неглубоки — комната и состояние участников: объект, в нём
список, в списке объекты. Полная комната собирается здесь настоящим кодом
сервера и обязана по-прежнему разбираться.
"""

from __future__ import annotations

import pytest
from app import protocol, rooms

# Глубже любого разумного кадра и в пределах длины кадра (64 КиБ): 200 и
# 2000 пропускает интерпретатор и Windows, и Linux, 3000 и 9000 — Linux.
REJECTED_DEPTHS = (200, 2000, 3000, 9000)

# Запас над самым глубоким настоящим кадром (три уровня).
MARGIN_DEPTH = 16


def deep_frame(depth: int, shape: str) -> str:
    if shape == "список":
        inner = "[" * depth + "0" + "]" * depth
    else:
        inner = '{"a":' * depth + "0" + "}" * depth
    return '{"t":"report_state","position":1,"nested":' + inner + "}"


def full_room() -> dict:
    """Кадр ROOM с полной комнатой и полной очередью — настоящим кодом сервера.

    Имена и названия со скобками и кавычками: это чужие строки, и скобка
    внутри строки не уровень вложенности.
    """
    members = [
        rooms.Peer(id=f"peer{index:04d}", name=f"{{[Гость {index}]}}")
        for index in range(protocol.MAX_ROOM_MEMBERS)
    ]
    peers = {peer.id: peer for peer in members}
    room = rooms.Room(code="ACD-34F", host_id=members[0].id)
    room.member_ids = [peer.id for peer in members]
    title = ('[[[{{{"4K"}}}]]] \\ ' * 20)[: protocol.MAX_TITLE_LENGTH]
    owners = iter(peer.id for peer in members for _ in range(protocol.MAX_QUEUE_PER_PEER))
    while len(room.queue) < protocol.MAX_QUEUE_ITEMS:
        room.add_item(next(owners), protocol.ITEM_LINK, title, url="https://example.com/v")
    return protocol.message(protocol.ROOM, **room.payload(peers, for_peer=members[0].id))


@pytest.mark.parametrize("shape", ["список", "объект"])
@pytest.mark.parametrize("depth", REJECTED_DEPTHS)
def test_the_server_rejects_deep_nesting(depth, shape):
    """Ключевое требование: кадр с вложенностью в сотни уровней — `ProtocolError` на любом Python.

    На сервере (Linux) вложенность 3000 и 9000 проходила разбор. Отказ
    обязан быть тем же, что у приложения на Windows, и не зависеть от
    предела рекурсии интерпретатора.
    """
    raw = deep_frame(depth, shape)
    assert len(raw.encode("utf-8")) <= protocol.MAX_MESSAGE_BYTES, "кадр отвергнут бы по длине"

    with pytest.raises(protocol.ProtocolError):
        protocol.decode(raw.encode("utf-8"))


def test_a_full_room_still_parses():
    """Ключевое требование: полная комната с полной очередью разбирается, как раньше."""
    frame = full_room()
    raw = protocol.encode(frame)
    assert len(raw.encode("utf-8")) <= protocol.MAX_MESSAGE_BYTES

    assert protocol.decode(raw) == frame


@pytest.mark.parametrize("shape", ["список", "объект"])
def test_the_limit_leaves_room_above_real_frames(shape):
    """Ключевое требование: предел с запасом — новое поле со списком не ломает комнаты."""
    parsed = protocol.decode(deep_frame(MARGIN_DEPTH, shape))

    value = parsed["nested"]
    levels = 0
    while isinstance(value, (list, dict)):
        value = value[0] if isinstance(value, list) else value["a"]
        levels += 1
    assert levels == MARGIN_DEPTH
