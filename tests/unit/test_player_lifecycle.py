"""Защита родительского процесса от зависшего или циклически падающего mpv."""

from __future__ import annotations

import subprocess
import threading
import time
import types

import pytest
from PySide6.QtCore import QCoreApplication, QTimer
from PySide6.QtNetwork import QLocalSocket

from mediadl.watch import player_ipc as ipc
from mediadl.watch.player_proxy import PlayerProcess
from tests.unit.player_fakes import CapturedPlayerPipe, OwnedProcesses


class FakeProcess(CapturedPlayerPipe):
    def __init__(self, returncode=None) -> None:
        self.returncode = returncode
        self.terminated = 0
        self.waits = 0

    def poll(self):
        return self.returncode

    def terminate(self) -> None:
        self.terminated += 1

    def wait(self, timeout=None) -> int:
        self.waits += 1
        return self.returncode or 0


class StuckProcess(FakeProcess):
    """Первое ожидание зависает, после kill процесс действительно уходит."""

    def __init__(self) -> None:
        super().__init__()
        self.kills = 0
        self.timeouts: list[float | None] = []
        self.exit_event = threading.Event()
        self.reaped_codes: list[int] = []

    def kill(self) -> None:
        self.kills += 1
        self.returncode = -9
        self.exit_event.set()

    def wait(self, timeout=None) -> int:
        self.waits += 1
        self.timeouts.append(timeout)
        if not self.exit_event.wait(timeout):
            raise subprocess.TimeoutExpired("player", timeout)
        self.reaped_codes.append(self.returncode)
        return self.returncode or 0


def make_player() -> PlayerProcess:
    QCoreApplication.instance() or QCoreApplication([])
    return PlayerProcess()


def _until(condition, timeout: float = 5.0) -> None:
    """Turn the real Qt loop until the owner's ACK; the bound is only a refusal."""
    deadline = time.monotonic() + timeout
    while not condition():
        assert time.monotonic() < deadline, "owned player retirement was not acknowledged"
        QCoreApplication.processEvents()
        time.sleep(0.001)


@pytest.fixture(autouse=True)
def no_real_player_process(monkeypatch) -> OwnedProcesses:
    """Здесь не запускается настоящий процесс проигрывателя.

    `load()` поднимает процесс, если его нет. Из исходников это
    `main.py --player-host`, и с libmpv из `vendor/mpv` он открывал на
    Windows родное окно mpv на столе человека — три теста этого файла
    делали так в каждом прогоне. Процесс по договору `Popen` — `_Mpv`:
    жив и не подключается, как настоящий до первого цикла событий. Подменён
    только `subprocess` модуля плеера; тест со своим `Popen` ставит его
    поверх, а настоящие процессы остальных модулей не затронуты.
    Плеер запускает процесс через общего владельца (`processes.popen_owned`)
    и подтверждает выход дерева через `retire_owned`: оба заменены двойником
    с договором настоящих только в пространстве модуля плеера.
    """
    from mediadl.watch import player_proxy

    launched: list = []

    def popen(*_args, **_kwargs):
        launched.append(_Mpv())
        return launched[-1]

    isolated = types.SimpleNamespace(**vars(subprocess))
    isolated.Popen = popen
    monkeypatch.setattr(player_proxy, "subprocess", isolated)
    owner = OwnedProcesses(popen).install(monkeypatch, player_proxy)
    owner.launched = launched
    return owner


def test_resume_replaces_alive_process_with_possibly_dead_ipc(monkeypatch):
    player = make_player()
    process = FakeProcess()

    class Socket(QLocalSocket):
        def __init__(self):
            super().__init__()
            self.aborted = 0

        def abort(self):
            self.aborted += 1

    socket = Socket()
    player._process = process
    player._socket = socket
    player._url = "C:/room/video.mp4"
    player._ready = True
    player._seekable = True
    checked: list[bool] = []
    monkeypatch.setattr(player, "_check_alive", lambda: checked.append(True))

    player.system_suspend()
    assert not player.ready_to_play
    player.system_resume()

    assert socket.aborted == 1
    assert process.terminated == 1
    assert checked == [True]
    assert player._resume_restarting
    assert not player.ready_to_play
    player._resume_restarting = False
    player._process = None
    player._watchdog.stop()


def test_resume_kills_only_the_stale_child_that_ignored_terminate(monkeypatch):
    player = make_player()
    stale = StuckProcess()
    player._process = stale
    player._url = "C:/room/video.mp4"
    monkeypatch.setattr(player, "_check_alive", lambda: None)

    player.system_resume()
    assert stale.terminated == 1
    assert stale.kills == 0

    player._kill_stale_after_resume(stale)
    assert stale.kills == 1
    replacement = StuckProcess()
    player._process = replacement
    player._kill_stale_after_resume(stale)
    assert replacement.kills == 0
    player._resume_restarting = False
    player._process = None
    player._watchdog.stop()


class _Mpv(CapturedPlayerPipe):
    """Процесс mpv по договору `subprocess.Popen`: жив, пока файл его не уронит."""

    def __init__(self) -> None:
        self.returncode: int | None = None

    def poll(self):
        return self.returncode

    def terminate(self) -> None:
        if self.returncode is None:
            self.returncode = -15

    def kill(self) -> None:
        if self.returncode is None:
            self.returncode = -9

    def wait(self, timeout=None) -> int:
        return self.returncode or 0


def _a_minute_passes(player: PlayerProcess) -> None:
    """Минута жизни процесса: срабатывает каждый взведённый таймер плеера со сроком до минуты.

    Часы Qt в проверке не подвинуть, поэтому время моделируется тем, что
    за минуту действительно случилось бы: каждый таймер, чей срок истёк,
    срабатывает. Повторяющийся сторож за минуту сработал бы шестьдесят раз,
    но, пока процесс жив, каждый раз — впустую, и одного раза довольно.
    """
    for timer in player.findChildren(QTimer):
        if timer.isActive() and timer.interval() <= 60_000:
            if timer.isSingleShot():
                timer.stop()
            timer.timeout.emit()


class _FileThatCrashesThePlayer:
    """Плеер, которому подсунули файл, роняющий mpv: настоящий `PlayerProcess`, процессы — `_Mpv`.

    Жизнь процесса — путь настоящего: запуск, пропуск (`HELLO`), `READY`,
    при желании минута просмотра, падение, которое замечает сторож, и
    перезапуск по таймеру перезапуска.
    """

    def __init__(self, monkeypatch) -> None:
        from mediadl.watch import player_proxy

        self.children: list[_Mpv] = []

        def popen(*_args, **_kwargs):
            self.children.append(_Mpv())
            return self.children[-1]

        monkeypatch.setattr("mediadl.watch.player_proxy.subprocess.Popen", popen)
        self.owner = OwnedProcesses(popen).install(monkeypatch, player_proxy)
        self.player = make_player()
        self.crashes: list[bool] = []
        self.player.crashed.connect(self.crashes.append)
        assert self.player.start()

    def life(self, *, minute: bool) -> None:
        player = self.player
        player._handle({"t": ipc.HELLO, "token": player._token})
        player._handle({"t": ipc.READY, "window": 0})
        if minute:
            _a_minute_passes(player)
        launched = len(self.children)
        self.children[-1].returncode = 139        # файл уронил mpv
        player._watchdog.timeout.emit()           # сторож замечает
        if player._restart_timer.isActive():      # прошли 1,5 с — перезапуск
            player._restart_timer.stop()
            player._restart_timer.timeout.emit()
            # Новый процесс — только после подтверждения выхода прежнего дерева.
            assert len(self.children) == launched, "replacement started before the owner's exit ACK"
            _until(lambda: len(self.children) == launched + 1)
        else:
            _until(lambda: player._retirement is None)

    def crash_until_given_up(self, *, minute: bool, limit: int = 10) -> list[bool]:
        """Падать, пока плеер не откажется поднимать процесс (или `limit` раз)."""
        start = len(self.crashes)
        for _ in range(limit):
            self.life(minute=minute)
            if self.crashes[-1] is False:
                break
        return self.crashes[start:]

    def close(self) -> None:
        self.player.stop()
        _until(lambda: self.player.drained)
        assert self.owner.qt_thread_calls() == []


def test_ready_does_not_forgive_a_crash_loop_immediately(monkeypatch):
    """Ключевое требование: READY не прощает цикл падений — «запустился, READY, упал» кончается отказом.

    Прежде проверка звала `_mark_stable`, который обнулял счёт после 30 с
    жизни. Этот срок убран (CLAUDE.md, «Решения — по флагам, а не по
    времени», коммит 01bee5a): счёт падений относится к файлу, и простить
    его может только открытие другого файла. Поэтому проверка переписана
    независимым агентом по требованию: процесс, падающий сразу после
    READY, перезапускается `MAX_RESTARTS` раз, и следующее падение —
    окончательное, а не новый круг.
    """
    from mediadl.watch.player_proxy import MAX_RESTARTS

    mpv = _FileThatCrashesThePlayer(monkeypatch)
    mpv.player.load("C:/Сезон/Битая серия.mkv")
    try:
        crashes = mpv.crash_until_given_up(minute=False)

        assert crashes == [True] * MAX_RESTARTS + [False], f"перезапуски после падений: {crashes}"
        assert len(mpv.children) == 1 + MAX_RESTARTS
    finally:
        mpv.close()


def test_a_file_that_crashes_the_player_a_minute_after_each_open_is_given_up(monkeypatch):
    """Ключевое требование: файл, роняющий проигрыватель через минуту после каждого открытия, не перезапускается вечно.

    Человек открыл серию; mpv падает на ней через минуту просмотра, каждый
    раз. Раньше процесс, проживший 30 с после READY, считался стабильным,
    счёт обнулялся, и окно мигало перезапуском бесконечно. Теперь после
    `MAX_RESTARTS` перезапусков на этом файле — отказ с объяснением.
    """
    from mediadl.watch.player_proxy import MAX_RESTARTS

    mpv = _FileThatCrashesThePlayer(monkeypatch)
    mpv.player.load("C:/Сезон/Серия, которая роняет mpv.mkv")
    try:
        crashes = mpv.crash_until_given_up(minute=True)

        assert crashes == [True] * MAX_RESTARTS + [False], (
            f"файл ронял mpv через минуту после каждого открытия, перезапуски: {crashes} "
            f"(запусков процесса {len(mpv.children)})"
        )
        assert not mpv.player._restart_timer.isActive() and mpv.player.has_source is False
    finally:
        mpv.close()


def test_another_file_after_crashes_gets_its_own_attempts(monkeypatch):
    """Ключевое требование: открытие другого файла после падений даёт ему свои попытки.

    Серия 1 уронила mpv дважды; человек открывает серию 2 — у неё свои
    `MAX_RESTARTS` перезапусков: прежние падения были не про неё.
    """
    from mediadl.watch.player_proxy import MAX_RESTARTS

    mpv = _FileThatCrashesThePlayer(monkeypatch)
    mpv.player.load("C:/Сезон/Серия 1.mkv")
    try:
        mpv.life(minute=False)
        mpv.life(minute=False)
        mpv.player.load("C:/Сезон/Серия 2.mkv")
        after = mpv.crash_until_given_up(minute=False)

        assert after == [True] * MAX_RESTARTS + [False], (
            f"другой файл после двух падений прежнего получил перезапуски {after}"
        )
    finally:
        mpv.close()


def test_reopening_the_same_file_gets_no_new_attempts(monkeypatch):
    """Ключевое требование: тот же файл, открытый заново, новых попыток не получает.

    Серия 1 уронила mpv дважды; человек открывает её же ещё раз. Файл тот
    же и падать будет так же: остаётся одна попытка из `MAX_RESTARTS`.
    """
    from mediadl.watch.player_proxy import MAX_RESTARTS

    mpv = _FileThatCrashesThePlayer(monkeypatch)
    mpv.player.load("C:/Сезон/Серия 1.mkv")
    try:
        mpv.life(minute=False)
        mpv.life(minute=False)
        mpv.player.load("C:/Сезон/Серия 1.mkv")
        after = mpv.crash_until_given_up(minute=False)

        assert after == [True] * (MAX_RESTARTS - 2) + [False], (
            f"тот же файл, открытый заново, получил перезапуски {after}"
        )
    finally:
        mpv.close()


def test_startup_timeout_terminates_unresponsive_child():
    player = make_player()
    child = FakeProcess()
    player._process = child
    failures = []
    player.failed.connect(failures.append)

    player._on_startup_timeout()

    assert child.terminated == 1
    assert failures == ["Проигрыватель не ответил вовремя"]


def test_lost_ipc_terminates_live_child_for_watchdog_restart():
    player = make_player()
    child = FakeProcess()
    player._process = child
    player._socket = QLocalSocket(player)
    player._authorised = True

    player._on_socket_closed()

    assert child.terminated == 1


def test_start_is_idempotent_while_child_is_alive(monkeypatch):
    player = make_player()
    player._process = FakeProcess()
    popen_calls = []
    monkeypatch.setattr("mediadl.watch.player_proxy.subprocess.Popen", popen_calls.append)

    assert player.start()
    assert popen_calls == []


def test_restart_puts_the_window_where_the_viewer_left_it(monkeypatch):
    """Ключевое требование: падение плеера не возвращает окно на старое место.

    Приложение помнило место, куда его поставило само, а не то, куда его
    перетащил пользователь: после падения окно уезжало обратно.
    """
    player = make_player()
    player._authorised = True
    player.set_geometry(40, 40, 480, 270)
    sent = []
    monkeypatch.setattr(player, "_send", lambda kind, **fields: sent.append((kind, fields)))

    player._handle({"t": ipc.WINDOW, "x": 700, "y": 400, "width": 520, "height": 300})
    player._restore()

    assert (ipc.GEOMETRY, {"x": 700, "y": 400, "width": 520, "height": 300}) in sent


def test_window_report_reaches_the_application():
    """Настройки пишутся по этому сигналу — без него место не переживёт запуск."""
    player = make_player()
    player._authorised = True
    seen = []
    player.geometryChanged.connect(lambda *rect: seen.append(rect))

    player._handle({"t": ipc.WINDOW, "x": 700, "y": 400, "width": 520, "height": 300})

    assert seen == [(700, 400, 520, 300)]


def test_unload_forgets_stream_before_future_restart(monkeypatch):
    player = make_player()
    sent = []
    monkeypatch.setattr(player, "_send", lambda kind, **fields: sent.append((kind, fields)))
    player._url = "https://cdn.example/video.mp4"
    player._ready = True

    player.unload()

    assert not player.ready_to_play
    assert player._url == ""
    assert sent == [(ipc.UNLOAD, {})]


def test_restart_restores_source_and_position(monkeypatch, no_real_player_process):
    """После падения процесс открывает тот же файл с того же места."""
    player = make_player()
    sent = []
    monkeypatch.setattr(player, "_send", lambda kind, **fields: sent.append((kind, fields)))

    player.load("C:/Видео/серия.mkv")
    player._authorised = True  # The exact held child channel has completed HELLO.
    player._position = 37.5
    sent.clear()
    player._restore()

    _until(lambda: any(kind == ipc.LOAD for kind, _fields in sent))
    load = next(fields for kind, fields in sent if kind == ipc.LOAD)
    assert no_real_player_process.sources[-1][0] == "C:/Видео/серия.mkv"
    assert player._url == "C:/Видео/серия.mkv"
    assert load["url"].startswith("mda://")
    assert load["sources"] == [{"url": load["url"], "size": 128}]
    assert load["audio"] == "" and load["subtitles"] == [] and load["start"] == 37.5
    player.stop()
    _until(lambda: player.drained)


def test_seek_is_not_sent_before_child_confirms_seekable(monkeypatch):
    player = make_player()
    sent = []
    monkeypatch.setattr(player, "_send", lambda kind, **fields: sent.append((kind, fields)))

    assert not player.seek(45.0)

    player._authorised = True
    player._handle({
        "t": ipc.STATE,
        "ready": True,
        "seekable": True,
        "position": 0,
        "duration": 100,
    })
    assert player.seek(45.0)
    assert sent == [(ipc.SEEK, {"position": 45.0, "exact": False})]


def test_a_double_click_in_the_window_asks_for_full_screen():
    """Ключевое требование: щелчок в чужом процессе доходит до приложения.

    Разворачивает окно приложение, а не плеер: оно знает про мониторы и
    помнит, каким окно было до разворота. Сообщение — единственная дорога
    между ними.
    """
    player = make_player()
    player._authorised = True
    asked = []
    player.fullScreenRequested.connect(lambda: asked.append(True))

    player._handle({"t": ipc.FULL_SCREEN})

    assert asked == [True]


def state(**fields):
    """Доклад проигрывателя. `applied` — номер учтённой им команды."""
    message = {
        "t": ipc.STATE, "position": 0.0, "duration": 100.0, "paused": True,
        "ready": True, "finished": False, "buffering": False, "seeking": False,
        "seekable": True, "cache_duration": 0.0, "cache_speed": 0.0,
        ipc.APPLIED_NUMBER: 0,
    }
    message.update(fields)
    return message


class TestAReportThatIsBehindOurCommand:
    """Доклад, собранный до нашей команды, не переписывает наше состояние.

    Проигрыватель докладывает четыре раза в секунду, а на паузе реже.
    Команда доходит до него между докладами — и тот, что был собран
    раньше, называет прежнюю паузу и прежнее место. Приложение верило
    ему и посылало ту же команду второй раз: в журнале это видно парами
    «пауза, пауза», а на экране рывком.

    Номер команды отвечает на вопрос точно, без догадок по времени.
    """

    def make(self):
        player = make_player()
        player._authorised = True
        # Две команды отправлены; процесс пока учёл только первую.
        player._commands = 2
        return player

    def test_an_old_report_does_not_undo_our_pause(self):
        """Ключевое требование: своё вернее отставшего доклада."""
        player = self.make()
        player._paused = False

        player._handle(state(paused=True, **{ipc.APPLIED_NUMBER: 1}))

        assert player.paused is False

    def test_a_report_that_knows_about_it_is_believed(self):
        player = self.make()
        player._paused = False

        player._handle(state(paused=True, **{ipc.APPLIED_NUMBER: 2}))

        assert player.paused is True

    def test_an_old_report_does_not_undo_our_seek(self):
        player = self.make()
        player._position = 160.0

        player._handle(state(position=100.0, **{ipc.APPLIED_NUMBER: 1}))

        assert player.position == 160.0

    def test_the_place_is_not_taken_while_the_seek_is_going(self):
        """Пока идёт перемотка, доклад называет место, которого мы уже нет."""
        player = self.make()
        player._position = 160.0

        player._handle(state(position=100.0, seeking=True,
                             **{ipc.APPLIED_NUMBER: 2}))

        assert player.position == 160.0

    def test_the_place_after_the_seek_is_believed(self):
        player = self.make()
        player._position = 160.0

        player._handle(state(position=159.0, **{ipc.APPLIED_NUMBER: 2}))

        assert player.position == 159.0

    def test_an_old_report_does_not_open_the_new_file(self):
        """Ключевое требование: «открыто» — про новый файл, а не про прежний.

        Велели открыть следующую серию, а доклад, собранный до команды,
        назвал прежнюю открытой. Плеер «Играть, как откроется» тратил на
        него своё намерение: прежняя и так играла, снимать паузу было не с
        чего. Новая серия открывалась на паузе, и её никто не запускал —
        живая проверка ловила это через раз как «плеер не продолжил».
        """
        player = self.make()
        player._ready = False    # так оставляет load(): новый файл ещё не открыт

        player._handle(state(ready=True, **{ipc.APPLIED_NUMBER: 1}))

        assert player.ready_to_play is False

    def test_the_new_file_is_open_when_the_report_knows_about_it(self):
        player = self.make()
        player._ready = False

        player._handle(state(ready=True, **{ipc.APPLIED_NUMBER: 2}))

        assert player.ready_to_play is True

    def test_an_old_report_does_not_finish_the_new_file(self):
        """Доигран прежний ролик, а не только что открытый.

        Иначе плейлист перескакивал бы через новую серию: «доигран» от
        прежней, пришедший после команды открыть новую, включал следующую.
        """
        player = self.make()
        done: list[bool] = []
        player.finished.connect(lambda: done.append(True))

        player._handle(state(finished=True, **{ipc.APPLIED_NUMBER: 1}))
        assert done == []

        player._handle(state(finished=True, **{ipc.APPLIED_NUMBER: 2}))
        assert done == [True]


class TestOnlyASentCommandGetsANumber:
    """Номер тратится, только когда команда ушла.

    Номер рос раньше, чем собиралась строка. Строка из имени файла с
    одиночным суррогатом (Windows такие имена допускает) не собиралась, а
    номер уже был потрачен: процесс никогда не догонял счётчик, и все
    доклады оставались «отставшими». После того как отставшие доклады
    перестали решать, открыт ли файл, это значило бы, что не заиграет
    больше ничего — до следующей удачной команды.
    """

    class Socket:
        def __init__(self) -> None:
            self.lines: list[bytes] = []

        def state(self):
            from PySide6.QtNetwork import QLocalSocket

            return QLocalSocket.LocalSocketState.ConnectedState

        def write(self, data: bytes) -> None:
            self.lines.append(data)

    def test_a_line_that_did_not_go_out_spends_no_number(self):
        """Ключевое требование: после неудачи честный доклад снова решает."""
        import contextlib

        player = make_player()
        player._authorised = True
        player._socket = self.Socket()

        with contextlib.suppress(UnicodeEncodeError):
            player.load("C:/Сезон/Серия \udc80.mkv")
        sent = len(player._socket.lines)
        player._handle(state(ready=True, **{ipc.APPLIED_NUMBER: sent}))

        assert player._commands == sent
        assert player.ready_to_play is True


class TestSubtitlesTravelToTheProcess:
    """Ответ человека доезжает до mpv и переживает падение процесса.

    Проигрыватель живёт отдельным процессом и может упасть посреди
    вечера. Громкость и устройство вывода после перезапуска
    восстанавливаются — субтитры обязаны так же, иначе человек второй раз
    объясняет одно и то же.
    """

    def sent(self, player) -> list:
        messages: list = []
        player._send = lambda kind, **fields: messages.append((kind, fields))
        return messages

    def test_the_chosen_track_is_sent(self):
        player = make_player()
        messages = self.sent(player)

        player.set_subtitle_track(2)

        assert messages == [(ipc.SUBTITLES, {"track": 2})]
        assert player.subtitle_track == 2

    def test_no_subtitles_travel_as_a_number(self):
        """`null` в JSON легко спутать с «поле не прислали»."""
        player = make_player()
        messages = self.sent(player)

        player.set_subtitle_track(None)

        assert messages == [(ipc.SUBTITLES, {"track": -1})]
        assert player.subtitle_track is None

    def test_it_is_restored_after_a_restart(self):
        """Ключевое требование: перезапуск не отменяет выбор человека."""
        player = make_player()
        player.set_subtitle_track(3)
        messages = self.sent(player)

        player._restore()

        assert (ipc.SUBTITLES, {"track": 3}) in messages

    def test_the_choice_is_restored_after_load_not_before_it(self):
        player = make_player()
        player.load("C:/Видео/серия.mkv")
        player._authorised = True  # Restoring a live authenticated child, not a stale connection.
        player.set_subtitle_track(2)
        player.set_audio_track(1)
        messages = self.sent(player)

        player._restore()

        _until(lambda: any(kind == ipc.LOAD for kind, _fields in messages))
        kinds = [kind for kind, _fields in messages]
        assert kinds.index(ipc.LOAD) < kinds.index(ipc.SUBTITLES)
        assert kinds.index(ipc.LOAD) < kinds.index(ipc.AUDIO_TRACK)
        player.stop()
        _until(lambda: player.drained)

    def test_the_chosen_sound_is_sent_too(self):
        """Ключевое требование: озвучку выбирает человек, а не mpv.

        У серии с оригиналом и дубляжом mpv брал дорожку по языку системы
        и отметке «по умолчанию» в файле — то есть японскую тому, кто её
        не просил.
        """
        player = make_player()
        messages = self.sent(player)

        player.set_audio_track(1)

        assert messages == [(ipc.AUDIO_TRACK, {"track": 1})]
        assert player.audio_track == 1

    def test_nothing_is_restored_before_anyone_chose(self):
        """Ключевое требование: без выбора о дорожках не говорят вовсе.

        «Не выбирали» и «выбрали никаких» — разные вещи. Пока их путали,
        восстановитель при каждом запуске слал «субтитров нет», и ролик
        комнаты со вшитой дорожкой шёл без подписей: их гасило само
        приложение, молча и до первого кадра.
        """
        player = make_player()
        messages = self.sent(player)

        player._restore()

        assert not [kind for kind, _fields in messages
                    if kind in (ipc.SUBTITLES, ipc.AUDIO_TRACK)], messages

    def test_the_sound_is_restored_after_a_restart(self):
        """Перезапуск процесса не должен возвращать чужую озвучку."""
        player = make_player()
        player.set_audio_track(2)
        messages = self.sent(player)

        player._restore()

        assert (ipc.AUDIO_TRACK, {"track": 2}) in messages

    def test_restoring_sound_does_not_disable_external_subtitles(self):
        """Выбор озвучки не превращается в несуществующий выбор субтитров."""
        player = make_player()
        player.set_audio_track(0)
        messages = self.sent(player)

        player._restore()

        restored = [item for item in messages if item[0] in {
            ipc.SUBTITLES, ipc.AUDIO_TRACK,
        }]
        assert restored == [(ipc.AUDIO_TRACK, {"track": 0})]

    def test_no_choice_of_sound_travels_as_a_number(self):
        """`null` в JSON легко спутать с «поле не прислали»."""
        player = make_player()
        messages = self.sent(player)

        player.set_audio_track(None)

        assert messages == [(ipc.AUDIO_TRACK, {"track": -1})]
        assert player.audio_track is None

    def test_a_file_with_subtitles_raises_the_question_once(self):
        """Ключевое требование: спрашиваем на файле с дорожкой, и один раз.

        Доклад приходит по пять раз в секунду; вопрос на каждый из них —
        это окно, которое невозможно закрыть.
        """
        player = make_player()
        player._authorised = True
        asked: list[bool] = []
        player.subtitlesFound.connect(lambda: asked.append(True))

        for _ in range(3):
            player._handle({"t": ipc.STATE, "subtitles": 2, "ready": True})

        assert asked == [True]
        assert player.subtitle_tracks == 2

    def test_a_file_without_them_stays_quiet(self):
        player = make_player()
        player._authorised = True
        asked: list[bool] = []
        player.subtitlesFound.connect(lambda: asked.append(True))

        player._handle({"t": ipc.STATE, "subtitles": 0, "ready": True})

        assert asked == []


class TestStoppingASocketThatClosesUnderfoot:
    """Разъединение прилетает прямо из `flush()`, и остановка обязана дойти.

    Проигрыватель уходит по QUIT сразу, Qt зовёт обработчик разъединения
    синхронно, а тот обнуляет сокет. Строкой ниже приложение обращалось к
    `None`, исключение уносило с собой остаток остановки — ожидание
    процесса и снятие зависшего, — и в журнале оставалось «Ошибка
    остановки проигрывателя: 'NoneType' object has no attribute
    'waitForBytesWritten'». Проигрыватель при этом продолжал работать
    после закрытия приложения.
    """

    class ClosingSocket(QLocalSocket):
        """Заглушка повторяет договор: разъединение приходит внутри flush."""

        def __init__(self, player: PlayerProcess) -> None:
            super().__init__()
            self._player = player
            self.written: list[bytes] = []
            self.flushed = 0
            self.aborted = 0

        def state(self):
            return QLocalSocket.LocalSocketState.ConnectedState

        def write(self, data) -> int:
            self.written.append(bytes(data))
            return len(data)

        def flush(self) -> None:
            self.flushed += 1
            self._player._on_socket_closed()

        def waitForBytesWritten(self, _ms: int) -> bool:
            return True

        def abort(self) -> None:
            self.aborted += 1

    def test_the_child_is_still_waited_for(self, no_real_player_process):
        player = make_player()
        child = FakeProcess(returncode=0)
        no_real_player_process.owned.append(child)  # launched through the common owner
        player._process = child
        player._authorised = True
        socket = self.ClosingSocket(player)
        player._socket = socket

        player.stop()

        assert socket.written, "команда завершения не ушла процессу"
        assert socket.flushed == 1
        assert child.waits >= 1, "остановка не дождалась процесса проигрывателя"
        assert socket.aborted == 1, "соединение осталось открытым"
        assert player._socket is None
        # PID освобождается только после подтверждения владельцем дерева.
        _until(lambda: player._process is None)
        assert child.waits == 2, "graceful stop wait plus exactly one owner reap"
        assert no_real_player_process.released == [child]


def test_a_killed_player_is_reaped_before_its_pid_is_released(no_real_player_process):
    """После kill Windows освобождает файл лишь когда процесс завершён.

    Просто послать kill и забыть объект недостаточно: удаление старого
    видео сразу после «Очистить всё» тогда отвечало «файл используется».
    Снятие и ожидание выполняет общий владелец в рабочем потоке; PID и
    источник освобождаются только после его подтверждения.
    """
    player = make_player()
    child = StuckProcess()
    no_real_player_process.owned.append(child)
    player._process = child

    began = time.monotonic()
    player.stop()

    assert time.monotonic() - began < 1.5, "остановка вышла за ограниченное ожидание"
    assert player._process is child, "PID released before the owner confirmed the exit"
    _until(lambda: player._process is None)
    assert child.kills == 1
    assert child.waits >= 2
    assert child.reaped_codes == [-9], "после kill приложение не дождалось выхода PID"
    assert sum(value or 0 for value in child.timeouts) <= 1.2
    assert no_real_player_process.qt_thread_calls() == []


def test_stop_releases_a_real_windows_file_handle(tmp_path, monkeypatch):
    """Проверка именно правила Windows, из-за которого пришла жалоба."""
    import os
    import sys
    import time

    if os.name != "nt":
        return

    clip = tmp_path / "старый ролик.mkv"
    marker = tmp_path / "opened"
    clip.write_bytes(b"video")
    # CreateFile без FILE_SHARE_DELETE повторяет дескриптор mpv: пока жив
    # дочерний процесс, удалить файл Windows не разрешает.
    code = (
        "import ctypes,sys,time,pathlib;"
        "h=ctypes.windll.kernel32.CreateFileW(sys.argv[1],0x80000000,1,None,3,0,None);"
        "pathlib.Path(sys.argv[2]).write_text(str(h));"
        "time.sleep(60)"
    )
    from mediadl.utils import processes
    from mediadl.watch import player_proxy

    # Настоящий общий владелец: Job с момента создания и строгое завершение.
    monkeypatch.setattr(player_proxy, "processes", processes)
    child = processes.popen_owned([sys.executable, "-c", code, str(clip), str(marker)],
                                  **processes.quiet_kwargs())
    deadline = time.monotonic() + 5
    while not marker.exists() and time.monotonic() < deadline:
        time.sleep(0.01)
    assert marker.exists(), "дочерний процесс не успел открыть файл"

    player = make_player()
    player._process = child
    player._url = str(clip)
    monkeypatch.setattr("mediadl.watch.player_proxy.STOP_TIMEOUT_SECONDS", 0.05)
    try:
        player.stop()
        _until(lambda: player._process is None)
        clip.unlink()
    finally:
        if child.poll() is None:
            processes.stop_tree(child)
            child.wait(timeout=2)
        processes.release_owned(child)

    assert not clip.exists()


def test_loading_another_file_drops_the_previous_track_choice(monkeypatch):
    player = make_player()
    monkeypatch.setattr(player, "_send", lambda *_args, **_kwargs: None)
    player.set_audio_track(2)
    player.set_subtitle_track(3)
    player._subtitle_tracks = 4

    player.load("C:/Видео/новый.mkv")

    assert player.audio_track is None
    assert player.subtitle_track is None
    assert player.subtitle_tracks == 0
    assert player._audio_track_chosen is False
    assert player._subtitle_track_chosen is False


class TestASourceThatWillNotOpen:
    """Файл, который не откроется, проигрыватель больше не держит.

    По «держит источник» лента перемотки держит под себя место. После
    «Видео не открылось» и после отказа от перезапусков место оставалось,
    хотя смотреть было уже нечего, — та самая пустота под кнопками.
    """

    def test_a_file_that_failed_to_open_is_let_go(self):
        """Ключевое требование: не открылся — источника нет."""
        player = make_player()
        player._authorised = True
        player._url = "C:/Сезон/Серия 1.mkv"
        player._process_ready = True
        player._opened_by = 7

        player._handle({
            "t": ipc.FAILED, "message": "Видео не открылось за минуту",
            "load_n": 7,
        })

        assert player.has_source is False

    def test_a_player_that_did_not_start_keeps_the_file(self):
        """Не поднялся сам процесс — после перезапуска он продолжит с того же."""
        player = make_player()
        player._authorised = True
        player._url = "C:/Сезон/Серия 1.mkv"
        player._process_ready = False

        player._handle({"t": ipc.FAILED, "message": "Проигрыватель не запустился"})

        assert player.has_source is True

    def test_after_the_last_restart_nothing_is_held(self):
        from mediadl.watch.player_proxy import MAX_RESTARTS

        player = make_player()
        player._url = "C:/Сезон/Серия 1.mkv"
        player._process = FakeProcess(returncode=1)
        player._restarts = MAX_RESTARTS

        player._check_alive()

        assert player.has_source is False

    def test_a_restart_that_will_happen_keeps_the_file(self):
        player = make_player()
        player._url = "C:/Сезон/Серия 1.mkv"
        player._process = FakeProcess(returncode=1)
        player._restarts = 0

        player._check_alive()

        assert player.has_source is True
        player._restart_timer.stop()
