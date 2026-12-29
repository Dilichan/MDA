"""Кого комната ждёт: пришедшие, ушедшие, вернувшиеся и зависшие.

Комната не начинает, пока кто-то ещё качает. Правило нужное — иначе
человек присоединяется к фильму на двадцатой минуте, — но у него есть
цена: один участник держит всех. Держать может кто угодно и сколько
угодно: у него упал интернет, он отошёл от компьютера, его загрузка
встала на 3%.

Кого ждать, решает барьер сервера и называет полем ``awaited``. Здесь
закреплено, что приложение показывает именно его ответ, и где проходит
граница между «медленно» и «никак», после которой хозяин отпускает
вставшего у сервера.
"""

from __future__ import annotations

from types import SimpleNamespace

from mediadl.ui.controllers import watch_controller as controller_module
from mediadl.watch import protocol
from mediadl.watch.waiting import STALL_LIMIT_SEC, WaitList

from .test_watch_controller_lifecycle import FakeCopy, make_controller


def member(
    peer_id: str, name: str, state: str, share: float = 0.1, *, awaited: bool | None = None
) -> dict:
    """Участник, каким его шлёт сервер с открытым барьером.

    Барьер ждёт тех, у кого окна нет: не начавших и качающих. Где сервер
    решил иначе — пропустил по слову хозяина, — проверка говорит это явно.
    """
    if awaited is None:
        awaited = state in {protocol.DOWNLOAD_IDLE, protocol.DOWNLOAD_RUNNING}
    return {
        "id": peer_id, "name": name, "download": state, "downloadShare": share,
        "awaited": awaited,
    }


def names(entries: list[dict]) -> list[str]:
    return [str(entry.get("name")) for entry in entries]


class TestWhoHoldsTheRoom:
    def test_the_one_the_server_awaits_is_awaited(self):
        waiting = WaitList()

        waiting.update([member("1", "Аня", protocol.DOWNLOAD_RUNNING)], now=0.0)

        assert names(waiting.awaited) == ["Аня"]

    def test_a_download_the_server_does_not_wait_for_holds_nobody(self):
        """Ключевое требование: ждём того, кого ждёт сервер, а не всех качающих.

        Хозяин велел не ждать Борю — сервер помнит это до перемотки. Список
        по состоянию загрузки показывал бы «Ждём Борю» и гасил «Паузу»
        участнику с правом управления, пока комната давно смотрит.
        """
        waiting = WaitList()

        waiting.update(
            [member("1", "Боря", protocol.DOWNLOAD_RUNNING, 0.3, awaited=False)], now=0.0
        )

        assert waiting.awaited == []

    def test_the_one_the_server_awaits_again_is_awaited_again(self):
        """После перемотки сервер снова ждёт пропущенного — и экран тоже."""
        waiting = WaitList()
        waiting.update(
            [member("1", "Боря", protocol.DOWNLOAD_RUNNING, 0.3, awaited=False)], now=0.0
        )

        waiting.update([member("1", "Боря", protocol.DOWNLOAD_RUNNING, 0.31)], now=1.0)

        assert names(waiting.awaited) == ["Боря"]


class TestComingAndGoing:
    def test_the_one_who_left_is_dropped_at_once(self):
        """Ключевое требование: ушедшего не ждут ни секунды."""
        waiting = WaitList()
        waiting.update([member("1", "Аня", protocol.DOWNLOAD_RUNNING)], now=0.0)

        waiting.update([], now=1.0)

        assert waiting.awaited == []

    def test_a_returning_one_gets_the_clock_from_scratch(self):
        """Иначе зависший выходил бы и возвращался в то же положение."""
        waiting = WaitList()
        waiting.update([member("1", "Аня", protocol.DOWNLOAD_RUNNING, 0.3)], now=0.0)
        waiting.update([member("1", "Аня", protocol.DOWNLOAD_RUNNING, 0.3)],
                       now=STALL_LIMIT_SEC)
        assert waiting.release_due

        waiting.update([], now=STALL_LIMIT_SEC + 1)
        waiting.update([member("1", "Аня", protocol.DOWNLOAD_IDLE, -1.0)],
                       now=STALL_LIMIT_SEC + 2)

        assert names(waiting.awaited) == ["Аня"]
        assert not waiting.release_due


class TestSlowVersusStuck:
    def test_slow_but_moving_is_waited_for_as_long_as_it_takes(self):
        """Ключевое требование: медленный интернет не наказывается.

        Ролик на два часа по слабому каналу качается дольше предела
        ожидания. Пока доля растёт, человек делает всё, что может.
        """
        waiting = WaitList()
        now = 0.0
        share = 0.0
        for _ in range(20):
            now += STALL_LIMIT_SEC / 2
            share += 0.01
            stopped = waiting.update(
                [member("1", "Аня", protocol.DOWNLOAD_RUNNING, share)], now
            )
            assert stopped == []

        assert not waiting.release_due, "собрались отпустить того, кто качает"

    def test_a_frozen_download_is_let_go(self):
        """Ключевое требование: вставшую загрузку ждут не вечно."""
        waiting = WaitList()
        waiting.update([member("1", "Аня", protocol.DOWNLOAD_RUNNING, 0.03)], now=0.0)

        stopped = waiting.update(
            [member("1", "Аня", protocol.DOWNLOAD_RUNNING, 0.03)], now=STALL_LIMIT_SEC
        )

        assert stopped == ["Аня"]
        assert waiting.release_due
        assert waiting.release() == ["Аня"]

    def test_the_silent_one_is_given_the_same_chance(self):
        """Не начавший качать тоже не может держать комнату вечно."""
        waiting = WaitList()
        waiting.update([member("1", "Аня", protocol.DOWNLOAD_IDLE, -1.0)], now=0.0)

        waiting.update([member("1", "Аня", protocol.DOWNLOAD_IDLE, -1.0)],
                       now=STALL_LIMIT_SEC)

        assert waiting.release_due

    def test_it_is_said_once(self):
        """Сообщение раз в две секунды — это не сообщение, а шум."""
        waiting = WaitList()
        waiting.update([member("1", "Аня", protocol.DOWNLOAD_RUNNING, 0.03)], now=0.0)
        waiting.update([member("1", "Аня", protocol.DOWNLOAD_RUNNING, 0.03)],
                       now=STALL_LIMIT_SEC)
        waiting.release()

        again = waiting.update(
            [member("1", "Аня", protocol.DOWNLOAD_RUNNING, 0.03)],
            now=STALL_LIMIT_SEC * 2,
        )

        assert again == []
        assert not waiting.release_due, "«не ждать» ушло бы серверу второй раз"

    def test_a_download_that_moved_again_is_not_let_go(self):
        """Загрузка ожила — человек снова в деле."""
        waiting = WaitList()
        waiting.update([member("1", "Аня", protocol.DOWNLOAD_RUNNING, 0.03)], now=0.0)
        waiting.update([member("1", "Аня", protocol.DOWNLOAD_RUNNING, 0.03)],
                       now=STALL_LIMIT_SEC)

        waiting.update([member("1", "Аня", protocol.DOWNLOAD_RUNNING, 0.04)],
                       now=STALL_LIMIT_SEC + 1)

        assert not waiting.release_due

    def test_the_stuck_one_is_not_let_go_while_another_downloads(self):
        """Ключевое требование: «не ждать» не отпускает того, кто качает.

        Сервер отпускает всех неготовых разом. Пока Вера качает, отпустить
        вставшего Борю значило бы отпустить и её — и она осталась бы без
        окна в уже идущей комнате.
        """
        waiting = WaitList()
        people = [
            member("1", "Боря", protocol.DOWNLOAD_RUNNING, 0.03),
            member("2", "Вера", protocol.DOWNLOAD_RUNNING, 0.10),
        ]
        waiting.update(people, now=0.0)

        people[1] = member("2", "Вера", protocol.DOWNLOAD_RUNNING, 0.50)
        waiting.update(people, now=STALL_LIMIT_SEC)
        assert not waiting.release_due

        # Вера докачала окно: ждать остаётся одного вставшего.
        people[1] = member("2", "Вера", protocol.DOWNLOAD_PLAYABLE, 0.55)
        waiting.update(people, now=STALL_LIMIT_SEC + 1)

        assert waiting.release_due
        assert waiting.release() == ["Боря"]

    def test_nobody_is_given_up_while_the_room_cannot_be_heard(self):
        """Ключевое требование: без связи застывшая доля — не зависание."""
        waiting = WaitList()
        people = [member("1", "Аня", protocol.DOWNLOAD_RUNNING, 0.03)]
        waiting.update(people, now=0.0)

        stopped = waiting.update(people, now=STALL_LIMIT_SEC * 3, counting=False)

        assert stopped == []
        assert not waiting.release_due
        assert names(waiting.awaited) == ["Аня"], "список без связи показывается как был"

    def test_the_clock_starts_over_when_the_room_is_heard_again(self):
        waiting = WaitList()
        people = [member("1", "Аня", protocol.DOWNLOAD_RUNNING, 0.03)]
        waiting.update(people, now=0.0)
        waiting.update(people, now=STALL_LIMIT_SEC * 3, counting=False)

        waiting.restart_clocks(STALL_LIMIT_SEC * 3)
        assert waiting.update(people, now=STALL_LIMIT_SEC * 3 + 1) == []
        assert waiting.update(people, now=STALL_LIMIT_SEC * 4) == ["Аня"]

    def test_the_stuck_are_let_go_again_for_a_new_barrier(self):
        """Ключевое требование: «не ждать» прежнего барьера не отпускает у нового."""
        waiting = WaitList()
        people = [member("1", "Боря", protocol.DOWNLOAD_RUNNING, 0.3)]
        waiting.update(people, now=0.0, barrier=5)
        waiting.update(people, now=STALL_LIMIT_SEC, barrier=5)
        assert waiting.release() == ["Боря"]
        assert not waiting.release_due

        waiting.update(people, now=STALL_LIMIT_SEC + 1, barrier=6)

        assert waiting.release_due, "сервер ждёт Борю у барьера 6, а отпускать некому"

    def test_the_stuck_are_let_go_again_after_a_break(self):
        """«Не ждать», ушедшее в умиравшее соединение, повторяется после возврата."""
        waiting = WaitList()
        people = [member("1", "Боря", protocol.DOWNLOAD_RUNNING, 0.3)]
        waiting.update(people, now=0.0)
        waiting.update(people, now=STALL_LIMIT_SEC)
        waiting.release()

        waiting.restart_clocks(STALL_LIMIT_SEC * 2)
        waiting.update(people, now=STALL_LIMIT_SEC * 2)

        assert waiting.release_due

    def test_a_new_clip_starts_the_count_over(self):
        """Зависший на прошлом ролике не лишается права на новый."""
        waiting = WaitList()
        waiting.update([member("1", "Аня", protocol.DOWNLOAD_RUNNING, 0.03)], now=0.0)
        waiting.update([member("1", "Аня", protocol.DOWNLOAD_RUNNING, 0.03)],
                       now=STALL_LIMIT_SEC)

        waiting.reset()
        waiting.update([member("1", "Аня", protocol.DOWNLOAD_RUNNING, 0.0)],
                       now=STALL_LIMIT_SEC + 1)

        assert names(waiting.awaited) == ["Аня"]
        assert not waiting.release_due


def playing(controller) -> None:
    """Комната показывает ролик: только тогда кого-то и ждут.

    Пока в комнате пусто, ждать некого — качать нечего, и «Начать не
    дожидаясь» начинать нечего.
    """
    assert controller._ensure_ready()
    controller._session.source_url = "https://example.com/идёт"
    controller._on_session_source("https://example.com/идёт", "Ролик")


class TestTheRoomScreen:
    """То же самое, но так, как это видит экран комнаты."""

    def clock(self, monkeypatch, moment: dict[str, float]) -> None:
        monkeypatch.setattr(
            controller_module, "time", SimpleNamespace(monotonic=lambda: moment["now"])
        )

    def hosting(self, monkeypatch, settings, moment):
        self.clock(monkeypatch, moment)
        controller = make_controller(monkeypatch, settings)
        room = type(controller._room)
        monkeypatch.setattr(room, "is_host", property(lambda _self: True))
        monkeypatch.setattr(room, "connected", property(lambda _self: True))
        monkeypatch.setattr(room, "in_room", property(lambda _self: True))
        released: list[bool] = []
        monkeypatch.setattr(
            controller._room, "buffer_override", lambda _intent, **_kwargs: released.append(True) or True
        )
        return controller, released

    def test_waiting_text_follows_the_server(self, monkeypatch, settings):
        moment = {"now": 0.0}
        controller, _released = self.hosting(monkeypatch, settings, moment)
        playing(controller)

        controller._on_members([member("1", "Аня", protocol.DOWNLOAD_RUNNING, 0.4)])
        assert "Аня" in controller.waitText
        assert controller.everyoneReady is False

        controller._on_members(
            [member("1", "Аня", protocol.DOWNLOAD_RUNNING, 0.4, awaited=False)]
        )
        assert controller.waitText == ""
        assert controller.everyoneReady is True
        controller.shutdown()

    def test_the_host_lets_a_stuck_download_go_at_the_server(self, monkeypatch, settings):
        """Ключевое требование: «Больше не ждём» хозяина слышит сервер."""
        moment = {"now": 0.0}
        controller, released = self.hosting(monkeypatch, settings, moment)
        playing(controller)
        said: list[str] = []
        controller.notice.connect(lambda text, _kind: said.append(text))
        controller._on_members([member("1", "Аня", protocol.DOWNLOAD_RUNNING, 0.4)])

        moment["now"] = STALL_LIMIT_SEC
        controller._refresh_waiting()
        controller._refresh_waiting()

        assert released == [True], "серверу «не ждать» не сказали — или сказали дважды"
        assert said == ["Больше не ждём Аня: загрузка стоит на месте"]
        controller.shutdown()

    def test_a_guest_does_not_let_anyone_go(self, monkeypatch, settings):
        """Отпускает хозяин. Гость видит ответ сервера, своего решения нет."""
        moment = {"now": 0.0}
        controller, released = self.hosting(monkeypatch, settings, moment)
        monkeypatch.setattr(type(controller._room), "is_host", property(lambda _self: False))
        playing(controller)
        said: list[str] = []
        controller.notice.connect(lambda text, _kind: said.append(text))
        controller._on_members([member("1", "Аня", protocol.DOWNLOAD_RUNNING, 0.4)])

        moment["now"] = STALL_LIMIT_SEC
        controller._refresh_waiting()

        assert released == []
        assert said == []
        assert "Аня" in controller.waitText, "сервер Аню ждёт — и экран обязан"
        controller.shutdown()

    def test_nobody_is_let_go_when_the_release_did_not_go_out(self, monkeypatch, settings):
        """Ключевое требование: «Больше не ждём» — только если «не ждать» ушло серверу.

        Между приветствием и комнатой клиент кадр не шлёт; приложение же
        объявляло «больше не ждём» и помнило участника отпущенным — а
        сервер ждал его дальше.
        """
        moment = {"now": 0.0}
        controller, _released = self.hosting(monkeypatch, settings, moment)
        sent: list[bool] = []
        went_out = [False]
        monkeypatch.setattr(
            controller._room, "buffer_override",
            lambda _intent: sent.append(went_out[0]) or went_out[0],
        )
        playing(controller)
        said: list[str] = []
        controller.notice.connect(lambda text, _kind: said.append(text))
        controller._on_members([member("1", "Аня", protocol.DOWNLOAD_RUNNING, 0.4)])

        moment["now"] = STALL_LIMIT_SEC
        controller._refresh_waiting()
        assert sent == [False] and said == [], said

        went_out[0] = True
        controller._refresh_waiting()

        assert said == ["Больше не ждём Аня: загрузка стоит на месте"]
        controller.shutdown()

    def test_the_clock_runs_only_while_someone_is_awaited(self, monkeypatch, settings):
        """Таймер в покое — это проценты ядра на пустом месте."""
        moment = {"now": 0.0}
        self.clock(monkeypatch, moment)
        controller = make_controller(monkeypatch, settings)
        playing(controller)

        controller._on_members([member("1", "Аня", protocol.DOWNLOAD_RUNNING, 0.4)])
        assert controller._wait_watch.isActive()

        controller._on_members([member("1", "Аня", protocol.DOWNLOAD_READY, 1.0)])

        assert not controller._wait_watch.isActive()
        controller.shutdown()

    def test_start_anyway_belongs_to_the_host(self, monkeypatch, settings):
        moment = {"now": 0.0}
        controller, released = self.hosting(monkeypatch, settings, moment)
        monkeypatch.setattr(type(controller._room), "is_host", property(lambda _self: False))
        playing(controller)
        controller._on_members([member("1", "Аня", protocol.DOWNLOAD_RUNNING, 0.4)])

        controller.startAnyway()

        assert released == [], "гость распустил ожидание комнаты"
        assert controller.everyoneReady is False
        controller.shutdown()

    def test_start_anyway_starts_the_show(self, monkeypatch, settings):
        """Одно атомарное продолжение уходит сразу, без «Ждём Аню»."""
        moment = {"now": 0.0}
        controller, released = self.hosting(monkeypatch, settings, moment)
        assert controller._ensure_ready()
        controller._player.ready_to_play = True
        controller._player.paused = True
        controller._room._peer_id = "host"
        controller._on_members([
            {**member("host", "Хозяин", protocol.DOWNLOAD_READY), "canStartAnyway": True},
            member("1", "Аня", protocol.DOWNLOAD_RUNNING, 0.4),
        ])
        playing(controller)
        said: list[str] = []
        controller.notice.connect(lambda text, _kind: said.append(text))

        controller.startAnyway()

        assert released == [True]
        assert controller._session.controls == [], "атомарный start не требует второго CONTROL"
        assert controller._player.paused, "свой плеер тронулся раньше общего запуска"
        assert said == [], f"после «не ждать» сказали: {said}"
        controller.shutdown()


class TestTheClockStartsWhenThereIsSomethingToDownload:
    """Часы ожидания идут, только пока есть что качать.

    Из журнала вечера, и так трижды подряд::

        06:33:29  Комната перестала ждать участника: загрузка стоит
        06:38:56  Источник комнаты: ...S01E03
        06:42:47  Ролик скачан

    Хозяин пять минут пережимал файл у себя. На сервере его не было, у
    всех остальных ноль скачанного — и через полторы минуты комната
    объявляла их зависшими. Человек читал «больше не ждём», а качать в
    это время было нечего.
    """

    def test_nobody_is_given_up_before_the_file_exists(self):
        """Ключевое требование: нет файла — нет и отсчёта."""
        waiting = WaitList()
        people = [member("1", "Аня", protocol.DOWNLOAD_IDLE, -1.0)]

        waiting.update(people, now=0.0, clip_ready=False)
        stopped = waiting.update(people, now=STALL_LIMIT_SEC * 5, clip_ready=False)

        assert stopped == []
        assert waiting.awaited == []
        assert not waiting.release_due

    def test_the_clock_starts_from_the_moment_the_file_appears(self):
        """Отсчёт идёт от появления файла, а не от объявления ролика."""
        waiting = WaitList()
        people = [member("1", "Аня", protocol.DOWNLOAD_IDLE, -1.0)]

        # Пять минут пережатия у хозяина.
        waiting.update(people, now=0.0, clip_ready=False)
        waiting.update(people, now=300.0, clip_ready=False)

        # Файл появился: ждём, как и положено, с этой секунды.
        waiting.update(people, now=300.0, clip_ready=True)
        assert names(waiting.awaited) == ["Аня"]

        assert waiting.update(people, now=300.0 + STALL_LIMIT_SEC - 1,
                              clip_ready=True) == []
        assert waiting.update(people, now=300.0 + STALL_LIMIT_SEC,
                              clip_ready=True) == ["Аня"]

    def test_the_room_screen_says_nothing_about_waiting_yet(
        self, monkeypatch, settings
    ):
        """То же самое так, как это видит хозяин: ни слова про ожидание."""
        moment = {"now": 0.0}
        monkeypatch.setattr(controller_module.time, "monotonic", lambda: moment["now"])
        controller = make_controller(monkeypatch, settings)
        monkeypatch.setattr(type(controller._room), "is_host", property(lambda _self: True))
        released: list[bool] = []
        monkeypatch.setattr(
            controller._room, "buffer_override", lambda _intent: released.append(True) or True
        )
        assert controller._ensure_ready()
        said: list[str] = []
        controller.notice.connect(lambda text, _kind: said.append(text))

        # Ролика в комнате ещё нет: хозяин пережимает файл у себя.
        controller._on_members([member("1", "Аня", protocol.DOWNLOAD_IDLE, -1.0)])
        moment["now"] = STALL_LIMIT_SEC * 3
        controller._refresh_waiting()

        assert not any("Больше не ждём" in text for text in said), said
        assert released == []
        assert controller.waitText == ""
        assert not controller._wait_watch.isActive()
        controller.shutdown()


class TestReportsKeepASlowDownloadInTheRoom:
    """Медленная, но живая загрузка не выглядит вставшей.

    Доклад уходил только по сдвигу на пять пунктов, а комната переставала
    ждать через полторы минуты без перемен. У человека на трёх мегабитах
    пять процентов фильма шли дольше, и комната начинала без него — на
    двадцатой секунде после «Смотреть», когда у него не было и пяти
    процентов.
    """

    URL = "https://сервер/media/комната/фильм.mp4"

    def reporting(self, monkeypatch, settings, moment):
        monkeypatch.setattr(
            controller_module, "time", SimpleNamespace(monotonic=lambda: moment["now"])
        )
        controller = make_controller(monkeypatch, settings)
        assert controller._ensure_ready()
        room_type = type(controller._room)
        monkeypatch.setattr(room_type, "connected", property(lambda _self: True))
        monkeypatch.setattr(room_type, "in_room", property(lambda _self: True))
        sent: list[tuple[str, float]] = []
        monkeypatch.setattr(
            controller._room, "report_download",
            lambda state, share=-1.0, **_details: sent.append((state, share)),
        )
        return controller, sent

    def test_ten_minutes_of_slow_progress_keep_the_wait(self, monkeypatch, settings):
        """Ключевое требование: 0,4 % за двадцать секунд — комната ждёт все десять минут.

        Идёт через настоящий путь: загрузка докладывает контроллеру,
        контроллер — комнате, а комната решает по тому, что ей доложили.
        """
        moment = {"now": 0.0}
        controller, sent = self.reporting(monkeypatch, settings, moment)
        room = WaitList()
        controller._on_open_requested(self.URL, "Фильм")
        share = 0.0

        for _step in range(30):
            moment["now"] += 20.0
            share += 0.004
            # Секунда между докладами давно прошла: в модельном времени
            # таймер-заслонку никто бы не застал включённым.
            controller._report_gate.stop()
            FakeCopy.instances[-1].progress.emit(share, 50_000.0, 3000.0)
            state, reported = sent[-1]
            stopped = room.update([member("me", "Я", state, reported)], now=moment["now"])

            assert stopped == [], f"комната перестала ждать на {moment['now']:.0f} с"
        controller.shutdown()

    def test_a_download_that_really_stopped_still_stops_the_wait(self, monkeypatch, settings):
        """Обратная половина: без единого байта доклады не идут, и ждать перестают."""
        moment = {"now": 0.0}
        controller, sent = self.reporting(monkeypatch, settings, moment)
        room = WaitList()
        controller._on_open_requested(self.URL, "Фильм")
        controller._report_gate.stop()
        FakeCopy.instances[-1].progress.emit(0.2, 50_000.0, 3000.0)
        stopped: list[str] = []

        for _step in range(10):
            moment["now"] += 20.0
            controller._report_gate.stop()
            FakeCopy.instances[-1].progress.emit(0.2, 0.0, 0.0)
            state, reported = sent[-1]
            stopped += room.update([member("me", "Я", state, reported)], now=moment["now"])

        assert stopped == ["Я"]
        controller.shutdown()

    def test_reports_are_more_frequent_than_the_patience_of_the_room(self):
        """Правило на двоих: доклад обязан приходить заметно чаще предела ожидания."""
        assert controller_module.DOWNLOAD_REPORT_EVERY_SEC * 3 <= STALL_LIMIT_SEC

    def test_a_new_connection_hears_the_last_report_again(self, monkeypatch, settings):
        """Ключевое требование: после обрыва комната снова знает, что ролик у нас есть.

        Сервер принял нас новым участником — «ещё не начинал», — и скачанный
        ролик держал бы всю комнату, пока хозяин не нажмёт «Начать».
        """
        moment = {"now": 0.0}
        controller, sent = self.reporting(monkeypatch, settings, moment)
        controller._on_open_requested(self.URL, "Фильм")
        FakeCopy.instances[-1].finish()
        assert sent[-1] == (protocol.DOWNLOAD_READY, 1.0)
        sent.clear()
        monkeypatch.setattr(type(controller._room), "room_code", property(lambda _self: "ACD-34F"))

        controller._on_room_changed()

        assert sent == [(protocol.DOWNLOAD_READY, 1.0)]
        controller.shutdown()

    def test_a_running_download_is_retold_with_its_fresh_share(self, monkeypatch, settings):
        moment = {"now": 0.0}
        controller, sent = self.reporting(monkeypatch, settings, moment)
        controller._on_open_requested(self.URL, "Фильм")
        controller._report_gate.stop()
        FakeCopy.instances[-1].progress.emit(0.305, 50_000.0, 3000.0)
        moment["now"] += 1.0
        FakeCopy.instances[-1].progress.emit(0.307, 50_000.0, 3000.0)
        sent.clear()
        monkeypatch.setattr(type(controller._room), "room_code", property(lambda _self: "ACD-34F"))

        controller._on_room_changed()

        assert sent == [(protocol.DOWNLOAD_RUNNING, 0.307)]
        controller.shutdown()

    def test_the_first_entry_retells_nothing(self, monkeypatch, settings):
        """Докладывать нечего, пока ролика не было."""
        moment = {"now": 0.0}
        controller = make_controller(monkeypatch, settings)
        sent: list[tuple[str, float]] = []
        monkeypatch.setattr(
            controller._room, "report_download",
            lambda state, share=-1.0, **_details: sent.append((state, share)),
        )
        monkeypatch.setattr(type(controller._room), "room_code", property(lambda _self: "ACD-34F"))
        del moment

        controller._on_room_changed()

        assert sent == []
        controller.shutdown()


class TestNobodyIsToldAboutThemselves:
    def test_my_own_stall_is_not_announced_to_me(self, monkeypatch, settings):
        """«Больше не ждём kitvl» у самого kitvl читалось как отказ от ролика."""
        moment = {"now": 0.0}
        monkeypatch.setattr(
            controller_module, "time", SimpleNamespace(monotonic=lambda: moment["now"])
        )
        controller = make_controller(monkeypatch, settings)
        playing(controller)
        room = type(controller._room)
        monkeypatch.setattr(room, "peer_id", property(lambda _self: "me"))
        monkeypatch.setattr(room, "is_host", property(lambda _self: True))
        monkeypatch.setattr(room, "connected", property(lambda _self: True))
        monkeypatch.setattr(controller._room, "buffer_override", lambda _intent: True)
        said: list[str] = []
        controller.notice.connect(lambda text, _kind: said.append(text))
        members = [
            member("me", "kitvl", protocol.DOWNLOAD_RUNNING, 0.2),
            member("2", "Боря", protocol.DOWNLOAD_RUNNING, 0.3),
        ]
        controller._on_members(members)

        moment["now"] = STALL_LIMIT_SEC
        controller._refresh_waiting()

        assert said == ["Больше не ждём Боря: загрузка стоит на месте"]
        controller.shutdown()
