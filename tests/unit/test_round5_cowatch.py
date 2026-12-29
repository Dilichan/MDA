"""Совместный просмотр глазами приложения: поломки пятого взлома.

Настоящие ``RoomClient`` и ``WatchSession``: кадры сервера подаются в разбор
клиента теми же строками, что пришли бы по сокету (обвязка из
``test_room_barrier_breaks``). Заглушки — процесс проигрывателя и копия
ролика, с договором настоящих; где договора копии мало, копия настоящая
(`LocalCopy`), а подменена только сеть до сервера. Каждая проверка
описывает то, что видел человек; на коде до исправления она падала.
"""

from __future__ import annotations

from types import SimpleNamespace

from PySide6.QtCore import QCoreApplication

from mediadl.config.settings import ServerEntry
from mediadl.downloader.exceptions import DownloadError, ErrorCode
from mediadl.watch import local_copy, pinned_http, protocol
from tests.unit import test_room_barrier_breaks as barrier_module
from tests.unit.test_room_barrier_breaks import (
    BORYA,
    ME,
    URL,
    FaithfulCopy,
    enter_room,
    feed,
    member,
    now_ms,
    playback,
    wired_controller,
)
from tests.unit.test_round4_cowatch import pump_until, remote
from tests.unit.test_upload_queue import FakeRoom, Queue
from tests.unit.test_watch_controller_lifecycle import FakeCopy, FakeProcess

FRAGMENT = protocol.MEDIA_FRAGMENT_BYTES
OTHER_URL = "https://example.com/media/BCDFGH/def456/serial.mp4"


def with_server(controller, monkeypatch) -> None:
    """Сервер в списке есть, но ни сокет, ни опрос места не ходят в сеть."""
    watch = controller._settings.watch
    watch.servers = [
        ServerEntry(id="srv000000001", name="Сервер", url="wss://example.com/watch/ws")
    ]
    watch.current_server = "srv000000001"
    monkeypatch.setattr(controller._room, "open", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(controller._load, "check", lambda *_args, **_kwargs: None)


# ------------------------------------------- готовность одной комнаты в другой


class ReleasingCopy(FaithfulCopy):
    """Копия, которая при новой загрузке забывает прежнюю, — как `LocalCopy`.

    Настоящая `fetch` начинается с `cancel()` и `release()`: карта
    фрагментов, путь и готовность окна обнуляются (local_copy.py:926-952).
    Общая заглушка карту помнит, и готовый прежний фильм выглядел бы
    готовым новым.
    """

    def fetch(self, url: str, pin: str | None = None) -> None:
        super().fetch(url, pin)
        self.path = ""
        self.playable = False
        self.buffer_policy_ready = False
        self.download_map = SimpleNamespace(
            total=0, downloaded=0, speed=0, ranges=(), target=(0, 0), complete=False,
        )


class TestAnotherRoomDoesNotInheritTheReadyCopy:
    def test_joining_another_room_does_not_report_the_previous_clip_as_ready(
        self, monkeypatch, settings
    ):
        """Ключевое требование: в новую комнату не уходит готовность ролика прежней.

        Боря скачал фильм в ACD-EFG, но связь оборвалась. Новую комнату
        нельзя выбрать, пока старая зарезервирована для восстановления.
        После явного выхода и входа в HJK-MNP, где идёт другой ролик с той
        же ревизией источника, готовность прежнего фильма не должна уйти
        новому серверу как готовность нового ролика.
        """
        monkeypatch.setattr(barrier_module, "FaithfulCopy", ReleasingCopy)
        controller, wire, reports = wired_controller(monkeypatch, settings)
        with_server(controller, monkeypatch)
        enter_room(controller, me_host=False, position=0.0, intent=5)
        FakeCopy.instances[-1].finish("C:/temp/Фильм.mp4", "Фильм")
        assert any(state == protocol.DOWNLOAD_READY for state, _ in reports), (
            "исходно фильм прежней комнаты скачан и доложен готовым"
        )

        # Связь пропала: старую комнату ещё можно восстановить, поэтому вход закрыт.
        controller._room._want_connection = True
        controller._room._on_disconnected()
        assert not controller.inRoom
        assert controller.roomReserved
        before = len(wire)
        controller.joinRoom("HJK-MNP")
        assert not any(frame["t"] == protocol.JOIN_ROOM and frame["code"] == "HJK-MNP"
                       for frame in wire[before:])
        assert controller._room._membership.request.code == "ACD-EFG"

        controller.leaveRoom()
        assert not controller.roomReserved
        # Сервер подтверждает новую связь и принимает явный выход из старой комнаты.
        feed(controller, protocol.WELCOME, peer_id="new000000001", name="Боря",
             server_ms=now_ms(), version=protocol.PROTOCOL_VERSION,
             upload_token="u" * 40, resume_token="s" * 40)
        controller.joinRoom("HJK-MNP")
        # A causal fence separates delayed ACD-EFG frames from this enter.
        assert not any(frame["t"] == protocol.JOIN_ROOM and frame["code"] == "HJK-MNP"
                       for frame in wire)
        fence = next(frame for frame in reversed(wire) if frame["t"] == protocol.PING)
        feed(controller, protocol.PONG, seq=fence["seq"], t1=fence["t1"],
             t2=fence["t1"], t3=fence["t1"])
        joined = [frame for frame in wire if frame["t"] == protocol.JOIN_ROOM]
        assert joined and joined[-1]["code"] == "HJK-MNP", "вход ушёл серверу после выхода"
        after = len(wire)
        feed(
            controller,
            protocol.ROOM,
            code="HJK-MNP",
            host="gleb00000001",
            private=False,
            members=[member("gleb00000001", "Глеб", host=True),
                     member("new000000001", "Боря", awaited=True)],
            source={"kind": protocol.SOURCE_URL, "url": OTHER_URL, "title": "Сериал",
                    "revision": 3},
            playback=playback(0.0, 2, auto_resume=False),
            queue=[],
            queue_revision=0,
        )

        # Сервер принимает доклад, если ревизия совпала с ревизией источника
        # его комнаты (main.py:729-731), — у HJK-MNP это 3.
        told_ready = [
            frame for frame in wire[after:]
            if frame["t"] == protocol.DOWNLOAD_REPORT
            and frame["state"] == protocol.DOWNLOAD_READY
            and frame["revision"] == 3
        ]
        assert not told_ready, (
            f"в комнате HJK-MNP у Бори нет ни байта сериала, а серверу ушло «готов» "
            f"с ревизией {told_ready[0]['revision']} — это готовность фильма прежней "
            "комнаты; сервер её примет и больше не отпустит"
        )
        controller.shutdown()


# --------------------------------------------- хозяин без своей копии ролика


class TestAHostWithoutTheClipCanStillStartTheRoom:
    def test_a_host_whose_copy_failed_can_start_the_room_for_the_others(
        self, monkeypatch, settings
    ):
        """Ключевое требование: комнату, где у всех ролик готов, хозяин может запустить.

        Сценарий: хозяин включил ролик по ссылке. У Бори он скачался, а у
        самого хозяина видеосервис отказал (региональный запрет, нужны
        cookies) — приложение показывает «Не удалось…» и «Попробовать
        снова», а серверу докладывает `failed`: комната хозяина не ждёт.
        Боря готов, ждать некого. Хозяин жмёт «Играть» — ничего: кнопка
        погашена (`playbackReady`, WatchPage.qml:614-616), а сам
        `togglePlayback` отвечает «Сначала дождитесь загрузки видео»
        (watch_controller.py:1505-1507), хотя загружать уже нечего.
        «Начать не дожидаясь» тоже только шлёт «не ждать» и выходит, не
        отправив «играть» (`startAnyway` требует `ready_to_play` своего
        плеера, watch_controller.py:509-512). Позицию для команды
        приложение берёт у своего плеера, а его нет.

        Управлять комнатой может только хозяин (и те, кому он выдал
        право): у остальных кнопка погашена. Комната стоит, пока хозяин не
        скачает ролик сам — а скачать его он как раз не может. То же после
        «Не качать этот ролик» у хозяина.
        """
        controller, wire, _reports = wired_controller(monkeypatch, settings)
        # Новый ролик: барьер открыт без автозапуска (`Room.restart_playback`).
        enter_room(controller, me_host=True, position=0.0, intent=5, auto_resume=False)
        copy = FakeCopy.instances[-1]
        copy.failed.emit("Видеосервис не отдал файл. Попробуйте позже.")
        assert controller.downloadFailed, "исходно у хозяина загрузка не удалась"

        feed(
            controller,
            protocol.PEERS_STATE,
            server_ms=now_ms(),
            peers=[
                {**member(ME, "Я", host=True), "download": protocol.DOWNLOAD_FAILED},
                {**member(BORYA, "Боря"), "download": protocol.DOWNLOAD_READY,
                 "downloadShare": 1.0},
            ],
        )
        assert controller.everyoneReady, "исходно ждать некого: Боря готов"
        after = len(wire)

        controller.togglePlayback()

        started = [
            frame for frame in wire[after:]
            if frame["t"] == protocol.CONTROL and frame["action"] == protocol.PLAY
        ]
        assert started, (
            "у Бори ролик готов, ждать некого, а «Играть» у хозяина не отправило ничего: "
            "комнату не запустить, пока у самого хозяина нет копии"
        )
        controller.shutdown()

    def test_start_anyway_without_the_clip_starts_the_room(self, monkeypatch, settings):
        """Продолжение без своей копии запрашивает один атомарный старт."""
        controller, wire, _reports = wired_controller(monkeypatch, settings)
        enter_room(controller, me_host=True, position=0.0, intent=5, auto_resume=False)
        FakeCopy.instances[-1].failed.emit("Видеосервис не отдал файл. Попробуйте позже.")
        after = len(wire)

        controller.startAnyway()

        sent = [frame["t"] if frame["t"] != protocol.CONTROL else frame["action"]
                for frame in wire[after:]]
        assert sent == [protocol.BUFFER_OVERRIDE], sent
        assert wire[after:][0]["start"] is True
        controller.shutdown()

    def test_the_button_follows_the_room_without_the_clip(self, monkeypatch, settings):
        """Без своего плеера кнопка говорит, что делает комната: идёт — «Пауза»."""
        controller, _wire, _reports = wired_controller(monkeypatch, settings)
        enter_room(controller, me_host=True, position=0.0, intent=5, auto_resume=False)
        FakeCopy.instances[-1].failed.emit("Видеосервис не отдал файл. Попробуйте позже.")
        assert controller.controlWithoutClip
        assert not controller.roomRunning

        feed(controller, protocol.PLAYBACK, action=protocol.PLAY, by="",
             **playback(0.0, 5, pending=False, paused=False, auto_resume=False))

        assert controller.roomRunning, "комната идёт, а кнопка без своего плеера зовёт «Играть»"
        controller.shutdown()


# ------------------------------------------- неудача не превращается обратно в «качает»


class TestAFailedDownloadStaysFailed:
    def test_the_idle_player_does_not_turn_a_failed_download_back_into_running(
        self, tmp_path, monkeypatch, settings
    ):
        """Ключевое требование: «не смог скачать» остаётся «не смог», пока человек не повторил.

        Сценарий: комната включила личный ролик Глеба с сервера. У Бори
        загрузка фрагментами дошла до трети и сорвалась насовсем — сервер
        ответил на фрагмент «файла нет» (или на диске кончилось место, или
        двадцать попыток подряд без связи). Приложение показывает «Не
        удалось…» с кнопкой «Попробовать снова» и докладывает комнате
        `failed`: Борю не ждут, остальные смотрят.

        Через две секунды процесс проигрывателя присылает очередной доклад
        о себе (`IDLE_STATE_INTERVAL_MS`, player_host.py:44-60 — доклады идут
        и без файла). `WatchController._on_state_changed`
        (watch_controller.py:1971-1978) на каждый такой доклад пересчитывает
        состояние копии и докладывает его комнате. Сорвавшаяся копия карту
        фрагментов не забывает (`LocalCopy._on_failed`, local_copy.py:1119-1132,
        `_map` не сбрасывается), `download_map.total > 0` — и уходит `running`:
        смена слова проходит мимо ограничения частоты. Сервер снова ждёт Борю
        («Ждём Боря · скачано 30 %»), у остальных в списке «скачивает · 30 %»
        вместо «не смог скачать», и комната стоит на каждой паузе и перемотке,
        пока хозяин через полторы минуты не отпустит «вставшего».
        """
        QCoreApplication.instance() or QCoreApplication([])
        size = 12 * FRAGMENT
        monkeypatch.setattr(local_copy, "partials_root", lambda: tmp_path / "partials")
        monkeypatch.setattr(local_copy, "copies_root", lambda: tmp_path / "copies")
        monkeypatch.setattr(pinned_http, "probe_file", lambda _url, _pin, **_kwargs: remote(size))

        def first_fragments_then_gone(_url, _pin, start, end, **_kwargs):
            # Начало и хвост успели, дальше сервер отвечает: файла больше нет.
            if start // FRAGMENT in {0, 1, 2, 11}:
                return b"\x00" * (end - start + 1)
            raise DownloadError(ErrorCode.ROOM_CLIP_GONE, "сервер ответил 404 на ролик комнаты")

        monkeypatch.setattr(pinned_http, "read_range", first_fragments_then_gone)
        monkeypatch.setattr(barrier_module, "FaithfulCopy", local_copy.LocalCopy)
        controller, _wire, reports = wired_controller(monkeypatch, settings)
        # Ролик лежит на сервере комнаты: его берут фрагментами, а не yt-dlp.
        controller._room._server_url = "wss://example.com/watch/ws"
        copy = controller._copy
        try:
            enter_room(controller, me_host=False, position=0.0, intent=5)
            assert pump_until(lambda: controller.downloadFailed, 10.0), "загрузка не сдалась"
            assert reports[-1][0] == protocol.DOWNLOAD_FAILED, (
                "исходно комнате сказано «не смог»"
            )
            told = len(reports)

            # Процесс проигрывателя докладывает о себе, как раз в две секунды.
            FakeProcess.instances[-1].stateChanged.emit()

            after = [state for state, _details in reports[told:]]
            assert protocol.DOWNLOAD_RUNNING not in after, (
                f"загрузка у Бори сорвалась, а через две секунды комнате ушло {after}: "
                "сервер снова ждёт человека, у которого ничего не качается"
            )
        finally:
            controller.shutdown()
            copy._pool.waitForDone(5000)


# ------------------------------------------------ «Скачанное сохранено» без байта


class TestNothingSavedIsNotCalledSavedWhenTheDiskIsFull:
    def test_no_room_on_the_disk_before_the_first_fragment_does_not_promise_a_resume(
        self, tmp_path, monkeypatch, settings
    ):
        """Ключевое требование: «Скачанное сохранено» говорится, только когда сохранено хоть что-то.

        Сценарий: комната включила фильм с сервера на 4 ГБ, а у Бори на
        диске свободно 1 ГБ. Загрузка сразу отказывает «не хватает места»
        — и дописывает: «Скачанное сохранено — повтор продолжит с того же
        места». Не скачано ни байта.

        Четвёртый взлом научил `_take_from_room` спрашивать
        `saved_bytes` (local_copy.py:611-614), но только когда
        `FragmentedMedia` уже создан. Место проверяет сам конструктор
        (fragmented.py:786-795) — после того, как `ChunkStore` завёл
        каталог докачки с пустой картой (fragmented.py:119). Конструктор
        бросает отказ, `self._fragmented` остаётся `None`, и тогда
        `saved = True` по умолчанию, а каталог на месте: человек
        освобождает место и жмёт «Попробовать снова», ожидая продолжения,
        а загрузка идёт с нуля.
        """
        QCoreApplication.instance() or QCoreApplication([])
        size = 1000 * FRAGMENT
        monkeypatch.setattr(local_copy, "partials_root", lambda: tmp_path / "partials")
        monkeypatch.setattr(local_copy, "copies_root", lambda: tmp_path / "copies")
        monkeypatch.setattr(pinned_http, "probe_file", lambda _url, _pin, **_kwargs: remote(size))

        from mediadl.watch import fragmented

        real_usage = fragmented.shutil.disk_usage

        def little_room(path):
            usage = real_usage(path)
            return type(usage)(usage.total, usage.total - 1024**3, 1024**3)

        monkeypatch.setattr(fragmented.shutil, "disk_usage", little_room)
        copy = local_copy.LocalCopy(settings)
        told: list[str] = []
        copy.failed.connect(told.append)
        try:
            copy.fetch(URL, "")
            assert pump_until(lambda: bool(told), 10.0), "загрузка не сдалась"
        finally:
            copy.cancel()
            copy.release()
            copy._pool.waitForDone(5000)

        saved = sum(
            item.stat().st_size for item in (tmp_path / "partials").rglob("*.части")
        ) if (tmp_path / "partials").exists() else 0
        assert saved == 0, "исходно ни один фрагмент не записан"
        assert local_copy.KEPT_PARTIAL not in told[-1], (
            f"на диске ни байта ролика, а человеку сказано: «{told[-1]}»"
        )


def test_saved_fragments_are_read_from_the_map_of_the_partial(tmp_path):
    """Сохранённое без копии узнаётся по карте каталога: пустая — ничего, фрагмент — есть."""
    from mediadl.watch import fragmented

    folder = tmp_path / "part"
    store = fragmented.ChunkStore(folder, URL, remote(4 * FRAGMENT))
    assert not fragmented.saved_fragments(folder), "пустая карта — ничего не сохранено"

    store.write(0, b"\x01" * FRAGMENT)

    assert fragmented.saved_fragments(folder)
    assert not fragmented.saved_fragments(tmp_path / "нет")


# --------------------------------- ролик, принятый сервером после «не подтвердил»


class LostAckRoom(FakeRoom):
    """Сервер принял ролик, но ответ до владельца не дошёл: связь пропала.

    Как у настоящего сервера (`Room.add_item`): элемент заведён и помнит
    номер запроса, а владельцу он виден в снимке ROOM после возврата —
    с ``requestId``, потому что снимок собирается для него
    (`QueueItem.payload(for_peer=...)`).
    """

    def queue_add_personal(self, title: str, request_id: str = "") -> None:
        self.added.append(title)
        self._counter += 1
        self.queue.append({
            "id": f"{self._counter:012x}",
            "kind": protocol.ITEM_PERSONAL,
            "owner": "me",
            "ownerName": "Аня",
            "title": title,
            "state": protocol.ITEM_WAITING,
            "progress": -1.0,
            "size": 0,
            "mine": True,
            "requestId": request_id,
        })


class TestAClipAcceptedAfterTheWatchdogIsNotOrphaned:
    def test_a_clip_the_server_kept_is_prepared_or_withdrawn_after_a_long_outage(
        self, tmp_path
    ):
        """Ключевое требование: ролик, который сервер принял, не остаётся в очереди ничьим.

        Сценарий: Аня кладёт в очередь свою серию. Ноутбук в ту же секунду
        перескакивает на другую точку Wi-Fi: QUEUE_ADD до сервера дошёл,
        ответ с номером — нет. Переподключение с отсрочками занимает полминуты;
        сервер обрыва ещё не заметил (тишину он ловит сердцебиением раз в 30 с)
        и восстанавливает участника по пропуску вместе с его очередью.

        Сторож подтверждения срабатывает через 20 с (`ADD_CONFIRM_TIMEOUT_MS`)
        и забывает файл вместе с номером запроса (`_on_add_unconfirmed`,
        upload_queue.py:319-338): «Сервер комнат не подтвердил… Попробуйте
        ещё раз». Вернувшаяся связь приносит снимок, где ролик стоит — с тем
        же номером запроса, — но узнавать его уже не по чему
        (`_adopt_awaiting_item` ищет только `_awaiting_request`), а готовить
        планировщик берёт лишь известные ему файлы (`_claim`, `self._files`).

        Строка «вы · ждёт очереди» висит весь вечер. Хуже того: личный ролик
        без файла впереди держит всех, кто стоит за ним (`Room.waits_its_turn`,
        rooms.py:541-568), — и повтор Ани, и чужие серии получают «загрузится
        после ролика впереди» и не уезжают никогда, пока кто-то не удалит
        пустую строку руками.
        """
        QCoreApplication.instance() or QCoreApplication([])
        video = tmp_path / "Серия 01.mkv"
        video.write_bytes(b"video")
        room = LostAckRoom()
        queue = Queue(room)
        queue.add_file(str(video))
        assert room.added == ["Серия 01"], "исходно запрос ушёл серверу"
        item_id = room.queue[0]["id"]

        # Связь пропала; через 20 с сторож сдаётся.
        room.connected = False
        room.connectionChanged.emit()
        queue._on_add_unconfirmed()

        # Связь вернулась: снимок комнаты с принятым роликом, новый пропуск.
        room.connected = True
        room.connectionChanged.emit()
        room.queueChanged.emit(list(room.queue))
        room.credentialsChanged.emit()

        still_in_room = any(item["id"] == item_id for item in room.queue)
        assert queue.active_id == item_id or not still_in_room, (
            "сервер держит ролик Ани в очереди, а приложение его забыло: никто не "
            "готовит его и не убирает, и все личные ролики за ним ждут вечно"
        )
