"""Тесты сеанса совместного просмотра.

Сеанс — это связка между комнатой и плеером, поэтому оба заменены
заглушками: настоящий mpv и настоящая сеть тут не нужны.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from PySide6.QtCore import QCoreApplication, QObject, QTimer, Signal

from mediadl.watch import player_ipc as ipc
from mediadl.watch import protocol
from mediadl.watch import session as session_module
from mediadl.watch.player_proxy import PlayerProcess
from mediadl.watch.session import MAX_CORRECTION_SEEK_MISSES, WatchSession
from mediadl.watch.sync import ServerClock


class FakePlayer:
    """Плеер, который запоминает, что ему велели."""

    def __init__(self) -> None:
        self._position = 0.0
        self._paused = True
        self.ready_to_play = True
        self.buffering = False
        self.seeking = False
        self.seekable = True
        self.speed = 1.0
        self.loaded: list[str] = []
        self.unloaded = 0
        self.seeks: list[float] = []
        self.exact_seeks: list[bool] = []
        # Шаг ключевых кадров у ролика, на котором комната дёргала
        # картинку. Замерено `ffprobe` по настоящему файлу.
        self.keyframe_step = 6.0
        # Сколько раз велели ставить и снимать паузу: команда на то же
        # самое — это вторая команда, а не «ничего не изменилось».
        self.pauses: list[bool] = []

    @property
    def position(self) -> float:
        return self._position

    @property
    def paused(self) -> bool:
        return self._paused

    def load(self, url: str) -> None:
        self.loaded.append(url)

    def unload(self) -> None:
        self.unloaded += 1

    def set_paused(self, paused: bool) -> None:
        self._paused = paused
        self.pauses.append(paused)

    def seek(self, position: float, *, exact: bool = False) -> bool:
        self.seeks.append(position)
        self.exact_seeks.append(exact)
        # Быстрая перемотка округляется вниз до ключевого кадра — так
        # делает mpv, и так вёл себя настоящий файл, на котором комната
        # дёргала картинку: кадры через шесть секунд. Заглушка, попадавшая
        # ровно, эту петлю скрывала.
        self._position = position if exact else position - position % self.keyframe_step
        return True

    def set_speed(self, speed: float) -> None:
        self.speed = speed

    # Для тестов: сдвинуть позицию, не трогая seeks.
    def drift_to(self, position: float) -> None:
        self._position = position


class FakeRoom(QObject):
    """Комната, которая записывает отправленное и умеет присылать команды."""

    sourceReceived = Signal(dict)
    playbackReceived = Signal(dict)
    roomEntered = Signal(dict)
    connectionChanged = Signal()

    def __init__(self) -> None:
        super().__init__()
        self.peer_id = "local-peer"
        self.in_room = True
        self.accept_controls = True
        self.clock = ServerClock()
        # Часы согласованы: смещения нет, задержки нет.
        self.clock.observe(1000, 1000, 1000)
        self.clock.observe(2000, 2000, 2000)

        self.sent: list[tuple[str, float]] = []
        self.sources: list[tuple[str, str]] = []
        self.reported: list[tuple[float, bool]] = []
        self.revisions: list[int] = []
        self.buffer_requests: list[int] = []
        self.now = 100_000

    def set_loaded_revision(self, revision: int) -> None:
        self.revisions.append(revision)

    def server_now_ms(self) -> float:
        return float(self.now)

    def send_control(self, action: str, position: float) -> bool:
        if not self.accept_controls:
            return False
        self.sent.append((action, position))
        return True

    def set_source(self, url: str, title: str = "") -> None:
        self.sources.append((url, title))

    def update_local_state(self, position: float, paused: bool) -> None:
        self.reported.append((position, paused))

    def request_buffer(self, intent: int) -> bool:
        self.buffer_requests.append(intent)
        return True


@pytest.fixture
def parts():
    room = FakeRoom()
    player = FakePlayer()
    session = WatchSession(room, player)
    return room, player, session


def test_sleep_stops_room_clock_until_fresh_room_snapshot(parts):
    QCoreApplication.instance() or QCoreApplication([])
    room, _player, session = parts
    session._timer.start()
    assert session._timer.isActive()

    session.system_suspend()
    assert not session._timer.isActive()
    assert session._sleeping

    room.roomEntered.emit({"code": "ABC-123"})
    assert session._timer.isActive()
    assert not session._sleeping
    session.stop()


class TestSourceHandling:
    def test_source_is_handed_over_to_be_opened(self, parts):
        """Сеанс просит открыть ролик, но не открывает его сам.

        Ролик сначала скачивается целиком, и делает это владелец сеанса:
        комната ждёт, пока все скачают, а синхронизации до этого дела нет.
        """
        room, player, session = parts
        asked: list[tuple[str, str]] = []
        session.openRequested.connect(lambda url, title: asked.append((url, title)))

        room.sourceReceived.emit(
            protocol.message(
                protocol.SOURCE,
                kind=protocol.SOURCE_URL,
                url="https://youtu.be/abc",
                title="Ролик",
                playback={"position": 0.0, "paused": True, "at_ms": 100_000},
            )
        )

        assert asked == [("https://youtu.be/abc", "Ролик")]
        assert player.loaded == []

    def test_a_new_clip_stops_the_previous_one_at_once(self, parts):
        """Ключевое требование: комната ушла вперёд — старое не играет.

        У того, кто не смог скачать новый ролик, спокойно доигрывал
        прежний: человек смотрел своё, комната своё, и понять это было
        неоткуда. Загрузка нового идёт минуты, и всё это время звук
        старого фильма шёл поверх разговора.
        """
        room, player, _session = parts
        room.sourceReceived.emit(protocol.message(
            protocol.SOURCE,
            kind=protocol.SOURCE_URL,
            url="https://example.com/старый.mp4",
            playback={"position": 0.0, "paused": False, "at_ms": room.now},
        ))
        player.unloaded = 0

        room.sourceReceived.emit(protocol.message(
            protocol.SOURCE,
            kind=protocol.SOURCE_URL,
            url="https://example.com/новый.mp4",
            playback={"position": 0.0, "paused": False, "at_ms": room.now},
        ))

        assert player.unloaded == 1, "прежний ролик продолжал играть"

    def test_the_same_clip_is_not_interrupted(self, parts):
        """Переподключение к той же комнате — не смена ролика."""
        room, player, _session = parts
        message = protocol.message(
            protocol.SOURCE,
            kind=protocol.SOURCE_URL,
            url="https://example.com/тот же.mp4",
            playback={"position": 0.0, "paused": False, "at_ms": room.now},
        )
        room.sourceReceived.emit(message)
        player.unloaded = 0

        room.sourceReceived.emit(message)

        assert player.unloaded == 0

    def test_dangerous_source_is_ignored(self, parts):
        """Ссылка приходит от другого участника — `file:` открывать нельзя."""
        room, player, _ = parts
        room.sourceReceived.emit(
            protocol.message(protocol.SOURCE, kind="url", url="file:///C:/secret.txt")
        )
        assert player.loaded == []

    def test_entering_empty_room_unloads_previous_source(self, parts):
        room, player, session = parts
        room.sourceReceived.emit(protocol.message(
            protocol.SOURCE,
            kind=protocol.SOURCE_URL,
            url="https://example.com/old.mp4",
            playback={"position": 0.0, "paused": True, "at_ms": room.now},
        ))
        # Первый ролик тоже гасит прежний — считаем со входа в комнату.
        player.unloaded = 0

        room.roomEntered.emit(protocol.message(
            protocol.ROOM,
            code="ABC-123",
            private=False,
            source={},
            playback={"position": 0.0, "paused": True, "at_ms": room.now},
        ))

        assert player.unloaded == 1
        assert session.source_url == ""
        assert session.source_title == ""

    def test_reconnect_to_same_source_does_not_reload_it(self, parts):
        room, player, _session = parts
        asked: list[tuple[str, str]] = []
        _session.openRequested.connect(lambda url, title: asked.append((url, title)))
        source = {
            "kind": protocol.SOURCE_URL,
            "url": "https://example.com/video.mp4",
            "title": "Ролик",
        }
        playback = {"position": 10.0, "paused": False, "at_ms": room.now}
        room.sourceReceived.emit(protocol.message(
            protocol.SOURCE, **source, playback=playback
        ))
        # Тот же ролик после переподключения не считается новым — а первый
        # раз считался, и прежнее содержимое проигрывателя погасил.
        player.unloaded = 0
        room.roomEntered.emit(protocol.message(
            protocol.ROOM, code="ABC-123", private=False,
            source=source, playback=playback
        ))
        room.sourceReceived.emit(protocol.message(
            protocol.SOURCE, **source, playback=playback
        ))

        assert asked == [(source["url"], source["title"])]
        assert player.unloaded == 0


class TestHostIntent:
    """Команда сразу после перемотки не отменяет перемотку.

    Место для комнаты берётся у плеера — и только у него. Сеанс держал
    своё «намерение» со своим сроком годности, пока плеер не догонит; тот
    же вопрос решает теперь сам процесс проигрывателя: место после
    команды — заказанное, а доклад, отставший от команды, его не
    переписывает (`test_player_lifecycle.py`). Два механизма на одну
    задачу, да ещё с разными сроками, — это и есть то, из-за чего правка
    в одном месте ломала другое.
    """

    def test_play_after_seek_keeps_the_new_position(self, parts):
        """Ключевое требование: «играть» шлёт место перемотки, а не прежнее."""
        room, player, session = parts

        session.host_seek(60.0)
        session.host_play()

        assert player.position == 60.0, "плеер не принял место сразу"
        assert room.sent[0] == (protocol.SEEK, 60.0)
        assert room.sent[1] == (protocol.PLAY, 60.0)

    def test_the_room_gets_the_place_the_player_really_reached(self, parts):
        """Долетел не туда — комната узнаёт правду, а не наше пожелание.

        Быстрая перемотка идёт до ближайшего ключевого кадра и может
        промахнуться на секунды. Держаться за своё число после этого
        значило бы врать всей комнате.
        """
        room, player, session = parts

        session.host_seek(60.0)
        player.drift_to(57.5)         # mpv доехал до ключевого кадра
        session.host_pause()

        assert room.sent[-1] == (protocol.PAUSE, 57.5)

    def test_seek_is_applied_locally_at_once(self, parts):
        _, player, session = parts
        session.host_seek(42.0)
        assert player.seeks == [42.0]

    def test_negative_seek_is_clamped(self, parts):
        room, _, session = parts
        session.host_seek(-10.0)
        assert room.sent[0] == (protocol.SEEK, 0.0)

    def test_without_seek_position_comes_from_player(self, parts):
        room, player, session = parts
        player.drift_to(33.0)
        session.host_play()
        assert room.sent[0] == (protocol.PLAY, 33.0)

    def test_rapid_toggle_sends_play_then_pause(self, parts):
        room, player, session = parts
        assert player.paused

        session.host_toggle()
        session.host_toggle()

        assert [action for action, _position in room.sent] == [protocol.PLAY, protocol.PAUSE]



class TestSynchronisation:
    def _start_room_playback(self, room: FakeRoom, position: float = 100.0) -> None:
        room.playbackReceived.emit(
            protocol.message(
                protocol.PLAYBACK,
                action=protocol.PLAY,
                position=position,
                paused=False,
                at_ms=room.now,
            )
        )

    def test_old_playing_sample_does_not_create_false_speed_correction(self, parts):
        room, player, session = parts
        self._start_room_playback(room, 100.45)
        player.drift_to(100.0)
        player._paused = False
        player.position_age_ms = 300
        player.effective_speed = 1.5
        seeks_before_tick = list(player.seeks)

        session.tick()

        assert session.drift == pytest.approx(0.0, abs=0.08)
        assert player.speed == pytest.approx(1.0)
        assert player.seeks == seeks_before_tick

    def test_one_noisy_position_does_not_seek_with_uncertain_clock(self, parts):
        import time as clock

        room, player, session = parts
        for sample in room.clock.samples:
            sample.local_at_ms = clock.monotonic_ns() // 1_000_000
            sample.round_trip_ms = 300
        room.playbackReceived.emit(protocol.message(
            protocol.PLAYBACK, action=protocol.PLAY, position=100.0,
            paused=False, at_ms=room.now, at_mono_ms=room.now,
        ))
        player.drift_to(98.8)
        seeks_before_tick = list(player.seeks)
        session._last_seek_at = 0.0

        session.tick()

        assert player.seeks == seeks_before_tick
        assert 1.0 <= player.speed <= 1.1

        player.drift_to(100.0)
        session.tick()
        assert player.seeks == seeks_before_tick

    def test_stable_clock_seeks_immediately_for_real_error(self, parts):
        import time as clock

        room, player, session = parts
        for sample in room.clock.samples:
            sample.local_at_ms = clock.monotonic_ns() // 1_000_000
            sample.round_trip_ms = 20
        room.playbackReceived.emit(protocol.message(
            protocol.PLAYBACK, action=protocol.PLAY, position=100.0,
            paused=False, at_ms=room.now, at_mono_ms=room.now,
        ))
        player.drift_to(98.8)
        seeks_before_tick = len(player.seeks)
        session._last_seek_at = 0.0

        session.tick()

        assert len(player.seeks) == seeks_before_tick + 1
        assert player.seeks[-1] == pytest.approx(100.0)
        assert player.exact_seeks[-1]

    def test_small_jitter_does_not_reverse_speed_in_one_tick(self, parts):
        room, player, session = parts
        self._start_room_playback(room)
        player.drift_to(99.5)
        session.tick()
        first_speed = player.speed
        assert first_speed > 1.0

        player.drift_to(100.5)
        session.tick()

        assert abs(player.speed - first_speed) <= 0.0251
        assert 0.9 <= player.speed <= 1.1


    def test_paused_and_buffering_samples_are_not_extrapolated(self, parts):
        room, player, session = parts
        player.drift_to(100.0)
        player.position_age_ms = 450
        player.effective_speed = 2.0
        room.playbackReceived.emit(protocol.message(
            protocol.PLAYBACK, action=protocol.PAUSE, position=100.2,
            paused=True, at_ms=room.now,
        ))
        session.tick()
        assert session.drift == pytest.approx(0.2)

        player.buffering = True
        player._paused = False
        room.playbackReceived.emit(protocol.message(
            protocol.PLAYBACK, action=protocol.PLAY, position=100.4,
            paused=False, at_ms=room.now,
        ))
        session.tick()
        assert room.reported[-1] == (100.0, False)
        assert player.speed == pytest.approx(1.0)

    def test_accepted_play_command_is_reported_to_the_window_owner(self, parts):
        room, _player, session = parts
        started: list[bool] = []
        session.playbackStarted.connect(lambda: started.append(True))

        self._start_room_playback(room)

        assert started == [True]

    def test_pause_and_seek_do_not_report_a_new_playback_start(self, parts):
        room, _player, session = parts
        started: list[bool] = []
        session.playbackStarted.connect(lambda: started.append(True))

        for action in (protocol.PAUSE, protocol.SEEK):
            room.playbackReceived.emit(
                protocol.message(
                    protocol.PLAYBACK,
                    action=action,
                    position=100.0,
                    paused=True,
                    at_ms=room.now,
                )
            )

        assert started == []

    def test_small_lag_is_fixed_by_speed(self, parts):
        """Небольшое отставание выправляется незаметно, без рывка."""
        room, player, session = parts
        self._start_room_playback(room, 100.0)

        player.drift_to(99.5)         # отстаём на полсекунды
        player.seeks.clear()
        session.tick()

        assert player.speed > 1.0
        assert player.seeks == []

    def test_being_ahead_slows_down(self, parts):
        room, player, session = parts
        self._start_room_playback(room, 100.0)

        player.drift_to(100.5)
        session.tick()

        assert player.speed < 1.0

    def test_large_lag_is_a_seek(self, parts):
        room, player, session = parts
        self._start_room_playback(room, 100.0)

        player.drift_to(40.0)
        player.seeks.clear()
        session._last_seek_at = 0.0
        session.tick()

        assert player.seeks
        assert player.seeks[-1] == pytest.approx(100.0, abs=0.5)
        assert player.speed == 1.0

    def test_in_step_means_no_correction(self, parts):
        room, player, session = parts
        self._start_room_playback(room, 100.0)

        player.drift_to(100.0)
        player.seeks.clear()
        session.tick()

        assert player.seeks == []
        assert player.speed == 1.0

    def test_room_position_advances_with_time(self, parts):
        """Комната играет — значит, цель уезжает вперёд вместе с часами."""
        room, player, session = parts
        self._start_room_playback(room, 100.0)

        room.now += 10_000           # прошло десять секунд
        player.drift_to(100.0)       # а мы стоим на месте
        player.seeks.clear()
        session._last_seek_at = 0.0
        session.tick()

        assert player.seeks
        assert player.seeks[-1] == pytest.approx(110.0, abs=0.5)

    def test_paused_room_does_not_advance(self, parts):
        room, player, session = parts
        room.playbackReceived.emit(
            protocol.message(
                protocol.PLAYBACK,
                action=protocol.PAUSE,
                position=100.0,
                paused=True,
                at_ms=room.now,
            )
        )

        room.now += 30_000
        player.drift_to(100.0)
        player.seeks.clear()
        session.tick()

        assert player.seeks == []

    def test_nothing_happens_without_clock(self, parts):
        """Ключевое требование: без сверенных часов сравнивать нечего.

        Иначе разница системных часов в минуту заставила бы плеер
        перематываться в никуда.
        """
        room, player, session = parts
        room.clock.samples.clear()
        self._start_room_playback(room, 100.0)

        player.drift_to(10.0)
        player.seeks.clear()
        session.tick()

        assert player.seeks == []

    @pytest.mark.parametrize("state", ["buffering", "seeking"])
    def test_sync_waits_for_network_player(self, parts, state):
        """Буфер нельзя выбрасывать новой перемоткой, пока он набирается."""
        room, player, session = parts
        self._start_room_playback(room, 100.0)
        player.seeks.clear()
        player.drift_to(10.0)
        setattr(player, state, True)

        session.tick()

        assert player.seeks == []
        assert player.speed == 1.0

    def test_seeks_are_not_repeated_back_to_back(self, parts):
        """Ключевое требование: перемотки не идут подряд.

        В сетевом потоке каждая стоит нескольких секунд перебуферизации.
        Без паузы получилась бы петля: перемотались, забуферизовались,
        отстали, перемотались снова.
        """
        room, player, session = parts
        self._start_room_playback(room, 100.0)
        player.seeks.clear()          # перемотка из самой команды не в счёт

        player.drift_to(40.0)
        session._last_seek_at = 0.0
        session.tick()
        assert len(player.seeks) == 1

        # Сразу следом — ещё большее расхождение, но перематывать рано.
        player.drift_to(20.0)
        session.tick()
        assert len(player.seeks) == 1
        # Тянемся скоростью, пока буфер восстанавливается.
        assert player.speed > 1.0

    def test_seek_resumes_after_cooldown(self, parts):
        import time as clock

        room, player, session = parts
        self._start_room_playback(room, 100.0)
        player.seeks.clear()

        player.drift_to(40.0)
        session._last_seek_at = 0.0
        session.tick()
        session._last_seek_at = clock.monotonic() - 60.0

        player.drift_to(20.0)
        session.tick()
        assert len(player.seeks) == 2

    def test_own_position_is_reported(self, parts):
        room, player, session = parts
        player.drift_to(55.5)
        session.tick()
        assert room.reported[-1] == (55.5, True)

    def test_late_player_adopts_running_room_state(self, parts):
        room, player, session = parts
        player.ready_to_play = False
        self._start_room_playback(room, 100.0)
        assert player.paused

        player.ready_to_play = True
        session.tick()

        assert not player.paused

    def test_paused_correction_is_not_repeated_every_tick(self, parts):
        room, player, session = parts
        room.playbackReceived.emit(protocol.message(
            protocol.PLAYBACK,
            action=protocol.PAUSE,
            position=100.0,
            paused=True,
            at_ms=room.now,
        ))
        player.seeks.clear()
        player.drift_to(0.0)
        session._last_seek_at = 0.0

        session.tick()
        session.tick()

        assert player.seeks == [pytest.approx(100.0)]


class TestFinishedClip:
    """Ролик кончился, а комната по часам считает, что он идёт.

    Без защиты сверка возвращала плеер к концу файла и запускала его заново —
    при уже спрятанном окне. Пользователь слышал звук из ниоткуда.
    """

    def playing_room(self, room: FakeRoom, position: float = 500.0) -> None:
        room.playbackReceived.emit(protocol.message(
            protocol.PLAYBACK,
            action=protocol.PLAY,
            position=position,
            paused=False,
            at_ms=room.now,
        ))

    def test_finished_clip_is_not_dragged_back(self, parts):
        """Ключевое требование: доигранный ролик не оживает сам по себе."""
        room, player, session = parts
        self.playing_room(room, 500.0)
        player.drift_to(535.0)          # доиграли до конца файла
        session.mark_finished()

        room.now += 20_000              # комната ушла вперёд на двадцать секунд
        player.seeks.clear()
        session.tick()

        assert player.seeks == []
        assert player.paused is False or player.speed == 1.0

    def test_finished_clip_is_not_unpaused(self, parts):
        """Выравнивание паузы шло раньше сверки и само перезапускало ролик."""
        room, player, session = parts
        self.playing_room(room, 500.0)
        session.mark_finished()
        player.set_paused(True)         # mpv встал на конце файла

        session.tick()

        assert player.paused is True

    def test_position_is_still_reported_to_the_room(self, parts):
        """Иначе сервер решит, что участник пропал, и не дождётся перехода."""
        room, _player, session = parts
        self.playing_room(room)
        session.mark_finished()
        room.reported.clear()

        session.tick()

        assert room.reported

    def test_new_source_revives_synchronisation(self, parts):
        room, player, session = parts
        self.playing_room(room, 500.0)
        session.mark_finished()

        room.sourceReceived.emit(protocol.message(
            protocol.SOURCE,
            kind=protocol.SOURCE_URL,
            url="https://host.test/next.mp4",
            title="Следующий",
            revision=2,
            playback={"position": 0.0, "paused": False, "at_ms": room.now},
        ))
        player.drift_to(40.0)
        player.seeks.clear()
        session._last_seek_at = 0.0
        session.tick()

        assert player.seeks
        # Сервер держит прежний файл, пока все не отметятся на новом ролике.
        assert room.revisions[-1] == 2

    def test_pause_at_the_end_keeps_the_guard(self, parts):
        """Паузу в конце объявляем мы сами — она не повод оживлять ролик."""
        room, player, session = parts
        self.playing_room(room, 500.0)
        player.drift_to(535.0)
        session.mark_finished()

        room.playbackReceived.emit(protocol.message(
            protocol.PLAYBACK, action=protocol.PAUSE,
            position=535.0, paused=True, at_ms=room.now,
        ))
        room.now += 20_000
        player.seeks.clear()
        session.tick()

        assert player.seeks == []

    def test_host_playing_again_lifts_the_guard(self, parts):
        room, player, session = parts
        self.playing_room(room, 500.0)
        session.mark_finished()

        self.playing_room(room, 10.0)
        player.drift_to(300.0)
        player.seeks.clear()
        session._last_seek_at = 0.0
        session.tick()

        assert player.seeks

    def test_rewinding_a_finished_clip_lifts_the_guard(self, parts):
        room, player, session = parts
        self.playing_room(room, 500.0)
        session.mark_finished()

        room.playbackReceived.emit(protocol.message(
            protocol.PLAYBACK, action=protocol.SEEK,
            position=10.0, paused=True, at_ms=room.now, by="someone-else",
        ))

        assert player.seeks
        assert player.seeks[-1] == pytest.approx(10.0, abs=0.5)


class TestPlaybackCommands:
    def test_pause_command_pauses_player(self, parts):
        room, player, _ = parts
        room.playbackReceived.emit(
            protocol.message(
                protocol.PLAYBACK,
                action=protocol.PAUSE,
                position=50.0,
                paused=True,
                at_ms=room.now,
            )
        )
        assert player.paused

    def test_the_same_pause_is_not_sent_twice(self, parts):
        """Ключевое требование: своё эхо не уходит проигрывателю снова.

        Сервер возвращает команду и тому, кто её отдал, а сверка через
        полсекунды сравнивает состояние ещё раз. Обе посылали паузу
        заново: в журнале это пары «пауза, пауза», а у зрителя рывок.
        """
        room, player, session = parts
        session.host_pause()
        player.pauses.clear()

        # То же самое возвращается от сервера и проходит сверку.
        room.playbackReceived.emit(
            protocol.message(
                protocol.PLAYBACK, action=protocol.PAUSE,
                position=player.position, paused=True, at_ms=room.now,
            )
        )
        session.tick()

        assert player.pauses == [], f"пауза ушла ещё раз: {player.pauses}"

    def test_a_real_change_still_reaches_the_player(self, parts):
        """Молчать нужно про повтор, а не про команду."""
        room, player, session = parts
        session.host_pause()
        player.pauses.clear()

        room.playbackReceived.emit(
            protocol.message(
                protocol.PLAYBACK, action=protocol.PLAY,
                position=player.position, paused=False, at_ms=room.now,
            )
        )

        assert player.pauses == [False]

    def test_seek_command_moves_player(self, parts):
        room, player, _ = parts
        player.seeks.clear()
        room.playbackReceived.emit(
            protocol.message(
                protocol.PLAYBACK,
                action=protocol.SEEK,
                position=300.0,
                paused=False,
                at_ms=room.now,
            )
        )
        assert player.seeks
        assert player.seeks[-1] == pytest.approx(300.0, abs=0.5)

    def test_own_echoed_seek_is_not_applied_twice(self, parts):
        room, player, session = parts

        session.host_seek(300.0)
        # Настоящий mpv подтверждает позицию позже. С мгновенной заглушкой
        # этот race раньше оставался невидимым.
        player.drift_to(0.0)
        room.playbackReceived.emit(protocol.message(
            protocol.PLAYBACK,
            action=protocol.SEEK,
            by=room.peer_id,
            position=300.0,
            paused=True,
            at_ms=room.now,
        ))

        assert player.seeks == [300.0]

    def test_late_own_pause_cannot_undo_newer_host_seek(self, parts):
        """A fast PAUSE then SEEK must end at the newer requested position."""
        room, player, session = parts
        player.drift_to(0.2)
        player._paused = False

        session.host_pause()
        assert session.host_seek(31.0)
        assert player.position == pytest.approx(31.0)

        # The PAUSE reply was already on the wire when the user sought.
        room.playbackReceived.emit(protocol.message(
            protocol.PLAYBACK, action=protocol.PAUSE, by=room.peer_id,
            position=0.2, paused=True, pending=True, intent=1,
            at_ms=room.now,
        ))
        room.playbackReceived.emit(protocol.message(
            protocol.PLAYBACK, action=protocol.SEEK, by=room.peer_id,
            position=31.0, paused=True, pending=True, intent=2,
            at_ms=room.now,
        ))

        assert player.position == pytest.approx(31.0)
        assert player.seeks[-1] == pytest.approx(31.0)

    def test_older_own_seek_cannot_undo_second_seek_after_delayed_reply(self, parts):
        """The first echo may arrive after the second seek's cooldown."""
        room, player, session = parts
        assert session.host_seek(10.0)
        assert session.host_seek(20.0)
        assert player.position == pytest.approx(20.0)

        # Network delivery is delayed while both local seeks were quick.
        # A sync tick must not use the first echoed anchor as final intent.
        session._last_seek_at = 0.0
        room.playbackReceived.emit(protocol.message(
            protocol.PLAYBACK, action=protocol.SEEK, by=room.peer_id,
            position=10.0, paused=True, pending=True, intent=1,
            at_ms=room.now,
        ))
        session.tick()
        room.playbackReceived.emit(protocol.message(
            protocol.PLAYBACK, action=protocol.SEEK, by=room.peer_id,
            position=20.0, paused=True, pending=True, intent=2,
            at_ms=room.now,
        ))

        assert player.position == pytest.approx(20.0)
        assert player.seeks[-1] == pytest.approx(20.0)

    def test_pending_host_pause_survives_sync_tick_before_server_echo(self, parts):
        """A 500 ms sync tick must respect a locally requested pause."""
        room, player, session = parts
        room.playbackReceived.emit(protocol.message(
            protocol.PLAYBACK, action=protocol.PLAY, by="another-peer",
            position=5.0, paused=False, pending=False, at_ms=room.now,
        ))
        player.drift_to(5.0)
        session.host_pause()

        session.tick()  # server has not echoed PAUSE yet

        assert player.paused
        assert player.position == pytest.approx(5.0)

    def test_two_pending_host_seeks_survive_tick_before_either_echo(self, parts):
        """Old room anchor must not start playback over two queued seeks."""
        room, player, session = parts
        room.playbackReceived.emit(protocol.message(
            protocol.PLAYBACK, action=protocol.PLAY, by="another-peer",
            position=5.0, paused=False, pending=False, at_ms=room.now,
        ))
        player.drift_to(5.0)
        assert session.host_seek(10.0)
        assert session.host_seek(20.0)

        session.tick()  # network RTT exceeds one 500 ms sync interval

        assert player.paused
        assert player.position == pytest.approx(20.0)
        assert player.speed == pytest.approx(1.0)

    def test_missing_own_echo_expires_and_uses_authoritative_room_anchor(
        self, parts, monkeypatch,
    ):
        """A lost reply may hold local state briefly, never indefinitely."""
        clock = [100.0]
        monkeypatch.setattr(session_module, "time", SimpleNamespace(
            monotonic=lambda: clock[0],
            monotonic_ns=lambda: int(clock[0] * 1_000_000_000),
        ))
        room, player, session = parts
        room.playbackReceived.emit(protocol.message(
            protocol.PLAYBACK, action=protocol.PLAY, by="another-peer",
            position=5.0, paused=False, pending=False, at_ms=room.now,
        ))
        player.drift_to(5.0)
        session.host_pause()
        clock[0] += 0.5
        session.tick()
        assert player.paused

        clock[0] += 31.0
        session.tick()
        assert not player.paused

    def test_disconnect_and_fresh_room_clear_unconfirmed_local_control(self, parts):
        """The restored ROOM supersedes local commands from the old socket."""
        room, player, session = parts
        source = "https://example.com/room.mp4"
        room.roomEntered.emit({
            "code": "ABC-123", "source": {"url": source},
            "playback": {"position": 5.0, "paused": False,
                         "pending": False, "at_ms": room.now},
        })
        player.drift_to(5.0)
        player._paused = False
        session.host_pause()
        assert player.paused

        room.in_room = False
        room.connectionChanged.emit()
        room.in_room = True
        room.roomEntered.emit({
            "code": "ABC-123", "source": {"url": source},
            "playback": {"position": 5.0, "paused": False,
                         "pending": False, "at_ms": room.now},
        })
        session.tick()
        assert not player.paused

    def test_untransmitted_pause_does_not_block_authoritative_room_state(self, parts):
        """A socket refusal has no future echo to wait for."""
        room, player, session = parts
        room.playbackReceived.emit(protocol.message(
            protocol.PLAYBACK, action=protocol.PLAY, by="another-peer",
            position=5.0, paused=False, pending=False, at_ms=room.now,
        ))
        player.drift_to(5.0)
        room.accept_controls = False
        session.host_pause()
        assert not room.sent

        session.tick()
        assert not player.paused

    def test_remote_command_is_not_repeated_before_mpv_reports_position(self, parts):
        room, player, session = parts
        room.playbackReceived.emit(protocol.message(
            protocol.PLAYBACK,
            action=protocol.PLAY,
            by="another-peer",
            position=120.0,
            paused=False,
            at_ms=room.now,
        ))
        player.drift_to(0.0)  # настоящий mpv ещё не прислал новое STATE

        session.tick()

        assert player.seeks == [120.0]

    def test_rejected_host_seek_does_not_poison_the_cooldown(self, parts):
        """Отвергнутая перемотка не должна запирать следующую попытку."""
        room, player, session = parts

        def reject(_position: float, *, exact: bool = False) -> bool:
            return False

        player.seek = reject
        before = session._last_seek_at

        assert session.host_seek(75.0) is False
        assert session._last_seek_at == before
        assert not room.sent


class TestBufferingIsNotFought:
    """Пока mpv набирает запас, он сам держит паузу.

    Сеанс снимал её, считая расхождением с комнатой. Играть с пустым буфером
    нечем: запас не набирается, позиция стоит, а комната уходит вперёд — и
    дальше начинается бесконечная перемотка вдогонку.
    """

    def playing_room(self, room: FakeRoom, position: float = 100.0) -> None:
        room.playbackReceived.emit(protocol.message(
            protocol.PLAYBACK, action=protocol.PLAY,
            position=position, paused=False, at_ms=room.now,
        ))

    def test_pause_held_by_buffering_is_left_alone(self, parts):
        room, player, session = parts
        self.playing_room(room)
        player.set_paused(True)
        player.buffering = True

        session.tick()

        assert player.paused is True

    def test_pause_during_seek_is_left_alone(self, parts):
        room, player, session = parts
        self.playing_room(room)
        player.set_paused(True)
        player.seeking = True

        session.tick()

        assert player.paused is True

    def test_pause_is_aligned_once_the_buffer_is_ready(self, parts):
        """Отставший участник всё равно обязан догнать комнату."""
        room, player, session = parts
        self.playing_room(room)
        player.set_paused(True)
        player.buffering = False

        session.tick()

        assert player.paused is False


class TestCorrectionMustLand:
    """Исправляющая перемотка обязана попадать туда, куда просят.

    Разбор настоящей поломки. В журнале 26 августа комната каждые шесть
    секунд перематывала ролик и каждый раз получала одно и то же
    расхождение — 2,1 секунды. Ключевые кадры у того файла стоят через
    шесть секунд, а перемотка шла быстрой: mpv округлял цель вниз до
    ключевого кадра и возвращал плеер туда, где он уже был. Расхождение не
    менялось, а человек видел рывок каждые шесть секунд.
    """

    def start(self, room: FakeRoom, player: FakePlayer, session, position: float) -> None:
        """Комната играет, её команда уже применена, счётчики чисты.

        Команда комнаты — это перемотка `force`: без паузы между
        перемотками. Дальше в тесте остаются только коррекции.
        """
        room.playbackReceived.emit(protocol.message(
            protocol.PLAYBACK, action=protocol.PLAY,
            position=position, paused=False, at_ms=room.now,
        ))
        player.seeks.clear()
        player.exact_seeks.clear()
        session._last_seek_at = 0.0
        session._pending_correction = None

    def test_the_correction_asks_for_an_exact_seek(self, parts):
        """Ключевое требование: коррекция не округляется до ключевого кадра."""
        room, player, session = parts
        self.start(room, player, session, 100.0)
        player.drift_to(90.0)

        session.tick()

        assert player.seeks, "коррекции не было"
        assert player.exact_seeks == [True]

    def test_a_host_seek_is_exact_too(self, parts):
        """Ключевое требование: нажатие хозяина попадает ровно.

        Прежде считалось, что промах человек поправит сам. В комнате его
        поправляет сверка — второй перемоткой через шесть секунд.
        """
        _room, player, session = parts

        session.host_seek(75.0)

        assert player.exact_seeks == [True]

    def test_one_correction_is_enough_on_a_keyframe_grid(self, parts):
        """На сетке ключевых кадров прежний код перематывал бесконечно.

        Заглушка округляет быструю перемотку вниз, как настоящий mpv:
        точная попадает ровно, и второй коррекции подряд не требуется.
        """
        room, player, session = parts
        self.start(room, player, session, 1916.0)
        player.drift_to(1914.9)

        session.tick()
        landed = player.position
        session._last_seek_at = 0.0        # пауза между перемотками не мешает
        session.tick()

        assert landed > 1915.0, "перемотку округлило вниз до ключевого кадра"
        assert len(player.seeks) == 1, "понадобилась вторая коррекция подряд"

    def test_a_correction_that_did_not_land_counts_as_a_miss(self, parts):
        """Плеер не доехал до цели — это промах, даже если он сдвинулся.

        Прежняя проверка сравнивала позицию с целью через шесть секунд,
        когда плеер уже уехал вперёд, и промахов не набиралось никогда.
        """
        room, player, session = parts
        self.start(room, player, session, 300.0)
        player.drift_to(20.0)
        stalled: list[bool] = []
        session.stalled.connect(lambda: stalled.append(True))

        for position in (21.0, 22.0, 23.0, 24.0, 25.0):
            session._last_seek_at = 0.0
            session.tick()
            player.drift_to(position)      # источник продолжает с прежнего края

        assert len(player.seeks) <= MAX_CORRECTION_SEEK_MISSES
        assert stalled == [True]

    def test_a_correction_that_landed_is_not_a_miss(self, parts):
        """Попавшая коррекция промахов не копит.

        Иначе три обычные поправки подряд выключали бы сверку человеку,
        у которого всё в порядке.
        """
        room, player, session = parts
        self.start(room, player, session, 1000.0)
        stalled: list[bool] = []
        session.stalled.connect(lambda: stalled.append(True))

        for _ in range(4):
            player.drift_to(session._target_position() - 10.0)
            session._last_seek_at = 0.0
            session.tick()                 # коррекция
            session.tick()                 # разбор приземления

        assert stalled == []
        assert len(player.seeks) == 4


class TestAClickSeeksOnce:
    """Разбор журнала 28 августа: рывок через шесть секунд после нажатия.

    Хозяин тянул ленту, и после каждой перемотки плеер дёргало ещё раз:
    «перемотка на 756.2 с (расхождение +3.37 с)». Своя перемотка шла
    быстрой — до ключевого кадра, на одну-три секунды раньше нажатого, —
    а комната запомнила нажатое. Догоняющая скорость за шесть секунд
    выбирала полсекунды, и приходила точная коррекция — второй рывок.
    """

    def test_a_host_click_moves_the_player_once(self, parts):
        room, player, session = parts
        room.playbackReceived.emit(protocol.message(
            protocol.PLAYBACK, action=protocol.PLAY,
            position=100.0, paused=False, at_ms=room.now,
        ))
        player.seeks.clear()

        # Между ключевыми кадрами: шаг заглушки — шесть секунд.
        assert session.host_seek(753.0) is True
        # Сервер возвращает команду и отправителю.
        room.playbackReceived.emit(protocol.message(
            protocol.PLAYBACK, action=protocol.SEEK, position=753.0,
            paused=False, at_ms=room.now, by=room.peer_id,
        ))

        # Семь секунд просмотра: плеер идёт с той скоростью, что велели,
        # а пауза между перемотками истекает.
        for _ in range(14):
            room.now += 500
            player.drift_to(player.position + 0.5 * player.speed)
            session._last_seek_at -= 0.5
            session.tick()

        assert player.seeks == [753.0], "после нажатия плеер дёрнуло второй раз"


class TestGivingUpOnAStuckPlayer:
    """Бесконечная погоня за комнатой — это и есть «зависло и дёргается».

    Пока плеер стоит, расхождение растёт, сверка перематывает, перемотка
    выбрасывает загруженное, и встать он уже не может. Одна попытка догнать
    полезна, бесконечная — нет.
    """

    STUCK = 40.0

    def playing_room(self, room: FakeRoom, position: float = 100.0) -> None:
        room.playbackReceived.emit(protocol.message(
            protocol.PLAYBACK, action=protocol.PLAY,
            position=position, paused=False, at_ms=room.now,
        ))

    def hopeless_tick(self, session, player) -> None:
        """Сверка, после которой плеер остаётся на месте.

        Именно так и выглядит поломка: перемотка выполняется, а позиция не
        меняется — файл дальше не читается.
        """
        session.tick()
        player.drift_to(self.STUCK)

    def stand_still_for(self, session, seconds: float) -> None:
        session._moved_at -= seconds

    def test_standing_player_stops_being_chased(self, parts):
        room, player, session = parts
        self.playing_room(room, 100.0)
        player.drift_to(self.STUCK)

        self.hopeless_tick(session, player)      # одна попытка догнать — законная
        self.stand_still_for(session, 30.0)
        player.seeks.clear()
        session._last_seek_at = 0.0
        session.tick()

        assert player.seeks == []

    def test_giving_up_is_announced_once(self, parts):
        room, player, session = parts
        self.playing_room(room, 100.0)
        player.drift_to(self.STUCK)
        seen: list[int] = []
        session.stalled.connect(lambda: seen.append(1))

        self.hopeless_tick(session, player)
        self.stand_still_for(session, 30.0)
        self.hopeless_tick(session, player)
        self.hopeless_tick(session, player)

        assert seen == [1]

    def test_moving_player_is_still_chased(self, parts):
        """Медленная сеть — не повод бросать: позиция всё-таки растёт."""
        room, player, session = parts
        self.playing_room(room, 100.0)
        player.drift_to(self.STUCK)

        self.hopeless_tick(session, player)
        self.stand_still_for(session, 30.0)
        player.drift_to(self.STUCK + 5.0)        # плеер сдвинулся
        session._last_seek_at = 0.0
        player.seeks.clear()
        session.tick()

        assert player.seeks

    def test_new_source_starts_chasing_again(self, parts):
        room, player, session = parts
        self.playing_room(room, 100.0)
        player.drift_to(self.STUCK)
        self.hopeless_tick(session, player)
        self.stand_still_for(session, 30.0)
        self.hopeless_tick(session, player)

        room.sourceReceived.emit(protocol.message(
            protocol.SOURCE, kind=protocol.SOURCE_URL,
            url="https://host.test/next.mp4", title="Следующий", revision=2,
            playback={"position": 100.0, "paused": False, "at_ms": room.now},
        ))
        player.drift_to(10.0)
        session._last_seek_at = 0.0
        player.seeks.clear()
        session.tick()

        assert player.seeks

    def test_repeated_missed_seeks_stop_discarding_the_buffer(self, parts):
        """Поток движется, но до далёкой цели не прыгает.

        Это отдельный случай от полной остановки: старый код каждые шесть
        секунд повторял seek бесконечно, хотя каждый промах уже был виден.
        """
        room, player, session = parts
        self.playing_room(room, 300.0)
        player.drift_to(20.0)
        player.seeks.clear()
        stalled = []
        session.stalled.connect(lambda: stalled.append(True))

        for position in (21.0, 22.0, 23.0, 24.0, 25.0):
            session._last_seek_at = 0.0
            session.tick()
            # Команда была принята, но источник продолжил с прежнего края.
            player.drift_to(position)

        assert len(player.seeks) <= 3
        assert stalled == [True]

    def test_unseekable_playing_stream_uses_speed_instead_of_seek(self, parts):
        room, player, session = parts
        player.drift_to(10.0)
        player.seekable = False
        self.playing_room(room, 100.0)

        session.tick()

        assert player.seeks == []
        assert player.speed > 1.0


class TestClearingTheSource:
    """Пустой источник — это «хозяин убрал ролик», а не мусор."""

    def test_the_player_is_unloaded(self, parts):
        room, player, session = parts
        room.sourceReceived.emit(protocol.message(
            protocol.SOURCE,
            kind=protocol.SOURCE_URL,
            url="https://example.com/ролик.mp4",
            playback={"position": 0.0, "paused": False, "at_ms": room.now},
        ))
        player.unloaded = 0

        room.sourceReceived.emit(protocol.message(
            protocol.SOURCE, kind=protocol.SOURCE_URL, url="", title="",
            playback={"position": 0.0, "paused": True, "at_ms": room.now},
        ))

        assert player.unloaded == 1
        assert session.source_url == ""
        assert session.source_title == ""

    def test_the_owner_hears_that_the_clip_is_gone(self, parts):
        """Владелец сеанса узнаёт об уборке пустым источником.

        По нему контроллер бросает свою загрузку убранного ролика: иначе
        она доходила до конца, открывала ролик, которого в комнате нет, и
        окно видео выскакивало поверх игры. Проверки контроллера подают это
        событие заглушкой сеанса — здесь оно сверяется с настоящим.
        """
        room, _player, session = parts
        heard: list[tuple[str, str]] = []
        session.sourceChanged.connect(lambda url, title: heard.append((url, title)))
        room.sourceReceived.emit(protocol.message(
            protocol.SOURCE, kind=protocol.SOURCE_URL,
            url="https://example.com/ролик.mp4", title="Серия 5",
            playback={"position": 0.0, "paused": True, "at_ms": room.now},
        ))

        room.sourceReceived.emit(protocol.message(
            protocol.SOURCE, kind=protocol.SOURCE_URL, url="", title="",
            playback={"position": 0.0, "paused": True, "at_ms": room.now},
        ))

        assert heard[-1] == ("", "")

    def test_a_room_without_that_clip_says_the_same(self, parts):
        """Вход в комнату без прежнего ролика — та же уборка для владельца."""
        room, _player, session = parts
        heard: list[tuple[str, str]] = []
        session.sourceChanged.connect(lambda url, title: heard.append((url, title)))
        room.sourceReceived.emit(protocol.message(
            protocol.SOURCE, kind=protocol.SOURCE_URL,
            url="https://example.com/ролик.mp4",
            playback={"position": 0.0, "paused": True, "at_ms": room.now},
        ))

        room.roomEntered.emit(protocol.message(
            protocol.ROOM, code="ABC-123", private=False, source={},
            playback={"position": 0.0, "paused": True, "at_ms": room.now},
        ))

        assert heard[-1] == ("", "")

    def test_a_room_with_another_clip_does_not_say_it_was_removed(self, parts):
        """Вернулись в комнату, а там другой ролик: это смена, а не уборка.

        Пустой источник перед новым владелец читал как «хозяин убрал ролик»:
        человек после обрыва связи видел «Ролик убрали из комнаты» и тут же
        «Комната включила ролик». Новый клиент отдаёт сразу после ROOM —
        так же, как `room_client`.
        """
        room, player, session = parts
        heard: list[tuple[str, str]] = []
        session.sourceChanged.connect(lambda url, title: heard.append((url, title)))
        asked: list[str] = []
        session.openRequested.connect(lambda url, _title: asked.append(url))
        room.sourceReceived.emit(protocol.message(
            protocol.SOURCE, kind=protocol.SOURCE_URL,
            url="https://example.com/старый.mp4", title="Серия 5",
            playback={"position": 0.0, "paused": True, "at_ms": room.now},
        ))
        heard.clear()
        player.unloaded = 0
        fresh = {"kind": protocol.SOURCE_URL, "url": "https://example.com/новый.mp4",
                 "title": "Серия 6"}
        playback = {"position": 0.0, "paused": True, "at_ms": room.now}

        room.roomEntered.emit(protocol.message(
            protocol.ROOM, code="ABC-123", private=False,
            source=fresh, playback=playback,
        ))
        room.sourceReceived.emit(protocol.message(protocol.SOURCE, **fresh, playback=playback))

        assert ("", "") not in heard
        assert heard == [(fresh["url"], "Серия 6")]
        assert asked[-1] == fresh["url"]
        assert player.unloaded >= 1, "прежний ролик остался в проигрывателе"

    def test_a_broken_address_is_still_refused(self, parts):
        """Мусор в адресе — не команда убрать: экран остаётся как был."""
        room, player, session = parts
        room.sourceReceived.emit(protocol.message(
            protocol.SOURCE,
            kind=protocol.SOURCE_URL,
            url="https://example.com/ролик.mp4",
            playback={"position": 0.0, "paused": False, "at_ms": room.now},
        ))
        player.unloaded = 0

        room.sourceReceived.emit(protocol.message(
            protocol.SOURCE, kind=protocol.SOURCE_URL, url="file:///C:/секрет.txt",
        ))

        assert player.unloaded == 0
        assert session.source_url == "https://example.com/ролик.mp4"


class TestTheSessionSeeksThroughTheRealProcess:
    """Здесь плеер настоящий, а не заглушка.

    Заглушка прошла все тесты комнаты, а у человека перемотка падала
    ``TypeError`` на каждое нажатие: у прослойки между сеансом и процессом
    не было ``exact``, появившегося у протокола. Прослойки больше нет —
    сеанс говорит с процессом напрямую, — и проверка сторожит, что процесс
    и протокол сеанса не разойдутся снова.
    """

    def test_a_host_seek_reaches_the_player_process(self, monkeypatch, settings):
        """Ключевое требование: нажатие в комнате доезжает до плеера."""
        QCoreApplication.instance() or QCoreApplication([])
        process = PlayerProcess()
        # Пропуск предъявлен, дальше идёт настоящий разбор доклада.
        process._authorised = True
        process._handle({"t": ipc.STATE, "ready": True, "seekable": True, "position": 0.0})
        sent: list[tuple[str, dict]] = []
        monkeypatch.setattr(process, "_send", lambda kind, **fields: sent.append((kind, fields)))
        session = WatchSession(FakeRoom(), process)

        assert session.host_seek(42.0) is True

        assert (ipc.SEEK, {"position": 42.0, "exact": True}) in sent


class TestScheduledPlayback:
    @staticmethod
    def _frame(*, start_ms: int, action: str = protocol.PLAY,
               paused: bool = False, intent: int = 1) -> dict:
        return protocol.message(
            protocol.PLAYBACK, action=action, position=42.0,
            paused=paused, pending=False, intent=intent,
            at_ms=start_ms, at_mono_ms=start_ms,
            start_at_mono_ms=start_ms if not paused else 0,
        )

    def test_future_play_waits_for_shared_monotonic_deadline(self, parts):
        QCoreApplication.instance() or QCoreApplication([])
        room, player, session = parts
        room.playbackReceived.emit(self._frame(start_ms=room.now + 300))

        assert player.paused
        assert any(timer.isActive() and timer.isSingleShot()
                   for timer in session.findChildren(QTimer))

        room.now += 300
        session._run_scheduled_start()
        assert not player.paused

    @pytest.mark.parametrize("action", [protocol.PAUSE, protocol.SEEK])
    def test_pause_or_seek_cancels_pending_start(self, parts, action):
        QCoreApplication.instance() or QCoreApplication([])
        room, player, session = parts
        room.playbackReceived.emit(self._frame(start_ms=room.now + 300))
        assert player.paused

        room.playbackReceived.emit(self._frame(
            start_ms=room.now, action=action, paused=True, intent=2,
        ))
        assert not any(timer.isActive() and timer.isSingleShot()
                       for timer in session.findChildren(QTimer))
        room.now += 400
        session._run_scheduled_start()
        assert player.paused

    def test_new_play_intent_replaces_old_deadline(self, parts):
        QCoreApplication.instance() or QCoreApplication([])
        room, player, session = parts
        room.playbackReceived.emit(self._frame(start_ms=room.now + 300))
        room.playbackReceived.emit(self._frame(
            start_ms=room.now + 600, intent=2,
        ))

        room.now += 300
        session._run_scheduled_start()
        assert player.paused

        room.now += 300
        session._run_scheduled_start()
        assert not player.paused

    def test_late_room_snapshot_starts_ready_player_without_wait(self, parts):
        room, player, session = parts
        session._source_url = "https://example.invalid/movie.mp4"
        room.roomEntered.emit({
            "code": "ABC-123",
            "source": {"url": session._source_url},
            "playback": self._frame(start_ms=room.now - 200),
        })

        session.tick()
        assert not player.paused

    def test_start_execution_is_reported_only_after_player_confirmation(
        self, parts, monkeypatch,
    ):
        QCoreApplication.instance() or QCoreApplication([])
        room, player, session = parts
        executions = []
        room.update_sync_execution = lambda *values: executions.append(values)
        start_at = room.now + 300
        room.playbackReceived.emit(self._frame(start_ms=start_at))
        room.now = start_at
        session._run_scheduled_start()
        assert not player.paused
        assert executions == []

        dispatched = session._start_dispatched_mono_ms
        player.play_confirmed_at_mono_ms = dispatched - 1
        session.tick()
        assert executions == []

        monkeypatch.setattr(
            ServerClock, "to_server",
            lambda _clock, local_ms: start_at + local_ms - dispatched + 10,
        )
        player.play_confirmed_at_mono_ms = dispatched + 80
        session.tick()
        session.tick()
        assert executions == [(start_at, 90, 80)]
