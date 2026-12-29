"""Комната ждёт участника, у которого пропало окно, а не идёт без него.

Требование владельца (15.10.2026): «Пусть ставит на паузу, если кто-то
отключился, а при подключении того же автоматом продолжает». Журналы того
же дня: при переходе Steam Deck Desktop → Gaming сервер держал место
участника 13 с, при обратном — 4 с; Windows всё это время играл, и Deck
после возвращения догонял комнату перемоткой на +87 и +174 с.

Сервер настоящий (aiohttp test client), участники говорят с ним теми же
кадрами, что приложения, и каждый помнит всё, что ему пришло: важно и то,
чего не было, — лишней паузы, второго запуска. Решения проверяются по
кадрам и состоянию сервера; сроки лишь ограничивают ожидание. Конец
обработки обрыва — событие ``served`` (conftest), а не пауза в тесте.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

import pytest

aiohttp = pytest.importorskip("aiohttp", reason="сквозные тесты требуют aiohttp")

from app import protocol  # noqa: E402
from app.main import (  # noqa: E402
    REGISTRY_KEY,
    SOCKETS_KEY,
    TOKENS_KEY,
    expire_disconnected,
)
from app.rooms import DISCONNECT_GRACE_SECONDS, Room  # noqa: E402

from tests.test_end_to_end import Client, resumable_upload  # noqa: E402
from tests.test_end_to_end import client as _client_fixture  # noqa: E402

if TYPE_CHECKING:
    from tests.conftest import ServedConnections

pytestmark = pytest.mark.asyncio
client = _client_fixture  # pytest registers the imported fixture under this module name.

Frame = dict[str, Any]

SOURCE_URL = "https://example.com/fragmented.mp4"
# Комната запущена с 600-й секунды и смотрит уже полторы минуты.
START = 600.0
WATCHED_MS = 90_000
WATCHED_POSITION = START + WATCHED_MS / 1000


# ---------------------------------------------------------------- кадры


def is_playback(frame: Frame) -> bool:
    return frame["t"] == protocol.PLAYBACK


def is_start(frame: Frame) -> bool:
    """Любой кадр, после которого плееры комнаты идут."""
    return is_playback(frame) and frame["paused"] is False


def is_room_start(frame: Frame) -> bool:
    """Запуск, который сервер отдал сам, когда дождался всех."""
    return is_start(frame) and frame["action"] == protocol.PLAY and frame["by"] == ""


def pause_by(peer_id: str) -> Callable[[Frame], bool]:
    def wanted(frame: Frame) -> bool:
        return (
            is_playback(frame)
            and frame["action"] == protocol.PAUSE
            and frame["by"] == peer_id
        )

    return wanted


def of_kind(kind: str) -> Callable[[Frame], bool]:
    return lambda frame: frame["t"] == kind


def describe(frames: list[Frame]) -> list[tuple[Any, ...]]:
    return [
        (frame.get("action"), frame.get("by"), frame.get("paused"), frame.get("position"))
        for frame in frames
    ]


class Person(Client):
    """Участник, который помнит каждый кадр от сервера по порядку.

    ``Client.expect`` выбрасывает кадры, которых не ждал. Здесь они
    остаются в ``frames``: после ``settle`` (PING → PONG) там лежит всё,
    что сервер отправил этому участнику до ответа.
    """

    def __init__(self, socket: Any, name: str) -> None:
        super().__init__(socket)
        self.name = name
        self.frames: list[Frame] = []

    async def expect(self, kind: str, *, timeout: float = 5.0) -> Frame:
        return await self.until(
            of_kind(kind), since=len(self.frames), what=kind, timeout=timeout
        )

    async def until(
        self,
        wanted: Callable[[Frame], bool],
        *,
        since: int,
        what: str = "",
        timeout: float = 5.0,
    ) -> Frame:
        """Первый кадр после ``since``, подходящий под ``wanted``; нет — дождаться."""
        for frame in self.frames[since:]:
            if wanted(frame):
                return frame

        async def wait() -> Frame:
            while True:
                message = await self.socket.receive()
                if message.type != aiohttp.WSMsgType.TEXT:
                    raise AssertionError(f"{self.name}: соединение закрылось: {message.type}")
                frame = protocol.decode(message.data)
                self.observe(frame)
                self.frames.append(frame)
                if wanted(frame):
                    return frame

        try:
            return await asyncio.wait_for(wait(), timeout)
        except asyncio.TimeoutError:  # на 3.10 это не встроенный TimeoutError
            raise AssertionError(f"{self.name} не дождался кадра «{what}»") from None

    def since(
        self, mark: int, wanted: Callable[[Frame], bool] = is_playback
    ) -> list[Frame]:
        """Кадры после отметки ``mark``; по умолчанию — команды просмотра."""
        return [frame for frame in self.frames[mark:] if wanted(frame)]


class Crowd:
    """Участники одной комнаты на общем тестовом сервере."""

    def __init__(self, test_client: Any) -> None:
        self.client = test_client
        self.sockets: list[Any] = []

    async def person(self, name: str) -> Person:
        socket = await self.client.ws_connect("/ws")
        self.sockets.append(socket)
        return Person(socket, name)

    async def join(self, name: str) -> Person:
        person = await self.person(name)
        await person.hello(name)
        return person

    async def come_back(self, gone: Person, *, handoff: bool = False) -> tuple[Person, Frame]:
        """Тот же участник по своему пропуску: новое соединение или новый процесс."""
        person = await self.person(gone.name)
        await person.send(
            protocol.HELLO,
            version=protocol.PROTOCOL_VERSION,
            name=gone.name,
            resume_token=gone.resume_token,
            **({"handoff": True} if handoff else {}),
        )
        welcome = await person.expect(protocol.WELCOME)
        assert welcome["peer_id"] == gone.peer_id, f"{gone.name} вернулся чужим участником"
        person.peer_id = welcome["peer_id"]
        person.upload_token = welcome.get("upload_token", "")
        person.resume_token = welcome.get("resume_token", "")
        restored = await person.expect(protocol.ROOM)
        person.room_code = restored["code"]
        return person, restored


@pytest.fixture
async def crowd(client):
    people = Crowd(client)
    yield people
    for socket in people.sockets:
        if not socket.closed:
            await socket.close()


async def drop(person: Person, served: ServedConnections) -> None:
    """Связь оборвалась без LEAVE; дождаться, пока сервер это обработает."""
    finished = served.finished
    await person.socket.close()
    await served.until(finished + 1)


def room_of(test_client: Any, person: Person) -> Room:
    registry = test_client.app[REGISTRY_KEY]
    room = registry.room_of(registry.peer(person.peer_id))
    assert room is not None
    return room


async def report(person: Person, source: Frame, state: str, intent: int) -> None:
    await person.send(
        protocol.DOWNLOAD_REPORT,
        state=state,
        share=1.0 if state == protocol.DOWNLOAD_READY else 0.3,
        revision=source["revision"],
        intent=intent,
        bytes=3_000,
        total=10_000,
        speed=500,
    )
    await person.settle()


async def gathered(crowd: Crowd, *names: str) -> tuple[list[Person], Frame]:
    """Хозяин и гости в комнате, ролик включён, но ещё не запускали."""
    host = await crowd.join(names[0])
    code = await host.create_room()
    guests = [await crowd.join(name) for name in names[1:]]
    for guest in guests:
        await guest.join_room(code)
    await host.settle()
    await host.send(protocol.SET_SOURCE, kind=protocol.SOURCE_URL, url=SOURCE_URL)
    source = await host.expect(protocol.SOURCE)
    for guest in guests:
        await guest.expect(protocol.SOURCE)
    return [host, *guests], source


async def playing(
    test_client: Any,
    crowd: Crowd,
    *names: str,
    copies: tuple[str, ...] = (),
    watched_ms: int = WATCHED_MS,
) -> tuple[list[Person], Frame, Room, Frame]:
    """Все готовы, комната запущена с 600-й секунды и смотрит ``watched_ms``.

    ``copies`` — что у каждого на диске; по умолчанию у всех полный файл.
    Отрицательное ``watched_ms`` — назначенный момент запуска ещё впереди.
    """
    people, source = await gathered(crowd, *names)
    host = people[0]
    mark = len(host.frames)
    await host.send(protocol.CONTROL, action=protocol.SEEK, position=START)
    seek = await host.until(
        lambda frame: is_playback(frame) and frame["action"] == protocol.SEEK,
        since=mark,
        what="перемотки",
    )
    for person, state in zip(
        people, copies or (protocol.DOWNLOAD_READY,) * len(people), strict=True
    ):
        await report(person, source, state, seek["intent"])
    mark = len(host.frames)
    await host.send(protocol.CONTROL, action=protocol.PLAY, position=START)
    started = await host.until(is_room_start, since=mark, what="запуска")
    for person in people:
        await person.until(is_room_start, since=0, what="запуска")
        await person.settle()
    room = room_of(test_client, host)
    assert room.playback.paused is False
    # Опорная точка запуска отодвигается: столько комната уже смотрит.
    room.playback.at_mono_ms -= watched_ms
    return people, source, room, started


def only_pause(person: Person, mark: int, gone: Person) -> Frame:
    """Единственная команда просмотра после ``mark`` — пауза из-за ``gone``."""
    seen = person.since(mark)
    assert len(seen) == 1 and pause_by(gone.peer_id)(seen[0]), (
        f"{person.name}: вместо одной паузы из-за {gone.name} пришло {describe(seen)}"
    )
    frame = seen[0]
    assert frame["paused"] is True
    assert frame["pending"] is True
    assert frame["auto_resume"] is True
    return frame


# ---------------------------------------------------------------- обрыв


class TestDisconnectHoldsTheRoom:
    """Обрыв без выхода из комнаты: все встают, вернувшийся продолжает сам."""

    @pytest.mark.parametrize(
        ("watched_ms", "expected", "tolerance"),
        [
            pytest.param(WATCHED_MS, WATCHED_POSITION, 5.0, id="смотрели-полторы-минуты"),
            pytest.param(-60_000, START, 0.001, id="обрыв-до-назначенного-запуска"),
        ],
    )
    async def test_drop_pauses_everyone_and_the_return_resumes_once(
        self, client, crowd, served, watched_ms, expected, tolerance
    ):
        """Ключевое требование: обрыв ставит паузу всем, возвращение — продолжает.

        Боря смотрел с полной копией и пропал без LEAVE — смена режима Деки,
        сон, падение приложения. Раньше Аня смотрела дальше, а Боря, вернувшись,
        догонял комнату перемоткой на десятки секунд. Теперь Аня сразу
        получает паузу от имени Бори там, где комната смотрела, — не у точки
        запуска и не дальше назначенного начала. Боря возвращается тем же
        процессом по пропуску, окно у него на месте, и комната продолжает
        ровно один раз с того же места; повторный JOIN приложения ничего не
        перезапускает.
        """
        (host, guest), _source, room, started = await playing(
            client, crowd, "Аня", "Боря", watched_ms=watched_ms
        )
        mark = len(host.frames)

        await drop(guest, served)
        await host.settle()

        pause = only_pause(host, mark, guest)
        assert guest.peer_id not in client.app[SOCKETS_KEY]
        assert guest.upload_token not in client.app[TOKENS_KEY]
        assert client.app[REGISTRY_KEY].peer(guest.peer_id).disconnected_at is not None
        assert pause["intent"] == started["intent"] + 1
        assert pause["position"] == pytest.approx(expected, abs=tolerance), (
            "комната встала не там, где смотрела"
        )
        members = host.since(mark, of_kind(protocol.PEERS_STATE))
        assert members, (
            f"Аня не узнала, кого ждёт комната: {[frame['t'] for frame in host.frames[mark:]]} {served.errors}"
        )
        awaited = {row["id"]: row["awaited"] for row in members[-1]["peers"]}
        assert awaited == {host.peer_id: False, guest.peer_id: True}
        assert room.playback.paused is True

        back, restored = await crowd.come_back(guest)
        assert restored["playback"]["position"] == pytest.approx(pause["position"])
        assert restored["playback"]["intent"] == pause["intent"]
        resumed = await host.until(is_room_start, since=mark, what="продолжения")
        await back.until(is_room_start, since=0, what="продолжения")
        # Приложение после восстановления заново просит снимок комнаты.
        await back.send(protocol.JOIN_ROOM, code=back.room_code)
        await back.expect(protocol.ROOM)
        await back.settle()
        await host.settle()

        assert resumed["position"] == pytest.approx(pause["position"])
        assert resumed["intent"] == pause["intent"]
        assert resumed["pending"] is False
        assert len(host.since(mark, is_start)) == 1, describe(host.since(mark))
        assert len(back.since(0, is_start)) == 1, describe(back.since(0))
        assert room.playback.paused is False
        assert room.playback.pending is False

    async def test_partial_copy_returns_and_reports_its_window_first(
        self, client, crowd, served
    ):
        """Вернувшийся с частичной копией сначала докладывает окно у места паузы.

        Окно Бори относилось к месту запуска. Пауза открыла новый номер
        барьера, и доклад с прежним номером — запоздавший, от прежнего
        места — запустить комнату не может. Запуск уходит один раз, когда
        Боря доложил окно у нынешнего номера.
        """
        (host, guest), source, _room, started = await playing(
            client, crowd, "Аня", "Боря",
            copies=(protocol.DOWNLOAD_READY, protocol.DOWNLOAD_PLAYABLE),
        )
        mark = len(host.frames)
        await drop(guest, served)
        await host.settle()
        pause = only_pause(host, mark, guest)

        back, restored = await crowd.come_back(guest)
        await back.settle()
        await host.settle()
        assert host.since(mark, is_start) == [], "Боря вернулся без окна, а комната пошла"

        await report(back, source, protocol.DOWNLOAD_PLAYABLE, started["intent"])
        await host.settle()
        assert host.since(mark, is_start) == [], "окно прежнего номера запустило комнату"

        await report(back, source, protocol.DOWNLOAD_PLAYABLE, restored["playback"]["intent"])
        resumed = await host.until(is_room_start, since=mark, what="продолжения")
        await host.settle()
        assert resumed["position"] == pytest.approx(pause["position"])
        assert len(host.since(mark, is_start)) == 1, describe(host.since(mark))

    async def test_two_dropped_the_room_waits_for_both(self, client, crowd, served):
        """Пропали двое — пауза одна, и комната ждёт обоих.

        Вернулся Боря — Веры всё ещё нет, комната стоит. Вернулась Вера —
        запуск уходит всем один раз.
        """
        (host, borya, vera), _source, _room, _started = await playing(
            client, crowd, "Аня", "Боря", "Вера"
        )
        mark = len(host.frames)
        await drop(borya, served)
        await drop(vera, served)
        await host.settle()
        pause = only_pause(host, mark, borya)

        borya_back, _ = await crowd.come_back(borya)
        await borya_back.settle()
        await host.settle()
        assert host.since(mark, is_start) == [], "комната пошла, пока Веры нет"

        vera_back, _ = await crowd.come_back(vera)
        resumed = await host.until(is_room_start, since=mark, what="продолжения")
        for person in (borya_back, vera_back):
            await person.until(is_room_start, since=0, what="продолжения")
            await person.settle()
        await host.settle()
        assert resumed["position"] == pytest.approx(pause["position"])
        assert len(host.since(mark, is_start)) == 1, describe(host.since(mark))
        assert len(borya_back.since(0, is_start)) == 1, describe(borya_back.since(0))
        assert len(vera_back.since(0, is_start)) == 1, describe(vera_back.since(0))


# ---------------------------------------------------------------- смена режима


class TestModeSwitchHoldsTheRoom:
    """Смена режима Steam Deck: прежний процесс уходит, новый приходит без окна."""

    async def test_room_stops_at_prepare_and_waits_for_the_new_window(
        self, client, crowd, served
    ):
        """Ключевое требование: комната встаёт, пока прежний процесс ещё на связи.

        Дека подтвердила передачу (HANDOFF_PREPARE): окна у неё уже нет,
        хотя соединение живо. Аня получает паузу сразу, а не когда закроется
        старое соединение, и закрытие второй паузы не добавляет. Запоздавший
        «готов» прежнего процесса комнату не запускает. Новый процесс
        входит с билетом передачи и пустой загрузкой — комната ждёт его
        доклада и только после него продолжает, один раз.
        """
        (host, guest), source, _room, started = await playing(client, crowd, "Аня", "Боря")
        mark = len(host.frames)
        await guest.send(protocol.HANDOFF_PREPARE)
        await guest.expect(protocol.HANDOFF_READY)
        await guest.settle()
        await host.settle()

        peer = client.app[REGISTRY_KEY].peer(guest.peer_id)
        assert peer is not None and peer.disconnected_at is None
        pause = only_pause(host, mark, guest)
        assert pause["intent"] == started["intent"] + 1
        assert pause["position"] == pytest.approx(WATCHED_POSITION, abs=5.0)

        await report(guest, source, protocol.DOWNLOAD_READY, pause["intent"])
        await host.settle()
        assert host.since(mark, is_start) == [], "«готов» уходящего процесса запустил комнату"

        await drop(guest, served)
        await host.settle()
        assert len(host.since(mark)) == 1, (
            f"закрытие прежнего процесса добавило команды: {describe(host.since(mark))}"
        )

        moved, restored = await crowd.come_back(guest, handoff=True)
        await moved.send(protocol.HANDOFF_COMPLETE)
        await moved.settle()
        await host.settle()
        assert restored["playback"]["paused"] is True
        assert host.since(mark, is_start) == [], "новый процесс без окна запустил комнату"

        await report(moved, source, protocol.DOWNLOAD_READY, restored["playback"]["intent"])
        resumed = await host.until(is_room_start, since=mark, what="продолжения")
        await moved.until(is_room_start, since=0, what="продолжения")
        await moved.settle()
        await host.settle()
        assert resumed["position"] == pytest.approx(pause["position"])
        assert len(host.since(mark, is_start)) == 1, describe(host.since(mark))
        assert len(moved.since(0, is_start)) == 1, describe(moved.since(0))

    async def test_new_process_arrives_before_the_old_socket_closes(
        self, client, crowd, served
    ):
        """Новый процесс успел раньше, чем закрылось соединение прежнего.

        Сервер сам закрывает вытесненное соединение; его закрытие не
        выглядит обрывом. Пауза одна, запуск — после доклада нового окна.
        """
        (host, guest), source, _room, _started = await playing(client, crowd, "Аня", "Боря")
        mark = len(host.frames)
        await guest.send(protocol.HANDOFF_PREPARE)
        await guest.expect(protocol.HANDOFF_READY)
        finished = served.finished

        moved, restored = await crowd.come_back(guest, handoff=True)
        await served.until(finished + 1)
        await moved.settle()
        await host.settle()
        pause = only_pause(host, mark, guest)
        assert restored["playback"]["paused"] is True

        await report(moved, source, protocol.DOWNLOAD_READY, restored["playback"]["intent"])
        resumed = await host.until(is_room_start, since=mark, what="продолжения")
        await host.settle()
        assert resumed["position"] == pytest.approx(pause["position"])
        assert len(host.since(mark, is_start)) == 1, describe(host.since(mark))

    async def test_cancelled_switch_resumes_by_itself(self, client, crowd):
        """Передумал менять режим — окно на месте, комната идёт дальше сама."""
        (host, guest), _source, _room, _started = await playing(client, crowd, "Аня", "Боря")
        mark = len(host.frames)
        await guest.send(protocol.HANDOFF_PREPARE)
        await guest.expect(protocol.HANDOFF_READY)
        await guest.settle()
        await host.settle()
        pause = only_pause(host, mark, guest)

        await guest.send(protocol.HANDOFF_CANCEL)
        resumed = await host.until(is_room_start, since=mark, what="продолжения")
        await guest.settle()
        await host.settle()
        assert resumed["position"] == pytest.approx(pause["position"])
        assert len(host.since(mark, is_start)) == 1, describe(host.since(mark))
        peer = client.app[REGISTRY_KEY].peer(guest.peer_id)
        assert peer is not None and peer.handoff_deadline is None


# ---------------------------------------------------------------- решения хозяина


class TestHostDecidesWhileHeIsAway:
    """Пока Бори нет, хозяин нажимает кнопки — возвращение их не отменяет."""

    async def test_host_pause_while_away_is_kept_after_the_return(
        self, client, crowd, served
    ):
        """Хозяин поставил паузу сам — вернувшийся Боря комнату не запускает.

        «Играть» после возвращения запускает сразу: окна у всех на месте.
        """
        (host, guest), _source, room, _started = await playing(client, crowd, "Аня", "Боря")
        mark = len(host.frames)
        await drop(guest, served)
        await host.settle()
        pause = only_pause(host, mark, guest)

        await host.send(protocol.CONTROL, action=protocol.PAUSE, position=pause["position"])
        await host.until(pause_by(host.peer_id), since=mark, what="хозяйской паузы")
        back, _ = await crowd.come_back(guest)
        await back.settle()
        await host.settle()
        assert host.since(mark, is_start) == [], (
            "хозяин поставил паузу, а возвращение Бори запустило комнату"
        )
        assert room.playback.paused is True

        await host.send(protocol.CONTROL, action=protocol.PLAY, position=pause["position"])
        resumed = await host.until(is_start, since=mark, what="запуска")
        await host.settle()
        assert resumed["position"] == pytest.approx(pause["position"])
        assert len(host.since(mark, is_start)) == 1, describe(host.since(mark))

    async def test_play_on_a_standing_room_waits_for_the_one_away(
        self, client, crowd, served
    ):
        """Ключевое требование: «Играть», пока Бори нет, ждёт его возвращения.

        Комната стояла на хозяйской паузе, и Боря отвалился — пауза уже
        стоит, лишней не нужно. Хозяин жмёт «Играть»: раньше комната шла без
        Бори, потому что отключённого никто не ждал. Теперь запуск держится
        (``hold_start``) и уходит, когда Боря вернулся.
        """
        (host, guest), _source, room, _started = await playing(client, crowd, "Аня", "Боря")
        paused_at = len(host.frames)
        await host.send(protocol.CONTROL, action=protocol.PAUSE, position=650.0)
        await host.until(pause_by(host.peer_id), since=paused_at, what="хозяйской паузы")
        mark = len(host.frames)
        await drop(guest, served)
        await host.settle()
        assert host.since(mark) == [], "на стоящей комнате обрыв прислал команду"

        await host.send(protocol.CONTROL, action=protocol.PLAY, position=650.0)
        await host.settle()
        assert host.since(mark, is_start) == [], "«Играть» запустило комнату без Бори"
        assert room.playback.pending is True
        assert room.playback.auto_resume is True

        back, _ = await crowd.come_back(guest)
        resumed = await host.until(is_room_start, since=mark, what="продолжения")
        await back.until(is_room_start, since=0, what="продолжения")
        await back.settle()
        await host.settle()
        assert resumed["position"] == pytest.approx(650.0)
        assert len(host.since(mark, is_start)) == 1, describe(host.since(mark))

    async def test_play_during_the_hold_keeps_waiting_at_the_held_place(
        self, client, crowd, served
    ):
        """«Играть», пока комната ждёт Борю, — ждёт дальше; место держит сервер."""
        (host, guest), _source, _room, _started = await playing(client, crowd, "Аня", "Боря")
        mark = len(host.frames)
        await drop(guest, served)
        await host.settle()
        pause = only_pause(host, mark, guest)

        # Плеер Ани мог уйти чуть дальше места паузы.
        await host.send(protocol.CONTROL, action=protocol.PLAY, position=pause["position"] + 30)
        await host.settle()
        assert host.since(mark, is_start) == [], "«Играть» запустило комнату без Бори"

        back, _ = await crowd.come_back(guest)
        resumed = await host.until(is_room_start, since=mark, what="продолжения")
        await back.settle()
        await host.settle()
        assert resumed["position"] == pytest.approx(pause["position"])
        assert len(host.since(mark, is_start)) == 1, describe(host.since(mark))


# ---------------------------------------------------------------- конец ожидания


class TestTheRoomStopsWaiting:
    """Ожидание кончается: не вернулся за льготный срок или хозяин не ждёт."""

    async def test_not_returned_within_grace_leaves_and_the_room_goes_on(
        self, client, crowd, served
    ):
        """Боря не вернулся за льготный срок — он уходит, комната продолжает."""
        (host, guest), _source, room, _started = await playing(client, crowd, "Аня", "Боря")
        mark = len(host.frames)
        await drop(guest, served)
        await host.settle()
        pause = only_pause(host, mark, guest)
        peer = client.app[REGISTRY_KEY].peer(guest.peer_id)
        assert peer is not None and peer.disconnected_at is not None

        assert await expire_disconnected(
            client.app,
            now=peer.disconnected_at + DISCONNECT_GRACE_SECONDS - 1,
            grace_seconds=DISCONNECT_GRACE_SECONDS,
        ) == 0
        await host.settle()
        assert host.since(mark, is_start) == [], "комната пошла раньше срока"

        assert await expire_disconnected(
            client.app,
            now=peer.disconnected_at + DISCONNECT_GRACE_SECONDS,
            grace_seconds=DISCONNECT_GRACE_SECONDS,
        ) == 1
        assert client.app[REGISTRY_KEY].peer(guest.peer_id) is None
        assert guest.peer_id not in client.app[SOCKETS_KEY]
        assert guest.upload_token not in client.app[TOKENS_KEY]
        resumed = await host.until(is_room_start, since=mark, what="продолжения")
        await host.settle()
        left = host.since(mark, of_kind(protocol.PEER_LEFT))
        assert [frame["peer_id"] for frame in left] == [guest.peer_id]
        assert host.frames.index(left[0]) < host.frames.index(resumed)
        assert resumed["position"] == pytest.approx(pause["position"])
        assert len(host.since(mark, is_start)) == 1, describe(host.since(mark))
        assert room.member_ids == [host.peer_id]

    async def test_switch_that_never_arrives_is_awaited_up_to_its_limit(
        self, client, crowd, served
    ):
        """Передачу сеанса ждут дольше обычного обрыва — до её предела."""
        (host, guest), _source, _room, _started = await playing(client, crowd, "Аня", "Боря")
        mark = len(host.frames)
        await guest.send(protocol.HANDOFF_PREPARE)
        await guest.expect(protocol.HANDOFF_READY)
        await drop(guest, served)
        await host.settle()
        pause = only_pause(host, mark, guest)
        peer = client.app[REGISTRY_KEY].peer(guest.peer_id)
        assert peer is not None and peer.disconnected_at is not None
        assert peer.handoff_deadline is not None

        assert await expire_disconnected(
            client.app,
            now=peer.disconnected_at + 2 * DISCONNECT_GRACE_SECONDS,
            grace_seconds=DISCONNECT_GRACE_SECONDS,
        ) == 0
        await host.settle()
        assert host.since(mark, is_start) == [], "комната не дождалась смены режима"

        assert await expire_disconnected(
            client.app,
            now=peer.handoff_deadline + 1,
            grace_seconds=DISCONNECT_GRACE_SECONDS,
        ) == 1
        resumed = await host.until(is_room_start, since=mark, what="продолжения")
        await host.settle()
        assert resumed["position"] == pytest.approx(pause["position"])
        assert len(host.since(mark, is_start)) == 1, describe(host.since(mark))

    async def test_host_override_goes_on_and_a_new_drop_pauses_again(
        self, client, crowd, served
    ):
        """«Не ждать» отпускает раньше срока; новое пропадание — снова пауза.

        «Не ждать», опоздавшее к прежнему номеру барьера, не отпускает ничего.
        Хозяин отпустил это ожидание, а не будущие: вернувшийся и снова
        пропавший Боря снова останавливает комнату.
        """
        (host, guest), _source, room, started = await playing(client, crowd, "Аня", "Боря")
        mark = len(host.frames)
        await drop(guest, served)
        await host.settle()
        pause = only_pause(host, mark, guest)

        await host.send(protocol.BUFFER_OVERRIDE, intent=started["intent"])
        await host.settle()
        assert host.since(mark, is_start) == [], "«не ждать» к прежнему барьеру отпустило комнату"

        await host.send(protocol.BUFFER_OVERRIDE, intent=pause["intent"])
        resumed = await host.until(is_room_start, since=mark, what="продолжения")
        await host.settle()
        assert resumed["position"] == pytest.approx(pause["position"])

        back, restored = await crowd.come_back(guest)
        await back.settle()
        await host.settle()
        assert restored["playback"]["paused"] is False
        assert len(host.since(mark, is_start)) == 1, "возвращение запустило комнату второй раз"
        assert room.playback.paused is False

        again = len(host.frames)
        await drop(back, served)
        await host.settle()
        only_pause(host, again, back)

    async def test_earlier_start_without_him_does_not_skip_his_drop(
        self, crowd, served
    ):
        """Хозяин когда-то начал без Бори — обрыв Бори всё равно ждут.

        «Начать не дожидаясь» относилось к прежнему ожиданию. Пропав, Боря
        снова ждётся: комната не продолжает сразу после паузы и после его
        возвращения тоже ждёт окна.
        """
        (host, guest), source = await gathered(crowd, "Аня", "Боря")
        intent = source["playback"]["intent"]
        await report(host, source, protocol.DOWNLOAD_READY, intent)
        await report(guest, source, protocol.DOWNLOAD_RUNNING, intent)
        first = len(host.frames)
        await host.send(protocol.CONTROL, action=protocol.PLAY, position=0.0)
        await host.settle()
        assert host.since(first, is_start) == []
        await host.send(protocol.BUFFER_OVERRIDE, intent=intent)
        await host.until(is_room_start, since=first, what="запуска без Бори")
        await host.settle()

        mark = len(host.frames)
        await drop(guest, served)
        await host.settle()
        pause = only_pause(host, mark, guest)

        back, restored = await crowd.come_back(guest)
        await back.settle()
        await host.settle()
        assert host.since(mark, is_start) == [], (
            "прежнее «не ждать» запустило комнату без окна Бори"
        )
        await report(back, source, protocol.DOWNLOAD_PLAYABLE, restored["playback"]["intent"])
        resumed = await host.until(is_room_start, since=mark, what="продолжения")
        await host.settle()
        assert resumed["position"] == pytest.approx(pause["position"])
        assert len(host.since(mark, is_start)) == 1, describe(host.since(mark))


# ---------------------------------------------------------------- без паузы


class TestNoHoldWithoutReason:
    """Паузу ставит только пропавшее окно в идущей комнате."""

    async def test_explicit_leave_does_not_pause(self, client, crowd, served):
        """Вышел сам — комната его не ждёт и не встаёт."""
        (host, guest), _source, room, _started = await playing(client, crowd, "Аня", "Боря")
        mark = len(host.frames)
        await guest.send(protocol.LEAVE_ROOM)
        await host.until(of_kind(protocol.PEER_LEFT), since=mark, what="ухода Бори")
        await drop(guest, served)
        await host.settle()

        assert host.since(mark) == [], f"ушедший сам остановил комнату: {describe(host.since(mark))}"
        assert room.playback.paused is False
        assert room.playback.pending is False

    @pytest.mark.parametrize("state", ["без ролика", "на паузе", "ещё не запускали"])
    async def test_drop_in_a_standing_room_sends_nothing(
        self, client, crowd, served, state
    ):
        """Стоящую комнату ставить на паузу незачем, и возвращение её не запускает."""
        if state == "без ролика":
            host = await crowd.join("Аня")
            code = await host.create_room()
            guest = await crowd.join("Боря")
            await guest.join_room(code)
        elif state == "ещё не запускали":
            (host, guest), source = await gathered(crowd, "Аня", "Боря")
            for person in (host, guest):
                await report(person, source, protocol.DOWNLOAD_READY, source["playback"]["intent"])
        else:
            (host, guest), _source, _room, _started = await playing(
                client, crowd, "Аня", "Боря"
            )
            paused_at = len(host.frames)
            await host.send(protocol.CONTROL, action=protocol.PAUSE, position=650.0)
            await host.until(pause_by(host.peer_id), since=paused_at, what="хозяйской паузы")
        await host.settle()
        mark = len(host.frames)

        await drop(guest, served)
        await host.settle()
        assert host.since(mark) == [], f"обрыв прислал команды: {describe(host.since(mark))}"

        back, restored = await crowd.come_back(guest)
        await back.settle()
        await host.settle()
        assert host.since(mark) == [], "возвращение запустило стоящую комнату"
        assert back.since(0) == []
        assert restored["playback"]["paused"] is True


# ---------------------------------------------------------------- хозяин пропал


class TestHostDropsHimself:
    async def test_host_drop_pauses_the_guests_and_his_return_resumes(
        self, client, crowd, served
    ):
        """Пропал сам хозяин — встают оба гостя; вернулся — комната идёт дальше.

        Права хозяина остаются за ним: вернувшись тем же участником, он
        по-прежнему хозяин.
        """
        (host, borya, vera), _source, _room, _started = await playing(
            client, crowd, "Аня", "Боря", "Вера"
        )
        marks = {person.name: len(person.frames) for person in (borya, vera)}
        await drop(host, served)
        pauses = []
        for person in (borya, vera):
            await person.settle()
            pauses.append(only_pause(person, marks[person.name], host))
        assert pauses[0]["position"] == pauses[1]["position"]

        back, restored = await crowd.come_back(host)
        assert restored["host"] == host.peer_id
        for person in (borya, vera):
            resumed = await person.until(
                is_room_start, since=marks[person.name], what="продолжения"
            )
            await person.settle()
            assert resumed["position"] == pytest.approx(pauses[0]["position"])
            assert len(person.since(marks[person.name], is_start)) == 1, (
                describe(person.since(marks[person.name]))
            )
        await back.until(is_room_start, since=0, what="продолжения")
        await back.settle()
        assert len(back.since(0, is_start)) == 1, describe(back.since(0))


# ---------------------------------------------------------------- доклад о ролике


class TestLateClipProgress:
    """Доклад о подготовке ролика, который уже ушёл из очереди, — не ошибка."""

    async def test_progress_after_the_clip_became_the_source_is_not_an_error(
        self, client, crowd
    ):
        """Ключевое требование: успешная отправка не заканчивается ошибкой.

        Журнал Windows 15.10: сервер дочитал файл и сам сделал ролик
        источником, пока последний процент загрузки шёл по WebSocket.
        Опоздавший доклад получал «Этого ролика в очереди уже нет.» сразу
        после успешной отправки. Теперь он тихо пропускается и очередь не
        трогает.
        """
        host = await crowd.join("Аня")
        code = await host.create_room()
        guest = await crowd.join("Боря")
        await guest.join_room(code)
        item = await host.queue_add(protocol.ITEM_PERSONAL, title="Своё")
        response = await resumable_upload(client, host, item, "own.mp4", b"own video bytes")
        assert response.status == 200
        source = await host.expect(protocol.SOURCE)
        room = room_of(client, host)
        assert room.queue == []
        revision = room.queue_revision
        mark = len(host.frames)

        await host.send(
            protocol.QUEUE_PROGRESS, id=item, state=protocol.ITEM_UPLOADING, progress=0.99
        )
        await host.settle()

        errors = host.since(mark, of_kind(protocol.ERROR))
        assert errors == [], f"владелец увидел отказ после успешной отправки: {errors}"
        assert room.queue == []
        assert room.queue_revision == revision
        assert room.source.url == source["url"]

    async def test_progress_about_a_removed_clip_is_skipped_but_a_strangers_is_refused(
        self, client, crowd
    ):
        """Убранный ролик — молча мимо; доклад о чужом ролике — по-прежнему отказ."""
        host = await crowd.join("Аня")
        code = await host.create_room()
        guest = await crowd.join("Боря")
        await guest.join_room(code)
        removed = await host.queue_add(protocol.ITEM_PERSONAL, title="Передумал")
        kept = await host.queue_add(protocol.ITEM_PERSONAL, title="Оставил")
        await host.send(protocol.QUEUE_REMOVE, id=removed)
        await host.expect(protocol.QUEUE)
        room = room_of(client, host)
        revision = room.queue_revision
        mark = len(host.frames)

        await host.send(
            protocol.QUEUE_PROGRESS, id=removed, state=protocol.ITEM_PREPARING, progress=0.5
        )
        await host.settle()
        errors = host.since(mark, of_kind(protocol.ERROR))
        assert errors == [], f"доклад об убранном ролике получил отказ: {errors}"
        assert room.queue_revision == revision
        assert [entry.id for entry in room.queue] == [kept]

        await guest.send(
            protocol.QUEUE_PROGRESS, id=kept, state=protocol.ITEM_FAILED, progress=-1
        )
        error = await guest.expect(protocol.ERROR)
        assert error["code"] == protocol.ERR_NOT_OWNER

    @pytest.mark.parametrize("progress_first", [True, False], ids=["progress-before-handoff", "progress-during-handoff"])
    async def test_uploaded_clip_progress_and_handoff_share_one_room(
        self, client, crowd, served, progress_first
    ):
        """Оба клиента делят источник и очередь, пока один переносит сеанс.

        Последний доклад загрузки может прийти перед передачей или уже после
        паузы. Он не меняет источник, барьер и очередь; команда хозяина
        «Играть» во время передачи не обходит ожидание второго окна.
        """
        host = await crowd.join("Аня")
        code = await host.create_room()
        guest = await crowd.join("Боря")
        await guest.join_room(code)

        item = await host.queue_add(protocol.ITEM_PERSONAL, title="Своё")
        response = await resumable_upload(client, host, item, "shared.mp4", b"shared video bytes")
        assert response.status == 200
        source = await host.expect(protocol.SOURCE)
        await guest.expect(protocol.SOURCE)
        room = room_of(client, host)
        assert room.queue == []
        revision = room.queue_revision

        await host.send(protocol.CONTROL, action=protocol.SEEK, position=START)
        seek = await host.until(
            lambda frame: is_playback(frame) and frame["action"] == protocol.SEEK,
            since=len(host.frames),
            what="перемотки своего ролика",
        )
        for person in (host, guest):
            await report(person, source, protocol.DOWNLOAD_READY, seek["intent"])
        await host.send(protocol.CONTROL, action=protocol.PLAY, position=START)
        await host.until(is_room_start, since=len(host.frames), what="запуска своего ролика")
        await guest.until(is_room_start, since=0, what="запуска своего ролика")
        await host.settle()
        await guest.settle()
        room.playback.at_mono_ms -= WATCHED_MS
        mark = len(host.frames)

        async def late_progress() -> None:
            await host.send(
                protocol.QUEUE_PROGRESS,
                id=item,
                state=protocol.ITEM_UPLOADING,
                progress=0.99,
            )
            await host.settle()

        if progress_first:
            await late_progress()
        await guest.send(protocol.HANDOFF_PREPARE)
        await guest.expect(protocol.HANDOFF_READY)
        if not progress_first:
            await late_progress()
        await host.settle()
        pause = only_pause(host, mark, guest)

        await host.send(protocol.CONTROL, action=protocol.PLAY, position=pause["position"])
        await host.settle()
        assert host.since(mark, is_start) == [], "хозяин запустил ролик без Бори"
        host_play = [
            frame for frame in host.since(mark)
            if frame["action"] == protocol.PLAY and frame["by"] == host.peer_id
        ]
        assert len(host_play) == 1 and host_play[0]["paused"] is True
        await drop(guest, served)
        await host.settle()
        assert len(host.since(mark, pause_by(guest.peer_id))) == 1
        assert host.since(mark, is_start) == []

        moved, restored = await crowd.come_back(guest, handoff=True)
        await moved.send(protocol.HANDOFF_COMPLETE)
        await moved.settle()
        await host.settle()
        assert host.since(mark, is_start) == [], "новый процесс без окна запустил ролик"
        await report(moved, source, protocol.DOWNLOAD_READY, restored["playback"]["intent"])
        resumed = await host.until(is_room_start, since=mark, what="продолжения")
        await moved.until(is_room_start, since=0, what="продолжения")
        await host.settle()
        await moved.settle()

        assert resumed["position"] == pytest.approx(pause["position"])
        assert len(host.since(mark, is_start)) == 1, describe(host.since(mark))
        assert host.since(mark, of_kind(protocol.ERROR)) == []
        assert room.queue == []
        assert room.queue_revision == revision
        assert room.source.url == source["url"]
