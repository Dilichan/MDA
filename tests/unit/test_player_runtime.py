"""Состояния libmpv, важные для потоков и прямых трансляций."""

from __future__ import annotations

import time

from PySide6.QtCore import QCoreApplication

from mediadl.watch import player as player_module


class FakeMpvHandle:
    def __init__(self, *_args, **_kwargs) -> None:
        self.alive = True
        self.numbers = {}
        self.flags = {"pause": True, "idle-active": True}
        self.integers = {}
        self.commands = []
        self.pending_events = []
        self.texts = {}
        # Что настоящий mpv отверг бы: см. CHOICE_ONLY.
        self.rejected = []

    def api_version(self):
        return 2, 5

    def number(self, name, default=0.0):
        return self.numbers.get(name, default)

    def flag(self, name, default=False):
        return self.flags.get(name, default)

    def integer(self, name, default=0):
        return self.integers.get(name, default)

    def text(self, name, default=""):
        # Настоящая обёртка это умеет, и на ней держится подсчёт дорожек:
        # заглушка без getter'а молча вернула бы «субтитров нет».
        return self.texts.get(name, default)

    def set_text(self, name, value):
        self.texts[name] = value

    def set_flag(self, name, value):
        self.flags[name] = value

    # Свойства, которые настоящий mpv числом не принимает: `aid` и `sid`
    # у него «номер либо auto/no». Настоящая библиотека отвечает отказом
    # и оставляет прежнее значение — заглушка обязана делать то же, иначе
    # она подтверждает вызов, которого не бывает.
    CHOICE_ONLY = ("aid", "sid", "vid")

    def set_number(self, name, value):
        if name in self.CHOICE_ONLY:
            self.rejected.append((name, value))
            return
        self.numbers[name] = value

    def command(self, *arguments):
        self.commands.append(arguments)
        return True

    def events(self):
        events, self.pending_events = self.pending_events, []
        return events

    def close(self):
        self.alive = False


def test_mpv_restores_c_numeric_locale_before_creating_context(monkeypatch):
    """Qt меняет локаль, но libmpv с запятой вместо точки не создаётся."""
    events: list[tuple[str, object]] = []

    class Function:
        restype = None
        argtypes = None

        def __init__(self, name, result=None):
            self.name = name
            self.result = result

        def __call__(self, *_args):
            events.append((self.name, None))
            return self.result

    class Library:
        mpv_create = Function("create", 1)
        mpv_initialize = Function("initialize", 0)
        mpv_request_log_messages = Function("request_log_messages", 0)
        mpv_terminate_destroy = Function("destroy")
        mpv_set_option_string = Function("option", 0)
        mpv_set_property_string = Function("set_text", 0)
        mpv_get_property_string = Function("get_text", 0)
        mpv_free = Function("free")
        mpv_set_property = Function("set", 0)
        mpv_get_property = Function("get", 0)
        mpv_command = Function("command", 0)
        mpv_wait_event = Function("event", None)
        mpv_error_string = Function("error", b"")
        mpv_client_api_version = Function("version", 0)

    monkeypatch.setattr(player_module, "_load_library", lambda: Library())
    monkeypatch.setattr(
        player_module.locale,
        "setlocale",
        lambda category, value: events.append(("locale", (category, value))),
    )

    handle = player_module.MpvHandle()
    handle.close()

    assert events[0] == ("locale", (player_module.locale.LC_NUMERIC, "C"))
    assert events[1][0] == "create"


def make_player(monkeypatch):
    QCoreApplication.instance() or QCoreApplication([])
    monkeypatch.setattr(player_module, "MpvHandle", FakeMpvHandle)
    instance = player_module.MpvPlayer()
    instance._poll.stop()
    return instance


def test_position_sample_is_timestamped_at_libmpv_read(monkeypatch):
    player = make_player(monkeypatch)
    player._mpv.numbers["time-pos"] = 99.5
    player._mpv.numbers["speed"] = 1.25
    nanoseconds = [99_000_000_000]
    original_number = player._mpv.number

    def number(name, default=0.0):
        if name == "time-pos":
            nanoseconds[0] = 100_000_000_000
        elif name == "speed":
            # A later libmpv property can be slow; it must not date time-pos.
            nanoseconds[0] = 100_400_000_000
        return original_number(name, default)

    monkeypatch.setattr(player._mpv, "number", number)
    monkeypatch.setattr(player_module.time, "monotonic_ns", lambda: nanoseconds[0])

    player._refresh()

    assert player.position == 99.5
    assert player.sample_mono_ms == 100_000
    assert player.effective_speed == 1.25


def test_live_stream_without_duration_becomes_ready(monkeypatch):
    player = make_player(monkeypatch)
    player._mpv.flags["idle-active"] = False
    player._mpv.numbers["duration"] = 0.0
    player._mpv.pending_events.append(player_module.MPV_EVENT_FILE_LOADED)

    player._refresh()

    assert player.ready
    assert player.duration == 0.0


def test_idle_active_false_before_file_loaded_is_not_ready(monkeypatch):
    """Демультиплексор существует, но mpv ещё отвергает seek."""
    player = make_player(monkeypatch)
    player._mpv.flags["idle-active"] = False

    player._refresh()

    assert not player.ready


def test_seek_waits_for_file_loaded_and_seekable(monkeypatch):
    player = make_player(monkeypatch)

    assert not player.seek(120.0)
    assert not any(command[0] == "seek" for command in player._mpv.commands)

    player._mpv.flags.update({"idle-active": False, "seekable": True})
    player._mpv.pending_events.append(player_module.MPV_EVENT_FILE_LOADED)
    player._refresh()

    assert player.seek(120.0)
    assert ("seek", "120.000", "absolute+exact") in player._mpv.commands


def test_source_timeout_is_reported_only_once(monkeypatch):
    player = make_player(monkeypatch)
    failures = []
    player.failed.connect(failures.append)
    player.load("https://cdn.example.com/video.mp4")
    player._load_started_at = time.monotonic() - player_module.LOAD_TIMEOUT_SECONDS - 1

    player._refresh()
    player._refresh()

    assert failures == ["Видео не открылось за минуту. Проверьте ссылку и соединение."]


def test_unload_stops_mpv_and_clears_state(monkeypatch):
    player = make_player(monkeypatch)
    player._loaded = True
    player._position = 42.0

    player.unload()

    assert ("stop",) in player._mpv.commands
    assert not player.ready
    assert player.position == 0.0
    assert not player._poll.isActive()


def ready_player(monkeypatch):
    """Открытый и перематываемый файл на 100-й секунде."""
    player = make_player(monkeypatch)
    player._mpv.flags.update({"idle-active": False, "seekable": True})
    player._mpv.numbers.update({"duration": 2000.0, "time-pos": 100.0})
    player._mpv.pending_events.append(player_module.MPV_EVENT_FILE_LOADED)
    player._refresh()
    return player


def test_a_seek_counts_as_going_before_mpv_says_so(monkeypatch):
    """Ключевое требование: место после команды — заказанное, а не прежнее.

    Свой флаг `seeking` mpv поднимает не мгновенно, и между командой и
    первым опросом он опущен, а `time-pos` — прежний. Приложение считало
    от него следующий шаг «на десять секунд»: в журнале пять нажатий
    подряд отматывали на одно и то же место.
    """
    player = ready_player(monkeypatch)
    assert not player.seeking

    player.seek(160.0)

    # mpv ещё не тронулся: место прежнее, свой флаг опущен.
    player._refresh()

    assert player.seeking, "перемотка считается законченной, не начавшись"


def test_the_seek_ends_when_the_place_is_reached(monkeypatch):
    player = ready_player(monkeypatch)
    player.seek(160.0)
    player._refresh()

    player._mpv.numbers["time-pos"] = 160.0
    player._refresh()

    assert not player.seeking


def test_a_seek_that_never_lands_does_not_hang_forever(monkeypatch):
    """Иначе место, которого нет, держалось бы до конца просмотра."""
    player = ready_player(monkeypatch)
    player.seek(160.0)
    player._refresh()
    assert player.seeking

    player._seek_started_at -= player_module.SEEK_WAIT_SECONDS + 1
    player._refresh()

    assert not player.seeking


class TestSubtitlesInTheFile:
    """Про субтитры спрашивает приложение, а решает человек.

    До этого ими не управляло ничто: опций `sub-*` mpv не получал, команды
    в протоколе процесса не было, и что окажется на экране, решал сам mpv
    по своим правилам — у одного файла дорожка включалась, у соседнего нет.
    """

    def with_tracks(self, player, *tracks: tuple[str, str]) -> None:
        player._mpv.numbers["track-list/count"] = len(tracks)
        for index, (kind, codec) in enumerate(tracks):
            player._mpv.texts[f"track-list/{index}/type"] = kind
            player._mpv.texts[f"track-list/{index}/codec"] = codec
        # Дорожки известны с открытия файла — как у настоящего mpv.
        player._mpv.pending_events.append(player_module.MPV_EVENT_FILE_LOADED)
        player._refresh()

    def test_text_tracks_are_counted(self, monkeypatch):
        """Ключевое требование: приложение знает, есть ли о чём спрашивать."""
        player = make_player(monkeypatch)
        self.with_tracks(
            player, ("video", "h264"), ("audio", "aac"),
            ("sub", "subrip"), ("sub", "ass"),
        )

        assert player.text_subtitles == 2

    def test_a_file_without_them_asks_nothing(self, monkeypatch):
        player = make_player(monkeypatch)
        self.with_tracks(player, ("video", "h264"), ("audio", "aac"))

        assert player.text_subtitles == 0

    def test_picture_tracks_are_not_offered(self, monkeypatch):
        """Те же правила, что и у подготовки ролика для комнаты.

        Вжечь картиночные в кадр можно только пережав всё видео — в плеере
        и этого нельзя. Спрашивать про то, чего мы не сделаем, незачем.
        """
        player = make_player(monkeypatch)
        self.with_tracks(
            player, ("video", "h264"), ("sub", "hdmv_pgs_subtitle"),
        )

        assert player.text_subtitles == 0

    def test_the_chosen_track_reaches_mpv(self, monkeypatch):
        """Ключевое требование: выбрана дорожка, а не «показывать или нет».

        Какую из пяти показать, решал mpv: человек с русским переводом
        внутри файла смотрел японские подписи.
        """
        player = make_player(monkeypatch)

        player.set_subtitle_track(1)

        assert player.subtitle_track == 1
        # У mpv нумерация с единицы, у FFmpeg с нуля; номер один на всё
        # приложение, поэтому пересчёт живёт здесь.
        #
        # Строкой, а не числом: `sid` у mpv — «номер либо auto/no», и
        # число двойной точности он отвергает молча. Пока дорожку ставили
        # числом, играли первые попавшиеся субтитры, а в журнале не было
        # ни строчки.
        assert player._mpv.texts["sid"] == "2"
        assert player._mpv.flags["sub-visibility"] is True
        assert not player._mpv.rejected, player._mpv.rejected

    def test_the_chosen_sound_reaches_mpv(self, monkeypatch):
        """Ключевое требование: играет выбранная озвучка, а не догадка.

        У mpv нумерация с единицы, у FFmpeg с нуля; номер один на всё
        приложение, поэтому пересчёт живёт здесь.
        """
        player = make_player(monkeypatch)

        player.set_audio_track(1)

        assert player.audio_track == 1
        assert player._mpv.texts["aid"] == "2"
        assert not player._mpv.rejected, player._mpv.rejected

    def test_no_choice_of_sound_leaves_mpv_alone(self, monkeypatch):
        """Ключевое требование: «не выбирали» — это не «выключить звук».

        У ролика по ссылке дорожек не бывает, и ответа о них нет. Пошли мы
        сюда `aid` от «никакой», ролик играл бы молча.
        """
        player = make_player(monkeypatch)

        player.set_audio_track(None)

        assert player.audio_track is None
        assert "aid" not in player._mpv.texts

    def test_no_track_means_no_subtitles(self, monkeypatch):
        player = make_player(monkeypatch)
        player.set_subtitle_track(1)

        player.set_subtitle_track(None)

        assert player.subtitle_track is None
        assert player._mpv.flags["sub-visibility"] is False

    def test_a_new_file_returns_to_auto_before_its_own_choice(self, monkeypatch):
        player = make_player(monkeypatch)
        player.set_subtitle_track(2)
        player.set_audio_track(1)

        player.load("C:/Видео/следующий.mkv")

        assert player.subtitle_track is None
        assert player.audio_track is None
        assert player._mpv.texts["sid"] == "auto"
        assert player._mpv.texts["aid"] == "auto"
        assert player._mpv.flags["sub-visibility"] is True


def test_subtitle_tracks_are_counted_once_per_file(monkeypatch):
    """Ключевое требование: список дорожек читается при открытии, не на каждом тике.

    Доклад состояния идёт пять раз в секунду, и каждый читал у libmpv весь
    список дорожек заново — синхронно, в поток, который рисует кадр.
    """
    player = make_player(monkeypatch)
    player._mpv.numbers["track-list/count"] = 2
    player._mpv.texts.update({
        "track-list/0/type": "sub", "track-list/0/codec": "subrip",
        "track-list/1/type": "audio", "track-list/1/codec": "aac",
    })
    player._mpv.pending_events.append(player_module.MPV_EVENT_FILE_LOADED)
    player._refresh()
    assert player.text_subtitles == 1

    asked: list[str] = []
    original = player._mpv.text
    player._mpv.text = lambda name, default="": asked.append(name) or original(name, default)
    for _tick in range(5):
        player._refresh()
        assert player.text_subtitles == 1

    assert [name for name in asked if name.startswith("track-list/")] == []
