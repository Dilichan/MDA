"""Жизненный цикл «Вместе»: плеер создаётся и уничтожается вместе с комнатой."""

from __future__ import annotations

import time
from pathlib import Path
from types import SimpleNamespace
from typing import ClassVar

from PySide6.QtCore import QCoreApplication, QObject, Signal

from mediadl.services.cookies import CookieService
from mediadl.ui.controllers import playback_controller as playback_module
from mediadl.ui.controllers import watch_controller as controller_module
from mediadl.ui.controllers.watch_controller import WatchController
from mediadl.watch import fragmented, local_copy, protocol, track_choice
from mediadl.watch.room_client import _MembershipPhase, _RoomRequest
from mediadl.watch.session import PlaybackAnchor
from mediadl.watch.sync import expected_position


class FakeProcess(QObject):
    ready = Signal()
    crashed = Signal(bool)
    failed = Signal(str)
    volumeStep = Signal(int)
    stateChanged = Signal()
    finished = Signal()
    geometryChanged = Signal(int, int, int, int)
    fullScreenRequested = Signal()
    fullScreenLeft = Signal()
    audioDevicesChanged = Signal(list)
    # Договор повторяется целиком: без этого сигнала подключение падает, и
    # проигрыватель не поднимается вовсе.
    chaptersChanged = Signal()

    instances: ClassVar[list[FakeProcess]] = []

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self.stopped = False
        self.closing = False
        self.ready_to_play = False
        self.seekable = True
        self.paused = True
        self.position = 0.0
        self.duration = 0.0
        self.volume = 60
        self.buffering = False
        self.seeking = False
        self.cache_duration = 0.0
        self.cache_speed = 0.0
        # Куда поставили окно: это проверяет полный экран и возврат из него.
        self.geometry: tuple[int, ...] = ()
        self.auto_size = False
        self.loaded: list[str] = []
        # Источник, который процесс держит: после падения он поднимется и
        # продолжит с него же.
        self.source = ""
        self.click_through = True
        self.visible = False
        # Какие дорожки велели играть: субтитры и звук.
        self.subtitle_track: int | None = None
        self.subtitle_calls: list[int | None] = []
        self.audio_track: int | None = None
        # Главы открытого файла — как их прислал бы процесс.
        self.chapter_list: list = []
        type(self).instances.append(self)

    def chapters(self) -> list:
        return list(self.chapter_list)

    @property
    def has_source(self) -> bool:
        return bool(self.source)

    def set_subtitle_track(self, ordinal: int | None) -> None:
        self.subtitle_track = ordinal
        self.subtitle_calls.append(ordinal)

    def set_audio_track(self, ordinal: int | None) -> None:
        self.audio_track = ordinal

    def start(self):
        return not self.closing

    def resume_start(self):
        return self.start()

    def stop(self):
        self.stopped = True

    def seal_shutdown(self):
        self.closing = True

    def begin_shutdown(self):
        self.seal_shutdown()
        self.stop()

    @property
    def drained(self):
        return self.stopped

    def load(self, url, audio_url=""):
        self.loaded.append(url)
        self.source = url
        self.ready_to_play = True
        # У нового файла глав нет, пока процесс их не прислал.
        if self.chapter_list:
            self.chapter_list = []
            self.chaptersChanged.emit()

    def unload(self):
        self.ready_to_play = False
        self.source = ""
        if self.chapter_list:
            self.chapter_list = []
            self.chaptersChanged.emit()

    def set_paused(self, paused):
        self.paused = paused

    def seek(self, position, *, exact=False):
        if not self.seekable:
            return False
        self.position = position
        return True

    def set_speed(self, speed):
        pass

    def set_visible(self, value):
        # Что на самом деле видно: по этому и проверяется правило «играть
        # нечего — окна нет».
        self.visible = value

    def set_volume(self, value):
        self.volume = value

    def set_opacity(self, _value):
        pass

    def set_click_through(self, value):
        self.click_through = value

    def set_audio_device(self, device):
        self.audio_device = device

    def request_audio_devices(self):
        self.audio_devices_asked = True

    def set_geometry(self, *geometry, auto_size=False):
        # Куда поставили окно: это проверяет полный экран и возврат из него.
        self.geometry = tuple(int(value) for value in geometry)
        self.auto_size = auto_size


class InstantLooker(QObject):
    """Разбор файлов без потока: договор тот же, ожидания нет.

    Настоящий разбор идёт FFprobe в рабочем потоке, и без цикла событий
    ответ до проверки не доезжает. Дорожки задаются заранее — их у
    поддельных файлов и не бывает.
    """

    ready = Signal(list)
    progress = Signal(int, int)

    def __init__(self, tracks: dict[str, tuple] | None = None) -> None:
        super().__init__()
        # Дорожки по имени файла: субтитры и звук отдельно, как их и
        # отдаёт настоящий разбор.
        self.tracks = tracks or {}
        self.audio: dict[str, tuple] = {}
        self.asked: list[list[Path]] = []

    def look(self, paths: list[Path]) -> None:
        self.asked.append(list(paths))
        self.ready.emit(self.clips_of(paths))

    def clips_of(self, paths: list[Path]) -> list:
        return [
            track_choice.ClipTracks(
                path=path,
                audio=self.audio.get(path.name, ()),
                subtitles=self.tracks.get(path.name, ()),
            )
            for path in paths
        ]

    def drop(self) -> None:
        # Отвечает сразу, поэтому снимать ей нечего: к «Отмене» ответ уже
        # отдан. Метод есть, потому что он есть у настоящего разбора.
        pass

    def shutdown(self) -> None:
        self.drop()

    @property
    def drained(self) -> bool:
        # This fake never starts a worker or holds a resource.
        return True


class SlowLooker(InstantLooker):
    """Разбор, который отвечает, только когда проверка скажет.

    Как настоящий: ответ снятого вопроса не доходит. Заглушка, отдающая
    его после `drop()`, открыла бы окно на отменённый вопрос — и проверка
    описывала бы мир, которого нет.
    """

    def __init__(self, tracks: dict[str, tuple] | None = None) -> None:
        super().__init__(tracks)
        self.dropped = False

    def look(self, paths: list[Path]) -> None:
        self.asked.append(list(paths))
        self.dropped = False

    def answer(self) -> None:
        if not self.dropped:
            self.ready.emit(self.clips_of(self.asked[-1]))

    def drop(self) -> None:
        self.dropped = True


class FakeCopy(QObject):
    """Скачивание без сети: помнит, что просили и в каком качестве."""

    progress = Signal(float, float, float)
    ready = Signal(str, str)
    failed = Signal(str)
    stalled = Signal(float)
    playableChanged = Signal(bool)
    rangesChanged = Signal()
    complete = Signal(str, str)
    chose = Signal(int, int, float)

    instances: ClassVar[list[FakeCopy]] = []

    def __init__(self, _settings, _cookies=None, parent=None) -> None:
        super().__init__(parent)
        self.fetched: list[tuple[str, int]] = []
        self.pins: list[str | None] = []
        self.cancels = 0
        self.discards = 0
        self.releases = 0
        self.shutdowns = 0
        self.closing = False
        self.path = ""
        self._source_url = ""
        self.playable = False
        self.buffer_policy_ready = False
        self.download_map = SimpleNamespace(
            total=0,
            downloaded=0,
            speed=0,
            ranges=(),
            target=(0, 0),
            complete=False,
        )
        self.policies: list[tuple[int, float, int]] = []
        self.priorities: list[tuple[float, float, int]] = []
        self.dropped = False
        type(self).instances.append(self)

    @property
    def busy(self) -> bool:
        return bool(self.fetched) and not self.path

    @property
    def source_url(self) -> str:
        return self._source_url

    def fetch(self, url: str, pin: str | None = None) -> None:
        # Ролик на сервере комнаты — отпечаток (или пустая строка) едет
        # сюда же: такой ролик забирается напрямую и докачивается.
        if self.closing:
            return
        self.fetched.append(url)
        self._source_url = url
        self.pins.append(pin)
        self.dropped = False

    def set_buffer_policy(self, speed: int, duration: float, intent: int) -> None:
        self.policies.append((speed, duration, intent))
        self.buffer_policy_ready = speed > 0 and duration > 0

    def prioritize(self, position: float, duration: float, intent: int) -> None:
        self.priorities.append((position, duration, intent))

    def cancel(self, *, discard_partial: bool = False) -> None:
        # Как у настоящей: результат брошенной загрузки не доходит, его
        # отсекает `LocalCopy._stale_delivery`. Заглушка, отдававшая его,
        # открывала бы ролик, от которого уже отказались.
        self.cancels += 1
        self.dropped = True
        if discard_partial:
            from mediadl.watch import local_copy

            self.discards += 1
            if self.fetched:
                local_copy.forget_partial(self.fetched[-1])

    def release(self) -> None:
        self.releases += 1
        self.path = ""
        self._source_url = ""

    def discard_unshown(self, through_scope: int) -> None:
        # Keep this playback stub's cache side effect scoped like LocalCopy.
        # Actual worker timing/drain is covered with the real owner journey.
        local_copy.drop_unshown(through_scope=through_scope)

    def seal_shutdown(self) -> None:
        self.closing = True

    def begin_shutdown(self, *, defer_cleanup=False) -> None:
        self.seal_shutdown()
        if self.shutdowns:
            return
        self.shutdowns += 1
        self.cancel()
        self.release()

    def finish_shutdown(self) -> None:
        pass

    @property
    def drained(self) -> bool:
        return self.shutdowns > 0

    def shutdown(self) -> None:
        self.begin_shutdown()

    def finish(self, path: str = "C:/temp/Ролик.mp4", title: str = "Ролик") -> None:
        """Загрузка завершилась успешно. Брошенная до этого — не доходит."""
        if self.dropped:
            return
        self.path = path
        self.playable = True
        self.download_map = SimpleNamespace(
            total=1,
            downloaded=1,
            speed=0,
            ranges=((0, 1),),
            target=(0, 1),
            complete=True,
        )
        self.ready.emit(path, title)


class FakeSession(QObject):
    anchorChanged = Signal()
    clipRestarted = Signal()
    driftChanged = Signal(float)
    sourceChanged = Signal(str, str)
    openRequested = Signal(str, str)
    playbackStarted = Signal()
    stalled = Signal()
    bufferRequested = Signal(float)

    instances: ClassVar[list[FakeSession]] = []

    def __init__(self, _room, _player, parent=None) -> None:
        super().__init__(parent)
        self.player = getattr(_player, "player", _player)
        # Настоящий якорь, а не заглушка: по нему контроллер решает, ждёт
        # его комната или уже смотрит без него.
        self.anchor = PlaybackAnchor()
        # Что сейчас смотрит комната. Пусто — значит ничего, и кнопка
        # хозяина подписана «Старт», а не «Следующий».
        self.source_url = ""
        self.started = False
        self.stopped = False
        self.finished_marks = 0
        self.media_complete = False
        self.pauses = 0
        self.toggles = 0
        # Что ушло бы в комнату по нажатию: PLAY или PAUSE.
        self.controls: list[str] = []
        self.seeks: list[float] = []
        type(self).instances.append(self)

    @property
    def start_armed(self) -> bool:
        # Как у настоящей: барьер открыт и запустится сам.
        return self.anchor.pending and self.anchor.auto_resume

    @property
    def room_running(self) -> bool:
        return (self.anchor.known and not self.anchor.paused) or self.start_armed

    def room_play(self):
        self.controls.append(protocol.PLAY)

    def room_pause(self):
        self.controls.append(protocol.PAUSE)

    @property
    def room_position(self) -> float:
        # Как у настоящей: позиция якоря, у идущей комнаты — вместе с
        # прошедшим временем.
        return expected_position(
            self.anchor.position, self.anchor.at_ms, time.time() * 1000,
            paused=self.anchor.paused,
        )

    def start(self):
        self.started = True

    def stop(self):
        self.stopped = True

    def mark_finished(self):
        self.finished_marks += 1

    def set_media_complete(self, complete: bool) -> None:
        self.media_complete = complete

    def host_pause(self):
        self.pauses += 1

    def host_play(self, *, hold=False):
        self.controls.append(protocol.PLAY)
        if not hold and not self.anchor.pending:
            self.player.set_paused(False)

    def host_toggle(self):
        # Как настоящая `WatchSession.host_toggle`: решает по уже применённому
        # состоянию плеера и переключает его. Заглушка, которая только
        # считала нажатия, вела себя лучше настоящей: пауза не менялась, и
        # «Начать не дожидаясь», ставившая идущей комнате паузу, проходила.
        self.toggles += 1
        if self.player.paused:
            self.player.set_paused(False)
            self.controls.append(protocol.PLAY)
        else:
            self.player.set_paused(True)
            self.controls.append(protocol.PAUSE)

    def host_seek(self, position):
        if not self.player.seekable:
            return False
        self.seeks.append(position)
        return self.player.seek(position)


def make_controller(monkeypatch, settings):
    QCoreApplication.instance() or QCoreApplication([])
    FakeProcess.instances.clear()
    FakeSession.instances.clear()
    # Плеер, разбор ссылок и проверка libmpv переехали в общий слой —
    # подменять их надо там, где они теперь живут.
    monkeypatch.setattr(playback_module.components, "mpv_library_path", lambda: Path("mpv.dll"))
    monkeypatch.setattr(playback_module, "PlayerProcess", FakeProcess)
    monkeypatch.setattr(playback_module, "LocalCopy", FakeCopy)
    FakeCopy.instances.clear()
    monkeypatch.setattr(controller_module, "WatchSession", FakeSession)
    controller = WatchController(settings, CookieService(settings), object())
    monkeypatch.setattr(controller, "_install_hotkeys", lambda: None)
    # Разбор файлов — без потока: иначе ответ доезжает после проверки.
    controller._looker = InstantLooker()
    controller._looker.ready.connect(controller._on_clips_looked_at)
    return controller


def test_sleep_restarts_only_active_network_copy_with_same_pin(monkeypatch, settings):
    """После сна докачка того же сервера сохраняет partial и отпечаток."""
    controller = make_controller(monkeypatch, settings)
    copy = FakeCopy.instances[-1]
    monkeypatch.setattr(controller, "_pinned_server", lambda _url: "trusted-pin")
    url = "https://old.example/media/one"
    controller._start_download(url)
    assert copy.fetched == [url]
    assert copy.pins == ["trusted-pin"]

    controller.system_suspend()
    assert copy.cancels == 1
    assert copy.discards == 0
    assert controller._pending_url == url

    controller.system_resume()
    assert copy.fetched == [url, url]
    assert copy.pins == ["trusted-pin", "trusted-pin"]

    controller._stop_download()
    copy.fetched.clear()
    controller.system_resume()
    assert copy.fetched == []
    controller.shutdown()


def test_cancelled_copy_during_sleep_is_not_resurrected(monkeypatch, settings):
    controller = make_controller(monkeypatch, settings)
    copy = FakeCopy.instances[-1]
    controller._start_download("https://old.example/media/one")
    controller.system_suspend()
    controller._stop_download()

    controller.system_resume()
    assert len(copy.fetched) == 1
    assert controller._pending_url == ""
    controller.shutdown()


def test_new_source_during_sleep_replaces_old_without_starting_network(monkeypatch, settings):
    controller = make_controller(monkeypatch, settings)
    copy = FakeCopy.instances[-1]
    old_url = "https://old.example/media/one"
    new_url = "https://old.example/media/two"
    controller._start_download(old_url)
    controller.system_suspend()

    controller._start_download(new_url)
    assert copy.fetched == [old_url], "во сне нельзя открыть новый сетевой worker"

    controller.system_resume()
    assert copy.fetched == [old_url, new_url]
    assert controller._pending_url == new_url
    controller.shutdown()


def test_create_does_not_start_player_before_server_accepts_room(monkeypatch, settings):
    controller = make_controller(monkeypatch, settings)
    monkeypatch.setattr(controller, "connectToServer", lambda: None)

    controller.createRoom()

    assert FakeProcess.instances == []
    controller.shutdown()


def test_reconnecting_room_blocks_desktop_create_and_join(monkeypatch, settings):
    controller = make_controller(monkeypatch, settings)
    controller._room._room_code = "ACD-34F"
    controller._room._membership.phase = _MembershipPhase.RECOVERING
    controller._room._membership.request = _RoomRequest(protocol.JOIN_ROOM, controller._room.room_code)
    calls: list[tuple] = []
    notices: list[tuple[str, str]] = []
    monkeypatch.setattr(controller, "connectToServer", lambda: calls.append(("connect",)))
    monkeypatch.setattr(controller, "selectServer", lambda server: calls.append(("select", server)))
    controller.notice.connect(lambda message, level: notices.append((message, level)))
    try:
        assert controller.inRoom is False
        assert controller.roomReserved is True

        assert controller.createRoom() is False
        controller.joinRoom("ACD-34G")
        controller.joinPublicRoom("other", "ACD-34G")

        assert calls == []
        assert controller._room.room_code == "ACD-34F"
        assert controller._room._membership.request.action == protocol.JOIN_ROOM
        assert len(notices) == 2
        assert all(level == "warning" for _message, level in notices)
    finally:
        controller.shutdown()


def test_leave_then_join_creates_a_fresh_working_session(monkeypatch, settings):
    controller = make_controller(monkeypatch, settings)

    assert controller._ensure_ready()
    first_process = FakeProcess.instances[-1]
    first_session = FakeSession.instances[-1]

    controller._stop_session()
    assert first_process.stopped
    assert first_session.stopped
    assert controller._player is None
    assert controller._session is None

    assert controller._ensure_ready()
    assert FakeProcess.instances[-1] is not first_process
    assert FakeSession.instances[-1] is not first_session
    assert FakeSession.instances[-1].started
    controller.shutdown()


def test_shutdown_takes_the_copies_off_the_disk(monkeypatch, settings):
    """Ключевое требование: копии живут до конца сеанса, а не до диска.

    Скачанный ролик остаётся готовым, пока приложение работает: тот же
    ролик включают заново. Но пережить закрытие он не должен — это до
    гигабайта в чужом временном каталоге на неделю вперёд.
    """
    controller = make_controller(monkeypatch, settings)
    assert controller._ensure_ready()

    controller.shutdown()

    assert FakeCopy.instances[-1].shutdowns == 1


def test_finished_clip_stops_the_session_and_pauses_the_room(monkeypatch, settings):
    """Иначе сеанс тянул ролик обратно и играл его при спрятанном окне."""
    controller = make_controller(monkeypatch, settings)
    assert controller._ensure_ready()
    session = FakeSession.instances[-1]
    monkeypatch.setattr(type(controller._room), "is_host", property(lambda _self: True))

    controller._on_playback_finished()

    assert session.finished_marks == 1
    assert session.pauses == 1
    assert not controller.overlayVisible
    controller.shutdown()


def test_finished_clip_switches_to_the_next_one_instead_of_pausing(monkeypatch, settings):
    controller = make_controller(monkeypatch, settings)
    assert controller._ensure_ready()
    session = FakeSession.instances[-1]
    monkeypatch.setattr(type(controller._room), "is_host", property(lambda _self: True))
    controller._queue = [{"id": "aa", "state": "ready", "kind": "link"}]
    advanced: list[int] = []
    monkeypatch.setattr(controller._room, "play_next", lambda: advanced.append(1))

    controller._on_playback_finished()

    assert session.finished_marks == 1
    assert advanced == [1]
    assert session.pauses == 0
    controller.shutdown()


def test_link_actions_report_acceptance_to_qml(monkeypatch, settings):
    """Поле ссылки очищается только когда действие действительно принято."""
    controller = make_controller(monkeypatch, settings)
    room_type = type(controller._room)
    monkeypatch.setattr(room_type, "connected", property(lambda _self: True))
    monkeypatch.setattr(room_type, "room_code", property(lambda _self: "ABC-123"))
    monkeypatch.setattr(room_type, "in_room", property(lambda _self: True))
    monkeypatch.setattr(room_type, "is_host", property(lambda _self: True))
    assert controller._ensure_ready()

    set_sources: list[str] = []
    queued: list[str] = []
    monkeypatch.setattr(
        controller._session,
        "host_set_source",
        lambda url, _title: set_sources.append(url),
        raising=False,
    )
    monkeypatch.setattr(controller._room, "queue_add_link", queued.append)

    assert controller.setSource("не ссылка") is False
    assert controller.queueLink("не ссылка") is False
    assert set_sources == []
    assert queued == []

    assert controller.setSource("https://youtu.be/source") is True
    assert controller.queueLink("https://youtu.be/queue") is True
    assert set_sources == ["https://youtu.be/source"]
    assert queued == ["https://youtu.be/queue"]
    controller.shutdown()


def test_live_or_unseekable_source_ignores_timeline_commands(monkeypatch, settings):
    controller = make_controller(monkeypatch, settings)
    room_type = type(controller._room)
    monkeypatch.setattr(room_type, "connected", property(lambda _self: True))
    monkeypatch.setattr(room_type, "room_code", property(lambda _self: "ABC-123"))
    monkeypatch.setattr(room_type, "in_room", property(lambda _self: True))
    monkeypatch.setattr(room_type, "is_host", property(lambda _self: True))
    assert controller._ensure_ready()
    process = FakeProcess.instances[-1]
    session = FakeSession.instances[-1]
    process.ready_to_play = True
    process.seekable = False

    controller.seekTo(45)

    assert session.seeks == []
    assert process.position == 0

    process.seekable = True
    controller.seekTo(45)

    assert session.seeks == [45]
    assert process.position == 45
    controller.shutdown()


def test_welcome_before_room_rejects_actions_and_preserves_link_input(
    monkeypatch, settings
):
    """Старый room_code после reconnect ещё не означает подтверждённый вход."""
    controller = make_controller(monkeypatch, settings)
    room_type = type(controller._room)
    monkeypatch.setattr(room_type, "connected", property(lambda _self: True))
    monkeypatch.setattr(room_type, "room_code", property(lambda _self: "ABC-123"))
    monkeypatch.setattr(room_type, "in_room", property(lambda _self: False))
    monkeypatch.setattr(room_type, "is_host", property(lambda _self: True))
    assert controller._ensure_ready()
    process = FakeProcess.instances[-1]
    session = FakeSession.instances[-1]
    process.ready_to_play = True

    set_sources: list[str] = []
    queued: list[str] = []
    toggles: list[bool] = []
    monkeypatch.setattr(
        session,
        "host_set_source",
        lambda url, _title: set_sources.append(url),
        raising=False,
    )
    monkeypatch.setattr(session, "host_toggle", lambda: toggles.append(True), raising=False)
    monkeypatch.setattr(controller._room, "queue_add_link", queued.append)

    # False — контракт с QML: поле очищается только после принятой команды.
    assert controller.setSource("https://youtu.be/source") is False
    assert controller.queueLink("https://youtu.be/queue") is False
    controller.togglePlayback()
    controller.seekTo(45)

    assert set_sources == []
    assert queued == []
    assert toggles == []
    assert session.seeks == []
    assert process.position == 0
    controller.shutdown()


def test_transient_disconnect_does_not_cancel_personal_video(monkeypatch, settings):
    controller = make_controller(monkeypatch, settings)
    cancelled: list[bool] = []
    monkeypatch.setattr(controller._uploads, "cancel_all", lambda: cancelled.append(True))
    monkeypatch.setattr(type(controller._room), "connected", property(lambda _self: False))

    controller._on_connection()

    assert cancelled == []
    controller.shutdown()


def test_explicit_leave_still_cancels_personal_video(monkeypatch, settings):
    controller = make_controller(monkeypatch, settings)
    cancelled: list[bool] = []
    monkeypatch.setattr(controller._uploads, "cancel_all", lambda: cancelled.append(True))
    monkeypatch.setattr(controller._room, "leave_room", lambda: None)

    controller.leaveRoom()

    assert cancelled == [True]
    controller.shutdown()


class TestWaitingForEveryone:
    """Ролик смотрят с диска, поэтому комната ждёт, пока все его скачают."""

    def members(self, *states) -> list[dict]:
        """Участники, какими их шлёт сервер с открытым барьером: ждёт неготовых."""
        return [
            {"id": f"p{index}", "name": name, "host": index == 0,
             "download": state, "downloadShare": share, "canControl": index == 0,
             "awaited": state in {protocol.DOWNLOAD_IDLE, protocol.DOWNLOAD_RUNNING}}
            for index, (name, state, share) in enumerate(states)
        ]

    def test_nobody_left_to_wait_for(self, monkeypatch, settings):
        controller = make_controller(monkeypatch, settings)
        controller._on_members(self.members(
            ("Аня", protocol.DOWNLOAD_READY, 1.0),
            ("Боря", protocol.DOWNLOAD_READY, 1.0),
        ))

        assert controller.everyoneReady
        assert controller.waitText == ""
        controller.shutdown()

    def playing(self, controller) -> None:
        """Ждут только тех, кто качает нынешний ролик комнаты."""
        assert controller._ensure_ready()
        controller._session.source_url = "https://example.com/идёт"
        controller._on_session_source("https://example.com/идёт", "Ролик")

    def test_slowest_share_is_shown_with_the_name(self, monkeypatch, settings):
        controller = make_controller(monkeypatch, settings)
        self.playing(controller)
        controller._on_members(self.members(
            ("Аня", protocol.DOWNLOAD_READY, 1.0),
            ("Боря", protocol.DOWNLOAD_RUNNING, 0.37),
        ))

        assert not controller.everyoneReady
        assert controller.waitingNames == ["Боря"]
        assert "Боря" in controller.waitText and "37" in controller.waitText
        controller.shutdown()

    def test_many_waiting_are_counted_not_listed(self, monkeypatch, settings):
        controller = make_controller(monkeypatch, settings)
        self.playing(controller)
        controller._on_members(self.members(
            ("Аня", protocol.DOWNLOAD_RUNNING, 0.1),
            ("Боря", protocol.DOWNLOAD_RUNNING, 0.2),
            ("Вера", protocol.DOWNLOAD_RUNNING, 0.3),
            ("Гена", protocol.DOWNLOAD_RUNNING, 0.4),
        ))

        assert "4" in controller.waitText
        controller.shutdown()

    def test_room_clip_is_downloaded_not_streamed(self, monkeypatch, settings):
        controller = make_controller(monkeypatch, settings)
        assert controller._ensure_ready()

        controller._on_open_requested("https://youtu.be/abc", "Ролик")

        assert FakeCopy.instances[-1].fetched == ["https://youtu.be/abc"]
        controller.shutdown()

    def test_next_clip_reports_running_right_after_ready(self, monkeypatch, settings):
        """Пауза после недавнего «готов» не должна глотать доклад о новой загрузке."""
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

        controller._on_open_requested("https://youtu.be/one", "Первый")
        FakeCopy.instances[-1].finish()
        controller._on_open_requested("https://youtu.be/two", "Второй")

        assert (protocol.DOWNLOAD_READY, 1.0) in sent
        assert sent[-1] == (protocol.DOWNLOAD_RUNNING, 0.0)
        controller.shutdown()

    def test_ready_copy_opens_the_player(self, monkeypatch, settings):
        controller = make_controller(monkeypatch, settings)
        assert controller._ensure_ready()
        controller._on_open_requested("https://youtu.be/abc", "Ролик")

        FakeCopy.instances[-1].finish("C:/temp/Ролик.mp4", "Ролик")

        assert FakeProcess.instances[-1].loaded[-1] == "C:/temp/Ролик.mp4"
        controller.shutdown()


class TestSeekRights:
    def test_host_may_always_seek(self, monkeypatch, settings):
        controller = make_controller(monkeypatch, settings)
        monkeypatch.setattr(type(controller._room), "is_host", property(lambda _self: True))

        assert controller.canControl
        controller.shutdown()

    def test_guest_may_seek_only_when_granted(self, monkeypatch, settings):
        controller = make_controller(monkeypatch, settings)
        monkeypatch.setattr(type(controller._room), "is_host", property(lambda _self: False))
        monkeypatch.setattr(type(controller._room), "peer_id", property(lambda _self: "p1"))

        controller._on_members([
            {"id": "p1", "name": "Боря", "host": False,
             "download": protocol.DOWNLOAD_READY, "downloadShare": 1.0, "canControl": False},
        ])
        assert not controller.canControl

        controller._on_members([
            {"id": "p1", "name": "Боря", "host": False,
             "download": protocol.DOWNLOAD_READY, "downloadShare": 1.0, "canControl": True},
        ])
        assert controller.canControl
        controller.shutdown()

    def test_granted_guest_can_actually_seek(self, monkeypatch, settings):
        """Право без действия — мёртвая галочка: команда гостя должна уходить."""
        controller = make_controller(monkeypatch, settings)
        room_type = type(controller._room)
        monkeypatch.setattr(room_type, "connected", property(lambda _self: True))
        monkeypatch.setattr(room_type, "room_code", property(lambda _self: "ABC-123"))
        monkeypatch.setattr(room_type, "in_room", property(lambda _self: True))
        monkeypatch.setattr(room_type, "is_host", property(lambda _self: False))
        monkeypatch.setattr(room_type, "peer_id", property(lambda _self: "p1"))
        assert controller._ensure_ready()
        FakeProcess.instances[-1].ready_to_play = True
        session = FakeSession.instances[-1]

        def me(can_control: bool) -> list[dict]:
            return [{"id": "p1", "name": "Боря", "host": False,
                     "download": protocol.DOWNLOAD_READY, "downloadShare": 1.0,
                     "canControl": can_control}]

        controller._on_members(me(False))
        controller.seekTo(30)
        assert session.seeks == []

        controller._on_members(me(True))
        controller.seekTo(30)
        assert session.seeks == [30]
        controller.shutdown()

    def test_only_host_hands_the_right_out(self, monkeypatch, settings):
        controller = make_controller(monkeypatch, settings)
        sent: list[tuple[str, bool]] = []
        monkeypatch.setattr(
            controller._room, "set_control_right",
            lambda peer, allowed: sent.append((peer, allowed)),
        )
        monkeypatch.setattr(type(controller._room), "connected", property(lambda _self: True))

        monkeypatch.setattr(type(controller._room), "is_host", property(lambda _self: False))
        controller.grantControl("p1", True)
        assert sent == []

        monkeypatch.setattr(type(controller._room), "is_host", property(lambda _self: True))
        controller.grantControl("p1", True)
        assert sent == [("p1", True)]
        controller.shutdown()


class TestPlayShowsTheHiddenWindowInTheRoom:
    """В комнате «Играть» возвращает спрятанное окно так же, как в «Плеере».

    Правило общее на оба экрана и на горячую клавишу. Принятый сервером
    запуск от другого участника тоже возвращает картинку вместе со звуком.
    """

    def hidden_in_room(self, monkeypatch, settings):
        controller = make_controller(monkeypatch, settings)
        room_type = type(controller._room)
        monkeypatch.setattr(room_type, "connected", property(lambda _self: True))
        monkeypatch.setattr(room_type, "in_room", property(lambda _self: True))
        monkeypatch.setattr(room_type, "is_host", property(lambda _self: True))
        assert controller._ensure_ready()
        process = FakeProcess.instances[-1]
        session = FakeSession.instances[-1]
        process.ready_to_play = True
        controller.toggleOverlay()                 # окно было видно…
        assert controller.overlayVisible
        controller.toggleOverlay()                 # …и человек его спрятал
        assert not controller.overlayVisible
        return controller, process, session

    def test_room_play_button_brings_the_window_back(self, monkeypatch, settings):
        """Ключевое требование: «Играть» в комнате — окно снова видно."""
        controller, process, session = self.hidden_in_room(monkeypatch, settings)
        process.paused = True

        controller.togglePlayback()

        assert session.toggles == 1, "команда комнате обязана уйти"
        assert controller.overlayVisible
        assert process.visible
        controller.shutdown()

    def test_room_pause_does_not_bring_the_window_back(self, monkeypatch, settings):
        controller, process, session = self.hidden_in_room(monkeypatch, settings)
        process.paused = False

        controller.togglePlayback()

        assert session.toggles == 1
        assert not controller.overlayVisible
        controller.shutdown()

    def test_another_members_play_brings_the_window_back(
        self, monkeypatch, settings
    ):
        """Управляющий комнатой запустил ролик — его должны увидеть все."""
        controller, process, session = self.hidden_in_room(monkeypatch, settings)

        session.playbackStarted.emit()

        assert controller.overlayVisible
        assert process.visible
        controller.shutdown()

    def test_room_sync_does_not_reopen_a_window_hidden_during_playback(
        self, monkeypatch, settings
    ):
        """Обычная сверка состояния не является новой командой «Играть»."""
        controller, process, session = self.hidden_in_room(monkeypatch, settings)
        process.paused = False

        session.driftChanged.emit(0.1)

        assert not controller.overlayVisible
        assert not process.visible
        controller.shutdown()

    def test_a_refused_press_does_not_show_the_window(self, monkeypatch, settings):
        """Нет права управлять — нет и окна: нажатие ничего не сделало."""
        controller, process, session = self.hidden_in_room(monkeypatch, settings)
        monkeypatch.setattr(type(controller._room), "is_host", property(lambda _self: False))
        monkeypatch.setattr(type(controller), "canControl", property(lambda _self: False))
        process.paused = True

        controller.togglePlayback()

        assert session.toggles == 0
        assert not controller.overlayVisible
        controller.shutdown()

    def test_a_paused_room_clip_is_hidden_after_the_timeout(
        self, monkeypatch, settings
    ):
        controller, process, _session = self.hidden_in_room(monkeypatch, settings)
        controller.toggleOverlay()
        process.paused = True
        process.stateChanged.emit()

        assert controller._pause_hide.isActive()
        controller._auto_hide_paused_overlay()

        assert not controller.overlayVisible
        assert not process.visible
        controller.shutdown()


def test_room_folder_leaves_the_dropped_clip_behind(monkeypatch, settings, tmp_path, qtbot):
    """В очередь комнаты уходит то, что осталось в окне дорожек.

    Окно одно на оба экрана, и правило у него одно: убранный ролик никуда
    не едет — ни в плейлист, ни в очередь, где его увидели бы все.
    """
    from mediadl.watch.playlist import AudioTrack

    controller = make_controller(monkeypatch, settings)
    monkeypatch.setattr(controller, "_in_room", lambda _what: True)
    queued: list[list[Path]] = []
    # Как настоящая очередь: отвечает, сколько взяла.
    monkeypatch.setattr(controller._uploads, "add_folder",
                        lambda files: queued.append(list(files)) or len(files))
    said: list[str] = []
    controller.notice.connect(lambda text, _kind: said.append(text))
    for number in (1, 2, 3):
        (tmp_path / f"Серия {number}.mkv").write_bytes(b"video")
    two = tuple(AudioTrack(ordinal=index, language="rus", title=f"Озвучка {index}")
                for index in range(2))
    controller._looker.audio = {f"Серия {n}.mkv": two for n in (1, 2, 3)}

    controller.uploadFolder(tmp_path.as_uri())
    qtbot.waitUntil(lambda: controller._folder_jobs._active is None, timeout=5000)
    assert len(controller.trackClips) == 3, "окно обязано показать все три серии"
    controller.keepTrackClip(1, False)
    controller.chooseTracks([0, 0, 0], [-1, -1, -1])

    assert [[path.name for path in batch] for batch in queued] == [
        ["Серия 1.mkv", "Серия 3.mkv"]
    ]
    assert "Из папки в очередь: 2" in said, "в сообщении число без убранного"
    controller.shutdown()


class TestStartingARoomThatWaits:
    """Запуск комнаты, пока кто-то ещё качает.

    «Ждём всех» — правило запуска. Разметка гасит кнопку «Играть», но
    горячая клавиша шла мимо разметки и запускала комнату, пока участник
    ещё качает. А «Начать не дожидаясь» была переключателем: у комнаты,
    которая уже смотрит, она ставила всем паузу.
    """

    def waiting_for_borya(self, monkeypatch, settings, *, playing: bool):
        controller = make_controller(monkeypatch, settings)
        room_type = type(controller._room)
        monkeypatch.setattr(room_type, "connected", property(lambda _self: True))
        monkeypatch.setattr(room_type, "in_room", property(lambda _self: True))
        monkeypatch.setattr(room_type, "is_host", property(lambda _self: True))
        assert controller._ensure_ready()
        process = FakeProcess.instances[-1]
        session = FakeSession.instances[-1]
        process.ready_to_play = True
        process.source = "C:/x.mp4"
        session.source_url = "https://example.com/room/clip.mp4"
        session.anchor.pending = True
        process.paused = not playing
        released: list[bool] = []
        monkeypatch.setattr(
            controller._room, "buffer_override", lambda _intent, **_kwargs: released.append(True) or True
        )
        self.released = released
        controller._room._peer_id = "host"
        controller._on_members([
            {"id": "host", "name": "Хозяин", "host": True,
             "download": protocol.DOWNLOAD_READY, "awaited": False, "canStartAnyway": True},
            {"id": "p2", "name": "Боря", "download": protocol.DOWNLOAD_RUNNING,
             "downloadShare": 0.3, "awaited": True},
        ])
        assert not controller.everyoneReady, "комната обязана ждать Борю"
        return controller, process, session

    def test_start_anyway_does_not_pause_a_room_that_is_watching(
        self, monkeypatch, settings
    ):
        """Ключевое требование: «Начать» не ставит паузу идущей комнате."""
        controller, process, session = self.waiting_for_borya(
            monkeypatch, settings, playing=True
        )

        controller.startAnyway()

        assert session.controls == [], "идущей комнате поставили паузу"
        assert not process.paused
        assert self.released == [True], "серверу не сказали «не ждать»"
        controller.shutdown()

    def test_start_anyway_starts_a_room_that_waits(self, monkeypatch, settings):
        controller, _process, session = self.waiting_for_borya(
            monkeypatch, settings, playing=False
        )

        controller.startAnyway()

        assert session.controls == []
        assert self.released == [True], "единый запрос общего старта не отправлен"
        controller.shutdown()

    def test_start_anyway_keeps_controls_enabled_when_the_download_moves(
        self, monkeypatch, settings
    ):
        """Новый процент от отставшего не возвращает ожидание после старта.

        Сервер пропустил Борю — и продолжает качать он дальше. Ждать или
        нет, решает поле сервера, а не то, что Боря всё ещё качает.
        """
        controller, _process, _session = self.waiting_for_borya(
            monkeypatch, settings, playing=False
        )

        controller.startAnyway()
        controller._on_members([
            {"id": "host", "name": "Хозяин", "host": True,
             "download": protocol.DOWNLOAD_READY, "awaited": False},
            {"id": "p2", "name": "Боря", "download": protocol.DOWNLOAD_RUNNING,
             "downloadShare": 0.31, "awaited": False},
        ])

        assert controller.everyoneReady, "кнопка управления снова заблокировалась"
        controller.shutdown()

    def test_hotkey_arms_play_without_bypassing_the_buffer_barrier(self, monkeypatch, settings):
        """«Играть» запоминается сервером, свой плеер ждёт общего запуска."""
        controller, _process, session = self.waiting_for_borya(
            monkeypatch, settings, playing=False
        )
        said: list[str] = []
        controller.notice.connect(lambda text, _kind: said.append(text))

        controller._on_hotkey(playback_module.ACTION_TOGGLE)

        assert session.controls == [protocol.PLAY]
        assert session.player.paused, "локальный плеер обошёл барьер"
        assert not controller.overlayVisible, "окно показали без запуска"
        assert said and said[-1] == controller.waitText, (
            "отказ обязан сказать те же слова, что стоят на экране"
        )
        controller.shutdown()

    def test_play_waits_for_someone_who_came_while_the_room_stood(
        self, monkeypatch, settings
    ):
        """Ключевое требование: пришедший на паузу не пропускается запуском.

        Барьера нет: Боря пришёл, пока комната стояла. Свой плеер хозяина
        не должен начать один — сервер запустит всех, когда у Бори будет окно.
        """
        controller, _process, session = self.waiting_for_borya(
            monkeypatch, settings, playing=False
        )
        session.anchor.pending = False

        controller._on_hotkey(playback_module.ACTION_TOGGLE)

        assert session.controls == [protocol.PLAY]
        assert session.player.paused, "хозяин начал один, пока Боря качает"
        controller.shutdown()

    def test_pausing_is_still_allowed_while_the_room_waits(self, monkeypatch, settings):
        """Ждать — правило запуска, а не остановки: пауза всегда безопасна."""
        controller, _process, session = self.waiting_for_borya(
            monkeypatch, settings, playing=True
        )

        controller._on_hotkey(playback_module.ACTION_TOGGLE)

        assert session.controls == [protocol.PAUSE]
        controller.shutdown()


def test_room_folder_refused_by_the_queue_is_not_reported_as_added(
    monkeypatch, settings, tmp_path
):
    """Очередь отказала — сообщения об успехе нет.

    Отказ «Дождитесь, пока предыдущий ролик встанет в очередь» тут же
    сопровождался «Из папки в очередь: 3»: число бралось от папки, а не от
    того, что очередь взяла.
    """
    controller = make_controller(monkeypatch, settings)
    monkeypatch.setattr(controller, "_in_room", lambda _what: True)
    # Как настоящая очередь при отказе: ничего не взяла, объяснила сама.
    monkeypatch.setattr(controller._uploads, "add_folder", lambda _files: 0)
    said: list[str] = []
    controller.notice.connect(lambda text, _kind: said.append(text))
    (tmp_path / "Серия 1.mkv").write_bytes(b"video")

    controller.uploadFolder(tmp_path.as_uri())

    assert not any(text.startswith("Из папки в очередь") for text in said), said
    controller.shutdown()


def test_room_drift_is_written_with_a_comma(monkeypatch, settings):
    """Расхождение с комнатой — с запятой, по правилу `utils/formatting`."""
    controller = make_controller(monkeypatch, settings)
    room_type = type(controller._room)
    monkeypatch.setattr(room_type, "connected", property(lambda _self: True))
    monkeypatch.setattr(room_type, "in_room", property(lambda _self: True))
    assert controller._ensure_ready()
    session = FakeSession.instances[-1]
    # Расхождение бывает только у ролика, который смотрят.
    session.source_url = "https://example.com/ролик.mp4"
    session.anchor.known = True

    session.driftChanged.emit(0.43)

    assert controller.driftText == "расхождение +0,4 с"
    controller.shutdown()


class TestTheRoomTakesTheClipAway:
    """Хозяин убрал ролик, пока мы его качали.

    Загрузка шла дальше, а по окончании открывала убранный ролик: окно
    видео выскакивало поверх игры, название возвращалось на страницу, и
    человек смотрел то, чего в комнате уже нет.
    """

    URL = "https://youtu.be/abc"

    def downloading(self, monkeypatch, settings):
        controller = make_controller(monkeypatch, settings)
        assert controller._ensure_ready()
        session = FakeSession.instances[-1]
        # В том же порядке, что у настоящего сеанса: сначала «открой»,
        # потом «вот что смотрим».
        session.openRequested.emit(self.URL, "Серия 5")
        session.sourceChanged.emit(self.URL, "Серия 5")
        return controller, session, FakeCopy.instances[-1]

    def test_the_removed_clip_does_not_open(self, monkeypatch, settings):
        """Ключевое требование: загрузка кончилась — окно не выскочило."""
        controller, session, copy = self.downloading(monkeypatch, settings)

        # Так настоящий сеанс сообщает, что хозяин убрал ролик.
        session.sourceChanged.emit("", "")
        copy.finish("C:/temp/Серия 5.mp4", "Серия 5")

        assert FakeProcess.instances[-1].loaded == []
        assert not controller.overlayVisible
        assert controller.sourceTitle == ""
        controller.shutdown()

    def test_the_unfinished_bytes_go_too(self, monkeypatch, settings):
        """Недокачанное убранного ролика не лежит на диске до следующего."""
        from mediadl.watch import local_copy

        controller, session, _copy = self.downloading(monkeypatch, settings)
        folder = local_copy.partial_dir(self.URL)
        folder.mkdir(parents=True)
        (folder / "Серия 5.mp4.part").write_bytes(b"x" * 10)

        session.sourceChanged.emit("", "")

        assert not folder.exists()
        controller.shutdown()

    def test_the_download_stops_at_once(self, monkeypatch, settings):
        """Качать убранное незачем: минуты сети и место на диске."""
        controller, session, copy = self.downloading(monkeypatch, settings)

        session.sourceChanged.emit("", "")

        assert copy.cancels >= 1
        assert not controller.downloading
        controller.shutdown()

    def test_leaving_the_room_stops_and_forgets_a_partial_download(
        self, monkeypatch, settings
    ):
        """После leave этой комнате больше не принадлежит ни один байт."""
        from mediadl.watch import local_copy

        controller, _session, copy = self.downloading(monkeypatch, settings)
        folder = local_copy.partial_dir(self.URL)
        folder.mkdir(parents=True)
        (folder / "Серия 5.mp4.part").write_bytes(b"x" * 10)

        controller._stop_session()

        assert copy.cancels >= 1
        assert not controller.downloading
        assert not folder.exists()
        controller.shutdown()

    def test_a_failure_about_the_removed_clip_is_forgotten(self, monkeypatch, settings):
        """«Попробовать снова» не должна качать ролик, которого в комнате нет."""
        controller, session, copy = self.downloading(monkeypatch, settings)
        copy.failed.emit("Видеохостинг отказался выдать дорожки")

        session.sourceChanged.emit("", "")

        assert not controller.downloadFailed
        controller.shutdown()

    def test_the_person_is_told_why_the_download_vanished(self, monkeypatch, settings):
        """Полоса загрузки пропала — человек должен знать почему."""
        controller, session, _copy = self.downloading(monkeypatch, settings)
        said: list[str] = []
        controller.notice.connect(lambda text, _kind: said.append(text))

        session.sourceChanged.emit("", "")

        assert said == ["Ролик убрали из комнаты — загрузку остановили"]
        controller.shutdown()

    def test_nothing_is_said_when_nothing_was_downloading(self, monkeypatch, settings):
        """Ролик уже скачан и смотрится — останавливать нечего, и слов нет."""
        controller, session, copy = self.downloading(monkeypatch, settings)
        copy.finish("C:/temp/Серия 5.mp4", "Серия 5")
        said: list[str] = []
        controller.notice.connect(lambda text, _kind: said.append(text))

        session.sourceChanged.emit("", "")

        assert said == []
        controller.shutdown()

    def test_the_host_hears_about_it_once(self, monkeypatch, settings):
        """Хозяин убрал сам и уже услышал «Ролик убран» — второго не нужно."""
        controller, session, _copy = self.downloading(monkeypatch, settings)
        monkeypatch.setattr(type(controller._room), "is_host", property(lambda _self: True))
        said: list[str] = []
        controller.notice.connect(lambda text, _kind: said.append(text))

        session.sourceChanged.emit("", "")

        assert said == []
        assert not controller.downloading
        controller.shutdown()


class TestTheDriftLineGoesWithTheClip:
    """Расхождение — про ролик, который смотрят. Нет ролика — нет и строки.

    С тех пор как «Что смотрим» держит место и без ролика, под «Пока ничего
    не смотрим» оставалось «расхождение +0,4 с» от убранного ролика — до
    следующего. После выхода из комнаты строка и вовсе застывала: число
    обнулялось без сигнала, и разметка показывала прежнее.
    """

    def watching(self, monkeypatch, settings):
        controller = make_controller(monkeypatch, settings)
        room_type = type(controller._room)
        monkeypatch.setattr(room_type, "connected", property(lambda _self: True))
        monkeypatch.setattr(room_type, "in_room", property(lambda _self: True))
        assert controller._ensure_ready()
        session = FakeSession.instances[-1]
        session.source_url = "https://example.com/ролик.mp4"
        session.anchor.known = True
        session.driftChanged.emit(0.43)
        assert controller.driftText == "расхождение +0,4 с"
        return controller, session

    def test_the_line_goes_when_the_clip_is_removed(self, monkeypatch, settings):
        """Ключевое требование: убрали ролик — строки расхождения нет."""
        controller, session = self.watching(monkeypatch, settings)
        told: list[bool] = []
        controller.driftChanged.connect(lambda: told.append(True))

        # Как настоящий сеанс: сначала забывает источник, потом сообщает.
        session.source_url = ""
        session.sourceChanged.emit("", "")

        assert controller.driftText == ""
        assert told, "разметка не узнала, что строки больше нет"
        controller.shutdown()

    def test_the_line_goes_when_leaving_the_room(self, monkeypatch, settings):
        controller, _session = self.watching(monkeypatch, settings)
        told: list[bool] = []
        controller.driftChanged.connect(lambda: told.append(True))

        controller._stop_session()

        assert controller.driftText == ""
        assert told, "строка застыла на прежнем расхождении"
        controller.shutdown()


class TestFragmentReadinessRaces:
    URL = "https://example.com/media/room/fragmented.mp4"

    @staticmethod
    def reporting_controller(monkeypatch, settings):
        controller = make_controller(monkeypatch, settings)
        room_type = type(controller._room)
        monkeypatch.setattr(room_type, "connected", property(lambda _self: True))
        monkeypatch.setattr(room_type, "in_room", property(lambda _self: True))
        monkeypatch.setattr(room_type, "peer_id", property(lambda _self: "me"))
        sent: list[tuple[str, float, dict]] = []
        monkeypatch.setattr(
            controller._room,
            "report_download",
            lambda state, share=-1.0, **details: sent.append((state, share, details)),
        )
        assert controller._ensure_ready()
        controller._session.anchor.intent = 7
        controller._on_open_requested(TestFragmentReadinessRaces.URL, "Фильм")
        sent.clear()
        copy = FakeCopy.instances[-1]
        copy.download_map = SimpleNamespace(
            total=1_000,
            downloaded=200,
            speed=100,
            ranges=((0, 200),),
            target=(0, 200),
            complete=False,
        )
        copy.playable = True
        return controller, copy, sent

    def test_playable_is_not_reported_before_duration_is_known(self, monkeypatch, settings):
        controller, copy, sent = self.reporting_controller(monkeypatch, settings)
        controller._player.duration = 0.0
        controller._on_members(
            [
                {"id": "me", "download": protocol.DOWNLOAD_RUNNING, "awaited": True,
                 "downloadSpeed": 100},
                {"id": "peer", "download": protocol.DOWNLOAD_RUNNING, "awaited": True,
                 "downloadSpeed": 100},
            ]
        )

        controller._on_copy_playable(True)

        assert all(state != protocol.DOWNLOAD_PLAYABLE for state, _share, _details in sent)
        assert copy.policies[-1] == (100, 0.0, 7)
        controller.shutdown()

    def test_playable_is_not_reported_until_every_active_peer_has_a_speed(
        self, monkeypatch, settings
    ):
        controller, copy, sent = self.reporting_controller(monkeypatch, settings)
        controller._player.duration = 100.0
        controller._on_members(
            [
                {"id": "me", "download": protocol.DOWNLOAD_RUNNING, "awaited": True,
                 "downloadSpeed": 100},
                {"id": "peer", "download": protocol.DOWNLOAD_RUNNING, "awaited": True,
                 "downloadSpeed": 0},
            ]
        )

        controller._on_copy_playable(True)

        assert all(state != protocol.DOWNLOAD_PLAYABLE for state, _share, _details in sent)
        assert copy.policies[-1] == (0, 100.0, 7)
        controller.shutdown()

    def test_playable_report_uses_frozen_policy_and_current_intent(self, monkeypatch, settings):
        controller, copy, sent = self.reporting_controller(monkeypatch, settings)
        controller._player.duration = 100.0
        controller._on_members(
            [
                {"id": "me", "download": protocol.DOWNLOAD_RUNNING, "awaited": True,
                 "downloadSpeed": 120},
                {"id": "peer", "download": protocol.DOWNLOAD_RUNNING, "awaited": True,
                 "downloadSpeed": 80},
                {"id": "done", "download": protocol.DOWNLOAD_READY, "downloadSpeed": 0},
            ]
        )

        controller._on_copy_playable(True)

        assert copy.policies[-1] == (80, 100.0, 7)
        assert sent[-1] == (
            protocol.DOWNLOAD_PLAYABLE,
            controller._download_share,
            {"downloaded": 200, "total": 1_000, "speed": 100, "intent": 7},
        )
        controller.shutdown()

    def test_window_ready_after_a_seek_reaches_the_server_at_once(
        self, monkeypatch, settings
    ):
        """Ключевое требование: готовность нового окна не ждёт процента.

        После перемотки сервер ждёт доклада «окно готово» с новым номером.
        Доклад совпадал по слову с готовностью прежнего окна и отсеивался
        ограничением частоты как повтор: комната стояла, пока доля не
        сдвинется на процент, а при остановившейся загрузке — вовсе.
        """
        controller, copy, sent = self.reporting_controller(monkeypatch, settings)
        controller._player.duration = 100.0
        controller._on_members(
            [
                {"id": "me", "download": protocol.DOWNLOAD_RUNNING, "awaited": True,
                 "downloadSpeed": 100},
                {"id": "peer", "download": protocol.DOWNLOAD_RUNNING, "awaited": True,
                 "downloadSpeed": 100},
            ]
        )
        controller._on_copy_playable(True)
        assert sent[-1][0] == protocol.DOWNLOAD_PLAYABLE
        assert sent[-1][2]["intent"] == 7

        # Перемотка: у сервера новый номер, прежнее окно больше не в счёт.
        controller._session.anchor.intent = 8
        copy.playable = False
        controller._on_copy_playable(False)
        copy.playable = True
        controller._on_copy_playable(True)

        assert sent[-1][0] == protocol.DOWNLOAD_PLAYABLE
        assert sent[-1][2]["intent"] == 8, "готовность нового окна не ушла на сервер"
        controller.shutdown()

    def test_a_known_duration_survives_a_new_intent_without_one(self, settings):
        """Узнанная длительность не забывается вызовом без неё.

        Новый номер барьера обнулял длительность, если её не передали: окно
        падало до минимума, а готовность не докладывалась до следующего
        сообщения с длительностью.
        """
        QCoreApplication.instance() or QCoreApplication([])
        copy = local_copy.LocalCopy(settings)

        copy.set_buffer_policy(100, 60.0, 1)
        copy.set_buffer_policy(100, 0.0, 2)

        assert copy.buffer_policy_ready, "длительность забылась"
        copy.release()

    def test_late_snapshot_from_an_older_worker_callback_cannot_roll_back_map(
        self, settings
    ):
        QCoreApplication.instance() or QCoreApplication([])
        copy = local_copy.LocalCopy(settings)
        fresh = fragmented.DownloadMap(
            1_000, 500, ((0, 500),), (400, 600), 100, False, sequence=2
        )
        stale = fragmented.DownloadMap(
            1_000, 100, ((0, 100),), (0, 200), 10, False, sequence=1
        )

        copy._on_download_map(fresh)
        copy._on_download_map(stale)

        assert copy.download_map is fresh
        copy.release()

    def test_late_playable_boolean_is_rechecked_against_current_scheduler(self, settings):
        QCoreApplication.instance() or QCoreApplication([])
        copy = local_copy.LocalCopy(settings)
        media = object.__new__(fragmented.FragmentedMedia)
        media.scheduler = SimpleNamespace(playable=False)
        copy._stream = media

        copy._on_playable(media, True, "Старое окно")

        assert copy.playable is False
        assert copy.path == ""
        copy._stream = None
        copy.release()
