"""Сквозная проверка сервера: настоящий WebSocket, три клиента, живой обмен.

Тесты реестра проверяют логику, а эти — что она доезжает до сети: кадры
разбираются, рассылка доходит до всех, чужому не дают управлять чужим
просмотром.

Требуют aiohttp, поэтому пропускаются там, где его нет.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import re
import threading
import time
from dataclasses import replace
from types import SimpleNamespace
from typing import Any
from urllib.parse import urlsplit

import pytest

aiohttp = pytest.importorskip("aiohttp", reason="сквозные тесты требуют aiohttp")

from aiohttp.test_utils import TestClient, TestServer  # noqa: E402
from app import main as server_main  # noqa: E402
from app import media_storage, protocol  # noqa: E402
from app.main import (  # noqa: E402
    ABUSE_KEY,
    MAX_MESSAGES_PER_WINDOW,
    REGISTRY_KEY,
    SOCKETS_KEY,
    STORAGE_KEY,
    TOKENS_KEY,
    UPLOAD_SESSIONS_KEY,
    _background_done,
    _remote_ip,
    broadcast,
    broadcast_queue,
    cleanup_upload_sessions,
    create_app,
    expire_disconnected,
    remove_room_resources,
    send_to,
    state_broadcaster,
    upload_patch_handler,
    upload_total_timeout,
)
from app.rooms import Peer, RoomRegistry  # noqa: E402

pytestmark = pytest.mark.asyncio


class Client:
    """Обёртка над соединением: поздороваться, отправить, дождаться ответа."""

    def __init__(self, socket: Any) -> None:
        self.socket = socket
        self.peer_id = ""
        self.upload_token = ""
        self.resume_token = ""
        self.room_code = ""
        self.ping_sequence = 0
        self.source_revision = 0
        self.playback_revision = 0

    def observe(self, frame: dict[str, Any]) -> None:
        """Keep identity from delivered snapshots, like the real RoomClient."""
        if frame["t"] == protocol.ROOM:
            self.room_code = frame["code"]
            self.source_revision = frame["source"]["revision"]
            self.playback_revision = frame["playback"]["revision"]
        elif frame["t"] == protocol.SOURCE:
            self.source_revision = frame["revision"]
            self.playback_revision = frame["playback"]["revision"]
        elif frame["t"] == protocol.PLAYBACK:
            self.playback_revision = max(self.playback_revision, frame["revision"])

    async def send(self, kind: str, /, **fields: Any) -> None:
        # `kind` только позиционный по той же причине, что и в protocol.message:
        # поле `kind` встречается внутри сообщения о смене источника.
        # Явное поле приватности обязательно: молчаливый public при его
        # потере был бы утечкой. У старых сценариев удобный default остаётся
        # только в этой тестовой обёртке.
        if kind == protocol.CREATE_ROOM and "private" not in fields:
            fields["private"] = False
        if kind == protocol.BUFFER_OVERRIDE:
            fields = {"room": self.room_code, "source_revision": self.source_revision,
                      "revision": self.playback_revision, "start": False, **fields}
        await self.socket.send_str(protocol.encode(protocol.message(kind, **fields)))

    async def send_raw(self, raw: str) -> None:
        await self.socket.send_str(raw)

    async def expect(self, kind: str, *, timeout: float = 5.0) -> dict[str, Any]:
        """Дождаться сообщения нужного типа, пропуская всё остальное."""
        import asyncio

        async def wait() -> dict[str, Any]:
            while True:
                message = await self.socket.receive()
                if message.type != aiohttp.WSMsgType.TEXT:
                    raise AssertionError(f"соединение закрылось: {message.type}")
                data = protocol.decode(message.data)
                self.observe(data)
                if data["t"] == kind:
                    return data

        return await asyncio.wait_for(wait(), timeout)

    async def hello(self, name: str, *, resume_token: str = "") -> dict[str, Any]:
        await self.send(
            protocol.HELLO,
            version=protocol.PROTOCOL_VERSION,
            name=name,
            **({"resume_token": resume_token} if resume_token else {}),
        )
        welcome = await self.expect(protocol.WELCOME)
        self.peer_id = welcome["peer_id"]
        self.upload_token = welcome.get("upload_token", "")
        self.resume_token = welcome.get("resume_token", "")
        return welcome

    async def create_room(self) -> str:
        await self.send(protocol.CREATE_ROOM)
        self.room_code = (await self.expect(protocol.ROOM))["code"]
        return self.room_code

    async def join_room(self, code: str) -> None:
        await self.send(protocol.JOIN_ROOM, code=code)
        await self.expect(protocol.ROOM)
        self.room_code = code

    async def queue_add(self, kind: str, **fields: Any) -> str:
        """Поставить ролик в очередь и узнать выданный ему номер.

        Рассылки очереди идут и без нашего участия — например, когда сервер
        принял чужой файл. Нужен ответ именно на наше добавление.
        """
        await self.send(protocol.QUEUE_ADD, kind=kind, **fields)
        while True:
            state = await self.expect(protocol.QUEUE)
            if "added" in state:
                return str(state["added"])

    async def settle(self) -> None:
        """Дождаться, пока сервер разберёт всё уже отправленное."""
        self.ping_sequence += 1
        sent_at = time.monotonic_ns() // 1_000_000
        await self.send(protocol.PING, seq=self.ping_sequence, t1=sent_at)
        pong = await self.expect(protocol.PONG)
        assert pong["seq"] == self.ping_sequence
        assert pong["t1"] == sent_at


def upload_headers(person: Client, body: bytes) -> dict[str, str]:
    """Заголовки первого шага протокола докачки."""
    return {
        "Authorization": f"Bearer {person.upload_token}",
        protocol.UPLOAD_LENGTH_HEADER: str(len(body)),
        protocol.UPLOAD_DIGEST_HEADER: protocol.UPLOAD_DIGEST_PREFIX
        + hashlib.sha256(body).hexdigest(),
    }


async def resumable_upload(
    client: TestClient,
    person: Client,
    item: str,
    name: str,
    body: bytes,
    *,
    extra_headers: dict[str, str] | None = None,
):
    """Пройти тот же POST → GET → PATCH маршрут, что и приложение."""
    address = f"/upload?name={name}&item={item}"
    headers = {**upload_headers(person, body), **(extra_headers or {})}
    response = await client.post(address, data=b"", headers=headers)
    if response.status != 200:
        return response
    payload = await response.json()
    if payload.get("url"):
        return response

    response = await client.get(
        address, headers={"Authorization": f"Bearer {person.upload_token}"}
    )
    if response.status != 200:
        return response
    payload = await response.json()
    offset = int(payload.get("offset", -1))
    while 0 <= offset < len(body):
        piece = body[offset:offset + protocol.UPLOAD_PIECE_BYTES]
        response = await client.patch(
            address,
            data=piece,
            headers={
                "Authorization": f"Bearer {person.upload_token}",
                protocol.UPLOAD_OFFSET_HEADER: str(offset),
                **(extra_headers or {}),
            },
        )
        if response.status != 200:
            return response
        payload = await response.json()
        if payload.get("url"):
            return response
        offset = int(payload.get("offset", -1))
    return response


@pytest.fixture
async def client(tmp_path, served):  # noqa: ARG001
    """Один клиент на тест: с него открывается сколько угодно соединений.

    Отдельный ``TestClient`` на каждого участника закрывал бы общий сервер
    при первом же выходе, и остальные соединения висели бы до таймаута.
    ``served`` (conftest) отмечает, когда сервер дообработал закрытое
    соединение: тесты обрыва ждут этого события, а не времени.
    """
    async with TestClient(TestServer(create_app(
        upload_root=tmp_path / "uploads",
        public_base="https://test.invalid/watch",
        storage_options={"free_reserve_bytes": 1},
    ))) as instance:
        yield instance


@pytest.fixture
async def connect(client):
    """Фабрика подключений: ``await connect("Аня")``."""
    sockets: list[Any] = []

    async def factory(name: str) -> Client:
        socket = await client.ws_connect("/ws")
        sockets.append(socket)
        wrapper = Client(socket)
        await wrapper.hello(name)
        return wrapper

    yield factory

    for socket in sockets:
        if not socket.closed:
            await socket.close()


class TestHandshake:
    async def test_welcome_carries_identity(self, connect):
        host = await connect("Аня")
        assert host.peer_id
        assert host.upload_token

    async def test_old_client_is_told_to_update(self, client):
        raw = Client(await client.ws_connect("/ws"))

        await raw.send(protocol.HELLO, version=protocol.PROTOCOL_VERSION + 99, name="Старьё")
        answer = await raw.expect(protocol.ERROR)

        assert answer["code"] == protocol.ERR_VERSION

    async def test_invalid_version_never_consumes_a_peer_slot(self, client):
        raw = Client(await client.ws_connect("/ws"))
        await raw.send(protocol.HELLO, version=protocol.PROTOCOL_VERSION + 1)

        answer = await raw.expect(protocol.ERROR)
        await asyncio.wait_for(raw.socket.receive(), 1)

        assert answer["code"] == protocol.ERR_VERSION
        assert client.app[REGISTRY_KEY].peer_count == 0
        assert client.app[ABUSE_KEY].peers_by_ip == {}

    async def test_commands_before_hello_are_refused(self, client):
        """Ключевое требование: без приветствия комнату не создать.

        Иначе клиент неизвестной версии успел бы наделать комнат до того,
        как выяснится, что он говорит на другом протоколе.
        """
        raw = Client(await client.ws_connect("/ws"))

        await raw.send(protocol.CREATE_ROOM)
        answer = await raw.expect(protocol.ERROR)

        assert answer["code"] == protocol.ERR_BAD_MESSAGE

    async def test_garbage_does_not_kill_the_connection(self, connect):
        """Ключевое требование: мусор в кадре не роняет сервер и соединение."""
        host = await connect("Аня")
        await host.send_raw("это не json")
        error = await host.expect(protocol.ERROR)
        assert error["code"] == protocol.ERR_BAD_MESSAGE

        # Соединение живо и продолжает работать.
        await host.send(protocol.CREATE_ROOM)
        room = await host.expect(protocol.ROOM)
        assert room["code"]

    async def test_message_flood_is_rate_limited(self, connect):
        client = await connect("Шумный клиент")

        # HELLO уже занял одно место в окне лимита.
        for index in range(MAX_MESSAGES_PER_WINDOW):
            await client.send(protocol.PING, seq=index + 1, t1=index + 1)

        error = await client.expect(protocol.ERROR)
        assert error["code"] == protocol.ERR_RATE_LIMIT

    async def test_idle_socket_without_hello_is_closed_by_deadline(self, client, monkeypatch):
        monkeypatch.setattr("app.main.HELLO_TIMEOUT_SECONDS", 0.01)
        socket = await client.ws_connect("/ws")

        message = await asyncio.wait_for(socket.receive(), 1)

        assert message.type in {aiohttp.WSMsgType.CLOSE, aiohttp.WSMsgType.CLOSED}
        assert client.app[REGISTRY_KEY].peer_count == 0
        assert client.app[ABUSE_KEY].pending_total == 0

    async def test_pending_per_ip_limit_rejects_excess_socket(self, client, monkeypatch):
        monkeypatch.setattr("app.main.HELLO_TIMEOUT_SECONDS", 2.0)
        monkeypatch.setattr("app.main.MAX_PENDING_SOCKETS_PER_IP", 2)
        sockets = [await client.ws_connect("/ws") for _ in range(2)]
        response = await client.get("/ws")

        assert response.status == 503
        for socket in sockets:
            await socket.close()

    async def test_loopback_proxy_real_ip_is_trusted(self):
        request = SimpleNamespace(
            transport=SimpleNamespace(get_extra_info=lambda _name: ("127.0.0.1", 1234)),
            headers={"X-Real-IP": "203.0.113.77"},
        )

        assert _remote_ip(request) == "203.0.113.77"

    async def test_direct_remote_cannot_spoof_real_ip(self):
        request = SimpleNamespace(
            transport=SimpleNamespace(get_extra_info=lambda _name: ("198.51.100.9", 1234)),
            headers={"X-Real-IP": "203.0.113.77"},
        )

        assert _remote_ip(request) == "198.51.100.9"

    async def test_sequential_legacy_clients_cannot_fill_global_room_pool(
        self, client, monkeypatch
    ):
        monkeypatch.setattr("app.main.MAX_ROOMS_PER_IP", 3)
        for index in range(3):
            old = Client(await client.ws_connect("/ws"))
            await old.hello(f"Старый {index}")
            await old.create_room()
            await old.socket.close()

        blocked = Client(await client.ws_connect("/ws"))
        await blocked.hello("Четвёртый")
        await blocked.send(protocol.CREATE_ROOM)
        error = await blocked.expect(protocol.ERROR)

        assert error["code"] == protocol.ERR_RATE_LIMIT
        assert client.app[REGISTRY_KEY].room_count == 3

    async def test_failed_join_limit_spans_fresh_connections(self, client, monkeypatch):
        monkeypatch.setattr("app.main.MAX_FAILED_JOINS_PER_IP_WINDOW", 2)
        for index in range(2):
            attempt = Client(await client.ws_connect("/ws"))
            await attempt.hello(f"Перебор {index}")
            await attempt.send(protocol.JOIN_ROOM, code="ACD-34F")
            assert (await attempt.expect(protocol.ERROR))["code"] == protocol.ERR_NO_ROOM
            await attempt.socket.close()

        blocked = Client(await client.ws_connect("/ws"))
        await blocked.hello("Перебор снова")
        await blocked.send(protocol.JOIN_ROOM, code="ACD-34F")

        assert (await blocked.expect(protocol.ERROR))["code"] == protocol.ERR_RATE_LIMIT

    async def test_quiet_addresses_are_forgotten_instead_of_piling_up(self):
        """Ключевое требование: словарь адресов не растёт без предела.

        Служба ограничена по памяти и работает неделями. Упёршись в
        предел, она перезапускается — а перезапуск стирает видео всех
        живых комнат. Подсеть IPv6 даёт сколько угодно адресов, каждый из
        которых иначе оставлял бы запись навсегда.
        """
        from app.main import ABUSE_WINDOW_SECONDS, AbuseGuard

        guard = AbuseGuard()
        for index in range(500):
            guard.failed_join_allowed(f"2001:db8::{index:x}", now=1000.0)

        assert len(guard.failed_joins_by_ip) == 500

        # Прошло окно, стучится один-единственный адрес.
        later = 1000.0 + ABUSE_WINDOW_SECONDS + 1
        guard.failed_join_allowed("2001:db8::ffff", now=later)

        assert list(guard.failed_joins_by_ip) == ["2001:db8::ffff"]


class TestRoomFlow:
    async def test_two_clients_meet_in_a_room(self, connect):
        host = await connect("Аня")
        guest = await connect("Боря")

        await host.send(protocol.CREATE_ROOM)
        created = await host.expect(protocol.ROOM)
        code = created["code"]

        await guest.send(protocol.JOIN_ROOM, code=code)
        joined = await guest.expect(protocol.ROOM)

        assert joined["code"] == code
        assert joined["host"] == host.peer_id
        assert {member["name"] for member in joined["members"]} == {"Аня", "Боря"}

        # Хозяин узнаёт о новом участнике.
        announcement = await host.expect(protocol.PEER_JOINED)
        assert announcement["peer"]["name"] == "Боря"

    async def test_source_reaches_everyone(self, connect):
        host = await connect("Аня")
        guest = await connect("Боря")

        await host.send(protocol.CREATE_ROOM)
        code = (await host.expect(protocol.ROOM))["code"]
        await guest.send(protocol.JOIN_ROOM, code=code)
        await guest.expect(protocol.ROOM)

        await host.send(
            protocol.SET_SOURCE,
            kind=protocol.SOURCE_URL,
            url="https://youtu.be/zOhH8cp93lE",
            title="Нас не догонят",
        )

        received = await guest.expect(protocol.SOURCE)
        assert received["url"] == "https://youtu.be/zOhH8cp93lE"
        assert received["title"] == "Нас не догонят"
        assert received["playback"]["paused"] is True

    async def test_source_changes_have_a_separate_heavy_action_limit(self, connect):
        host = await connect("Аня")
        await host.create_room()

        for index in range(8):
            await host.send(
                protocol.SET_SOURCE,
                kind=protocol.SOURCE_URL,
                url=f"https://example.com/video-{index}.mp4",
            )
            await host.expect(protocol.SOURCE)
        await host.send(
            protocol.SET_SOURCE,
            kind=protocol.SOURCE_URL,
            url="https://example.com/too-many.mp4",
        )

        error = await host.expect(protocol.ERROR)
        assert error["code"] == protocol.ERR_RATE_LIMIT

    async def test_next_shares_the_heavy_source_action_limit(self, connect):
        host = await connect("Аня")
        await host.create_room()
        for index in range(8):
            await host.send(
                protocol.SET_SOURCE,
                kind=protocol.SOURCE_URL,
                url=f"https://example.com/video-{index}.mp4",
            )
            await host.expect(protocol.SOURCE)
        await host.queue_add(
            protocol.ITEM_LINK,
            url="https://example.com/queued.mp4",
            title="Следующий",
        )

        await host.send(protocol.NEXT)
        error = await host.expect(protocol.ERROR)

        assert error["code"] == protocol.ERR_RATE_LIMIT

    async def test_play_command_reaches_the_guest(self, connect):
        host = await connect("Аня")
        guest = await connect("Боря")

        await host.send(protocol.CREATE_ROOM)
        code = (await host.expect(protocol.ROOM))["code"]
        await guest.send(protocol.JOIN_ROOM, code=code)
        await guest.expect(protocol.ROOM)

        await host.send(protocol.CONTROL, action=protocol.PLAY, position=61.5)

        command = await guest.expect(protocol.PLAYBACK)
        assert command["action"] == protocol.PLAY
        assert command["position"] == pytest.approx(61.5)
        assert command["paused"] is False
        assert command["at_ms"] > 0

    async def test_seek_while_paused_stays_paused(self, connect):
        host = await connect("Аня")
        guest = await connect("Боря")

        await host.send(protocol.CREATE_ROOM)
        code = (await host.expect(protocol.ROOM))["code"]
        await guest.send(protocol.JOIN_ROOM, code=code)
        await guest.expect(protocol.ROOM)

        await host.send(protocol.CONTROL, action=protocol.SEEK, position=321.5)

        command = await guest.expect(protocol.PLAYBACK)
        assert command["action"] == protocol.SEEK
        assert command["position"] == pytest.approx(321.5)
        assert command["paused"] is True

    async def test_latecomer_gets_current_position(self, connect):
        """Ключевое требование: подключившийся позже попадает в нужное место.

        Иначе третий участник начинал бы фильм с начала, пока хозяин не
        нажмёт что-нибудь ещё.
        """
        host = await connect("Аня")
        await host.send(protocol.CREATE_ROOM)
        code = (await host.expect(protocol.ROOM))["code"]

        await host.send(
            protocol.SET_SOURCE, kind=protocol.SOURCE_URL, url="https://example.com/v.mp4"
        )
        await host.expect(protocol.SOURCE)
        await host.send(protocol.CONTROL, action=protocol.SEEK, position=1234.0)
        await host.expect(protocol.PLAYBACK)

        late = await connect("Витя")
        await late.send(protocol.JOIN_ROOM, code=code)
        room = await late.expect(protocol.ROOM)

        assert room["source"]["url"] == "https://example.com/v.mp4"
        assert room["playback"]["position"] == pytest.approx(1234.0, abs=1.0)

    async def test_the_room_waits_for_the_latecomer(self, connect):
        """Ключевое требование: ради пришедшего просмотр встаёт.

        Ролик смотрят с диска, и у новичка его ещё нет. Не остановившись,
        комната оставила бы ему остаток фильма и никакого начала.
        """
        host = await connect("Аня")
        code = await host.create_room()
        await host.send(
            protocol.SET_SOURCE, kind=protocol.SOURCE_URL, url="https://example.com/v.mp4"
        )
        source = await host.expect(protocol.SOURCE)
        await host.send(protocol.CONTROL, action=protocol.SEEK, position=1234.0)
        seek = await host.expect(protocol.PLAYBACK)
        await host.send(
            protocol.DOWNLOAD_REPORT,
            state=protocol.DOWNLOAD_PLAYABLE,
            share=1.0,
            revision=source["revision"],
            intent=seek["intent"],
        )
        await host.send(protocol.CONTROL, action=protocol.PLAY, position=1234.0)
        await host.expect(protocol.PLAYBACK)
        committed = await host.expect(protocol.PLAYBACK)
        assert committed["paused"] is False

        late = await connect("Витя")
        await late.send(protocol.JOIN_ROOM, code=code)
        room = await late.expect(protocol.ROOM)

        assert room["playback"]["paused"] is True
        stop = await host.expect(protocol.PLAYBACK)
        assert stop["action"] == protocol.PAUSE
        assert stop["paused"] is True
        assert stop["position"] == pytest.approx(1234.0, abs=1.0)

    async def test_the_returning_participant_is_awaited_again(self, connect):
        """Ключевое требование: вернувшийся считается новым.

        Он вышел готовым, но копию с собой не унёс. Оставь ему прежний
        «готов» — и комната начнёт смотреть, пока он качает.
        """
        host = await connect("Аня")
        guest = await connect("Боря")
        code = await host.create_room()
        await guest.join_room(code)
        await guest.send(protocol.DOWNLOAD_REPORT, state=protocol.DOWNLOAD_READY, share=1.0)
        state = await host.expect(protocol.PEERS_STATE)
        theirs = next(item for item in state["peers"] if item["name"] == "Боря")
        assert theirs["download"] == protocol.DOWNLOAD_READY

        await guest.send(protocol.LEAVE_ROOM)
        await host.expect(protocol.PEER_LEFT)
        await guest.join_room(code)

        joined = await host.expect(protocol.PEER_JOINED)
        assert joined["peer"]["download"] == protocol.DOWNLOAD_IDLE
        assert joined["peer"]["downloadShare"] == -1.0


class TestTheFirstReadyClipNeedsNoStartButton:
    """Первый готовый ролик сервер раздаёт сам, но не начинает смотреть.

    Пользователь ставит ролик в пустую комнату один раз. После готовности
    каждый участник получает ``SOURCE`` и начинает локальную загрузку;
    отдельного ``NEXT``/«Старт» между этими действиями нет. При этом
    ``paused`` остаётся истинным: «Играть» — отдельное решение комнаты.
    """

    @staticmethod
    async def room_of(connect):
        host = await connect("Аня")
        guest = await connect("Боря")
        code = await host.create_room()
        await guest.join_room(code)
        await host.expect(protocol.PEER_JOINED)
        return host, guest

    async def test_a_link_immediately_becomes_the_paused_source(self, client, connect):
        """Ссылка готова сразу: оба участника получают её без «Старт»."""
        host, guest = await self.room_of(connect)

        await host.queue_add(
            protocol.ITEM_LINK,
            url="https://example.com/first.mp4",
            title="Первый",
            request_id="a" * 32,
        )

        source = await guest.expect(protocol.SOURCE)
        room = client.app[REGISTRY_KEY].room_of(
            client.app[REGISTRY_KEY].peer(host.peer_id)
        )
        assert source["url"] == "https://example.com/first.mp4"
        assert source["playback"]["paused"] is True
        assert room is not None and room.playback.paused is True
        assert room.queue == []

    async def test_retrying_the_add_request_does_not_queue_the_source_again(
        self, client, connect
    ):
        """Потерянный ответ QUEUE_ADD нельзя превращать в второй ролик.

        Автоматическое извлечение первого элемента из очереди сокращает
        окно идемпотентности до нуля, если сервер помнит request_id только
        внутри очереди. Реальный клиент после обрыва повторяет тот же
        запрос — и не должен увидеть дубль за уже текущим роликом.
        """
        host, guest = await self.room_of(connect)
        fields = {
            "url": "https://example.com/once.mp4",
            "title": "Один раз",
            "request_id": "b" * 32,
        }

        first_id = await host.queue_add(protocol.ITEM_LINK, **fields)
        await guest.expect(protocol.SOURCE)
        repeated_id = await host.queue_add(protocol.ITEM_LINK, **fields)

        room = client.app[REGISTRY_KEY].room_of(
            client.app[REGISTRY_KEY].peer(host.peer_id)
        )
        assert repeated_id == first_id
        assert room is not None and room.source.url == fields["url"]
        assert room.queue == []

    async def test_a_later_ready_clip_waits_behind_the_current_one(
        self, client, connect
    ):
        """Автопереход касается только пустой комнаты, не всей очереди."""
        host, guest = await self.room_of(connect)
        first = "https://example.com/current.mp4"
        second = "https://example.com/later.mp4"

        await host.queue_add(protocol.ITEM_LINK, url=first, title="Сейчас")
        await guest.expect(protocol.SOURCE)
        second_id = await host.queue_add(protocol.ITEM_LINK, url=second, title="Потом")

        room = client.app[REGISTRY_KEY].room_of(
            client.app[REGISTRY_KEY].peer(host.peer_id)
        )
        assert room is not None and room.source.url == first
        assert [(item.id, item.url) for item in room.queue] == [(second_id, second)]


class TestPermissionsOverTheWire:
    async def test_guest_cannot_control_playback(self, connect):
        """Ключевое требование: управляет только хозяин."""
        host = await connect("Аня")
        guest = await connect("Боря")

        await host.send(protocol.CREATE_ROOM)
        code = (await host.expect(protocol.ROOM))["code"]
        await guest.send(protocol.JOIN_ROOM, code=code)
        await guest.expect(protocol.ROOM)

        await guest.send(protocol.CONTROL, action=protocol.PAUSE, position=10.0)
        error = await guest.expect(protocol.ERROR)
        assert error["code"] == protocol.ERR_NOT_HOST

    async def test_dangerous_url_is_refused(self, connect):
        """Ссылка приходит от другого человека: `file:` открыл бы ваш диск."""
        host = await connect("Аня")
        await host.send(protocol.CREATE_ROOM)
        await host.expect(protocol.ROOM)

        await host.send(
            protocol.SET_SOURCE, kind=protocol.SOURCE_URL, url="file:///C:/Windows/win.ini"
        )
        error = await host.expect(protocol.ERROR)
        assert error["code"] == protocol.ERR_BAD_MESSAGE

    async def test_wrong_code_is_refused(self, connect):
        guest = await connect("Боря")
        await guest.send(protocol.JOIN_ROOM, code="ACD-34F")
        error = await guest.expect(protocol.ERROR)
        assert error["code"] == protocol.ERR_NO_ROOM


class TestWaitingForEveryone:
    """Ролик смотрят с диска, поэтому комната ждёт, пока все его скачают.

    Доля каждого видна каждому: иначе ожидание неотличимо от зависания и
    непонятно, кого именно ждут.
    """

    async def test_download_progress_reaches_everyone(self, connect):
        host = await connect("Аня")
        guest = await connect("Боря")
        code = await host.create_room()
        await guest.join_room(code)

        await guest.send(
            protocol.DOWNLOAD_REPORT, state=protocol.DOWNLOAD_RUNNING, share=0.35
        )
        state = await host.expect(protocol.PEERS_STATE)

        theirs = next(item for item in state["peers"] if item["name"] == "Боря")
        assert theirs["download"] == protocol.DOWNLOAD_RUNNING
        assert theirs["downloadShare"] == pytest.approx(0.35)

    async def test_ready_is_always_a_full_share(self, connect):
        """Иначе полоса замирала бы на 99 % у уже готового участника."""
        host = await connect("Аня")
        code = await host.create_room()
        assert code

        await host.send(protocol.DOWNLOAD_REPORT, state=protocol.DOWNLOAD_READY, share=0.4)
        state = await host.expect(protocol.PEERS_STATE)

        assert state["peers"][0]["downloadShare"] == pytest.approx(1.0)

    async def test_new_clip_makes_everyone_download_again(self, connect):
        """Без сброса готовыми считались бы те, кто скачал прежний ролик."""
        host = await connect("Аня")
        code = await host.create_room()
        assert code
        await host.send(protocol.DOWNLOAD_REPORT, state=protocol.DOWNLOAD_READY, share=1.0)
        await host.expect(protocol.PEERS_STATE)

        await host.send(
            protocol.SET_SOURCE, kind=protocol.SOURCE_URL, url="https://example.com/v.mp4"
        )
        source = await host.expect(protocol.SOURCE)
        await host.send(
            protocol.DOWNLOAD_REPORT,
            state=protocol.DOWNLOAD_RUNNING,
            share=0.1,
            revision=source["revision"],
        )
        state = await host.expect(protocol.PEERS_STATE)

        assert state["peers"][0]["download"] == protocol.DOWNLOAD_RUNNING

    async def test_silent_participant_is_awaited_not_assumed_ready(self, connect):
        """Ключевое требование: молчащего ждут, а не считают готовым.

        Прежде молчание означало «приложение старой версии, скачивать ему
        нечего». Совместимости больше нет: разошедшийся клиент не пройдёт
        рукопожатие, а молчание в комнате — это участник, который ещё не
        начал качать. Считать его готовым значило бы запустить просмотр,
        пока у него не скачано ни байта.
        """
        host = await connect("Аня")
        guest = await connect("Боря")
        code = await host.create_room()
        await guest.join_room(code)

        await host.send(protocol.DOWNLOAD_REPORT, state=protocol.DOWNLOAD_RUNNING, share=0.1)
        state = await host.expect(protocol.PEERS_STATE)

        theirs = next(item for item in state["peers"] if item["name"] == "Боря")
        assert theirs["download"] == protocol.DOWNLOAD_IDLE
        assert theirs["downloadShare"] == -1.0

    async def test_garbage_state_becomes_idle_instead_of_breaking(self, connect):
        host = await connect("Аня")
        code = await host.create_room()
        assert code

        await host.send(protocol.DOWNLOAD_REPORT, state="улетел", share="скоро")
        state = await host.expect(protocol.PEERS_STATE)

        assert state["peers"][0]["download"] == protocol.DOWNLOAD_IDLE
        assert state["peers"][0]["downloadShare"] == -1.0

    async def test_late_report_about_the_previous_clip_is_ignored(self, connect):
        """Доклад, разминувшийся со сменой ролика, не делает участника готовым.

        Иначе «готов» прежнего ролика выглядел бы готовностью нового, и
        хозяин запустил бы просмотр раньше времени.
        """
        host = await connect("Аня")
        guest = await connect("Боря")
        code = await host.create_room()
        await guest.join_room(code)

        await host.send(
            protocol.SET_SOURCE, kind=protocol.SOURCE_URL, url="https://example.com/1.mp4"
        )
        await host.expect(protocol.SOURCE)
        await host.send(
            protocol.SET_SOURCE, kind=protocol.SOURCE_URL, url="https://example.com/2.mp4"
        )
        current = int((await host.expect(protocol.SOURCE))["revision"])

        # «Готов» о прежнем ролике пришёл уже после смены источника.
        await host.send(
            protocol.DOWNLOAD_REPORT,
            state=protocol.DOWNLOAD_READY, share=1.0, revision=current - 1,
        )
        await host.settle()
        await guest.send(
            protocol.DOWNLOAD_REPORT,
            state=protocol.DOWNLOAD_RUNNING, share=0.5, revision=current,
        )

        # Фоновая сводка могла уйти и до докладов — ждём ту, где Боря уже
        # качает: она отправлена заведомо после обоих докладов.
        while True:
            state = await guest.expect(protocol.PEERS_STATE)
            theirs = next(item for item in state["peers"] if item["name"] == "Боря")
            if theirs["download"] == protocol.DOWNLOAD_RUNNING:
                break

        hosts_row = next(item for item in state["peers"] if item["name"] == "Аня")
        assert hosts_row["download"] == protocol.DOWNLOAD_IDLE


class TestFragmentBufferBarrier:
    """Гонки барьера протокола 13 на настоящих WebSocket."""

    @staticmethod
    async def room_with_source(connect):
        host = await connect("Аня")
        guest = await connect("Боря")
        code = await host.create_room()
        await guest.join_room(code)
        await host.settle()
        await host.send(
            protocol.SET_SOURCE,
            kind=protocol.SOURCE_URL,
            url="https://example.com/fragmented.mp4",
        )
        source = await host.expect(protocol.SOURCE)
        await guest.expect(protocol.SOURCE)
        return host, guest, source

    @staticmethod
    def count_commits(monkeypatch):
        original = server_main.broadcast
        committed: list[dict[str, Any]] = []

        async def observed(app, room, payload, **kwargs):
            if (
                payload.get("t") == protocol.PLAYBACK
                and payload.get("action") == protocol.PLAY
                and payload.get("by") == ""
            ):
                committed.append(payload.copy())
            return await original(app, room, payload, **kwargs)

        monkeypatch.setattr(server_main, "broadcast", observed)
        return committed

    async def test_stale_intent_cannot_commit_and_current_reports_commit_exactly_once(
        self, client, connect, monkeypatch
    ):
        host, guest, source = await self.room_with_source(connect)
        revision = source["revision"]
        initial_intent = source["playback"]["intent"]
        for person in (host, guest):
            await person.send(
                protocol.DOWNLOAD_REPORT,
                state=protocol.DOWNLOAD_PLAYABLE,
                share=0.25,
                revision=revision,
                bytes=1_000,
                total=4_000,
                speed=500,
                intent=initial_intent,
            )
        await host.settle()
        await host.send(protocol.CONTROL, action=protocol.PLAY, position=0.0)
        await host.settle()

        committed = self.count_commits(monkeypatch)
        await host.send(protocol.CONTROL, action=protocol.SEEK, position=42.0)
        await host.settle()
        room = client.app[REGISTRY_KEY].room_of(client.app[REGISTRY_KEY].peer(host.peer_id))
        assert room is not None
        current_intent = room.playback.intent
        assert current_intent == initial_intent + 1
        assert room.playback.pending is True
        assert room.playback.auto_resume is True

        await host.send(
            protocol.DOWNLOAD_REPORT,
            state=protocol.DOWNLOAD_PLAYABLE,
            share=0.5,
            revision=revision,
            bytes=2_000,
            total=4_000,
            speed=600,
            intent=initial_intent,
        )
        await guest.send(
            protocol.DOWNLOAD_REPORT,
            state=protocol.DOWNLOAD_PLAYABLE,
            share=0.5,
            revision=revision,
            bytes=2_000,
            total=4_000,
            speed=600,
            intent=current_intent,
        )
        await host.settle()

        assert committed == []
        assert room.playback.pending is True
        host_peer = client.app[REGISTRY_KEY].peer(host.peer_id)
        assert host_peer is not None
        assert host_peer.download_bytes == 2_000
        assert host_peer.download_total == 4_000
        assert host_peer.download_speed == 600
        assert host_peer.buffer_intent == initial_intent

        report = {
            "state": protocol.DOWNLOAD_PLAYABLE,
            "share": 0.75,
            "revision": revision,
            "bytes": 3_000,
            "total": 4_000,
            "speed": 700,
            "intent": current_intent,
        }
        await host.send(protocol.DOWNLOAD_REPORT, **report)
        await host.settle()
        await host.send(protocol.DOWNLOAD_REPORT, **report)
        await host.settle()

        assert len(committed) == 1
        assert committed[0]["position"] == pytest.approx(42.0)
        assert committed[0]["pending"] is False
        assert committed[0]["paused"] is False
        assert room.playback.pending is False

    async def test_pause_cancels_auto_resume_but_play_reuses_the_ready_barrier(
        self, client, connect, monkeypatch
    ):
        host, guest, source = await self.room_with_source(connect)
        revision = source["revision"]
        intent = source["playback"]["intent"]
        committed = self.count_commits(monkeypatch)

        await host.send(protocol.CONTROL, action=protocol.PLAY, position=0.0)
        await host.send(protocol.CONTROL, action=protocol.PAUSE, position=0.0)
        for person in (host, guest):
            await person.send(
                protocol.DOWNLOAD_REPORT,
                state=protocol.DOWNLOAD_PLAYABLE,
                share=0.5,
                revision=revision,
                intent=intent,
            )
        await host.settle()

        room = client.app[REGISTRY_KEY].room_of(client.app[REGISTRY_KEY].peer(host.peer_id))
        assert room is not None
        assert room.playback.pending is True
        assert room.playback.auto_resume is False
        assert room.playback.paused is True
        assert committed == []

        await host.send(protocol.CONTROL, action=protocol.PLAY, position=999.0)
        await host.settle()

        assert len(committed) == 1
        assert committed[0]["position"] == pytest.approx(0.0)
        assert room.playback.pending is False

    @staticmethod
    async def started_then_paused(client, host, guest, source):
        """Оба готовы, комната запущена барьером и поставлена на паузу."""
        for person in (host, guest):
            await person.send(
                protocol.DOWNLOAD_REPORT,
                state=protocol.DOWNLOAD_PLAYABLE,
                share=0.5,
                revision=source["revision"],
                intent=source["playback"]["intent"],
            )
            await person.settle()
        await host.send(protocol.CONTROL, action=protocol.PLAY, position=0.0)
        await host.settle()
        await host.send(protocol.CONTROL, action=protocol.PAUSE, position=10.0)
        await host.settle()
        room = client.app[REGISTRY_KEY].room_of(client.app[REGISTRY_KEY].peer(host.peer_id))
        assert room is not None
        assert room.playback.pending is False
        assert room.playback.paused is True
        return room

    async def test_play_holds_for_someone_who_came_while_the_room_stood(
        self, client, connect, monkeypatch
    ):
        """Ключевое требование: пришедший на паузу не пропускается запуском.

        Вера пришла, пока комната стояла, — барьера тогда не было, ждать было
        нечего. Раньше хозяйский «играть» запускал комнату сразу, и Вера
        догоняла уже идущий ролик без единого скачанного окна.
        """
        host, guest, source = await self.room_with_source(connect)
        room = await self.started_then_paused(client, host, guest, source)
        late = await connect("Вера")
        await late.join_room(host.room_code)
        await late.settle()
        await host.settle()
        committed = self.count_commits(monkeypatch)

        await host.send(protocol.CONTROL, action=protocol.PLAY, position=10.0)
        await host.settle()

        assert committed == [], "запустили, не дождавшись Веры"
        assert room.playback.pending is True
        assert room.playback.auto_resume is True
        assert room.playback.paused is True
        held = room.playback.intent
        assert held == source["playback"]["intent"] + 1

        for person in (host, guest, late):
            await person.send(
                protocol.DOWNLOAD_REPORT,
                state=protocol.DOWNLOAD_PLAYABLE,
                share=0.5,
                revision=source["revision"],
                intent=held,
            )
            await person.settle()
        await host.settle()

        assert len(committed) == 1
        assert committed[0]["position"] == pytest.approx(10.0)
        assert room.playback.pending is False

    async def test_play_after_pause_is_immediate_when_everyone_is_ready(
        self, client, connect, monkeypatch
    ):
        """Все готовы — «играть» после паузы не ждёт лишнего круга докладов."""
        host, guest, source = await self.room_with_source(connect)
        room = await self.started_then_paused(client, host, guest, source)
        intent = room.playback.intent
        committed = self.count_commits(monkeypatch)

        await host.send(protocol.CONTROL, action=protocol.PLAY, position=10.0)
        await host.settle()

        assert room.playback.pending is False
        assert room.playback.paused is False
        assert room.playback.intent == intent, "лишний барьер без неготовых"
        assert committed == []

    async def test_explicit_leave_releases_waiter_and_commits_barrier_once(
        self, client, connect, monkeypatch
    ):
        host, guest, source = await self.room_with_source(connect)
        committed = self.count_commits(monkeypatch)
        await host.send(protocol.CONTROL, action=protocol.PLAY, position=0.0)
        await host.send(
            protocol.DOWNLOAD_REPORT,
            state=protocol.DOWNLOAD_PLAYABLE,
            share=0.5,
            revision=source["revision"],
            intent=source["playback"]["intent"],
        )
        await host.settle()
        assert committed == []

        await guest.send(protocol.LEAVE_ROOM)
        await guest.settle()
        await host.settle()

        room = client.app[REGISTRY_KEY].room_of(client.app[REGISTRY_KEY].peer(host.peer_id))
        assert room is not None
        assert room.member_ids == [host.peer_id]
        assert room.playback.pending is False
        assert len(committed) == 1

    async def test_disconnect_keeps_the_waiter_and_return_commits_once(
        self, client, connect, served, monkeypatch
    ):
        """Ключевое требование (15.10.2026): обрыв ждущего барьер не отпускает.

        Раньше обрыв Бори посреди запуска отпускал барьер: комната уходила
        смотреть без него, а он возвращался в идущий ролик и догонял его
        перемоткой. Владелец решил иначе: место Бори держится, комната ждёт
        его, а вернувшись, он докладывает окно — и запуск уходит ровно один
        раз, без повторов от повторного JOIN и повторного доклада.
        """
        host, guest, source = await self.room_with_source(connect)
        committed = self.count_commits(monkeypatch)
        old_id, token, code = guest.peer_id, guest.resume_token, guest.room_code
        intent = source["playback"]["intent"]
        await host.send(protocol.CONTROL, action=protocol.PLAY, position=0.0)
        await host.send(
            protocol.DOWNLOAD_REPORT,
            state=protocol.DOWNLOAD_PLAYABLE,
            share=0.5,
            revision=source["revision"],
            intent=intent,
        )
        await host.settle()
        assert committed == []

        finished = served.finished
        await guest.socket.close()
        await served.until(finished + 1)
        await host.settle()

        registry = client.app[REGISTRY_KEY]
        room = registry.room_of(registry.peer(host.peer_id))
        assert room is not None
        assert committed == [], "обрыв Бори отпустил барьер: комната пошла без него"
        assert room.playback.pending is True
        assert room.playback.auto_resume is True
        assert room.playback.intent == intent
        assert {peer.id for peer in room.waiting_for_buffer(registry.peers_of(room))} == {
            old_id
        }

        socket = await client.ws_connect("/ws")
        returning = Client(socket)
        try:
            await returning.hello("Боря", resume_token=token)
            restored = await returning.expect(protocol.ROOM)
            await returning.send(protocol.JOIN_ROOM, code=code)
            restored = await returning.expect(protocol.ROOM)
            await returning.settle()
            await host.settle()

            assert returning.peer_id == old_id
            assert restored["playback"]["pending"] is True
            assert restored["playback"]["paused"] is True
            assert committed == [], "вернувшийся без окна запустил комнату"

            ready = {
                "state": protocol.DOWNLOAD_PLAYABLE,
                "share": 0.5,
                "revision": source["revision"],
                "intent": restored["playback"]["intent"],
            }
            await returning.send(protocol.DOWNLOAD_REPORT, **ready)
            await returning.settle()
            await host.settle()

            assert len(committed) == 1
            assert committed[0]["position"] == pytest.approx(0.0)
            assert committed[0]["paused"] is False
            assert room.playback.pending is False

            await returning.send(protocol.DOWNLOAD_REPORT, **ready)
            await returning.send(protocol.JOIN_ROOM, code=code)
            await returning.expect(protocol.ROOM)
            await returning.settle()
            await host.settle()
            assert len(committed) == 1, "повторный доклад или JOIN запустил комнату снова"
        finally:
            await socket.close()

    async def test_only_host_can_override_and_next_seek_forgets_the_override(
        self, client, connect, monkeypatch
    ):
        host, guest, source = await self.room_with_source(connect)
        intent = source["playback"]["intent"]
        committed = self.count_commits(monkeypatch)
        await host.send(protocol.CONTROL, action=protocol.PLAY, position=0.0)
        await host.settle()
        await guest.settle()
        await guest.send(protocol.BUFFER_OVERRIDE, intent=intent)
        error = await guest.expect(protocol.ERROR)
        assert error["code"] == protocol.ERR_NOT_HOST

        await host.send(protocol.BUFFER_OVERRIDE, intent=intent)
        await host.settle()
        room = client.app[REGISTRY_KEY].room_of(client.app[REGISTRY_KEY].peer(host.peer_id))
        assert room is not None
        assert len(committed) == 1
        assert room.playback.pending is False
        assert room.buffer_skipped == {host.peer_id, guest.peer_id}

        await host.send(protocol.CONTROL, action=protocol.SEEK, position=55.0)
        await host.settle()

        assert room.playback.pending is True
        assert room.buffer_skipped == set()
        assert {peer.id for peer in room.waiting_for_buffer(client.app[REGISTRY_KEY].peers_of(room))} == {
            host.peer_id,
            guest.peer_id,
        }


class TestFragmentBarrierBreaks:
    """Барьер протокола 13: поломки, найденные первым взломом."""

    async def test_start_anyway_in_a_paused_room_starts_without_the_newcomer(
        self, client, connect
    ):
        """Ключевое требование: «Начать не дожидаясь» запускает стоящую комнату.

        Сценарий: комната смотрела и стоит на паузе, барьера нет. Входит
        Вера, её окна ещё нет. Хозяин жмёт «Начать не дожидаясь» — приложение
        шлёт BUFFER_OVERRIDE и сразу «играть» (`WatchController.startAnyway`:
        `buffer_override()`, затем `togglePlayback()`). Сервер отбрасывает
        «не ждать», потому что барьера ещё нет (`handle_buffer_override`:
        `if not room.playback.pending: return`), а «играть» тут же открывает
        барьер ради Веры (`hold_start`). Комната стоит и ждёт ровно того,
        кого хозяин велел не ждать, а у хозяина кнопки больше нет: приложение
        запомнило «не ждём» до конца ролика.
        """
        host, guest, source = await TestFragmentBufferBarrier.room_with_source(connect)
        room = await TestFragmentBufferBarrier.started_then_paused(
            client, host, guest, source
        )
        late = await connect("Вера")
        await late.join_room(host.room_code)
        await late.settle()
        await host.settle()
        assert room.playback.pending is False, "исходно барьера нет: комната стоит"

        await host.send(protocol.BUFFER_OVERRIDE, intent=room.playback.intent)
        await host.send(protocol.CONTROL, action=protocol.PLAY, position=10.0)
        await host.settle()

        assert room.playback.paused is False, (
            "хозяин велел не ждать Веру, а комната стоит и ждёт её окна"
        )
        assert room.playback.pending is False

    async def test_pause_crossing_a_seek_does_not_move_a_prepared_barrier(
        self, client, connect, monkeypatch
    ):
        """Ключевое требование: позиция барьера не меняется без нового номера.

        Сценарий: хозяин перематывает на 30-ю минуту, и одновременно Боря
        (у него есть право управления) жмёт паузу — его плеер ещё на 10-й
        минуте, команда перемотки до него не дошла. Сервер принимает SEEK
        (барьер N у 1800 с), затем PAUSE: `handle_control` переписывает
        позицию на 600 с, а номер барьера оставляет прежним. Готовность окна
        у 1800 с, доложенная с номером N, засчитывается барьеру у 600 с, и
        «играть» запускает комнату там, где у Бори окна нет. Для «играть»
        это уже исправлено («позицию барьера держит сервер»), для паузы — нет.
        """
        host, guest, source = await TestFragmentBufferBarrier.room_with_source(connect)
        registry = client.app[REGISTRY_KEY]
        room = registry.room_of(registry.peer(host.peer_id))
        assert room is not None
        await host.send(protocol.CONTROL_RIGHT, peer=guest.peer_id, allowed=True)
        await host.settle()
        # У хозяина весь файл, Боря качает фрагментами.
        await host.send(
            protocol.DOWNLOAD_REPORT, state=protocol.DOWNLOAD_READY, share=1.0,
            revision=source["revision"], intent=source["playback"]["intent"],
        )
        await host.settle()
        await host.send(protocol.CONTROL, action=protocol.SEEK, position=1800.0)
        await host.settle()
        seek_intent = room.playback.intent
        committed = TestFragmentBufferBarrier.count_commits(monkeypatch)

        # Пауза Бори пересекается с перемоткой: его плеер ещё на 600 с.
        await guest.send(protocol.CONTROL, action=protocol.PAUSE, position=600.0)
        # Окно у 1800 с готово: доклад с номером перемотки.
        await guest.send(
            protocol.DOWNLOAD_REPORT, state=protocol.DOWNLOAD_PLAYABLE, share=0.1,
            revision=source["revision"], intent=seek_intent,
            bytes=8 * 1024 * 1024, total=4_000_000_000, speed=2_000_000,
        )
        await guest.settle()
        await host.send(protocol.CONTROL, action=protocol.PLAY, position=1800.0)
        await host.settle()

        started_elsewhere = [
            frame for frame in committed
            if frame["intent"] == seek_intent
            and frame["position"] != pytest.approx(1800.0, abs=1.0)
        ]
        assert started_elsewhere == [], (
            "готовность окна у 1800 с запустила комнату на "
            f"{started_elsewhere[0]['position']} с под тем же номером барьера"
            if started_elsewhere else ""
        )


    @staticmethod
    def watch_members(monkeypatch) -> list[dict[str, bool]]:
        """Разосланные сводки: кого из участников ждёт комната."""
        original = server_main.broadcast
        seen: list[dict[str, bool]] = []

        async def observed(app, room, payload, **kwargs):
            if payload.get("t") == protocol.PEERS_STATE:
                seen.append({peer["id"]: peer["awaited"] for peer in payload["peers"]})
            return await original(app, room, payload, **kwargs)

        monkeypatch.setattr(server_main, "broadcast", observed)
        return seen

    async def test_the_members_say_whom_the_barrier_awaits(self, connect, monkeypatch):
        """Ключевое требование: кого ждёт барьер, приложение узнаёт из кадра.

        Приложение угадывало ожидание само и расходилось с барьером: после
        «Начать не дожидаясь» и перемотки сервер снова ждал Борю, а хозяин
        его не видел и сдвинуть комнату не мог.
        """
        host, guest, source = await TestFragmentBufferBarrier.room_with_source(connect)
        seen = self.watch_members(monkeypatch)
        await host.send(
            protocol.DOWNLOAD_REPORT, state=protocol.DOWNLOAD_READY, share=1.0,
            revision=source["revision"], intent=source["playback"]["intent"],
        )
        await host.settle()
        assert seen[-1] == {host.peer_id: False, guest.peer_id: True}

        await host.send(protocol.BUFFER_OVERRIDE, intent=source["playback"]["intent"])
        await host.settle()
        assert seen[-1][guest.peer_id] is False, "пропущенного всё ещё ждут"

        await host.send(protocol.CONTROL, action=protocol.SEEK, position=600.0)
        await host.settle()
        assert seen[-1][guest.peer_id] is True, "после перемотки барьер ждёт — а кадр молчит"

    async def test_a_pause_names_whom_a_start_would_wait_for(
        self, client, connect, monkeypatch
    ):
        """Идущая комната не ждёт никого, вставшая — того, чьё окно сбилось.

        Без сводки после паузы кнопка «Играть» оставалась бы включённой до
        следующей фоновой рассылки, а нажатие молча открывало бы барьер.
        """
        host, guest, source = await TestFragmentBufferBarrier.room_with_source(connect)
        seen = self.watch_members(monkeypatch)
        intent = source["playback"]["intent"]
        await host.send(
            protocol.DOWNLOAD_REPORT, state=protocol.DOWNLOAD_READY, share=1.0,
            revision=source["revision"], intent=intent,
        )
        await guest.send(
            protocol.DOWNLOAD_REPORT, state=protocol.DOWNLOAD_PLAYABLE, share=0.1,
            revision=source["revision"], intent=intent,
        )
        await guest.settle()
        await host.send(protocol.CONTROL, action=protocol.PLAY, position=0.0)
        await host.settle()
        registry = client.app[REGISTRY_KEY]
        room = registry.room_of(registry.peer(host.peer_id))
        assert room is not None and room.playback.paused is False

        # Окно Бори сбилось посреди просмотра: идущая комната его не ждёт.
        await guest.send(
            protocol.DOWNLOAD_REPORT, state=protocol.DOWNLOAD_RUNNING, share=0.2,
            revision=source["revision"], intent=room.playback.intent,
        )
        await guest.settle()
        assert seen[-1][guest.peer_id] is False

        await host.send(protocol.CONTROL, action=protocol.PAUSE, position=30.0)
        await host.settle()

        assert seen[-1][guest.peer_id] is True


class TestControlRights:
    """Управлять просмотром может хозяин и тот, кому он это разрешил.

    Управление одно на всё: старт, стоп и перемотка одинаково двигают
    просмотр всей комнате. Пока право давало одну перемотку, галочка у
    участника называлась «управление» и обещала больше, чем умела:
    человек ставил её, участник жал пробел и получал отказ.
    """

    async def test_guest_cannot_seek_until_allowed(self, connect):
        host = await connect("Аня")
        guest = await connect("Боря")
        code = await host.create_room()
        await guest.join_room(code)

        await guest.send(protocol.CONTROL, action=protocol.SEEK, position=30.0)
        error = await guest.expect(protocol.ERROR)

        assert error["code"] == protocol.ERR_NOT_HOST

    async def test_host_grants_the_right_and_seek_goes_through(self, connect):
        host = await connect("Аня")
        guest = await connect("Боря")
        code = await host.create_room()
        await guest.join_room(code)
        joined = await host.expect(protocol.PEER_JOINED)
        guest_id = joined["peer"]["id"]

        await host.send(protocol.CONTROL_RIGHT, peer=guest_id, allowed=True)
        state = await guest.expect(protocol.PEERS_STATE)
        assert next(item for item in state["peers"] if item["id"] == guest_id)["canControl"]

        await guest.send(protocol.CONTROL, action=protocol.SEEK, position=30.0)
        playback = await host.expect(protocol.PLAYBACK)

        assert playback["action"] == protocol.SEEK
        assert playback["position"] == pytest.approx(30.0)

    async def test_right_can_be_taken_back(self, connect):
        host = await connect("Аня")
        guest = await connect("Боря")
        code = await host.create_room()
        await guest.join_room(code)
        guest_id = (await host.expect(protocol.PEER_JOINED))["peer"]["id"]

        await host.send(protocol.CONTROL_RIGHT, peer=guest_id, allowed=True)
        await guest.expect(protocol.PEERS_STATE)
        await host.send(protocol.CONTROL_RIGHT, peer=guest_id, allowed=False)
        await guest.expect(protocol.PEERS_STATE)

        await guest.send(protocol.CONTROL, action=protocol.SEEK, position=5.0)
        error = await guest.expect(protocol.ERROR)

        assert error["code"] == protocol.ERR_NOT_HOST

    async def test_guest_cannot_pause_until_allowed(self, connect):
        """Без права участник не двигает просмотр никак."""
        host = await connect("Аня")
        guest = await connect("Боря")
        code = await host.create_room()
        await guest.join_room(code)

        await guest.send(protocol.CONTROL, action=protocol.PAUSE, position=1.0)
        error = await guest.expect(protocol.ERROR)

        assert error["code"] == protocol.ERR_NOT_HOST

    async def test_allowed_guest_pauses_the_room(self, connect):
        """Ключевое требование: галочка даёт и старт со стопом.

        Раньше право было только на перемотку, а называлось управлением:
        участник жал пробел и получал отказ при поставленной галочке.
        """
        host = await connect("Аня")
        guest = await connect("Боря")
        code = await host.create_room()
        await guest.join_room(code)
        guest_id = (await host.expect(protocol.PEER_JOINED))["peer"]["id"]
        await host.send(protocol.CONTROL_RIGHT, peer=guest_id, allowed=True)
        await guest.expect(protocol.PEERS_STATE)

        await guest.send(protocol.CONTROL, action=protocol.PAUSE, position=1.0)
        playback = await host.expect(protocol.PLAYBACK)

        assert playback["action"] == protocol.PAUSE
        assert playback["paused"] is True

    async def test_allowed_guest_starts_the_room(self, connect):
        host = await connect("Аня")
        guest = await connect("Боря")
        code = await host.create_room()
        await guest.join_room(code)
        guest_id = (await host.expect(protocol.PEER_JOINED))["peer"]["id"]
        await host.send(protocol.CONTROL_RIGHT, peer=guest_id, allowed=True)
        await guest.expect(protocol.PEERS_STATE)

        await guest.send(protocol.CONTROL, action=protocol.PLAY, position=0.0)
        playback = await host.expect(protocol.PLAYBACK)

        assert playback["action"] == protocol.PLAY
        assert playback["paused"] is False

    async def test_the_right_taken_back_stops_the_pause_too(self, connect):
        host = await connect("Аня")
        guest = await connect("Боря")
        code = await host.create_room()
        await guest.join_room(code)
        guest_id = (await host.expect(protocol.PEER_JOINED))["peer"]["id"]
        await host.send(protocol.CONTROL_RIGHT, peer=guest_id, allowed=True)
        await guest.expect(protocol.PEERS_STATE)
        await host.send(protocol.CONTROL_RIGHT, peer=guest_id, allowed=False)
        await guest.expect(protocol.PEERS_STATE)

        await guest.send(protocol.CONTROL, action=protocol.PAUSE, position=1.0)
        error = await guest.expect(protocol.ERROR)

        assert error["code"] == protocol.ERR_NOT_HOST

    async def test_guest_cannot_grant_the_right_to_himself(self, connect):
        host = await connect("Аня")
        guest = await connect("Боря")
        code = await host.create_room()
        await guest.join_room(code)
        guest_id = (await host.expect(protocol.PEER_JOINED))["peer"]["id"]

        await guest.send(protocol.CONTROL_RIGHT, peer=guest_id, allowed=True)
        error = await guest.expect(protocol.ERROR)

        assert error["code"] == protocol.ERR_NOT_HOST

    async def test_host_seeks_without_any_grant(self, connect):
        host = await connect("Аня")
        code = await host.create_room()
        assert code

        await host.send(protocol.CONTROL, action=protocol.SEEK, position=12.0)
        playback = await host.expect(protocol.PLAYBACK)

        assert playback["action"] == protocol.SEEK


class TestPersonalVideo:
    async def test_patch_metrics_cover_receive_write_and_final_sha_without_private_fields(
        self, client, connect, caplog,
    ):
        host = await self.alone(connect)
        item = await host.queue_add(protocol.ITEM_PERSONAL, title="PRIVATE_TITLE")
        body = b"0123456789abcdef"
        address = f"/upload?name=PRIVATE_FILENAME.mp4&item={item}"
        headers = self.headers(host)
        assert (await client.post(
            address, data=b"", headers=upload_headers(host, body)
        )).status == 200

        with caplog.at_level(logging.INFO, logger="watchsync"):
            first = await client.patch(
                address, data=body[:6],
                headers={**headers, protocol.UPLOAD_OFFSET_HEADER: "0"},
            )
            last = await client.patch(
                address, data=body[6:],
                headers={**headers, protocol.UPLOAD_OFFSET_HEADER: "6"},
            )

        assert first.status == last.status == 200
        metrics = [record.getMessage() for record in caplog.records
                   if record.name == "watchsync"
                   and record.getMessage().startswith("upload_patch_")]
        receive = [line for line in metrics if line.startswith("upload_patch_receive")]
        sha = [line for line in metrics if line.startswith("upload_patch_sha")]
        assert len(receive) == 2, metrics
        assert re.fullmatch(
            r"upload_patch_receive offset=0 bytes=6 wait_ms=\d+ write_ms=\d+",
            receive[0],
        )
        assert re.fullmatch(
            r"upload_patch_receive offset=6 bytes=10 wait_ms=\d+ write_ms=\d+",
            receive[1],
        )
        assert len(sha) == 1
        assert re.fullmatch(
            r"upload_patch_sha size=16 elapsed_ms=\d+ ok=(True|1)", sha[0]
        )
        for forbidden in (
            host.room_code, host.upload_token, "PRIVATE_FILENAME",
            "PRIVATE_TITLE", address,
        ):
            assert all(forbidden not in line for line in metrics)

    async def test_reserved_upload_keeps_its_own_space_on_resume(self, client, connect):
        """Повтор не просит место вторично для уже забронированного файла."""
        host = await self.alone(connect)
        storage = client.app[STORAGE_KEY]
        storage.total_quota_bytes = 100
        storage.max_file_bytes = 100
        item = await host.queue_add(protocol.ITEM_PERSONAL, title="Докачка в тесной комнате")
        body = b"a" * 80
        address = f"/upload?name=resume.mp4&item={item}"
        assert (await client.post(address, data=b"", headers=upload_headers(host, body))).status == 200
        first = await client.patch(
            address, data=body[:10],
            headers={**self.headers(host), protocol.UPLOAD_OFFSET_HEADER: "0"},
        )
        assert first.status == 200
        limits = await client.get(f"/upload-limit?item={item}", headers=self.headers(host))
        assert (await limits.json())["max_bytes"] >= len(body)
        assert (await self.upload(client, host, item, "resume.mp4", body)).status == 200
        # Потерянный последний ответ тоже не должен снова требовать место.
        limits = await client.get(f"/upload-limit?item={item}", headers=self.headers(host))
        assert (await limits.json())["max_bytes"] >= len(body)

    async def test_fresh_upload_without_first_piece_survives_sweep(self, client, connect):
        """Уборка между POST и PATCH не считает новую бронь брошенной."""
        host = await self.alone(connect)
        item = await host.queue_add(protocol.ITEM_PERSONAL, title="Первый кусок ещё в пути")
        address = f"/upload?name=fresh.mp4&item={item}"
        assert (await client.post(address, data=b"", headers=upload_headers(host, b"video"))).status == 200
        assert await cleanup_upload_sessions(client.app) == 0
        status = await client.get(address, headers=self.headers(host))
        assert status.status == 200
        assert await status.json() == {"offset": 0, "size": 5}
        sessions = client.app[UPLOAD_SESSIONS_KEY]
        key = (host.room_code, item)
        sessions[key] = replace(sessions[key], created_at=0.0)
        assert await cleanup_upload_sessions(client.app) == 1
        assert (await client.get(address, headers=self.headers(host))).status == 404
        assert client.app[STORAGE_KEY].usage_snapshot().outstanding == 0

    async def test_status_does_not_expose_a_full_offset_while_sha_is_checked(
        self, client, connect, monkeypatch
    ):
        """GET во время финального PATCH просит повтор, а не ломает докачку.

        После записи последнего байта .part уже полного размера, но готового
        URL ещё нет: сервер проверяет SHA-256. ``offset == size`` клиент
        принять не может, потому что следующего ненулевого куска не осталось.
        """
        host = await self.alone(connect)
        item = await host.queue_add(protocol.ITEM_PERSONAL, title="Проверка SHA")
        body = b"whole video"
        address = f"/upload?name=hashing.mp4&item={item}"
        assert (await client.post(
            address, data=b"", headers=upload_headers(host, body)
        )).status == 200

        hashing = threading.Event()
        release_hash = threading.Event()

        def delayed_digest(_path, _expected):
            hashing.set()
            release_hash.wait(5)
            return True

        monkeypatch.setattr(server_main, "_has_digest", delayed_digest)
        patch = asyncio.create_task(client.patch(
            address,
            data=body,
            headers={**self.headers(host), protocol.UPLOAD_OFFSET_HEADER: "0"},
        ))
        done = None
        try:
            assert await asyncio.to_thread(hashing.wait, 1)
            status = await client.get(address, headers=self.headers(host))
            payload = await status.json()

            assert status.status == 409
            assert payload["code"] == protocol.UPLOAD_BUSY
            assert "offset" not in payload
        finally:
            release_hash.set()
            done = await asyncio.wait_for(patch, 2)

        assert done.status == 200
        assert (await done.json())["url"]

    async def test_empty_first_piece_can_be_retried(self, client, connect):
        """Обрыв до первого байта не превращается в ложную нехватку диска."""
        host = await self.alone(connect)
        item = await host.queue_add(protocol.ITEM_PERSONAL, title="Нулевой обрыв")
        body = b"video"
        address = f"/upload?name=empty.mp4&item={item}"
        assert (await client.post(address, data=b"", headers=upload_headers(host, body))).status == 200

        class BrokenBody:
            async def iter_chunked(self, _size):
                raise ConnectionResetError("closed before first byte")
                yield b""  # pragma: no cover -- asynchronous iterator

        request = SimpleNamespace(
            app=client.app, query={"name": "empty.mp4", "item": item},
            headers={**self.headers(host), protocol.UPLOAD_OFFSET_HEADER: "0"},
            content_length=len(body), content=BrokenBody(),
        )
        first = await upload_patch_handler(request)
        assert first.status == 400
        assert json.loads(first.text)["code"] == protocol.UPLOAD_OFFSET
        reservation = client.app[UPLOAD_SESSIONS_KEY][(host.room_code, item)]
        assert reservation.part_path.stat().st_size == 0
        done = await client.patch(
            address, data=body,
            headers={**self.headers(host), protocol.UPLOAD_OFFSET_HEADER: "0"},
        )
        assert done.status == 200, await done.text()
        assert (await client.get(self.media_path((await done.json())["url"]))).status == 200

    @staticmethod
    def headers(person: Client) -> dict[str, str]:
        return {"Authorization": f"Bearer {person.upload_token}"}

    async def upload(
        self, client, person: Client, item: str, name: str, body: bytes
    ):
        return await resumable_upload(client, person, item, name, body)

    @staticmethod
    def media_path(url: str) -> str:
        return urlsplit(url).path.removeprefix("/watch")

    async def alone(self, connect) -> Client:
        host = await connect("Аня")
        await host.create_room()
        return host

    async def test_uploaded_video_becomes_ready_and_seekable(self, client, connect):
        host = await self.alone(connect)
        guest = await connect("Боря")
        await guest.join_room(host.room_code)
        await host.expect(protocol.PEER_JOINED)
        item = await host.queue_add(protocol.ITEM_PERSONAL, title="Семейное")

        body = b"0123456789abcdef"
        response = await self.upload(client, host, item, "family%20video.mp4", body)
        assert response.status == 200
        uploaded = await response.json()
        assert uploaded["size"] == len(body)
        assert uploaded["url"].endswith("family%20video.mp4")

        # Последний кусок — единственное действие человека. Сервер сам
        # делает первый готовый файл источником и раздаёт его всем, однако
        # воспроизведение оставляет на паузе до отдельного «Играть».
        source = await guest.expect(protocol.SOURCE)
        assert source["url"] == uploaded["url"]
        assert source["playback"]["paused"] is True
        room = client.app[REGISTRY_KEY].room_of(
            client.app[REGISTRY_KEY].peer(host.peer_id)
        )
        assert room is not None and room.queue == []

        ranged = await client.get(
            self.media_path(uploaded["url"]), headers={"Range": "bytes=4-8"}
        )
        assert ranged.status == 206
        assert ranged.headers["Content-Range"] == f"bytes 4-8/{len(body)}"
        assert await ranged.read() == b"45678"

    async def test_upload_resumes_after_owner_reconnect(self, client, connect):
        """Новый upload-token продолжает уже принятые байты, а не файл с нуля."""
        host = await self.alone(connect)
        guest = await connect("Боря")
        await guest.join_room(host.room_code)
        await host.expect(protocol.PEER_JOINED)
        item = await host.queue_add(protocol.ITEM_PERSONAL, title="Докачать")
        body = b"a video split between two connections"
        address = f"/upload?name=resume.mp4&item={item}"

        started = await client.post(address, data=b"", headers=upload_headers(host, body))
        assert started.status == 200
        first = await client.patch(
            address,
            data=body[:7],
            headers={**self.headers(host), protocol.UPLOAD_OFFSET_HEADER: "0"},
        )
        assert await first.json() == {"offset": 7, "size": len(body)}

        token, code = host.resume_token, host.room_code
        await host.socket.close()
        await guest.settle()
        socket = await client.ws_connect("/ws")
        returning = Client(socket)
        try:
            await returning.hello("Аня", resume_token=token)
            await returning.join_room(code)
            resumed = await client.post(
                address, data=b"", headers=upload_headers(returning, body)
            )
            assert await resumed.json() == {"offset": 7, "size": len(body)}
            done = await client.patch(
                address,
                data=body[7:],
                headers={**self.headers(returning), protocol.UPLOAD_OFFSET_HEADER: "7"},
            )
            accepted = await done.json()
            assert done.status == 200
            assert accepted["size"] == len(body)
            assert (await client.get(self.media_path(accepted["url"]))).status == 200
        finally:
            await socket.close()

    async def test_bad_offset_returns_the_safe_resume_point(self, client, connect):
        host = await self.alone(connect)
        item = await host.queue_add(protocol.ITEM_PERSONAL, title="Смещение")
        body = b"offset"
        address = f"/upload?name=offset.mp4&item={item}"
        assert (await client.post(
            address, data=b"", headers=upload_headers(host, body)
        )).status == 200

        wrong = await client.patch(
            address,
            data=b"x",
            headers={**self.headers(host), protocol.UPLOAD_OFFSET_HEADER: "1"},
        )

        assert wrong.status == 409
        assert await wrong.json() == {
            "offset": 0,
            "size": len(body),
            "error": "Сервер уже принял другое число байт. Продолжаем с его места.",
            "code": protocol.UPLOAD_OFFSET,
        }
        assert (await client.delete(address, headers=self.headers(host))).status == 204
        assert not any(path.is_file() for path in client.app[STORAGE_KEY].root.rglob("*"))

    async def test_digest_mismatch_removes_the_bad_partial_file(self, client, connect, caplog):
        host = await self.alone(connect)
        item = await host.queue_add(protocol.ITEM_PERSONAL, title="Хеш")
        body = b"right"
        address = f"/upload?name=digest.mp4&item={item}"
        assert (await client.post(
            address, data=b"", headers=upload_headers(host, body)
        )).status == 200

        with caplog.at_level(logging.INFO, logger="watchsync"):
            wrong = await client.patch(
                address,
                data=b"wrong",
                headers={**self.headers(host), protocol.UPLOAD_OFFSET_HEADER: "0"},
            )

        assert wrong.status == 400
        assert (await wrong.json())["code"] == protocol.UPLOAD_DIGEST
        sha = [record.getMessage() for record in caplog.records
               if record.name == "watchsync"
               and record.getMessage().startswith("upload_patch_sha")]
        assert len(sha) == 1
        assert re.fullmatch(
            r"upload_patch_sha size=5 elapsed_ms=\d+ ok=(False|0)", sha[0]
        )
        assert host.room_code not in sha[0]
        assert host.upload_token not in sha[0]
        assert "digest.mp4" not in sha[0]
        assert not any(path.is_file() for path in client.app[STORAGE_KEY].root.rglob("*"))
        assert (await self.upload(client, host, item, "digest.mp4", body)).status == 200

    async def test_the_media_answers_the_way_resume_expects(self, client, connect):
        """Договор с докачкой приложения: остаток по Range, ETag, If-Match и 416.

        Приложение продолжает оборванное скачивание (`pinned_http.download`),
        а проверяется оно тестовым сервером, который отвечает «как aiohttp».
        Здесь отвечает сам aiohttp: ответь он иначе — докачка сломалась бы
        молча, и каждый обрыв снова начинал бы фильм с нуля.
        """
        host = await self.alone(connect)
        item = await host.queue_add(protocol.ITEM_PERSONAL, title="Фильм")
        body = bytes(range(256)) * 4
        response = await self.upload(client, host, item, "film.mp4", body)
        path = self.media_path((await response.json())["url"])

        whole = await client.get(path)
        etag = whole.headers.get("ETag", "")
        assert whole.status == 200
        assert etag, "без ETag докачке нечем сверить, тот ли файл"

        rest = await client.get(path, headers={"Range": "bytes=100-", "If-Match": etag})
        assert rest.status == 206
        assert rest.headers["Content-Range"] == f"bytes 100-{len(body) - 1}/{len(body)}"
        assert rest.headers["ETag"] == etag
        assert await rest.read() == body[100:]

        other = await client.get(path, headers={"Range": "bytes=100-", "If-Match": '"other"'})
        assert other.status == 412

        beyond = await client.get(
            path, headers={"Range": f"bytes={len(body)}-", "If-Match": etag}
        )
        assert beyond.status == 416
        assert beyond.headers["Content-Range"] == f"bytes */{len(body)}"

    async def test_the_near_clip_takes_the_place_of_the_far_one(self, client, connect):
        """Ключевое требование: третий файл вытесняет самый дальний.

        Комната держит два файла. Ролик из начала очереди раньше ждал
        места за спиной у последнего и дождаться не мог: тот освободится,
        лишь когда до него дойдёт черёд.
        """
        host = await self.alone(connect)
        first = await host.queue_add(protocol.ITEM_PERSONAL, title="Первый")
        second = await host.queue_add(protocol.ITEM_PERSONAL, title="Второй")
        third = await host.queue_add(protocol.ITEM_PERSONAL, title="Третий")

        # Грузим по очереди — иначе дальний и не начнёт. А потом хозяин
        # переставляет третий в начало: очередь общая, и порядок в ней
        # меняют.
        assert (await self.upload(client, host, first, "a.mp4", b"first")).status == 200
        assert (await self.upload(client, host, second, "b.mp4", b"second")).status == 200
        await host.send(protocol.QUEUE_MOVE, id=third, to=0)
        await host.expect(protocol.QUEUE)

        response = await self.upload(client, host, third, "c.mp4", b"third")

        assert response.status == 200, await response.text()
        # Рассылок очереди накопилось несколько: своя на каждую загрузку и
        # ещё одна на уступленное место. Нужна последняя. Через settle()
        # ждать нельзя: он проглотит их все, дожидаясь своего PONG.
        while True:
            state = await host.expect(protocol.QUEUE)
            items = {item["title"]: item for item in state["items"]}
            if items.get("Третий", {}).get("state") == protocol.ITEM_READY:
                break

        assert items["Третий"]["state"] == protocol.ITEM_READY
        assert items["Второй"]["state"] == protocol.ITEM_WAITS_TURN, "уступил не тот"
        room = client.app[REGISTRY_KEY].room_of(
            client.app[REGISTRY_KEY].peer(host.peer_id)
        )
        assert room is not None and room.source.title == "Первый"

    async def test_a_person_takes_back_the_whole_season_at_once(
        self, client, connect
    ):
        """Ключевое требование: передумал — убирает своё одним сообщением.

        Двенадцать удалений подряд упрутся в предел сообщений, а комната
        получит двенадцать рассылок вместо одной. Чужие ролики при этом не
        трогаются: очередь общая, но своё у каждого своё.
        """
        host = await self.alone(connect)
        guest = await connect("Боря")
        await guest.join_room(host.room_code)
        await host.expect(protocol.PEER_JOINED)
        mine = await host.queue_add(protocol.ITEM_PERSONAL, title="Серия 1")
        await host.queue_add(protocol.ITEM_PERSONAL, title="Серия 2")
        await guest.queue_add(protocol.ITEM_PERSONAL, title="Ролик Бори")
        await self.upload(client, host, mine, "a.mp4", b"anya")

        await host.send(protocol.QUEUE_CLEAR_MINE)
        await host.settle()

        room = client.app[REGISTRY_KEY].room_of(
            client.app[REGISTRY_KEY].peer(host.peer_id)
        )
        assert room is not None
        assert room.source.empty, "текущий свой ролик остался после «Убрать мои»"
        assert [item.title for item in room.queue] == ["Ролик Бори"]

    async def test_the_place_of_taken_back_current_and_queued_clips_comes_free(
        self, client, connect
    ):
        """Убранные текущий и следующий не держат место до закрытия комнаты."""
        host = await self.alone(connect)
        storage = client.app[STORAGE_KEY]
        current = await host.queue_add(protocol.ITEM_PERSONAL, title="Серия 1")
        current_file = await (
            await self.upload(client, host, current, "a.mp4", b"current")
        ).json()
        queued = await host.queue_add(protocol.ITEM_PERSONAL, title="Серия 2")
        queued_file = await (
            await self.upload(client, host, queued, "b.mp4", b"queued")
        ).json()
        assert storage.usage_snapshot().total == len(b"current") + len(b"queued")

        await host.send(protocol.QUEUE_CLEAR_MINE)
        await host.settle()

        room = client.app[REGISTRY_KEY].room_of(
            client.app[REGISTRY_KEY].peer(host.peer_id)
        )
        assert room is not None and room.source.empty
        await host.send(
            protocol.REPORT_STATE, position=0, paused=True,
            revision=room.source.revision,
        )
        await host.settle()

        assert storage.usage_snapshot().total == 0
        assert (await client.get(self.media_path(current_file["url"]))).status == 404
        assert (await client.get(self.media_path(queued_file["url"]))).status == 404

    async def test_clearing_current_promotes_next_ready_foreign_clip(self, client, connect):
        host = await self.alone(connect)
        guest = await connect("Боря")
        await guest.join_room(host.room_code)
        await host.expect(protocol.PEER_JOINED)
        own = await host.queue_add(protocol.ITEM_PERSONAL, title="Свой текущий")
        old_url = (await (
            await self.upload(client, host, own, "own.mp4", b"own video")
        ).json())["url"]
        theirs = await guest.queue_add(protocol.ITEM_PERSONAL, title="Следующий Бори")
        next_url = (await (
            await self.upload(client, guest, theirs, "next.mp4", b"guest video")
        ).json())["url"]

        await host.send(protocol.QUEUE_CLEAR_MINE)
        await host.settle()

        room = client.app[REGISTRY_KEY].room_of(
            client.app[REGISTRY_KEY].peer(host.peer_id)
        )
        assert room is not None
        assert room.source.title == "Следующий Бори"
        assert room.source_payload()["owner"] == guest.peer_id
        assert room.queue == []
        for peer in (host, guest):
            await peer.send(
                protocol.REPORT_STATE, position=0, paused=True,
                revision=room.source.revision,
            )
        await host.settle()
        await guest.settle()
        assert client.app[STORAGE_KEY].usage_snapshot().total == len(b"guest video")
        assert (await client.get(self.media_path(old_url))).status in {403, 404}
        assert (await client.get(self.media_path(next_url))).status == 200

    async def test_guest_cannot_remove_hosts_current_personal_clip(self, client, connect):
        host = await self.alone(connect)
        guest = await connect("Боря")
        await guest.join_room(host.room_code)
        await host.expect(protocol.PEER_JOINED)
        current = await host.queue_add(protocol.ITEM_PERSONAL, title="Текущий Ани")
        current_url = (await (
            await self.upload(client, host, current, "host.mp4", b"host video")
        ).json())["url"]

        await guest.send(protocol.QUEUE_REMOVE, id=current)
        refusal = await guest.expect(protocol.ERROR)
        assert refusal["code"] == protocol.ERR_NOT_OWNER
        await guest.send(protocol.QUEUE_CLEAR_MINE)
        await guest.settle()

        room = client.app[REGISTRY_KEY].room_of(
            client.app[REGISTRY_KEY].peer(host.peer_id)
        )
        assert room is not None and room.source.title == "Текущий Ани"
        assert room.source_payload()["owner"] == host.peer_id
        assert (await client.get(self.media_path(current_url))).status == 200

    async def test_a_far_clip_does_not_upload_ahead_of_a_near_one(
        self, client, connect
    ):
        """Ключевое требование: слот занимает ближайший к показу.

        У Ани папка на двенадцать серий, у Бори один ролик. Пока место
        доставалось успевшему первым, Борин ролик уезжал поперёд второй
        серии Ани, а потом уступал ей место и грузился заново: гигабайт
        туда, гигабайт обратно, и всё по чужому каналу.

        Готовить у себя это не мешает — потолок остаётся полным, ждёт
        только отправка.
        """
        host = await self.alone(connect)
        anya = await host.queue_add(protocol.ITEM_PERSONAL, title="Серия 2")
        borya = await host.queue_add(protocol.ITEM_PERSONAL, title="Ролик Бори")

        answer = await client.get(
            f"/upload-limit?item={borya}", headers=self.headers(host)
        )
        refused = await self.upload(client, host, borya, "b.mp4", b"boris")

        limits = await answer.json()
        refusal = await refused.json()
        assert limits["max_bytes"] == 0, "дальний получил место вперёд ближнего"
        assert limits["ceiling"] > 0, "дальнему запретили и готовиться"
        # Ждёт он черёда, а не места — и так и говорит.
        assert limits["waits"] == protocol.ITEM_WAITS_TURN
        assert refused.status == 409
        assert "ближе к показу" in refusal["error"]
        assert refusal["code"] == protocol.ITEM_WAITS_TURN
        assert (await self.upload(client, host, anya, "a.mp4", b"anya")).status == 200

    async def test_the_far_clip_waits_instead_of_pushing_others_out(self, client, connect):
        """Ключевое требование: место идёт вперёд и никогда назад.

        Иначе последний в очереди отбирал бы место у первого, тот — у
        него, и комната перезаливала бы гигабайты вместо просмотра.
        """
        host = await self.alone(connect)
        first = await host.queue_add(protocol.ITEM_PERSONAL, title="Первый")
        second = await host.queue_add(protocol.ITEM_PERSONAL, title="Второй")
        third = await host.queue_add(protocol.ITEM_PERSONAL, title="Третий")

        assert (await self.upload(client, host, first, "a.mp4", b"first")).status == 200
        assert (await self.upload(client, host, second, "b.mp4", b"second")).status == 200

        response = await self.upload(client, host, third, "c.mp4", b"third")
        refusal = await response.json()

        assert response.status == 409
        assert "досмотрят" in refusal["error"]
        # Без кода приложение считало отказ провалом и выбрасывало ролик.
        assert refusal["code"] == protocol.ITEM_NO_SLOT

    async def test_the_limit_is_answered_for_the_asking_clip(self, client, connect):
        """Ключевое требование: «сколько влезет» зависит от того, кто спросил.

        Комната полна, но ближнему к показу ролику место уступят. Ответь
        ему «нет места» — и он не пойдёт загружаться никогда: клиент лишь
        переспрашивает.
        """
        host = await self.alone(connect)
        first = await host.queue_add(protocol.ITEM_PERSONAL, title="Первый")
        second = await host.queue_add(protocol.ITEM_PERSONAL, title="Второй")
        third = await host.queue_add(protocol.ITEM_PERSONAL, title="Третий")
        await self.upload(client, host, first, "a.mp4", b"first")
        await self.upload(client, host, second, "b.mp4", b"second")
        await host.send(protocol.QUEUE_MOVE, id=third, to=0)
        await host.expect(protocol.QUEUE)

        near = await client.get(
            f"/upload-limit?item={third}", headers=self.headers(host)
        )
        far = await client.get(f"/upload-limit?item={first}", headers=self.headers(host))
        nameless = await client.get("/upload-limit", headers=self.headers(host))

        assert (await near.json())["max_bytes"] > 0, "ближнему отказали в месте"
        # Уже принятый файл может повторно получить потерянное подтверждение,
        # не требуя новой брони. Остальным по-прежнему места нет.
        assert (await far.json())["max_bytes"] == len(b"first")
        assert (await nameless.json())["max_bytes"] == 0

    async def test_guest_uploads_his_own_item(self, client, connect):
        """Очередь общая: ролики приносит любой участник, не только хозяин."""
        host = await self.alone(connect)
        guest = await connect("Боря")
        await guest.join_room(host.room_code)

        item = await guest.queue_add(protocol.ITEM_PERSONAL, title="Боря принёс")
        response = await self.upload(client, guest, item, "b.mp4", b"body")

        assert response.status == 200

    async def test_upload_needs_token_and_own_item(self, client, connect):
        unauthorized = await client.post("/upload?name=x.mp4&item=abc", data=b"123")
        assert unauthorized.status == 401

        host = await self.alone(connect)
        guest = await connect("Боря")
        await guest.join_room(host.room_code)

        item = await host.queue_add(protocol.ITEM_PERSONAL, title="Анино")
        forbidden = await self.upload(client, guest, item, "x.mp4", b"123")

        assert forbidden.status == 403

    async def test_upload_without_queue_item_is_refused(self, client, connect):
        """Файл без места в очереди некуда девать — и он занял бы диск зря."""
        host = await self.alone(connect)

        response = await client.post(
            "/upload?name=x.mp4", data=b"123", headers=self.headers(host)
        )

        assert response.status == 404

    async def test_next_video_waits_beside_the_current_one(self, client, connect):
        """Ключевое требование: у смотрящих не должно оборваться видео."""
        host = await self.alone(connect)
        first_item = await host.queue_add(protocol.ITEM_PERSONAL, title="Первое")
        first = await (await self.upload(client, host, first_item, "a.mp4", b"first")).json()
        second_item = await host.queue_add(protocol.ITEM_PERSONAL, title="Второе")
        second = await (await self.upload(client, host, second_item, "b.mp4", b"second")).json()

        assert (await client.get(self.media_path(first["url"]))).status == 200
        assert (await client.get(self.media_path(second["url"]))).status == 200

    async def test_third_video_waits_for_the_current_one(self, client, connect):
        """Ключевое требование: третий ждёт двух роликов, а не места.

        Места на диске при этом полно. Пока причина называлась «нет места»,
        человек читал «ждёт места на сервере» рядом с десятью свободными
        гигабайтами на полосе комнаты.
        """
        host = await self.alone(connect)
        for name in ("a.mp4", "b.mp4"):
            item = await host.queue_add(protocol.ITEM_PERSONAL, title=name)
            await self.upload(client, host, item, name, b"body")

        third = await host.queue_add(protocol.ITEM_PERSONAL, title="Третье")
        limit = await (
            await client.get(f"/upload-limit?item={third}", headers=self.headers(host))
        ).json()
        response = await self.upload(client, host, third, "c.mp4", b"body")

        assert limit["max_bytes"] == 0
        assert limit["waits"] == protocol.ITEM_NO_SLOT
        assert client.app[STORAGE_KEY].space().free > 0, "проверка нечестна: места нет"
        assert response.status == 409

    async def test_watched_video_is_deleted_once_everyone_moved_on(self, client, connect):
        """Место освобождается сразу после перехода, а не по сроку давности."""
        host = await self.alone(connect)
        first_item = await host.queue_add(protocol.ITEM_PERSONAL, title="Первое")
        first = await (await self.upload(client, host, first_item, "a.mp4", b"first")).json()
        second_item = await host.queue_add(protocol.ITEM_PERSONAL, title="Второе")
        second = await (await self.upload(client, host, second_item, "b.mp4", b"second")).json()

        await host.send(protocol.NEXT)
        moved = await host.expect(protocol.SOURCE)

        await host.send(protocol.REPORT_STATE, position=0, paused=True, revision=moved["revision"])
        await host.settle()

        assert (await client.get(self.media_path(first["url"]))).status == 404
        assert (await client.get(self.media_path(second["url"]))).status == 200

    async def test_clearing_the_current_source_frees_its_file(self, client, connect):
        host = await self.alone(connect)
        item = await host.queue_add(protocol.ITEM_PERSONAL, title="Передумал")
        uploaded = await (await self.upload(client, host, item, "a.mp4", b"body")).json()

        # Автоматически выбранный первый ролик уже не элемент очереди.
        # Хозяин убирает именно текущий источник отдельной командой.
        await host.send(protocol.CLEAR_SOURCE)
        while True:
            cleared = await host.expect(protocol.SOURCE)
            if cleared["url"] == "":
                break
        await host.send(
            protocol.REPORT_STATE,
            position=0,
            paused=True,
            revision=cleared["revision"],
        )
        await host.settle()

        assert (await client.get(self.media_path(uploaded["url"]))).status == 404

    async def test_invalid_container_is_rejected_without_leftovers(self, client, connect):
        host = await self.alone(connect)
        item = await host.queue_add(protocol.ITEM_PERSONAL, title="Заметки")

        response = await self.upload(client, host, item, "notes.txt", b"not a video")

        assert response.status == 415
        assert list(client.app[STORAGE_KEY].root.rglob("*")) == []

    async def test_limit_endpoint_is_adaptive_and_authorized(self, client, connect):
        host = await connect("Аня")
        await host.send(protocol.CREATE_ROOM)
        await host.expect(protocol.ROOM)

        response = await client.get("/upload-limit", headers=self.headers(host))
        assert response.status == 200
        payload = await response.json()
        assert payload["max_bytes"] > 0
        assert payload["expires_after_seconds"] > 0
        # Ничто, кроме байтов, не держит: не влезет файл — значит, места нет.
        assert payload["waits"] == protocol.ITEM_NO_SPACE


class TestResilience:
    """Отказы, ради которых всё и затевалось: место, права, мусор, обрывы."""

    @staticmethod
    def headers(person: Client) -> dict[str, str]:
        return {"Authorization": f"Bearer {person.upload_token}"}

    async def room_of(self, connect) -> tuple[Client, Client]:
        host = await connect("Аня")
        await host.create_room()
        guest = await connect("Боря")
        await guest.join_room(host.room_code)
        return host, guest

    @staticmethod
    def leftovers(client) -> list:
        return list(client.app[STORAGE_KEY].root.rglob("*"))

    async def upload(self, client, person: Client, item: str, name: str, body: bytes):
        return await resumable_upload(client, person, item, name, body)

    # ---------------------------------------------------------------- права

    async def test_unknown_token_gets_nowhere(self, client, connect):
        await self.room_of(connect)

        response = await client.get(
            "/upload-limit", headers={"Authorization": "Bearer подделка"}
        )

        assert response.status == 401

    async def test_stalled_upload_times_out_and_releases_reservation(
        self, client, connect, monkeypatch
    ):
        host, _guest = await self.room_of(connect)
        item = await host.queue_add(protocol.ITEM_PERSONAL, title="Медленный")
        monkeypatch.setattr("app.main.UPLOAD_IDLE_TIMEOUT_SECONDS", 0.01)

        class NeverYields:
            def __aiter__(self):
                return self

            async def __anext__(self):
                await asyncio.Event().wait()

        started = await client.post(
            f"/upload?name=slow.mp4&item={item}",
            data=b"",
            headers=upload_headers(host, b"later"),
        )
        assert started.status == 200
        request = SimpleNamespace(
            app=client.app,
            query={"name": "slow.mp4", "item": item},
            headers={**self.headers(host), protocol.UPLOAD_OFFSET_HEADER: "0"},
            content_length=5,
            content=SimpleNamespace(iter_chunked=lambda _size: NeverYields()),
        )

        response = await upload_patch_handler(request)

        assert response.status == 408
        # Таймаут не выбрасывает уже начатый приём: новый token спросит
        # offset и продолжит. Явная отмена убирает .part и бронь.
        assert (await client.get(
            f"/upload?name=slow.mp4&item={item}", headers=self.headers(host)
        )).status == 200
        deleted = await client.delete(
            f"/upload?name=slow.mp4&item={item}", headers=self.headers(host)
        )
        assert deleted.status == 204
        assert not any(path.is_file() for path in client.app[STORAGE_KEY].root.rglob("*"))

    async def test_broken_connection_is_not_blamed_on_the_server_disk(
        self, client, connect, caplog
    ):
        """Ключевое требование: свой обрыв не выглядит нехваткой места.

        ``ConnectionResetError`` наследует ``OSError``, и общая ветка
        отвечала на него 507 «Сервер не смог записать временный файл».
        Пользователь с оборвавшимся вайфаем шёл освобождать место на чужом
        сервере — вместо того чтобы просто повторить загрузку.
        """
        host, _guest = await self.room_of(connect)
        item = await host.queue_add(protocol.ITEM_PERSONAL, title="Оборвётся")

        class DropsHalfway:
            def __aiter__(self):
                return self

            async def __anext__(self):
                raise ConnectionResetError("Connection lost")

        started = await client.post(
            f"/upload?name=half.mp4&item={item}",
            data=b"",
            headers=upload_headers(host, b"later"),
        )
        assert started.status == 200
        request = SimpleNamespace(
            app=client.app,
            query={"name": "half.mp4", "item": item},
            headers={**self.headers(host), protocol.UPLOAD_OFFSET_HEADER: "0"},
            content_length=5,
            content=SimpleNamespace(iter_chunked=lambda _size: DropsHalfway()),
        )

        with caplog.at_level(logging.INFO, logger="watchsync"):
            response = await upload_patch_handler(request)

        assert response.status == 400
        assert json.loads(response.text)["code"] == protocol.UPLOAD_OFFSET
        metrics = [record.getMessage() for record in caplog.records
                   if record.name == "watchsync"
                   and record.getMessage().startswith("upload_patch_")]
        assert len(metrics) == 1
        assert re.fullmatch(
            r"upload_patch_receive offset=0 bytes=0 wait_ms=\d+ write_ms=\d+",
            metrics[0],
        )
        # Обрыв клиента не маскируется ошибкой диска и оставляет докачку.
        deleted = await client.delete(
            f"/upload?name=half.mp4&item={item}", headers=self.headers(host)
        )
        assert deleted.status == 204
        assert not any(path.is_file() for path in client.app[STORAGE_KEY].root.rglob("*"))

    async def test_total_upload_deadline_allows_a_half_megabit_line(self):
        size = 800 * 1024 * 1024

        timeout = upload_total_timeout(size)

        assert timeout >= 3.5 * 60 * 60

    async def test_abandoned_partial_is_collected_in_a_live_room(
        self, client, connect
    ):
        host, _guest = await self.room_of(connect)
        item = await host.queue_add(protocol.ITEM_PERSONAL, title="Убрать часть")
        body = b"resume"
        address = f"/upload?name=stale.mp4&item={item}"
        assert (await client.post(
            address, data=b"", headers=upload_headers(host, body)
        )).status == 200
        assert (await client.patch(
            address,
            data=b"res",
            headers={**self.headers(host), protocol.UPLOAD_OFFSET_HEADER: "0"},
        )).status == 200
        part = next(client.app[STORAGE_KEY].root.rglob("*.part"))
        os.utime(part, (1, 1))

        assert await cleanup_upload_sessions(client.app) == 1
        assert not any(path.is_file() for path in client.app[STORAGE_KEY].root.rglob("*"))

    async def test_closed_room_drops_an_active_partial_immediately(self, client, connect):
        host, _guest = await self.room_of(connect)
        item = await host.queue_add(protocol.ITEM_PERSONAL, title="Закрыть")
        body = b"unfinished"
        address = f"/upload?name=close.mp4&item={item}"
        assert (await client.post(
            address, data=b"", headers=upload_headers(host, body)
        )).status == 200
        assert (await client.patch(
            address,
            data=b"un",
            headers={**self.headers(host), protocol.UPLOAD_OFFSET_HEADER: "0"},
        )).status == 200

        await remove_room_resources(client.app, [host.room_code])

        assert not (client.app[STORAGE_KEY].root / host.room_code).exists()

    async def test_parallel_uploads_of_one_item_commit_exactly_once(
        self, client, connect
    ):
        host, _guest = await self.room_of(connect)
        item = await host.queue_add(protocol.ITEM_PERSONAL, title="Один")
        address = f"/upload?name=one.mp4&item={item}"
        body_started = asyncio.Event()
        release_body = asyncio.Event()

        class DelayedBody:
            async def iter_chunked(self, _size):
                body_started.set()
                await release_body.wait()
                yield b"first"

        first_request = SimpleNamespace(
            app=client.app,
            query={"name": "one.mp4", "item": item},
            headers={**self.headers(host), protocol.UPLOAD_OFFSET_HEADER: "0"},
            content_length=5,
            content=DelayedBody(),
        )
        started = await client.post(
            address, data=b"", headers=upload_headers(host, b"first")
        )
        assert started.status == 200
        first_task = asyncio.create_task(upload_patch_handler(first_request))
        await asyncio.wait_for(body_started.wait(), 1)
        second = await client.patch(
            address,
            data=b"second",
            headers={**self.headers(host), protocol.UPLOAD_OFFSET_HEADER: "0"},
        )
        release_body.set()
        first = await first_task
        payloads = [json.loads(first.text), await second.json()]
        files = [path for path in client.app[STORAGE_KEY].root.rglob("*") if path.is_file()]

        assert first.status == 200
        assert second.status == 409
        assert payloads[0]["url"]
        assert payloads[1]["code"] == protocol.UPLOAD_BUSY
        assert len(files) == 1
        assert files[0].read_bytes() in {b"first", b"second"}

    async def test_token_dies_with_the_connection(self, client, connect):
        """Пропуск живёт ровно столько же, сколько соединение с комнатой."""
        host, _guest = await self.room_of(connect)
        stolen = self.headers(host)
        await host.socket.close()

        # Серверу нужно заметить закрытие: любой обмен по другому соединению.
        await _guest.settle()
        response = await client.get("/upload-limit", headers=stolen)

        assert response.status == 401

    async def test_guest_cannot_advance_the_queue(self, connect):
        host, guest = await self.room_of(connect)
        await host.queue_add(protocol.ITEM_LINK, url="https://host.test/a", title="Ролик")

        await guest.send(protocol.NEXT)
        error = await guest.expect(protocol.ERROR)

        assert error["code"] == protocol.ERR_NOT_HOST

    async def test_guest_cannot_remove_a_stranger_item(self, connect):
        host, guest = await self.room_of(connect)
        # Первый готовый ролик уже стал текущим источником. Проверяем право
        # на следующем, который действительно остаётся в общей очереди.
        await host.queue_add(
            protocol.ITEM_LINK, url="https://host.test/current", title="Текущий"
        )
        item = await host.queue_add(
            protocol.ITEM_LINK, url="https://host.test/a", title="Анин"
        )

        await guest.send(protocol.QUEUE_REMOVE, id=item)
        error = await guest.expect(protocol.ERROR)

        assert error["code"] == protocol.ERR_NOT_OWNER

    async def test_owner_cannot_declare_his_item_ready(self, connect):
        """Иначе в очередь попал бы «готовый» ролик без файла на сервере."""
        host, _guest = await self.room_of(connect)
        item = await host.queue_add(protocol.ITEM_PERSONAL, title="Своё")

        await host.send(
            protocol.QUEUE_PROGRESS, id=item, state=protocol.ITEM_READY, progress=1.0
        )
        error = await host.expect(protocol.ERROR)

        assert error["code"] == protocol.ERR_BAD_MESSAGE

    async def test_a_long_number_in_progress_does_not_break_the_connection(self, connect):
        """Доля выполнения чистилась на сервере своей копией `clean_share`.

        Копии разошлись: `float()` от длинного числа бросает
        `OverflowError`, а `dispatch` ловит только `RoomError` — и участник
        вылетал из комнаты, оставляя в журнале `Error handling request`.
        """
        host, _guest = await self.room_of(connect)
        item = await host.queue_add(protocol.ITEM_PERSONAL, title="Своё")

        await host.send(
            protocol.QUEUE_PROGRESS,
            id=item,
            state=protocol.ITEM_PREPARING,
            progress=int("9" * 400),
        )
        state = await host.expect(protocol.QUEUE)

        assert state["items"][0]["progress"] == -1.0

    async def test_negative_progress_means_unknown(self, connect):
        """Минус — это «размер неизвестен», а не «минус половина».

        Своя копия пропускала любое отрицательное число как есть, и полоса
        подготовки получала долю, которой не бывает.
        """
        host, _guest = await self.room_of(connect)
        item = await host.queue_add(protocol.ITEM_PERSONAL, title="Своё")

        await host.send(
            protocol.QUEUE_PROGRESS, id=item, state=protocol.ITEM_PREPARING, progress=-0.5
        )
        state = await host.expect(protocol.QUEUE)

        assert state["items"][0]["progress"] == -1.0

    async def test_progress_of_a_stranger_item_is_refused(self, connect):
        host, guest = await self.room_of(connect)
        item = await host.queue_add(protocol.ITEM_PERSONAL, title="Анино")

        await guest.send(
            protocol.QUEUE_PROGRESS, id=item, state=protocol.ITEM_FAILED, progress=-1
        )
        error = await guest.expect(protocol.ERROR)

        assert error["code"] == protocol.ERR_NOT_OWNER

    # ---------------------------------------------------------------- мусор

    @pytest.mark.parametrize(
        "fields",
        [
            {"kind": "мусор"},
            {"kind": protocol.ITEM_LINK, "url": "file:///C:/secret.txt"},
            {"kind": protocol.ITEM_LINK, "url": "http://127.0.0.1/admin"},
            {"kind": protocol.ITEM_LINK},
        ],
    )
    async def test_queue_refuses_rubbish(self, connect, fields):
        host, _guest = await self.room_of(connect)

        await host.send(protocol.QUEUE_ADD, **fields)
        error = await host.expect(protocol.ERROR)

        assert error["code"] == protocol.ERR_BAD_MESSAGE

    async def test_unknown_item_number_is_refused(self, connect):
        host, _guest = await self.room_of(connect)

        await host.send(protocol.QUEUE_REMOVE, id="../../etc/passwd")
        error = await host.expect(protocol.ERROR)

        assert error["code"] == protocol.ERR_NO_ITEM

    async def test_one_participant_cannot_fill_the_whole_queue(self, connect):
        host, _guest = await self.room_of(connect)
        # Автоматически выбранный текущий ролик тоже принадлежит участнику
        # и входит в его предел; следующие остаются в очереди.
        await host.queue_add(
            protocol.ITEM_LINK, url="https://host.test/current", title="current"
        )
        for index in range(protocol.MAX_QUEUE_PER_PEER - 1):
            await host.queue_add(
                protocol.ITEM_LINK, url="https://host.test/a", title=str(index)
            )

        await host.send(
            protocol.QUEUE_ADD, kind=protocol.ITEM_LINK, url="https://host.test/a"
        )
        error = await host.expect(protocol.ERROR)

        assert error["code"] == protocol.ERR_QUEUE_FULL

    async def test_next_without_a_ready_video_is_refused(self, connect):
        host, _guest = await self.room_of(connect)
        await host.queue_add(protocol.ITEM_PERSONAL, title="Ещё готовится")

        await host.send(protocol.NEXT)
        error = await host.expect(protocol.ERROR)

        assert error["code"] == protocol.ERR_NO_ITEM

    # ---------------------------------------------------------------- загрузка

    async def test_upload_without_length_is_refused(self, client, connect):
        """Без длины нельзя зарезервировать место — примем и не влезем."""
        host, _guest = await self.room_of(connect)
        item = await host.queue_add(protocol.ITEM_PERSONAL, title="Своё")

        async def body():
            yield b"video"

        response = await client.post(
            f"/upload?name=a.mp4&item={item}",
            data=body(),
            headers=upload_headers(host, b"video"),
        )

        assert response.status == 400
        assert self.leftovers(client) == []

    async def test_upload_for_a_removed_item_is_refused(self, client, connect):
        host, _guest = await self.room_of(connect)
        item = await host.queue_add(protocol.ITEM_PERSONAL, title="Передумал")
        await host.send(protocol.QUEUE_REMOVE, id=item)
        await host.settle()

        response = await client.post(
            f"/upload?name=a.mp4&item={item}", data=b"video", headers=self.headers(host)
        )

        assert response.status == 404
        assert self.leftovers(client) == []

    async def test_item_of_a_leaving_participant_disappears(self, connect):
        """Готовить его больше некому, а место он занимал бы до закрытия комнаты."""
        host, guest = await self.room_of(connect)
        await guest.queue_add(protocol.ITEM_LINK, url="https://host.test/b", title="Борин")
        added = await host.expect(protocol.QUEUE)

        await guest.send(protocol.LEAVE_ROOM)
        state = await host.expect(protocol.QUEUE)

        assert [item["title"] for item in added["items"]] == ["Борин"]
        assert state["items"] == []

    async def test_media_address_cannot_escape_the_room(self, client, connect):
        host, _guest = await self.room_of(connect)

        for address in (
            f"/media/{host.room_code}/..%2f..%2fsecret/a.mp4",
            f"/media/{host.room_code}/zzzz/a.mp4",
            "/media/НЕВЕРНЫЙ/aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa/a.mp4",
        ):
            assert (await client.get(address)).status == 404

    async def test_second_upload_into_one_room_waits(self, client, connect):
        """Две одновременные загрузки в комнату переполнили бы квоту вдвоём.

        Вторая ждёт, а не проваливается. Так бывает, когда хозяин
        переставил вперёд ещё не загруженный ролик, пока грузится другой:
        переставленный в свой черёд, а комната занята. Без слова в отказе
        приложение считало его провалом — ролик выпадал из очереди, а
        подготовленный файл пропадал.

        Второй ролик обязан стоять впереди: позади первого он получил бы
        отказ по черёду, и до занятой комнаты запрос бы не дошёл.
        """
        host, guest = await self.room_of(connect)
        theirs = await guest.queue_add(protocol.ITEM_PERSONAL, title="Борино")
        mine = await host.queue_add(protocol.ITEM_PERSONAL, title="Анино")
        body = b"video"
        address = f"/upload?name=b.mp4&item={theirs}"
        assert (await client.post(
            address, data=b"", headers=upload_headers(guest, body)
        )).status == 200
        await host.send(protocol.QUEUE_MOVE, id=mine, to=0)
        await host.settle()

        limits = await (await client.get(
            f"/upload-limit?item={mine}", headers=self.headers(host)
        )).json()
        response = await self.upload(client, host, mine, "a.mp4", body)
        refusal = await response.json()

        assert limits["max_bytes"] >= len(body), "проверка нечестна: ролику и так велели ждать"
        assert response.status == 409
        assert refusal.get("code") == protocol.UPLOAD_BUSY
        # Борин ролик докачался — комната свободна, и Анин уезжает следом.
        finished = await client.patch(
            address,
            data=body,
            headers={**self.headers(guest), protocol.UPLOAD_OFFSET_HEADER: "0"},
        )
        assert finished.status == 200
        assert (await self.upload(client, host, mine, "a.mp4", body)).status == 200

    async def test_place_taken_by_a_neighbour_room_is_a_wait(self, client, connect):
        """Ключевое требование: место, которое опередил сосед, — повод подождать.

        Ответ о месте сказал «влезет», а до приёма соседняя комната успела
        забронировать байты. Без слова в отказе приложение считало его
        провалом: ролик выпадал из очереди, а подготовленный файл пропадал.
        """
        # Десять мегабайт на две комнаты: доли по гигабайту упираются в
        # потолок сервера и перекрываются, одна бронь съедает место другой.
        client.app[STORAGE_KEY].total_quota_bytes = 10 * media_storage.MIB
        anya = await connect("Аня")
        await anya.create_room()
        borya = await connect("Боря")
        await borya.create_room()
        mine = await anya.queue_add(protocol.ITEM_PERSONAL, title="Анино")
        theirs = await borya.queue_add(protocol.ITEM_PERSONAL, title="Борино")
        body = bytes(6 * media_storage.MIB)

        promised = await (await client.get(
            f"/upload-limit?item={mine}", headers=self.headers(anya)
        )).json()
        taken = await client.post(
            f"/upload?name=b.mp4&item={theirs}", data=b"", headers=upload_headers(borya, body)
        )
        response = await client.post(
            f"/upload?name=a.mp4&item={mine}", data=b"", headers=upload_headers(anya, body)
        )
        refusal = await response.json()
        now = await (await client.get(
            f"/upload-limit?item={mine}", headers=self.headers(anya)
        )).json()

        assert promised["max_bytes"] >= len(body), "проверка нечестна: не влезал и так"
        assert taken.status == 200
        assert response.status == 413
        assert refusal.get("code") == protocol.ITEM_NO_SPACE
        # Отказ и ответ о месте называют одну причину: человек видит одно.
        assert now["max_bytes"] < len(body)
        assert now["waits"] == protocol.ITEM_NO_SPACE

    async def test_a_started_upload_resumes_after_the_queue_moves(self, client, connect):
        """Ключевое требование: начатую загрузку докачивают и после перестановки.

        Хозяин переставил вперёд другой ролик, и начатая загрузка оказалась
        не в свой черёд. Отказ докачать бронь не снимал: переставленный
        ролик ждал занятую комнату, начатый — своего черёда, и оба
        переспрашивали каждые пятнадцать секунд, пока уборка не выбрасывала
        недокачанное — через четверть часа и вместе с принятыми байтами.
        """
        host, guest = await self.room_of(connect)
        theirs = await guest.queue_add(protocol.ITEM_PERSONAL, title="Борино")
        mine = await host.queue_add(protocol.ITEM_PERSONAL, title="Анино")
        body = b"a video that was half way there"
        address = f"/upload?name=b.mp4&item={theirs}"
        assert (await client.post(
            address, data=b"", headers=upload_headers(guest, body)
        )).status == 200
        first = await client.patch(
            address,
            data=body[:7],
            headers={**self.headers(guest), protocol.UPLOAD_OFFSET_HEADER: "0"},
        )
        assert await first.json() == {"offset": 7, "size": len(body)}
        await host.send(protocol.QUEUE_MOVE, id=mine, to=0)
        await host.settle()

        # Кусок оборвался. Приложение спрашивает о месте, слышит «влезет» —
        # своя бронь в ответе учтена — и заводит приём заново, чтобы узнать,
        # с чего продолжать.
        limits = await (await client.get(
            f"/upload-limit?item={theirs}", headers=self.headers(guest)
        )).json()
        resumed = await client.post(address, data=b"", headers=upload_headers(guest, body))

        assert limits["max_bytes"] >= len(body)
        assert resumed.status == 200, await resumed.text()
        assert await resumed.json() == {"offset": 7, "size": len(body)}
        done = await client.patch(
            address,
            data=body[7:],
            headers={**self.headers(guest), protocol.UPLOAD_OFFSET_HEADER: "7"},
        )
        assert done.status == 200
        # Комната свободна — переставленный вперёд ролик уезжает следом.
        assert (await self.upload(client, host, mine, "a.mp4", b"anya")).status == 200

    async def test_repeated_upload_of_ready_item_is_idempotent(self, client, connect):
        """Потерянный HTTP-ответ не создаёт второй файл-сироту."""
        host, _guest = await self.room_of(connect)
        item = await host.queue_add(protocol.ITEM_PERSONAL, title="Единственный")
        first = await self.upload(client, host, item, "only.mp4", b"first")
        assert first.status == 200
        accepted = await first.json()
        await host.expect(protocol.QUEUE)
        files_before = [path for path in client.app[STORAGE_KEY].root.rglob("*") if path.is_file()]

        repeated = await self.upload(client, host, item, "only.mp4", b"second")
        assert repeated.status == 200
        again = await repeated.json()
        files_after = [path for path in client.app[STORAGE_KEY].root.rglob("*") if path.is_file()]

        assert again["already_uploaded"] is True
        assert again["url"] == accepted["url"]
        assert files_after == files_before
        assert files_after[0].read_bytes() == b"first"

    async def test_removed_item_at_upload_eof_never_leaves_final_file(self, client, connect):
        """QUEUE_REMOVE между последним чанком и EOF отменяет атомарный commit."""
        host, _guest = await self.room_of(connect)
        item = await host.queue_add(protocol.ITEM_PERSONAL, title="Удаляемый")
        allow_eof = asyncio.Event()
        chunk_stored = asyncio.Event()

        class DelayedEof:
            async def iter_chunked(self, _size):
                yield b"video"
                # Генератор возобновляется только после того, как handler уже
                # записал переданный чанк и запросил следующий.
                chunk_stored.set()
                await allow_eof.wait()

        started = await client.post(
            f"/upload?name=removed.mp4&item={item}",
            data=b"",
            headers=upload_headers(host, b"video"),
        )
        assert started.status == 200
        request = SimpleNamespace(
            app=client.app,
            query={"name": "removed.mp4", "item": item},
            headers={**self.headers(host), protocol.UPLOAD_OFFSET_HEADER: "0"},
            content_length=5,
            content=DelayedEof(),
        )
        upload = asyncio.create_task(upload_patch_handler(request))
        await asyncio.wait_for(chunk_stored.wait(), 2)

        await host.send(protocol.QUEUE_REMOVE, id=item)
        registry = client.app[REGISTRY_KEY]
        room = registry.room_of(registry.peer(host.peer_id))
        for _ in range(20):
            if room is not None and room.item(item) is None:
                break
            await asyncio.sleep(0)
        assert room is not None and room.item(item) is None
        allow_eof.set()
        response = await upload

        assert response.status == 409
        await host.expect(protocol.QUEUE)
        assert not any(path.is_file() for path in client.app[STORAGE_KEY].root.rglob("*"))

    async def test_replacing_room_removes_its_active_media(self, client, connect):
        host = await connect("Аня")
        await host.create_room()
        old_code = host.room_code
        item = await host.queue_add(protocol.ITEM_PERSONAL, title="Старое")
        response = await resumable_upload(client, host, item, "old.mp4", b"video")
        assert response.status == 200
        await host.expect(protocol.QUEUE)
        await host.send(protocol.NEXT)
        await host.expect(protocol.SOURCE)

        await host.create_room()

        assert host.room_code != old_code
        # ROOM is reserved before cleanup; PONG follows the completed CREATE handler.
        await host.send(protocol.PING, seq=991, t1=991)
        await host.expect(protocol.PONG)
        assert not (client.app[STORAGE_KEY].root / old_code).exists()


class TestReconnectGrace:
    @staticmethod
    def headers(person: Client) -> dict[str, str]:
        return {"Authorization": f"Bearer {person.upload_token}"}

    async def test_seek_right_survives_a_broken_connection(self, client, connect):
        """Иначе после каждого обрыва хозяину пришлось бы раздавать права заново."""
        host = await connect("Аня")
        await host.create_room()
        guest = await connect("Боря")
        await guest.join_room(host.room_code)
        guest_id = (await host.expect(protocol.PEER_JOINED))["peer"]["id"]
        await host.send(protocol.CONTROL_RIGHT, peer=guest_id, allowed=True)
        await guest.expect(protocol.PEERS_STATE)
        token, code = guest.resume_token, guest.room_code

        await guest.socket.close()
        await host.settle()

        socket = await client.ws_connect("/ws")
        returning = Client(socket)
        try:
            await returning.hello("Боря", resume_token=token)
            await returning.send(protocol.JOIN_ROOM, code=code)
            await returning.expect(protocol.ROOM)

            await returning.send(protocol.CONTROL, action=protocol.SEEK, position=40.0)
            playback = await host.expect(protocol.PLAYBACK)

            assert playback["action"] == protocol.SEEK
            assert playback["position"] == pytest.approx(40.0)
        finally:
            await socket.close()

    async def test_reconnect_restores_identity_role_queue_and_upload_rights(self, client, connect):
        host = await connect("Аня")
        await host.create_room()
        guest = await connect("Боря")
        await guest.join_room(host.room_code)
        await host.expect(protocol.PEER_JOINED)
        item = await host.queue_add(protocol.ITEM_PERSONAL, title="Не потерять")
        old_id, token, code = host.peer_id, host.resume_token, host.room_code

        await host.socket.close()
        await guest.settle()

        socket = await client.ws_connect("/ws")
        returning = Client(socket)
        try:
            await returning.hello("Аня", resume_token=token)
            await returning.send(protocol.JOIN_ROOM, code=code)
            restored = await returning.expect(protocol.ROOM)

            assert returning.peer_id == old_id
            assert restored["host"] == old_id
            assert [entry["id"] for entry in restored["queue"]] == [item]

            uploaded = await resumable_upload(client, returning, item, "back.mp4", b"video")
            assert uploaded.status == 200
        finally:
            await socket.close()

    async def test_network_switch_takes_over_live_socket_without_duplicate_peer(
        self, client, connect, monkeypatch
    ):
        """Wi-Fi может подняться раньше, чем сервер заметит смерть Ethernet."""
        host = await connect("Аня")
        await host.create_room()
        guest = await connect("Боря")
        await guest.join_room(host.room_code)
        await host.expect(protocol.PEER_JOINED)
        item = await host.queue_add(protocol.ITEM_PERSONAL, title="Не потерять")
        await guest.expect(protocol.QUEUE)
        body = b"video split across ethernet and wifi"
        address = f"/upload?name=network-switch.mp4&item={item}"
        started = await client.post(address, data=b"", headers=upload_headers(host, body))
        assert started.status == 200
        first = await client.patch(
            address,
            data=body[:8],
            headers={**self.headers(host), protocol.UPLOAD_OFFSET_HEADER: "0"},
        )
        assert await first.json() == {"offset": 8, "size": len(body)}
        await host.send(protocol.CONTROL, action=protocol.PLAY, position=17.0)
        await guest.expect(protocol.PLAYBACK)

        old_id = host.peer_id
        old_upload_token = host.upload_token
        resume_token = host.resume_token
        code = host.room_code
        # Оба доступных логических места и оба transport-slot одного IP уже
        # заняты. Валидный reconnect должен заменить host, а не требовать
        # несуществующее третье место.
        monkeypatch.setattr(server_main, "MAX_PEERS", 2)
        monkeypatch.setattr(server_main, "MAX_PEERS_PER_IP", 2)
        socket = await client.ws_connect("/ws")
        returning = Client(socket)
        try:
            # Старый сокет намеренно не закрыт: именно так выглядит момент,
            # когда новый интерфейс уже работает, а TCP прежнего ещё ждёт timeout.
            await returning.hello("Аня", resume_token=resume_token)
            assert returning.peer_id == old_id
            assert returning.resume_token != resume_token

            async def old_transport_closed() -> bool:
                while True:
                    message = await host.socket.receive()
                    if message.type != aiohttp.WSMsgType.TEXT:
                        return message.type in {
                            aiohttp.WSMsgType.CLOSE,
                            aiohttp.WSMsgType.CLOSED,
                            aiohttp.WSMsgType.CLOSING,
                        }

            assert await asyncio.wait_for(old_transport_closed(), timeout=2.0)

            await returning.send(protocol.JOIN_ROOM, code=code)
            restored = await returning.expect(protocol.ROOM)
            member_ids = [member["id"] for member in restored["members"]]
            assert member_ids.count(old_id) == 1
            assert len(member_ids) == len(set(member_ids)) == 2
            assert restored["host"] == old_id
            assert restored["playback"]["paused"] is False
            assert restored["playback"]["position"] == pytest.approx(17.0)

            registry = client.app[REGISTRY_KEY]
            peer = registry.peer(old_id)
            assert peer is not None and peer.disconnected_at is None
            assert registry.peer_count == 2
            assert old_id in client.app[SOCKETS_KEY]
            assert old_upload_token not in client.app[TOKENS_KEY]

            # Очередь, уже принятые байты и право владельца пережили передачу
            # транспорта. Старый токен отозван, новый продолжает ровно с
            # подтверждённого offset, а не отправляет файл с нуля.
            rejected = await client.get(
                address, headers={"Authorization": f"Bearer {old_upload_token}"}
            )
            assert rejected.status == 401
            resumed = await client.post(
                address, data=b"", headers=upload_headers(returning, body)
            )
            assert await resumed.json() == {"offset": 8, "size": len(body)}
            done = await client.patch(
                address,
                data=body[8:],
                headers={
                    **self.headers(returning),
                    protocol.UPLOAD_OFFSET_HEADER: "8",
                },
            )
            accepted = await done.json()
            assert done.status == 200
            assert accepted["size"] == len(body)

            # Завершение первой загрузки само выбрало новый источник и
            # сбросило его на паузу в нуле. Проверяем право нового сокета
            # точной перемоткой, а не устаревшей позицией прежнего ролика.
            await returning.send(protocol.CONTROL, action=protocol.SEEK, position=23.0)
            playback = await guest.expect(protocol.PLAYBACK)
            assert playback["by"] == old_id
            assert playback["position"] == pytest.approx(23.0)
        finally:
            await socket.close()

    async def test_expired_grace_cleans_queue_file_and_promotes_guest(self, client, connect):
        host = await connect("Аня")
        await host.create_room()
        guest = await connect("Боря")
        await guest.join_room(host.room_code)
        await host.expect(protocol.PEER_JOINED)
        # Текущий источник принадлежит комнате, а не очереди участника.
        # Нужен отдельный следующий файл: именно он обязан уйти вместе с
        # истёкшим владельцем.
        await host.send(
            protocol.SET_SOURCE,
            kind=protocol.SOURCE_URL,
            url="https://example.com/current.mp4",
            title="Текущий",
        )
        await host.expect(protocol.SOURCE)
        item = await host.queue_add(protocol.ITEM_PERSONAL, title="Временное")
        uploaded = await resumable_upload(client, host, item, "temp.mp4", b"temporary")
        assert uploaded.status == 200
        await host.expect(protocol.QUEUE)
        old_id = host.peer_id

        await host.socket.close()
        await guest.settle()
        peer = client.app[REGISTRY_KEY].peer(old_id)
        assert peer is not None and peer.disconnected_at is not None

        removed = await expire_disconnected(
            client.app,
            now=peer.disconnected_at + 1,
            grace_seconds=1,
        )
        left = await guest.expect(protocol.PEER_LEFT)
        queue = await guest.expect(protocol.QUEUE)

        assert removed == 1
        assert left["peer_id"] == old_id
        assert left["host"] == guest.peer_id
        assert queue["items"] == []
        assert not any(path.is_file() for path in client.app[STORAGE_KEY].root.rglob("*"))

    async def test_explicit_leave_never_creates_a_grace_ghost(self, client, connect):
        host = await connect("Аня")
        await host.create_room()
        guest = await connect("Боря")
        await guest.join_room(host.room_code)
        await host.expect(protocol.PEER_JOINED)
        old_id = host.peer_id

        await host.send(protocol.LEAVE_ROOM)
        left = await guest.expect(protocol.PEER_LEFT)
        await guest.expect(protocol.QUEUE)
        await host.socket.close()
        await guest.settle()

        assert left["peer_id"] == old_id
        assert left["host"] == guest.peer_id
        assert host.socket.closed
        assert client.app[REGISTRY_KEY].peer(old_id) is None


class TestPublicAddress:
    """Адрес личного видео уходит в ``SOURCE`` всем участникам комнаты.

    Настроенный ``WATCHSYNC_PUBLIC_BASE`` — единственный источник, которому
    можно верить. Без него адрес собирается из заголовков запроса, а пишет
    их тот же человек, что загружает файл.
    """

    async def upload_behind(self, tmp_path, headers: dict[str, str], *, public_base=""):
        """Загрузить ролик на сервер, которому внешний адрес не задан."""
        app = create_app(
            upload_root=tmp_path / "uploads",
            public_base=public_base,
            storage_options={"free_reserve_bytes": 1},
        )
        async with TestClient(TestServer(app)) as instance:
            socket = await instance.ws_connect("/ws")
            try:
                person = Client(socket)
                await person.hello("Аня")
                await person.create_room()
                item = await person.queue_add(protocol.ITEM_PERSONAL, title="Своё")
                response = await resumable_upload(
                    instance, person, item, "a.mp4", b"video", extra_headers=headers
                )
                leftovers = [
                    path for path in app[STORAGE_KEY].root.rglob("*") if path.is_file()
                ]
                return response.status, await response.json(), leftovers
            finally:
                await socket.close()

    @pytest.mark.parametrize(
        "host",
        ["192.168.1.1", "127.0.0.1:8080", "localhost", "10.0.0.5", ""],
    )
    async def test_private_host_from_a_participant_is_refused(self, tmp_path, host):
        """Ключевое требование: чужой адрес не уйдёт в плееры комнаты.

        Обычный участник может прислать ``Host: 192.168.1.1``. Раньше этот
        адрес попадал в ``SOURCE`` всем остальным, и их плееры шли по нему —
        прямо в локальную сеть того, кто его прислал.
        """
        status, payload, leftovers = await self.upload_behind(
            tmp_path, {"X-Forwarded-Host": host, "X-Forwarded-Proto": "https"}
        )

        assert status == 500
        assert "WATCHSYNC_PUBLIC_BASE" in payload["error"]
        # Отказ приходит до приёма тела: держать чужой файл незачем.
        assert leftovers == []

    async def test_configured_public_origin_ignores_proxy_headers(self, tmp_path):
        """Явный внешний origin работает и не берётся из заголовков участника."""
        status, payload, _leftovers = await self.upload_behind(
            tmp_path,
            {
                "X-Forwarded-Host": "hostile.example.com",
                "X-Forwarded-Proto": "https",
                "X-Forwarded-Prefix": "/watch",
            }, public_base="https://kino.example.com/watch",
        )

        assert status == 200
        assert payload["url"].startswith("https://kino.example.com/watch/media/")


class TestClockSync:
    async def test_ping_returns_all_four_monotonic_timestamps(self, connect):
        """На этом обмене строится вся синхронизация: без него часы разъедутся."""
        host = await connect("Аня")
        sent_at = time.monotonic_ns() // 1_000_000
        await host.send(protocol.PING, seq=7, t1=sent_at)

        pong = await host.expect(protocol.PONG)
        received_at = time.monotonic_ns() // 1_000_000
        assert pong["seq"] == 7
        assert pong["t1"] == sent_at
        assert sent_at <= received_at
        assert 0 < pong["t2"] <= pong["t3"]


class TestDeparture:
    async def test_switching_rooms_is_announced_to_old_room(self, connect):
        first_host = await connect("Аня")
        second_host = await connect("Витя")
        guest = await connect("Боря")

        await first_host.send(protocol.CREATE_ROOM)
        first_code = (await first_host.expect(protocol.ROOM))["code"]
        await second_host.send(protocol.CREATE_ROOM)
        second_code = (await second_host.expect(protocol.ROOM))["code"]
        await guest.send(protocol.JOIN_ROOM, code=first_code)
        await guest.expect(protocol.ROOM)
        await first_host.expect(protocol.PEER_JOINED)

        await guest.send(protocol.JOIN_ROOM, code=second_code)
        await guest.expect(protocol.ROOM)

        left = await first_host.expect(protocol.PEER_LEFT)
        assert left["peer_id"] == guest.peer_id
        assert left["members"] == 1

    async def test_guest_leaving_is_announced(self, connect):
        host = await connect("Аня")
        guest = await connect("Боря")

        await host.send(protocol.CREATE_ROOM)
        code = (await host.expect(protocol.ROOM))["code"]
        await guest.send(protocol.JOIN_ROOM, code=code)
        await guest.expect(protocol.ROOM)
        await host.expect(protocol.PEER_JOINED)

        await guest.send(protocol.LEAVE_ROOM)
        left = await host.expect(protocol.PEER_LEFT)

        assert left["peer_id"] == guest.peer_id
        assert left["host"] == host.peer_id

    async def test_host_leaving_promotes_the_guest(self, connect):
        host = await connect("Аня")
        guest = await connect("Боря")

        await host.send(protocol.CREATE_ROOM)
        code = (await host.expect(protocol.ROOM))["code"]
        await guest.send(protocol.JOIN_ROOM, code=code)
        await guest.expect(protocol.ROOM)

        await host.send(protocol.LEAVE_ROOM)
        left = await guest.expect(protocol.PEER_LEFT)

        assert left["host"] == guest.peer_id


class TestHealth:
    async def test_health_endpoint_reports_counts(self, client):
        response = await client.get("/healthz")
        assert response.status == 200

        payload = await response.json()
        assert payload["status"] == "ok"
        assert payload["version"] == protocol.PROTOCOL_VERSION
        assert payload["server_ms"] > 1_600_000_000_000
        assert "storage_items" not in payload
        assert "upload_reserved_bytes" not in payload

    async def test_only_public_rooms_are_discoverable_and_privacy_is_live(
        self, client, connect
    ):
        public = await connect("Аня")
        await public.send(protocol.CREATE_ROOM, private=False)
        public_code = (await public.expect(protocol.ROOM))["code"]

        secret = await connect("Секретный хозяин")
        await secret.send(protocol.CREATE_ROOM, private=True)
        secret_code = (await secret.expect(protocol.ROOM))["code"]

        health = await (await client.get("/healthz")).json()
        assert [room["code"] for room in health["public_rooms"]] == [public_code]
        # Общие счётчики тоже публичны. Иначе rooms=2 при одном элементе
        # discovery выдаёт сам факт скрытой комнаты, а peers — её размер.
        assert health["rooms"] == 1
        assert health["peers"] == 1
        assert health["public_rooms"][0]["name"] == "Аня"
        assert health["public_rooms"][0]["participants"] == 1
        assert secret_code not in json.dumps(health, ensure_ascii=False)
        assert "Секретный хозяин" not in json.dumps(health, ensure_ascii=False)

        await public.send(protocol.SET_ROOM_PRIVATE, private=True)
        changed = await public.expect(protocol.ROOM_PRIVACY)
        assert changed["private"] is True
        hidden = await (await client.get("/healthz")).json()
        assert hidden["public_rooms"] == []
        assert hidden["rooms"] == 0
        assert hidden["peers"] == 0

        await public.send(protocol.SET_ROOM_PRIVATE, private=False)
        await public.expect(protocol.ROOM_PRIVACY)
        visible = await (await client.get("/healthz")).json()
        assert [room["code"] for room in visible["public_rooms"]] == [public_code]
        assert visible["rooms"] == 1
        assert visible["peers"] == 1

    async def test_room_privacy_requires_explicit_boolean_and_host(
        self, connect
    ):
        host = await connect("Хозяин")
        # Обходим test-helper: в протоколе 14 потерянное поле не должно
        # незаметно создать открытую комнату.
        await host.send_raw(protocol.encode(protocol.message(protocol.CREATE_ROOM)))
        malformed = await host.expect(protocol.ERROR)
        assert malformed["code"] == protocol.ERR_BAD_MESSAGE

        await host.send(protocol.CREATE_ROOM, private=False)
        code = (await host.expect(protocol.ROOM))["code"]
        guest = await connect("Гость")
        await guest.send(protocol.JOIN_ROOM, code=code)
        await guest.expect(protocol.ROOM)
        await host.expect(protocol.PEER_JOINED)

        await guest.send(protocol.SET_ROOM_PRIVATE, private=True)
        refused = await guest.expect(protocol.ERROR)
        assert refused["code"] == protocol.ERR_NOT_HOST

    async def test_room_members_see_only_their_own_storage_usage(
        self, client, connect
    ):
        """Чужие комнаты не входят в квоту и вообще не попадают в список."""
        ours = await connect("Аня")
        await ours.create_room()
        own_item = await ours.queue_add(
            protocol.ITEM_PERSONAL, title="Наша серия", name="ours.mp4"
        )
        assert (
            await resumable_upload(client, ours, own_item, "ours.mp4", b"ours" * 50)
        ).status == 200

        foreign = await connect("Боря")
        await foreign.create_room()
        foreign_item = await foreign.queue_add(
            protocol.ITEM_PERSONAL, title="Секрет чужой комнаты", name="foreign.mp4"
        )
        assert (
            await resumable_upload(
                client, foreign, foreign_item, "foreign.mp4", b"foreign" * 50
            )
        ).status == 200

        public = await (await client.get("/healthz")).json()
        private = await (
            await client.get(
                "/healthz",
                headers={"Authorization": f"Bearer {ours.upload_token}"},
            )
        ).json()
        titles = [item["title"] for item in private["storage_items"]]

        assert "storage_items" not in public
        assert "upload_reserved_bytes" not in public
        assert private["room_used_bytes"] == len(b"ours" * 50)
        assert private["room_available_bytes"] == min(
            private["space_free_bytes"],
            private["room_share_bytes"] - private["room_used_bytes"],
        )
        assert "Наша серия" in titles
        assert "Секрет чужой комнаты" not in titles
        assert all(item["mine"] for item in private["storage_items"])
        assert len(private["storage_items"]) == 1

    @staticmethod
    def known_disk(monkeypatch, free_gib: int = 40) -> None:
        """Том с известными числами: настоящий диск меняется под ногами.

        Ответ сервера и расчёт в проверке спрашивают диск по отдельности,
        а на машине в это время пишут другие. Сравнение точных чисел без
        этого разъезжается раз в сто прогонов — и ищи потом.
        """
        from collections import namedtuple

        DiskUsage = namedtuple("DiskUsage", "total used free")
        total = 100 * 1024**3
        free = free_gib * 1024**3
        monkeypatch.setattr(
            media_storage.shutil, "disk_usage",
            lambda _path: DiskUsage(total, total - free, free),
        )

    async def test_health_tells_how_much_space_is_really_ours(
        self, client, monkeypatch
    ):
        """Ключевое требование: хозяин видит место роликов, а не диск машины.

        Диск тома делят с системой, журналами и файлом подкачки — наше
        там почти вдвое меньше. Пока карточка писала диск, человек видел
        «свободно 3,48 ГБ» на сервере, который примет два.
        """
        self.known_disk(monkeypatch)
        storage = client.app[STORAGE_KEY]
        payload = await (await client.get("/healthz")).json()
        place = storage.space(rooms=client.app[REGISTRY_KEY].room_count)

        assert payload["space_total_bytes"] == place.capacity
        assert payload["space_free_bytes"] == place.free
        assert payload["room_share_bytes"] == place.room_share
        assert payload["space_total_bytes"] <= payload["disk_free_bytes"]

    async def test_the_share_shrinks_as_rooms_appear(
        self, client, connect, monkeypatch
    ):
        """Комнат стало больше — доля в ответе стала меньше.

        Число комнат сервер знает сам; спрашивать его у клиента нельзя,
        да и незачем.
        """
        self.known_disk(monkeypatch)
        alone = await (await client.get("/healthz")).json()

        host = await connect("Аня")
        await host.send(protocol.CREATE_ROOM)
        await host.expect(protocol.ROOM)
        guest = await connect("Боря")
        await guest.send(protocol.CREATE_ROOM)
        await guest.expect(protocol.ROOM)
        crowded = await (await client.get("/healthz")).json()

        assert crowded["rooms"] == 2
        assert crowded["room_share_bytes"] < alone["room_share_bytes"]

    @staticmethod
    def counted_snapshot(monkeypatch, client) -> list[int]:
        """Подменить обход дерева счётчиком и запомнить, где он выполнялся."""
        storage = client.app[STORAGE_KEY]
        original = storage.usage_snapshot
        threads: list[int] = []

        def counted():
            threads.append(threading.get_ident())
            return original()

        monkeypatch.setattr(storage, "usage_snapshot", counted)
        return threads

    async def test_parallel_health_requests_share_one_media_tree_walk(
        self, client, monkeypatch
    ):
        """Одновременный публичный шквал не размножает обходы дерева.

        ``/watch/healthz`` открыт наружу без авторизации, а обход стоит
        одного ``stat`` на каждый файл. Без единого in-flight запроса
        десяток клиентов одновременно занимал диск десятью обходами.
        """
        walks = self.counted_snapshot(monkeypatch, client)

        responses = await asyncio.gather(*(client.get("/healthz") for _ in range(12)))

        assert all(response.status == 200 for response in responses)
        assert len(walks) == 1

    async def test_health_walks_the_media_tree_outside_the_event_loop(
        self, client, monkeypatch
    ):
        """Обход диска в цикле событий останавливает синхронизацию всем.

        Каталог лежит на том же томе, что и чужие службы общего VPS: пока
        обход ждёт диск, ни одна комната не получает ни команды, ни сводки.
        """
        walks = self.counted_snapshot(monkeypatch, client)

        await client.get("/healthz")

        assert walks and threading.get_ident() not in walks


class TestRoomRemovalHealth:
    async def test_final_room_removal_refreshes_warm_health_immediately(
        self, client, connect, monkeypatch
    ):
        """Удалённая комната сразу освобождает диск и опубликованную квоту."""
        host = await connect("Хозяин")
        code = await host.create_room()
        item = await host.queue_add(protocol.ITEM_PERSONAL, title="Временный ролик")
        body = b"room bytes" * 1024
        assert (await resumable_upload(client, host, item, "clip.mp4", body)).status == 200
        storage = client.app[STORAGE_KEY]
        # Фиксированная квота отделяет наш инвариант от записи других процессов
        # на общий диск машины; дерево и кеш остаются настоящими.
        monkeypatch.setattr(storage, "total_quota_bytes", 1024**3)
        cache = client.app[server_main.HEALTH_CACHE_KEY]
        monkeypatch.setattr(cache, "_ttl", 3600.0)
        before = await (await client.get("/healthz")).json()
        assert before["temporary_media_bytes"] == len(body)
        registry = client.app[REGISTRY_KEY]
        room = registry.room_of(registry.peer(host.peer_id))
        await host.send(protocol.LEAVE_ROOM)
        await host.settle()
        assert room is not None and room.emptied_at is not None
        # Точно тот переход, которым пользуется janitor; без ожидания таймера.
        room.emptied_at = -10**9
        expired = registry.drop_expired()
        assert expired == [code]
        await remove_room_resources(client.app, expired)
        assert not (storage.root / code).exists()
        after = await (await client.get("/healthz")).json()
        assert after["temporary_media_bytes"] == 0
        assert after["space_free_bytes"] == before["space_free_bytes"] + len(body)

    async def test_detach_during_grace_preserves_media_and_room(self, client, connect):
        """Смена сети ещё не удаление комнаты: ролик доступен после resume."""
        host = await connect("Хозяин")
        code = await host.create_room()
        item = await host.queue_add(protocol.ITEM_PERSONAL, title="Сохранить")
        body = b"keep through network change"
        assert (await resumable_upload(client, host, item, "clip.mp4", body)).status == 200
        registry = client.app[REGISTRY_KEY]
        storage = client.app[STORAGE_KEY]
        before = await (await client.get("/healthz")).json()
        registry.detach(host.peer_id, now=100.0)
        assert await expire_disconnected(client.app, now=100.5, grace_seconds=1.0) == 0
        assert registry.drop_expired() == []
        assert registry.room_count == 1
        assert (storage.root / code).exists()
        after = await (await client.get("/healthz")).json()
        assert after["temporary_media_bytes"] == before["temporary_media_bytes"] == len(body)
        resumed = registry.resume(
            host.resume_token, "new-transport", now=100.5, grace_seconds=1.0
        )
        assert resumed is not None and resumed.id == host.peer_id
        assert registry.room_of(resumed).code == code


class TestBroadcastResilience:
    async def test_queue_snapshots_are_ordered_and_slow_peers_send_in_parallel(
        self, client
    ):
        registry = client.app[REGISTRY_KEY]
        peer_a = Peer(id="peer-a", remote_ip="127.0.0.1")
        peer_b = Peer(id="peer-b", remote_ip="127.0.0.1")
        registry.add_peer(peer_a)
        registry.add_peer(peer_b)
        room = registry.create(peer_a)
        registry.join(room.code, peer_b)
        room.add_item(peer_a.id, protocol.ITEM_LINK, "Первый", "https://example/a")
        first_started = asyncio.Event()
        release_first = asyncio.Event()
        second_received = asyncio.Event()

        class Socket:
            closed = False

            def __init__(self, slow: bool) -> None:
                self.slow = slow
                self.frames: list[dict[str, Any]] = []

            async def send_str(self, raw: str) -> None:
                frame = protocol.decode(raw)
                if self.slow and not self.frames:
                    first_started.set()
                    await release_first.wait()
                self.frames.append(frame)
                if not self.slow and frame.get("revision") == 2:
                    second_received.set()

        slow = Socket(True)
        fast = Socket(False)
        client.app[SOCKETS_KEY].update({peer_a.id: slow, peer_b.id: fast})

        older = asyncio.create_task(broadcast_queue(client.app, room))
        await asyncio.wait_for(first_started.wait(), 1)
        # gather запускает обе доставки, поэтому быстрый peer получает кадр,
        # пока медленный ещё заблокирован.
        await asyncio.sleep(0)
        assert [frame["revision"] for frame in fast.frames] == [1]

        room.remove_item(room.queue[0].id, peer_a.id)
        newer = asyncio.create_task(broadcast_queue(client.app, room))
        await asyncio.wait_for(second_received.wait(), 1)
        assert [frame["revision"] for frame in fast.frames] == [1, 2]
        assert slow.frames == []

        release_first.set()
        await asyncio.gather(older, newer)

        assert [frame["revision"] for frame in fast.frames] == [1, 2]
        assert [frame["items"] for frame in fast.frames] == [
            [{
                "id": fast.frames[0]["items"][0]["id"],
                "kind": protocol.ITEM_LINK,
                "owner": peer_a.id,
                "owner_name": "Гость",
                "title": "Первый",
                "state": protocol.ITEM_READY,
                "progress": -1.0,
                "size": 0,
            }],
            [],
        ]

    async def test_pause_reaches_the_others_while_one_socket_hangs(self, client):
        """Ключевое требование: команда доходит до остальных сразу.

        Последовательная рассылка заставляла бы каждого следующего ждать
        таймаут предыдущего: «пауза» доезжала бы до последнего участника
        через N * timeout, а фоновая сводка задерживала бы заодно и все
        прочие комнаты — они рассылаются тем же циклом.
        """
        registry = client.app[REGISTRY_KEY]
        stuck_peer = Peer(id="peer-stuck", remote_ip="127.0.0.1")
        quick_peer = Peer(id="peer-quick", remote_ip="127.0.0.1")
        registry.add_peer(stuck_peer)
        registry.add_peer(quick_peer)
        room = registry.create(stuck_peer)
        registry.join(room.code, quick_peer)
        hanging = asyncio.Event()
        delivered = asyncio.Event()

        class Socket:
            closed = False

            def __init__(self, hangs: bool) -> None:
                self.hangs = hangs
                self.frames: list[dict[str, Any]] = []

            async def send_str(self, raw: str) -> None:
                if self.hangs:
                    hanging.set()
                    await asyncio.Event().wait()
                self.frames.append(protocol.decode(raw))
                delivered.set()

        stuck, quick = Socket(True), Socket(False)
        client.app[SOCKETS_KEY].update({stuck_peer.id: stuck, quick_peer.id: quick})

        rollout = asyncio.create_task(
            broadcast(
                client.app,
                room,
                protocol.message(protocol.PLAYBACK, action=protocol.PAUSE),
            )
        )
        await asyncio.wait_for(hanging.wait(), 1)
        # Ожидание короче SEND_TIMEOUT_SECONDS: дождаться здесь можно
        # только потому, что доставка идёт параллельно зависшей.
        await asyncio.wait_for(delivered.wait(), 1)

        assert [frame["action"] for frame in quick.frames] == [protocol.PAUSE]
        assert stuck.frames == []
        rollout.cancel()
        await asyncio.gather(rollout, return_exceptions=True)

    async def test_send_to_has_a_bounded_wait(self, monkeypatch):
        monkeypatch.setattr("app.main.SEND_TIMEOUT_SECONDS", 0.01)

        class BlockedSocket:
            closed = False

            async def send_str(self, _raw: str) -> None:
                await asyncio.Event().wait()

        await asyncio.wait_for(send_to(BlockedSocket(), protocol.message(protocol.PING)), 0.2)

    async def test_background_task_crash_is_visible_in_health(self, client):
        async def crash() -> None:
            raise RuntimeError("boom")

        task = asyncio.create_task(crash(), name="regression_crash")
        await asyncio.sleep(0)
        _background_done(client.app, task)

        response = await client.get("/healthz")
        payload = await response.json()
        assert payload["status"] == "degraded"
        assert payload["background_failures"] == ["regression_crash: RuntimeError"]

    async def test_state_loop_survives_one_os_error(self, monkeypatch):
        registry = RoomRegistry()
        peer = Peer(id="peer")
        registry.add_peer(peer)
        registry.create(peer)
        app = {REGISTRY_KEY: registry}
        recovered = asyncio.Event()
        calls = 0

        async def flaky_release(_app, _room):
            nonlocal calls
            calls += 1
            if calls == 1:
                raise OSError("temporary disk error")
            recovered.set()

        monkeypatch.setattr("app.main.STATE_BROADCAST_SECONDS", 0)
        monkeypatch.setattr("app.main.release_retired", flaky_release)
        task = asyncio.create_task(state_broadcaster(app))
        try:
            await asyncio.wait_for(recovered.wait(), 1)
        finally:
            task.cancel()
            await task

        assert calls >= 2
