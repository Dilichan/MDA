"""Финальный критик 1, блок 1: приватная комната и публичный /healthz.

Требование CLAUDE.md («Обнаружение комнат»): приватная комната отсекается
до построения публичного ответа — нельзя выдать её код, имя хозяина, место
или сам факт существования. Проверка смотрит глазами анонимного
наблюдателя: тот сравнивает два ответа /healthz до и после появления чужой
приватной комнаты.
"""

from __future__ import annotations

import asyncio
from collections import namedtuple
from typing import Any

import pytest

aiohttp = pytest.importorskip("aiohttp", reason="сквозные тесты требуют aiohttp")

from aiohttp.test_utils import TestClient, TestServer  # noqa: E402
from app import media_storage, protocol  # noqa: E402
from app.main import create_app  # noqa: E402

pytestmark = pytest.mark.asyncio

# Ключи ответа, по которым анонимный наблюдатель видит устройство сервера.
# server_ms меняется сам по себе и в сравнение не входит.
_OBSERVED = (
    "rooms",
    "peers",
    "temporary_media_bytes",
    "upload_max_bytes",
    "space_total_bytes",
    "space_free_bytes",
    "room_share_bytes",
    "room_limit_bytes",
    "public_rooms",
)


class _Person:
    def __init__(self, socket: Any) -> None:
        self.socket = socket

    async def send(self, kind: str, /, **fields: Any) -> None:
        await self.socket.send_str(protocol.encode(protocol.message(kind, **fields)))

    async def expect(self, kind: str) -> dict[str, Any]:
        async def wait() -> dict[str, Any]:
            while True:
                message = await self.socket.receive()
                if message.type != aiohttp.WSMsgType.TEXT:
                    raise AssertionError(f"соединение закрылось: {message.type}")
                data = protocol.decode(message.data)
                if data["t"] == kind:
                    return data

        return await asyncio.wait_for(wait(), 5)


@pytest.fixture
async def client(tmp_path, monkeypatch):
    # Диск с известными числами: настоящий меняется между двумя ответами.
    disk = namedtuple("DiskUsage", "total used free")
    total, free = 100 * 1024**3, 40 * 1024**3
    monkeypatch.setattr(
        media_storage.shutil, "disk_usage", lambda _path: disk(total, total - free, free)
    )
    async with TestClient(TestServer(create_app(
        upload_root=tmp_path / "uploads",
        public_base="https://test.invalid/watch",
        storage_options={"free_reserve_bytes": 1},
    ))) as instance:
        yield instance


async def _person(client, name: str) -> _Person:
    person = _Person(await client.ws_connect("/ws"))
    await person.send(protocol.HELLO, version=protocol.PROTOCOL_VERSION, name=name)
    await person.expect(protocol.WELCOME)
    return person


async def _observed(client) -> dict[str, Any]:
    payload = await (await client.get("/healthz")).json()
    return {key: payload.get(key) for key in _OBSERVED}


async def test_anonymous_health_does_not_change_when_a_private_room_appears(client):
    """CF1-6. Ключевое требование: появление приватной комнаты не видно в /healthz.

    Что видит посторонний: в списке сервера одна открытая комната «Аня».
    Хозяин VPS или любой, кто знает адрес, раз в минуту спрашивает /healthz.
    Как только кто-то создаёт приватную комнату, у «Ани» «выделено» и
    «доступно» падают вдвое, а `room_share_bytes` — ровно в два раза: число
    всех комнат на сервере читается делением `space_total_bytes` на долю.
    Счётчики `rooms`/`peers` при этом честно прячут комнату — их уже
    подогнали, а квоту нет.

    Причина: `health_handler` (`server/app/main.py:1555-1559`) считает
    `place = storage.space(rooms=registry.room_count)` по всем комнатам
    вместе с приватными и публикует `room_share_bytes` и
    `allocated_bytes`/`available_bytes` каждой открытой комнаты
    (`_public_rooms`, `main.py:1516-1527`) из этой доли. Комментарий
    `main.py:1571-1574` прямо признаёт, что деление учитывает все комнаты.
    """
    host = await _person(client, "Аня")
    await host.send(protocol.CREATE_ROOM, private=False)
    await host.expect(protocol.ROOM)
    before = await _observed(client)
    assert len(before["public_rooms"]) == 1

    secret = await _person(client, "Секретный хозяин")
    await secret.send(protocol.CREATE_ROOM, private=True)
    await secret.expect(protocol.ROOM)
    after = await _observed(client)

    changed = {
        key: (before[key], after[key]) for key in _OBSERVED if before[key] != after[key]
    }
    assert changed == {}, (
        "анонимный /healthz изменился от одного появления приватной комнаты: "
        f"{changed}"
    )
