"""Финальный критик 4: второй запуск рядом с зависшим владельцем, у которого есть канал.

Настоящие здесь оба процесса и вся связь между ними:

* владелец — отдельный процесс с настоящим `SingleInstance.acquire()`: он
  занимает замок каталога данных (flock и номер в файле на Linux,
  именованный мьютекс на Windows) и открывает настоящий канал передачи окна
  (`QLocalServer`) — ровно как приложение при запуске. Потом его поток
  интерфейса зависает: цикл событий Qt больше не крутится, и просьбу
  показаться не обработает никто;
* второй запуск — отдельный процесс с настоящим `main()`; вместо
  `Application` стенд, до которого второй запуск доходит только в части
  `create()`, а подготовка (`bootstrap`) запрещена.

Прежняя проверка зависшего владельца
(`tests/regression/test_desktop_message_regression_r3.py`) брала владельца без
канала. Настоящая зависшая MDA канал имеет: она открыла его при запуске,
до того как зависнуть, — и ядро принимает подключение к нему в очередь,
не спрашивая владельца.
"""

from __future__ import annotations

import subprocess
import sys
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SRC = ROOT / "src"

# Владелец: настоящий замок и настоящий канал, затем зависший поток интерфейса.
_HUNG_OWNER_WITH_CHANNEL = r'''
import os
import sys
import time

from PySide6.QtCore import QCoreApplication

from mediadl.app.single_instance import SingleInstance

ready, stop = sys.argv[1:3]
application = QCoreApplication([sys.argv[0]])
guard = SingleInstance()
if not guard.acquire():
    sys.exit(3)
if guard._server is None:
    sys.exit(4)          # канал не открылся — это не тот случай
open(ready, "w").close()
# Поток интерфейса завис: цикл событий не крутится, просьбу показаться
# не обработает никто, но замок и слушающий канал на месте.
while not os.path.exists(stop):
    time.sleep(0.1)
'''

# Второй запуск с ярлыка: настоящий `main()`. Окно отказа на Windows —
# системное `MessageBoxW`; на экран человека его не пускаем, а записываем.
_SHORTCUT = r'''
import sys
from pathlib import Path

from PySide6.QtCore import QCoreApplication

from mediadl.app import main as app_main


class StandApplication:
    qt_app = None

    def create(self, arguments):
        self.qt_app = QCoreApplication.instance() or QCoreApplication(list(arguments))
        return self.qt_app

    def attach(self, _boot):
        raise AssertionError("второй запуск прошёл замок")


shown = Path(sys.argv[1])
reached = Path(sys.argv[2]) if len(sys.argv) > 2 else None


def no_bootstrap():
    # Второй запуск занял замок и пошёл готовить приложение: дальше — окно.
    if reached is not None:
        reached.write_text("подготовка", encoding="utf-8")
    raise SystemExit(7)


def record_dialog(message):
    shown.write_text(message, encoding="utf-8")


app_main.Application = StandApplication
app_main.bootstrap = no_bootstrap
if sys.platform == "win32":
    app_main._show_fatal_dialog = record_dialog
sys.exit(app_main.main([sys.argv[0]]))
'''

# Программа сообщений рабочего стола Linux: записывает аргументы.
_KDIALOG = "#!/bin/sh\nprintf '%s\\0' \"$@\" > '{out}.new' && /bin/mv '{out}.new' '{out}'\n"


def _environment(tmp_path: Path) -> dict[str, str]:
    import os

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
        environment.update({
            "HOME": str(tmp_path / "home"),
            "XDG_DATA_HOME": str(tmp_path / "home" / ".local" / "share"),
            "XDG_CONFIG_HOME": str(tmp_path / "home" / ".config"),
            "XDG_RUNTIME_DIR": str(runtime),
            "DISPLAY": ":0",
        })
    return environment


@pytest.mark.skipif(
    not (sys.platform == "win32" or sys.platform.startswith("linux")),
    reason="замок и канал — Windows и Linux",
)
def test_shortcut_next_to_a_hung_owner_with_a_channel_is_not_silent(tmp_path):
    """CF4-2. Ключевое требование: ярлык при зависшей MDA не уходит молча — слова человеку и код 1.

    Что видит человек. MDA зависла (поток интерфейса стоит), держит каталог
    данных; окна не видно. Он жмёт ярлык ещё раз — и ещё. Не происходит
    ничего: ни окна, ни сообщения «Приложение уже запущено, но не
    отвечает. Закройте MDA через диспетчер задач», ни строки в журнале.
    Сообщение и код 1 приходят, только если у зависшей MDA нет канала
    передачи окна, — а он у неё есть.

    Причина. `app/main.py:103-119`: «ответил ли владелец» решает
    `SingleInstance.wake_running_instance()` (`app/single_instance.py:301-
    311`), а он считает ответом само подключение и запись в канал. Ядро
    принимает подключение к слушающему сокету (Linux) и к ожидающему
    экземпляру именованного канала (Windows) в очередь, не спрашивая
    владельца, и запись уходит в буфер. Зависший владелец «отвечает»
    всегда, и второй запуск выходит с кодом 0 по ветке «окно показано».
    Факт, который знает ответ, — отклик самого владельца: `_on_connection`
    (`single_instance.py:329-341`) обрабатывает просьбу в цикле событий, и
    до этого второй запуск не узнаёт ничего.
    """
    environment = _environment(tmp_path)
    shown = tmp_path / "окно-отказа.txt"
    kdialog_record = tmp_path / "kdialog.args"
    if sys.platform != "win32":
        tools = tmp_path / "bin"
        tools.mkdir()
        program = tools / "kdialog"
        program.write_text(_KDIALOG.format(out=kdialog_record), encoding="utf-8")
        program.chmod(0o755)
        environment["PATH"] = f"{tools}:/usr/bin:/bin"

    owner_script = tmp_path / "owner.py"
    owner_script.write_text(_HUNG_OWNER_WITH_CHANNEL, encoding="utf-8")
    stand = tmp_path / "shortcut.py"
    stand.write_text(_SHORTCUT, encoding="utf-8")
    ready, stop = tmp_path / "owner-ready", tmp_path / "owner-stop"

    owner = subprocess.Popen(
        [sys.executable, str(owner_script), str(ready), str(stop)], env=environment
    )
    try:
        deadline = time.monotonic() + 60
        while not ready.exists():
            assert owner.poll() is None, f"владелец не занял замок и канал (код {owner.returncode})"
            assert time.monotonic() < deadline, "владелец не занял замок и канал за минуту"
            time.sleep(0.05)

        shortcut = subprocess.run(
            [sys.executable, str(stand), str(shown)], env=environment,
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=180, check=False,
        )

        if sys.platform == "win32":
            told = shown.read_text(encoding="utf-8") if shown.exists() else ""
        else:
            # Окно показывает программа, которую второй запуск не ждёт: её
            # запись — факт. Код 1 означает, что она уже запущена.
            deadline = time.monotonic() + 30
            while shortcut.returncode == 1 and not kdialog_record.exists():
                if time.monotonic() > deadline:
                    break
                time.sleep(0.05)
            told = (
                kdialog_record.read_bytes().decode("utf-8")
                if kdialog_record.exists() else ""
            )
        assert shortcut.returncode == 1 and "не отвечает" in told, (
            "MDA зависла, держа каталог данных и канал передачи окна; человек нажал ярлык — "
            f"второй запуск вышел с кодом {shortcut.returncode}, окно отказа: {told!r}. "
            "Подключение к каналу зависшего владельца принято ядром в очередь, и это "
            "сочтено ответом: человек не увидел ничего. stderr: "
            f"{shortcut.stderr[-1500:]!r}"
        )
    finally:
        stop.write_bytes(b"")
        owner.wait(timeout=60)


# Владелец, который выходит: замок и канал на месте, цикл событий уже окончен
# (останавливает загрузки, выходит из комнаты). Как только кто-то постучался
# в канал, он заканчивает выход — процесс уходит, замок освобождает ядро.
_QUITTING_OWNER = r'''
import os
import select
import sys

from PySide6.QtCore import QCoreApplication

from mediadl.app.single_instance import SingleInstance

ready, stop = sys.argv[1:3]
application = QCoreApplication([sys.argv[0]])
guard = SingleInstance()
if not guard.acquire() or guard._server is None:
    sys.exit(3)
open(ready, "w").close()
listening = int(guard._server.socketDescriptor())
while not os.path.exists(stop):
    knocked, _, _ = select.select([listening], [], [], 0.1)
    if knocked:
        break
os._exit(0)
'''


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="стук в канал виден через select — Linux")
def test_shortcut_while_the_previous_instance_is_quitting_opens_the_app(tmp_path):
    """CF4-2 (второй путь). Ключевое требование: ярлык, нажатый во время выхода MDA, открывает MDA.

    Что видит человек. Он выбрал «Выход» в трее и сразу щёлкнул ярлык
    (передумал или перезапускает приложение после смены настройки). MDA при
    выходе ещё несколько секунд останавливает загрузки и выходит из
    комнаты — замок и канал у неё до последнего мгновения. Щелчок не даёт
    ничего: окна нет ни сейчас, ни через секунду, когда прежний процесс уже
    ушёл. Приходится щёлкать снова.

    Причина та же, что у зависшего владельца: `app/main.py:103-119` и
    `app/single_instance.py:301-311` считают «ответил» по принятому ядром
    подключению. Выходящий владелец просьбу показаться уже не обработает
    (его цикл событий окончен), а второй запуск, решив, что окно показано,
    уходит с кодом 0. Факт, который знает ответ, — отклик владельца или
    освобождённый им замок; ждать его стоит, пока владелец жив (как уже
    сделано для службы, `wait_for_release`).
    """
    environment = _environment(tmp_path)
    tools = tmp_path / "bin"
    tools.mkdir()
    program = tools / "kdialog"
    program.write_text(_KDIALOG.format(out=tmp_path / "kdialog.args"), encoding="utf-8")
    program.chmod(0o755)
    environment["PATH"] = f"{tools}:/usr/bin:/bin"

    owner_script = tmp_path / "owner.py"
    owner_script.write_text(_QUITTING_OWNER, encoding="utf-8")
    stand = tmp_path / "shortcut.py"
    stand.write_text(_SHORTCUT, encoding="utf-8")
    ready, stop = tmp_path / "owner-ready", tmp_path / "owner-stop"
    shown, reached = tmp_path / "окно-отказа.txt", tmp_path / "дошёл-до-подготовки"

    owner = subprocess.Popen(
        [sys.executable, str(owner_script), str(ready), str(stop)], env=environment
    )
    try:
        deadline = time.monotonic() + 60
        while not ready.exists():
            assert owner.poll() is None, f"владелец не занял замок и канал (код {owner.returncode})"
            assert time.monotonic() < deadline, "владелец не занял замок и канал за минуту"
            time.sleep(0.05)

        shortcut = subprocess.run(
            [sys.executable, str(stand), str(shown), str(reached)], env=environment,
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=180, check=False,
        )
        owner_code = owner.wait(timeout=60)
    finally:
        stop.write_bytes(b"")
        if owner.poll() is None:
            owner.wait(timeout=60)

    assert owner_code == 0, "владелец не заметил стука в канал"
    assert reached.exists(), (
        "прежняя MDA выходила и ушла, как только второй запуск постучался в канал; второй "
        f"запуск вышел с кодом {shortcut.returncode}, не заняв освободившийся замок: окна "
        "нет ни у кого. stderr: "
        f"{shortcut.stderr[-1500:]!r}"
    )
