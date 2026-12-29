"""Совместный просмотр глазами приложения: поломки седьмого взлома.

Там, где нужна комната, — настоящие ``RoomClient`` и ``WatchSession``
(обвязка из ``test_room_barrier_breaks``); копии роликов на диске —
настоящие функции `local_copy` на разреженных файлах. Каждая проверка
описывает то, что видел человек, и падает на нынешнем коде.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from mediadl.utils.sparse import mark_sparse
from mediadl.watch import local_copy

GB = 1024**3


def sparse_file(path: Path, size: int) -> Path:
    """Файл нужного размера почти без места на диске."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("wb") as output:
        mark_sparse(output)
        output.seek(size - 1)
        output.write(b"\0")
    return path


@pytest.fixture
def copies(tmp_path, monkeypatch):
    """Каталог копий во временной папке; занятые каталоги прошлых проверок забыты."""
    monkeypatch.setattr(local_copy, "copies_root", lambda: tmp_path / "copies")
    local_copy._IN_USE.clear()
    yield tmp_path
    local_copy._IN_USE.clear()


# ---------------------------- R7-1: своя серия вытесняется своей же следующей


class TestTheOwnersKeptClipsSurviveUntilTheyArePlayed:
    def test_the_first_episode_of_a_prepared_season_stays_a_copy(self, copies):
        """Ключевое требование: свои серии, отправленные заранее, остаются копиями до показа.

        Сценарий: обычный вечер. Хозяин до прихода друзей кладёт в очередь
        папку с сезоном. Серии готовятся по одной и уезжают на сервер — в
        комнате место под два файла («текущий и следующий»,
        `MAX_FILES_PER_ROOM`), а пока ничего не играет, уезжают обе первые.
        Каждая после отправки остаётся у хозяина копией
        (`WatchController._on_published` → `keep_as_copy`), «иначе владелец
        скачивает с сервера ровно то, что минуту назад туда отправил».
        Серия в 1080p весит около 1,3 ГБ.

        Вторая серия ложится копией — и `keep_as_copy` тут же зовёт
        `trim_cache()` (local_copy.py:375). Шестой взлом оставил вне бюджета
        только самую свежую копию (local_copy.py:432-436): свежая здесь —
        вторая серия, а первую, которую покажут первой, бюджет в 2 ГБ
        (`_CACHE_BYTES`) уже не вмещает, и её удаляют. Друзья пришли, хозяин
        жмёт «Старт» — и качает с сервера свою же первую серию, а комната
        ждёт его окна наравне со всеми. Так было и до шестого взлома: его
        правка закрыла один большой свой ролик, но не два своих подряд.
        """
        first_url = "https://example.com/media/ACDEFG/0001aaaa/s01e01.mp4"
        second_url = "https://example.com/media/ACDEFG/0002bbbb/s01e02.mp4"
        first = sparse_file(copies / "prepared" / "s01e01.mp4", int(1.3 * GB))
        second = sparse_file(copies / "prepared" / "s01e02.mp4", int(1.3 * GB))

        assert local_copy.keep_as_copy(first_url, first, "Серия 1", ours=True) is not None
        assert local_copy.find_copy(first_url) is not None, "исходно первая серия легла копией"

        assert local_copy.keep_as_copy(second_url, second, "Серия 2", ours=True) is not None

        assert local_copy.find_copy(first_url) is not None, (
            "вторая своя серия легла копией и вытеснила первую: её ещё не показывали, "
            "и хозяин будет качать с сервера то, что сам туда отправил"
        )


# ------------- R7-2: досмотренный большой фильм теперь не уходит (регрессия e6b6548)


class TestAWatchedBigFilmDoesNotOutstayItsWelcome:
    def test_switching_to_the_own_clip_does_not_evict_it_for_the_film_just_watched(
        self, copies, monkeypatch, request
    ):
        """Ключевое требование: «Следующий» на свой ролик не стирает его копию.

        Сценарий: комната смотрит фильм Бори (2 ГБ, лежит на сервере). Он
        качается фрагментами фоном, пока все смотрят. В это время серия
        хозяина (0,8 ГБ) уезжает на сервер и остаётся у него копией. Фильм
        у хозяина докачивается позже, чем легла копия, — опись фильма
        записана при окончании загрузки (`remember_copy` в `_take_from_room`).
        Фильм кончился, хозяин жмёт «Следующий».

        `LocalCopy.fetch` сначала отпускает фильм (`release` →
        `trim_cache`, local_copy.py:811-812, 958), а копию нового ролика ищет
        уже потом (local_copy.py:815). В момент уборки фильм — самая свежая
        копия и остаётся вне бюджета, а серия хозяина рядом с ним в 2 ГБ не
        влезает и удаляется. Следом `find_copy` её уже не находит: хозяин
        качает свою серию с сервера, и комната ждёт его окна.

        До шестого взлома (e6b6548) проверка проходила: фильм больше бюджета
        уходил сам, а серия хозяина оставалась. Правка «самая свежая копия
        вне бюджета» защищает свой ролик только до тех пор, пока он самый
        свежий, — а при переключении самым свежим оказывается досмотренное.
        """
        from PySide6.QtCore import QCoreApplication

        from tests.unit.test_round4_cowatch import pump_until

        app = QCoreApplication.instance() or QCoreApplication([])
        started: list[str] = []

        class NoNetwork(local_copy._FetchTask):
            """Keep the real cache lookup; only hold the network boundary."""

            def _take_from_room(self, _pin) -> None:
                started.append(self._url)
                assert self._cancelled.wait(10), "fixture download was not retired"

        monkeypatch.setattr(local_copy, "_FetchTask", NoNetwork)

        own_url = "https://example.com/media/ACDEFG/0003cccc/episode.mp4"
        film_url = "https://example.com/media/ACDEFG/0004dddd/film.mp4"

        # Комната включила фильм Бори: он качается фоном.
        copy = local_copy.LocalCopy(settings=None)

        def retire():
            copy.cancel()
            copy.release()
            copy.begin_shutdown()
            pump_until(lambda: copy.drained, 5.0)

        # Register before fetch: an initial cache assertion must not leak the
        # held network worker into unrelated later Qt tests.
        request.addfinalizer(retire)
        copy.fetch(film_url, pin="")
        pump_until(lambda: bool(started), 3.0)
        assert started == [film_url], "исходно фильм качается"

        # Пока смотрят, своя серия хозяина уехала на сервер и легла копией.
        own = sparse_file(copies / "prepared" / "episode.mp4", int(0.8 * GB))
        assert local_copy.keep_as_copy(own_url, own, "Серия", ours=True) is not None

        # Фильм докачался — так, как это делает `_take_from_room`: файл в
        # каталоге копии, опись, сигнал окончания.
        film = sparse_file(copy._folder / "film.mp4", 2 * GB)
        local_copy.remember_copy(copy._folder, film, film_url, "Фильм")
        copy._signals.complete.emit(str(film), "Фильм")
        QCoreApplication.processEvents()
        assert copy.path == str(film), "исходно фильм докачан и смотрится с диска"
        assert local_copy.find_copy(own_url) is not None, "исходно серия хозяина на диске"

        # Фильм кончился, хозяин жмёт «Следующий» — комната включает его серию.
        started.clear()
        copy.fetch(own_url, pin="")
        pump_until(lambda: bool(copy.path) or bool(started), 3.0)

        assert not started and copy.path.endswith("episode.mp4"), (
            "хозяин включил свою серию, а её копию стёрли в пользу только что "
            f"досмотренного фильма: загрузка начата заново ({started})"
        )
        assert app is QCoreApplication.instance()

    def test_the_next_clip_downloads_when_only_the_watched_copy_takes_the_space(
        self, copies, monkeypatch, settings
    ):
        """Ключевое требование: досмотренная копия не отнимает место у следующего ролика.

        Сценарий: у Бори ноутбук с небольшим диском — под ролики свободно
        7 ГБ. Комната посмотрела фильм Ани (5 ГБ): он скачался Боре целиком
        и лежит копией. Хозяин жмёт «Следующий» — серия на 3 ГБ с сервера.

        До шестого взлома досмотренная копия больше бюджета (2 ГБ,
        `_CACHE_BYTES`) уходила в ту же секунду, как её переставали смотреть
        (`LocalCopy.fetch` → `release` → `trim_cache`). Шестой взлом ради
        своего ролика владельца оставил вне бюджета самую свежую копию
        любого размера (local_copy.py:432-436) — а при переключении самая
        свежая как раз досмотренный фильм. Он остаётся на диске, и загрузка
        серии сразу отказывает: «ролику комнаты нужно ещё 3 ГБ, свободно 2»
        (`FragmentedMedia`, fragmented.py:799-808) — «Недостаточно места на
        диске», хотя место держит само приложение. «Попробовать снова» идёт
        тем же путём: фильм по-прежнему самый свежий, и отказ повторяется до
        перезапуска приложения.
        """
        import threading
        from types import SimpleNamespace

        from mediadl.watch import fragmented, pinned_http
        from tests.unit.test_round4_cowatch import pump_until, remote

        capacity = 7 * GB

        def disk_usage(_folder):
            used = sum(item.stat().st_size for item in copies.rglob("*") if item.is_file())
            return SimpleNamespace(total=capacity, used=used, free=max(0, capacity - used))

        monkeypatch.setattr(fragmented, "shutil", SimpleNamespace(disk_usage=disk_usage))
        monkeypatch.setattr(local_copy, "partials_root", lambda: copies / "partials")
        monkeypatch.setattr(pinned_http, "probe_file", lambda _url, _pin, **_kwargs: remote(3 * GB))
        stop = threading.Event()

        def slow_range(_url, _pin, _start, _end, **_kwargs):
            stop.wait(10.0)
            raise pinned_http.Stopped

        monkeypatch.setattr(pinned_http, "read_range", slow_range)

        film_url = "https://example.com/media/ACDEFG/0005eeee/film.mp4"
        episode_url = "https://example.com/media/ACDEFG/0006ffff/episode.mp4"
        film_folder = local_copy.new_copy_dir()
        film = sparse_file(film_folder / "film.mp4", 5 * GB)
        local_copy.remember_copy(film_folder, film, film_url, "Фильм Ани")
        # Фильм скачивался этой же копией и весь вечер был занят показом.
        previous_owner = local_copy._FolderLease(film_folder)
        copy = local_copy.LocalCopy(settings)
        told: list[str] = []
        copy.failed.connect(told.append)
        attached: list[bool] = []
        try:
            # Комната смотрит фильм Ани с готовой копии.
            copy.fetch(film_url, pin="")
            pump_until(lambda: bool(copy.path), 3.0)
            assert copy.path == str(film), "исходно фильм смотрят с диска"
            previous_owner.close()  # the ready-file handoff now belongs to LocalCopy

            # «Следующий»: комната включила серию с сервера.
            copy.fetch(episode_url, pin="")
            pump_until(lambda: bool(told) or copy._stream is not None, 10.0)
            attached.append(copy._stream is not None)
        finally:
            previous_owner.close()
            stop.set()
            copy.cancel()
            copy.release()
            copy.begin_shutdown()
            pump_until(lambda: copy.drained, 5.0)

        assert not told and attached[0], (
            "серия не качается: «" + (told[-1] if told else "?") + "» — а место на "
            "диске держит копия уже досмотренного фильма на 5 ГБ"
        )


# ------------- «готов» в другой комнате с тем же роликом (скрытая регрессия b0ab0db)


class TestTheSameClipInAnotherRoomIsReportedThere:
    def test_moving_to_another_room_with_the_same_clip_reports_it_ready_there(
        self, monkeypatch, settings
    ):
        """Ключевое требование: готовый ролик докладывается и новой комнате, если в ней тот же.

        Сценарий: Боря досмотрел фильм в одной комнате — копия у него целиком.
        Друзья зовут в соседнюю комнату того же сервера, где включён тот же
        фильм; номер ролика там совпал (у обеих комнат он третий).

        При входе клиент забывает ревизию прежней комнаты
        (`RoomClient._handle_room`), и повтор доклада из `_on_room_changed`
        уходит с ревизией 0 — сервер его отбрасывает (main.py:729-731).
        Следом приходит SOURCE новой комнаты с тем же адресом и той же
        ревизией: для сеанса это «ничего не изменилось» (session.py
        `_on_source`), и доклад больше не повторяется. Пока готовность
        считалась окончательным словом, её разносил первый же доклад плеера;
        после b0ab0db повтор отсеивается, и новая комната ждёт Борю с полным
        файлом до автоотпуска хозяином.
        """
        from mediadl.watch import protocol
        from tests.unit.room_client_state import awaiting_room
        from tests.unit.test_room_barrier_breaks import (
            HOST,
            ME,
            URL,
            enter_room,
            feed,
            member,
            playback,
            wired_controller,
        )
        from tests.unit.test_watch_controller_lifecycle import FakeCopy, FakeProcess

        def reports(wire):
            return [
                (frame["state"], frame["revision"])
                for frame in wire if frame["t"] == protocol.DOWNLOAD_REPORT
            ]

        controller, wire, _reports = wired_controller(monkeypatch, settings)
        enter_room(controller, me_host=False, position=0.0, intent=5, auto_resume=False)
        FakeCopy.instances[-1].finish("C:/temp/Фильм.mp4", "Фильм")
        process = FakeProcess.instances[-1]
        process.duration = 3600.0
        assert reports(wire)[-1] == (protocol.DOWNLOAD_READY, 3), "исходно готовность доложена"
        before = len(reports(wire))

        # Соседняя комната того же сервера: тот же фильм, тот же номер ролика.
        # Snapshot is accepted only for an explicit current enter intent.
        awaiting_room(controller._room, "KLM-NPR")
        feed(
            controller,
            protocol.ROOM,
            code="KLM-NPR",
            host=HOST,
            private=False,
            members=[member(HOST, "Хозяин", host=True), member(ME, "Я")],
            source={"kind": protocol.SOURCE_URL, "url": URL, "title": "Фильм", "revision": 3},
            playback=playback(0.0, 1, auto_resume=False),
            queue=[],
            queue_revision=0,
        )
        process.stateChanged.emit()

        told = reports(wire)[before:]
        assert (protocol.DOWNLOAD_READY, 3) in told, (
            f"в новой комнате с тем же роликом готовность не доложена с её ревизией: {told}"
        )
        controller.shutdown()

    def test_reconnecting_to_the_same_room_is_not_a_restart_of_the_clip(self):
        """Обратная половина: своя же комната после обрыва ролик заново не включает.

        Иначе каждый обрыв сбрасывал бы у хозяина отсчёт вставших и тех, кого
        он уже отпустил (`_on_clip_restarted` → `WaitList.reset`).
        """
        from mediadl.watch import protocol
        from mediadl.watch.session import WatchSession
        from tests.unit.test_watch_session import FakePlayer, FakeRoom

        room = FakeRoom()
        session = WatchSession(room, FakePlayer())
        restarted: list[bool] = []
        session.clipRestarted.connect(lambda: restarted.append(True))
        source = {
            "kind": protocol.SOURCE_URL,
            "url": "https://example.com/media/ACDEFG/0001aaaa/film.mp4",
            "title": "Фильм",
            "revision": 3,
        }
        playback = {"position": 10.0, "paused": False, "at_ms": room.now}

        for _ in range(2):   # вход и переподключение к той же комнате
            room.roomEntered.emit(protocol.message(
                protocol.ROOM, code="ACD-EFG", private=False,
                source=source, playback=playback
            ))
            room.sourceReceived.emit(protocol.message(
                protocol.SOURCE, **source, playback=playback
            ))

        assert not restarted, "переподключение к той же комнате сочтено перезапуском ролика"
