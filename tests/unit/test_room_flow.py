"""Что происходит само, а что — только по нажатию.

Первый готовый ролик сервер сам объявляет источником, чтобы участники сразу
начали забирать локальные копии. Сам просмотр при этом не стартует: это
по-прежнему отдельная кнопка «Играть». Клиент не должен дублировать серверное
решение командой NEXT — иначе два одновременных решения перескочат ролик.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from mediadl.watch import protocol

from .test_watch_controller_lifecycle import FakeCopy, make_controller


@pytest.fixture
def room(monkeypatch, settings):
    """Комната, где мы хозяин и на связи."""
    controller = make_controller(monkeypatch, settings)
    kind = type(controller._room)
    monkeypatch.setattr(kind, "connected", property(lambda _self: True))
    monkeypatch.setattr(kind, "in_room", property(lambda _self: True))
    monkeypatch.setattr(kind, "is_host", property(lambda _self: True))
    assert controller._ensure_ready()
    yield controller
    controller.shutdown()


def ready_item() -> dict:
    return {"id": "aa11", "kind": protocol.ITEM_PERSONAL, "state": protocol.ITEM_READY}


class TestTheServerChoosesTheFirstSource:
    """Клиент ждёт SOURCE и не соревнуется с сервером командой NEXT."""

    def test_a_ready_queue_frame_does_not_send_a_second_start(self, room, monkeypatch):
        """QUEUE может прийти рядом с SOURCE; сам клиент NEXT не шлёт."""
        started: list[int] = []
        monkeypatch.setattr(room._room, "play_next", lambda: started.append(1))

        room._on_queue([ready_item()])

        assert started == []

    def test_the_source_frame_makes_the_clip_current(self, room):
        room._on_queue([ready_item()])
        assert room.nowPlaying is False

        room._session.source_url = "https://example.com/первый"
        room._on_session_source("https://example.com/первый", "Ролик")

        assert room.nowPlaying is True

    def test_the_button_is_dead_while_nothing_is_ready(self, room):
        """Нажимать нечего — кнопка не нажимается, а не отвечает отказом."""
        room._on_queue([{"id": "aa11", "kind": protocol.ITEM_PERSONAL,
                         "state": protocol.ITEM_PREPARING}])

        assert room.hasNext is False

        room._on_queue([ready_item()])

        assert room.hasNext is True

    def test_a_guest_is_not_offered_the_button(self, room, monkeypatch):
        """Переключает ролики хозяин: очередь общая, порядок один на всех."""
        started: list[int] = []
        monkeypatch.setattr(room._room, "play_next", lambda: started.append(1))
        monkeypatch.setattr(
            type(room._room), "is_host", property(lambda _self: False)
        )
        room._on_queue([ready_item()])

        room.playNext()

        assert started == []


class TestWaitingOnlyMakesSenseWithAClip:
    """Ждать можно только тех, кто качает нынешний ролик.

    Пока в комнате пусто, «Ждём Диму» и «Начать не дожидаясь» появлялись
    уже во время пережатия видео — начинать было нечего, и кнопка не
    делала ничего.
    """

    def waiting_member(self) -> dict:
        return {"id": "bb22", "name": "Боря",
                "download": protocol.DOWNLOAD_RUNNING, "downloadShare": 0.3,
                "awaited": True}

    def test_nobody_is_awaited_while_nothing_plays(self, room):
        """Ключевое требование: на пустом экране никого не ждут."""
        room._members = [self.waiting_member()]
        room._refresh_waiting()

        assert room.waitText == ""
        assert room.everyoneReady is True

    def test_the_same_person_is_awaited_once_a_clip_is_on(self, room):
        room._members = [self.waiting_member()]
        room._session.source_url = "https://example.com/идёт"
        room._on_session_source("https://example.com/идёт", "Ролик")
        room._refresh_waiting()

        assert "Боря" in room.waitText
        assert room.everyoneReady is False


class TestTheWindowAppearsItself:
    def test_playing_shows_the_window(self, room):
        """Ключевое требование: нажал «Играть» — увидел картинку.

        Окно висит поверх остальных и живёт отдельным процессом, поэтому
        раньше его показывали отдельной кнопкой. Человек этого не знал и
        решал, что комната зависла.
        """
        room._play_local("C:/temp/Ролик.mp4")

        assert room.overlayVisible is True


class TestOwnFileIsNotDownloadedBack:
    def test_the_uploaded_file_becomes_the_local_copy(
        self, room, monkeypatch, tmp_path
    ):
        """Ключевое требование: свой ролик не качается с сервера обратно.

        Владелец уже пережал его и отдал серверу. Скачивать оттуда то же
        самое — это минуты ожидания и трафик в обе стороны, причём ровно у
        того, кто и так дольше всех ждал.
        """
        from mediadl.watch import local_copy
        from tests.unit.test_personal_publication_ownership import publish_prepared

        monkeypatch.setattr(local_copy, "copies_root", lambda: tmp_path / "copies")
        source = tmp_path / "prepared" / "готовое.mp4"
        source.parent.mkdir()
        source.write_bytes(b"accepted original prepared video")
        url = "https://сервер/media/комната/файл.mp4"
        publish_prepared(room, source, url, "Фильм", ours=True)

        kept = local_copy.find_copy(url)
        assert kept is not None, "готовый файл не оставили копией"
        assert kept.url == url
        assert kept.title == "Фильм"
        assert kept.file.read_bytes() == b"accepted original prepared video"

    def test_then_the_room_takes_it_from_disk(self, room, monkeypatch, tmp_path):
        """Копия найдена — загрузка не начинается вовсе."""
        from mediadl.watch import local_copy

        monkeypatch.setattr(local_copy, "copies_root", lambda: tmp_path)
        local_copy._IN_USE.clear()
        folder = local_copy.new_copy_dir()
        folder.mkdir(parents=True)
        file = folder / "готовое.mp4"
        file.write_bytes(b"video")
        local_copy.remember_copy(
            folder, file, "https://сервер/media/комната/файл.mp4", "Фильм",
        )

        assert local_copy.find_copy(
            "https://сервер/media/комната/файл.mp4"
        ) is not None
        assert FakeCopy.instances, "подменённая загрузка не создавалась"
        local_copy._IN_USE.clear()


class TestTheDownloadKnowsWhoToTrust:
    """Отпечаток уходит в загрузку ровно тогда, когда ролик лежит на сервере.

    Личное видео участника забирается с того же сервера, к которому
    приложение подключено, — ему верим по отпечатку. Обычная ссылка с
    видеохостинга идёт своим путём, и отпечаток там ни при чём: подсунуть
    его чужому сайту значило бы доверять чужому сертификату нашего
    сервера.
    """

    def test_a_clip_on_our_server_is_taken_with_the_fingerprint(self, room):
        room._room._fingerprint = "sha256:" + "ab" * 32
        room._room._server_url = "wss://сервер.example:8443/ws"

        pin = room._pinned_server("https://сервер.example:8443/media/комната/1.mp4")

        assert pin == "sha256:" + "ab" * 32

    def test_a_clip_from_elsewhere_gets_nothing(self, room):
        room._room._fingerprint = "sha256:" + "ab" * 32
        room._room._server_url = "wss://сервер.example:8443/ws"

        assert room._pinned_server("https://youtube.com/watch?v=1") is None

    def test_a_server_with_a_usual_certificate_needs_no_fingerprint(self, room):
        """У сервера за nginx отпечатка нет — доверие решает система.

        Но ролик всё равно берётся напрямую, а не через yt-dlp: только так
        его можно докачать после обрыва.
        """
        room._room._fingerprint = ""
        room._room._server_url = "wss://сервер.example/watch/ws"

        assert room._pinned_server("https://сервер.example/watch/media/1.mp4") == ""


class TestLeavingBeforeTakingTheServerDown:
    """Сервер снимают, отойдя от него, а не из-под живого соединения.

    Служба умирает в ту же секунду, и приложение честно сообщает «нет
    связи с сервером комнат» — ровно тогда, когда человек сам это и
    затеял. Ошибка настоящая, но пугает зря.
    """

    def test_the_current_server_is_left_first(self, room, monkeypatch):
        closed: list[int] = []
        monkeypatch.setattr(room._room, "close", lambda: closed.append(1))
        room.remember_server("wss://203.0.113.10:8444/ws", "sha256:" + "ab" * 32, "мой")
        server_id = room.servers[0]["id"]

        room.disconnectFrom(server_id)

        assert closed == [1]

    def test_someone_elses_server_is_not_touched(self, room, monkeypatch):
        closed: list[int] = []
        monkeypatch.setattr(room._room, "close", lambda: closed.append(1))
        room.remember_server("wss://203.0.113.10:8444/ws", "sha256:" + "ab" * 32, "мой")

        room.disconnectFrom("чей-то-чужой")

        assert closed == [], "закрыли комнату на чужом сервере"


class TestTakingTheClipAway:
    """Хозяин убирает то, что смотрят, — и у всех пустеет экран.

    Ролик по ссылке в очереди не лежит: «Следующий» на пустой очереди
    ничего не делает, и убрать включённое было нечем.
    """

    def test_the_host_can_clear_it(self, room, monkeypatch):
        cleared: list[int] = []
        monkeypatch.setattr(room._room, "clear_source", lambda: cleared.append(1))
        room._session.source_url = "https://example.com/ролик"
        room._on_session_source("https://example.com/ролик", "Ролик")

        room.clearSource()

        assert cleared == [1]

    def test_a_guest_is_refused(self, room, monkeypatch):
        cleared: list[int] = []
        monkeypatch.setattr(room._room, "clear_source", lambda: cleared.append(1))
        monkeypatch.setattr(type(room._room), "is_host", property(lambda _self: False))

        room.clearSource()

        assert cleared == []

    def test_the_room_tells_everyone_it_is_gone(self, room):
        """Ключевое требование: убрали у хозяина — погасло у всех.

        Пустой источник — не мусор, а команда: экран пустеет, и прежний
        файл прекращает играть. Разбирает её сам сеанс, поэтому проверка
        живёт рядом с ним (`test_watch_session.py`).
        """
        assert hasattr(room._room, "clear_source")


class TestTheWindowLeavesWithTheClip:
    """Комната убрала ролик — окно ушло вместе с ним.

    Так это и выглядело у людей: хозяин убирает ролик, начинает готовить
    следующий, а поверх игры у всех висит пустое окно. Спрятать его
    кнопкой было нельзя — она отвечала «окно появится после загрузки
    видео», пока человек смотрел прямо на это окно.
    """

    def test_an_empty_source_takes_the_window_away(self, room):
        """Ключевое требование: показывать нечего — окна нет."""
        from .test_watch_controller_lifecycle import FakeProcess

        room._play_local("C:/temp/Ролик.mp4")
        process = FakeProcess.instances[-1]
        process.ready_to_play = True
        assert room.overlayVisible is True

        # Хозяин убрал ролик: сеанс закрывает источник, проигрыватель
        # докладывает, что открывать больше нечего.
        process.unload()
        process.stateChanged.emit()

        assert room.overlayVisible is False
        assert process.visible is False

    def test_the_button_hides_it_even_without_a_clip(self, room):
        from .test_watch_controller_lifecycle import FakeProcess

        room._play_local("C:/temp/Ролик.mp4")
        process = FakeProcess.instances[-1]
        process.ready_to_play = False
        room._downloading = True      # готовится следующий — окно осталось

        room.toggleOverlay()

        assert room.overlayVisible is False
        assert process.visible is False


class TestWhatEachPersonIsDoing:
    """Подпись у участника говорит правду о том, чем он занят.

    Слова собирала разметка по одному полю — состоянию загрузки, — и
    «скачивает» доставалось каждому, кто ещё не начал. А не начать можно
    по единственной причине: качать нечего, файла на сервере ещё нет.
    Человек читал «скачивает» про себя и про соседа, глядя при этом на
    полосу «Подготовка видео на этом компьютере · 40 %».
    """

    def member(self, **fields) -> dict:
        base = {"id": "bb22", "name": "Боря", "host": False,
                "download": protocol.DOWNLOAD_IDLE, "downloadShare": -1.0,
                "canControl": False}
        base.update(fields)
        return base

    def status(self, room, member: dict) -> str:
        room._members = [member]
        return room.members[0]["statusText"]

    def test_making_a_file_is_not_downloading(self, room):
        """Ключевое требование: пережимаю у себя — значит, не качаю."""
        room._queue = [{"id": "aa11", "owner": "bb22",
                        "state": protocol.ITEM_PREPARING, "progress": 0.4}]

        assert self.status(room, self.member()) == "готовит файл · 40 %"

    def test_uploading_is_named_by_its_own_name(self, room):
        room._queue = [{"id": "aa11", "owner": "bb22",
                        "state": protocol.ITEM_UPLOADING, "progress": 0.8}]

        assert self.status(room, self.member()) == "отправляет файл · 80 %"

    def test_waiting_for_room_space_is_said_plainly(self, room):
        room._queue = [{"id": "aa11", "owner": "bb22",
                        "state": protocol.ITEM_NO_SPACE, "progress": -1.0}]

        assert self.status(room, self.member()) == "ждёт места на сервере"

    def test_two_clips_in_the_room_are_not_called_a_lack_of_space(self, room):
        """Ключевое требование: ждать двух роликов — не то же, что ждать места.

        Строка очереди говорила «ждёт места на сервере» рядом с десятью
        свободными гигабайтами на полосе комнаты: там лежали текущий и
        следующий, и третий ждал конца текущего.
        """
        room._queue = [{"id": "aa11", "owner": "bb22", "ownerName": "Боря",
                        "state": protocol.ITEM_NO_SLOT, "progress": -1.0}]

        assert self.status(room, self.member()) == "ждёт, пока досмотрят текущий"
        assert room.queue[0]["detailText"] == "Боря · загрузится, когда досмотрят текущий"

    def test_a_clip_behind_another_waits_for_its_turn(self, room):
        """Место занимает ближний к показу — дальний ждёт черёда, а не места."""
        room._queue = [{"id": "aa11", "owner": "bb22", "ownerName": "Боря",
                        "state": protocol.ITEM_WAITS_TURN, "progress": -1.0}]

        assert self.status(room, self.member()) == "ждёт, пока загрузится ролик впереди"
        assert room.queue[0]["detailText"] == "Боря · загрузится после ролика впереди"

    def test_nobody_downloads_while_there_is_nothing_to_download(self, room):
        """Ролика в комнате нет — качать нечего никому."""
        room._queue = []

        assert self.status(room, self.member()) == "ждёт ролик"

    def test_a_real_download_is_still_called_a_download(self, room):
        room._session.source_url = "https://example.com/идёт"
        member = self.member(download=protocol.DOWNLOAD_RUNNING, downloadShare=0.37)

        assert self.status(room, member) == "скачивает · 37 %"

    def test_ready_and_failed_keep_their_words(self, room):
        room._session.source_url = "https://example.com/идёт"

        assert self.status(
            room, self.member(download=protocol.DOWNLOAD_READY, downloadShare=1.0)
        ) == "готов смотреть"
        assert "не ждём" in self.status(
            room, self.member(download=protocol.DOWNLOAD_FAILED)
        )

    def test_the_words_move_with_the_progress(self, room):
        """Иначе строка замерла бы на сорока процентах до конца вечера.

        Подпись читает очередь, а меняется очередь своим сигналом. Без
        второго сигнала привязка QML о новых процентах не узнаёт.
        """
        room._members = [self.member()]
        changes: list[int] = []
        room.membersChanged.connect(lambda: changes.append(1))

        room._on_queue([{"id": "aa11", "owner": "bb22",
                         "state": protocol.ITEM_PREPARING, "progress": 0.7}])

        assert changes, "смена очереди не обновила подписи участников"
        assert room.members[0]["statusText"] == "готовит файл · 70 %"

    def test_the_markup_does_not_choose_the_words_any_more(self):
        """Иначе подписи снова разойдутся с тем, что знает комната."""
        page = (
            Path(__file__).resolve().parents[2]
            / "src/mediadl/ui/qml/pages/WatchPage.qml"
        ).read_text(encoding="utf-8")
        block = page[page.index("model: watchController.members"):][:2000]

        assert "modelData.statusText" in block
        assert '"скачивает' not in block, "разметка снова решает за контроллер"


class TestControlIsOneRightForEverything:
    """Галочка «управление» даёт и старт, и стоп, и перемотку.

    Право было только на перемотку, а называлось управлением: хозяин
    ставил галочку, участник жал пробел и получал «управлять просмотром
    может только хозяин». Обещание на экране и правило в коде разошлись.
    """

    def guest(self, room, monkeypatch, *, allowed: bool):
        """Мы не хозяин, и право нам либо выдано, либо нет."""
        monkeypatch.setattr(
            type(room._room), "is_host", property(lambda _self: False)
        )
        monkeypatch.setattr(
            type(room._room), "peer_id", property(lambda _self: "мы")
        )
        room._members = [{"id": "мы", "name": "Боря", "host": False,
                          "download": protocol.DOWNLOAD_READY,
                          "downloadShare": 1.0, "canControl": allowed}]
        room._play_local("C:/temp/Ролик.mp4")
        from .test_watch_controller_lifecycle import FakeProcess

        FakeProcess.instances[-1].ready_to_play = True
        toggles: list[int] = []
        monkeypatch.setattr(room._session, "host_toggle", lambda: toggles.append(1))
        return toggles

    def test_a_guest_with_the_right_can_pause(self, room, monkeypatch):
        """Ключевое требование: галочка стоит — пробел работает."""
        toggles = self.guest(room, monkeypatch, allowed=True)

        room.togglePlayback()

        assert toggles == [1]

    def test_a_guest_without_the_right_is_refused(self, room, monkeypatch):
        toggles = self.guest(room, monkeypatch, allowed=False)
        said: list[str] = []
        room.notice.connect(lambda text, _kind: said.append(text))

        room.togglePlayback()

        assert toggles == []
        assert any("разрешил" in text for text in said), said

    def test_the_button_follows_the_same_right(self):
        """Кнопка «Играть» и правило в коде читают одно и то же."""
        page = (
            Path(__file__).resolve().parents[2]
            / "src/mediadl/ui/qml/pages/WatchPage.qml"
        ).read_text(encoding="utf-8")
        block = page[page.index('text: watchController.roomRunning ? "Пауза"'):][:700]

        assert "watchController.canControl" in block
        assert "watchController.isHost &&" not in block
