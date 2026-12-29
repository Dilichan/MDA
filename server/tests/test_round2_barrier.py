"""Барьер протокола 13 на настоящих WebSocket: поломки второго взлома.

Сервер настоящий (aiohttp test client), участники говорят с ним теми же
кадрами, что приложения. Каждая проверка описывает то, что видел человек
в комнате; на коде до исправления она падала.
"""

from __future__ import annotations

from typing import Any

import pytest

pytest.importorskip("aiohttp", reason="сквозные тесты требуют aiohttp")

from app import main as server_main
from app import protocol
from app.main import REGISTRY_KEY

from tests.test_end_to_end import client, connect  # noqa: F401

pytestmark = pytest.mark.asyncio

SOURCE_URL = "https://example.com/fragmented.mp4"


async def room_with_source(connect):  # noqa: F811
    """Хозяин и Боря в комнате, ролик включён."""
    host = await connect("Аня")
    guest = await connect("Боря")
    code = await host.create_room()
    await guest.join_room(code)
    await host.settle()
    await host.send(protocol.SET_SOURCE, kind=protocol.SOURCE_URL, url=SOURCE_URL)
    source = await host.expect(protocol.SOURCE)
    await guest.expect(protocol.SOURCE)
    return host, guest, source


def room_of(client, person):  # noqa: F811
    registry = client.app[REGISTRY_KEY]
    room = registry.room_of(registry.peer(person.peer_id))
    assert room is not None
    return room


def count_commits(monkeypatch) -> list[dict[str, Any]]:
    """Серверные запуски барьера: PLAY без отправителя."""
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


async def report(person, source, state: str, intent: int, **extra) -> None:
    await person.send(
        protocol.DOWNLOAD_REPORT,
        state=state,
        share=extra.pop("share", 1.0 if state == protocol.DOWNLOAD_READY else 0.1),
        revision=source["revision"],
        intent=intent,
        **extra,
    )
    await person.settle()


async def started_without_borya(client, host, guest, source):  # noqa: F811
    """У хозяина весь файл, Боря встал; хозяин запустил комнату без него."""
    intent = source["playback"]["intent"]
    await report(host, source, protocol.DOWNLOAD_READY, intent)
    await report(guest, source, protocol.DOWNLOAD_RUNNING, intent, share=0.02)
    await host.send(protocol.CONTROL, action=protocol.PLAY, position=0.0)
    await host.settle()
    await host.send(protocol.BUFFER_OVERRIDE, intent=intent)
    await host.settle()
    room = room_of(client, host)
    assert room.playback.paused is False, "исходно комната смотрит без Бори"
    assert guest.peer_id in room.buffer_skipped
    return room


class TestTheSkipDecisionLivesAsLongAsItShould:
    """«Не ждать» хозяина: у кого и до каких пор оно действует."""

    async def test_the_returning_participant_is_awaited_despite_an_old_skip(
        self, client, connect  # noqa: F811
    ):
        """Ключевое требование: вернувшегося в комнату ждут, как любого нового.

        Сценарий: у Бори встала загрузка, хозяин нажал «Начать не дожидаясь»,
        комната посмотрела и встала на паузу. Боря вышел из комнаты и вошёл
        снова — приложение шлёт LEAVE_ROOM и JOIN_ROOM по тому же соединению
        (`RoomClient.leave_room`/`join_room`), поэтому у сервера это тот же
        участник с тем же номером. `Room.welcome` сбрасывает ему загрузку
        («вернувшись, он проходит тот же путь, что и любой новый участник»),
        но номер Бори остаётся в `Room.buffer_skipped` (server/app/rooms.py:
        272-281 чистит набор только когда комната шла). `unready_for_buffer`
        (rooms.py:369-382) его пропускает: он не «ждём» в списке, и
        хозяйское «Играть» запускает комнату сразу — у Бори ни байта.
        """
        host, guest, source = await room_with_source(connect)
        room = await started_without_borya(client, host, guest, source)
        await host.send(protocol.CONTROL, action=protocol.PAUSE, position=30.0)
        await host.settle()

        # Боря выходит и возвращается тем же соединением.
        await guest.send(protocol.LEAVE_ROOM)
        await guest.settle()
        await guest.send(protocol.JOIN_ROOM, code=host.room_code)
        rejoined = await guest.expect(protocol.ROOM)
        await guest.settle()
        await host.settle()
        borya = next(m for m in rejoined["members"] if m["id"] == guest.peer_id)
        assert borya["download"] == protocol.DOWNLOAD_IDLE, "вернувшийся начинает с нуля"

        await host.send(protocol.CONTROL, action=protocol.PLAY, position=30.0)
        await host.settle()

        assert room.playback.paused is True and room.playback.pending is True, (
            "вернувшийся Боря не скачал ни байта, а «Играть» запустило комнату сразу: "
            f"его всё ещё не ждут по прежнему «не ждать» (awaited={borya['awaited']}, "
            f"buffer_skipped={sorted(room.buffer_skipped)})"
        )

    async def test_a_newcomer_does_not_bring_back_a_skipped_participant(
        self, client, connect, monkeypatch  # noqa: F811
    ):
        """Ключевое требование: «не ждать» хозяина живёт до перемотки, а не до гостя.

        Сценарий: у Бори встала загрузка, хозяин нажал «Начать не дожидаясь»,
        комната смотрит. Посреди фильма входит Вера: сервер останавливает
        всех ради её окна (`Room.welcome`). Вера докачала окно — комната
        должна продолжить. Но `welcome` заодно чистит весь
        `buffer_skipped` (server/app/rooms.py:280), и барьер снова ждёт
        вставшего Борю: комната стоит, хотя ни перемотки, ни нового решения
        хозяина не было. Документ того же модуля обещает обратное: «не ждать»
        живёт до следующей перемотки (`Room.hold_start`,
        `handle_buffer_override`). Приложение хозяина начинает отсчёт
        зависания Бори с нуля — ещё полторы минуты стоянки.
        """
        host, guest, source = await room_with_source(connect)
        room = await started_without_borya(client, host, guest, source)
        committed = count_commits(monkeypatch)

        late = await connect("Вера")
        await late.join_room(host.room_code)
        await late.settle()
        await host.settle()
        assert room.playback.pending is True, "исходно комната встала ради Веры"
        await report(late, source, protocol.DOWNLOAD_PLAYABLE, room.playback.intent)
        await host.settle()

        assert committed and room.playback.paused is False, (
            "окно Веры готово, а комната стоит: барьер снова ждёт Борю, "
            f"которого хозяин велел не ждать (ждём: "
            f"{[p.name for p in room.waiting_for_buffer(client.app[REGISTRY_KEY].peers_of(room))]})"
        )


class TestAnOverrideBelongsToItsBarrier:
    async def test_a_late_override_does_not_start_a_fresh_seek(
        self, client, connect, monkeypatch  # noqa: F811
    ):
        """Ключевое требование: «не ждать» относится к барьеру, на который смотрел хозяин.

        Сценарий: комната ждёт вставшую Веру. Хозяин жмёт «Начать не
        дожидаясь» (или его приложение само отпускает вставшую через
        полторы минуты), и в ту же секунду Боря, у которого есть право
        управления, перематывает на 30-ю минуту. Перемотка приходит на
        сервер первой: новый барьер, окна у хозяина и Бори снова «качает»
        (`renew_buffers`). Следом приходит BUFFER_OVERRIDE — в нём не было
        номера барьера (`handle_buffer_override`), и сервер пропускал всех,
        кто не готов к новой позиции, то есть всех.
        Комната тут же стартует с 1800 с, где ни у кого нет ни фрагмента:
        у всех буферизация и рассинхрон. Правило проекта: «никогда не
        принимайте решение по докладу, который старше вашей команды».
        """
        host, guest, source = await room_with_source(connect)
        late = await connect("Вера")
        await late.join_room(host.room_code)
        await late.settle()
        await host.send(protocol.CONTROL_RIGHT, peer=guest.peer_id, allowed=True)
        await host.settle()
        room = room_of(client, host)
        intent = source["playback"]["intent"]
        await report(host, source, protocol.DOWNLOAD_PLAYABLE, intent, share=0.1)
        await report(guest, source, protocol.DOWNLOAD_PLAYABLE, intent, share=0.1)
        await report(late, source, protocol.DOWNLOAD_RUNNING, intent, share=0.01)
        await host.send(protocol.CONTROL, action=protocol.PLAY, position=0.0)
        await host.settle()
        waited_for = room.playback.intent
        assert room.playback.pending is True, "исходно комната ждёт Веру"
        committed = count_commits(monkeypatch)

        # Перемотка Бори обгоняет хозяйское «не ждать» того, прежнего барьера.
        await guest.send(protocol.CONTROL, action=protocol.SEEK, position=1800.0)
        await guest.settle()
        await host.send(protocol.BUFFER_OVERRIDE, intent=waited_for)
        await host.settle()

        started_blind = [frame for frame in committed if frame["position"] == pytest.approx(1800.0)]
        assert started_blind == [], (
            "«не ждать» прежнего барьера запустило свежую перемотку на 1800 с, "
            "где окна нет ни у кого"
        )
