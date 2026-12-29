"""Исправления финального критика 1: Linux, SteamOS и плагин Decky.

Проверки написаны по требованиям, а не по правке. Каждая идёт тем путём,
каким идёт человек на Steam Deck: служба поднята бэкендом Decky без
окружения сессии, ярлык нажат из Desktop Mode, приложение удаляют из
настроек. Процессы, сокеты, файловая система и `sh` — настоящие; поддельные
только `systemctl`, сам AppImage и Decky Loader, которых в контейнере нет.

Часть проверок требует Linux и прав root (каталог `/run/user/<uid>` чужого
номера создаётся и передаётся этому номеру): их гоняют в контейнере
`mda-linux-test`, см. `scripts/test_linux.ps1`.
"""

from __future__ import annotations

import ast
import asyncio
import importlib.util
import json
import logging
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import types
from pathlib import Path

import pytest

from mediadl.services import installer
from mediadl.utils import desktop_entry, paths

ROOT = Path(__file__).resolve().parents[2]
SRC = ROOT / "src"
DECKY_BACKEND = ROOT / "linux" / "decky" / "main.py"
UNINSTALLER = ROOT / "linux" / "installer" / "uninstall.sh"
INSTALLER_TEMPLATE = ROOT / "linux" / "installer" / "mda-installer.sh"

# Номер пользователя, которого в контейнере заведомо нет: его каталог
# сессии проверка создаёт и убирает сама, не задевая настоящий.
SESSION_UID = 48213

linux_only = pytest.mark.skipif(
    not sys.platform.startswith("linux"), reason="каталог сессии и Decky — Linux"
)


def _root_only() -> None:
    if os.geteuid() != 0:
        pytest.skip("каталог /run/user/<uid> чужого номера создаёт только root (контейнер)")


@pytest.fixture
def session_dir(monkeypatch):
    """`/run/user/<uid>` пользователя Steam Deck — таким его создаёт systemd-logind.

    Номер пользователя подменяется: и приложение, и бэкенд Decky спрашивают
    его у `os.getuid`, а настоящий номер в контейнере — root.
    """
    _root_only()
    session = Path(f"/run/user/{SESSION_UID}")
    shutil.rmtree(session, ignore_errors=True)
    session.mkdir(mode=0o700, parents=True)
    os.chown(session, SESSION_UID, SESSION_UID)
    monkeypatch.setattr(os, "getuid", lambda: SESSION_UID)
    try:
        yield session
    finally:
        shutil.rmtree(session, ignore_errors=True)


def _load_decky_backend(monkeypatch) -> types.ModuleType:
    """Бэкенд плагина так, как его грузит Decky Loader: с модулем `decky`."""
    fake = types.ModuleType("decky")
    # `decky.logger` у Decky Loader — `logging.Logger` со всеми уровнями.
    fake.logger = logging.getLogger("decky.mda-test")  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "decky", fake)
    spec = importlib.util.spec_from_file_location(
        "mda_decky_backend_fixes_r1", DECKY_BACKEND
    )
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _no_session(monkeypatch) -> None:
    """Окружение бэкенда Decky: системная служба root, сессии у неё нет."""
    for name in ("XDG_RUNTIME_DIR", "DBUS_SESSION_BUS_ADDRESS"):
        monkeypatch.delenv(name, raising=False)


# ======================================================= B1: каталог сессии


def test_runtime_dir_is_the_session_variable_when_it_is_given(monkeypatch, tmp_path):
    """Ключевое требование: в сессии каталог берётся из `$XDG_RUNTIME_DIR`.

    Что видит человек: ничего — так оконный запуск из Desktop Mode находит
    свой канал. Где правка: `utils/paths.runtime_dir`.
    """
    monkeypatch.setattr(paths, "sys", types.SimpleNamespace(platform="linux"))
    given = tmp_path / "run-user"
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(given))

    assert paths.runtime_dir() == given


def test_runtime_dir_does_not_exist_on_windows(monkeypatch, tmp_path):
    """Ключевое требование: на Windows каталога сессии нет даже при переменной.

    Канал Windows — именованный объект, а не файл: подставленный каталог
    увёл бы `SingleInstance` и API службы в несуществующее место.
    """
    monkeypatch.setattr(paths, "sys", types.SimpleNamespace(platform="win32"))
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path / "run-user"))

    assert paths.runtime_dir() is None


def test_runtime_dir_without_user_numbers_is_none_not_a_crash(monkeypatch):
    """Ключевое требование: система без `os.getuid` — нет каталога, а не падение запуска.

    Что видел бы человек: приложение не открывается вовсе — `runtime_dir`
    зовут замок одиночного запуска и API службы ещё до окна. Где правка:
    `utils/paths.runtime_dir` (коммит «без номера пользователя в системе —
    нет и каталога»).
    """
    monkeypatch.setattr(paths, "sys", types.SimpleNamespace(platform="linux"))
    monkeypatch.delenv("XDG_RUNTIME_DIR", raising=False)
    monkeypatch.delattr(os, "getuid", raising=False)

    assert paths.runtime_dir() is None


@linux_only
def test_runtime_dir_falls_back_only_to_our_own_run_user(session_dir, monkeypatch):
    """Ключевое требование: без переменной — `/run/user/<uid>`, но только свой и существующий.

    Что видит человек на Steam Deck: служба, поднятая Decky (без окружения
    сессии), и окно из Desktop Mode (с ним) говорят через один каталог.
    Чужой каталог с тем же именем — не наш: класть туда закрытый канал
    нельзя. Нет каталога — нет и подстановки. Где правка:
    `utils/paths.runtime_dir`.
    """
    _no_session(monkeypatch)

    assert paths.runtime_dir() == session_dir

    os.chown(session_dir, SESSION_UID + 1, SESSION_UID + 1)
    assert paths.runtime_dir() is None, "каталог сессии чужого пользователя принят за свой"

    shutil.rmtree(session_dir)
    assert paths.runtime_dir() is None, "подставлен несуществующий каталог сессии"


@linux_only
def test_service_without_session_and_window_with_session_share_both_channels(
    session_dir, monkeypatch, qapp, tmp_path
):
    """Ключевое требование: служба Decky и окно из сессии слушают и ищут одно и то же.

    Что видит человек: в Gaming Mode службу MDA поднял плагин Decky; он
    переключился в Desktop Mode и нажал ярлык. Окно должно открыться: ярлык
    просит службу уступить (канал `SingleInstance`) и узнаёт службу по
    сокету её API (`bridge.socket_name`). Если служба положила их по
    голому имени и в `~/.cache`, а окно ищет в `/run/user/<uid>`, ярлык не
    делает ничего. Где правка: `paths.runtime_dir`, им пользуются
    `single_instance._socket_path` и `bridge.socket_name`.
    """
    from mediadl.app.single_instance import SingleInstance
    from mediadl.ui import bridge

    monkeypatch.setenv("HOME", str(tmp_path / "home"))

    # Служба, поднятая бэкендом Decky: XDG_RUNTIME_DIR нет.
    _no_session(monkeypatch)
    service_channel = SingleInstance().name
    service_api = bridge.socket_name()

    # Окно, запущенное ярлыком из сессии Desktop Mode.
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(session_dir))
    window_channel = SingleInstance().name
    window_api = bridge.socket_name()

    assert service_channel == window_channel, (
        "канал передачи окна у службы Decky и у ярлыка разный: "
        f"служба слушает {service_channel!r}, ярлык стучится в {window_channel!r}"
    )
    assert service_api == window_api, (
        "сокет API службы ярлык ищет не там, где служба его открыла: "
        f"{service_api!r} против {window_api!r}"
    )
    assert Path(window_channel).parent == session_dir / "mda"


# =================================================== B2: бэкенд плагина Decky


def test_decky_session_env_keeps_what_the_session_already_gave(monkeypatch, tmp_path):
    """Ключевое требование: заданные переменные сессии бэкенд не перетирает.

    Запущенный из сессии Decky (или ручной запуск разработчиком) уже знает
    свою шину — подставлять поверх неё догадку нельзя. Где правка:
    `linux/decky/main.py`, `session_env`.
    """
    backend = _load_decky_backend(monkeypatch)
    runtime = tmp_path / "run-user"
    runtime.mkdir()
    (runtime / "bus").write_bytes(b"")
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(runtime))
    monkeypatch.setenv("DBUS_SESSION_BUS_ADDRESS", "unix:path=/run/dbus/other_bus")

    env = backend.session_env()

    assert env["XDG_RUNTIME_DIR"] == str(runtime)
    assert env["DBUS_SESSION_BUS_ADDRESS"] == "unix:path=/run/dbus/other_bus"

    monkeypatch.delenv("DBUS_SESSION_BUS_ADDRESS")
    env = backend.session_env()
    assert env["DBUS_SESSION_BUS_ADDRESS"] == f"unix:path={runtime / 'bus'}", (
        "шина сессии лежит в каталоге сессии, а бэкенд её не назвал"
    )


@linux_only
def test_decky_session_env_adds_runtime_dir_and_bus(session_dir, monkeypatch):
    """Ключевое требование: бэкенду Decky недостающая сессия дописывается.

    Что видит человек: без этого `systemctl --user start mda.service`
    отвечает «Failed to connect to bus», и служба поднимается в обход
    systemd, с каналами не там, где их ищет ярлык. Где правка:
    `linux/decky/main.py`, `session_env`.
    """
    backend = _load_decky_backend(monkeypatch)
    _no_session(monkeypatch)
    bus = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        bus.bind(str(session_dir / "bus"))

        env = backend.session_env()

        assert env.get("XDG_RUNTIME_DIR") == str(session_dir)
        assert env.get("DBUS_SESSION_BUS_ADDRESS") == f"unix:path={session_dir}/bus"
        assert "XDG_RUNTIME_DIR" not in os.environ, "окружение самого Decky не трогаем"
    finally:
        bus.close()


_FAKE_SYSTEMCTL = """#!/bin/sh
# systemctl --user так, как он отвечает на SteamOS: без шины сессии не
# работает вовсе, а с ней честно говорит, что юнита нет.
{
    printf 'XDG_RUNTIME_DIR=%s\\n' "${XDG_RUNTIME_DIR-<нет>}"
    printf 'DBUS_SESSION_BUS_ADDRESS=%s\\n' "${DBUS_SESSION_BUS_ADDRESS-<нет>}"
    printf 'ARGS=%s\\n' "$*"
} > "$MDA_TEST_RECORD/systemctl.env"
if [ -z "${XDG_RUNTIME_DIR:-}" ] || [ -z "${DBUS_SESSION_BUS_ADDRESS:-}" ]; then
    echo 'Failed to connect to bus: $DBUS_SESSION_BUS_ADDRESS and $XDG_RUNTIME_DIR not defined' >&2
    exit 1
fi
echo 'Failed to start mda.service: Unit mda.service not found.' >&2
exit 5
"""

# Служба MDA, которую бэкенд поднимает из launcher.json: записывает своё
# окружение и открывает API там же, где настоящая (`bridge.socket_name`).
_FAKE_SERVICE = """
import json, os, socket, sys, time
from pathlib import Path

from mediadl.ui import bridge

record = Path(os.environ["MDA_TEST_RECORD"])
names = ("XDG_RUNTIME_DIR", "DBUS_SESSION_BUS_ADDRESS", "QT_QPA_PLATFORM", "MDA_BROWSER_PLAYER")
(record / "service.env").write_text(
    json.dumps({"argv": sys.argv[1:], **{name: os.environ.get(name) for name in names}}),
    encoding="utf-8",
)
path = Path(bridge.socket_name())
path.unlink(missing_ok=True)
server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
server.bind(str(path))
server.listen()
server.settimeout(1.0)
deadline = time.monotonic() + 60
while time.monotonic() < deadline and not (record / "stop").exists():
    try:
        connection, _ = server.accept()
    except OSError:
        continue
    with connection:
        data = b""
        while not data.endswith(b"\\n"):
            chunk = connection.recv(4096)
            if not chunk:
                break
            data += chunk
        if data:
            request = json.loads(data)
            answer = {"ok": True, "id": request.get("id"), "result": {}}
            connection.sendall(json.dumps(answer).encode("utf-8") + b"\\n")
"""


@linux_only
def test_decky_starts_systemctl_and_the_service_inside_the_user_session(
    session_dir, monkeypatch, tmp_path
):
    """Ключевое требование: и `systemctl --user`, и служба из launcher.json получают сессию.

    Что видит человек на Steam Deck: плагин MDA в Gaming Mode открывается,
    а служба, которую он поднял, потом находится ярлыком из Desktop Mode.
    Бэкенд Decky — системная служба root без `XDG_RUNTIME_DIR` и шины;
    без дописанного окружения `systemctl --user` проваливается, а служба
    из launcher.json кладёт каналы в `~/.cache` и по голому имени. Где
    правка: `linux/decky/main.py` — `env=session_env()` у обоих запусков.
    """
    backend = _load_decky_backend(monkeypatch)
    home = tmp_path / "home"
    record = tmp_path / "record"
    tools = tmp_path / "bin"
    for folder in (home, record, tools):
        folder.mkdir()
    (tools / "systemctl").write_text(_FAKE_SYSTEMCTL, encoding="utf-8")
    (tools / "systemctl").chmod(0o755)
    service = tmp_path / "fake_service.py"
    service.write_text(_FAKE_SERVICE, encoding="utf-8")
    appimage = tmp_path / "opt" / "MDA.AppImage"
    appimage.parent.mkdir()
    appimage.write_text(
        f'#!/bin/sh\nexec "{sys.executable}" "{service}" "$@"\n', encoding="utf-8"
    )
    appimage.chmod(0o755)
    # Файл программы принадлежит человеку — бэкенд чужой не запустит.
    os.chown(appimage, SESSION_UID, SESSION_UID)
    descriptor = home / ".local" / "share" / "MDA" / "launcher.json"
    descriptor.parent.mkdir(parents=True)
    descriptor.write_text(json.dumps({"schema": 1, "appimage": str(appimage)}), encoding="utf-8")

    _no_session(monkeypatch)
    for name in ("XDG_DATA_HOME", "XDG_CONFIG_HOME", "XDG_CACHE_HOME"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("PATH", f"{tools}{os.pathsep}{os.environ.get('PATH', '')}")
    monkeypatch.setenv("PYTHONPATH", str(SRC))
    monkeypatch.setenv("MDA_TEST_RECORD", str(record))
    monkeypatch.delenv("QT_QPA_PLATFORM", raising=False)

    bus = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    bus.bind(str(session_dir / "bus"))
    plugin = backend.Plugin()
    plugin._request_id = 0
    plugin._spawned = None
    try:
        asyncio.run(plugin._ensure_service())

        told = dict(
            line.split("=", 1)
            for line in (record / "systemctl.env").read_text(encoding="utf-8").splitlines()
        )
        assert told["ARGS"] == "--user start mda.service"
        assert told["XDG_RUNTIME_DIR"] == str(session_dir), (
            "systemctl --user запущен без каталога сессии: на SteamOS он отвечает "
            f"«Failed to connect to bus» ({told})"
        )
        assert told["DBUS_SESSION_BUS_ADDRESS"] == f"unix:path={session_dir}/bus", (
            f"systemctl --user запущен без адреса шины сессии ({told})"
        )

        assert plugin._spawned is not None, "служба должна была подняться из launcher.json"
        started = json.loads((record / "service.env").read_text(encoding="utf-8"))
        assert started["argv"] == ["--service"]
        assert started["XDG_RUNTIME_DIR"] == str(session_dir), (
            f"служба из launcher.json поднята без каталога сессии: {started}"
        )
        assert started["DBUS_SESSION_BUS_ADDRESS"] == f"unix:path={session_dir}/bus"
        assert started["QT_QPA_PLATFORM"] == "offscreen"
        assert started["MDA_BROWSER_PLAYER"] == "1"
    finally:
        (record / "stop").write_bytes(b"")
        bus.close()
        spawned = plugin._spawned
        if spawned is not None and spawned.poll() is None:
            spawned.terminate()
            try:
                spawned.wait(timeout=5)
            except subprocess.TimeoutExpired:
                spawned.kill()
                spawned.wait(timeout=5)


def test_decky_finds_launcher_json_by_xdg_data_home(monkeypatch, tmp_path):
    """Ключевое требование: launcher.json ищется там же, где его пишет приложение.

    Приложение пишет его в свой каталог данных (`paths.app_data_dir`), а
    тот на Linux — `$XDG_DATA_HOME/MDA`. Что видел бы человек с заданным
    `XDG_DATA_HOME`: «Не найдена установленная MDA» в плагине, хотя MDA
    установлена и запускалась. Где правка: `linux/decky/main.py`,
    `launcher_path`.
    """
    backend = _load_decky_backend(monkeypatch)
    home = tmp_path / "home"
    monkeypatch.setenv("HOME", str(home))
    data = tmp_path / "data home"
    monkeypatch.setenv("XDG_DATA_HOME", str(data))

    assert backend.launcher_path() == data / "MDA" / "launcher.json"

    # Неабсолютное значение спецификация велит не принимать — как и приложение.
    monkeypatch.setenv("XDG_DATA_HOME", "relative/data")
    assert backend.launcher_path() == Path.home() / ".local" / "share" / "MDA" / "launcher.json"


def _wait_for_calls(tree: ast.AST) -> list[ast.Try]:
    """Блоки `try`, в теле которых ждут через `asyncio.wait_for`."""
    found: list[ast.Try] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Try):
            continue
        calls = [
            call for statement in node.body for call in ast.walk(statement)
            if isinstance(call, ast.Call)
            and isinstance(call.func, ast.Attribute)
            and call.func.attr == "wait_for"
        ]
        if calls:
            found.append(node)
    return found


def _handler_names(node: ast.expr | None) -> list[str]:
    if isinstance(node, ast.Tuple):
        return [name for item in node.elts for name in _handler_names(item)]
    if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name):
        return [f"{node.value.id}.{node.attr}"]
    if isinstance(node, ast.Name):
        return [node.id]
    return []


def test_decky_backend_catches_wait_for_timeouts_by_the_asyncio_class():
    """Ключевое требование: таймаут `systemctl` ловится на Python Decky старше 3.11.

    Python у Decky Loader свой и бывает 3.10. Там `asyncio.TimeoutError` —
    не встроенный `TimeoutError`, и `except TimeoutError` отказ
    `asyncio.wait_for` не ловит. Что видит человек: зависший
    `systemctl --user` (через 10 секунд) роняет открытие плагина
    исключением вместо запуска службы из launcher.json. На 3.12 классы
    совпадают, поэтому сверка по исходнику — как в
    `server/tests/test_python310_compat.py`. Где правка:
    `linux/decky/main.py`, `_ensure_service`.
    """
    tree = ast.parse(DECKY_BACKEND.read_text(encoding="utf-8"))
    guarded = [
        node for node in _wait_for_calls(tree)
        if any(handler.type is not None for handler in node.handlers)
    ]
    assert guarded, "в бэкенде нет ни одного ожидания asyncio.wait_for под try — нечего сверять"

    for node in guarded:
        names = [name for handler in node.handlers for name in _handler_names(handler.type)]
        assert "TimeoutError" not in names, (
            f"main.py:{node.lineno}: встроенный TimeoutError не ловит отказ "
            "asyncio.wait_for на Python 3.10 — пишите asyncio.TimeoutError"
        )
    timeouts = [
        node.lineno for node in guarded
        if "asyncio.TimeoutError" in [
            name for handler in node.handlers for name in _handler_names(handler.type)
        ]
    ]
    assert timeouts, "ожидание systemctl не ловит asyncio.TimeoutError вовсе"


def test_decky_backend_survives_systemctl_timeout_as_python_310_raises_it(
    monkeypatch, tmp_path
):
    """Ключевое требование: зависший `systemctl` не роняет открытие плагина на Python 3.10.

    Поведенческая сторона той же находки. На 3.10 `asyncio.wait_for`
    бросает `asyncio.TimeoutError`, который НЕ наследует встроенный
    `TimeoutError`; здесь именно такой класс подставлен вместо
    `asyncio.TimeoutError`. Что видит человек: вместо запуска службы из
    launcher.json — «ошибка» плагина. Где правка: `linux/decky/main.py`,
    `_systemctl`.

    Требование прежнее, устройство ожидания другое (коммит 278a708), и
    проверка переписана под него независимым агентом. Раньше она подменяла
    `_wait_for_socket` и ждала последовательность «3 с, потом 12 с»; такого
    метода больше нет. Теперь после отказа `systemctl start` бэкенд сразу
    запускает службу из launcher.json и ждёт её ответа, пока жив хоть один
    источник фактов: запущенный процесс, замок каталога данных в руках
    `--service` или юнит. Поэтому подменены только границы бэкенда: процесс
    `systemctl` (виснет), запуск из launcher.json (вместо `Popen` — процесс,
    который по договору `Popen.poll()` отвечает `None`, пока жив) и само
    соединение с API (`_request`). Служба открывает API не сразу —
    холодный старт; бэкенд обязан дождаться её ответа, а не сдаться на
    первом «не отвечает». И ещё одно требование (коммит 7e47595): зависший
    `systemctl` по истечении предохранителя снимается и дожидается, а не
    остаётся висеть процессом рядом с каждым следующим вопросом.
    """
    backend = _load_decky_backend(monkeypatch)
    run_user = tmp_path / "run-user"
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(run_user))
    # Каталог данных — пустой: замка ни у кого нет, жив только наш процесс.
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))

    class Python310AsyncioTimeoutError(Exception):
        """`asyncio.TimeoutError` до 3.11: отдельный класс, не встроенный."""

    class HangingSystemctl:
        """Зависший `systemctl` по договору `asyncio.subprocess.Process`.

        `wait()` не возвращается, пока процесс жив; `kill()` снимает его, и
        следующий `wait()` отдаёт код; `kill()` уже снятого — `ProcessLookupError`.
        """

        def __init__(self) -> None:
            self.returncode: int | None = None
            self._gone = asyncio.Event()

        async def wait(self) -> int:
            await self._gone.wait()
            assert self.returncode is not None
            return self.returncode

        def kill(self) -> None:
            if self.returncode is not None:
                raise ProcessLookupError
            self.returncode = -9
            self._gone.set()

    hung: list[HangingSystemctl] = []

    async def start_systemctl(*_args, **_kwargs):
        hung.append(HangingSystemctl())
        return hung[-1]

    real_wait_for = asyncio.wait_for

    timed_out: list[str] = []

    async def wait_for(awaitable, timeout):
        if "HangingSystemctl.wait" in getattr(awaitable, "__qualname__", ""):
            awaitable.close()
            timed_out.append("systemctl")
            raise Python310AsyncioTimeoutError
        return await real_wait_for(awaitable, timeout)

    monkeypatch.setattr(asyncio, "TimeoutError", Python310AsyncioTimeoutError)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", start_systemctl)
    monkeypatch.setattr(asyncio, "wait_for", wait_for)

    api = run_user / "mda" / "control.sock"

    class ColdService:
        """Служба из launcher.json по договору `Popen`: жива, API открывает не сразу.

        Холодный старт измерен не временем, а числом взглядов бэкенда на
        процесс: на третьем служба открывает API — дальше `hello` проходит.
        """

        looks = 0

        def poll(self) -> int | None:
            self.looks += 1
            if self.looks >= 3 and not api.exists():
                api.parent.mkdir(parents=True, exist_ok=True)
                api.write_bytes(b"")
            return None

    launched: list[str] = []
    answered: list[str] = []

    async def launch_from_descriptor() -> None:
        launched.append("launcher.json")
        plugin._spawned = ColdService()

    async def request(method: str, _params: dict) -> object:
        if not launched or not api.exists():
            raise ConnectionRefusedError("служба ещё не открыла API")
        answered.append(method)
        return {"api": 2}

    plugin = backend.Plugin()
    plugin._request_id = 0
    plugin._spawned = None
    plugin._launch_from_descriptor = launch_from_descriptor
    plugin._request = request

    failure = ""
    try:
        asyncio.run(plugin._ensure_service())
    except Python310AsyncioTimeoutError:
        pytest.fail(
            "таймаут systemctl на Python 3.10 вылетел из _ensure_service: "
            "плагин показал ошибку вместо запуска службы из launcher.json"
        )
    except RuntimeError as error:
        failure = str(error)
    assert timed_out == ["systemctl"], "ожидание systemctl не дошло до таймаута"
    assert [process.returncode for process in hung] == [-9], (
        "зависший systemctl не снят и остался висеть рядом с каждым следующим вопросом "
        f"(коды процессов: {[process.returncode for process in hung]})"
    )
    assert launched == ["launcher.json"], (
        f"после зависшего systemctl служба из launcher.json запущена {len(launched)} раз"
    )
    assert not failure and answered == ["hello"], (
        "служба из launcher.json жива и открыла API, а плагин не дождался её ответа: "
        f"«{failure or 'вернул успех без ответа службы'}», ответы службы: {answered}"
    )


# ============================================ B3: деинсталлятор и плагин Decky


_FAKE_APPIMAGE = """#!/bin/sh
# AppImage на просьбу деинсталлятора просит Decky снять плагин и ждёт,
# пока каталог исчезнет с диска, — как `decky_install.uninstall_plugin`.
printf '%s\\n' "$@" >> "$MDA_TEST_RECORD/appimage.args"
[ -x "$0" ] && echo present > "$MDA_TEST_RECORD/appimage.self"
case "$1" in
    --recover-files) exit 0 ;;
    --remove-decky-plugin) ;;
    *) exit 2 ;;
esac
[ "${MDA_TEST_DECKY:-}" = "answers" ] || exit 1
: > "$MDA_TEST_RECORD/decky.request"
i=0
while [ -e "$HOME/homebrew/plugins/MDA" ] && [ "$i" -lt 100 ]; do
    sleep 0.1
    i=$((i + 1))
done
[ -e "$HOME/homebrew/plugins/MDA" ] && exit 1
exit 0
"""


class _InstalledMda:
    """Установленная MDA и плагин Decky у человека — со всеми правами как в жизни.

    Деинсталлятор запускает человек (не root). Каталог плагина Decky
    отдаёт root и закрывает `chmod -R 555` (`decky_loader/browser.py`):
    обычным `rm -rf` его не стереть.
    """

    def __init__(self) -> None:
        if os.geteuid() == 0:
            self.uid = self.gid = 65534  # nobody
        else:
            self.uid, self.gid = os.getuid(), os.getgid()
        # Каталог pytest закрыт для других пользователей, поэтому — системный
        # tmp. Под root деинсталлятор запускает `nobody`, а изолированный
        # TMPDIR прогона (`scripts/test_linux.ps1`) тоже закрыт 0700 — нужен
        # общий `/tmp` (в контейнере это tmpfs самого прогона).
        shared = "/tmp" if os.geteuid() == 0 else None
        self.base = Path(tempfile.mkdtemp(prefix="mda-uninstall-fixes-", dir=shared))
        self.home = self.base / "home"
        self.root = self.base / "install"
        self.app = self.root / "app"
        self.record = self.base / "record"
        self.appimage = self.app / "MDA.AppImage"
        self.uninstaller = self.app / "uninstall.sh"
        self.desktop = self.root / "share" / "applications" / "mda.desktop"
        self.launcher = self.root / "share" / "MDA" / "launcher.json"
        self.plugins = self.home / "homebrew" / "plugins"
        self.plugin = self.plugins / "MDA"

        for folder in (self.app, self.record, self.desktop.parent, self.launcher.parent):
            folder.mkdir(parents=True)
        self.appimage.write_text(_FAKE_APPIMAGE, encoding="utf-8")
        self.appimage.chmod(0o755)
        self.uninstaller.write_bytes(UNINSTALLER.read_bytes())
        self.uninstaller.chmod(0o755)
        self.desktop.write_text("[Desktop Entry]\nName=MDA\n", encoding="utf-8")
        self.launcher.write_text("{}", encoding="utf-8")
        (self.plugin / "dist").mkdir(parents=True)
        (self.plugin / "plugin.json").write_text(
            '{"name": "MDA", "author": "Dilichan", "flags": []}', encoding="utf-8"
        )
        (self.plugin / "main.py").write_text("# backend\n", encoding="utf-8")
        (self.plugin / "dist" / "index.js").write_text("// frontend\n", encoding="utf-8")
        for path in (self.base, *self.base.rglob("*")):
            os.chown(path, self.uid, self.gid)
        for path in sorted(self.plugin.rglob("*"), reverse=True):
            path.chmod(0o555)
        self.plugin.chmod(0o555)
        if os.geteuid() == 0:
            os.chown(self.plugins, 0, 0)
            self.plugins.chmod(0o755)
        else:
            self.plugins.chmod(0o555)

    def decky_removes_plugin_on_request(self) -> threading.Thread:
        """Decky Loader (root): снимает плагин, когда AppImage его попросил."""

        def serve() -> None:
            request = self.record / "decky.request"
            deadline = time.monotonic() + 20
            while not request.exists():
                if time.monotonic() > deadline:
                    return
                time.sleep(0.05)
            self._unlock()
            shutil.rmtree(self.plugin)

        worker = threading.Thread(target=serve, daemon=True)
        worker.start()
        return worker

    def _unlock(self) -> None:
        for path in (self.plugins, self.plugin, *self.plugin.rglob("*")):
            if path.exists():
                path.chmod(0o755)

    def uninstall(self, *, decky: str) -> subprocess.CompletedProcess[str]:
        environment = {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "HOME": str(self.home),
            "MDA_INSTALL_ROOT": str(self.root),
            "MDA_TEST_RECORD": str(self.record),
            "MDA_TEST_DECKY": decky,
        }
        extra = {"user": self.uid, "group": self.gid} if os.geteuid() == 0 else {}
        return subprocess.run(
            [str(self.uninstaller), "--yes", "--keep-data"],
            env=environment,
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
            **extra,
        )

    def recorded(self, name: str) -> str:
        path = self.record / name
        return path.read_text(encoding="utf-8") if path.exists() else ""

    def cleanup(self) -> None:
        self._unlock()
        shutil.rmtree(self.base, ignore_errors=True)


@linux_only
def test_uninstall_asks_decky_through_the_appimage_before_removing_it():
    """Ключевое требование: «Удалить приложение» снимает плагин MDA руками Decky.

    Что видит человек: удалил MDA из настроек — и в Gaming Mode плагина MDA
    больше нет, а деинсталлятор отчитался успехом. Каталог плагина
    принадлежит root, поэтому деинсталлятор просит установленный AppImage
    (`--remove-decky-plugin`), а тот — Decky. Просить нужно ДО того, как
    AppImage удалён: после — просить некому. Где правка:
    `linux/installer/uninstall.sh`, ключ `services/installer.REMOVE_DECKY_PLUGIN`.
    """
    installed = _InstalledMda()
    try:
        decky = installed.decky_removes_plugin_on_request()
        result = installed.uninstall(decky="answers")
        decky.join(timeout=5)

        assert installed.recorded("appimage.args").splitlines() == [
            "--recover-files", installer.REMOVE_DECKY_PLUGIN
        ], (
            "деинсталлятор не попросил установленный AppImage снять плагин "
            f"ключом {installer.REMOVE_DECKY_PLUGIN!r}: "
            f"{installed.recorded('appimage.args')!r}"
        )
        assert installed.recorded("appimage.self").strip() == "present", (
            "AppImage просили снять плагин, когда его самого уже не было"
        )
        assert not installed.plugin.exists(), "плагин MDA остался в Decky"
        assert result.returncode == 0, (
            f"деинсталлятор сообщил об ошибке, хотя всё удалено: {result.stderr}"
        )
        assert not installed.appimage.exists(), "сама программа удалена"
        assert not installed.uninstaller.exists()
        assert not installed.desktop.exists()
    finally:
        installed.cleanup()


@linux_only
def test_uninstall_says_so_when_decky_could_not_remove_the_plugin():
    """Ключевое требование: плагин не снят — человек это слышит, а остальное удалено.

    Что видит человек: Decky Loader не запущен (Steam закрыт). Программа,
    ярлык и launcher.json удалены, а деинсталлятор завершается кодом 1 со
    словами про Decky — иначе MDA продолжала бы висеть в меню Decky с «Не
    найдена установленная MDA». Где правка: `linux/installer/uninstall.sh`.
    """
    installed = _InstalledMda()
    try:
        result = installed.uninstall(decky="silent")

        assert installed.recorded("appimage.args").splitlines() == [
            "--recover-files", installer.REMOVE_DECKY_PLUGIN
        ], "деинсталлятор даже не попросил AppImage снять плагин"
        assert installed.plugin.exists(), "Decky молчал — снять плагин было некому"
        assert result.returncode == 1, (
            f"плагин остался, а деинсталлятор отчитался кодом {result.returncode}"
        )
        assert "Decky" in result.stderr, f"сообщение не говорит про Decky: {result.stderr!r}"
        assert not installed.appimage.exists(), "программа удалена и без Decky"
        assert not installed.uninstaller.exists()
        assert not installed.desktop.exists()
        assert not installed.launcher.exists()
    finally:
        installed.cleanup()


# ================================================ B6: строка Exec ярлыка .run


def _escaped_exec_line() -> str:
    lines = [
        line for line in INSTALLER_TEMPLATE.read_text(encoding="utf-8").splitlines()
        if line.startswith("escaped_exec=")
    ]
    assert len(lines) == 1, "в установщике ровно одна строка escaped_exec="
    return lines[0]


# Пути, ради которых правило вообще существует: домашний каталог Steam Deck
# можно переименовать во что угодно, и ярлык обязан запускать ровно этот файл.
_AWKWARD_PATHS = [
    '/home/de"ck/.local/opt/MDA/MDA.AppImage',
    "/home/de\\ck/.local/opt/MDA/MDA.AppImage",
    "/home/$HOME/.local/opt/MDA/MDA.AppImage",
    "/home/de`id`ck/.local/opt/MDA/MDA.AppImage",
    "/home/deck 100%/.local/opt/MDA/MDA.AppImage",
    "/home/deck%u/.local/opt/MDA/MDA.AppImage",
    "/home/Мой дом/.local/opt/MDA/MDA.AppImage",
    '/home/a "b" \\c $d `e` %f/MDA.AppImage',
]


def _spec_exec(path: str) -> str:
    """`Exec` по правилам проекта, всегда в кавычках, как пишет установщик."""
    value = desktop_entry.exec_value([path])
    return value if value.startswith('"') else f'"{value}"'


@pytest.mark.skipif(shutil.which("sh") is None, reason="нужен POSIX sh")
@pytest.mark.parametrize("path", _AWKWARD_PATHS)
def test_installer_exec_escaping_matches_the_desktop_entry_rule(path, tmp_path):
    """Ключевое требование: ярлык из `.run` запускает AppImage при любом домашнем каталоге.

    Что видит человек: в каталоге с кавычкой ярлык MDA в меню не
    запускает ничего — `Exec` в файле ломался на лишней обратной косой.
    Правило записи одно (`utils/desktop_entry.exec_value`); строка
    `escaped_exec=` установщика обязана давать то же самое. Где правка:
    `linux/installer/mda-installer.sh`.
    """
    script = tmp_path / "escape.sh"
    script.write_text(
        'appimage=$MDA_TEST_PATH\n'
        + _escaped_exec_line()
        + '\nprintf \'"%s"\' "$escaped_exec"\n',
        encoding="utf-8",
    )
    result = subprocess.run(
        [shutil.which("sh") or "sh", str(script)],
        env={**os.environ, "MDA_TEST_PATH": path},
        capture_output=True,
        timeout=30,
        check=True,
    )

    assert result.stdout.decode("utf-8") == _spec_exec(path), (
        f"Exec ярлыка установщика для {path!r} расходится с правилом desktop_entry"
    )


@linux_only
def test_run_installer_writes_a_shortcut_that_launches_the_installed_appimage(tmp_path):
    """Встроенный установщик в каталоге с кавычкой пишет верный ярлык.

    AppImage runtime передаёт ему APPIMAGE и APPDIR; здесь оба пути
    временные. Где правка: `linux/installer/mda-installer.sh`.
    """
    from tests.unit.test_linux_installer import make_installer

    run, app_dir, _payload = make_installer(tmp_path)
    home = tmp_path / "home"
    home.mkdir()
    root = tmp_path / 'дом "Q" $x `y` \\z 100%'
    subprocess.run(
        ["sh", str(app_dir / "mda-installer.sh"), "--yes", "--no-launch"],
        env={
            **os.environ,
            "HOME": str(home),
            "MDA_INSTALL_ROOT": str(root),
            "MDA_ALLOW_ROOT": "1",
            "APPIMAGE": str(run),
            "APPDIR": str(app_dir),
        },
        check=True,
        timeout=60,
    )
    desktop = (root / "share" / "applications" / "mda.desktop").read_text(encoding="utf-8")
    exec_lines = [line for line in desktop.splitlines() if line.startswith("Exec=")]

    assert exec_lines == ["Exec=" + _spec_exec(str(root / "app" / "MDA.AppImage"))], (
        f"ярлык не запустит установленную программу: {exec_lines}"
    )
