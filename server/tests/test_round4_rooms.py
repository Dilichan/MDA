"""Сервер комнат на настоящих WebSocket: поломки четвёртого взлома.

Сервер настоящий (aiohttp test client), участники говорят с ним теми же
кадрами, что приложения. Каждая проверка описывает то, что видел человек;
на коде до исправления она падала.
"""

from __future__ import annotations

import pytest

pytest.importorskip("aiohttp", reason="сквозные тесты требуют aiohttp")

from app import protocol

from tests.test_end_to_end import client, connect  # noqa: F401

pytestmark = pytest.mark.asyncio

SOURCE_URL = "https://example.com/fragmented.mp4"


def row_of(frame: dict, peer_id: str) -> dict:
    return next(member for member in frame["members"] if member["id"] == peer_id)


class TestAControlRightBelongsToItsRoom:
    async def test_a_right_granted_in_one_room_does_not_follow_into_another(
        self, connect  # noqa: F811
    ):
        """Ключевое требование: право управления выдаёт хозяин своей комнаты — и только он.

        Сценарий: в комнате Ани Боре дали галочку «управление». Вечер
        кончился, Боря нажимает «Выйти» и вводит код комнаты Веры — своих
        друзей. Приложение Бори выходит и входит по тому же соединению
        (`RoomClient.leave_room` шлёт LEAVE_ROOM, сокет живёт, `join_room`
        шлёт JOIN_ROOM), поэтому для сервера это тот же `Peer`.

        Право живёт на участнике (`Peer.can_control`, rooms.py:82) и ни
        выход (`RoomRegistry.leave`), ни вход (`Room.welcome`, rooms.py:
        259-286 сбрасывает загрузку и ревизию, но не право) его не
        снимают. В комнате Веры Боря с порога значится «управляет»
        (`canControl` в ROOM и PEER_JOINED) и может ставить паузу и
        перематывать фильм всей чужой комнате: сервер пропускает CONTROL по
        праву, которое выдала Аня в другой комнате. Вера этой галочки не
        ставила и узнаёт о ней, когда фильм у всех встал.
        """
        anya = await connect("Аня")
        borya = await connect("Боря")
        anya_room = await anya.create_room()
        await borya.join_room(anya_room)
        await anya.settle()
        await anya.send(protocol.CONTROL_RIGHT, peer=borya.peer_id, allowed=True)
        await anya.settle()

        # Боря выходит из комнаты Ани тем же соединением и входит к Вере.
        await borya.send(protocol.LEAVE_ROOM)
        await borya.settle()
        vera = await connect("Вера")
        vera_room = await vera.create_room()
        await vera.send(protocol.SET_SOURCE, kind=protocol.SOURCE_URL, url=SOURCE_URL)
        await vera.expect(protocol.SOURCE)
        await vera.send(protocol.CONTROL, action=protocol.PLAY, position=0.0)
        await vera.settle()

        await borya.send(protocol.JOIN_ROOM, code=vera_room)
        entered = await borya.expect(protocol.ROOM)
        assert row_of(entered, borya.peer_id)["canControl"] is False, (
            "в комнате Веры Боря с порога «управляет» — галочку ставила Аня в своей комнате"
        )

        # И сервер действительно пускает его команду.
        await borya.send(protocol.CONTROL, action=protocol.PAUSE, position=0.0)
        refusal = await borya.expect(protocol.ERROR)
        assert refusal["code"] == protocol.ERR_NOT_HOST
