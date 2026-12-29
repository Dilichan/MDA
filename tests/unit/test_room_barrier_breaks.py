"""Барьер протокола 13 на стороне приложения: поломки, найденные взломом.

Здесь настоящие ``RoomClient`` и ``WatchSession``: кадры сервера подаются
в разбор клиента теми же строками, что пришли бы по сокету. Поддельные
только процесс проигрывателя и копия ролика — у них договор тот же, что у
настоящих (см. ``test_watch_controller_lifecycle``).

Каждая проверка описывает поломку, которую видел человек в комнате; на
коде до исправления она падала.
"""

from __future__ import annotations

import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from PySide6.QtCore import QCoreApplication

from mediadl.services.cookies import CookieService
from mediadl.ui.controllers import playback_controller as playback_module
from mediadl.ui.controllers import watch_controller as controller_module
from mediadl.ui.controllers.watch_controller import WatchController
from mediadl.watch import local_copy, protocol
from tests.unit.test_watch_controller_lifecycle import (
    FakeCopy,
    FakeProcess,
    InstantLooker,
)

URL = "https://example.com/media/ACDEFG/abc123/film.mp4"
ME = "me0000000001"
HOST = "host00000001"
BORYA = "borya0000001"


def now_ms() -> int:
    return int(time.time() * 1000)


class FaithfulCopy(FakeCopy):
    """Копия без сети, но с договором политики окна как у `LocalCopy`.

    Общая заглушка забывает скорость при любом следующем вызове с нулём;
    настоящая копия держит одну скорость на номер барьера, а новый номер
    через `prioritize` её сбрасывает. Здесь — ровно так же, иначе проверка
    судила бы по миру, которого нет.
    """

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.policy_intent = -1
        self.slowest = 0
        self.duration = 0.0

    def set_buffer_policy(self, speed: int, duration: float, intent: int) -> None:
        self.policies.append((speed, duration, intent))
        incoming = max(0, int(speed))
        same = protocol.clean_revision(intent) == self.policy_intent
        # Как у настоящей: заметно более быструю скорость того же барьера
        # принимают, более медленную — нет.
        faster = 0 < self.slowest * local_copy._SPEED_GAIN_TO_RESIZE <= incoming
        speed_changed = not same or self.slowest <= 0 < incoming or faster
        duration_changed = self.duration <= 0 < duration
        if not speed_changed and not duration_changed:
            return
        self.policy_intent = protocol.clean_revision(intent)
        if speed_changed:
            self.slowest = incoming
        if duration > 0:
            self.duration = float(duration)
        self.buffer_policy_ready = self.duration > 0 and self.slowest > 0

    def prioritize(self, position: float, duration: float, intent: int) -> None:
        self.priorities.append((position, duration, intent))
        if protocol.clean_revision(intent) != self.policy_intent:
            self.policy_intent = protocol.clean_revision(intent)
            self.slowest = 0
        if duration > 0:
            self.duration = float(duration)
        self.buffer_policy_ready = self.duration > 0 and self.slowest > 0


def wired_controller(monkeypatch, settings):
    """Контроллер с настоящим клиентом комнаты и настоящим сеансом."""
    QCoreApplication.instance() or QCoreApplication([])
    FakeProcess.instances.clear()
    FakeCopy.instances.clear()
    monkeypatch.setattr(playback_module.components, "mpv_library_path", lambda: Path("mpv.dll"))
    monkeypatch.setattr(playback_module, "PlayerProcess", FakeProcess)
    monkeypatch.setattr(playback_module, "LocalCopy", FaithfulCopy)
    controller = WatchController(settings, CookieService(settings), object())
    monkeypatch.setattr(controller, "_install_hotkeys", lambda: None)
    controller._looker = InstantLooker()
    controller._looker.ready.connect(controller._on_clips_looked_at)
    room = controller._room
    room._want_connection = True
    # Сокета нет: всё, что клиент отправил бы, записывается.
    monkeypatch.setattr(type(room), "connected", property(lambda self: self._greeted))
    monkeypatch.setattr(type(room), "transport_connected", property(lambda _self: True))
    wire: list[dict] = []
    monkeypatch.setattr(
        room._socket, "sendTextMessage",
        lambda text: wire.append(protocol.decode(text)) or len(text.encode("utf-8")),
    )
    reports: list[tuple[str, dict]] = []
    original = room.report_download

    def spy(state, share=-1.0, **details):
        reports.append((state, details))
        original(state, share, **details)

    monkeypatch.setattr(room, "report_download", spy)
    return controller, wire, reports


def feed(controller, kind: str, /, **fields) -> None:
    """Кадр сервера — в разбор клиента, как пришёл бы по сокету."""
    if kind == protocol.PLAYBACK:
        # Серверный протокол 21 связывает команду с открытым роликом и
        # нумерует каждое изменение. Старые искусственные кадры без этих
        # полей стали похожи на запоздалую команду до первого ролика.
        fields.setdefault("source_revision", controller._room._source_revision)
        if not fields.get("revision"):
            fields["revision"] = controller._room._playback_revision + 1
    controller._room._on_message(protocol.encode(protocol.message(kind, **fields)))


def member(peer_id: str, name: str, *, host: bool = False, **extra) -> dict:
    return {
        "id": peer_id,
        "name": name,
        "host": host,
        "download": protocol.DOWNLOAD_IDLE,
        "downloadShare": -1.0,
        "downloadBytes": 0,
        "downloadTotal": 0,
        "downloadSpeed": 0,
        "bufferIntent": 0,
        "canControl": False,
        "canStartAnyway": host,
        "awaited": False,
        **extra,
    }


def playback(position: float, intent: int, *, pending: bool = True, paused: bool = True,
             auto_resume: bool = True) -> dict:
    return {
        "position": position,
        "paused": paused,
        "at_ms": now_ms(),
        "intent": intent,
        "revision": 0,
        "pending": pending,
        "auto_resume": auto_resume,
    }


def enter_room(
    controller, *, me_host: bool, position: float, intent: int, members=None,
    auto_resume: bool = True,
) -> None:
    feed(
        controller,
        protocol.WELCOME,
        peer_id=ME,
        name="Я",
        server_ms=now_ms(),
        version=protocol.PROTOCOL_VERSION,
        upload_token="t" * 40,
        resume_token="r" * 40,
    )
    controller._room.join_room("ACD-EFG")
    feed(
        controller,
        protocol.ROOM,
        code="ACD-EFG",
        host=ME if me_host else HOST,
        private=False,
        members=members or [
            member(HOST if not me_host else ME, "Хозяин", host=True),
            member(ME if not me_host else BORYA, "Я" if not me_host else "Боря"),
        ],
        source={"kind": protocol.SOURCE_URL, "url": URL, "title": "Фильм", "revision": 3},
        playback=playback(position, intent, auto_resume=auto_resume),
        queue=[],
        queue_revision=0,
    )


def open_window(controller, copy, *, duration: float = 3600.0) -> FakeProcess:
    """Окно у начала файла скачалось: плеер открыл локальный адрес."""
    copy.path = "http://127.0.0.1:1/token/media"
    copy.playable = True
    copy.download_map = SimpleNamespace(
        total=4_000_000_000, downloaded=64 * 1024 * 1024, speed=2_000_000,
        ranges=((0, 64 * 1024 * 1024),), target=(0, 64 * 1024 * 1024), complete=False,
    )
    copy.ready.emit(copy.path, "Фильм")
    process = FakeProcess.instances[-1]
    process.duration = duration
    process.stateChanged.emit()
    return process


class TestSpeedsOfOthersNeverReachTheWindow:
    def test_speed_from_peers_state_reaches_the_buffer_policy(self, monkeypatch, settings):
        """Ключевое требование: окно считается по скорости самого медленного.

        Сценарий: в комнате двое, оба качают ролик сервера. Сервер каждые две
        секунды рассылает PEERS_STATE со скоростью каждого. Клиент переносит
        из этой сводки в список участников только «download», «downloadShare»
        и «canControl» (`room_client._handle_peers_state`), а `downloadSpeed`
        остаётся нулём из снимка ROOM. `_slowest_buffer_speed` видит у соседа
        ноль и отвечает «замера нет»: окно не готово по скорости никогда, и
        «окно готово» (PLAYABLE) не уходит на сервер вовсе. Комната из двух
        и более человек стартует только после ПОЛНОЙ загрузки у всех — вся
        фрагментарная загрузка протокола 13 не работает, а в одиночку
        (где сосед не нужен) всё выглядит исправным.
        """
        controller, _wire, reports = wired_controller(monkeypatch, settings)
        enter_room(controller, me_host=True, position=0.0, intent=5)
        copy = FakeCopy.instances[-1]
        assert copy.fetched == [URL]

        feed(
            controller,
            protocol.PEERS_STATE,
            server_ms=now_ms(),
            peers=[
                # Барьер старта ждёт обоих — так их и шлёт сервер.
                {**member(ME, "Я", host=True), "download": protocol.DOWNLOAD_RUNNING,
                 "downloadShare": 0.02, "downloadSpeed": 900_000, "awaited": True},
                {**member(BORYA, "Боря"), "download": protocol.DOWNLOAD_RUNNING,
                 "downloadShare": 0.01, "downloadSpeed": 500_000, "awaited": True},
            ],
        )
        open_window(controller, copy)
        copy.progress.emit(0.02, 900_000.0, 100.0)

        assert copy.policies, "политика окна не задавалась вовсе"
        assert copy.slowest == 500_000, (
            f"окно считается по скорости {copy.slowest} Б/с вместо 500000 "
            f"(вызовы политики: {copy.policies})"
        )
        assert any(state == protocol.DOWNLOAD_PLAYABLE for state, _ in reports), (
            "готовность окна так и не ушла на сервер"
        )
        controller.shutdown()


class TestTheWindowIsWhereTheRoomIs:
    """Окно, по которому объявляется готовность, обязано стоять у позиции барьера."""

    @staticmethod
    def window_positions(copy, intent: int) -> list[float]:
        return [position for position, _duration, wanted in copy.priorities if wanted == intent]

    def test_newcomer_prepares_the_window_at_the_room_position(self, monkeypatch, settings):
        """Ключевое требование: пришедший посреди фильма качает окно там, где комната.

        Сценарий: комната смотрит, на 30-й минуте входит Боря. Сервер
        останавливает всех и открывает барьер у 1800 с (`Room.welcome`).
        Приложение Бори на SOURCE зовёт `prioritize(0.0, 0.0, intent)`
        (`watch_controller._on_open_requested`) — окно у начала файла. Когда
        оно скачано и длительность известна, уходит PLAYABLE с нынешним
        номером барьера, сервер считает Борю готовым и запускает всех с
        1800 с. У Бори там нет ни одного фрагмента окна: он стоит на
        буферизации и отстаёт, хотя комната честно «дождалась» его.
        """
        controller, _wire, _reports = wired_controller(monkeypatch, settings)
        enter_room(controller, me_host=False, position=1800.0, intent=5)
        copy = FakeCopy.instances[-1]
        open_window(controller, copy)

        positions = self.window_positions(copy, 5)
        assert positions, "окно барьера не заказывалось вовсе"
        assert positions[-1] == pytest.approx(1800.0, abs=1.0), (
            f"окно барьера у {positions[-1]} с, а комната стоит на 1800 с"
        )
        controller.shutdown()

    def test_seek_before_the_player_opened_moves_the_window(self, monkeypatch, settings):
        """Ключевое требование: перемотка во время первой загрузки двигает окно.

        Сценарий: хозяин включил фильм, у Бори ещё качается первое окно, и
        плеер у него пока ничего не открыл. Хозяин перематывает на 15-ю
        минуту: сервер открывает барьер с новым номером. `WatchSession.
        _on_playback` выходит раньше `bufferRequested`, пока плеер не готов
        (`not self._player.ready_to_play`), и окно остаётся у начала файла.
        Потом `set_buffer_policy` с новым номером переставляет окно на
        прежнее место, оно готово — и сервер получает PLAYABLE нового
        номера от человека, у которого у 900 с ничего нет.
        """
        controller, _wire, _reports = wired_controller(monkeypatch, settings)
        enter_room(controller, me_host=False, position=0.0, intent=5)
        copy = FakeCopy.instances[-1]
        assert not FakeProcess.instances[-1].ready_to_play

        feed(
            controller,
            protocol.PLAYBACK,
            action=protocol.SEEK,
            by=HOST,
            **playback(900.0, 6),
        )
        open_window(controller, copy)

        positions = self.window_positions(copy, 6)
        assert positions, "после перемотки окно нового барьера не заказывалось вовсе"
        assert positions[-1] == pytest.approx(900.0, abs=1.0)
        controller.shutdown()

    def test_resume_after_a_seek_moves_the_window(self, monkeypatch, settings):
        """Ключевое требование: вернувшийся после обрыва готовит окно нового барьера.

        Сценарий: у Бори на пару секунд пропал Wi-Fi. В это время хозяин
        перемотал на 20-ю минуту, барьер ещё ждёт третьего участника. Боря
        вернулся по resume-токену и получил ROOM с новым номером и новой
        позицией. `WatchSession._on_room_entered` для того же ролика только
        обновляет якорь — окно не двигается, а `set_buffer_policy` с новым
        номером ставит его на прежнее место. Уходит PLAYABLE нового номера,
        и комната стартует с 1200 с, где у Бори нет окна.
        """
        controller, _wire, _reports = wired_controller(monkeypatch, settings)
        enter_room(controller, me_host=False, position=0.0, intent=5)
        copy = FakeCopy.instances[-1]
        open_window(controller, copy)

        # Обрыв и возврат: тот же участник, тот же ролик, новый барьер.
        controller._room._on_disconnected()
        feed(
            controller,
            protocol.WELCOME,
            peer_id=ME,
            name="Я",
            server_ms=now_ms(),
            version=protocol.PROTOCOL_VERSION,
            upload_token="u" * 40,
            resume_token="s" * 40,
        )
        feed(
            controller,
            protocol.ROOM,
            code="ACD-EFG",
            host=HOST,
            private=False,
            members=[member(HOST, "Хозяин", host=True), member(ME, "Я")],
            source={"kind": protocol.SOURCE_URL, "url": URL, "title": "Фильм", "revision": 3},
            playback=playback(1200.0, 6),
            queue=[],
            queue_revision=0,
        )
        FakeProcess.instances[-1].stateChanged.emit()

        positions = self.window_positions(copy, 6)
        assert positions, "окно нового барьера после возврата не заказывалось вовсе"
        assert positions[-1] == pytest.approx(1200.0, abs=1.0)
        controller.shutdown()


class TestWhoTheRoomWaitsFor:
    """Кого ждёт сервер и кого показывает хозяину приложение — одно и то же."""

    @staticmethod
    def peers_state(controller, borya_share: float, *, awaited: bool = True) -> None:
        """Сводка сервера: ждёт ли он Борю, говорит поле ``awaited``."""
        feed(
            controller,
            protocol.PEERS_STATE,
            server_ms=now_ms(),
            peers=[
                {**member(ME, "Я", host=True), "download": protocol.DOWNLOAD_READY,
                 "downloadShare": 1.0},
                {**member(BORYA, "Боря"), "download": protocol.DOWNLOAD_RUNNING,
                 "downloadShare": borya_share, "downloadSpeed": 50_000,
                 "awaited": awaited},
            ],
        )

    def host_waiting_for_borya(self, monkeypatch, settings):
        """Хозяин (у него весь файл) и Боря, который качает медленно."""
        controller, wire, _reports = wired_controller(monkeypatch, settings)
        enter_room(controller, me_host=True, position=0.0, intent=5)
        copy = FakeCopy.instances[-1]
        copy.finish("C:/temp/Фильм.mp4", "Фильм")
        self.peers_state(controller, 0.30)
        assert controller.waitText, "исходно комната ждёт Борю"
        return controller, wire

    def test_start_anyway_is_offered_again_after_the_next_seek(self, monkeypatch, settings):
        """Ключевое требование: после перемотки хозяин снова может не ждать.

        Сценарий: Боря качает медленно, хозяин нажал «Начать не дожидаясь».
        Через десять минут хозяин перематывает. Сервер намеренно забывает
        прежнее «не ждать» (`Room.begin_seek` чистит `buffer_skipped`) и
        снова ждёт окна Бори. А приложение хозяина помнит своё решение до
        конца ролика (`WaitList._started_without_waiting`): «Ждём Борю» не
        показывается, кнопки «Начать не дожидаясь» нет, «Играть» активна и
        ничего не запускает. Комната стоит, и у хозяина нет ни объяснения,
        ни способа её сдвинуть.
        """
        controller, wire = self.host_waiting_for_borya(monkeypatch, settings)
        controller.startAnyway()
        assert any(frame["t"] == protocol.BUFFER_OVERRIDE for frame in wire)
        # Сервер пропустил Борю и запустил комнату без него.
        self.peers_state(controller, 0.30, awaited=False)
        feed(controller, protocol.PLAYBACK, action=protocol.PLAY, by="",
             **playback(0.0, 5, pending=False, paused=False, auto_resume=False))
        assert not controller.waitText, "комната смотрит — ждать некого"

        # Хозяин перемотал: у сервера новый барьер, и он снова ждёт Борю.
        feed(controller, protocol.PLAYBACK, action=protocol.SEEK, by=ME,
             **playback(600.0, 6))
        self.peers_state(controller, 0.31)

        assert controller.waitText, (
            "сервер ждёт Борю после перемотки, а хозяин этого не видит"
        )
        assert not controller.everyoneReady
        controller.shutdown()

    def test_giving_up_on_a_stalled_download_releases_the_server_too(
        self, monkeypatch, settings
    ):
        """Ключевое требование: «Больше не ждём Борю» правда для сервера.

        Сценарий: доля Бори не двигается полторы минуты. Приложение хозяина
        пишет «Больше не ждём Боря: загрузка стоит на месте», убирает строку
        ожидания вместе с кнопкой «Начать не дожидаясь» и включает «Играть».
        Сервер об этом не знает: барьер протокола 13 ждёт окно Бори
        (`start_must_wait`, `waiting_for_buffer`), и «Играть» ничего не
        запускает. До протокола 13 ждали только в приложении, и этот отказ
        от ожидания действительно запускал комнату.
        """
        clock = [1000.0]
        monkeypatch.setattr(controller_module.time, "monotonic", lambda: clock[0])
        controller, wire = self.host_waiting_for_borya(monkeypatch, settings)
        said: list[str] = []
        controller.notice.connect(lambda text, _kind: said.append(text))

        clock[0] += 91.0
        controller._refresh_waiting()
        assert any("Больше не ждём" in text for text in said), "отказ от ожидания не наступил"

        # Строка ожидания теперь — ответ сервера и держится до него, поэтому
        # правду «больше не ждём» доказывает только сказанное серверу.
        told_server = any(frame["t"] == protocol.BUFFER_OVERRIDE for frame in wire)
        assert told_server, (
            "хозяину сказали «больше не ждём», а сервер об этом не узнал и ждёт Борю"
        )
        controller.shutdown()
