"""«Открыть» и «Показать в папке» под Linux.

Что видит человек: нажал «Открыть» у скачанного ролика — проигрыватель
открылся, а интерфейс MDA при этом не замер. Нажал «Показать в папке» —
файловый менеджер открылся с выделенным файлом, даже если в имени ролика
запятая, пробел или кириллица. Нет файлового менеджера по D-Bus —
открывается хотя бы папка.

Собранное приложение подкладывает свои библиотеки через
``LD_LIBRARY_PATH``; чужая программа, получившая их, падает или рисуется
криво. ``utils/processes.foreign_env`` отдаёт окружение без них.

Заглушки ``subprocess`` повторяют договор настоящих: программы нет —
``FileNotFoundError``; ``run`` возвращает ``CompletedProcess`` с кодом
возврата и байтами в ``stderr``, если не просили текст; долгий ответ —
``TimeoutExpired``. ``shutil.which`` подменяется вместе с ними и отвечает
о том же мире: программа найдена тогда и только тогда, когда её запуск
не бросает ``FileNotFoundError``. ``os.name`` подменяется только внутри
``app_controller``: на нём держится сам ``pathlib``.
"""

from __future__ import annotations

import logging
import os
import shutil
import subprocess
import sys
import textwrap
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit
from urllib.request import url2pathname

import pytest

from mediadl.ui.controllers import app_controller
from mediadl.utils import processes

ROOT = Path(__file__).resolve().parents[2]
SRC = ROOT / "src"

ON_LINUX = sys.platform.startswith("linux")

linux_only = pytest.mark.skipif(not ON_LINUX, reason="настоящее окружение Linux")

DBUS_ERROR = (
    b"Error org.freedesktop.DBus.Error.ServiceUnknown: The name "
    b"org.freedesktop.FileManager1 was not provided by any .service files"
)

# Имя, на котором ломается всё, что собирает адрес файла руками: запятая
# разделяет элементы `array:string:` у dbus-send, `%` и `#` значат своё в
# адресе, пробел и кириллица в адресе не пишутся как есть. Знаки,
# запрещённые в именах Windows, не берутся: проверка идёт на обеих системах.
TRICKY_NAME = "50% скидка, финал #1 [x];&'.mp4"


def _wait_for(condition: Callable[[], bool], seconds: float) -> bool:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if condition():
            return True
        time.sleep(0.02)
    return condition()


class _Process:
    """Запущенная программа: помнит, ждали ли её."""

    def __init__(self, args: list[str]) -> None:
        self.args = args
        self.pid = 4242
        self.returncode: int | None = None
        self.waited = False

    def poll(self) -> int | None:
        return self.returncode

    def wait(self, timeout: float | None = None) -> int:
        self.waited = True
        self.returncode = 0
        return 0

    def communicate(self, *_args: Any, **_kwargs: Any) -> tuple[None, None]:
        self.waited = True
        self.returncode = 0
        return None, None


class _System:
    """Программы «этой машины» и чем они отвечают ``run``.

    ``answers``: имя программы → код возврата или ``"timeout"``.
    Программы, которой нет в словаре, на машине нет.

    Настоящая система отвечает одинаково на оба вопроса: «есть ли
    программа» (``shutil.which``) и «запусти её» (``subprocess``). Заглушка
    обязана так же: ``which`` находит программу ровно тогда, когда ``run`` и
    ``Popen`` её запускают, а не бросают ``FileNotFoundError``. Иначе
    ``which`` смотрел бы настоящий ``PATH`` машины проверки — на Windows
    ``dbus-send`` там нет, — и проверка описывала бы машину, на которой
    программа одновременно есть и нет.
    """

    def __init__(self, answers: dict[str, int | str]) -> None:
        self.answers = answers
        self.started: list[dict[str, Any]] = []
        self.processes: list[_Process] = []
        self.ran: list[dict[str, Any]] = []
        self.looked_up: list[str] = []
        self.block_run: threading.Event | None = None
        self.run_finished = threading.Event()
        self.run_timed_out = False
        self.run_thread: threading.Thread | None = None

    def which(self, command: str, mode: int = os.F_OK | os.X_OK, path: str | None = None) -> str | None:
        """``shutil.which`` этой машины: путь к программе, если её можно запустить."""
        self.looked_up.append(command)
        if command not in self.answers:
            return None
        return f"/usr/bin/{command}"

    def popen(self, args: list[str], **kwargs: Any) -> _Process:
        self.started.append({"args": list(args), **kwargs})
        if args[0] not in self.answers:
            raise FileNotFoundError(2, "No such file or directory", args[0])
        process = _Process(list(args))
        self.processes.append(process)
        return process

    def run(self, args: list[str], **kwargs: Any) -> subprocess.CompletedProcess[Any]:
        self.ran.append({"args": list(args), **kwargs})
        self.run_thread = threading.current_thread()
        try:
            if self.block_run is not None and not self.block_run.wait(10):
                self.run_timed_out = True
            if args[0] not in self.answers:
                raise FileNotFoundError(2, "No such file or directory", args[0])
            answer = self.answers[args[0]]
            if answer == "timeout":
                raise subprocess.TimeoutExpired(args, kwargs.get("timeout") or 0)
            text = bool(kwargs.get("text") or kwargs.get("encoding"))
            stderr: str | bytes = DBUS_ERROR if answer else b""
            if text:
                stderr = stderr.decode()
            empty: str | bytes = "" if text else b""
            return subprocess.CompletedProcess(args, int(answer), stdout=empty, stderr=stderr)
        finally:
            self.run_finished.set()


@pytest.fixture
def system(monkeypatch: pytest.MonkeyPatch) -> Callable[..., _System]:
    def install(**answers: int | str) -> _System:
        fake = _System({name.replace("_", "-"): code for name, code in answers.items()})
        monkeypatch.setattr(subprocess, "Popen", fake.popen)
        monkeypatch.setattr(subprocess, "run", fake.run)
        monkeypatch.setattr(shutil, "which", fake.which)
        return fake

    return install


class _PosixOs:
    """``os`` для ``app_controller``, каким он бывает под Linux."""

    name = "posix"

    def __getattr__(self, attribute: str) -> Any:
        return getattr(os, attribute)

    @staticmethod
    def startfile(*_args: Any, **_kwargs: Any) -> None:
        raise AssertionError("под Linux позвали os.startfile")


@pytest.fixture
def controller(settings, database, tmp_path):
    from mediadl.app.bootstrap import BootstrapResult

    boot = BootstrapResult(
        settings=settings,
        database=database,
        log_path=tmp_path / "app.log",
        ffmpeg_path=None,
        ffprobe_path=None,
    )
    return app_controller.AppController(boot)


@pytest.fixture
def linux_desktop(monkeypatch: pytest.MonkeyPatch, controller) -> app_controller.AppController:
    """Контроллер в окружении Linux: ``sys.platform`` и ``os.name`` его модуля."""
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(app_controller, "os", _PosixOs())
    return controller


@pytest.fixture
def video(tmp_path: Path) -> Path:
    folder = tmp_path / "Видео с пробелом"
    folder.mkdir()
    target = folder / TRICKY_NAME
    target.write_bytes(b"\0" * 16)
    return target


# ------------------------------------------------------------------ окружение чужой программы


@pytest.fixture
def frozen_linux(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(sys, "frozen", True, raising=False)


class TestForeignEnvironment:
    """Чужая программа получает окружение человека, а не упаковщика."""

    @pytest.mark.usefixtures("frozen_linux")
    def test_the_original_library_path_comes_back(self, monkeypatch):
        """Ключевое требование: в собранном виде ``LD_LIBRARY_PATH`` — прежний, человека.

        PyInstaller направил его на свои библиотеки, а прежнее значение
        спрятал в ``LD_LIBRARY_PATH_ORIG``. Остальное окружение — как есть.
        """
        monkeypatch.setenv("LD_LIBRARY_PATH", "/tmp/_MEIq1w2e3/lib")
        monkeypatch.setenv("LD_LIBRARY_PATH_ORIG", "/usr/local/lib:/opt/свои/lib")
        monkeypatch.setenv("MDA_PROBE", "значение человека")

        env = processes.foreign_env()

        assert env is not None, "в собранном виде под Linux окружение не исправлено"
        assert env.get("LD_LIBRARY_PATH") == "/usr/local/lib:/opt/свои/lib", (
            f"чужая программа получит LD_LIBRARY_PATH={env.get('LD_LIBRARY_PATH')!r}, "
            "а не прежний путь человека"
        )
        assert "LD_LIBRARY_PATH_ORIG" not in env, "служебная переменная упаковщика уехала дальше"
        assert env["MDA_PROBE"] == "значение человека", "окружение человека потеряно"

    @pytest.mark.usefixtures("frozen_linux")
    def test_without_original_the_bundle_path_is_dropped(self, monkeypatch):
        """У человека ``LD_LIBRARY_PATH`` не было — у чужой программы его тоже нет."""
        monkeypatch.setenv("LD_LIBRARY_PATH", "/tmp/_MEIq1w2e3/lib")
        monkeypatch.delenv("LD_LIBRARY_PATH_ORIG", raising=False)

        env = processes.foreign_env()

        assert env is not None
        assert "LD_LIBRARY_PATH" not in env, (
            f"чужая программа получила библиотеки упаковщика: {env.get('LD_LIBRARY_PATH')}"
        )

    @pytest.mark.usefixtures("frozen_linux")
    def test_own_environment_is_left_alone(self, monkeypatch):
        """Окружение самого приложения не меняется: ему эти библиотеки и нужны."""
        monkeypatch.setenv("LD_LIBRARY_PATH", "/tmp/_MEIq1w2e3/lib")
        monkeypatch.setenv("LD_LIBRARY_PATH_ORIG", "/usr/local/lib")

        processes.foreign_env()

        assert os.environ["LD_LIBRARY_PATH"] == "/tmp/_MEIq1w2e3/lib", (
            "foreign_env переписала окружение самого приложения"
        )
        assert os.environ["LD_LIBRARY_PATH_ORIG"] == "/usr/local/lib"

    def test_from_sources_nothing_is_changed(self, monkeypatch):
        """Из исходников ``LD_LIBRARY_PATH`` принадлежит человеку: ``None``.

        Сценарий — приложение рисует видеокартой: своего
        ``QT_QUICK_BACKEND`` оно не ставило. Это предусловие, а не
        послабление: с программной отрисовкой ``foreign_env`` и из
        исходников отдаёт окружение — без этой переменной, — и ответ уже не
        ``None``. Переменная, оставленная в процессе чужой проверкой,
        подменила бы сценарий: так проверка падала в полном прогоне.
        """
        monkeypatch.setattr(sys, "platform", "linux")
        monkeypatch.delattr(sys, "frozen", raising=False)
        monkeypatch.delenv("QT_QUICK_BACKEND", raising=False)
        monkeypatch.setenv("LD_LIBRARY_PATH", "/home/u/свои")

        assert processes.foreign_env() is None

    def test_windows_has_nothing_to_fix(self, monkeypatch):
        """Windows библиотеки так не ищет: ``None`` и в собранном виде."""
        monkeypatch.setattr(sys, "platform", "win32")
        monkeypatch.setattr(sys, "frozen", True, raising=False)
        monkeypatch.setenv("LD_LIBRARY_PATH_ORIG", "/usr/local/lib")

        assert processes.foreign_env() is None


# ------------------------------------------------------------------ запуск без ожидания


class TestLaunchDetached:
    """``launch_detached`` запускает чужую программу и не ждёт её."""

    def test_streams_are_detached_and_env_is_foreign(self, system, monkeypatch):
        """Потоки отвязаны, окружение — из ``foreign_env``, процесс не ждут."""
        fake = system(xdg_open=0)
        foreign = {"LD_LIBRARY_PATH": "/usr/local/lib", "HOME": "/home/u"}
        monkeypatch.setattr(processes, "foreign_env", lambda: foreign)

        processes.launch_detached(["xdg-open", "/home/u/ролик.mp4"])

        assert len(fake.started) == 1
        call = fake.started[0]
        assert call["args"] == ["xdg-open", "/home/u/ролик.mp4"]
        assert call.get("env") is foreign, "окружение чужой программы — не из foreign_env"
        for stream in ("stdin", "stdout", "stderr"):
            assert call.get(stream) == subprocess.DEVNULL, f"{stream} не отвязан: {call.get(stream)}"
        assert not fake.processes[0].waited, "запущенную программу ждали"

    def test_missing_program_is_an_oserror(self, system):
        """Программы нет — ``OSError``, как обещано: его ловит вызывающий."""
        system()

        with pytest.raises(OSError):
            processes.launch_detached(["xdg-open", "/home/u/ролик.mp4"])

    def test_a_real_child_runs_on_after_the_call(self, tmp_path: Path, capfd):
        """Ключевое требование: вызов возвращается, пока программа ещё работает.

        Настоящий дочерний процесс ждёт, пока проверка разрешит ему
        закончить. Жди ``launch_detached`` его конца — разрешение не пришло
        бы никогда, и процесс закончил бы сам через двадцать секунд, к
        возврату вызова. Вывод программы не должен попасть в наш: потоки
        отвязаны.
        """
        started, release, done = (tmp_path / name for name in ("started", "release", "done"))
        program = textwrap.dedent(
            """
            import sys, time
            from pathlib import Path

            started, release, done = (Path(arg) for arg in sys.argv[1:4])
            started.write_text("1")
            print("ВЫВОД-РЕБЁНКА-В-STDOUT", flush=True)
            print("ВЫВОД-РЕБЁНКА-В-STDERR", file=sys.stderr, flush=True)
            deadline = time.monotonic() + 20
            while not release.exists() and time.monotonic() < deadline:
                time.sleep(0.05)
            done.write_text("1")
            """
        )

        processes.launch_detached(
            [sys.executable, "-c", program, str(started), str(release), str(done)]
        )
        returned_while_running = not done.exists()
        release.write_text("1")

        assert _wait_for(done.exists, 60), "дочерний процесс так и не закончил"
        assert returned_while_running, "launch_detached вернулась только после конца программы"
        assert started.exists()
        captured = capfd.readouterr()
        assert "ВЫВОД-РЕБЁНКА" not in captured.out + captured.err, (
            "вывод чужой программы попал в потоки приложения"
        )

    @linux_only
    def test_a_real_child_gets_the_original_library_path(self, tmp_path: Path, monkeypatch):
        """Ключевое требование: настоящая чужая программа видит ``LD_LIBRARY_PATH`` человека."""
        monkeypatch.setattr(sys, "frozen", True, raising=False)
        monkeypatch.setenv("LD_LIBRARY_PATH", "/nonexistent/_MEIq1w2e3")
        monkeypatch.setenv("LD_LIBRARY_PATH_ORIG", "/opt/библиотеки-человека")
        report = tmp_path / "env.txt"
        program = (
            "import os, sys; open(sys.argv[1], 'w', encoding='utf-8').write("
            "os.environ.get('LD_LIBRARY_PATH', '<нет>') + '|' "
            "+ os.environ.get('LD_LIBRARY_PATH_ORIG', '<нет>'))"
        )

        processes.launch_detached([sys.executable, "-c", program, str(report)])

        assert _wait_for(report.exists, 60), "дочерний процесс не отчитался"
        assert _wait_for(lambda: "|" in report.read_text(encoding="utf-8"), 10)
        seen = report.read_text(encoding="utf-8")
        assert seen == "/opt/библиотеки-человека|<нет>", (
            f"дочерний процесс видит LD_LIBRARY_PATH|LD_LIBRARY_PATH_ORIG = {seen!r}"
        )


# ------------------------------------------------------------------ «Открыть»


class TestOpenPathOnLinux:
    """«Открыть» под Linux отдаёт файл системе и не ждёт обработчика."""

    def test_xdg_open_is_launched_not_awaited(self, linux_desktop, system, video):
        """Ключевое требование: «Открыть» не блокирует интерфейс.

        ``xdg-open`` у части рабочих столов ждёт, пока закроется
        проигрыватель. Через блокирующий ``subprocess.run`` интерфейс MDA
        замирал на всё время просмотра.
        """
        fake = system(xdg_open=0)

        assert linux_desktop.openPath(str(video)) is True

        assert fake.ran == [], f"«Открыть» позвало блокирующий run: {fake.ran}"
        assert [call["args"] for call in fake.started] == [["xdg-open", str(video)]]
        assert not fake.processes[0].waited, "обработчик файла ждали"

    def test_no_xdg_open_is_a_quiet_false(self, linux_desktop, system, video):
        """Нет ``xdg-open`` — ``False``, без исключения в слот QML."""
        system()

        assert linux_desktop.openPath(str(video)) is False

    def test_missing_file_starts_nothing(self, linux_desktop, system, tmp_path):
        fake = system(xdg_open=0)

        assert linux_desktop.openPath(str(tmp_path / "нет такого.mp4")) is False
        assert fake.started == []


# ------------------------------------------------------------------ «Показать в папке»


def _items_of(call: dict[str, Any]) -> list[str]:
    """Элементы ``array:string:`` так, как их разберёт dbus-send: по запятым."""
    arrays = [arg for arg in call["args"] if arg.startswith("array:string:")]
    assert len(arrays) == 1, f"ожидался один список файлов: {call['args']}"
    return arrays[0][len("array:string:"):].split(",")


class TestShowInFileManager:
    """Выделить файл по D-Bus, не вышло — открыть папку."""

    @pytest.mark.usefixtures("linux_desktop")
    def test_file_manager_is_asked_over_dbus(self, system, video, monkeypatch):
        """Вопрос — ``org.freedesktop.FileManager1.ShowItems`` в сессионной шине."""
        fake = system(dbus_send=0, xdg_open=0)
        foreign = {"PATH": "/usr/bin"}
        monkeypatch.setattr(processes, "foreign_env", lambda: foreign)

        app_controller._show_in_file_manager(video)

        assert len(fake.ran) == 1, f"dbus-send звали {len(fake.ran)} раз"
        args = fake.ran[0]["args"]
        assert args[0] == "dbus-send"
        assert "--session" in args
        assert "--dest=org.freedesktop.FileManager1" in args
        assert "/org/freedesktop/FileManager1" in args
        assert "org.freedesktop.FileManager1.ShowItems" in args
        assert fake.ran[0].get("env") is foreign, "dbus-send получил окружение упаковщика"
        assert fake.started == [], "файл выделен, а папка всё равно открыта отдельно"

    @pytest.mark.usefixtures("linux_desktop")
    def test_comma_in_the_name_stays_one_file(self, system, video):
        """Ключевое требование: имя с запятой — один файл, а не два.

        dbus-send делит ``array:string:`` по запятым. Без кодирования ролик
        «50% скидка, финал» превращался в два несуществующих файла, и
        менеджер не выделял ничего. Пробел, кириллица, ``%`` и ``#``
        кодируются тоже: это адрес, а не путь.
        """
        fake = system(dbus_send=0, xdg_open=0)

        app_controller._show_in_file_manager(video)

        items = _items_of(fake.ran[0])
        assert len(items) == 1, f"имя с запятой разбито на {len(items)}: {items}"
        uri = items[0]
        assert uri.isascii(), f"в адресе остались не-ASCII знаки: {uri}"
        assert " " not in uri, f"в адресе пробел: {uri}"
        parts = urlsplit(uri)
        assert parts.scheme == "file", uri
        assert not parts.fragment and not parts.query, f"# или ? не закодированы: {uri}"
        assert Path(url2pathname(parts.path)) == video.absolute(), (
            f"адрес {uri} указывает не на {video}"
        )

    @pytest.mark.usefixtures("linux_desktop")
    @pytest.mark.parametrize(
        "dbus_send", [1, "timeout", None], ids=["менеджер не ответил", "долгий ответ", "нет dbus-send"]
    )
    def test_without_file_manager_the_folder_opens(self, system, video, dbus_send):
        """Ключевое требование: не выделилось — открывается хотя бы папка."""
        answers: dict[str, int | str] = {"xdg_open": 0}
        if dbus_send is not None:
            answers["dbus_send"] = dbus_send
        fake = system(**answers)

        app_controller._show_in_file_manager(video)

        assert [call["args"] for call in fake.started] == [["xdg-open", str(video.parent)]], (
            f"после отказа D-Bus папка не открылась: {fake.started}"
        )
        assert not fake.processes[0].waited, "файловый менеджер, открывший папку, ждали"

    @pytest.mark.usefixtures("linux_desktop")
    def test_nothing_at_all_is_not_an_exception(self, system, video):
        """Нет ни dbus-send, ни xdg-open — функция тихо заканчивается (она в своём потоке)."""
        fake = system()

        app_controller._show_in_file_manager(video)

        assert [call["args"][0] for call in fake.started] == ["xdg-open"], (
            f"без D-Bus папку даже не пробовали открыть: {fake.started}"
        )


class TestRevealDoesNotWait:
    """«Показать в папке» под Linux не держит интерфейс."""

    def test_reveal_returns_while_dbus_is_still_busy(self, linux_desktop, system, video):
        """Ключевое требование: ответ файлового менеджера ждут не в потоке интерфейса.

        Менеджер может ещё только запускаться, и dbus-send ждёт его до пяти
        секунд. Заглушка ``run`` держит ответ, пока проверка не отпустит;
        отпускаем только после возврата ``revealInExplorer``. Жди он
        ответа сам — заглушка простояла бы свои десять секунд и
        отметила это.
        """
        fake = system(dbus_send=0, xdg_open=0)
        fake.block_run = threading.Event()

        returned = linux_desktop.revealInExplorer(str(video))
        fake.block_run.set()

        assert returned is True
        assert fake.run_finished.wait(30), "dbus-send так и не позвали"
        assert not fake.run_timed_out, "revealInExplorer ждала ответа файлового менеджера"
        assert fake.run_thread is not threading.main_thread(), "D-Bus спрашивали в потоке интерфейса"
        assert _items_of(fake.ran[0])[0].startswith("file://")


def _join_reveal_threads() -> None:
    """Дождаться потока «Показать в папке», если его запустили.

    ``Thread.start`` возвращается, когда поток уже в ``threading.enumerate``:
    запущенный поток здесь найдётся наверняка, без гадания по времени.
    """
    for thread in threading.enumerate():
        if thread.name == "reveal":
            thread.join(30)


class TestRevealSaysNoWhenNothingCanOpen:
    """Нечем открыть папку — «Показать в папке» честно отвечает «нет»."""

    def test_without_both_programs_the_answer_is_false(self, linux_desktop, system, video, caplog):
        """Ключевое требование: нет ни dbus-send, ни xdg-open — ``False``, запуска нет, ERROR в журнале.

        Что видит человек: нажал «Показать в папке» на машине без
        файлового менеджера. Раньше ответ был «да», работа уходила в поток,
        там обе программы не находились — и ничего не происходило, ни на
        экране, ни в ответе кнопке. Теперь кнопка получает отказ сразу, а в
        журнале остаётся причина. Ответ дают до потока: заглушка ``Popen``
        и ``run`` записали бы даже неудачную попытку запуска.
        """
        fake = system()
        caplog.set_level(logging.DEBUG, logger=app_controller.__name__)

        returned = linux_desktop.revealInExplorer(str(video))
        _join_reveal_threads()

        assert returned is False, "нечем открыть папку, а revealInExplorer ответила «да»"
        assert fake.ran == [] and fake.started == [], (
            f"при отказе всё равно пробовали запускать: run={fake.ran}, Popen={fake.started}"
        )
        assert {"dbus-send", "xdg-open"} <= set(fake.looked_up), (
            f"наличие программ не спросили: {fake.looked_up}"
        )
        errors = [record for record in caplog.records
                  if record.name == app_controller.__name__ and record.levelno >= logging.ERROR]
        assert errors, "отказ «нечем открыть папку» не попал в журнал уровнем ERROR"

    @pytest.mark.parametrize("present", ["dbus_send", "xdg_open"])
    def test_one_program_is_enough(self, linux_desktop, system, video, present):
        """Хватает одной из двух: без D-Bus папку откроет xdg-open, без xdg-open — выделит менеджер."""
        fake = system(**{present: 0})

        assert linux_desktop.revealInExplorer(str(video)) is True
        _join_reveal_threads()
        assert fake.ran or fake.started, "ответ «да», а открыть папку так и не попробовали"
