"""Просмотр в одиночку: плейлист ведёт плеер сам, без комнаты.

Плеер и разбор ссылок подменены: проверяется, что именно контроллер решает
— когда начать, что открыть напрямую, а что через разбор, и что делать,
когда ролик кончился.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from PySide6.QtCore import QCoreApplication

from mediadl.services.cookies import CookieService
from mediadl.ui.controllers import playback_controller as playback_module
from mediadl.ui.controllers.player_controller import PlayerController
from mediadl.utils.formatting import format_duration
from mediadl.watch.playlist import AudioTrack, SubtitleTrack
from tests.unit.test_watch_controller_lifecycle import (
    FakeCopy,
    FakeProcess,
    InstantLooker,
    SlowLooker,
)


@pytest.fixture
def season(tmp_path: Path) -> Path:
    folder = tmp_path / "Сезон"
    folder.mkdir()
    for name in ("Серия 1.mkv", "Серия 2.mkv", "Серия 10.mkv"):
        (folder / name).write_bytes(b"video")
    return folder


@pytest.fixture
def controller(monkeypatch, settings, database, qtbot):
    QCoreApplication.instance() or QCoreApplication([])
    FakeProcess.instances.clear()
    monkeypatch.setattr(playback_module.components, "mpv_library_path", lambda: Path("mpv.dll"))
    monkeypatch.setattr(playback_module, "PlayerProcess", FakeProcess)
    monkeypatch.setattr(playback_module, "LocalCopy", FakeCopy)
    FakeCopy.instances.clear()
    instance = PlayerController(settings, CookieService(settings), object())
    # Разбор файлов — без потока: иначе ответ доезжает после проверки.
    instance._looker = InstantLooker()
    instance._looker.ready.connect(instance._on_clips_looked_at)
    monkeypatch.setattr(instance, "_install_hotkeys", lambda: None)
    original_folder = instance.addFolder
    original_order = instance.setOrder

    def add_folder(value):
        original_folder(value)
        # These business tests inspect the completed folder/track decision.
        # Keep the real worker and queued delivery; only await completion.
        qtbot.waitUntil(lambda: instance._folder_jobs._active is None, timeout=5000)
        wait_progress()

    def set_order(value):
        original_order(value)
        qtbot.waitUntil(lambda: instance._sort_jobs._active is None, timeout=5000)

    monkeypatch.setattr(instance, "addFolder", add_folder)
    monkeypatch.setattr(instance, "setOrder", set_order)
    def wait_progress():
        qtbot.waitUntil(lambda: instance._pending_add is None and instance._pending_play is None,
                        timeout=5000)

    # These older business cases assert completed public actions. Preserve
    # real queued disk lookup; adverse pending orders live in local_progress.
    for name in ("addFile", "addFiles", "playItem", "playNext", "playPrevious",
                 "chooseTracks", "refuseSubtitles", "removeItem"):
        original = getattr(instance, name)
        def completed(*args, _original=original):
            result = _original(*args)
            wait_progress()
            return result
        monkeypatch.setattr(instance, name, completed)
    yield instance
    instance.shutdown()
    qtbot.waitUntil(lambda: instance.drained, timeout=5000)


def test_symlink_choice_and_display_name_survive_canonical_progress_identity(controller, tmp_path):
    target = tmp_path / "OriginalVideo.mkv"
    target.write_bytes(b"video")
    alias = tmp_path / "ChosenDisplayName.mkv"
    try:
        alias.symlink_to(target)
    except OSError:
        pytest.skip("creating file symlinks is unavailable for this Windows account")
    controller._looker.audio[alias.name] = (
        AudioTrack(ordinal=0, language="jpn"), AudioTrack(ordinal=1, language="rus"),
    )
    controller._looker.tracks[alias.name] = (
        SubtitleTrack(ordinal=0, language="rus"), SubtitleTrack(ordinal=1, language="eng"),
    )
    controller.addFile(alias.as_uri())
    assert controller.trackClips[0]["title"] == "ChosenDisplayName"
    controller.chooseTracks([1], [1])
    assert [row["title"] for row in controller.playlist] == ["ChosenDisplayName"]
    process = FakeProcess.instances[-1]
    assert process.source == str(target.resolve())
    assert process.audio_track == 1 and process.subtitle_track == 1


class TestTimeUnderTheBar:
    """Лента перемотки берёт слова у контроллера, а не пишет их сама."""

    def test_it_is_said_the_same_way_as_in_the_history(self, controller):
        """Ровно то расхождение, из-за которого правку и делали."""
        assert controller.timeText(65) == format_duration(65) == "01:05"
        assert controller.timeText(4325) == format_duration(4325) == "1:12:05"

    def test_the_bar_gets_a_zero_and_not_a_dash(self, controller):
        """`format_duration` на отрицательном отвечает прочерком, а под
        лентой время есть всегда — даже пока плеер молчит."""
        assert controller.timeText(-1.0) == "00:00"
        assert controller.timeText(0.0) == "00:00"


class TestFilling:
    def test_link_reports_whether_the_input_was_accepted(self, controller):
        """QML очищает поле только после принятой ссылки."""
        assert controller.addLink("это не ссылка") is False
        assert controller.playlistCount == 0

        assert controller.addLink("https://youtu.be/abc") is True
        assert controller.playlistCount == 1

    def test_folder_lands_in_the_playlist_in_order(self, controller, season):
        controller.addFolder(season.as_uri())

        assert [row["title"] for row in controller.playlist] == [
            "Серия 1", "Серия 2", "Серия 10",
        ]

    def test_chosen_files_land_in_the_playlist(self, controller, season):
        """Кнопка «Добавить файлы»: слот падал на первой же строке.

        Локальная переменная `paths` затеняла модуль путей, и Qt глотал
        UnboundLocalError — человек нажимал кнопку, и ничего не происходило.
        """
        controller.addFiles([
            (season / "Серия 1.mkv").as_uri(), (season / "Серия 2.mkv").as_uri(),
        ])

        assert [row["title"] for row in controller.playlist] == ["Серия 1", "Серия 2"]

    def test_first_added_starts_playing_by_itself(self, controller, season):
        """Пользователь пришёл смотреть, а не нажимать «играть»."""
        controller.addFolder(season.as_uri())

        assert controller.playlist[0]["current"] is True
        assert FakeProcess.instances

    def test_adding_more_does_not_interrupt_the_playing_one(self, controller, season):
        controller.addFolder(season.as_uri())
        playing = controller.playlist[0]["id"]

        controller.addLink("https://youtu.be/abc")

        assert controller.playlist[0]["id"] == playing
        assert controller.playlist[0]["current"] is True

    def test_unsupported_file_is_refused_with_a_word(self, controller, tmp_path):
        note = tmp_path / "заметки.txt"
        note.write_text("нет", encoding="utf-8")
        said: list[tuple[str, str]] = []
        controller.notice.connect(lambda text, kind: said.append((text, kind)))

        controller.addFile(note.as_uri())

        assert controller.playlistCount == 0
        assert said and said[-1][1] == "warning"

    def test_external_subtitle_is_left_for_mpv_to_autoload(self, controller, tmp_path):
        """Отсутствие встроенной дорожки — не команда выключить соседний SRT."""
        video = tmp_path / "Фильм.mkv"
        subtitle = tmp_path / "Фильм.ru.srt"
        video.write_bytes(b"video")
        subtitle.write_text(
            "1\n00:00:00,000 --> 00:00:01,000\nТекст\n", encoding="utf-8"
        )

        controller.addFile(video.as_uri())

        assert FakeProcess.instances[-1].subtitle_calls == []


class TestPlaying:
    def test_local_file_goes_straight_to_the_player(self, controller, season):
        """Разбирать через yt-dlp нечего, а лишний поток задержал бы начало."""
        controller.addFolder(season.as_uri())

        process = FakeProcess.instances[-1]
        assert process.loaded
        assert process.loaded[-1].endswith("Серия 1.mkv")

    def test_link_is_downloaded_before_watching(self, controller):
        """Потоковое чтение источник душит — сначала скачиваем целиком."""
        controller.addLink("https://youtu.be/abc")

        copy = FakeCopy.instances[-1]
        assert copy.fetched == ["https://youtu.be/abc"]

    def test_live_or_unseekable_source_ignores_timeline_commands(self, controller, season):
        controller.addFolder(season.as_uri())
        process = FakeProcess.instances[-1]
        process.seekable = False

        controller.seekTo(45)

        assert process.position == 0

        process.seekable = True
        controller.seekTo(45)

        assert process.position == 45

    def test_finished_clip_switches_to_the_next(self, controller, season):
        controller.addFolder(season.as_uri())

        controller._on_playback_finished()

        assert controller.playlist[1]["current"] is True

    def test_last_clip_ends_the_playlist_and_hides_the_window(self, controller, season):
        controller.addFolder(season.as_uri())
        controller.playItem(controller.playlist[-1]["id"])

        controller._on_playback_finished()

        assert all(not row["current"] for row in controller.playlist)
        assert not controller.overlayVisible

    def test_removing_the_playing_item_starts_the_next(self, controller, season):
        controller.addFolder(season.as_uri())

        controller.removeItem(controller.playlist[0]["id"])

        assert controller.playlistCount == 2
        assert controller.playlist[0]["current"] is True

    def test_stop_clears_the_current_but_keeps_the_list(self, controller, season):
        controller.addFolder(season.as_uri())
        process = FakeProcess.instances[-1]

        controller.stop()

        assert controller.playlistCount == 3
        assert all(not row["current"] for row in controller.playlist)
        assert process.stopped
        assert controller._player is None

    def test_play_after_stop_starts_a_fresh_process(self, controller, season):
        controller.addFolder(season.as_uri())
        first = FakeProcess.instances[-1]
        controller.stop()

        controller.togglePlayback()

        assert first.stopped
        assert FakeProcess.instances[-1] is not first
        assert controller.playlist[0]["current"] is True

    def test_stop_drops_a_pending_link_download(self, controller):
        """Остановка бросает загрузку ссылки: её поздний результат не нужен."""
        controller.addLink("https://youtu.be/slow")
        copy = FakeCopy.instances[-1]

        controller.stop()

        assert copy.cancels >= 1
        assert not controller.overlayVisible

    def test_local_file_drops_the_previous_link_download(self, controller, tmp_path):
        """Файл с диска не ждёт ссылку: незаконченная загрузка бросается."""
        controller.addLink("https://youtu.be/slow")
        copy = FakeCopy.instances[-1]
        clip = tmp_path / "Следующая серия #1.mkv"
        clip.write_bytes(b"video")
        controller.addFile(clip.as_uri())

        controller.playItem(controller.playlist[-1]["id"])

        assert copy.cancels >= 1
        assert FakeProcess.instances[-1].loaded[-1] == str(clip)

    def test_next_and_previous_walk_the_list(self, controller, season):
        controller.addFolder(season.as_uri())

        controller.playNext()
        assert controller.playlist[1]["current"] is True

        controller.playPrevious()
        assert controller.playlist[0]["current"] is True


class TestDownloadingBeforeWatching:
    """Ссылка сначала скачивается, и только потом открывается плеером.

    Измерение показало, почему: одно долгое соединение источник отдаёт по
    259 КБ/с, а кусками — по 7 МБ/с. Раньше это выглядело как непрерывная
    буферизация, а в комнате роняло синхронизацию.
    """

    def test_window_stays_hidden_while_the_file_is_downloading(self, controller):
        """Показывать чёрное окно, пока смотреть нечего, незачем."""
        controller.addLink("https://youtu.be/abc")

        assert controller.downloading
        assert not controller.overlayVisible

    def test_a_paused_clip_stays_paused_while_a_link_downloads(self, controller, season):
        """Выбрали ссылку — серия на паузе так и стоит, пока ссылка качается.

        «Играть, как откроется» ставилось до развилки на ссылку, и первый же
        доклад прежнего, давно открытого файла тратил его на этот файл:
        серия, поставленная на паузу, сама начинала играть со звуком, пока
        ссылка минутами качалась.
        """
        controller.addFolder(season.as_uri())
        process = FakeProcess.instances[-1]
        process.stateChanged.emit()
        controller.togglePlayback()
        assert process.paused, "серию не удалось поставить на паузу"
        controller.addLink("https://youtu.be/abc")

        controller.playItem(controller.playlist[-1]["id"])
        # Обычный доклад прежнего файла — он открыт и на паузе.
        process.stateChanged.emit()

        assert controller.downloading
        assert process.paused, "прежняя серия заиграла сама"

    def test_ready_file_goes_to_the_player_and_opens_the_window(self, controller):
        controller.addLink("https://youtu.be/abc")

        FakeCopy.instances[-1].finish("C:/temp/Ролик.mp4", "Ролик")

        assert not controller.downloading
        assert FakeProcess.instances[-1].loaded[-1] == "C:/temp/Ролик.mp4"
        assert controller.overlayVisible

    def test_failed_download_moves_on_to_the_next_clip(self, controller, season):
        """Иначе один недоступный ролик останавливает весь плейлист."""
        controller.addFolder(season.as_uri())
        controller.addLink("https://youtu.be/abc")
        controller.playItem(controller.playlist[-1]["id"])
        said: list[tuple[str, str]] = []
        controller.notice.connect(lambda text, kind: said.append((text, kind)))

        FakeCopy.instances[-1].failed.emit("Ролик недоступен")

        assert said and said[0][1] == "error"
        assert not controller.downloading

    def test_progress_line_tells_speed_and_time_left(self, controller):
        controller.addLink("https://youtu.be/abc")

        FakeCopy.instances[-1].progress.emit(0.42, 7_340_032.0, 95.0)

        assert controller.downloadProgress == pytest.approx(0.42)
        text = controller.downloadText
        assert "МБ/с" in text and "осталось" in text

    def test_a_break_is_said_and_then_forgotten(self, controller):
        """Связь прервалась — строка говорит, что продолжим с места, а не молчит.

        Иначе полоса просто стоит, и человек решает, что всё зависло.
        """
        controller.addLink("https://youtu.be/abc")
        copy = FakeCopy.instances[-1]
        copy.progress.emit(0.42, 7_340_032.0, 95.0)

        copy.stalled.emit(4.0)
        stalled = controller.downloadText
        copy.progress.emit(0.43, 7_340_032.0, 90.0)

        assert "прервалась" in stalled and "того же места" in stalled
        assert controller.downloadProgress == pytest.approx(0.43)
        assert "МБ/с" in controller.downloadText

    def test_a_link_is_not_a_room_clip(self, controller):
        """Ссылка на сайт — не ролик сервера: её качает yt-dlp."""
        controller.addLink("https://youtu.be/abc")

        assert FakeCopy.instances[-1].pins == [None]

    def test_unknown_size_does_not_pretend_to_know_the_share(self, controller):
        controller.addLink("https://youtu.be/abc")

        FakeCopy.instances[-1].progress.emit(-1.0, 1024.0, 0.0)

        assert controller.downloadProgress == -1.0


class TestBufferingText:
    """Медленная сеть должна выглядеть медленной, а не нулевой.

    Скорость делили на мегабайт и печатали с одним знаком: настоящие
    18 КБ/с превращались в «0,0 МБ/с». Пользователь видел ноль там, где
    на самом деле была видна причина рывков.
    """

    def playing(self, controller, season):
        controller.addFolder(season.as_uri())
        process = FakeProcess.instances[-1]
        process.buffering = True
        process.cache_duration = 2.7
        return process

    def test_slow_network_is_shown_in_kilobytes(self, controller, season):
        process = self.playing(controller, season)
        process.cache_speed = 18_206

        assert "17,8 КБ/с" in controller.bufferingText

    def test_fast_network_is_still_shown_in_megabytes(self, controller, season):
        process = self.playing(controller, season)
        process.cache_speed = 8_800_000

        assert "МБ/с" in controller.bufferingText

    def test_the_reserve_is_written_with_a_comma(self, controller, season):
        """Запас — с запятой, как и скорость рядом с ним."""
        process = self.playing(controller, season)
        process.cache_speed = 0.0

        assert "запас 2,7 с" in controller.bufferingText

    def test_unknown_speed_is_simply_omitted(self, controller, season):
        process = self.playing(controller, season)
        process.cache_speed = 0.0

        text = controller.bufferingText
        assert "запас" in text and "сеть" not in text


class TestOrdering:
    def test_changing_order_resorts_the_list(self, controller, season):
        controller.addFolder(season.as_uri())

        controller.setOrder("size")

        assert controller.order == "size"
        assert controller.playlistCount == 3

    def test_unknown_order_falls_back_to_name(self, controller, season):
        controller.addFolder(season.as_uri())

        controller.setOrder("по настроению")

        assert controller.order == "name"
        assert [row["title"] for row in controller.playlist] == [
            "Серия 1", "Серия 2", "Серия 10",
        ]


class TestAutostart:
    """mpv всегда открывает файл на паузе.

    В комнате её снимает хозяин, а при просмотре в одиночку снимать некому:
    без этого плейлист выглядел рабочим — окно открыто, название показано, —
    но видео стояло на нуле.
    """

    def opened(self, controller):
        """Плеер доложил, что файл открылся."""
        process = FakeProcess.instances[-1]
        process.paused = True
        process.stateChanged.emit()
        return process

    def test_file_starts_playing_by_itself(self, controller, season):
        controller.addFolder(season.as_uri())

        process = self.opened(controller)

        assert process.paused is False

    def test_pause_by_the_viewer_is_not_overridden(self, controller, season):
        """Иначе поставить на паузу было бы невозможно: снимало бы обратно."""
        controller.addFolder(season.as_uri())
        process = self.opened(controller)

        process.paused = True          # зритель нажал паузу
        process.stateChanged.emit()

        assert process.paused is True

    def test_next_clip_starts_playing_too(self, controller, season):
        controller.addFolder(season.as_uri())
        self.opened(controller)

        controller.playNext()
        process = self.opened(controller)

        assert process.paused is False


class TestSeekingByTenSeconds:
    """Перемотка на десять секунд — то, чем пользуются чаще всего.

    «Не расслышал» и «пропусти заставку» — два самых частых движения, и
    обоим место на клавише, а не на полосе: оверлей смотрят во время
    игры, мышь занята и окно прозрачно для кликов.
    """

    def playing(self, controller, season):
        controller.addFolder(season.as_uri())
        process = FakeProcess.instances[-1]
        process.ready_to_play = True
        process.duration = 600.0
        process.position = 100.0
        return process

    def test_forward_moves_ten_seconds_on(self, controller, season):
        process = self.playing(controller, season)

        controller.seekBy(10)

        assert process.position == 110.0

    def test_back_moves_ten_seconds_off(self, controller, season):
        process = self.playing(controller, season)

        controller.seekBy(-10)

        assert process.position == 90.0

    def test_two_presses_move_twenty(self, controller, season):
        """Ключевое требование: второе нажатие считает от первого.

        Шаг считался от позиции, которую доложил проигрыватель, а доклад
        идёт четыре раза в секунду и на паузе реже. В журнале у человека
        пять нажатий подряд отматывали на одно и то же место: каждое
        считало от того, где ролик был до предыдущей перемотки.

        Держится это на договоре с проигрывателем: место после команды —
        заказанное. Договор проверяется отдельно, на настоящем разборе
        доклада (`test_player_lifecycle.py`) и на настоящем mpv
        (`test_player_runtime.py`).
        """
        process = self.playing(controller, season)

        controller.seekBy(10)
        controller.seekBy(10)

        assert process.position == 120.0

    def test_the_start_is_the_floor(self, controller, season):
        """Ключевое требование: назад с начала — это начало, а не минус."""
        process = self.playing(controller, season)
        process.position = 4.0

        controller.seekBy(-10)

        assert process.position == 0.0

    def test_the_end_keeps_a_second(self, controller, season):
        """Вперёд у самого конца не должно означать «доиграл»."""
        process = self.playing(controller, season)
        process.position = 598.0

        controller.seekBy(10)

        assert process.position == 599.0

    def test_nothing_to_seek_in_yet(self, controller, season):
        """Ролик ещё не открылся — перематывать нечего."""
        controller.addFolder(season.as_uri())
        process = FakeProcess.instances[-1]
        process.ready_to_play = False
        process.position = 0.0

        controller.seekBy(10)

        assert process.position == 0.0

    def test_the_hotkeys_are_bound_to_it(self):
        """Клавиши перемотки объявлены и разбираются как сочетания."""
        from mediadl.config.settings import WatchSettings
        from mediadl.watch.hotkeys import parse_hotkey

        watch = WatchSettings()

        assert parse_hotkey(watch.hotkey_seek_back)
        assert parse_hotkey(watch.hotkey_seek_forward)
        assert watch.hotkey_seek_back != watch.hotkey_seek_forward


class TestFullScreen:
    """Кнопка «на весь экран» и возврат обратно.

    Разворачивать надо на тот экран, где окно стоит, а не на главный: у
    человека их бывает несколько, и «на весь экран» означает тот, куда он
    смотрит.
    """

    def test_it_takes_the_whole_screen_and_comes_back(self, controller, season, settings):
        from PySide6.QtCore import QRect

        from mediadl.watch.overlay import full_screen_rect

        controller.addFolder(season.as_uri())
        process = FakeProcess.instances[-1]
        process.ready_to_play = True
        settings.watch.overlay_x = 100
        settings.watch.overlay_y = 80
        settings.watch.overlay_width = 960
        settings.watch.overlay_height = 540
        whole = full_screen_rect(QRect(100, 80, 960, 540))

        controller.toggleFullScreen()

        assert controller.fullScreen is True
        assert process.geometry[2:] == (whole.width(), whole.height())

        controller.toggleFullScreen()

        assert controller.fullScreen is False
        assert process.geometry == (100, 80, 960, 540)

    def test_full_screen_temporarily_makes_clicks_ordinary(self, controller, season, settings):
        """Полный экран должен всегда позволять двойным щелчком вернуться."""
        controller.addFolder(season.as_uri())
        process = FakeProcess.instances[-1]
        process.ready_to_play = True
        settings.watch.click_through = True

        controller.toggleFullScreen()

        assert controller.fullScreen is True
        assert controller.clickThrough is False
        assert process.click_through is False

        controller.toggleClickThrough()

        assert settings.watch.click_through is True, "полный экран не меняет настройку"
        assert process.click_through is False

        controller.leaveFullScreen()

        assert controller.fullScreen is False
        assert controller.clickThrough is True
        assert process.click_through is True

    def test_a_double_click_in_the_window_does_the_same(self, controller, season):
        """Ключевое требование: щелчок по видео разворачивает и возвращает.

        Кнопка «Во весь экран» живёт в окне приложения, а его в полном
        экране закрывает сам плеер: остаются двойной щелчок и клавиша.
        Щелчок ловит чужой процесс и присылает сообщение — если его никто
        не слушает, окно так и останется на весь экран.
        """
        controller.addFolder(season.as_uri())
        process = FakeProcess.instances[-1]
        process.ready_to_play = True

        process.fullScreenRequested.emit()
        assert controller.fullScreen is True

        process.fullScreenRequested.emit()
        assert controller.fullScreen is False

    def test_the_key_does_the_same(self, controller, season):
        """Клавиша нужна там, где мышь занята игрой."""
        from mediadl.ui.controllers import playback_controller as module

        controller.addFolder(season.as_uri())
        FakeProcess.instances[-1].ready_to_play = True

        controller._on_hotkey(module.ACTION_FULL_SCREEN)

        assert controller.fullScreen is True

    def test_escape_in_the_window_brings_it_back(self, controller, season):
        """Ключевое требование: Esc возвращает окно из полного экрана.

        Кнопка «Из полного экрана» живёт в окне приложения, а его в этот
        момент закрывает сам плеер. Esc жмут не задумываясь — раньше
        всего остального.
        """
        controller.addFolder(season.as_uri())
        process = FakeProcess.instances[-1]
        process.ready_to_play = True
        controller.toggleFullScreen()
        assert controller.fullScreen is True

        process.fullScreenLeft.emit()

        assert controller.fullScreen is False

    def test_escape_outside_full_screen_does_nothing(self, controller, season):
        """Развернуть окно им нельзя: одна клавиша — одно дело."""
        controller.addFolder(season.as_uri())
        process = FakeProcess.instances[-1]
        process.ready_to_play = True
        process.geometry = ()

        process.fullScreenLeft.emit()

        assert controller.fullScreen is False
        assert process.geometry == (), "Esc развернул окно вместо того, чтобы молчать"

    def test_a_hidden_window_is_shown(self, controller, season):
        """Разворачивать спрятанное окно бессмысленно."""
        controller.addFolder(season.as_uri())
        FakeProcess.instances[-1].ready_to_play = True
        controller.toggleOverlay()
        assert controller.overlayVisible is False

        controller.toggleFullScreen()

        assert controller.overlayVisible is True


class TestTheWindowLeavesWhenThereIsNothingToShow:
    """Играть нечего — окна нет.

    Окно живёт отдельным процессом, висит поверх всего и не ловит мышь.
    Когда ролик кончался или комната его убирала, окно оставалось на
    экране пустым, а кнопка «Спрятать окно» отвечала «окно появится после
    загрузки видео» — человек читал этот отказ, глядя прямо на окно.

    Правило теперь одно на все исходы и живёт в одном месте: доклад
    проигрывателя приходит четыре раза в секунду и сводит их вместе.
    """

    def playing(self, controller, season):
        """Открытый ролик с показанным окном."""
        controller.addFolder(season.as_uri())
        process = FakeProcess.instances[-1]
        process.ready_to_play = True
        controller._show_overlay()
        assert controller.overlayVisible is True
        return process

    def test_the_window_goes_when_the_source_is_closed(self, controller, season):
        """Ключевое требование: источник закрыт — окно ушло само."""
        process = self.playing(controller, season)

        # Так это и происходит: сеанс закрывает источник, а следующий
        # доклад проигрывателя показывает, что открывать нечего.
        process.unload()
        process.stateChanged.emit()

        assert controller.overlayVisible is False
        assert process.visible is False

    def test_a_crash_does_not_take_the_window_away(self, controller, season):
        """Упавший процесс поднимется и продолжит — окно должно вернуться.

        Пока он поднимается, открытого файла нет. Спрятать окно на это
        время значит спрятать его насовсем: показывать его обратно после
        перезапуска некому.
        """
        process = self.playing(controller, season)

        process.ready_to_play = False        # процесс умер, источник помнит
        process.stateChanged.emit()

        assert controller.overlayVisible is True

    def test_it_stays_while_the_next_clip_is_being_prepared(self, controller, season):
        """Иначе окно мигало бы между роликами.

        Между двумя роликами источник закрыт всегда: старый выгружен,
        новый ещё разбирается. Прятать окно на эту секунду — хуже, чем
        оставить.
        """
        process = self.playing(controller, season)
        controller._downloading = True

        process.ready_to_play = False
        process.stateChanged.emit()

        assert controller.overlayVisible is True
        assert process.visible is not False

    def test_a_visible_window_can_always_be_hidden(self, controller, season):
        """Кнопка «Спрятать окно» не спорит с тем, что человек видит."""
        process = self.playing(controller, season)
        process.ready_to_play = False
        # Ролик готовится — окно осталось на месте намеренно.
        controller._downloading = True
        process.stateChanged.emit()

        controller.toggleOverlay()

        assert controller.overlayVisible is False
        assert process.visible is False

    def test_showing_still_needs_something_to_show(self, controller, season):
        """А вот показывать пустое окно незачем: отказ здесь честен."""
        controller.addFolder(season.as_uri())
        process = FakeProcess.instances[-1]
        process.ready_to_play = False
        controller._hide_overlay()
        said: list[tuple[str, str]] = []
        controller.notice.connect(lambda text, kind: said.append((text, kind)))

        controller.toggleOverlay()

        assert controller.overlayVisible is False
        assert any("после загрузки" in text for text, _kind in said)


class TestTheWindowKeepsItsPlace:
    """Место окна переживает смену ролика и перезапуск процесса.

    Человек ставит окно один раз и ждёт, что оно там и останется. На
    новом ролике оно возвращалось в угол: место, выбранное мышью, должно
    доехать до настроек, а новый процесс — начать с него.
    """

    # Место выбрано маленьким намеренно: оно должно помещаться на любом
    # экране, иначе `saved_geometry` подгонит его под монитор проверки, и
    # проверка станет про подгонку, а не про память.
    PLACE = (100, 60, 480, 270)

    def test_untouched_default_geometry_requests_auto_size(self, controller, season, settings):
        assert (settings.watch.overlay_x, settings.watch.overlay_y) == (-1, -1)

        controller.addFolder(season.as_uri())

        assert FakeProcess.instances[-1].auto_size is True

    def test_saved_manual_geometry_does_not_request_auto_size(
        self, controller, season, settings
    ):
        settings.watch.overlay_x, settings.watch.overlay_y = self.PLACE[:2]
        settings.watch.overlay_width, settings.watch.overlay_height = self.PLACE[2:]

        controller.addFolder(season.as_uri())

        process = FakeProcess.instances[-1]
        assert process.geometry == self.PLACE
        assert process.auto_size is False

    def moved(self, controller, season, place=PLACE):
        """Ролик открыт, окно передвинуто мышью."""
        controller.addFolder(season.as_uri())
        process = FakeProcess.instances[-1]
        process.ready_to_play = True
        process.geometryChanged.emit(*place)
        return process

    def test_a_drag_reaches_the_settings(self, controller, season, settings):
        """Ключевое требование: выбранное мышью место записано."""
        self.moved(controller, season)
        watch = settings.watch

        assert (watch.overlay_x, watch.overlay_y) == self.PLACE[:2]
        assert (watch.overlay_width, watch.overlay_height) == self.PLACE[2:]

    def test_it_survives_a_restart_of_the_player(self, controller, season):
        """Новый ролик поднимает процесс заново — и ставит окно на место."""
        self.moved(controller, season)
        controller.stop()

        controller.addFolder(season.as_uri())
        fresh = FakeProcess.instances[-1]

        assert fresh.geometry == self.PLACE

    def test_it_is_kept_on_disk(self, controller, season, settings):
        """Иначе место терялось бы при каждом запуске приложения."""
        from mediadl.config.settings import AppSettings

        self.moved(controller, season)
        again = AppSettings.load().watch

        assert (again.overlay_x, again.overlay_y) == self.PLACE[:2]


class TestQualityIsNotAChoice:
    """У просмотра одна высота на всех, и выбирать её нечем."""

    def test_the_controller_has_nothing_to_offer(self, controller):
        for name in ("quality", "qualityModes", "setQuality", "qualityHint"):
            assert not hasattr(controller, name), name

    def test_the_download_is_asked_without_a_ceiling(self, controller):
        controller.addLink("https://youtu.be/abc")

        assert FakeCopy.instances[-1].fetched == ["https://youtu.be/abc"]


class TestTheChosenTrackReachesThePlayer:
    """Выбранная дорожка доезжает до mpv, и у каждого ролика своя.

    Раньше ответ был один на сеанс и из двух вариантов: какую из пяти
    дорожек показать, решал mpv. Второй ролик папки не спрашивали вовсе.
    """

    def season(self, tmp_path: Path) -> list[Path]:
        made = []
        for number in (1, 2):
            path = tmp_path / f"Серия {number}.mkv"
            path.write_bytes(b"video")
            made.append(path)
        return made

    def with_tracks(self, controller, names: list[str], count: int = 2) -> None:
        tracks = tuple(
            SubtitleTrack(ordinal=index, language="rus", title=f"Дорожка {index}")
            for index in range(count)
        )
        controller._looker.tracks = dict.fromkeys(names, tracks)
        controller._looker.audio = dict.fromkeys(names, tuple(
            AudioTrack(ordinal=index, language="rus", title=f"Озвучка {index}")
            for index in range(count)
        ))

    def test_the_question_comes_before_anything_plays(self, controller, tmp_path):
        """Ключевое требование: ролик не играет, пока не ответили."""
        files = self.season(tmp_path)
        self.with_tracks(controller, [path.name for path in files])
        asked: list[bool] = []
        controller.trackChoiceNeeded.connect(lambda: asked.append(True))

        controller.addFolder(tmp_path.as_uri())

        assert asked == [True]
        assert controller.playlistCount == 0, "ролики добавлены до ответа"
        assert not FakeProcess.instances, "плеер запустился до ответа"

    def test_the_answer_starts_the_playlist_and_sets_the_track(self, controller, tmp_path):
        files = self.season(tmp_path)
        self.with_tracks(controller, [path.name for path in files])
        controller.addFolder(tmp_path.as_uri())

        controller.chooseTracks([-1, -1], [1, 0])

        assert controller.playlistCount == 2
        assert FakeProcess.instances[-1].subtitle_track == 1

    def test_every_clip_gets_its_own_track(self, controller, tmp_path):
        """Ключевое требование: у второй серии свой ответ, а не первый."""
        files = self.season(tmp_path)
        self.with_tracks(controller, [path.name for path in files])
        controller.addFolder(tmp_path.as_uri())
        controller.chooseTracks([-1, -1], [1, 0])
        player = FakeProcess.instances[-1]

        controller.playNext()

        assert player.subtitle_track == 0

    def test_the_answer_sets_the_sound_too(self, controller, tmp_path):
        """Ключевое требование: играет выбранная озвучка.

        У серии с оригиналом и дубляжом озвучку выбирал mpv — по языку
        системы и отметке в файле, а не по человеку.
        """
        files = self.season(tmp_path)
        self.with_tracks(controller, [path.name for path in files])
        controller.addFolder(tmp_path.as_uri())

        controller.chooseTracks([1, 0], [0, 0])

        assert FakeProcess.instances[-1].audio_track == 1

    def test_every_clip_gets_its_own_sound(self, controller, tmp_path):
        """У второй серии свой ответ про звук, а не ответ первой."""
        files = self.season(tmp_path)
        self.with_tracks(controller, [path.name for path in files])
        controller.addFolder(tmp_path.as_uri())
        controller.chooseTracks([1, 0], [0, 0])
        player = FakeProcess.instances[-1]

        controller.playNext()

        assert player.audio_track == 0

    def test_refusing_subtitles_keeps_the_chosen_sound(self, controller, tmp_path):
        """Ключевое требование: «Без субтитров» не трогает звук.

        Ответ «никакой» на обе дорожки означал бы молчащий ролик.
        """
        files = self.season(tmp_path)
        self.with_tracks(controller, [path.name for path in files])
        controller.addFolder(tmp_path.as_uri())

        controller.refuseSubtitles([])

        assert FakeProcess.instances[-1].subtitle_track is None
        assert FakeProcess.instances[-1].audio_track == 0

    def test_no_subtitles_keeps_the_sound_chosen_in_the_window(self, controller, tmp_path):
        """Ключевое требование: «Без субтитров» оставляет ВЫБРАННУЮ озвучку.

        Выбора сюда не передавали, и ставилась первая дорожка: человек
        менял японскую озвучку на русскую, жал «Без субтитров» — и снова
        слушал японскую. Описание функции обещало обратное.
        """
        files = self.season(tmp_path)
        self.with_tracks(controller, [path.name for path in files])
        controller.addFolder(tmp_path.as_uri())

        controller.refuseSubtitles([1, 0])

        assert controller._subtitles.audio_of(files[0]) == 1
        assert controller._subtitles.audio_of(files[1]) == 0
        assert controller._subtitles.subtitles_of(files[0]) is None
        assert FakeProcess.instances[-1].audio_track == 1

    def test_no_subtitles_with_a_foreign_number_falls_back_to_sound(
        self, controller, tmp_path
    ):
        """Номер, которого у ролика нет, — не повод выключить звук."""
        files = self.season(tmp_path)
        self.with_tracks(controller, [path.name for path in files])
        controller.addFolder(tmp_path.as_uri())

        controller.refuseSubtitles([999, "мусор"])

        assert controller._subtitles.audio_of(files[0]) == 0
        assert controller._subtitles.audio_of(files[1]) == 0

    def test_no_subtitles_means_no_track(self, controller, tmp_path):
        files = self.season(tmp_path)
        self.with_tracks(controller, [path.name for path in files])
        controller.addFolder(tmp_path.as_uri())

        controller.refuseSubtitles([])

        assert controller.playlistCount == 2
        assert FakeProcess.instances[-1].subtitle_track is None
        assert FakeProcess.instances[-1].subtitle_calls == [None]

    def test_cancel_cancels_the_whole_action(self, controller, tmp_path):
        """Дословно: «отмена это отмена действия вообще»."""
        files = self.season(tmp_path)
        self.with_tracks(controller, [path.name for path in files])
        controller.addFolder(tmp_path.as_uri())

        controller.cancelTracks()

        assert controller.playlistCount == 0
        assert not FakeProcess.instances

    def test_asking_again_offers_the_answer_already_given(self, controller, tmp_path):
        """Ключевое требование: повторный вопрос не отменяет ответ.

        Человек выбрал озвучку у серии, добавил её снова и ничего не
        трогал — и получал первую дорожку вместо своей. В окне это видно
        не было: список показывал первую строку, а ответ уходил такой же.
        Дословно: «через раз нужная дорожка».
        """
        files = self.season(tmp_path)
        self.with_tracks(controller, [path.name for path in files])
        controller.addFolder(tmp_path.as_uri())
        controller.chooseTracks([1, 1], [1, 1])
        controller.clearPlaylist()

        controller.addFolder(tmp_path.as_uri())

        rows = controller.trackClips
        assert [row["chosenAudio"] for row in rows] == [1, 1], "окно забыло ответ"
        assert [row["chosenSubtitles"] for row in rows] == [1, 1]

        # Человек ничего не трогает — «Сохранить» обязано сохранить прежнее.
        controller.chooseTracks(
            [row["chosenAudio"] for row in rows],
            [row["chosenSubtitles"] for row in rows],
        )

        assert FakeProcess.instances[-1].audio_track == 1
        assert FakeProcess.instances[-1].subtitle_track == 1

    def test_rubbish_in_the_answer_is_not_a_crash(self, controller, tmp_path):
        """Ключевое требование: мусор в ответе не роняет слот.

        Ответ приходит из QML списком, и лежать в нём может что угодно.
        Исключение из слота уходит в Qt: человек видит закрывшееся окно
        вместо ответа. Нашёл это стенд `checks.monkey`.
        """
        files = self.season(tmp_path)
        self.with_tracks(controller, [path.name for path in files])
        controller.addFolder(tmp_path.as_uri())

        controller.chooseTracks(["ноль", None], [{}, []])

        assert controller.playlistCount == 2, "дело не сделали"
        assert FakeProcess.instances[-1].audio_track is None
        assert FakeProcess.instances[-1].subtitle_track is None

    def test_a_number_the_file_does_not_have_is_not_an_answer(
        self, controller, tmp_path
    ):
        """Ключевое требование: ответом становится только своя дорожка.

        Номер, которого у файла нет, идёт дальше молча: mpv его не
        применит, а FFmpeg по `-map 0:a:999?` уберёт дорожку вовсе — и в
        комнату уедет немое видео. Ошибки при этом не будет ни одной.
        """
        files = self.season(tmp_path)
        self.with_tracks(controller, [path.name for path in files])
        controller.addFolder(tmp_path.as_uri())

        controller.chooseTracks([999, 999], [999, 999])

        assert FakeProcess.instances[-1].audio_track is None
        assert FakeProcess.instances[-1].subtitle_track is None

    def test_a_short_answer_leaves_the_rest_unchosen(self, controller, tmp_path):
        """Список ответа короче списка роликов — остальным «не выбрали»."""
        files = self.season(tmp_path)
        self.with_tracks(controller, [path.name for path in files])
        controller.addFolder(tmp_path.as_uri())

        controller.chooseTracks([1], [1])
        player = FakeProcess.instances[-1]

        assert player.audio_track == 1
        controller.playNext()
        assert player.audio_track is None

    def test_an_answer_without_a_question_does_nothing(self, controller):
        """Ответ без вопроса — не повод ни падать, ни что-то делать."""
        controller.chooseTracks([0], [0])
        controller.refuseSubtitles([])
        controller.cancelTracks()

        assert controller.playlistCount == 0

    def test_no_subtitles_can_be_shown_and_chosen_per_clip(self, controller, tmp_path):
        """«Никаких субтитров» — строка списка, а не пустое место.

        Выпадающий список на незнакомое значение ставил первую строку, и
        запомненное «без субтитров» выглядело как «Дорожка 0», а в
        «Сохранить» уходило «без субтитров».
        """
        files = self.season(tmp_path)
        self.with_tracks(controller, [path.name for path in files])
        controller.addFolder(tmp_path.as_uri())

        rows = controller.trackClips[0]["subtitles"]
        assert rows[0] == {"value": -1, "label": playback_module.NO_SUBTITLES_ROW}
        assert [row["value"] for row in rows[1:]] == [0, 1]

        controller.chooseTracks([0, 0], [-1, 1])

        assert controller._subtitles.subtitles_of(files[0]) is None
        assert controller._subtitles.subtitles_of(files[1]) == 1

    def test_a_folder_without_tracks_asks_nothing(self, controller, tmp_path):
        """Выбирать не из чего — окна быть не должно."""
        self.season(tmp_path)
        asked: list[bool] = []
        controller.trackChoiceNeeded.connect(lambda: asked.append(True))

        controller.addFolder(tmp_path.as_uri())

        assert asked == []
        assert controller.playlistCount == 2, "ролики не добавились сами"


def test_a_folder_is_scanned_once_and_added_as_asked(controller, season, monkeypatch):
    """Ключевое требование: в список идёт то, о чём спросили, без второго обхода.

    Контроллер сканировал папку для вопроса о дорожках, а плейлист — ещё
    раз для добавления. Для сетевой папки это второй полный обход, а
    между вопросом и добавлением содержимое могло измениться.
    """
    from mediadl.ui.controllers import playback_controller as module
    from mediadl.watch import playlist as playlist_module

    scans: list[Path] = []
    real = playlist_module.scan_folder

    def counting(folder, order=playlist_module.ORDER_NAME, **kwargs):
        scans.append(folder)
        return real(folder, order, **kwargs)

    monkeypatch.setattr(module, "scan_folder", counting)
    monkeypatch.setattr(playlist_module, "scan_folder", counting)

    controller.addFolder(season.as_uri())

    assert controller.playlistCount == 3
    assert len(scans) == 1, f"папка обойдена {len(scans)} раза"


class TestPlayShowsTheHiddenWindow:
    """«Играть» возвращает спрятанное окно — вместе с видео, а не без него.

    Раньше кнопка снимала паузу у спрятанного окна: звук шёл, картинки не
    было, и человек искал, куда делось окно. Правило одно на все пути, и
    проверяется каждый путь, которым идёт человек: кнопка и горячая клавиша.
    """

    def playing(self, controller, season):
        """Ролик идёт: файл открылся, mpv доложил, автозапуск снял паузу."""
        controller.addFolder(season.as_uri())
        process = FakeProcess.instances[-1]
        process.stateChanged.emit()
        assert not process.paused, "автозапуск обязан снять паузу сам"
        assert controller.overlayVisible, "первый ролик обязан открыть окно сам"
        return process

    def hidden_and_paused(self, controller, season):
        process = self.playing(controller, season)
        controller.toggleOverlay()                 # человек спрятал окно
        controller.togglePlayback()                # и поставил паузу
        assert not controller.overlayVisible
        assert process.paused
        return process

    def test_play_button_brings_the_window_back(self, controller, season):
        """Ключевое требование: нажал «Играть» — окно снова видно."""
        process = self.hidden_and_paused(controller, season)

        controller.togglePlayback()

        assert not process.paused
        assert controller.overlayVisible
        assert process.visible, "окно обещано, но процессу не сказали его показать"

    def test_the_hotkey_follows_the_same_rule(self, controller, season):
        """Горячая клавиша — тот же «Играть», и окно возвращает так же."""
        process = self.hidden_and_paused(controller, season)

        controller._on_hotkey(playback_module.ACTION_TOGGLE)

        assert not process.paused
        assert controller.overlayVisible

    def test_pause_does_not_bring_the_window_back(self, controller, season):
        """Пауза окна не показывает: человек убрал его, чтобы не мешало."""
        process = self.playing(controller, season)
        controller.toggleOverlay()

        controller.togglePlayback()

        assert process.paused
        assert not controller.overlayVisible


class TestPauseAutoHide:
    """Долгая пауза делает то же, что кнопка «Спрятать окно»."""

    def paused(self, controller, season):
        controller.addFolder(season.as_uri())
        process = FakeProcess.instances[-1]
        process.stateChanged.emit()
        process.paused = True
        process.stateChanged.emit()
        assert controller.overlayVisible
        return process

    def test_pause_arms_the_configured_timer(self, controller, season):
        self.paused(controller, season)

        assert controller._pause_hide.isActive()
        assert controller._pause_hide.interval() == 30_000

    def test_timeout_hides_the_player_window(self, controller, season):
        process = self.paused(controller, season)

        controller._auto_hide_paused_overlay()

        assert not controller.overlayVisible
        assert not process.visible
        assert not controller._pause_hide.isActive()

    def test_playing_again_cancels_the_timer(self, controller, season):
        process = self.paused(controller, season)

        process.paused = False
        process.stateChanged.emit()

        assert not controller._pause_hide.isActive()

    def test_disabling_it_applies_to_an_already_paused_clip(
        self, controller, season, settings
    ):
        process = self.paused(controller, season)
        settings.watch.auto_hide_on_pause = False

        controller.refreshPauseAutoHide()
        controller._auto_hide_paused_overlay()

        assert not controller._pause_hide.isActive()
        assert controller.overlayVisible
        assert process.visible


class TestDroppingAClipInTheTracksWindow:
    """Лишний ролик убирается прямо в окне дорожек и в плейлист не попадает.

    Сезон приходит с опенингами, превью и уже просмотренными сериями. Раньше
    окно добавляло папку целиком, а убирать лишнее приходилось потом, по
    строке. Файл на диске при этом не трогается никогда.
    """

    def season(self, tmp_path: Path) -> list[Path]:
        made = []
        for number in (1, 2, 3):
            path = tmp_path / f"Серия {number}.mkv"
            path.write_bytes(b"video")
            made.append(path)
        return made

    def asked(self, controller, tmp_path) -> list[Path]:
        files = self.season(tmp_path)
        tracks = tuple(
            SubtitleTrack(ordinal=index, language="rus", title=f"Дорожка {index}")
            for index in range(2)
        )
        names = [path.name for path in files]
        controller._looker.tracks = dict.fromkeys(names, tracks)
        controller._looker.audio = dict.fromkeys(names, tuple(
            AudioTrack(ordinal=index, language="rus", title=f"Озвучка {index}")
            for index in range(2)
        ))
        controller.addFolder(tmp_path.as_uri())
        assert len(controller.trackClips) == 3, "окно обязано показать все три серии"
        return files

    def titles(self, controller) -> list[str]:
        return [row["title"] for row in controller.playlist]

    def test_dropped_clip_does_not_reach_the_playlist(self, controller, tmp_path):
        """Ключевое требование: убранная серия не добавляется."""
        files = self.asked(controller, tmp_path)

        controller.keepTrackClip(0, False)
        controller.chooseTracks([-1, -1, -1], [-1, -1, -1])

        assert self.titles(controller) == ["Серия 2", "Серия 3"]
        assert files[0].is_file(), "файл на диске обязан остаться"

    def test_answers_stay_with_their_own_clip(self, controller, tmp_path):
        """Номера строк не сдвигаются, и ответы остаются при своих роликах.

        Убрал первую серию — ответ, данный второй, не уезжает к третьей.
        """
        files = self.asked(controller, tmp_path)

        controller.keepTrackClip(0, False)
        controller.chooseTracks([0, 1, 0], [0, 1, 0])

        assert controller._subtitles.audio_of(files[1]) == 1
        assert controller._subtitles.audio_of(files[2]) == 0
        assert controller._subtitles.subtitles_of(files[1]) == 1

    def test_nothing_is_remembered_about_a_dropped_clip(self, controller, tmp_path):
        """Про убранную серию человек сказал «не надо», а не «вот эта дорожка»."""
        files = self.asked(controller, tmp_path)

        controller.keepTrackClip(0, False)
        controller.chooseTracks([1, 0, 0], [1, 0, 0])

        assert not controller._subtitles.asked(files[0])

    def test_the_row_stays_in_the_window(self, controller, tmp_path):
        """Строка не уходит: соседняя не встаёт на её место под мышью.

        Пока строки уходили, второй щелчок двойного попадал в «Не добавлять»
        следующей серии и убирал и её.
        """
        self.asked(controller, tmp_path)

        controller.keepTrackClip(1, False)

        assert [row["title"] for row in controller.trackClips] == [
            "Серия 1", "Серия 2", "Серия 3"
        ]

    def test_a_returned_clip_is_added_after_all(self, controller, tmp_path):
        """«Вернуть» отменяет «Не добавлять»: ролик снова в деле."""
        self.asked(controller, tmp_path)

        controller.keepTrackClip(0, False)
        controller.keepTrackClip(0, True)
        controller.chooseTracks([-1, -1, -1], [-1, -1, -1])

        assert self.titles(controller) == ["Серия 1", "Серия 2", "Серия 3"]

    def test_dropping_everything_adds_nothing_and_says_nothing(self, controller, tmp_path):
        """Убрал всё — значит не добавлять ничего, и без «добавлено: 0».

        Такое сообщение читается как поломка, хотя человек сам всё убрал.
        """
        self.asked(controller, tmp_path)
        said: list[str] = []
        controller.notice.connect(lambda text, _kind: said.append(text))

        for row in range(3):
            controller.keepTrackClip(row, False)
        controller.chooseTracks([-1, -1, -1], [-1, -1, -1])

        assert controller.playlistCount == 0
        assert not FakeProcess.instances, "плеер запустился без роликов"
        assert said == []

    def test_no_subtitles_button_respects_the_drop_too(self, controller, tmp_path):
        """«Без субтитров» — другой путь к тому же делу, и убранное не везёт."""
        self.asked(controller, tmp_path)

        controller.keepTrackClip(2, False)
        controller.refuseSubtitles([-1, -1, -1])

        assert self.titles(controller) == ["Серия 1", "Серия 2"]

    def test_no_subtitles_keeps_the_sound_of_its_own_row(self, controller, tmp_path):
        """После убранной серии звук «Без субтитров» не уезжает к соседу."""
        files = self.asked(controller, tmp_path)

        controller.keepTrackClip(0, False)
        controller.refuseSubtitles([0, 1, 0])

        assert controller._subtitles.audio_of(files[1]) == 1
        assert controller._subtitles.audio_of(files[2]) == 0

    def test_a_stale_row_number_is_ignored(self, controller, tmp_path):
        """Номер за краем — не повод убрать чужое или упасть."""
        self.asked(controller, tmp_path)

        controller.keepTrackClip(7, False)
        controller.keepTrackClip(-1, False)
        controller.chooseTracks([-1, -1, -1], [-1, -1, -1])

        assert self.titles(controller) == ["Серия 1", "Серия 2", "Серия 3"]


class TestTheWindowWhileTracksAreRead:
    """Пока файлы разбираются, окно дорожек уже на экране — если это заметно.

    У сезона разбор идёт секунду с лишним, и всё это время ничего не
    происходило: «Добавить папку» выглядела несработавшей, её жали второй
    раз. Один файл разбирается за десятую долю секунды — на него окно только
    мелькнуло бы, поэтому окно открывается, если разбор дольше 0,3 с.
    """

    @pytest.fixture
    def slow(self, controller) -> SlowLooker:
        looker = SlowLooker()
        controller._looker = looker
        looker.ready.connect(controller._on_clips_looked_at)
        looker.progress.connect(controller._on_look_progress)
        return looker

    def test_a_slow_read_opens_the_window(self, controller, slow, season):
        """Ключевое требование: разбор затянулся — окно открывается."""
        opened: list[bool] = []
        controller.trackLookSlow.connect(lambda: opened.append(True))

        controller.addFolder(season.as_uri())
        assert controller._look_watch.isActive()
        assert controller._look_watch.interval() == playback_module.SLOW_LOOK_MS == 300
        controller._look_watch.timeout.emit()

        assert opened == [True]

    def test_a_quick_read_opens_nothing(self, controller, season):
        """Разбор успел раньше порога — окна разбора нет, мелькать нечему."""
        opened: list[bool] = []
        controller.trackLookSlow.connect(lambda: opened.append(True))

        controller.addFolder(season.as_uri())
        controller._on_look_slow()

        assert not controller._look_watch.isActive()
        assert opened == []

    def test_the_window_shows_how_far_it_got(self, controller, slow, season):
        controller.addFolder(season.as_uri())

        slow.progress.emit(2, 3)

        assert controller.trackLookText == "Разбираю дорожки: 2 из 3"
        assert controller.trackLookShare == pytest.approx(2 / 3)

    def test_cancel_while_reading_keeps_the_window_shut(self, controller, slow, season):
        """«Отмена» во время разбора: поздний ответ не открывает окно заново."""
        asked: list[bool] = []
        controller.trackChoiceNeeded.connect(lambda: asked.append(True))
        slow.tracks = {"Серия 1.mkv": (SubtitleTrack(ordinal=0, language="rus"),)}
        controller.addFolder(season.as_uri())

        controller.cancelTracks()
        slow.answer()

        assert slow.dropped, "вопрос не сняли с разбора"
        assert asked == []
        assert controller.playlistCount == 0
        assert not controller._look_watch.isActive()

    def test_clear_while_reading_releases_the_old_folder(self, controller, slow, season):
        """Очистка снимает ещё не законченный FFprobe старой папки."""
        controller.addFolder(season.as_uri())

        controller.clearPlaylist()
        slow.answer()

        assert slow.dropped
        assert controller.playlistCount == 0
        assert not controller._look_watch.isActive()

    def test_nothing_to_choose_closes_the_waiting_window(self, controller, slow, season, qtbot):
        """Разбор затянулся, а выбирать не из чего: окно закрывается само."""
        settled: list[bool] = []
        controller.trackChoiceSettled.connect(lambda: settled.append(True))
        controller.addFolder(season.as_uri())
        # Starting a folder also retires any previous question. Count only
        # settlement of this current held track-read operation.
        settled.clear()

        slow.answer()

        assert settled == [True]
        qtbot.waitUntil(lambda: controller.playlistCount == 3 and
                        controller._pending_add is None and controller._pending_play is None,
                        timeout=5000)
        assert controller.playlistCount == 3

    def test_an_answer_closes_the_question(self, controller, slow, season):
        settled: list[bool] = []
        controller.trackChoiceSettled.connect(lambda: settled.append(True))
        slow.tracks = {"Серия 1.mkv": (SubtitleTrack(ordinal=0, language="rus"),)}
        controller.addFolder(season.as_uri())
        settled.clear()
        slow.answer()
        assert settled == []

        controller.chooseTracks([-1, -1, -1], [0, -1, -1])

        assert settled == [True]
        assert controller.playlistCount == 3


class TestTheTimelineWaitsForAClip:
    """Лента держит место, пока в проигрывателе есть ролик, — и только тогда.

    Пока ссылка качается, ролика нет, и место под ленту пустовало минутами:
    на снимке «Плеера» над кнопками стояла дыра в сотню точек.
    """

    def test_nothing_is_open_at_first(self, controller):
        assert controller.clipOpen is False

    def test_a_link_being_downloaded_is_not_a_clip_yet(self, controller):
        controller.addLink("https://youtu.be/abc")

        assert controller.downloading
        assert controller.clipOpen is False

    def test_the_downloaded_file_is(self, controller):
        """Ключевое требование: файл открылся — лента на своём месте."""
        controller.addLink("https://youtu.be/abc")

        FakeCopy.instances[-1].finish("C:/temp/Ролик.mp4", "Ролик")

        assert controller.clipOpen is True

    def test_a_file_from_the_disk_is_at_once(self, controller, season):
        controller.addFolder(season.as_uri())

        assert controller.clipOpen is True


class TestPlayWhileTheClipIsOpening:
    """«Играть», пока серия открывается, не начинает плейлист сначала.

    «Не готов играть» — это не «ничего не открыто»: серия открывается,
    качается или проигрыватель поднимается после падения. Играла пятая
    серия, человек жал «Играть» в эту секунду — и открывалась первая.
    """

    def opening_the_third(self, controller, season) -> FakeProcess:
        controller.addFolder(season.as_uri())
        process = FakeProcess.instances[-1]
        process.stateChanged.emit()
        controller.playItem(controller.playlist[2]["id"])
        # Заглушка открывает файл мгновенно, настоящий mpv — нет. Здесь нужна
        # именно та секунда, когда файл ещё открывается.
        process.ready_to_play = False
        process.paused = True
        return process

    def test_play_keeps_the_clip_that_is_opening(self, controller, season):
        """Ключевое требование: открывается третья — третья и остаётся."""
        process = self.opening_the_third(controller, season)
        loaded = list(process.loaded)

        controller.togglePlayback()

        assert controller.playlist[2]["current"] is True
        assert process.loaded == loaded, "открыт другой файл вместо того, что открывался"

    def test_it_starts_as_soon_as_the_clip_is_open(self, controller, season):
        """Нажатие не пропадает: открылось — пошло."""
        process = self.opening_the_third(controller, season)
        controller._autoplay = False            # автозапуск уже отработал раньше

        controller.togglePlayback()
        process.ready_to_play = True
        process.stateChanged.emit()

        assert not process.paused, "нажатие «Играть» пропало"
        assert controller.playlist[2]["current"] is True, "пошла не та серия"

    def test_the_hotkey_behaves_the_same(self, controller, season):
        process = self.opening_the_third(controller, season)
        loaded = list(process.loaded)

        controller._on_hotkey(playback_module.ACTION_TOGGLE)

        assert controller.playlist[2]["current"] is True
        assert process.loaded == loaded
