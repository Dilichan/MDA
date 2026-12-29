"""Финальный критик 2, блок 2: снимок ROOM с источником влезает в предел клиента.

Desktop-клиенты (`room_client.py` — `setMaxAllowedIncomingMessageSize`)
принимают кадр не длиннее `protocol.MAX_MESSAGE_BYTES`
байт UTF-8 и рвут соединение на большем. CF1-7 уменьшил очередь до 50,
но проверял ROOM с пустым источником. Источник — это адрес, длина которого
ограничена в символах (`MAX_URL_LENGTH = 2048`), а символ адреса в кадре
весит до шести байт.

Сервер настоящий (`create_app`, WebSocket aiohttp): ролики ставятся в
очередь и сами становятся источником ровно так, как это делают участники.
"""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

aiohttp = pytest.importorskip("aiohttp", reason="сквозные тесты требуют aiohttp")

from aiohttp.test_utils import TestClient, TestServer  # noqa: E402
from app import protocol  # noqa: E402
from app.main import create_app  # noqa: E402

pytestmark = pytest.mark.asyncio

CHARACTER = "😀"


class _Person:
    """Участник, который, как настоящий клиент, читает свой сокет непрерывно."""

    def __init__(self, socket: Any) -> None:
        self.socket = socket
        self.frames: asyncio.Queue[tuple[int, dict[str, Any]] | None] = asyncio.Queue()
        self.reader = asyncio.ensure_future(self._read())

    async def _read(self) -> None:
        async for message in self.socket:
            if message.type != aiohttp.WSMsgType.TEXT:
                break
            data = protocol.json.loads(message.data)
            await self.frames.put((len(message.data.encode("utf-8")), data))
        await self.frames.put(None)

    async def send(self, kind: str, /, **fields: Any) -> None:
        await self.socket.send_str(protocol.encode(protocol.message(kind, **fields)))

    async def frame(self, *kinds: str, field: str = "") -> tuple[int, dict[str, Any]]:
        """Кадр одного из типов и его размер в байтах UTF-8 — как его меряет клиент."""

        async def wait() -> tuple[int, dict[str, Any]]:
            while True:
                received = await self.frames.get()
                if received is None:
                    raise AssertionError(f"соединение закрылось: {self.socket.close_code}")
                size, data = received
                if data["t"] in kinds and (not field or field in data):
                    return size, data
                if data["t"] == protocol.ERROR:
                    raise AssertionError(f"сервер отказал: {data}")

        return await asyncio.wait_for(wait(), 10)


@pytest.fixture
async def client(tmp_path):
    async with TestClient(TestServer(create_app(
        upload_root=tmp_path / "uploads",
        public_base="https://test.invalid/watch",
        storage_options={"free_reserve_bytes": 1},
    ))) as instance:
        yield instance


async def _person(client, name: str) -> _Person:
    person = _Person(await client.ws_connect("/ws", max_msg_size=0))
    await person.send(protocol.HELLO, version=protocol.PROTOCOL_VERSION, name=name)
    await person.frame(protocol.WELCOME)
    return person


async def test_room_snapshot_with_a_long_link_as_source_fits_the_client_limit(client):
    """CF2-4. Ключевое требование: снимок комнаты с роликом-ссылкой не рвёт возврат в неё.

    Что видят люди: открытая комната видна всем в списке сервера. Аня
    поставила в очередь сезон своих серий (30 личных роликов), остальные —
    ссылки, очередь полная (50 роликов с длинными названиями). Кто-то
    ставит ссылку длиной в предел протокола из управляющих символов
    (`clean_url` их пропускает, а в кадре каждый занимает шесть байт:
    `\\u0001`; эмодзи — четыре), и она становится источником. С этого
    момента Аня после любого обрыва получает снимок ROOM больше 64 КиБ:
    клиент рвёт соединение, переподключается и снова получает тот же
    снимок — вернуться в комнату она не может, пока ссылку не уберут.

    Причина: `MAX_URL_LENGTH = 2048` считается в символах, а управляющие
    символы `clean_url` не отсекает (`server/app/protocol.py:546-586`,
    копия в `src/mediadl/watch/protocol.py`); предел кадра — в байтах.
    Снимок `Room.payload` (`server/app/rooms.py:429-442`) несёт и полную
    очередь (с `request_id` своих роликов), и `source.url`: CF1-7 считал
    худший кадр ~60 КБ с пустым источником, ссылка добавляет до 12 КБ.
    """
    name = CHARACTER * protocol.MAX_NAME_LENGTH
    title = CHARACTER * protocol.MAX_TITLE_LENGTH
    host = await _person(client, name)
    await host.send(protocol.CREATE_ROOM, private=False)
    _size, room = await host.frame(protocol.ROOM)
    code = room["code"]

    members = []
    for _ in range(protocol.MAX_ROOM_MEMBERS - 1):
        person = await _person(client, name)
        await person.send(protocol.JOIN_ROOM, code=code)
        await person.frame(protocol.ROOM)
        members.append(person)
    anya = members[0]

    # Первая ссылка в пустой комнате сразу становится источником
    # (`promote_first_ready`). Управляющий символ JSON пишет шестью байтами
    # (`\u0001`), и `clean_url` его не отсекает: в отличие от названий,
    # ссылка не проходит `clean_text`. Отказ сервера принять такую ссылку —
    # тоже исправление: тогда снимок обязан влезть без неё.
    link = "https://example.com/" + "\x01" * (protocol.MAX_URL_LENGTH - 30)
    await host.send(protocol.QUEUE_ADD, kind=protocol.ITEM_LINK, url=link, title=title)
    await host.frame(protocol.SOURCE, protocol.ERROR)

    # Сезон Ани — личные ролики с номером запроса, как их ставит приложение
    # (`RoomClient.queue_add_personal`).
    for number in range(protocol.MAX_QUEUE_PER_PEER):
        await anya.send(
            protocol.QUEUE_ADD,
            kind=protocol.ITEM_PERSONAL,
            title=title,
            request_id=f"{number + 1:032x}",
        )
        # Своё добавление подтверждает только кадр с номером «added».
        await anya.frame(protocol.QUEUE, field="added")
    # Остаток очереди — ссылки хозяина, пока она не станет полной.
    queued = protocol.MAX_QUEUE_PER_PEER
    while queued < protocol.MAX_QUEUE_ITEMS:
        await host.send(
            protocol.QUEUE_ADD,
            kind=protocol.ITEM_LINK,
            url="https://example.com/watch?v=x",
            title=title,
        )
        _size, confirmed = await host.frame(protocol.QUEUE, field="added")
        queued = len(confirmed["items"])

    # Обрыв и возврат: повторный JOIN — это запрос полного снимка.
    await anya.send(protocol.JOIN_ROOM, code=code)
    size, snapshot = await anya.frame(protocol.ROOM)

    assert len(snapshot["queue"]) == protocol.MAX_QUEUE_ITEMS
    assert size <= protocol.MAX_MESSAGE_BYTES, (
        f"снимок ROOM с источником-ссылкой занимает {size} байт — клиент примет "
        f"не больше {protocol.MAX_MESSAGE_BYTES} и разорвёт связь; так же при "
        "каждом переподключении"
    )
