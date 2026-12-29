"""Счёт падений плеера: прощает фильм, который после падения пошёл дальше, но не битое место.

Требования (исправление финального критика 4, `watch/player_proxy.py`):

* случайные падения в разных местах длинного фильма, между которыми фильм
  шёл дальше, не копятся в окончательный отказ;
* падение на одном и том же месте (после перезапуска фильм не уходит
  вперёд на `RECOVERED_SECONDS`) после `MAX_RESTARTS` перезапусков — отказ;
* доклад, отставший от команды, и доклад во время перемотки счёт не
  обнуляют: место в них — не то, где фильм на самом деле.

Мир проверки — путь настоящего `PlayerProcess`: запуск процесса, пропуск
(`HELLO`), команды восстановления по проводу, доклады состояния с номером
учтённой команды, падение, которое замечает сторож, перезапуск по таймеру.
Процесс и провод — заглушки по договору: `_Mpv` — `subprocess.Popen`,
`_Wire` — `QLocalSocket`. Процесс учитывает каждую дошедшую команду так же,
как `player_host._handle`: номер учтённой — наибольший пришедший `n`, а
`LOAD` открывает файл с места `start`. Свой номер у каждого нового процесса
начинается с нуля, как у настоящего.
"""

from __future__ import annotations

import time

from PySide6.QtCore import QCoreApplication
from PySide6.QtNetwork import QLocalSocket

from mediadl.watch import player_ipc as ipc
from mediadl.watch import player_proxy
from mediadl.watch.player_proxy import MAX_RESTARTS, RECOVERED_SECONDS, PlayerProcess
from tests.unit.player_fakes import CapturedPlayerPipe, OwnedProcesses, wait_for_media_load

FILM = "C:/Фильмы/Длинный фильм (2 ч 40 мин).mkv"
DURATION = 9600.0


class _Mpv(CapturedPlayerPipe):
    """Процесс-проигрыватель по договору `subprocess.Popen` и `player_host`.

    Жив, пока файл его не уронит. Команды получает строками по проводу и
    учитывает их по номеру; `LOAD` открывает файл с переданного места.
    """

    def __init__(self) -> None:
        self.returncode: int | None = None
        self.applied = 0
        self.position = 0.0
        self.loads: list[float] = []

    # --- договор Popen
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

    # --- договор player_host: каждая дошедшая команда учтена по номеру
    def receive(self, data: bytes) -> None:
        if self.returncode is not None:
            return
        for line in bytes(data).splitlines():
            if not line.strip():
                continue
            message = ipc.decode_line(line)
            number = int(message.get(ipc.COMMAND_NUMBER, 0))
            self.applied = max(self.applied, number)
            if message.get("t") == ipc.LOAD:
                start = float(message.get("start") or 0.0)
                self.loads.append(start)
                self.position = start


class _Wire(QLocalSocket):
    """Соединение с процессом по договору `QLocalSocket`: пишет, пока процесс жив."""

    def __init__(self, mpv: _Mpv) -> None:
        super().__init__()
        self._mpv = mpv
        self._open = True

    def state(self):
        if self._open and self._mpv.returncode is None:
            return QLocalSocket.LocalSocketState.ConnectedState
        return QLocalSocket.LocalSocketState.UnconnectedState

    def write(self, data) -> int:
        self._mpv.receive(bytes(data))
        return len(data)

    def flush(self) -> bool:
        return True

    def waitForBytesWritten(self, _ms: int) -> bool:
        return True

    def abort(self) -> None:
        self._open = False


class _Evening:
    """Вечер с длинным фильмом: настоящий `PlayerProcess`, процессы — `_Mpv`."""

    def __init__(self, monkeypatch) -> None:
        self.children: list[_Mpv] = []

        def popen(*_args, **_kwargs):
            self.children.append(_Mpv())
            return self.children[-1]

        monkeypatch.setattr("mediadl.watch.player_proxy.subprocess.Popen", popen)
        # Процесс запускает и снимает общий владелец; двойник с его договором.
        self.owner = OwnedProcesses(popen).install(monkeypatch, player_proxy)
        QCoreApplication.instance() or QCoreApplication([])
        self.player = PlayerProcess()
        self.crashes: list[bool] = []
        self.player.crashed.connect(self.crashes.append)
        assert self.player.start()
        self.player.load(FILM)
        self._connect()

    @property
    def mpv(self) -> _Mpv:
        return self.children[-1]

    def _connect(self) -> None:
        """Новый процесс подключился и предъявил пропуск; окно создано; файл открывается."""
        player = self.player
        player._socket = _Wire(self.mpv)
        player._handle({"t": ipc.HELLO, "token": player._token})
        player._handle({"t": ipc.READY, "window": 0})
        wait_for_media_load(player)
        if self.mpv.loads:
            self.report_opening()

    def report_opening(self) -> None:
        """Доклад, пока mpv открывает файл: как у `player_host._send_state`.

        `MpvPlayer.load` обнуляет место, а `time-pos` у mpv до открытия файла
        недоступен — опрос берёт умолчание 0.0. Доклады идут каждые 200 мс
        (`STATE_INTERVAL_MS`), так что открытие дольше этого доклад застаёт.
        """
        self.player._handle({
            "t": ipc.STATE, "position": 0.0, "duration": 0.0, "paused": True,
            "ready": False, "finished": False, "buffering": False, "seeking": False,
            "seekable": False, "cache_duration": 0.0, "cache_speed": 0.0,
            ipc.APPLIED_NUMBER: self.mpv.applied,
        })

    def report(self, *, position: float, applied: int | None = None, seeking: bool = False,
               paused: bool = False) -> None:
        """Доклад процесса. `applied` по умолчанию — честный: всё, что дошло."""
        self.player._handle({
            "t": ipc.STATE, "position": position, "duration": DURATION, "paused": paused,
            "ready": True, "finished": False, "buffering": False, "seeking": seeking,
            "seekable": True, "cache_duration": 0.0, "cache_speed": 0.0,
            ipc.APPLIED_NUMBER: self.mpv.applied if applied is None else applied,
        })

    def plays_until(self, until: float, *, step: float = 0.2) -> None:
        """Фильм идёт с того места, где его открыл процесс, и докладывает пять раз в секунду."""
        position = self.mpv.position
        while position <= until + 1e-9:
            self.mpv.position = round(position, 3)
            self.report(position=self.mpv.position)
            position += step

    def crash(self) -> bool:
        """Файл уронил процесс; сторож замечает; через паузу — перезапуск и подключение."""
        player = self.player
        launched = len(self.children)
        self.mpv.returncode = 139
        player._watchdog.timeout.emit()
        if player._restart_timer.isActive():
            player._restart_timer.stop()
            player._restart_timer.timeout.emit()
            # Новый процесс — только после подтверждения выхода прежнего дерева.
            assert len(self.children) == launched
            self._until(lambda: len(self.children) == launched + 1)
            self._connect()
        else:
            self._until(lambda: player._retirement is None)
        return self.crashes[-1]

    @staticmethod
    def _until(condition, timeout: float = 5.0) -> None:
        deadline = time.monotonic() + timeout
        while not condition():
            assert time.monotonic() < deadline, "owned player retirement was not acknowledged"
            QCoreApplication.processEvents()
            time.sleep(0.001)

    def close(self) -> None:
        self.player.stop()
        self._until(lambda: self.player.drained)
        assert self.owner.qt_thread_calls() == []


def test_random_crashes_along_a_long_film_never_add_up_to_giving_up(monkeypatch):
    """Ключевое требование: падения в разных местах фильма, между которыми он шёл дальше, не кончаются отказом.

    Человек смотрит длинный фильм. Чужой оверлей роняет проигрыватель раз в
    полчаса-час — каждый раз в другом месте; после каждого падения
    приложение поднимает проигрыватель с того же места, и фильм идёт
    дальше. Прежде счёт падений обнулялся только открытием другого файла:
    на четвёртом таком падении (`MAX_RESTARTS` + 1) приложение говорило
    «больше не поднимаю», и досмотреть фильм было нельзя, хотя ничего
    битого в нём не было.
    """
    evening = _Evening(monkeypatch)
    try:
        places = [1200.0, 2900.0, 4100.0, 6000.0, 7700.0, 9000.0]
        assert len(places) > MAX_RESTARTS + 1
        for number, place in enumerate(places, start=1):
            evening.plays_until(place, step=1.0)
            assert evening.crash() is True, (
                f"фильм падал в местах {places[:number]}, после каждого падения шёл дальше на "
                f"сотни секунд; на падении {number} ({place} с) приложение решило «больше не "
                f"поднимаю». Решения о перезапуске: {evening.crashes}"
            )
            assert evening.mpv.loads[-1] == place, (
                f"после падения на {place} с проигрыватель продолжил с {evening.mpv.loads}, "
                "а не с того же места"
            )

        assert len(evening.children) == len(places) + 1
        assert evening.player.has_source, "после очередного случайного падения фильм забыт"
    finally:
        evening.close()


def test_crashes_at_one_broken_spot_end_in_giving_up(monkeypatch):
    """Ключевое требование: падение на одном и том же месте после `MAX_RESTARTS` перезапусков — отказ.

    В фильме битое место на 30-й минуте: проигрыватель падает каждый раз,
    когда до него доходит. После перезапуска mpv открывает фильм с
    ближайшего ключевого кадра перед местом падения, играет пару секунд до
    битого места и снова падает. Мигать окном вечно незачем — после
    `MAX_RESTARTS` перезапусков человек получает отказ с объяснением.
    Короткий ход после открытия — не «восстановился».
    """
    evening = _Evening(monkeypatch)
    broken = 1800.0
    last_good = broken - 0.2
    try:
        evening.plays_until(last_good)
        crashes = [evening.crash()]
        for _ in range(10):
            if crashes[-1] is False:
                break
            resumed = evening.mpv.loads[-1]
            assert resumed == last_good, f"перезапуск продолжил не с места падения: {resumed}"
            # Открылся с ключевого кадра за две секунды до места, доиграл до
            # битого места и упал там же.
            evening.mpv.position = resumed - 2.0
            evening.plays_until(last_good)
            crashes.append(evening.crash())

        assert crashes == [True] * MAX_RESTARTS + [False], (
            f"проигрыватель падал на одном и том же месте ({broken} с), после перезапуска "
            f"фильм не уходил вперёд от места падения; решения о перезапуске: {crashes}"
        )
        assert not evening.player._restart_timer.isActive()
        assert evening.player.has_source is False
    finally:
        evening.close()


def test_a_spot_that_crashes_the_player_while_opening_ends_in_giving_up_there(monkeypatch):
    """Ключевое требование: место, на котором проигрыватель падает при открытии, — отказ, а не фильм сначала.

    Битое место на 30-й минуте роняет mpv, как только тот открывает фильм с
    него: после перезапуска проигрыватель открывает файл с места падения и
    падает, не успев доложить «открыт». Доклад, пока файл открывается,
    честно называет место 0 — mpv его ещё не знает (`report_opening`).

    Что обязан увидеть человек: каждый перезапуск продолжает с 30-й минуты,
    и после `MAX_RESTARTS` перезапусков — отказ с объяснением. Неверно —
    второй перезапуск с начала фильма (место из доклада открытия принято за
    место просмотра, и с ним уходит `_resume_from`), а затем пять секунд от
    начала фильма засчитываются за «восстановился»: счёт обнуляется, и
    падения на битом месте больше никогда не кончаются отказом.
    """
    evening = _Evening(monkeypatch)
    broken = 1800.0
    last_good = broken - 0.2
    try:
        evening.plays_until(last_good)
        evening.crash()
        resumes: list[float] = []
        for _ in range(8):
            if evening.crashes[-1] is False:
                break
            start = evening.mpv.loads[-1]
            resumes.append(start)
            if start >= last_good:
                evening.crash()                    # упал, открывая битое место
            else:
                evening.plays_until(last_good)     # фильм пошёл с начала
                evening.crash()

        assert resumes == [last_good] * MAX_RESTARTS and evening.crashes == (
            [True] * MAX_RESTARTS + [False]
        ), (
            f"mpv падал, открывая фильм с {last_good} с; перезапуски продолжили с {resumes} "
            f"(0.0 — с начала фильма), решения о перезапуске: {evening.crashes}"
        )
    finally:
        evening.close()


class TestAReportThatDoesNotShowTheFilmWentOn:
    """Доклад, по которому нельзя сказать, что фильм пошёл дальше, счёт не прощает.

    Битое место на 30-й минуте. После первого падения человек перематывает
    на полминуты вперёд, чтобы проскочить его, — но битым оказался весь
    кусок, и проигрыватель падает и там. Место в докладе во время перемотки
    — то, куда mpv едет, а не то, что он сыграл; доклад, собранный до
    последней команды, говорит о прошлом (CLAUDE.md, «Доклад отстаёт от
    команды»). Ни тот ни другой не значит «после падения фильм сыграл
    ещё пять секунд», и падения на битом куске обязаны кончиться отказом
    после `MAX_RESTARTS` перезапусков, как будто этих докладов не было.
    """

    broken = 1800.0

    def _until_given_up(self, evening: _Evening) -> list[bool]:
        for _ in range(10):
            if evening.crashes[-1] is False:
                break
            # Открылся с места падения и упал там же, не сыграв и секунды.
            evening.report(position=evening.mpv.position)
            evening.crash()
        return evening.crashes

    def _skip_ahead(self, evening: _Evening) -> float:
        evening.plays_until(self.broken - 0.2)
        assert evening.crash() is True
        evening.report(position=evening.mpv.position)          # открылся, можно перематывать
        target = self.broken + 30.0
        assert target >= evening.mpv.position + RECOVERED_SECONDS
        assert evening.player.seek(target), "плеер не дал перемотать открытый фильм"
        return target

    def test_a_report_during_the_seek_does_not_forgive(self, monkeypatch):
        """Ключевое требование: место из доклада «идёт перемотка» счёт не обнуляет."""
        evening = _Evening(monkeypatch)
        try:
            target = self._skip_ahead(evening)
            # Перемотку процесс принял и едет: в докладе уже место назначения.
            evening.report(position=target, seeking=True)
            evening.crash()

            crashes = self._until_given_up(evening)

            assert crashes == [True] * MAX_RESTARTS + [False], (
                "после падения на битом месте человек перемотал вперёд; доклад во время "
                f"перемотки назвал место {target} с; решения о перезапуске: {crashes} — "
                "счёт падений обнулён по месту, которое фильм не сыграл"
            )
        finally:
            evening.close()

    def test_a_report_behind_the_command_does_not_forgive(self, monkeypatch):
        """Ключевое требование: доклад, собранный до последней команды, счёт не обнуляет.

        Перемотку процесс уже применил, а следом отправленную паузу — ещё
        нет: доклад с номером перемотки отстал от команды паузы.
        """
        evening = _Evening(monkeypatch)
        try:
            target = self._skip_ahead(evening)
            seek_number = evening.player._commands
            evening.player.set_paused(True)
            assert evening.player._commands == seek_number + 1
            evening.report(position=target, applied=seek_number, seeking=False)
            evening.crash()

            crashes = self._until_given_up(evening)

            assert crashes == [True] * MAX_RESTARTS + [False], (
                "после падения на битом месте человек перемотал вперёд и поставил паузу; "
                f"доклад, отставший от паузы, назвал место {target} с; решения о перезапуске: "
                f"{crashes} — счёт падений обнулён по докладу о прошлом"
            )
        finally:
            evening.close()
