"""Исправления финального критика 1: доля места при приватных комнатах.

Доля места делится между всеми живыми комнатами — и по ней сервер
принимает ролики. Наружу (анонимному /healthz) её считают только по
видимым открытым комнатам, иначе появление приватной комнаты читается
по падению чисел. Участник же обязан видеть свой настоящий остаток: тот,
который сервер и примет у его загрузки.
"""

from __future__ import annotations

import asyncio
import hashlib
from collections import namedtuple
from typing import Any

import pytest

aiohttp = pytest.importorskip("aiohttp", reason="сквозные тесты требуют aiohttp")

from aiohttp.test_utils import TestClient, TestServer  # noqa: E402
from app import media_storage, protocol  # noqa: E402
from app.main import create_app  # noqa: E402

pytestmark = pytest.mark.asyncio

GIB = 1024**3

# Что видит анонимный наблюдатель. server_ms меняется сам по себе.
_ANONYMOUS = (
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
        self.upload_token = ""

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

    async def queue_personal(self, title: str, name: str) -> str:
        await self.send(protocol.QUEUE_ADD, kind=protocol.ITEM_PERSONAL, title=title, name=name)
        while True:
            state = await self.expect(protocol.QUEUE)
            if "added" in state:
                return str(state["added"])

    @property
    def bearer(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.upload_token}"}


@pytest.fixture
async def client(tmp_path, monkeypatch):
    # Диск с известными числами: настоящий меняется между двумя ответами.
    disk = namedtuple("DiskUsage", "total used free")
    total, free = 100 * GIB, 40 * GIB
    monkeypatch.setattr(
        media_storage.shutil, "disk_usage", lambda _path: disk(total, total - free, free)
    )
    async with TestClient(TestServer(create_app(
        upload_root=tmp_path / "uploads",
        public_base="https://test.invalid/watch",
        # Предел файла выше доли комнаты: отвечает именно доля, а не он.
        storage_options={"free_reserve_bytes": 1, "max_file_bytes": 200 * GIB},
    ))) as instance:
        yield instance


async def _person(client, name: str) -> _Person:
    person = _Person(await client.ws_connect("/ws"))
    await person.send(protocol.HELLO, version=protocol.PROTOCOL_VERSION, name=name)
    welcome = await person.expect(protocol.WELCOME)
    person.upload_token = welcome["upload_token"]
    return person


async def _anonymous(client) -> dict[str, Any]:
    payload = await (await client.get("/healthz")).json()
    return {key: payload.get(key) for key in _ANONYMOUS}


async def test_member_is_promised_only_what_the_server_will_accept_beside_private_rooms(client):
    """Ключевое требование: остаток комнаты участника не больше того, что сервер примет.

    Что видит человек: Аня в открытой комнате; на том же сервере кто-то
    сидит в приватной. Полоса места Ани показывает «доступно» — по нему
    приложение решает, влезет ли её серия и под какой размер её
    пережимать. Если число посчитано по одним видимым комнатам, оно вдвое
    больше настоящей доли: приложение готовит файл, а сервер отвечает
    «может принять не больше …». И при этом анонимный /healthz от
    появления приватной комнаты не меняется ни в одном числе. Где
    правка: `server/app/main.py`, `health_handler` (`_listed_rooms` наружу,
    настоящая доля участнику).
    """
    anya = await _person(client, "Аня")
    await anya.send(protocol.CREATE_ROOM, private=False)
    await anya.expect(protocol.ROOM)
    before = await _anonymous(client)

    secret = await _person(client, "Секретный хозяин")
    await secret.send(protocol.CREATE_ROOM, private=True)
    await secret.expect(protocol.ROOM)
    after = await _anonymous(client)

    item = await anya.queue_personal("Серия", "serial.mp4")
    own = await (await client.get("/healthz", headers=anya.bearer)).json()
    promised = int(own["room_available_bytes"])
    limits = await (await client.get(f"/upload-limit?item={item}", headers=anya.bearer)).json()

    assert promised > 0, "Ане не обещано ни байта при свободном диске"
    assert promised <= int(limits["max_bytes"]), (
        f"Ане обещано {promised} байт, а ответ о месте при загрузке — "
        f"{limits['max_bytes']}: приватная комната не учтена в её доле"
    )
    started = await client.post(
        f"/upload?name=serial.mp4&item={item}",
        data=b"",
        headers={
            **anya.bearer,
            protocol.UPLOAD_LENGTH_HEADER: str(promised),
            protocol.UPLOAD_DIGEST_HEADER: protocol.UPLOAD_DIGEST_PREFIX
            + hashlib.sha256(b"serial").hexdigest(),
        },
    )
    assert started.status == 200, (
        f"сервер не принял загрузку ровно того размера, что обещал: "
        f"{started.status} {await started.text()}"
    )

    changed = {key: (before[key], after[key]) for key in _ANONYMOUS if before[key] != after[key]}
    assert changed == {}, (
        f"анонимный /healthz изменился от одного появления приватной комнаты: {changed}"
    )


async def test_member_sees_the_room_share_the_server_actually_divides_by(client):
    """Ключевое требование: участник видит долю своей комнаты ту же, по которой сервер принимает.

    Найдено при проверке пункта выше. Что видит Аня в открытой комнате,
    пока на сервере есть приватная (диск здесь — 40 ГБ свободных): полоса
    места «Всего 40,0 ГБ», «Доступно в комнате · 20,0 ГБ» и сегмент
    «Временно недоступно на сервере 20,0 ГБ», а на карточке сервера — «на
    комнату 40,0 ГБ» (`watch_controller._storage_of`, `_room_share_text`
    берут долю из этого же ответа). Настоящая доля её комнаты — 20 ГБ: по
    ней сервер считает и предел загрузки, и потолок подготовки
    (`/upload-limit`, поле `ceiling`). Остаток участнику уже
    отдаётся по настоящей доле, а сама доля (`room_share_bytes`) в том же
    ответе осталась посчитанной по одним видимым комнатам. Число комнат
    участник и так узнаёт из своего остатка, поэтому прятать от него долю
    незачем. Где искать: `server/app/main.py`, `health_handler`.
    """
    anya = await _person(client, "Аня")
    await anya.send(protocol.CREATE_ROOM, private=False)
    await anya.expect(protocol.ROOM)
    secret = await _person(client, "Секретный хозяин")
    await secret.send(protocol.CREATE_ROOM, private=True)
    await secret.expect(protocol.ROOM)

    item = await anya.queue_personal("Серия", "serial.mp4")
    own = await (await client.get("/healthz", headers=anya.bearer)).json()
    limits = await (await client.get(f"/upload-limit?item={item}", headers=anya.bearer)).json()

    assert int(own["room_share_bytes"]) == int(limits["ceiling"]), (
        f"Ане показана доля комнаты {own['room_share_bytes']} байт, а сервер делит место "
        f"и готовит её ролики под {limits['ceiling']}: на полосе «Всего» больше, "
        "чем у комнаты есть"
    )
    assert int(own["room_available_bytes"]) <= int(own["room_share_bytes"])
