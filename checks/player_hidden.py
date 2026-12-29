"""Спрятанный проигрыватель не падает и уходит сам — настоящим процессом.

Два дефекта, и оба видны только на настоящем mpv.

Первый — падение. Оверлей спрятан, человек открывает ролик, и процесс
проигрывателя падает с 0xC0000005 в USER32.dll за 1–6 секунд; поднятый
заново падает так же. Сторож в оконной процедуре запрещал mpv показ окна,
а mpv, не увидев окна, показывал его снова и вызывал сам себя, пока не
кончался стек потока окна. Круг замыкает сам mpv, заглушка его не покажет.

Второй — снятие исправного проигрывателя. Остановка ждала штатного выхода
0,15 с, а выход длится около 0,2 с: почти каждая остановка кончалась
снятием процесса и строкой «не завершился сам, снимаю» в журнале.

Окно человеку не показывается: оверлей спрятан с самого начала, звук
выключен. Проверка сама следит, чтобы окно mpv не оказалось ни на одном
мониторе. Сети не нужно — ролики собирает FFmpeg.

Запуск::

    .venv\\Scripts\\python.exe -m checks.player_hidden
    .venv\\Scripts\\python.exe -m checks.player_hidden --rounds 5
"""

from __future__ import annotations

import argparse
import ctypes
import logging
import subprocess
import sys
import time
from collections.abc import Callable
from ctypes import wintypes
from pathlib import Path

from checks.common import (
    SANDBOX,
    Loop,
    Report,
    clip_with_tracks,
    register_shutdown_cleanup,
    require_components,
)

from mediadl.utils import paths  # isort: skip
from mediadl.watch import player_proxy  # isort: skip
from mediadl.watch.player_proxy import PlayerProcess  # isort: skip

# Уровень для сборщика (см. checks/registry.py). Без сети и сервера, около
# минуты. Открыть ролик при спрятанном окне — обычное дело зрителя, и
# проигрыватель падал на этом каждый раз.
BUILD_CHECK = "fast"

# Сколько смотреть на спрятанный проигрыватель после открытия ролика.
# Падал он за 1–6 секунд, и каждый перезапуск — тоже.
WATCH_SECONDS = 20
# После смены серии: падение приходило с первой же настройкой вывода.
SECOND_WATCH_SECONDS = 10
# Короткие круги нужны ради замера выхода: открыть, дать поиграть, закрыть.
ROUND_WATCH_SECONDS = 3
# Ролик длиннее любого наблюдения: кончиться раньше времени он не должен.
CLIP_SECONDS = 40
# Какую долю времени наблюдения ролик обязан проиграть. Доказывает, что
# вывод mpv при спрятанном окне работал, а не стоял.
PLAYED_SHARE = 0.5

# Во сколько раз предел ожидания в stop() обязан превышать штатный выход.
# Машина человека медленнее этой (см. checks.hardware): выход, который
# здесь влезает в предел впритык, у человека кончится снятием процесса.
# Сам предел ставился втрое больше замеренного выхода.
STOP_MARGIN = 2

# Как часто спрашивать Windows, где окно mpv и видно ли оно.
SAMPLE_INTERVAL = 0.002

# Сколько ждём окна mpv и открытия файла.
WINDOW_TIMEOUT = 30
OPEN_TIMEOUT = 20


def parse_arguments() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--rounds", type=int, default=3,
        help="сколько раз замерить штатный выход (первый — после обоих роликов)",
    )
    return parser.parse_args()


def _user32() -> ctypes.WinDLL:
    """Свой экземпляр user32: типы аргументов живут на объекте функции."""
    user32 = ctypes.WinDLL("user32")
    user32.MonitorFromWindow.restype = ctypes.c_void_p
    user32.MonitorFromWindow.argtypes = [wintypes.HWND, wintypes.DWORD]
    return user32


class ProxyJournal(logging.Handler):
    """Журнал стороны приложения — обработчиком, а не разбором файла."""

    def __init__(self) -> None:
        super().__init__(logging.INFO)
        self.records: list[logging.LogRecord] = []
        logger = logging.getLogger(player_proxy.__name__)
        logger.setLevel(logging.INFO)
        logger.addHandler(self)

    def emit(self, record: logging.LogRecord) -> None:
        self.records.append(record)

    def mark(self) -> int:
        return len(self.records)

    def warnings_since(self, mark: int) -> list[str]:
        return [
            record.getMessage() for record in self.records[mark:]
            if record.levelno >= logging.WARNING
        ]


class HiddenPlayer:
    """Настоящий процесс проигрывателя, спрятанный с самого начала.

    Пока он работает, проверка опрашивает окно mpv: видно ли оно, свёрнуто
    ли и задевает ли хоть один монитор.
    """

    def __init__(self, loop: Loop) -> None:
        self.loop = loop
        self.user32 = _user32()
        self.process = PlayerProcess()
        register_shutdown_cleanup(self.process, loop)
        self.crashes: list[bool] = []
        self.process.crashed.connect(self.crashes.append)
        self.pid = 0
        self.samples = 0
        self._sampled_at = 0.0
        # Окно видно Windows, но не человеку: свёрнутым (кнопка на панели
        # задач) или на стоянке за экранами. Сколько раз и сколько подряд.
        self.minimised = 0
        self.parked = 0
        self._visible_since = 0.0
        self.longest_visible = 0.0
        self.on_monitor: list[tuple[int, int, int, int]] = []
        # Всё — до запуска: процесс узнает это первыми командами после
        # рукопожатия, как в «Плеере» с закрытым окном.
        self.process.set_visible(False)
        self.process.set_volume(0)
        self.process.set_geometry(60, 60, 480, 270)

    def start(self) -> bool:
        """Поднять процесс и дождаться окна mpv под нашей процедурой."""
        if not self.process.start() or self.process._process is None:
            return False
        self.pid = self.process._process.pid
        # Окно приходит в READY только после подмены оконной процедуры.
        return self.wait(lambda: self.process.window_handle != 0, WINDOW_TIMEOUT)

    def wait(self, condition: Callable[[], bool], seconds: float) -> bool:
        def sampled() -> bool:
            self.sample()
            return condition()

        return self.loop.wait_for(sampled, seconds)

    def watch(self, seconds: float) -> None:
        """Наблюдать; при первом же падении — дальше не ждать."""
        self.wait(lambda: bool(self.crashes), seconds)

    def open(self, clip: str) -> bool:
        """Открыть ролик и пустить. Упал по дороге — значит, не открылся.

        Иначе ролик «открывал» уже поднятый заново процесс, и падение
        первого проходило незамеченным.
        """
        self.process.load(clip)
        self.wait(lambda: self.process.ready_to_play or bool(self.crashes), OPEN_TIMEOUT)
        if self.crashes or not self.process.ready_to_play:
            return False
        self.process.set_paused(False)
        return True

    def sample(self) -> None:
        handle = self.process.window_handle
        # Не `monotonic`: под Windows он шагает по 15,6 мс. Цикл ожидания
        # крутится без сна, и опрос раз в две миллисекунды ловит любое
        # показанное окно, не грузя машину зря.
        now = time.perf_counter()
        if not handle or now - self._sampled_at < SAMPLE_INTERVAL:
            return
        self._sampled_at = now
        user32 = self.user32
        window = wintypes.HWND(handle)
        if not user32.IsWindow(window):
            return
        self.samples += 1
        if not user32.IsWindowVisible(window):
            self._visible_since = 0.0
            return
        self._visible_since = self._visible_since or now
        self.longest_visible = max(self.longest_visible, now - self._visible_since)
        if user32.IsIconic(window):
            self.minimised += 1
            return
        if not user32.MonitorFromWindow(window, 0):  # MONITOR_DEFAULTTONULL
            self.parked += 1
            return
        rect = wintypes.RECT()
        user32.GetWindowRect(window, ctypes.byref(rect))
        self.on_monitor.append(
            (rect.left, rect.top, rect.right - rect.left, rect.bottom - rect.top)
        )

    def same_process(self) -> bool:
        """Жив тот самый процесс, что запускали, и перезапусков не было."""
        child = self.process._process
        return (
            child is not None and child.poll() is None and child.pid == self.pid
            and self.process._restarts == 0
        )

    def stop(self) -> tuple[subprocess.Popen[bytes] | None, list[tuple[float, bool]], float]:
        """Остановить настоящим `stop()`, замерив ожидание выхода.

        Ожидание обёрнуто только для замера: те же `wait` с теми же
        пределами, что дал им `stop()`. С `8e092b1` `stop()` ждёт срезами
        (`_wait_with_diagnostics`: `wait(timeout<=0.025)` до общего предела,
        между срезами вычитывая stderr), поэтому замер — все срезы самого
        `stop()`: длительность и вернулся ли срез без TimeoutExpired.
        Ожидания фонового владельца после `stop()` в замер не входят.
        """
        child = self.process._process
        waits: list[tuple[float, bool]] = []
        if child is not None:
            original = child.wait

            def timed(timeout: float | None = None) -> int:
                started = time.perf_counter()
                exited = False
                try:
                    code = original(timeout=timeout)
                    exited = True
                    return code
                finally:
                    waits.append((time.perf_counter() - started, exited))

            child.wait = timed  # type: ignore[method-assign]
        started = time.perf_counter()
        self.process.stop()
        total = time.perf_counter() - started
        during_stop = list(waits)
        if not self.loop.wait_for(lambda: self.process.drained, 30):
            raise RuntimeError("Проигрыватель не освободил свои ресурсы после остановки")
        return child, during_stop, total


def player_journal_tail(lines: int = 8) -> list[str]:
    """Parent-owned player diagnostics from this check's isolated journal."""
    path = paths.logs_dir() / "mda.log"
    try:
        records = path.read_text(encoding="utf-8", errors="replace").splitlines()
        return [line for line in records if "mediadl.watch.player" in line][-lines:]
    except OSError:
        return []


def watch_episode(
    report: Report, player: HiddenPlayer, journal: ProxyJournal,
    what: str, clip: Path, seconds: float,
) -> bool:
    """Открыть ролик при спрятанном окне и наблюдать. ``True`` — выжил."""
    mark = journal.mark()
    seen = len(player.on_monitor)
    opened = player.open(str(clip))
    started_at = player.process.position
    report.check(
        f"{what}: ролик открылся при спрятанном окне", opened,
        f"crashed: {player.crashes}; журнал: {journal.warnings_since(mark)}",
    )
    if opened:
        player.watch(seconds)

    survived = report.check(
        f"{what}: {seconds:.0f} с при спрятанном окне — ни одного падения",
        not player.crashes and player.same_process(),
        f"crashed: {player.crashes}, перезапусков: {player.process._restarts}; "
        f"журнал: {journal.warnings_since(mark)}",
    )
    shown = player.on_monitor[seen:]
    report.check(
        f"{what}: окно mpv ни разу не оказалось на мониторе человека", not shown,
        f"замечено {len(shown)} раз, например {shown[:3]}",
    )
    if not survived:
        for line in player_journal_tail():
            report.note(f"mda.log player: {line}")
        return False

    played = player.process.position - started_at
    return report.check(
        f"{what}: ролик идёт, пока окно спрятано",
        opened and played >= seconds * PLAYED_SHARE,
        f"за {seconds:.0f} с проиграно {played:.1f} с",
    )


def report_stop(
    report: Report, player: HiddenPlayer, journal: ProxyJournal, title: str,
) -> float | None:
    """Остановить и вынести приговор.

    Возвращает, сколько длился штатный выход; пусто — сам не вышел.
    """
    mark = journal.mark()
    child, waits, total = player.stop()
    limit = player_proxy.STOP_TIMEOUT_SECONDS
    if not report.check(f"{title}: к остановке процесс жив", child is not None):
        return None

    code = child.returncode
    report.check(
        f"{title}: проигрыватель вышел сам с кодом 0", code == 0,
        f"код {code}",
    )
    # Честный критерий для ожидания срезами: последний срез `stop()`
    # дождался выхода, а сумма всех срезов уложилась в предел.
    waited = sum(duration for duration, _exited in waits)
    exited = bool(waits) and waits[-1][1]
    report.check(
        f"{title}: выход быстрее предела stop() ({limit:.2f} с)",
        exited and waited < limit,
        f"срезов ожидания {len(waits)}, всего {waited:.3f} с, "
        f"выход дождались: {'да' if exited else 'нет'}",
    )
    snatched = [line for line in journal.warnings_since(mark) if "не завершился сам" in line]
    report.check(
        f"{title}: в журнале нет «не завершился сам, снимаю»", not snatched,
        f"{snatched}",
    )
    if not exited or code != 0:
        report.note(f"{title}: сам за {limit:.2f} с не вышел — снят, код {code}")
        return None

    exit_time = waited
    report.check(
        f"{title}: предел stop() хотя бы вдвое больше штатного выхода",
        exit_time * STOP_MARGIN <= limit,
        f"выход {exit_time:.3f} с, предел {limit:.2f} с",
    )
    report.note(
        f"{title}: штатный выход {exit_time:.3f} с после QUIT, вся остановка "
        f"{total:.3f} с, код {code}"
    )
    return exit_time


def main() -> int:
    arguments = parse_arguments()
    report = Report("Спрятанный проигрыватель: открытие ролика и остановка")
    if sys.platform != "win32":
        report.note("проверка про оконную процедуру Windows: здесь проверять нечего")
        return report.finish()
    if not require_components(report):
        return report.finish()

    report.section("Ролики")
    first = SANDBOX / "серия 1.mkv"
    second = SANDBOX / "серия 2.mkv"
    for clip, size in ((first, "640x360"), (second, "854x480")):
        trouble = clip_with_tracks(clip, seconds=CLIP_SECONDS, size=size)
        if not report.check(f"FFmpeg собрал «{clip.name}» ({size})", not trouble, trouble):
            return report.finish()

    loop = Loop()
    journal = ProxyJournal()
    exits: list[float] = []

    report.section("Оверлей спрятан с самого начала, открыт ролик")
    player = HiddenPlayer(loop)
    if not report.check("окно mpv найдено, процедура подменена", player.start(),
                        f"нет окна за {WINDOW_TIMEOUT} с"):
        player.process.stop()
        return report.finish()
    if watch_episode(report, player, journal, "первая серия", first, WATCH_SECONDS):
        report.section("Смена серии при спрятанном окне")
        watch_episode(report, player, journal, "вторая серия", second, SECOND_WATCH_SECONDS)
    report.note(
        f"окно опрошено {player.samples} раз; видимым свёрнутым — "
        f"{player.minimised}, видимым на стоянке за экранами — {player.parked}, "
        f"дольше всего видимым подряд — {player.longest_visible * 1000:.0f} мс"
    )

    report.section("Штатная остановка")
    measured = report_stop(report, player, journal, "остановка")
    if measured is not None:
        exits.append(measured)

    for number in range(2, arguments.rounds + 1):
        report.section(f"Ещё один выход, круг {number}")
        player = HiddenPlayer(loop)
        if not report.check(f"круг {number}: окно mpv найдено", player.start()):
            player.process.stop()
            continue
        watch_episode(report, player, journal, f"круг {number}", first, ROUND_WATCH_SECONDS)
        measured = report_stop(report, player, journal, f"круг {number}")
        if measured is not None:
            exits.append(measured)

    report.section("Замер штатного выхода")
    if exits:
        report.note(
            "штатный выход, с: " + ", ".join(f"{value:.3f}" for value in exits)
            + f"; наибольший {max(exits):.3f} с при пределе "
            f"{player_proxy.STOP_TIMEOUT_SECONDS:.2f} с"
        )
    else:
        report.note("ни одного штатного выхода: замерить нечего")
    return report.finish()


if __name__ == "__main__":
    sys.exit(main())
