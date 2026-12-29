"""Главы ролика — от mpv до ленты перемотки.

Главы берутся из самого файла: mpv их разбирает, процесс проигрывателя
пересылает приложению, контроллер отдаёт ленте засечки и подпись точки.
Своих закладок приложение не заводит.

Проверки идут по всей цепочке настоящими частями: обёртка mpv — с
заглушкой libmpv, процесс — своим же кодом сборки сообщения, прокси —
разбором того самого сообщения, контроллер — с заглушкой процесса.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from PySide6.QtCore import QCoreApplication
from PySide6.QtNetwork import QLocalSocket

from mediadl.services.cookies import CookieService
from mediadl.ui.controllers import playback_controller as playback_module
from mediadl.ui.controllers.player_controller import PlayerController
from mediadl.watch import chapters
from mediadl.watch import player as player_module
from mediadl.watch import player_ipc as ipc
from mediadl.watch.chapters import Chapter
from mediadl.watch.player_proxy import PlayerProcess
from tests.unit.player_fakes import detached_host, equip_media, wait_for_media_load
from tests.unit.test_player_runtime import FakeMpvHandle
from tests.unit.test_watch_controller_lifecycle import FakeCopy, FakeProcess, InstantLooker

FILM = [Chapter(0.0, "Вступление"), Chapter(150.0, "Погоня"), Chapter(450.0, "")]


# ------------------------------------------------------------ чистый модуль


class TestCleaningWhatCameFromOutside:
    """Главы из mpv и из сокета проходят одну чистку."""

    def test_order_and_duplicates(self):
        """Ключевое требование: засечки идут по времени, одно место — одна засечка."""
        raw = [
            {"start": 450, "title": "Финал"},
            {"start": 0, "title": "Вступление"},
            {"start": 150.0, "title": "Погоня"},
            {"start": 150.0004, "title": "Дубль"},
        ]

        assert chapters.clean_chapters(raw) == [
            Chapter(0.0, "Вступление"), Chapter(150.0, "Погоня"), Chapter(450.0, "Финал"),
        ]

    @pytest.mark.parametrize("start", [-1, "бум", None, float("nan"), float("inf"), "1e400"])
    def test_a_chapter_without_a_real_start_is_dropped(self, start):
        assert chapters.clean_chapters([{"start": start, "title": "Глава"}]) == []

    @pytest.mark.parametrize("raw", [None, "главы", {"start": 1}, [1, "два", None]])
    def test_junk_is_not_a_list_of_chapters(self, raw):
        assert chapters.clean_chapters(raw) == []

    def test_a_title_loses_line_breaks_and_length(self):
        """Имя главы попадает в подсказку: переводов строк и простыни в нём нет."""
        found = chapters.clean_chapters([{"start": 1, "title": " Вступ\nление " + "я" * 200}])

        assert "\n" not in found[0].title
        assert found[0].title.startswith("Вступление")
        assert len(found[0].title) == chapters.MAX_TITLE

    def test_there_are_no_more_chapters_than_the_limit(self):
        raw = [{"start": second, "title": ""} for second in range(chapters.MAX_CHAPTERS + 50)]

        found = chapters.clean_chapters(raw)

        assert len(found) == chapters.MAX_CHAPTERS
        assert found[-1].start == chapters.MAX_CHAPTERS - 1

    def test_the_largest_message_still_fits_the_line(self):
        """Ключевое требование: главы доезжают одной строкой процесса.

        Строка длиннее предела рвёт соединение с проигрывателем. Пределы
        глав подобраны под него; подняв их, легко перешагнуть.
        """
        worst = [
            Chapter(99999.999 + index, "😀" * chapters.MAX_TITLE).fields()
            for index in range(chapters.MAX_CHAPTERS)
        ]

        line = ipc.encode_line(ipc.CHAPTERS, chapters=worst, **{ipc.APPLIED_NUMBER: 10**9})

        assert len(line) < ipc.MAX_LINE_BYTES


class TestNamesOnScreen:
    def test_a_real_title_is_kept(self):
        assert chapters.chapter_name(FILM, 1) == "Погоня"

    @pytest.mark.parametrize("title", ["", "Chapter 01", "chapter 3", "Глава 07", "Chapter",
                                       "00:12:30.000", "12:30", "1:02:05,5", "(unnamed)"])
    def test_a_name_the_muxer_made_up_becomes_a_number(self, title):
        """Ключевое требование: «Chapter 01» и время начала — это «Глава N» по порядку.

        «(unnamed)» — так настоящий mpv называет безымянную главу MKV.
        Заглушка об этом не знала, и нашёл это живой стенд `checks.tracks`:
        засечка подписывалась бы «(unnamed)».
        """
        film = [Chapter(0.0, "Вступление"), Chapter(60.0, title)]

        assert chapters.chapter_name(film, 1) == "Глава 2"

    def test_a_title_with_a_number_inside_is_not_made_up(self):
        film = [Chapter(0.0, "Глава 1: Начало"), Chapter(60.0, "Chapter 2 — The Chase")]

        assert chapters.chapter_name(film, 0) == "Глава 1: Начало"
        assert chapters.chapter_name(film, 1) == "Chapter 2 — The Chase"

    def test_marks_carry_the_screen_name(self):
        assert chapters.chapter_marks(FILM) == [
            {"start": 0.0, "name": "Вступление"},
            {"start": 150.0, "name": "Погоня"},
            {"start": 450.0, "name": "Глава 3"},
        ]


class TestWhichChapterIsUnderAPoint:
    MARKS = chapters.chapter_marks([Chapter(10.0, "Вступление"), Chapter(150.0, "Погоня")])

    @pytest.mark.parametrize(("seconds", "name"), [
        (0.0, ""), (9.99, ""), (10.0, "Вступление"), (149.9, "Вступление"),
        (150.0, "Погоня"), (99999.0, "Погоня"),
    ])
    def test_the_chapter_that_began_last(self, seconds, name):
        assert chapters.name_at(self.MARKS, seconds) == name

    def test_no_marks_no_name(self):
        assert chapters.name_at([], 42.0) == ""

    def test_junk_from_the_markup_is_skipped(self):
        """Засечки возвращаются из разметки — чужое не роняет подпись."""
        marks = [None, "засечка", {"start": "бум", "name": "Сломанная"}, *self.MARKS]

        assert chapters.name_at(marks, 160.0) == "Погоня"


# ------------------------------------------------------------ mpv и процесс


def make_mpv_player(monkeypatch) -> player_module.MpvPlayer:
    QCoreApplication.instance() or QCoreApplication([])
    monkeypatch.setattr(player_module, "MpvHandle", FakeMpvHandle)
    instance = player_module.MpvPlayer()
    instance._poll.stop()
    return instance


# Как настоящий mpv называет безымянную главу MKV (у MP4 — пустым именем).
UNNAMED_IN_MKV = "(unnamed)"


def open_file_with_chapters(player: player_module.MpvPlayer, found: list[Chapter]) -> None:
    """MKV открылся: mpv называет главы так, как назвал бы настоящий."""
    mpv = player._mpv
    mpv.flags["idle-active"] = False
    mpv.numbers["chapter-list/count"] = float(len(found))
    for index, chapter in enumerate(found):
        mpv.numbers[f"chapter-list/{index}/time"] = chapter.start
        mpv.texts[f"chapter-list/{index}/title"] = chapter.title or UNNAMED_IN_MKV
    mpv.pending_events.append(player_module.MPV_EVENT_FILE_LOADED)
    player._refresh()


class TestTheWrapperAsksMpv:
    def test_chapters_are_read_when_the_file_opens(self, monkeypatch):
        """Ключевое требование: главы — у самого mpv, по одной, при открытии."""
        player = make_mpv_player(monkeypatch)
        told = []
        player.chaptersChanged.connect(lambda: told.append(player.chapters))

        open_file_with_chapters(player, FILM)

        as_mpv_said = [*FILM[:2], Chapter(450.0, UNNAMED_IN_MKV)]
        assert player.chapters == as_mpv_said
        assert told == [as_mpv_said]
        assert chapters.chapter_name(player.chapters, 2) == "Глава 3"

    def test_a_new_file_starts_without_the_old_chapters(self, monkeypatch):
        player = make_mpv_player(monkeypatch)
        open_file_with_chapters(player, FILM)

        player.load("C:/Сезон/Серия 2.mkv")

        assert player.chapters == []

    def test_unload_forgets_them(self, monkeypatch):
        player = make_mpv_player(monkeypatch)
        open_file_with_chapters(player, FILM)

        player.unload()

        assert player.chapters == []

    def test_mpv_is_not_asked_for_more_than_the_limit(self, monkeypatch):
        player = make_mpv_player(monkeypatch)
        asked: list[str] = []
        original = player._mpv.number

        def number(name, default=0.0):
            asked.append(name)
            return original(name, default)

        player._mpv.number = number
        player._mpv.numbers["chapter-list/count"] = 10_000.0

        player._read_chapters()

        times = [name for name in asked if name.endswith("/time")]
        assert len(times) == chapters.MAX_CHAPTERS


def make_host():
    from mediadl.watch.player_host import PlayerHost

    QCoreApplication.instance() or QCoreApplication([])
    # Приложение на другом конце канала молчит, отправку ловим.
    return detached_host("проверка", PlayerHost)


class _Opened:
    """Проигрыватель с открытым файлом — то, что нужно процессу для отправки."""

    def __init__(self, found: list[Chapter]) -> None:
        self.chapters = found

    def shutdown(self) -> None:
        pass


def sent_by_host(found: list[Chapter], applied: int, monkeypatch) -> dict:
    """Сообщение, которое собрал бы сам процесс, — разобранное как в приложении."""
    host = make_host()
    lines: list[bytes] = []
    monkeypatch.setattr(host, "_send", lambda kind, **fields: lines.append(
        ipc.encode_line(kind, **fields)
    ))
    host._player = _Opened(found)
    host._applied = applied

    host._send_chapters()

    assert len(lines) == 1
    return ipc.decode_line(lines[0])


class Socket(QLocalSocket):
    """Сокет, который всегда на связи и помнит, что ему написали."""

    def __init__(self) -> None:
        super().__init__()
        self.lines: list[dict] = []

    def state(self):
        return QLocalSocket.LocalSocketState.ConnectedState

    def write(self, data: bytes) -> int:
        self.lines.append(json.loads(data))
        return len(data)


def make_proxy(monkeypatch) -> PlayerProcess:
    QCoreApplication.instance() or QCoreApplication([])
    proxy = PlayerProcess()
    proxy._authorised = True
    proxy._socket = Socket()
    equip_media(proxy, monkeypatch)
    return proxy


@pytest.mark.usefixtures("player_host_owners")
class TestChaptersReachTheApplication:
    """Процесс шлёт главы отдельным сообщением, приложение их принимает."""

    def test_the_process_message_is_understood(self, monkeypatch):
        """Ключевое требование: что собрал процесс, то и разобрало приложение."""
        proxy = make_proxy(monkeypatch)
        proxy.load("C:/Фильм.mkv")
        wait_for_media_load(proxy)
        told = []
        proxy.chaptersChanged.connect(lambda: told.append(proxy.chapters()))

        proxy._handle(sent_by_host(FILM, proxy._commands, monkeypatch))

        assert proxy.chapters() == FILM
        assert told == [FILM]

    def test_chapters_of_the_previous_file_do_not_land_on_the_new_one(self, monkeypatch):
        """Ключевое требование: доклад, собранный до команды открыть, — о прежнем файле.

        Главы первой серии, пришедшие после команды открыть вторую, легли
        бы засечками на вторую и называли бы её главы чужими именами.
        """
        proxy = make_proxy(monkeypatch)
        proxy.load("C:/Сезон/Серия 1.mkv")
        wait_for_media_load(proxy)
        first = proxy._commands
        proxy.load("C:/Сезон/Серия 2.mkv")
        wait_for_media_load(proxy)

        proxy._handle(sent_by_host(FILM, first, monkeypatch))

        assert proxy.chapters() == []

    def test_the_same_report_is_not_told_twice(self, monkeypatch):
        proxy = make_proxy(monkeypatch)
        proxy.load("C:/Фильм.mkv")
        wait_for_media_load(proxy)
        message = sent_by_host(FILM, proxy._commands, monkeypatch)
        proxy._handle(message)
        told = []
        proxy.chaptersChanged.connect(lambda: told.append(True))

        proxy._handle(message)

        assert told == []

    def test_a_new_file_clears_the_marks_at_once(self, monkeypatch):
        """Своё вернее: команда открыть ушла — старых засечек уже нет."""
        proxy = make_proxy(monkeypatch)
        proxy.load("C:/Сезон/Серия 1.mkv")
        wait_for_media_load(proxy)
        proxy._handle(sent_by_host(FILM, proxy._commands, monkeypatch))
        told = []
        proxy.chaptersChanged.connect(lambda: told.append(proxy.chapters()))

        proxy.load("C:/Сезон/Серия 2.mkv")
        wait_for_media_load(proxy)

        assert proxy.chapters() == []
        assert told == [[]]

    def test_unload_clears_them(self, monkeypatch):
        proxy = make_proxy(monkeypatch)
        proxy.load("C:/Фильм.mkv")
        wait_for_media_load(proxy)
        proxy._handle(sent_by_host(FILM, proxy._commands, monkeypatch))

        proxy.unload()

        assert proxy.chapters() == []

    def test_a_file_that_will_not_open_takes_them_away(self, monkeypatch):
        proxy = make_proxy(monkeypatch)
        proxy.load("C:/Фильм.mkv")
        wait_for_media_load(proxy)
        proxy._handle(sent_by_host(FILM, proxy._commands, monkeypatch))
        proxy._process_ready = True

        proxy._handle({
            "t": ipc.FAILED, "message": "не открылся",
            "load_n": proxy._opened_by,
        })

        assert proxy.chapters() == []

    def test_a_restart_keeps_the_marks_of_the_same_file(self, monkeypatch):
        """После падения процесса тот же файл открывается снова — засечки не мигают."""
        proxy = make_proxy(monkeypatch)
        proxy.load("C:/Фильм.mkv")
        wait_for_media_load(proxy)
        proxy._handle(sent_by_host(FILM, proxy._commands, monkeypatch))
        told = []
        proxy.chaptersChanged.connect(lambda: told.append(True))

        proxy._restore()
        wait_for_media_load(proxy)
        proxy._handle(sent_by_host(FILM, proxy._commands, monkeypatch))

        assert proxy.chapters() == FILM
        assert told == []

    def test_a_report_from_before_the_restart_is_old(self, monkeypatch):
        """Команда открыть после подъёма процесса — новая точка отсчёта."""
        proxy = make_proxy(monkeypatch)
        proxy.load("C:/Фильм.mkv")
        wait_for_media_load(proxy)
        before = proxy._commands
        proxy._restore()
        wait_for_media_load(proxy)

        proxy._handle(sent_by_host([Chapter(5.0, "Чужая")], before, monkeypatch))

        assert proxy.chapters() == []


# ------------------------------------------------------------ контроллер


@pytest.fixture
def controller(monkeypatch, settings):
    QCoreApplication.instance() or QCoreApplication([])
    FakeProcess.instances.clear()
    monkeypatch.setattr(playback_module.components, "mpv_library_path", lambda: Path("mpv.dll"))
    monkeypatch.setattr(playback_module, "PlayerProcess", FakeProcess)
    monkeypatch.setattr(playback_module, "LocalCopy", FakeCopy)
    instance = PlayerController(settings, CookieService(settings), object())
    instance._looker = InstantLooker()
    instance._looker.ready.connect(instance._on_clips_looked_at)
    monkeypatch.setattr(instance, "_install_hotkeys", lambda: None)
    yield instance
    instance.shutdown()


def chapters_arrive(controller, found: list[Chapter]) -> FakeProcess:
    assert controller._ensure_player()
    process = FakeProcess.instances[-1]
    process.chapter_list = list(found)
    process.chaptersChanged.emit()
    return process


class TestTheControllerGivesTheBarItsMarks:
    def test_marks_come_from_the_open_file(self, controller):
        """Ключевое требование: засечки — начала глав, с именами для экрана."""
        told = []
        controller.chaptersChanged.connect(lambda: told.append(controller.chapterMarks))

        chapters_arrive(controller, FILM)

        assert told == [chapters.chapter_marks(FILM)]

    def test_no_player_no_marks(self, controller):
        assert controller.chapterMarks == []

    def test_stop_takes_the_marks_away(self, controller):
        """Процесс ушёл — засечки уходят с ним, а не висят на пустой ленте."""
        chapters_arrive(controller, FILM)
        told = []
        controller.chaptersChanged.connect(lambda: told.append(controller.chapterMarks))

        controller.stop()

        assert told == [[]]

    def test_a_point_says_its_chapter_and_time(self, controller):
        """Ключевое требование: под мышью — глава и время этой точки."""
        marks = chapters.chapter_marks(FILM)

        assert controller.timelineText(200.0, marks) == "Погоня · 03:20"
        assert controller.timelineText(500.0, marks) == "Глава 3 · 08:20"

    def test_without_chapters_it_is_just_the_time(self, controller):
        assert controller.timelineText(200.0, []) == controller.timeText(200.0) == "03:20"
