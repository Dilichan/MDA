"""Исправления после тестировщика 2: про зависшую MDA человек узнаёт и без терминала.

Что видит человек на Linux. Ярлык рабочего стола запускает MDA без
терминала: всё, что напечатано в stderr, уходит в журнал сеанса. Если
каталог данных занят зависшим экземпляром, второй запуск обязан сказать
об этом видимо — окном KDE (SteamOS Desktop Mode), окном GNOME или хотя бы
уведомлением — и оставить строку в `launch.log` для поддержки (коммиты
48bb2e7, c241d63: `app/main.py`, `_tell_linux_desktop`,
`_refuse_second_start`, `utils/logging.write_once`).

Требования:

* программы пробуются по очереди: `kdialog`, `zenity`, `notify-send`;
  программы нет (`OSError` при запуске) — следующая; запустилась — дальше не
  идём;
* текст доходит до программы целиком, одним аргументом, без разбора
  оболочкой: кавычки, `$`, обратные кавычки и перевод строки — как есть;
* программа получает окружение `processes.foreign_env()`: собранное
  приложение не навязывает ей свои библиотеки Qt;
* служба Gaming Mode (`MDA_BROWSER_PLAYER=1`) окон не показывает — её слова
  доходят через Decky; без `DISPLAY` и `WAYLAND_DISPLAY` показывать негде;
* отказ второго запуска — строка уровня ERROR в настоящий `launch.log`
  каталога данных, неизменный журнал владельца, окно с тем же текстом,
  что ушёл в stderr, и код 1. Что журнал процесса при этом не
  перенастраивается и не ротируется, проверяет
  `test_journal_regression_r3.py`.

Настоящие здесь `subprocess.Popen`, `exec`, `sh` и файловая система;
программы сообщений — сценарии `sh`, которые записывают, с чем их
запустили. Окна на экран не выходят.
"""

from __future__ import annotations

import subprocess
import sys
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SRC = ROOT / "src"

linux_only = pytest.mark.skipif(
    not sys.platform.startswith("linux"), reason="программы сообщений рабочего стола — Linux"
)

MESSENGERS = ("kdialog", "zenity", "notify-send")
# Текст, который оболочка разобрала бы по-своему: кавычки, подстановки,
# маска файлов, разделитель команд и перевод строки.
TRICKY = "Приложение \"MDA\" — 'зависло': $HOME, `id`, $(touch {marker}); * и\nвторая строка"


def _program(seen: Path, name: str) -> str:
    """Программа сообщений: записывает окружение, потом аргументы — последним, целиком."""
    out = seen / name
    return (
        "#!/bin/sh\n"
        f"/usr/bin/env > '{out}.env'\n"
        f"printf '%s\\0' \"$@\" > '{out}.args.new' && /bin/mv '{out}.args.new' '{out}.args'\n"
    )


class _Desktop:
    """Рабочий стол Linux: каталог программ в PATH и шпион за настоящим `Popen`."""

    def __init__(self, root: Path, monkeypatch, present: tuple[str, ...]) -> None:
        self.tools = root / "bin"
        self.seen = root / "seen"
        self.marker = root / "оболочка-разобрала-текст"
        for folder in (self.tools, self.seen):
            folder.mkdir()
        for name in present:
            program = self.tools / name
            program.write_text(_program(self.seen, name), encoding="utf-8")
            program.chmod(0o755)
        monkeypatch.setenv("PATH", str(self.tools))
        monkeypatch.setenv("DISPLAY", ":0")
        monkeypatch.delenv("WAYLAND_DISPLAY", raising=False)
        monkeypatch.delenv("MDA_BROWSER_PLAYER", raising=False)

        # Шпион, а не заглушка: запуск настоящий, отказ «нет программы» — от ядра.
        self.attempts: list[tuple[list[str], object]] = []
        real_popen = subprocess.Popen

        def spy(args, *rest, **options):
            try:
                process = real_popen(args, *rest, **options)
            except OSError as error:
                self.attempts.append(([str(part) for part in args], error))
                raise
            self.attempts.append(([str(part) for part in args], process))
            return process

        monkeypatch.setattr(subprocess, "Popen", spy)

    def started(self) -> list[str]:
        return [args[0] for args, outcome in self.attempts if not isinstance(outcome, OSError)]

    def tried(self) -> list[str]:
        return [args[0] for args, _outcome in self.attempts]

    def told(self, name: str) -> list[str]:
        """С какими аргументами программа запустилась — после её выхода."""
        for args, outcome in self.attempts:
            if args[0] == name and not isinstance(outcome, OSError):
                outcome.wait(timeout=30)
        record = self.seen / f"{name}.args"
        return record.read_bytes().decode("utf-8").split("\0")[:-1] if record.exists() else []

    def environment(self, name: str) -> dict[str, str]:
        lines = (self.seen / f"{name}.env").read_text(encoding="utf-8").splitlines()
        return dict(line.split("=", 1) for line in lines if "=" in line)


def _tell(text: str) -> None:
    from mediadl.app import main as app_main

    app_main._tell_linux_desktop(text)


@linux_only
@pytest.mark.parametrize(
    ("present", "expected_tried", "shown_by"),
    [
        (MESSENGERS, ["kdialog"], "kdialog"),
        (("zenity", "notify-send"), ["kdialog", "zenity"], "zenity"),
        (("notify-send",), ["kdialog", "zenity", "notify-send"], "notify-send"),
    ],
    ids=["KDE", "GNOME", "только уведомления"],
)
def test_desktop_message_goes_to_the_first_program_that_exists(
    present, expected_tried, shown_by, tmp_path, monkeypatch
):
    """Ключевое требование: сообщение показывает первая из kdialog, zenity, notify-send, что есть.

    SteamOS Desktop Mode — KDE с `kdialog`; GNOME — `zenity`; у остальных
    есть хотя бы `notify-send`. Программы нет — пробуется следующая; одна
    запустилась — остальные не нужны: два окна об одном и том же человеку
    не нужны.
    """
    desktop = _Desktop(tmp_path, monkeypatch, present)
    text = TRICKY.format(marker=desktop.marker)

    _tell(text)

    assert desktop.tried() == expected_tried and desktop.started() == [shown_by], (
        f"есть программы {list(present)}: пробовались {desktop.tried()}, запустились {desktop.started()}"
    )
    expected = {
        "kdialog": ["--title", "MDA", "--error", text],
        "zenity": ["--error", "--title=MDA", f"--text={text}"],
        "notify-send": ["MDA", text],
    }[shown_by]
    told = desktop.told(shown_by)
    assert told == expected, f"{shown_by} получил {told!r} вместо {expected!r}"
    assert not desktop.marker.exists(), "текст сообщения разобрала оболочка: подстановка $(…) выполнилась"


@linux_only
def test_no_desktop_program_is_not_a_crash(tmp_path, monkeypatch):
    """Ключевое требование: ни одной программы сообщений нет — запуск не падает, пробованы все три."""
    desktop = _Desktop(tmp_path, monkeypatch, ())

    _tell("Приложение уже запущено, но не отвечает.")

    assert desktop.tried() == list(MESSENGERS) and desktop.started() == []


@linux_only
def test_desktop_program_gets_the_environment_without_the_bundled_libraries(tmp_path, monkeypatch):
    """Ключевое требование: программа сообщений запускается с окружением `foreign_env`.

    Собранное PyInstaller приложение направляет `LD_LIBRARY_PATH` на свои
    библиотеки Qt, а прежнее значение прячет в `LD_LIBRARY_PATH_ORIG`.
    `kdialog`, получив чужой Qt, падает — и человек не видит ничего.
    """
    desktop = _Desktop(tmp_path, monkeypatch, MESSENGERS)
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setenv("LD_LIBRARY_PATH", "/tmp/.mount_MDA/_internal")
    monkeypatch.setenv("LD_LIBRARY_PATH_ORIG", "/usr/lib/steamrt")
    monkeypatch.setenv("QT_QUICK_BACKEND", "software")

    _tell("Приложение уже запущено, но не отвечает.")

    assert desktop.told("kdialog"), "kdialog не запустился"
    environment = desktop.environment("kdialog")
    assert environment.get("LD_LIBRARY_PATH") == "/usr/lib/steamrt", (
        f"kdialog получил LD_LIBRARY_PATH={environment.get('LD_LIBRARY_PATH')!r} — библиотеки сборки"
    )
    assert "LD_LIBRARY_PATH_ORIG" not in environment and "QT_QUICK_BACKEND" not in environment
    assert environment.get("DISPLAY") == ":0"


@linux_only
@pytest.mark.parametrize(
    ("variables", "case"),
    [
        ({"DISPLAY": ":0", "MDA_BROWSER_PLAYER": "1"}, "служба Gaming Mode"),
        ({}, "нет ни DISPLAY, ни WAYLAND_DISPLAY"),
    ],
    ids=["служба", "без-экрана"],
)
def test_no_desktop_program_where_there_is_nothing_to_show_on(variables, case, tmp_path, monkeypatch):
    """Ключевое требование: служба Gaming Mode и сеанс без экрана программ сообщений не запускают.

    Служба говорит с человеком через Decky: окно `kdialog` поверх игры в
    Gaming Mode некому закрыть. Без `DISPLAY` и `WAYLAND_DISPLAY` окну негде
    появиться — запуск программы оставил бы только ошибку в журнале сеанса.
    """
    desktop = _Desktop(tmp_path, monkeypatch, MESSENGERS)
    monkeypatch.delenv("DISPLAY", raising=False)
    for name, value in variables.items():
        monkeypatch.setenv(name, value)

    _tell("Приложение уже запущено, но не отвечает.")

    assert desktop.tried() == [], f"{case}: запущены {desktop.tried()}"


@linux_only
def test_wayland_session_alone_is_enough_to_show_the_message(tmp_path, monkeypatch):
    """Обратная сторона проверки выше: сеанс Wayland без X — показывать есть где."""
    desktop = _Desktop(tmp_path, monkeypatch, MESSENGERS)
    monkeypatch.delenv("DISPLAY", raising=False)
    monkeypatch.setenv("WAYLAND_DISPLAY", "wayland-0")

    _tell("Приложение уже запущено, но не отвечает.")

    assert desktop.started() == ["kdialog"]


# ------------------------------------------------- отказ второго запуска


# Второй запуск с ярлыка: настоящий `main()`. Вместо `Application` — стенд,
# до которого второй запуск доходит только в части `create()`: дальше замок.
_SHORTCUT = r'''
import sys

from PySide6.QtCore import QCoreApplication

from mediadl.app import main as app_main


class StandApplication:
    qt_app = None

    def create(self, arguments):
        self.qt_app = QCoreApplication.instance() or QCoreApplication(list(arguments))
        return self.qt_app

    def attach(self, _boot):
        raise AssertionError("второй запуск прошёл замок")


def no_bootstrap():
    raise AssertionError("второй запуск дошёл до подготовки")


app_main.Application = StandApplication
app_main.bootstrap = no_bootstrap
sys.exit(app_main.main([sys.argv[0], *sys.argv[1:]]))
'''

# Зависший владелец: держит замок каталога данных (flock, номер в файле), а
# канала передачи окна у него нет — на просьбу показаться не отвечает никто.
_HUNG_OWNER = r'''
import fcntl
import os
import sys
import time

lock, ready, stop = sys.argv[1:4]
os.makedirs(os.path.dirname(lock), exist_ok=True)
descriptor = os.open(lock, os.O_RDWR | os.O_CREAT, 0o600)
fcntl.flock(descriptor, fcntl.LOCK_EX)
os.ftruncate(descriptor, 0)
os.write(descriptor, str(os.getpid()).encode("ascii"))
open(ready, "w").close()
while not os.path.exists(stop):
    time.sleep(0.1)
'''


@linux_only
def test_shortcut_next_to_a_hung_owner_tells_the_person_and_the_journal(tmp_path, monkeypatch):
    """Ключевое требование: ярлык при зависшем владельце — окно KDE с полным текстом, строка ERROR и код 1.

    Путь человека в SteamOS Desktop Mode: MDA висит, держа каталог данных,
    и не отвечает на просьбу показаться. Он жмёт ярлык ещё раз. Второй
    запуск — отдельный процесс без терминала: настоящий `main()`, настоящий
    `_show_fatal_dialog` и `_tell_linux_desktop`, настоящий `launch.log` в
    каталоге данных. Человек видит окно `kdialog` с тем же текстом, что ушёл
    в stderr, целиком (с переводом строки), поддержка — строку ERROR в
    отдельном журнале, журнал владельца не меняется, ярлык — ненулевой код.
    """
    data = tmp_path / "home" / ".local" / "share"
    runtime = tmp_path / "run-user"
    runtime.mkdir(mode=0o700)
    journal = data / "MDA" / "logs" / "mda.log"
    journal.parent.mkdir(parents=True)
    owner_line = "2026-10-06 09:00:00.000 | INFO     | mediadl.queue | - | - | строка владельца"
    journal.write_text(owner_line + "\n", encoding="utf-8")
    owner_bytes = journal.read_bytes()
    desktop = _Desktop(tmp_path, monkeypatch, MESSENGERS)
    stand = tmp_path / "shortcut.py"
    stand.write_text(_SHORTCUT, encoding="utf-8")
    ready, stop = tmp_path / "owner-ready", tmp_path / "owner-stop"
    environment = {
        "PATH": str(desktop.tools),
        "HOME": str(tmp_path / "home"),
        "XDG_DATA_HOME": str(data),
        "XDG_RUNTIME_DIR": str(runtime),
        "PYTHONPATH": str(SRC),
        "QT_QPA_PLATFORM": "offscreen",
        "DISPLAY": ":0",
        "LANG": "C.UTF-8",
    }
    owner = subprocess.Popen(
        [sys.executable, "-c", _HUNG_OWNER, str(data / "MDA" / ".mda-single-instance.lock"), str(ready), str(stop)]
    )
    try:
        deadline = time.monotonic() + 30
        while not ready.exists():
            assert owner.poll() is None and time.monotonic() < deadline, "владелец не взял замок"
            time.sleep(0.05)

        shortcut = subprocess.run(
            [sys.executable, str(stand)], env=environment,
            capture_output=True, text=True, encoding="utf-8", timeout=120, check=False,
        )

        printed = shortcut.stderr.split("Критическая ошибка: ", 1)[1].rstrip("\n") if (
            "Критическая ошибка: " in shortcut.stderr
        ) else ""
        assert shortcut.returncode == 1 and printed, (
            f"второй запуск вышел с кодом {shortcut.returncode}, stderr: {shortcut.stderr[-2000:]}"
        )
        # Окно показывает программа, которую второй запуск не ждёт: её запись — факт.
        record = desktop.seen / "kdialog.args"
        deadline = time.monotonic() + 30
        while not record.exists() and time.monotonic() < deadline:
            time.sleep(0.05)
        told = record.read_bytes().decode("utf-8").split("\0")[:-1] if record.exists() else []
        assert told == ["--title", "MDA", "--error", printed], (
            f"человеку без терминала показано {told!r}, а сообщение было {printed!r}"
        )
        assert journal.read_bytes() == owner_bytes, "второй запуск изменил журнал владельца"
        assert {path.name for path in journal.parent.iterdir()} == {
            "mda.log", "launch.log", ".launch.lock", "crash.log"
        }
        # Настоящий main включает faulthandler до Qt и замка. Штатный отказ
        # не является падением и не должен оставлять аварийный стек.
        assert journal.with_name("crash.log").read_bytes() == b""
        lines = journal.with_name("launch.log").read_text(encoding="utf-8").splitlines()
        assert len(lines) == 1 and "| ERROR" in lines[0] and lines[0].endswith(
            "Второй запуск не получил приложение: владелец замка не ответил"
        ), f"в launch.log: {lines}"
        assert not desktop.marker.exists()
    finally:
        stop.write_bytes(b"")
        owner.wait(timeout=30)
