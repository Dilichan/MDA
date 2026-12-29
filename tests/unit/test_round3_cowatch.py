"""Совместный просмотр глазами приложения: поломки третьего взлома.

Настоящие ``RoomClient`` и ``WatchSession``: кадры сервера подаются в разбор
клиента теми же строками, что пришли бы по сокету (обвязка из
``test_room_barrier_breaks``). Заглушки — процесс проигрывателя и копия
ролика, с договором настоящих. Каждая проверка описывает то, что видел
человек; на коде до исправления она падала.
"""

from __future__ import annotations

import pytest

from mediadl.ui.controllers import watch_controller as controller_module
from mediadl.watch import protocol
from mediadl.watch.waiting import STALL_LIMIT_SEC
from tests.unit import test_room_barrier_breaks as barrier_module
from tests.unit.test_room_barrier_breaks import (
    BORYA,
    HOST,
    ME,
    FaithfulCopy,
    enter_room,
    feed,
    member,
    now_ms,
    open_window,
    playback,
    wired_controller,
)
from tests.unit.test_round2_cowatch import back_online
from tests.unit.test_watch_controller_lifecycle import FakeCopy

VERA = "vera00000001"
GLEB = "gleb00000001"


class WindowedCopy(FaithfulCopy):
    """Копия, у которой окно стоит там, где его поставили, — как у `LocalCopy`.

    Настоящая копия переставляет окно в двух местах: `prioritize` задаёт
    позицию, а `set_buffer_policy` с новым номером или первой скоростью
    переустанавливает окно у последней заданной позиции
    (`LocalCopy._apply_target` берёт `self._target_position`). После
    переустановки готовность считается заново: окно, уже лежащее на
    диске, снова «готово» — сигнал `playableChanged` сначала `False`,
    потом `True`, как присылает `_on_playable`.

    На диске — окно у начала файла (его скачали до обрыва).
    """

    ON_DISK = (0.0, 60.0)

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.window_at = 0.0
        self.window_intent = -1

    def _reinstall(self) -> None:
        was = self.playable
        self.playable = False
        if was:
            self.playableChanged.emit(False)
        low, high = self.ON_DISK
        if low <= self.window_at <= high:
            self.playable = True
            self.playableChanged.emit(True)

    def set_buffer_policy(self, speed: int, duration: float, intent: int) -> None:
        before = (self.policy_intent, self.slowest, self.duration)
        super().set_buffer_policy(speed, duration, intent)
        if (self.policy_intent, self.slowest, self.duration) != before:
            self.window_intent = self.policy_intent
            self._reinstall()

    def prioritize(self, position: float, duration: float, intent: int) -> None:
        super().prioritize(position, duration, intent)
        self.window_at = float(position)
        self.window_intent = protocol.clean_revision(intent)
        self._reinstall()

    def fetch(self, url: str, pin: str | None = None) -> None:
        # Как `LocalCopy.fetch`: сначала `cancel()` и `release()`, а
        # `release` забывает позицию окна, номер, скорость и длительность.
        super().fetch(url, pin)
        self.window_at = 0.0
        self.window_intent = -1
        self.policy_intent = -1
        self.slowest = 0
        self.duration = 0.0
        self.buffer_policy_ready = False
        self.playable = False
        self.path = ""


def windowed_controller(monkeypatch, settings):
    """Обвязка `wired_controller`, но копия — `WindowedCopy`."""
    monkeypatch.setattr(barrier_module, "FaithfulCopy", WindowedCopy)
    controller, wire, reports = wired_controller(monkeypatch, settings)
    assert isinstance(controller._copy, WindowedCopy)
    return controller, wire, reports, controller._copy


def host_ready() -> dict:
    return {**member(HOST, "Хозяин", host=True), "download": protocol.DOWNLOAD_READY,
            "downloadShare": 1.0}


def me_with_window(state: str, intent: int) -> dict:
    return {**member(ME, "Я"), "download": state, "downloadShare": 0.02,
            "downloadSpeed": 2_000_000, "bufferIntent": intent}


class TestTheReturningViewerPreparesTheWindowWhereTheRoomIs:
    def test_after_a_seek_during_the_outage_the_window_follows_the_room(
        self, monkeypatch, settings
    ):
        """Ключевое требование: «окно готово» докладывается только про окно у позиции комнаты.

        Сценарий: Боря смотрит с частичной копией, окно у начала фильма на
        диске. У него моргнул Wi-Fi на несколько секунд. В это время хозяин
        перемотал на 20-ю минуту. Сервер не ждёт отключённого
        (`rooms.Room.unready_for_buffer` пропускает `disconnected_at`), у
        хозяина весь файл — барьер номер 6 сразу запускается, комната
        смотрит с 1200 с. Боря возвращается по resume-токену и получает ROOM
        с идущей комнатой: барьер уже не открыт (`pending=False`).

        `WatchSession._on_room_entered` двигает окно только при открытом
        барьере (session.py:226), поэтому окно остаётся у начала файла.
        Следующая сводка с новым номером барьера приходит в
        `set_buffer_policy`, и `LocalCopy._apply_target` переустанавливает
        окно у прежней `_target_position` — у нуля. Окно у нуля на диске, и
        уходит PLAYABLE барьера 6: сервер записывает Боре окно у позиции,
        где у него нет ни одного фрагмента, и на следующей паузе запуск его
        уже не ждёт (`start_must_wait`). Сам Боря смотрит 20-ю минуту
        рывками: фон качает от начала файла, место просмотра — по одному
        фрагменту на запрос плеера.
        """
        controller, _wire, reports, copy = windowed_controller(monkeypatch, settings)
        enter_room(controller, me_host=False, position=0.0, intent=5,
                   members=[host_ready(), me_with_window(protocol.DOWNLOAD_RUNNING, 0)])
        open_window(controller, copy)
        feed(controller, protocol.PEERS_STATE, server_ms=now_ms(),
             peers=[host_ready(), me_with_window(protocol.DOWNLOAD_PLAYABLE, 5)])
        feed(controller, protocol.PLAYBACK, action=protocol.PLAY, by="",
             **playback(0.0, 5, pending=False, paused=False, auto_resume=False))
        assert any(state == protocol.DOWNLOAD_PLAYABLE and details["intent"] == 5
                   for state, details in reports), "исходно окно у начала готово"

        # Обрыв; хозяин перемотал, барьер 6 запустился без отключённого Бори.
        controller._room._on_disconnected()
        at_room = playback(1200.0, 6, pending=False, paused=False, auto_resume=False)
        back_online(controller, host=HOST,
                    members=[host_ready(), me_with_window(protocol.DOWNLOAD_RUNNING, 5)],
                    at=at_room)
        start = len(reports)
        # Обычная сводка раз в две секунды и очередной снимок карты фрагментов.
        feed(controller, protocol.PEERS_STATE, server_ms=now_ms(),
             peers=[host_ready(), me_with_window(protocol.DOWNLOAD_RUNNING, 5)])
        copy.progress.emit(0.02, 2_000_000.0, 100.0)

        told_ready = [details for state, details in reports[start:]
                      if state == protocol.DOWNLOAD_PLAYABLE and details["intent"] == 6]
        assert copy.window_at == pytest.approx(1200.0, abs=30.0), (
            f"комната смотрит с 1200 с, а окно барьера {copy.window_intent} стоит у "
            f"{copy.window_at:.0f} с; серверу при этом доложено «окно готово» "
            f"барьера 6: {len(told_ready)} раз"
        )
        controller.shutdown()


class TestARetriedDownloadPreparesTheWindowWhereTheRoomWaits:
    def test_retry_during_a_barrier_orders_the_window_at_the_barrier(
        self, monkeypatch, settings
    ):
        """Ключевое требование: после «Попробовать снова» окно качается у позиции барьера.

        Сценарий: у Бори оборвалась загрузка ролика комнаты — «Не удалось
        скачать», кнопка «Попробовать снова». Хозяин тем временем перемотал
        на 30-ю минуту: сервер открыл барьер 6 у 1800 с и ждёт окна у всех.
        Боря жмёт «Попробовать снова» (`retryDownload`): комната стоит,
        значит Боря снова в ожидании и докладывает «качаю».

        Но `_restart_download` зовёт только `_start_download` → `LocalCopy.
        fetch`, а `fetch` через `release()` забывает позицию окна
        (`_target_position = 0`). Путь нового ролика
        (`_on_open_requested`) после `fetch` зовёт `prioritize` у позиции
        комнаты — путь повтора нет (watch_controller.py:2041-2063). Окно
        встаёт у начала файла; начало давно на диске, и как только плеер
        узнал длительность, `set_buffer_policy` переустанавливает окно у
        того же нуля — уходит PLAYABLE барьера 6. Сервер считает Борю
        готовым и запускает всех с 1800 с, где у Бори нет ни фрагмента:
        он стоит на буферизации, а комната честно его «дождалась». То же
        при «Вернуться к ролику» после отказа (`resumeDownload`).
        """
        controller, _wire, reports, copy = windowed_controller(monkeypatch, settings)
        enter_room(controller, me_host=False, position=0.0, intent=5,
                   members=[host_ready(), me_with_window(protocol.DOWNLOAD_RUNNING, 0)])
        copy.failed.emit("Связь с сервером прервалась")
        assert controller.downloadFailed, "исходно загрузка сорвалась, есть «Попробовать снова»"

        # Хозяин перемотал: барьер 6 у 1800 с, комната стоит и ждёт окон.
        feed(controller, protocol.PLAYBACK, action=protocol.SEEK, by=HOST,
             **playback(1800.0, 6))
        feed(controller, protocol.PEERS_STATE, server_ms=now_ms(),
             peers=[host_ready(), {**me_with_window(protocol.DOWNLOAD_FAILED, 5),
                                   "downloadShare": -1.0}])

        start = len(reports)
        controller.retryDownload()
        assert reports[start:] and reports[start][0] == protocol.DOWNLOAD_RUNNING, (
            "комната стоит — повтор снова ставит Борю в ожидание"
        )
        # Начало файла на диске от прошлой попытки: копия готова, плеер узнал
        # длительность, сводка принесла скорость.
        open_window(controller, copy)
        feed(controller, protocol.PEERS_STATE, server_ms=now_ms(),
             peers=[host_ready(), me_with_window(protocol.DOWNLOAD_RUNNING, 5)])

        told_ready = [details for state, details in reports[start:]
                      if state == protocol.DOWNLOAD_PLAYABLE and details["intent"] == 6]
        assert copy.window_at == pytest.approx(1800.0, abs=1.0), (
            f"барьер 6 стоит у 1800 с, а окно после повтора — у {copy.window_at:.0f} с; "
            f"серверу доложено «окно готово» барьера 6: {len(told_ready)} раз"
        )
        controller.shutdown()


class TestTheWindowIsSizedForThoseTheRoomWaitsFor:
    def test_a_skipped_participant_does_not_size_the_next_window(self, monkeypatch, settings):
        """Ключевое требование: окно считается по скорости тех, кого комната ждёт.

        Сценарий (приложение Веры): у Бори медленный интернет, хозяин нажал
        «Начать не дожидаясь» — сервер помнит, что Борю не ждать (`buffer_skipped`), и
        это решение живёт до следующей перемотки. Комната смотрит. Посреди
        фильма входит Глеб: сервер останавливает всех и открывает барьер 6
        (`Room.welcome`), частичная копия Веры снова докладывает окно. Борю
        этот барьер не ждёт (`awaited: false`).

        Но окно Веры считается по самому медленному среди ВСЕХ, кто ещё
        качает (`WatchController._slowest_buffer_speed`,
        watch_controller.py:1660-1677): поле `awaited` там не смотрят, и
        самым медленным оказывается пропущенный Боря. При его 60 КБ/с окно
        Веры — почти весь остаток фильма; комната, которая Борю не ждёт,
        ждёт минуты, пока Вера докачает окно под его скорость.
        """
        vera_speed = 2_000_000
        controller, _wire, _reports = wired_controller(monkeypatch, settings)
        borya = {**member(BORYA, "Боря"), "download": protocol.DOWNLOAD_RUNNING,
                 "downloadShare": 0.05, "downloadSpeed": 60_000, "awaited": False}
        enter_room(controller, me_host=False, position=0.0, intent=5,
                   members=[host_ready(), me_with_window(protocol.DOWNLOAD_RUNNING, 0), borya])
        copy = FakeCopy.instances[-1]
        open_window(controller, copy)
        feed(controller, protocol.PEERS_STATE, server_ms=now_ms(),
             peers=[host_ready(), me_with_window(protocol.DOWNLOAD_PLAYABLE, 5), borya])
        feed(controller, protocol.PLAYBACK, action=protocol.PLAY, by="",
             **playback(0.0, 5, pending=False, paused=False, auto_resume=False))

        # Входит Глеб: барьер 6, Вера снова качает окно, Борю не ждут.
        gleb = {**member(GLEB, "Глеб"), "download": protocol.DOWNLOAD_RUNNING,
                "downloadShare": 0.01, "downloadSpeed": 3_000_000, "awaited": True}
        feed(controller, protocol.PEER_JOINED, peer={**gleb, "download": protocol.DOWNLOAD_IDLE},
             members=4)
        feed(controller, protocol.PLAYBACK, action=protocol.PAUSE, by=GLEB,
             **playback(600.0, 6))
        feed(controller, protocol.PEERS_STATE, server_ms=now_ms(),
             peers=[host_ready(),
                    {**me_with_window(protocol.DOWNLOAD_RUNNING, 5), "awaited": True},
                    borya, gleb])

        assert copy.policy_intent == 6, "политика окна нового барьера не задавалась"
        assert copy.slowest == vera_speed, (
            f"окно барьера 6 посчитано по скорости {copy.slowest} Б/с — это пропущенный "
            f"Боря, которого комната не ждёт; самый медленный из ждущих — Вера, "
            f"{vera_speed} Б/с"
        )
        controller.shutdown()


class TestTheSameLinkAgainIsNotAnUnknownClip:
    def test_the_same_link_set_again_is_reported_ready(self, monkeypatch, settings):
        """Ключевое требование: ролик, который уже лежит на диске, комната видит готовым.

        Сценарий: комната посмотрела ролик по ссылке, у всех он скачан
        целиком. Хозяин хочет начать сначала и вставляет ту же ссылку в
        «Смотреть сейчас». Сервер заводит новую ревизию источника и
        сбрасывает загрузку у всех (`announce_source` → `reset_download`):
        для него каждый «ещё не качает».

        `WatchSession._on_source` видит тот же адрес (`same_source`) и
        ничего не открывает заново (session.py:258, 276) — копия на диске,
        качать нечего. Но и доклада нет: `_report_download` зовут только
        прогресс, готовность окна и смена копии, а у готового файла по
        ссылке ничего этого больше не будет (окна у него нет,
        `LocalCopy._apply_target` без потока молчит). Сервер навсегда
        оставляет всех «ещё не качает»: «Играть» погашена, у хозяина «Ждём
        Я, Боря, Вера», а через полторы минуты «Больше не ждём … загрузка
        стоит на месте» — про людей с полным файлом.
        """
        controller, wire, _reports = wired_controller(monkeypatch, settings)
        enter_room(controller, me_host=True, position=0.0, intent=5)
        FakeCopy.instances[-1].finish("C:/temp/Фильм.mp4", "Фильм")
        told = [frame for frame in wire if frame["t"] == protocol.DOWNLOAD_REPORT]
        assert told and told[-1]["state"] == protocol.DOWNLOAD_READY, "исходно ролик скачан"
        sent = len(wire)

        # Та же ссылка заново: ревизия 4, барьер 6 у начала, загрузка сброшена.
        feed(controller, protocol.SOURCE, kind=protocol.SOURCE_URL, url=barrier_module.URL,
             title="Фильм", revision=4, playback=playback(0.0, 6, auto_resume=False))
        feed(controller, protocol.PEERS_STATE, server_ms=now_ms(),
             peers=[{**member(ME, "Я", host=True), "awaited": True},
                    {**member(BORYA, "Боря"), "awaited": True}])

        again = [frame for frame in wire[sent:] if frame["t"] == protocol.DOWNLOAD_REPORT]
        assert any(frame["revision"] == 4 and frame["state"] == protocol.DOWNLOAD_READY
                   for frame in again), (
            "ролик ревизии 4 — тот же файл, что уже лежит на диске, а комнате о нём "
            f"не доложено ничего (доклады после смены: {again}); сервер ждёт «ещё не качает»"
        )
        controller.shutdown()


class TestAnOverrideTheServerNeverAppliedIsRepeated:
    """«Больше не ждём» хозяина обязано однажды дойти до сервера."""

    @staticmethod
    def me_ready() -> dict:
        return {**member(ME, "Я", host=True), "download": protocol.DOWNLOAD_READY,
                "downloadShare": 1.0}

    @staticmethod
    def borya_stuck() -> dict:
        return {**member(BORYA, "Боря"), "download": protocol.DOWNLOAD_RUNNING,
                "downloadShare": 0.30, "downloadSpeed": 50_000, "awaited": True}

    def host_gave_up_on_borya(self, monkeypatch, settings):
        clock = [1000.0]
        monkeypatch.setattr(controller_module.time, "monotonic", lambda: clock[0])
        controller, wire, _reports = wired_controller(monkeypatch, settings)
        enter_room(controller, me_host=True, position=0.0, intent=5)
        FakeCopy.instances[-1].finish("C:/temp/Фильм.mp4", "Фильм")
        feed(controller, protocol.PEERS_STATE, server_ms=now_ms(),
             peers=[self.me_ready(), self.borya_stuck()])
        said: list[str] = []
        controller.notice.connect(lambda text, _kind: said.append(text))
        clock[0] += STALL_LIMIT_SEC + 1
        controller._refresh_waiting()
        overrides = [frame for frame in wire if frame["t"] == protocol.BUFFER_OVERRIDE]
        assert overrides and overrides[-1]["intent"] == 5, "хозяин отпустил Борю"
        assert any("Больше не ждём" in text for text in said)
        return controller, wire, clock

    def test_an_override_lost_with_a_dying_connection_is_sent_again(
        self, monkeypatch, settings
    ):
        """Ключевое требование: сказанное хозяину «больше не ждём» правда и для сервера.

        Сценарий: доля Бори стоит полторы минуты, у хозяина связь ещё
        числится живой (`RoomClient.connected`), и приложение отпускает
        Борю: пишет «Больше не ждём Боря», шлёт «не ждать» и запоминает его
        в `WaitList._released`. Соединение в этот миг уже мёртвое (Wi-Fi
        сменил точку), кадр до сервера не доходит. Хозяин переподключается
        по resume-токену: сервер по-прежнему ждёт Борю у того же барьера.
        `restart_clocks` пускает заново только часы (waiting.py:151-157), а
        `_released` и `_given_up` остаются — `release_due` ложно навсегда
        (waiting.py:69), второго «не ждать» не будет. Комната стоит, хотя
        хозяину сказали, что ждать перестали. Это соседний случай с
        поломкой второго взлома («без связи хозяин никого не отпускает»):
        там кадр не отправлялся, здесь отправился и пропал.
        """
        controller, wire, clock = self.host_gave_up_on_borya(monkeypatch, settings)
        sent = len(wire)

        controller._room._on_disconnected()
        # Часы ожидания тикают и без связи (таймер `_wait_watch`).
        clock[0] += 2.0
        controller._refresh_waiting()
        back_online(controller, host=ME, members=[self.me_ready(), self.borya_stuck()],
                    at=playback(0.0, 5))
        clock[0] += STALL_LIMIT_SEC + 1
        controller._refresh_waiting()
        clock[0] += 2.0
        controller._refresh_waiting()

        again = [frame for frame in wire[sent:] if frame["t"] == protocol.BUFFER_OVERRIDE]
        assert again, (
            "после возврата сервер ждёт Борю у барьера 5, хозяину уже сказали "
            "«больше не ждём», а второе «не ждать» так и не ушло"
        )
        controller.shutdown()

    def test_an_override_dropped_for_a_moved_barrier_is_sent_for_the_new_one(
        self, monkeypatch, settings
    ):
        """Ключевое требование: «не ждать», отброшенное сервером, повторяется для нового барьера.

        Сценарий: хозяин отпускает вставшего Борю («не ждать» барьера 5), а
        в ту же секунду входит Вера: сервер останавливает комнату ради неё и
        открывает барьер 6 (`Room.welcome`). «Не ждать» приходит к серверу
        уже с прежним номером и отбрасывается (`handle_buffer_override`,
        main.py:805) — Боря остаётся в ожидании барьера 6. Вера скачивает
        окно, ждать остаётся одного Борю, но его номер уже лежит в
        `WaitList._released`, и доля его не меняется: `release_due` ложно
        (waiting.py:69), приложение молчит. Комната ждёт Борю бесконечно,
        а хозяину полторы минуты назад написали «Больше не ждём Боря».
        """
        controller, wire, clock = self.host_gave_up_on_borya(monkeypatch, settings)
        sent = len(wire)

        # Сервер: пришла Вера, барьер 6, «не ждать» барьера 5 отброшено.
        vera = {**member(VERA, "Вера"), "download": protocol.DOWNLOAD_IDLE, "awaited": True}
        feed(controller, protocol.PEER_JOINED, peer=vera, members=3)
        feed(controller, protocol.PLAYBACK, action=protocol.PAUSE, by=VERA,
             **playback(0.0, 6))
        feed(controller, protocol.PEERS_STATE, server_ms=now_ms(),
             peers=[self.me_ready(), self.borya_stuck(), vera])
        # Вера докачала окно; ждут одного Борю.
        vera_ready = {**vera, "download": protocol.DOWNLOAD_PLAYABLE, "downloadShare": 0.1,
                      "bufferIntent": 6, "awaited": False}
        clock[0] += 20.0
        feed(controller, protocol.PEERS_STATE, server_ms=now_ms(),
             peers=[self.me_ready(), self.borya_stuck(), vera_ready])
        clock[0] += STALL_LIMIT_SEC + 1
        controller._refresh_waiting()

        again = [frame for frame in wire[sent:] if frame["t"] == protocol.BUFFER_OVERRIDE]
        assert any(frame["intent"] == 6 for frame in again), (
            "сервер ждёт Борю у барьера 6, прежнее «не ждать» он отбросил, а "
            f"приложение хозяина больше ничего не шлёт (после отказа ушло: {again})"
        )
        controller.shutdown()
