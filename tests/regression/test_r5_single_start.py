"""Финальный критик 5: щелчок по ярлыку, пока владелец замка уходит или поднимается.

Настоящие здесь все процессы и вся связь между ними:

* прежний владелец — отдельный процесс с настоящим `SingleInstance.acquire()`
  (flock и номер в файле замка на Linux, именованный мьютекс на Windows) и
  настоящим каналом передачи окна (`QLocalServer`). Он уходит: служба Gaming
  Mode уступает окну, обычная MDA закрывается из трея. Замок и канал у него
  до последнего мгновения, а просьбы показаться он уже не обрабатывает. Или
  он ещё поднимается: замок и канал заняты, а цикл событий не заработал;
* два запуска с ярлыка — отдельные процессы с настоящим `main()`. Вместо
  `Application` стенд, до которого запуск доходит только в части `create()`.
  Подготовка (`bootstrap`) у стенда означает «замок наш, окно открывает этот
  запуск»: с этого мгновения он живой владелец — цикл событий крутится, и на
  просьбу показаться его канал откликается, как у настоящей MDA, пока
  проверка не скажет закончить.

Окно отказа на Windows — системное `MessageBoxW`; на экран человека его не
пускаем, а записываем. На Linux его показывает программа рабочего стола
(`kdialog`); вместо неё — запись аргументов. Вторая улика на обеих системах —
строка «Второй запуск не получил приложение» в `mda.log`.
"""

from __future__ import annotations

import ast
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SRC = ROOT / "src"

# Предохранитель на процессы стенда: каждый из них отвечает за доли секунды,
# дольше — только если что-то зависло. Решения проверка принимает по фактам
# (файлы-отметки, коды завершения), срок лишь обрывает ожидание.
FUSE_SECONDS = 120.0

# Служба Gaming Mode: настоящий замок и канал; просьба показаться для неё —
# «уступи окну» (`app/main.py`: `guard.activated.connect(qt_app.quit)`). Уступая,
# она ещё останавливает загрузки и выходит из комнаты — замок и канал при
# этом у неё, цикл событий уже окончен. Как только кто-то ещё постучался в
# канал, она заканчивает выход.
_SERVICE_OWNER = r'''
import os
import select
import sys

from PySide6.QtCore import QCoreApplication

from mediadl.app.single_instance import SingleInstance

# sys.argv[1] — ключ службы: по нему `owner_is_service` узнаёт её в /proc.
ready, stopping, stop = sys.argv[2:5]
application = QCoreApplication([sys.argv[0]])
guard = SingleInstance()
if not guard.acquire() or guard._server is None:
    sys.exit(3)
guard.activated.connect(application.quit)
open(ready, "w").close()
application.exec()
open(stopping, "w").close()
listening = int(guard._server.socketDescriptor())
while not os.path.exists(stop):
    knocked, _, _ = select.select([listening], [], [], 0.1)
    if knocked:
        break
os._exit(0)
'''

# Служба, которая ещё поднимается: замок и канал заняты первым делом
# (`app/main.py`: `guard.acquire()` до `bootstrap()`), а цикл событий
# заработает только после подготовки и сборки контроллеров. Холодный запуск
# AppImage на Steam Deck — десятки секунд. Достартовав, служба ведёт себя как
# настоящая: просьба показаться — «уступи окну», и она уходит.
_COLD_SERVICE = r'''
import os
import sys
import time

from PySide6.QtCore import QCoreApplication

from mediadl.app.single_instance import SingleInstance

# sys.argv[1] — ключ службы: по нему `owner_is_service` узнаёт её в /proc.
ready, cold = sys.argv[2], float(sys.argv[3])
application = QCoreApplication([sys.argv[0]])
guard = SingleInstance()
if not guard.acquire() or guard._server is None:
    sys.exit(3)
guard.activated.connect(application.quit)
open(ready, "w").close()
# Подготовка, проверка компонентов, сборка контроллеров: просьбу показаться
# обработать пока некому.
time.sleep(cold)
application.exec()
os._exit(0)
'''

# Сколько поднимается служба в проверке холодного запуска. Это сценарий, а не
# решение: больше срока, который второй запуск ждёт отклика сейчас (30 с), и
# меньше худшего честного запуска службы, который проект называет сам
# (`SERVICE_START_LIMIT` бэкенда Decky — «первый запуск AppImage с карты
# памяти и `yt-dlp --version`»).
COLD_START_SECONDS = 40.0

# Обычная MDA, которая закрывается из трея: замок и канал на месте, цикл
# событий уже окончен — просьбу показаться не обработает никто. Уходит, когда
# проверка скажет.
_QUITTING_OWNER = r'''
import os
import sys
import time

from PySide6.QtCore import QCoreApplication

from mediadl.app.single_instance import SingleInstance

ready, stop = sys.argv[1:3]
application = QCoreApplication([sys.argv[0]])
guard = SingleInstance()
if not guard.acquire() or guard._server is None:
    sys.exit(3)
open(ready, "w").close()
while not os.path.exists(stop):
    time.sleep(0.05)
os._exit(0)
'''

# Запуск с ярлыка: настоящий `main()`.
_SHORTCUT = r'''
import sys
import time
from pathlib import Path

from PySide6.QtCore import QCoreApplication, QEventLoop

from mediadl.app import main as app_main
from mediadl.app import single_instance

shown, reached, knocked, finish = (Path(item) for item in sys.argv[1:5])


class StandApplication:
    qt_app = None

    def create(self, arguments):
        self.qt_app = QCoreApplication.instance() or QCoreApplication(list(arguments))
        return self.qt_app

    def attach(self, _boot):
        raise AssertionError("стенд не доходит до окна")


def owner_from_now_on():
    # Замок наш: этот запуск открывает окно. Дальше он живой владелец — цикл
    # событий крутится, канал откликается на просьбы показаться.
    reached.write_text("подготовка", encoding="utf-8")
    application = QCoreApplication.instance()
    while not finish.exists():
        application.processEvents(QEventLoop.ProcessEventsFlag.AllEvents, 50)
        time.sleep(0.02)
    raise SystemExit(7)


original_knock = single_instance.SingleInstance._knock


def knock_and_note(self):
    # Наблюдение, а не подмена: стук настоящий, отметка — после него.
    socket = original_knock(self)
    knocked.write_text("постучался", encoding="utf-8")
    return socket


def record_dialog(message):
    shown.write_text(message, encoding="utf-8")


single_instance.SingleInstance._knock = knock_and_note
app_main.Application = StandApplication
app_main.bootstrap = owner_from_now_on
if sys.platform == "win32":
    app_main._show_fatal_dialog = record_dialog
sys.exit(app_main.main([sys.argv[0]]))
'''

# Программа сообщений рабочего стола Linux: дописывает аргументы каждого вызова.
_KDIALOG = "#!/bin/sh\nprintf '%s\\0' \"$@\" >> '{out}'\n"


def _environment(tmp_path: Path) -> dict[str, str]:
    environment = {
        "PYTHONPATH": str(SRC),
        "QT_QPA_PLATFORM": "offscreen",
        "LANG": "C.UTF-8",
        "PYTHONIOENCODING": "utf-8",
    }
    if sys.platform == "win32":
        for name in ("SYSTEMROOT", "WINDIR", "PATH", "TEMP", "TMP", "USERPROFILE"):
            if name in os.environ:
                environment[name] = os.environ[name]
        environment["LOCALAPPDATA"] = str(tmp_path / "localappdata")
        environment["APPDATA"] = str(tmp_path / "appdata")
    else:
        runtime = tmp_path / "run-user"
        runtime.mkdir(mode=0o700)
        tools = tmp_path / "bin"
        tools.mkdir()
        program = tools / "kdialog"
        program.write_text(_KDIALOG.format(out=tmp_path / "kdialog.args"), encoding="utf-8")
        program.chmod(0o755)
        environment.update({
            "HOME": str(tmp_path / "home"),
            "XDG_DATA_HOME": str(tmp_path / "home" / ".local" / "share"),
            "XDG_CONFIG_HOME": str(tmp_path / "home" / ".config"),
            "XDG_RUNTIME_DIR": str(runtime),
            "DISPLAY": ":0",
            "PATH": f"{tools}:/usr/bin:/bin",
        })
    return environment


def _journal(tmp_path: Path) -> str:
    if sys.platform == "win32":
        log = tmp_path / "localappdata" / "MDA" / "logs" / "mda.log"
    else:
        log = tmp_path / "home" / ".local" / "share" / "MDA" / "logs" / "mda.log"
    return log.read_text(encoding="utf-8", errors="replace") if log.exists() else ""


class _Shortcut:
    """Один щелчок по ярлыку: процесс с настоящим `main()` и его отметки."""

    def __init__(self, tmp_path: Path, name: str, environment: dict[str, str], finish: Path) -> None:
        self.name = name
        self.shown = tmp_path / f"окно-отказа-{name}.txt"
        self.reached = tmp_path / f"окно-открывает-{name}"
        self.knocked = tmp_path / f"постучался-{name}"
        stand = tmp_path / "shortcut.py"
        if not stand.exists():
            stand.write_text(_SHORTCUT, encoding="utf-8")
        self.process = subprocess.Popen(
            [sys.executable, str(stand), str(self.shown), str(self.reached),
             str(self.knocked), str(finish)],
            env=environment, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        )

    def told(self, tmp_path: Path) -> str:
        """Что этот запуск сказал человеку окном отказа."""
        if sys.platform == "win32":
            return self.shown.read_text(encoding="utf-8") if self.shown.exists() else ""
        record = tmp_path / "kdialog.args"
        return record.read_bytes().decode("utf-8", "replace") if record.exists() else ""

    def stderr(self) -> str:
        if self.process.poll() is None:
            return ""
        return self.process.stderr.read().decode("utf-8", "replace")[-1500:] if self.process.stderr else ""


def _wait(condition, what: str) -> None:
    deadline = time.monotonic() + FUSE_SECONDS
    while not condition():
        assert time.monotonic() < deadline, f"не дождались за {FUSE_SECONDS:.0f} с: {what}"
        time.sleep(0.05)


def _winner_and_loser(first: _Shortcut, second: _Shortcut) -> tuple[_Shortcut, _Shortcut]:
    """Кто открыл окно и кто решал после него — по фактам, а не по времени."""
    def settled() -> bool:
        for winner, loser in ((first, second), (second, first)):
            if winner.reached.exists() and loser.process.poll() is not None:
                return True
        both_gone = first.process.poll() is not None and second.process.poll() is not None
        assert not both_gone or first.reached.exists() or second.reached.exists(), (
            "оба запуска завершились, и ни один не занял освободившийся замок: окна нет ни у "
            f"кого. Коды {first.process.returncode} и {second.process.returncode}; stderr: "
            f"{first.stderr()!r} / {second.stderr()!r}"
        )
        return False

    _wait(settled, "один запуск открыл окно, второй принял решение")
    if first.reached.exists() and second.process.poll() is not None:
        return first, second
    return second, first


def _finish(finish: Path, *processes: subprocess.Popen) -> None:
    finish.write_bytes(b"")
    for process in processes:
        if process.poll() is None:
            try:
                process.wait(timeout=FUSE_SECONDS)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()


def _assert_not_told_it_hangs(tmp_path: Path, winner: _Shortcut, loser: _Shortcut, story: str) -> None:
    told = loser.told(tmp_path)
    journal = _journal(tmp_path)
    assert loser.process.returncode == 0 and "не отвечает" not in told, (
        f"{story} Окно открыл щелчок «{winner.name}», а щелчок «{loser.name}» вышел с кодом "
        f"{loser.process.returncode} и сказал человеку: {told!r}. Новый владелец замка жив и "
        "откликается, а второй запуск о нём не спросил: решил, что «владелец не ответил», "
        "раз ушёл прежний. Совет «закройте MDA через диспетчер задач» снимает только что "
        f"открытое окно. stderr: {loser.stderr()!r}"
    )
    assert "Второй запуск не получил приложение" not in journal, (
        f"{story} В mda.log записан отказ второму запуску, хотя окно открыто: "
        f"{journal[-800:]!r}"
    )


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="служба Gaming Mode — Linux")
def test_two_clicks_during_service_handover_open_one_window_without_false_refusal(tmp_path):
    """CF5-1. Ключевое требование: второй щелчок, пока служба уступает окну, не пугает человека отказом.

    Что видит человек. Steam Deck, Desktop Mode, служба MDA работает (её
    поднял Decky). Он щёлкает значок MDA. Служба принимает просьбу и уступает
    окну: останавливает загрузки, выходит из комнаты — это секунды, и окна всё
    это время нет. Человек щёлкает ещё раз. Через мгновение после ухода
    службы открывается окно MDA — и рядом с ним окно ошибки «Приложение уже
    запущено, но не отвечает. Закройте MDA через диспетчер задач и запустите
    снова»; в `mda.log` — «служба не уступила место окну». Последовав
    совету, человек закрывает открывшееся окно.

    Причина. Оба запуска ждут замок службы; его берёт один, второй решает
    по одному факту — «прежний владелец умер, а замок не мой»:
    `app/single_instance.py:302-303` (`wait_for_release`: `return
    self.acquire()`) и `:358-359` (`ask_owner`: `"released" if
    self.acquire() else "silent"`). Отсюда `"silent"` и
    `_refuse_second_start` (`app/main.py:114-124`). Нового владельца — живой
    MDA, которая откликнулась бы на просьбу показаться, — никто не спрашивает.
    """
    environment = _environment(tmp_path)
    owner_script = tmp_path / "service.py"
    owner_script.write_text(_SERVICE_OWNER, encoding="utf-8")
    ready, stopping, stop = tmp_path / "служба-готова", tmp_path / "служба-уступает", tmp_path / "стоп"
    finish = tmp_path / "закончить"

    service = subprocess.Popen(
        [sys.executable, str(owner_script), "--service", str(ready), str(stopping), str(stop)],
        env=environment,
    )
    first = second = None
    try:
        _wait(lambda: ready.exists() or service.poll() is not None, "служба заняла замок и канал")
        assert ready.exists(), f"служба не заняла замок и канал (код {service.returncode})"

        first = _Shortcut(tmp_path, "первый", environment, finish)
        # Служба приняла просьбу первого щелчка и уступает: её цикл событий окончен.
        _wait(lambda: stopping.exists() or service.poll() is not None,
              "служба приняла просьбу первого щелчка")
        assert stopping.exists(), f"служба ушла, не приняв просьбу (код {service.returncode})"

        second = _Shortcut(tmp_path, "второй", environment, finish)
        # Второй щелчок постучался — служба доделала выход и ушла. Родитель
        # службы (systemd) забирает её сразу; `poll()` делает то же, иначе
        # номер мёртвой службы ещё числился бы живым зомби.
        _wait(lambda: service.poll() is not None, "служба ушла после стука второго щелчка")
        winner, loser = _winner_and_loser(first, second)
    finally:
        stop.write_bytes(b"")
        processes = [item.process for item in (first, second) if item is not None]
        _finish(finish, *processes)
        if service.poll() is None:
            service.wait(timeout=FUSE_SECONDS)

    _assert_not_told_it_hangs(
        tmp_path, winner, loser,
        "Служба уступала окну, человек щёлкнул значок дважды.",
    )


@pytest.mark.skipif(
    not (sys.platform == "win32" or sys.platform.startswith("linux")),
    reason="замок и канал — Windows и Linux",
)
def test_two_clicks_while_previous_mda_quits_open_one_window_without_false_refusal(tmp_path):
    """CF5-1 (Windows и обычная MDA). Ключевое требование: второй щелчок во время выхода MDA не пугает отказом.

    Что видит человек. Он выбрал «Выход» в трее и сразу щёлкнул ярлык — окна
    нет (прежняя MDA ещё останавливает загрузки), и он щёлкает снова. Прежняя
    MDA уходит; окно открывает первый из двух запусков. Второй — на Windows
    через полминуты, на Linux сразу — показывает «Приложение уже запущено, но
    не отвечает. Закройте MDA через диспетчер задач и запустите снова» поверх
    уже открытого окна; в `mda.log` — «владелец замка не ответил».

    Причина. `SingleInstance.ask_owner` (`app/single_instance.py:326-363`)
    стучится в канал один раз — к прежнему владельцу. Тот ушёл, замок взял
    соседний запуск, а этот так и ждёт отклика от закрытого соединения: на
    Windows номера владельца в файле замка нет, и цикл крутится до
    `HANDOVER_LIMIT_SECONDS` (`app/main.py:36`), на Linux он сразу решает
    «умер, замок не мой» (`:358-359`). Нового владельца, который откликнулся
    бы, никто не спрашивает → `"silent"` → `_refuse_second_start`.
    """
    environment = _environment(tmp_path)
    owner_script = tmp_path / "owner.py"
    owner_script.write_text(_QUITTING_OWNER, encoding="utf-8")
    ready, stop = tmp_path / "владелец-готов", tmp_path / "стоп"
    finish = tmp_path / "закончить"

    owner = subprocess.Popen([sys.executable, str(owner_script), str(ready), str(stop)], env=environment)
    first = second = None
    try:
        _wait(lambda: ready.exists() or owner.poll() is not None, "владелец занял замок и канал")
        assert ready.exists(), f"владелец не занял замок и канал (код {owner.returncode})"

        first = _Shortcut(tmp_path, "первый", environment, finish)
        second = _Shortcut(tmp_path, "второй", environment, finish)
        # Оба постучались к уходящей MDA — она своё доделала и ушла.
        _wait(lambda: first.knocked.exists() and second.knocked.exists(),
              "оба щелчка постучались в канал прежней MDA")
        stop.write_bytes(b"")
        owner.wait(timeout=FUSE_SECONDS)

        winner, loser = _winner_and_loser(first, second)
    finally:
        stop.write_bytes(b"")
        processes = [item.process for item in (first, second) if item is not None]
        _finish(finish, *processes)
        if owner.poll() is None:
            owner.wait(timeout=FUSE_SECONDS)

    _assert_not_told_it_hangs(
        tmp_path, winner, loser,
        "Прежняя MDA закрывалась, человек щёлкнул ярлык дважды.",
    )


def _decky_service_start_limit() -> float:
    """Худший честный запуск службы — как его записал бэкенд Decky."""
    tree = ast.parse((ROOT / "linux" / "decky" / "main.py").read_text(encoding="utf-8"))
    for node in tree.body:
        if (
            isinstance(node, ast.Assign)
            and any(isinstance(target, ast.Name) and target.id == "SERVICE_START_LIMIT"
                    for target in node.targets)
        ):
            return float(ast.literal_eval(node.value))
    raise AssertionError("в linux/decky/main.py нет SERVICE_START_LIMIT")


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="служба Gaming Mode — Linux")
def test_click_while_the_service_cold_starts_opens_the_window_not_a_refusal(tmp_path):
    """CF5-2. Ключевое требование: щелчок по ярлыку, пока служба ещё поднимается, открывает окно.

    Что видит человек. Steam Deck включили сразу в Desktop Mode. Decky при
    старте поднимает службу MDA (`linux/decky/main.py`, `_main` →
    `_ensure_service`); холодный запуск AppImage с карты памяти — десятки
    секунд. Человек щёлкает значок MDA. Полминуты не происходит ничего, потом
    — «Приложение уже запущено, но не отвечает. Закройте MDA через диспетчер
    задач и запустите снова», в `mda.log` — «служба не уступила место окну».
    Ещё через несколько секунд служба достартовывает, видит в канале давно
    брошенную просьбу показаться и уходит сама: ни окна, ни службы.

    Причина. `app/main.py:105` ждёт отклика службы `HANDOVER_LIMIT_SECONDS`
    = 30 с (`:36`), а комментарий к сроку считает только остановку загрузок
    («до 8 с»). Служба занимает замок и канал раньше подготовки
    (`main.py:89-90` до `bootstrap()`), и отвечать ей нечем, пока не
    заработает цикл событий. Худший честный запуск той же службы проект
    оценивает сам — `SERVICE_START_LIMIT` = 90 с в бэкенде Decky. Срок
    предохранителя меньше худшего честного случая (CLAUDE.md, «Решения — по
    флагам, а не по времени», условие 3): живую службу, которая просто ещё
    готовится, второй запуск объявляет зависшей.
    """
    limit = _decky_service_start_limit()
    assert limit > COLD_START_SECONDS, (
        f"сценарий холодного запуска ({COLD_START_SECONDS:.0f} с) должен укладываться в худший "
        f"честный запуск службы ({limit:.0f} с)"
    )
    environment = _environment(tmp_path)
    service_script = tmp_path / "cold-service.py"
    service_script.write_text(_COLD_SERVICE, encoding="utf-8")
    ready, finish = tmp_path / "служба-заняла-замок", tmp_path / "закончить"

    service = subprocess.Popen(
        [sys.executable, str(service_script), "--service", str(ready), str(COLD_START_SECONDS)],
        env=environment,
    )
    shortcut = None
    try:
        _wait(lambda: ready.exists() or service.poll() is not None, "служба заняла замок и канал")
        assert ready.exists(), f"служба не заняла замок и канал (код {service.returncode})"

        shortcut = _Shortcut(tmp_path, "значок", environment, finish)
        # `service.poll()` — как systemd: ушедшую службу забирают сразу.
        _wait(
            lambda: (service.poll() is not None and shortcut.reached.exists())
            or shortcut.process.poll() is not None,
            "запуск с ярлыка открыл окно или завершился",
        )
    finally:
        processes = [shortcut.process] if shortcut is not None else []
        _finish(finish, *processes)
        try:
            service.wait(timeout=FUSE_SECONDS)
        except subprocess.TimeoutExpired:
            service.kill()
            service.wait()

    told = shortcut.told(tmp_path)
    assert shortcut.reached.exists() and "не отвечает" not in told, (
        f"Служба поднималась {COLD_START_SECONDS:.0f} с (худший честный запуск по самому "
        f"проекту — {limit:.0f} с); человек щёлкнул значок MDA. Запуск с ярлыка вышел с "
        f"кодом {shortcut.process.returncode}, окно не открыл и сказал: {told!r}. "
        f"Журнал: {_journal(tmp_path)[-600:]!r}. stderr: {shortcut.stderr()!r}"
    )
