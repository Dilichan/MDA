"""Совместный просмотр глазами приложения: поломки второго взлома.

Настоящие ``RoomClient`` и ``WatchSession``: кадры сервера подаются в разбор
клиента теми же строками, что пришли бы по сокету (обвязка из
``test_room_barrier_breaks``). Каждая проверка описывает то, что видел
человек; на коде до исправления она падала.
"""

from __future__ import annotations

from mediadl.ui.controllers import watch_controller as controller_module
from mediadl.watch import protocol
from mediadl.watch.waiting import STALL_LIMIT_SEC
from tests.unit.test_room_barrier_breaks import (
    BORYA,
    HOST,
    ME,
    URL,
    enter_room,
    feed,
    member,
    now_ms,
    playback,
    wired_controller,
)
from tests.unit.test_watch_controller_lifecycle import FakeCopy


def back_online(controller, *, host: str, members: list[dict], at: dict) -> None:
    """Связь вернулась: сервер снова здоровается и присылает комнату."""
    # После действий комнаты во время обрыва её снимок обязан нести номер
    # воспроизведения новее последней принятой команды протокола 21.
    restored_playback = {
        **at,
        "revision": max(at.get("revision", 0), controller._room._playback_revision + 1),
    }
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
        host=host,
        private=False,
        members=members,
        source={"kind": protocol.SOURCE_URL, "url": URL, "title": "Фильм", "revision": 3},
        playback=restored_playback,
        queue=[],
        queue_revision=0,
    )


def reports_after(wire: list[dict], start: int) -> list[str]:
    return [frame["state"] for frame in wire[start:] if frame["t"] == protocol.DOWNLOAD_REPORT]


def me_ready() -> dict:
    return {**member(ME, "Я", host=True), "download": protocol.DOWNLOAD_READY, "downloadShare": 1.0}


def borya_downloading(share: float) -> dict:
    return {**member(BORYA, "Боря"), "download": protocol.DOWNLOAD_RUNNING,
            "downloadShare": share, "downloadSpeed": 50_000, "awaited": True}


class TestAnArmedStartCanBeStopped:
    """После перемотки комната ждёт окон и запустится сама — это можно отменить."""

    @staticmethod
    def armed_room(monkeypatch, settings):
        controller, wire, _reports = wired_controller(monkeypatch, settings)
        enter_room(controller, me_host=True, position=0.0, intent=5)
        FakeCopy.instances[-1].finish("C:/temp/Фильм.mp4", "Фильм")
        # Комната смотрела; хозяин перемотал, и барьер ждёт окна Бори.
        feed(controller, protocol.PLAYBACK, action=protocol.PLAY, by="",
             **playback(0.0, 5, pending=False, paused=False, auto_resume=False))
        feed(controller, protocol.PEERS_STATE, server_ms=now_ms(),
             peers=[me_ready(), borya_downloading(0.30)])
        feed(controller, protocol.PLAYBACK, action=protocol.SEEK, by=ME,
             **playback(600.0, 6, pending=True, paused=True, auto_resume=True))
        return controller, wire

    def test_the_host_can_cancel_the_start_armed_by_a_seek(self, monkeypatch, settings):
        """Ключевое требование: назначенный после перемотки запуск можно отменить.

        Сценарий: комната смотрит, хозяин перематывает на 10-ю минуту, и
        сервер запустит всех, как только Боря докачает окно. Хозяину надо
        отойти — он жмёт кнопку. Она показывала «Играть» (свой плеер стоит)
        и была погашена, пока Борю ждут, а горячая клавиша слала «играть» —
        то есть подтверждала запуск. Остановить комнату было нечем: через
        минуту она стартовала без хозяина.
        """
        controller, wire = self.armed_room(monkeypatch, settings)
        assert controller.roomRunning, "комната запустится сама — кнопка обязана быть «Пауза»"

        controller.togglePlayback()

        controls = [frame["action"] for frame in wire if frame["t"] == protocol.CONTROL]
        assert controls and controls[-1] == protocol.PAUSE, (
            f"вместо отмены запуска ушло {controls[-1:]}"
        )
        controller.shutdown()

    def test_a_cancelled_start_offers_to_play_again(self, monkeypatch, settings):
        controller, _wire = self.armed_room(monkeypatch, settings)
        controller.togglePlayback()

        # Сервер снял автозапуск и оставил барьер: комната стоит.
        feed(controller, protocol.PLAYBACK, action=protocol.PAUSE, by=ME,
             **playback(600.0, 6, pending=True, paused=True, auto_resume=False))

        assert not controller.roomRunning
        controller.shutdown()


class TestTheHostLetsGoOnlyWhatTheServerHears:
    def test_a_host_without_a_connection_lets_nobody_go(self, monkeypatch, settings):
        """Ключевое требование: «Больше не ждём» хозяина всегда доходит до сервера.

        Сценарий: у хозяина моргнула связь на две минуты, а доля Бори в это
        время, конечно, не обновлялась. Часы зависаний шли: приложение
        объявляло «Больше не ждём Боря» и слало «не ждать» в закрытый сокет
        (`_send` молча отказывал), а Борю запоминало отпущенным. После
        возврата сервер по-прежнему ждал Борю, второго «не ждать» не было
        никогда — комната стояла, а хозяину сказали, что ждать перестали.
        """
        clock = [1000.0]
        monkeypatch.setattr(controller_module.time, "monotonic", lambda: clock[0])
        controller, wire, _reports = wired_controller(monkeypatch, settings)
        enter_room(controller, me_host=True, position=0.0, intent=5)
        FakeCopy.instances[-1].finish("C:/temp/Фильм.mp4", "Фильм")
        feed(controller, protocol.PEERS_STATE, server_ms=now_ms(),
             peers=[me_ready(), borya_downloading(0.30)])
        said: list[str] = []
        controller.notice.connect(lambda text, _kind: said.append(text))

        controller._room._on_disconnected()
        clock[0] += STALL_LIMIT_SEC + 1
        controller._refresh_waiting()
        assert not [text for text in said if "Больше не ждём" in text], (
            f"без связи хозяину сказали «больше не ждём»: {said}"
        )

        back_online(controller, host=ME, members=[me_ready(), borya_downloading(0.30)],
                    at=playback(0.0, 5))
        clock[0] += 2.0
        controller._refresh_waiting()
        assert not [text for text in said if "Больше не ждём" in text], (
            "застывшую без связи долю сочли зависанием сразу после возврата"
        )

        # Доля и правда стоит уже на связи — теперь отпускаем, и сервер это слышит.
        clock[0] += STALL_LIMIT_SEC
        controller._refresh_waiting()
        assert any(frame["t"] == protocol.BUFFER_OVERRIDE for frame in wire)
        assert [text for text in said if "Больше не ждём" in text]
        controller.shutdown()


class TestTheRoomHearsTheTruthAfterABreak:
    def test_a_copy_finished_during_an_outage_is_reported_ready(self, monkeypatch, settings):
        """Ключевое требование: после обрыва комната слышит, что копия уже готова.

        Сценарий: связь с сервером моргнула, пока докачивался ролик. Доклад
        о готовности без связи не ушёл, а после возврата приложение повторяло
        последний ОТПРАВЛЕННЫЙ доклад — «качает» (`_report_again`). Комната
        ждала человека с полным файлом, а через полторы минуты хозяин читал
        «загрузка стоит на месте».
        """
        controller, wire, _reports = wired_controller(monkeypatch, settings)
        enter_room(controller, me_host=False, position=0.0, intent=5)
        copy = FakeCopy.instances[-1]
        assert reports_after(wire, 0)[-1] == protocol.DOWNLOAD_RUNNING

        controller._room._on_disconnected()
        copy.finish("C:/temp/Фильм.mp4", "Фильм")
        sent_before = len(wire)
        back_online(
            controller,
            host=HOST,
            members=[
                {**member(HOST, "Хозяин", host=True), "download": protocol.DOWNLOAD_READY,
                 "downloadShare": 1.0},
                {**member(ME, "Я"), "download": protocol.DOWNLOAD_RUNNING, "awaited": True},
            ],
            at=playback(0.0, 5),
        )

        told = reports_after(wire, sent_before)
        assert told and told[-1] == protocol.DOWNLOAD_READY, (
            f"после обрыва комнате доложили {told}, а копия давно готова"
        )
        controller.shutdown()
