"""Платформенные модули на Linux — договор этапа 1 (docs/LINUX_PLAN.md, разделы 4 и 12).

Пять обещаний, без которых приложение из исходников на Linux не живёт:
каталог данных по XDG, свои компоненты вместо Windows-сборок из
``vendor/``, снятие yt-dlp вместе с рабочим процессом, канал одиночного
запуска в своём каталоге и импорт каждого модуля без падения.

Windows-поведение закреплено другими проверками; здесь оно только
сторожится — чтобы ветка для Linux не задела его рядом.

Платформу продукт узнаёт по ``sys.platform`` — так написано правило в
``CLAUDE.md`` («Кроссплатформенность»: ``if sys.platform != "win32"``) и так
уже устроены ``utils/processes`` и ``app/single_instance``. Поэтому там, где
Linux можно изобразить на Windows, подставляется именно ``sys.platform``;
``os.name`` не трогается — на нём держится сам ``pathlib``.
"""

from __future__ import annotations

import contextlib
import importlib.util
import json
import os
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

from mediadl.services import components
from mediadl.utils import paths, processes

ROOT = Path(__file__).resolve().parents[2]
SRC = ROOT / "src"
PACKAGE = SRC / "mediadl"

ON_WINDOWS = sys.platform == "win32"
ON_LINUX = sys.platform.startswith("linux")

linux_only = pytest.mark.skipif(
    not ON_LINUX, reason="поведение Linux: на Windows его закрепляют свои проверки"
)
windows_only = pytest.mark.skipif(not ON_WINDOWS, reason="сторож поведения Windows")

# Настоящая функция каталога данных. Общая фикстура `isolated_app_data`
# подменяет `paths.app_data_dir` на каждый тест, а модуль проверок
# импортируется при сборе — раньше любой фикстуры.
REAL_APP_DATA_DIR = paths.app_data_dir


def _wait_for(condition: Callable[[], bool], seconds: float) -> bool:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if condition():
            return True
        time.sleep(0.05)
    return condition()


# ------------------------------------------------------------------ Б1


def _data_dir_from_scratch() -> Path:
    """Каталог данных, посчитанный заново: мимо кеша и мимо подмены фикстуры."""
    assert REAL_APP_DATA_DIR.__name__ == "app_data_dir", "в руках подмена, а не функция"
    with contextlib.suppress(AttributeError):
        paths.is_portable.cache_clear()
    function = getattr(REAL_APP_DATA_DIR, "__wrapped__", REAL_APP_DATA_DIR)
    return Path(function())


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Домашний каталог во временном месте; программа — без метки portable.txt."""
    folder = tmp_path / "дом"
    folder.mkdir()
    program = tmp_path / "программа"
    program.mkdir()
    monkeypatch.setenv("HOME", str(folder))
    monkeypatch.delenv("LOCALAPPDATA", raising=False)
    monkeypatch.delenv("MEDIADL_PORTABLE", raising=False)
    monkeypatch.delenv("XDG_DATA_HOME", raising=False)
    monkeypatch.setattr(paths, "executable_dir", lambda: program)
    return folder


@linux_only
class TestDataDirectoryFollowsXdg:
    """Каталог данных на Linux — там, где его ищут человек и система."""

    def test_xdg_data_home_is_honoured(self, home: Path, tmp_path: Path, monkeypatch):
        """Ключевое требование: на Linux данные лежат в ``$XDG_DATA_HOME/MDA``.

        Сейчас вне Windows без ``LOCALAPPDATA`` берётся ``~/.mda``
        (src/mediadl/utils/paths.py:176): скрытая папка в домашнем каталоге,
        которую не найдут ни человек, ни уборка рабочего стола, ни Flatpak.
        """
        xdg = tmp_path / "xdg-data"
        monkeypatch.setenv("XDG_DATA_HOME", str(xdg))

        found = _data_dir_from_scratch()

        assert found == xdg / "MDA", f"каталог данных {found}, а по XDG — {xdg / 'MDA'}"
        assert found.is_dir(), "каталог данных не создан"

    def test_without_xdg_it_is_local_share(self, home: Path):
        """Ключевое требование: без ``XDG_DATA_HOME`` — ``~/.local/share/MDA``.

        Это значение по умолчанию из спецификации XDG; сейчас вместо него
        ``~/.mda`` (src/mediadl/utils/paths.py:176).
        """
        found = _data_dir_from_scratch()

        assert found == home / ".local" / "share" / "MDA", f"каталог данных {found}"

    def test_empty_xdg_counts_as_unset(self, home: Path, monkeypatch):
        """Пустая ``XDG_DATA_HOME`` — то же, что её нет, а не каталог ``./MDA``.

        Иначе данные уехали бы в текущий каталог запуска — каждый раз в новый.
        Сейчас — ``~/.mda`` (src/mediadl/utils/paths.py:176).
        """
        monkeypatch.setenv("XDG_DATA_HOME", "")

        found = _data_dir_from_scratch()

        assert found == home / ".local" / "share" / "MDA", f"каталог данных {found}"


class TestPortableModeIsUnchanged:
    """Переносной режим одинаков везде: данные рядом с программой."""

    def test_the_variable_puts_data_beside_the_program(self, home: Path, tmp_path: Path,
                                                       monkeypatch):
        """Сторож: ``MEDIADL_PORTABLE=1`` сильнее и XDG, и ``LOCALAPPDATA``."""
        monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "xdg-data"))
        monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "Local"))
        monkeypatch.setenv("MEDIADL_PORTABLE", "1")

        assert _data_dir_from_scratch() == paths.executable_dir() / "data"

    def test_the_marker_puts_data_beside_the_program(self, home: Path, tmp_path: Path,
                                                     monkeypatch):
        """Сторож: метка ``portable.txt`` рядом с программой — тот же режим."""
        monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "xdg-data"))
        monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "Local"))
        (paths.executable_dir() / "portable.txt").write_text("", encoding="utf-8")

        assert _data_dir_from_scratch() == paths.executable_dir() / "data"


@windows_only
def test_windows_keeps_localappdata_even_with_xdg(home: Path, tmp_path: Path, monkeypatch):
    """Сторож: на Windows данные остаются в ``%LOCALAPPDATA%\\MDA``.

    ``XDG_DATA_HOME`` бывает задана и на Windows (её ставят оболочки вроде
    MSYS). Ветка для Linux, проверяющая XDG раньше платформы, увела бы
    человека от его истории, настроек и cookies.
    """
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "Local"))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "xdg-data"))

    assert _data_dir_from_scratch() == tmp_path / "Local" / "MDA"


# ------------------------------------------------------------------ Б2


def _place(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"\x7fELF")
    path.chmod(0o755)
    return path.resolve()


def _fresh_copy(relative: str, monkeypatch: pytest.MonkeyPatch, platform: str) -> ModuleType:
    """Отдельная копия модуля, исполненная заново на подставленной платформе.

    Значения уровня модуля считаются при импорте; перезагружать настоящий
    модуль нельзя — другие модули держат ссылки на его имена.
    """
    monkeypatch.setattr(sys, "platform", platform)
    name = "_mda_copy_" + relative.replace("/", "_").removesuffix(".py")
    spec = importlib.util.spec_from_file_location(name, PACKAGE / relative)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    # dataclass ищет свой модуль в sys.modules.
    monkeypatch.setitem(sys.modules, name, module)
    spec.loader.exec_module(module)
    return module


VENDOR_PARTS = (("ffmpeg",), ("ffmpeg", "bin"), ("mpv",), ("deno",), ("yt-dlp",))


@pytest.fixture
def checkout(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Запуск из исходников во временной рабочей копии.

    Настоящая рабочая копия в контейнере смонтирована только для чтения, а
    системный PATH мог бы подсунуть свой ffmpeg и спрятать ответ.
    """
    root = tmp_path / "рабочая копия"
    root.mkdir()
    empty = tmp_path / "пустой PATH"
    empty.mkdir()
    monkeypatch.setattr(paths, "project_root", lambda: root)
    monkeypatch.delattr(sys, "frozen", raising=False)
    monkeypatch.setenv("PATH", str(empty))
    return root


def _search_plan(checkout: Path, own: str, other: str) -> tuple[list[str], list[str], Path]:
    """Чего не хватает в списке каталогов, что в нём лишнего и что в нём первым."""
    dirs = paths._candidate_binary_dirs()
    wanted = [checkout.joinpath(own, *parts) for parts in VENDOR_PARTS]
    missing = [item.relative_to(checkout).as_posix() for item in wanted if item not in dirs]
    foreign = [
        item.relative_to(checkout).as_posix()
        for item in dirs
        if item.is_relative_to(checkout / other)
    ]
    return missing, foreign, dirs[0]


@linux_only
class TestComponentsOfTheirOwnSystem:
    """На Linux приложение берёт Linux-сборки компонентов и только их."""

    def test_source_run_searches_vendor_linux(self, checkout: Path):
        """Ключевое требование: из исходников компоненты ищутся в ``vendor-linux/``.

        В ``vendor/`` лежат Windows-сборки с машины сборки — рабочая копия
        общая. Сейчас список каталогов один на все системы и указывает в
        ``vendor/`` (src/mediadl/utils/paths.py:320-324).
        """
        missing, foreign, _first = _search_plan(checkout, own="vendor-linux", other="vendor")

        assert not missing, f"не ищется в {missing}"
        assert not foreign, f"на Linux ищется в Windows-каталоге: {foreign}"

    def test_updated_still_comes_first(self, checkout: Path):
        """Сторож: обновлённое сильнее поставочного и на Linux."""
        assert paths._candidate_binary_dirs()[0] == paths.updates_bin_dir()

    def test_windows_build_in_vendor_is_not_taken(self, checkout: Path):
        """Ключевое требование: файл из ``vendor/`` на Linux не берётся, если своего нет.

        Сейчас ``vendor/ffmpeg/ffmpeg`` находится (src/mediadl/utils/paths.py:320),
        и приложение запустило бы то, что положили для другой системы.
        """
        _place(checkout / "vendor" / "ffmpeg" / "ffmpeg")

        found = paths.find_binary("ffmpeg")

        assert found is None, f"взят файл из Windows-каталога: {found}"

    def test_own_build_in_vendor_linux_is_found(self, checkout: Path):
        """Ключевое требование: свой ``vendor-linux/ffmpeg/ffmpeg`` находится.

        Сейчас ``vendor-linux/`` не ищется вовсе (src/mediadl/utils/paths.py:320-324).
        """
        own = _place(checkout / "vendor-linux" / "ffmpeg" / "ffmpeg")
        _place(checkout / "vendor" / "ffmpeg" / "ffmpeg")

        found = paths.find_binary("ffmpeg")

        assert found == own, f"взят {found}, а не свой {own}"

    def test_mpv_library_has_the_linux_name(self):
        """Ключевое требование: на Linux проигрыватель — ``libmpv.so.2``.

        Сейчас имя одно на все системы — ``libmpv-2.dll``
        (src/mediadl/services/components.py:24), и плеер на Linux «не установлен»
        при любом содержимом каталогов.
        """
        assert components.MPV_LIBRARY == "libmpv.so.2"

    def test_libmpv_from_vendor_linux(self, checkout: Path):
        """Ключевое требование: из исходников ``libmpv.so.2`` берётся из ``vendor-linux/mpv``.

        Сейчас ищется ``libmpv-2.dll`` и только в ``vendor/``
        (src/mediadl/services/components.py:24, src/mediadl/utils/paths.py:322).
        """
        own = _place(checkout / "vendor-linux" / "mpv" / "libmpv.so.2")

        assert components.mpv_library_path() == own

    def test_libmpv_in_data_bin_wins(self, checkout: Path):
        """Ключевое требование: ``libmpv.so.2`` в ``bin`` данных сильнее поставочной.

        Сейчас не находится ни одна: ищется ``libmpv-2.dll``
        (src/mediadl/services/components.py:24).
        """
        _place(checkout / "vendor-linux" / "mpv" / "libmpv.so.2")
        updated = _place(paths.updates_bin_dir() / "libmpv.so.2")

        assert components.mpv_library_path() == updated

    def test_libmpv_next_to_the_built_application(self, checkout: Path, tmp_path: Path,
                                                  monkeypatch):
        """Ключевое требование: в собранном приложении ``libmpv.so.2`` лежит рядом с ним.

        Сейчас ищется ``libmpv-2.dll`` (src/mediadl/services/components.py:24).
        """
        program = tmp_path / "MDA.AppDir"
        monkeypatch.setattr(sys, "frozen", True, raising=False)
        monkeypatch.setattr(sys, "_MEIPASS", str(program / "_internal"), raising=False)
        monkeypatch.setattr(sys, "executable", str(program / "mda"))
        beside = _place(program / "libmpv.so.2")

        assert components.mpv_library_path() == beside


class TestComponentsOnSubstitutedPlatform:
    """То же правило, изображённое подстановкой ``sys.platform`` — работает и на Windows."""

    def test_linux_searches_vendor_linux(self, checkout: Path, monkeypatch):
        """Ключевое требование: вне Windows ищется ``vendor-linux/``, а не ``vendor/``.

        Сейчас каталоги одни на все системы (src/mediadl/utils/paths.py:320-324).
        """
        monkeypatch.setattr(sys, "platform", "linux")

        missing, foreign, first = _search_plan(checkout, own="vendor-linux", other="vendor")

        assert not missing, f"не ищется в {missing}"
        assert not foreign, f"вне Windows ищется в Windows-каталоге: {foreign}"
        assert first == paths.updates_bin_dir(), f"первым ищется {first}, а не обновлённое"

    def test_windows_keeps_vendor(self, checkout: Path, monkeypatch):
        """Сторож: на Windows из исходников — ``vendor/``, как раньше."""
        monkeypatch.setattr(sys, "platform", "win32")

        missing, foreign, first = _search_plan(checkout, own="vendor", other="vendor-linux")

        assert not missing, f"не ищется в {missing}"
        assert not foreign, f"на Windows ищется в каталоге Linux: {foreign}"
        assert first == paths.updates_bin_dir(), f"первым ищется {first}, а не обновлённое"

    def test_linux_mpv_library_name(self, monkeypatch):
        """Ключевое требование: вне Windows ``MPV_LIBRARY`` — ``libmpv.so.2``.

        Сейчас — ``libmpv-2.dll`` на любой системе (src/mediadl/services/components.py:24).
        """
        module = _fresh_copy("services/components.py", monkeypatch, "linux")

        assert module.MPV_LIBRARY == "libmpv.so.2"

    def test_windows_mpv_library_name(self, monkeypatch):
        """Сторож: на Windows проигрыватель по-прежнему ``libmpv-2.dll``."""
        module = _fresh_copy("services/components.py", monkeypatch, "win32")

        assert module.MPV_LIBRARY == "libmpv-2.dll"


# ------------------------------------------------------------------ Б3

# Ребёнок запускает внука и ждёт — как yt-dlp_linux, собранный PyInstaller
# «одним файлом»: загрузчик распаковывает себя и зовёт рабочий процесс.
CHILD_WITH_GRANDCHILD = r"""
import os, subprocess, sys, time
grandchild = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"])
ready = sys.argv[1]
with open(ready + ".tmp", "w", encoding="ascii") as out:
    out.write(str(grandchild.pid))
os.replace(ready + ".tmp", ready)
time.sleep(120)
"""


def _alive(pid: int) -> bool:
    """Жив ли процесс. Зомби — мёртв: он уже ничего не держит и не качает."""
    try:
        record = Path(f"/proc/{pid}/stat").read_text(encoding="ascii", errors="replace")
    except (FileNotFoundError, ProcessLookupError):
        return False
    state = record.rsplit(")", 1)[-1].split()[0]
    return state not in ("Z", "X")


def _kill_quietly(pid: int) -> None:
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.kill(pid, signal.SIGKILL)


@pytest.fixture
def family(tmp_path: Path) -> Iterator[tuple[subprocess.Popen[bytes], int]]:
    """Ребёнок, запущенный так, как приложение запускает yt-dlp, и его внук."""
    ready = tmp_path / "внук.pid"
    child = subprocess.Popen(
        [sys.executable, "-c", CHILD_WITH_GRANDCHILD, str(ready)],
        **processes.quiet_kwargs(utf8=True),   # как ytdlp_cli._quietly
    )
    grandchild: int | None = None
    try:
        assert _wait_for(ready.exists, 20), "ребёнок не запустил внука"
        grandchild = int(ready.read_text(encoding="ascii"))
        yield child, grandchild
    finally:
        # Уборка теста: при нынешней поломке внук пережил бы проверку.
        if grandchild is not None:
            _kill_quietly(grandchild)
        _kill_quietly(child.pid)
        child.wait(timeout=10)


@linux_only
class TestProcessGroupOnLinux:
    """«Отменить» снимает yt-dlp целиком — и загрузчик, и рабочий процесс."""

    @pytest.mark.parametrize(
        "options", [{}, {"utf8": True}, {"low_priority": True}], ids=["plain", "utf8", "low_priority"]
    )
    def test_child_gets_its_own_process_group(self, options: dict[str, Any]):
        """Ключевое требование: ребёнок с ключами ``quiet_kwargs`` — в своей группе.

        Иначе снимать группу нечем: она общая с приложением. Сейчас вне
        Windows ключей нет вовсе (src/mediadl/utils/processes.py:38-46).
        """
        child = subprocess.Popen(
            [sys.executable, "-c", "import os; print(os.getpgrp())"],
            stdout=subprocess.PIPE,
            **processes.quiet_kwargs(**options),
        )
        output, _ = child.communicate(timeout=30)
        group = int(output)

        assert group == child.pid, (
            f"группа ребёнка {group}, а не своя ({child.pid}); наша — {os.getpgrp()}"
        )

    def test_stop_tree_takes_the_grandchild_too(self, family):
        """Ключевое требование: ``stop_tree`` снимает и ребёнка, и внука — быстро.

        Сейчас вне Windows снимается только запущенный процесс
        (src/mediadl/utils/processes.py:76, ``process.terminate()``): рабочий
        процесс yt-dlp качал бы дальше, держал ``.part`` и трубу stderr.
        """
        child, grandchild = family

        started = time.monotonic()
        processes.stop_tree(child)
        spent = time.monotonic() - started

        assert spent < 5, f"stop_tree занял {spent:.1f} с"
        assert _wait_for(lambda: child.poll() is not None, 5), "ребёнок жив"
        assert _wait_for(lambda: not _alive(grandchild), 5), (
            f"внук {grandchild} жив после stop_tree: снят только ребёнок"
        )

    def test_finished_process_is_left_alone(self, monkeypatch):
        """Сторож: завершённый процесс не трогается — его номер уже мог достаться чужому."""
        child = subprocess.Popen([sys.executable, "-c", "pass"], **processes.quiet_kwargs())
        child.wait(timeout=30)
        signals: list[tuple[str, int, int]] = []
        monkeypatch.setattr(os, "kill", lambda pid, sig: signals.append(("kill", pid, sig)))
        monkeypatch.setattr(os, "killpg", lambda pid, sig: signals.append(("killpg", pid, sig)))

        started = time.monotonic()
        processes.stop_tree(child)

        assert signals == [], f"завершённому процессу посланы сигналы: {signals}"
        assert time.monotonic() - started < 1

    def test_our_own_group_is_never_taken(self, tmp_path: Path):
        """Сторож: ребёнок без своей группы не тянет за собой приложение.

        Снять группу ребёнка, который в ней не один, а с нами, значит снять
        само приложение — и прогон проверок вместе с ним. Поэтому это
        проверяется отдельным процессом в собственной группе.
        """
        script = (
            "import subprocess, sys, time\n"
            f"sys.path.insert(0, {str(SRC)!r})\n"
            "from mediadl.utils import processes\n"
            "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
            "try:\n"
            "    processes.stop_tree(child)\n"
            "except Exception as error:\n"
            "    print('отказ:', repr(error))\n"
            "time.sleep(0.5)\n"
            "child.kill()\n"
            "child.wait()\n"
            "print('приложение живо')\n"
        )
        helper = subprocess.run(
            [sys.executable, "-c", script],
            capture_output=True, text=True, encoding="utf-8", timeout=60,
            start_new_session=True, cwd=tmp_path,
            env={**os.environ, "PYTHONIOENCODING": "utf-8"},
        )

        assert "приложение живо" in helper.stdout, (
            f"stop_tree снял группу приложения: код {helper.returncode}, {helper.stderr}"
        )


def test_quiet_kwargs_ask_for_a_new_session_off_windows(monkeypatch):
    """Ключевое требование: вне Windows ``quiet_kwargs`` даёт ``start_new_session=True``.

    Изображается подстановкой ``sys.platform`` — так видно и на Windows.
    Сейчас вне Windows ключей нет вовсе (src/mediadl/utils/processes.py:38-46).
    """
    monkeypatch.setattr(sys, "platform", "linux")

    for options in ({}, {"utf8": True}, {"low_priority": True}):
        kwargs = processes.quiet_kwargs(**options)
        assert kwargs.get("start_new_session") is True, (options, kwargs)
        assert "creationflags" not in kwargs, (options, kwargs)


# ------------------------------------------------------------------ Б4


@pytest.fixture
def application():
    from PySide6.QtCore import QCoreApplication

    return QCoreApplication.instance() or QCoreApplication([])


@pytest.fixture
def own_data_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Свой каталог данных: имя замка считается от него."""
    from mediadl.app import single_instance

    folder = tmp_path / "данные"
    monkeypatch.setattr(single_instance.paths, "app_data_dir", lambda: folder)
    return folder


@pytest.fixture
def runtime_dir(monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    """``$XDG_RUNTIME_DIR`` как у systemd: свой каталог 0700.

    Путь короткий нарочно: имя Unix-сокета ограничено 108 байтами.
    """
    folder = Path(tempfile.mkdtemp(prefix="xdg-run-"))
    folder.chmod(0o700)
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(folder))
    yield folder
    shutil.rmtree(folder, ignore_errors=True)


@pytest.fixture
def listened(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Имена, на которых экземпляр открыл канал. Сервер настоящий, только с записью."""
    from PySide6.QtNetwork import QLocalServer

    from mediadl.app import single_instance

    names: list[str] = []

    class Recording(QLocalServer):
        def listen(self, name):  # type: ignore[override]
            names.append(name)
            return super().listen(name)

    monkeypatch.setattr(single_instance, "QLocalServer", Recording)
    return names


@contextlib.contextmanager
def _umask(value: int) -> Iterator[None]:
    previous = os.umask(value)
    try:
        yield
    finally:
        os.umask(previous)


def _second_wakes_the_first(application, first) -> bool:
    """Второй экземпляр не получает замок, а его просьба доходит до первого.

    Вне Windows замок проверяется пробным подключением, и на каналах Windows
    первый принимает его за просьбу. Поэтому считается то, что пришло
    после ``wake_running_instance``, а не всё подряд.
    """
    from mediadl.app.single_instance import SingleInstance

    asked: list[int] = []
    first.activated.connect(lambda: asked.append(1))
    second = SingleInstance()
    assert not second.acquire(), "второй экземпляр занял замок"
    _wait_for(lambda: bool(application.processEvents()), 0.5)
    before = len(asked)
    assert second.wake_running_instance(), "второй экземпляр не достучался до первого"
    return _wait_for(lambda: bool(application.processEvents() or len(asked) > before), 3)


@linux_only
class TestSingleInstanceSocketOnLinux:
    """Канал одиночного запуска — в своём каталоге пользователя, а не в общем /tmp."""

    def test_socket_lives_in_runtime_dir(self, application, own_data_dir, runtime_dir):
        """Ключевое требование: сокет лежит в ``$XDG_RUNTIME_DIR/mda/``.

        Сейчас имя канала без каталога (src/mediadl/app/single_instance.py:113-114),
        и Qt кладёт сокет в общий ``/tmp``, где его видят все пользователи.
        """
        from mediadl.app.single_instance import SingleInstance

        first = SingleInstance()
        assert first.acquire()
        try:
            folder = runtime_dir / "mda"
            assert folder.is_dir(), f"каталога {folder} нет"
            sockets = [item for item in folder.iterdir() if stat.S_ISSOCK(item.lstat().st_mode)]
            assert sockets, f"в {folder} нет сокета: {list(folder.iterdir())}"
        finally:
            first.release()

    def test_the_folder_is_ours_only(self, application, own_data_dir, runtime_dir):
        """Ключевое требование: каталог канала создаётся с правами 0700.

        Обычная маска 022 дала бы 0755. Сейчас каталога нет вовсе
        (src/mediadl/app/single_instance.py:113-114).
        """
        from mediadl.app.single_instance import SingleInstance

        with _umask(0o022):
            first = SingleInstance()
            assert first.acquire()
        try:
            folder = runtime_dir / "mda"
            assert folder.is_dir(), f"каталога {folder} нет"
            mode = stat.S_IMODE(folder.stat().st_mode)
            assert mode == 0o700, f"права каталога {oct(mode)}, а не 0o700"
        finally:
            first.release()

    def test_second_instance_finds_the_first(self, application, own_data_dir, runtime_dir):
        """Сторож: второй экземпляр находит первый по тому же пути и будит его."""
        from mediadl.app.single_instance import SingleInstance

        first = SingleInstance()
        assert first.acquire()
        try:
            assert _second_wakes_the_first(application, first), "первый не получил просьбу"
        finally:
            first.release()

    def test_separate_data_dirs_do_not_share_the_socket(self, application, tmp_path,
                                                         runtime_dir, monkeypatch):
        """Сторож: переносная версия рядом с установленной ничего с ней не делит.

        Одно имя сокета на всех в общем каталоге сделало бы переносную
        «вторым экземпляром» установленной.
        """
        from mediadl.app import single_instance

        monkeypatch.setattr(single_instance.paths, "app_data_dir", lambda: tmp_path / "одна")
        installed = single_instance.SingleInstance()
        assert installed.acquire()
        monkeypatch.setattr(single_instance.paths, "app_data_dir", lambda: tmp_path / "другая")
        portable = single_instance.SingleInstance()
        try:
            assert portable.acquire(), "разные каталоги данных делят один сокет"
        finally:
            installed.release()
            portable.release()

    def test_without_runtime_dir_it_is_as_before(self, application, own_data_dir,
                                                 listened, monkeypatch):
        """Сторож: нет ни ``XDG_RUNTIME_DIR``, ни своего ``/run/user/<uid>`` — имя без каталога.

        Без переменной ``paths.runtime_dir`` берёт каталог сессии logind, если
        он есть и наш: так служба, поднятая Decky без окружения сессии, и окно
        из сессии находят друг друга. На Steam Deck такой каталог есть всегда,
        в контейнере его нет — прежде проверка падала на Deck и открывала
        канал в настоящем ``/run/user/1000/mda/`` человека. Поэтому номер
        пользователя подменён на такой, у которого каталога сессии нет:
        проверка одна на любом хосте и настоящего каталога не касается.
        """
        from mediadl.app.single_instance import SingleInstance

        uid = _uid_without_session_dir()
        monkeypatch.delenv("XDG_RUNTIME_DIR", raising=False)
        monkeypatch.setattr(os, "getuid", lambda: uid)

        first = SingleInstance()
        assert first.acquire()
        try:
            assert listened, "канал не открыт"
            assert Path(listened[-1]).name == listened[-1], f"у канала появился каталог: {listened}"
            assert _second_wakes_the_first(application, first), "первый не получил просьбу"
        finally:
            first.release()

    def test_without_runtime_dir_the_hosts_own_session_dir_is_taken(self, monkeypatch):
        """Сторож: без ``XDG_RUNTIME_DIR`` берётся настоящий свой ``/run/user/<uid>`` хоста.

        Полный договор резервного пути (свой, чужой, нет каталога) проверяет
        ``tests/regression/test_linux_regression_r1.py`` в контейнере от root:
        обычный пользователь ``/run/user/<uid>`` не создаст, и на Steam Deck
        та проверка пропускается. Здесь — каталог, который создал logind
        самого хоста. Только чтение: ни каталога, ни сокета в нём не
        создаётся, служба человека не задета.
        """
        uid = os.getuid()
        session = Path(f"/run/user/{uid}")
        if not session.is_dir() or session.stat().st_uid != uid:
            pytest.skip(f"у хоста нет своего каталога сессии {session}")
        monkeypatch.delenv("XDG_RUNTIME_DIR", raising=False)

        assert paths.runtime_dir() == session


def _uid_without_session_dir() -> int:
    """Номер пользователя, у которого на этом хосте нет ``/run/user/<uid>``."""
    for uid in range(59_000, 59_100):
        if not Path(f"/run/user/{uid}").exists():
            return uid
    pytest.skip("на хосте есть все пробные каталоги /run/user/<uid>")


def test_socket_place_on_substituted_platform(application, own_data_dir, runtime_dir,
                                              listened, monkeypatch):
    """Ключевое требование: вне Windows канал открывается в ``$XDG_RUNTIME_DIR/mda/``.

    Изображается подстановкой ``sys.platform`` — так видно и на Windows, где
    Qt принимает путь именем канала. Второй экземпляр обязан найти первый
    по тому же пути. Сейчас имя канала без каталога
    (src/mediadl/app/single_instance.py:113-114).
    """
    from mediadl.app.single_instance import SingleInstance

    monkeypatch.setattr(sys, "platform", "linux")

    first = SingleInstance()
    assert first.acquire()
    try:
        assert listened, "канал не открыт"
        assert Path(listened[-1]).parent == runtime_dir / "mda", listened
        assert (runtime_dir / "mda").is_dir()
        assert _second_wakes_the_first(application, first), "первый не получил просьбу"
    finally:
        first.release()


# ------------------------------------------------------------------ Б5

# Обход в отдельном процессе: свежий интерпретатор, где модуль, уже
# импортированный другими проверками, не спрячет своё падение, а побочные
# действия импорта не достанутся остальному прогону.
SWEEP = r"""
import importlib, json, pkgutil, sys
import mediadl

found, failed = [], {}

def broken_package(name):
    error = sys.exc_info()[1]
    failed[name] = f"{type(error).__name__}: {error}"

for module in pkgutil.walk_packages(mediadl.__path__, "mediadl.", onerror=broken_package):
    found.append(module.name)
    try:
        importlib.import_module(module.name)
    except BaseException as error:
        failed[module.name] = f"{type(error).__name__}: {error}"

print("SWEEP " + json.dumps({"package": mediadl.__file__, "found": found, "failed": failed}))
"""


@pytest.fixture(scope="module")
def sweep(tmp_path_factory: pytest.TempPathFactory) -> dict[str, Any]:
    place = tmp_path_factory.mktemp("обход")
    env = {**os.environ}
    env["PYTHONPATH"] = os.pathsep.join(
        item for item in (str(SRC), env.get("PYTHONPATH", "")) if item
    )
    env["QT_QPA_PLATFORM"] = "offscreen"
    env["PYTHONIOENCODING"] = "utf-8"
    env["LOCALAPPDATA"] = str(place / "Local")
    env["XDG_DATA_HOME"] = str(place / "xdg-data")
    env.pop("MEDIADL_PORTABLE", None)
    result = subprocess.run(
        [sys.executable, "-c", SWEEP],
        capture_output=True, text=True, encoding="utf-8", errors="replace",
        timeout=300, cwd=place, env=env,
    )
    lines = [line for line in result.stdout.splitlines() if line.startswith("SWEEP ")]
    assert result.returncode == 0 and lines, (
        f"обход не дошёл до конца: код {result.returncode}\n{result.stderr[-4000:]}"
    )
    return json.loads(lines[-1].removeprefix("SWEEP "))


def _modules_on_disk() -> set[str]:
    names: set[str] = set()
    for path in PACKAGE.rglob("*.py"):
        if "__pycache__" in path.parts:
            continue
        parts = list(path.relative_to(SRC).with_suffix("").parts)
        if parts[-1] == "__init__":
            parts.pop()
        names.add(".".join(parts))
    names.discard("mediadl")
    return names


class TestEveryModuleImports:
    """Шаг ноль переноса: каждый модуль ``mediadl`` импортируется без падения.

    Исключений нет, и это проверено, а не принято на веру: точка входа
    ``mediadl.app.main`` запускает приложение только под
    ``if __name__ == "__main__"``, отдельного ``mediadl/__main__.py`` нет, а
    ``mediadl/_build.py`` создаёт сборка, и в нём одни постоянные.

    Платформенный импорт верхнего уровня — ``ctypes.windll``, ``winreg`` и
    подобные — роняет на Linux весь модуль, а вместе с ним всех, кто его
    импортирует. Такие обращения живут внутри Windows-ветки
    (docs/LINUX_PLAN.md, раздел 4). ``from ctypes import wintypes`` на Python
    3.12 под Linux, проверено, импортируется.
    """

    def test_every_module_imports(self, sweep: dict[str, Any]):
        """Ключевое требование: ни один модуль ``mediadl`` не падает при импорте.

        Падение импорта на Linux — это приложение, которое не запускается
        вовсе, или возможность, которая молча пропала вместе с модулем.
        """
        imported_from = Path(sweep["package"]).resolve()
        failed = sweep["failed"]

        assert imported_from.is_relative_to(PACKAGE.resolve()), (
            f"обход импортировал чужую копию mediadl: {imported_from}"
        )
        assert failed == {}, "модули не импортируются:\n" + "\n".join(
            f"  {name}: {error}" for name, error in sorted(failed.items())
        )

    def test_the_sweep_reaches_every_file(self, sweep: dict[str, Any]):
        """Обход, который может не дойти до модуля, промолчит о нём.

        ``walk_packages`` не заходит в каталог без ``__init__.py`` и в пакет,
        который сам не импортировался. Поэтому найденное сверяется с файлами.
        """
        found = set(sweep["found"])
        missing = sorted(_modules_on_disk() - found)

        assert missing == [], f"обход не дошёл до модулей: {missing}"
        assert "mediadl.watch.player_host" in found, sorted(found)
