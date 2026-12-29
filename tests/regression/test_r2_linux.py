"""Финальный критик 2, блок 1: Linux и SteamOS (служба Gaming Mode, Decky).

Проверки идут путём человека на Steam Deck и падают на нынешнем коде ровно
по причине дефекта. Настоящие здесь `app/main.py` целиком (замок
`SingleInstance`, канал передачи окна, проводка `guard.activated`),
локальный API `LocalApiBridge`, бэкенд плагина `linux/decky/main.py`,
процессы, Unix-сокеты и `sh`. Подменены только то, чего в контейнере нет:
`systemctl --user` (по договору systemd для `Type=simple`), сам AppImage и
тяжёлая подготовка `bootstrap()` — её заменяет пауза той же длины, что
холодный запуск, стоящая там же: после замка и до открытия API.

Требуют Linux (`fcntl`, Unix-сокеты): гоняются в контейнере
`mda-linux-test`.
"""

from __future__ import annotations

import asyncio
import importlib.util
import json
import logging
import os
import signal
import subprocess
import sys
import time
import types
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SRC = ROOT / "src"
DECKY_BACKEND = ROOT / "linux" / "decky" / "main.py"

linux_only = pytest.mark.skipif(
    not sys.platform.startswith("linux"), reason="замок flock, Unix-сокеты и Decky — Linux"
)

# Служба MDA: настоящий `mediadl.app.main.main(["…", "--service"])`. Вместо
# `Application` — стенд, который делает ровно то же, что
# `Application.run_service`: поднимает настоящий `LocalApiBridge` по
# настоящему `socket_name()`, закрывает его на выходе (как `_on_quit`) и
# крутит настоящий цикл событий Qt. `bootstrap()` заменён паузой: на Steam
# Deck подготовка с `yt-dlp --version` и сборкой контроллеров идёт секунды.
_SERVICE = r'''
import os
import sys
import time
import types
from pathlib import Path

from PySide6.QtCore import QCoreApplication

from mediadl.app import main as app_main
from mediadl.ui.bridge import LocalApiBridge

record = Path(os.environ["MDA_TEST_RECORD"])
delay = float(os.environ.get("MDA_TEST_START_DELAY", "0"))
# Сколько служба закрывается после просьбы уйти. `Application._on_quit`
# ждёт остановки загрузок до 8 с (`QueueManager.shutdown`, `waitForDone(8000)`).
quit_delay = float(os.environ.get("MDA_TEST_QUIT_DELAY", "0"))
me = os.getpid()
(record / f"started-{me}").write_text(" ".join(sys.argv[1:]), encoding="utf-8")


def _queue():
    return types.SimpleNamespace(
        activeCount=0, paused=False, totalSpeedText="",
        model=types.SimpleNamespace(items=[]),
    )


def _watch():
    # Поля, которые читает снимок `LocalApiBridge.snapshot()`. Комнаты у
    # стенда нет: `roomReserved` (`WatchController`) ложно — ни подтверждённой
    # комнаты, ни входа, ждущего ответа. Без любого из полей снимок падает
    # `AttributeError`, и служба отвечает на `hello` отказом.
    return types.SimpleNamespace(
        servers=[], publicRooms=[], connected=False, status="", roomCode="",
        inRoom=False, roomReserved=False, isHost=False, roomPrivate=False,
        canControl=False, members=[], queue=[], roomRunning=False,
        playbackReady=False, position=0.0, duration=0.0, volume=60,
        downloading=False, downloadProgress=0.0, downloadText="",
        browserPlayerUrl="", overlayVisible=False, fullscreenExitRevision=0,
    )


class ServiceApplication:
    qt_app = None

    def create(self, arguments):
        self.qt_app = QCoreApplication.instance() or QCoreApplication(list(arguments))
        return self.qt_app

    def attach(self, _boot):
        return None

    def run(self, _arguments):
        raise AssertionError("служба не открывает окно")

    def prepare_room_handoff(self):
        # Договор `Application.prepare_room_handoff`: служба уступает окну,
        # только если комнату некуда терять или сервер подтвердил передачу.
        # Комнаты у стенда нет (`roomReserved` ложно) — передавать нечего,
        # и `WatchController.prepare_handoff` в этом случае отвечает True.
        return True

    def run_service(self, _arguments):
        bridge = LocalApiBridge({"queue": _queue(), "watch": _watch()}, self.qt_app)
        if not bridge.start():
            raise RuntimeError("Не удалось открыть локальный API Decky")
        # Порядок `_on_quit`: сначала API (сокет исчезает сразу), потом
        # остановка очереди загрузок.
        self.qt_app.aboutToQuit.connect(bridge.close)
        self.qt_app.aboutToQuit.connect(lambda: time.sleep(quit_delay))
        (record / f"ready-{me}").write_text("", encoding="utf-8")
        return self.qt_app.exec()


def cold_bootstrap():
    time.sleep(delay)
    return object()


app_main.Application = ServiceApplication
app_main.bootstrap = cold_bootstrap
code = app_main.main([sys.argv[0], *sys.argv[1:]])
(record / f"exited-{me}").write_text(str(code), encoding="utf-8")
sys.exit(code)
'''

# `systemctl --user` по договору systemd для юнита `Type=simple` из
# `linux_integration._install_service`: `start` у запущенного юнита ничего
# не делает, у незапущенного — fork/exec и сразу код 0, не дожидаясь
# готовности процесса; `is-active` — 0, только пока процесс юнита жив
# (не зомби), иначе 3. Бэкенд Decky спрашивает `is-active`, пока ждёт
# службу: заглушка без него отвечала «неизвестная команда», и бэкенд
# считал живой юнит умершим. Окружение юнита — его строки Environment=.
_SYSTEMCTL = """#!/bin/sh
pidfile="$MDA_TEST_RECORD/unit.pid"
alive() {
    [ -f "$pidfile" ] || return 1
    pid=$(cat "$pidfile")
    kill -0 "$pid" 2>/dev/null || return 1
    state=$(sed 's/.*) //' "/proc/$pid/stat" 2>/dev/null | cut -d' ' -f1)
    [ -n "$state" ] && [ "$state" != "Z" ]
}
case "$*" in
    "--user start mda.service")
        alive && exit 0
        QT_QPA_PLATFORM=offscreen MDA_BROWSER_PLAYER=1 "$MDA_TEST_APPIMAGE" --service >/dev/null 2>&1 &
        echo $! > "$pidfile"
        exit 0
        ;;
    "--user is-active mda.service")
        if alive; then echo active; exit 0; fi
        echo inactive
        exit 3
        ;;
esac
echo "Unknown command verb $*." >&2
exit 1
"""


def _load_decky_backend(monkeypatch) -> types.ModuleType:
    """Бэкенд плагина так, как его грузит Decky Loader: с модулем `decky`."""
    fake = types.ModuleType("decky")
    # `decky.logger` у Decky Loader — `logging.Logger` со всеми уровнями.
    fake.logger = logging.getLogger("decky.mda-test")  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "decky", fake)
    spec = importlib.util.spec_from_file_location("mda_decky_backend_r2", DECKY_BACKEND)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class _Deck:
    """Steam Deck одного пользователя: каталоги, AppImage, launcher.json, systemctl."""

    def __init__(self, root: Path, monkeypatch) -> None:
        self.home = root / "home"
        self.data = self.home / ".local" / "share"
        self.runtime = root / "run-user"
        self.record = root / "record"
        tools = root / "bin"
        for folder in (self.home, self.data, self.record, tools):
            folder.mkdir(parents=True)
        self.runtime.mkdir(mode=0o700)
        service = root / "service.py"
        service.write_text(_SERVICE, encoding="utf-8")
        self.appimage = root / "opt" / "MDA.AppImage"
        self.appimage.parent.mkdir()
        self.appimage.write_text(
            f'#!/bin/sh\nexec "{sys.executable}" "{service}" "$@"\n', encoding="utf-8"
        )
        self.appimage.chmod(0o755)
        (tools / "systemctl").write_text(_SYSTEMCTL, encoding="utf-8")
        (tools / "systemctl").chmod(0o755)
        launcher = self.data / "MDA" / "launcher.json"
        launcher.parent.mkdir(parents=True)
        launcher.write_text(
            json.dumps({"schema": 1, "appimage": str(self.appimage)}), encoding="utf-8"
        )

        monkeypatch.setenv("HOME", str(self.home))
        monkeypatch.setenv("XDG_DATA_HOME", str(self.data))
        monkeypatch.setenv("XDG_RUNTIME_DIR", str(self.runtime))
        monkeypatch.delenv("DBUS_SESSION_BUS_ADDRESS", raising=False)
        monkeypatch.delenv("APPIMAGE", raising=False)
        monkeypatch.setenv("PATH", f"{tools}{os.pathsep}{os.environ.get('PATH', '')}")
        monkeypatch.setenv("PYTHONPATH", str(SRC))
        monkeypatch.setenv("MDA_TEST_RECORD", str(self.record))
        monkeypatch.setenv("MDA_TEST_APPIMAGE", str(self.appimage))
        monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")

    def services(self) -> list[int]:
        return sorted(int(path.name.split("-", 1)[1]) for path in self.record.glob("started-*"))

    @staticmethod
    def alive(pid: int) -> bool:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return False
        # Зомби — уже вышедший процесс, которого просто не дождались.
        try:
            state = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0]
        except OSError:
            return False
        return state != "Z"

    def living(self) -> list[int]:
        return [pid for pid in self.services() if self.alive(pid)]

    def start_service(self) -> subprocess.Popen:
        return subprocess.Popen(
            [str(self.appimage), "--service"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )

    def wait_ready(self, process: subprocess.Popen, timeout: float = 30.0) -> None:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if (self.record / f"ready-{process.pid}").exists():
                return
            if process.poll() is not None:
                raise AssertionError(f"служба вышла, не открыв API (код {process.returncode})")
            time.sleep(0.05)
        raise AssertionError("служба не открыла API")

    def cleanup(self) -> None:
        for pid in self.services():
            if self.alive(pid):
                os.kill(pid, signal.SIGKILL)


def _ask(backend: types.ModuleType, method: str = "hello") -> object:
    plugin = backend.Plugin()
    plugin._request_id = 0
    return asyncio.run(plugin._request(method, {}))


# ---------------------------------------------------------------- CF2-1


@linux_only
def test_decky_brings_up_a_service_that_starts_slower_than_three_seconds(
    tmp_path, monkeypatch
):
    """CF2-1. Ключевое требование: служба, стартующая дольше трёх секунд, поднимается и живёт.

    Что видит человек: Steam Deck только что включён, он открывает панель
    MDA в Gaming Mode. Бэкенд Decky просит `systemctl --user start
    mda.service`; холодный запуск AppImage с `bootstrap()` (`yt-dlp
    --version`, база, контроллеры) идёт дольше трёх секунд. Панель
    показывает «Служба MDA не запустилась. Один раз откройте установленную
    MDA в Desktop Mode», а совет не помогает: при каждом опросе всё
    повторяется.

    Причина — две половины одного сбоя:
    * `linux/decky/main.py:115-116` — через 3 с (`_wait_for_socket(3.0)`)
      бэкенд считает, что systemd не справился, и запускает из
      launcher.json вторую службу, хотя первая жива и держит замок. Срок
      угадан по времени, а не спрошен у источника;
    * `src/mediadl/app/main.py:87-118` — вторая `--service`, не получив
      замка, будит владельца (`wake_running_instance`), а служба на любое
      пробуждение выходит (`main.py:145`, `guard.activated -> qt_app.quit`),
      едва войдя в цикл событий. Вторая уходит с кодом 0, systemd с
      `Restart=on-failure` первую не поднимает — служб не остаётся ни одной.
    """
    backend = _load_decky_backend(monkeypatch)
    deck = _Deck(tmp_path, monkeypatch)
    monkeypatch.setenv("MDA_TEST_START_DELAY", "5")
    plugin = backend.Plugin()
    plugin._request_id = 0
    plugin._spawned = None
    try:
        failure = ""
        try:
            asyncio.run(plugin._ensure_service())
        except RuntimeError as error:
            failure = str(error)
        # Служба, получившая просьбу уйти, выходит при входе в цикл событий;
        # даём этому случиться, прежде чем смотреть, кто жив.
        time.sleep(3.0)
        living = deck.living()
        try:
            _ask(backend)
            answered = True
        except Exception:
            answered = False
        assert not failure and answered and len(living) == 1, (
            "холодный запуск службы дольше 3 с: "
            f"_ensure_service — {failure or 'вернул успех'}; "
            f"запущено служб {len(deck.services())}, живых {len(living)}, "
            f"API {'отвечает' if answered else 'не отвечает'}. Бэкенд Decky "
            "поднял вторую службу из launcher.json, она разбудила первую, "
            "и первая ушла по просьбе «уступить окну»"
        )
    finally:
        deck.cleanup()


# ---------------------------------------------------------------- CF2-2


@linux_only
def test_second_service_start_does_not_shut_down_the_running_service(
    tmp_path, monkeypatch
):
    """CF2-2. Ключевое требование: повторный запуск `--service` не гасит работающую службу.

    Что видит человек: служба MDA работает в Gaming Mode — человек в
    комнате, идёт загрузка. Её главный поток на несколько секунд занят
    (Decky ждёт ответа 5 с на подключение и 10 с на строку), и бэкенд
    Decky, не дождавшись `hello`, запускает службу ещё раз из
    launcher.json (`linux/decky/main.py:93-116`). Вторая служба уходит
    сразу, но и первая закрывается: человек выброшен из комнаты, загрузки
    остановлены, видео в Steam пропало.

    Причина: `src/mediadl/app/main.py:87-118`. Не получив замка, запуск
    будит владельца независимо от того, кто он сам; владелец-служба
    понимает любое пробуждение как передачу окну и выходит
    (`main.py:145`, `guard.activated.connect(qt_app.quit)`). Окна при этом
    не появляется — вторая тоже служба.
    """
    deck = _Deck(tmp_path, monkeypatch)
    backend = _load_decky_backend(monkeypatch)
    first = deck.start_service()
    try:
        deck.wait_ready(first)
        assert _ask(backend) is not None

        second = deck.start_service()
        second.wait(timeout=30)
        # Пробуждение доходит через цикл событий — время на это есть.
        time.sleep(2.0)

        still_running = first.poll() is None
        try:
            _ask(backend)
            answered = True
        except Exception:
            answered = False
        assert still_running and answered, (
            "вторая --service, не получив замка, разбудила работающую службу, "
            f"и та завершилась (код {first.returncode}); вторая вышла с кодом "
            f"{second.returncode}. Служб не осталось, API "
            f"{'отвечает' if answered else 'не отвечает'}"
        )
    finally:
        deck.cleanup()
        for process in (first,):
            if process.poll() is None:
                process.kill()
            process.wait(timeout=5)


# ---------------------------------------------------------------- CF2-6


@linux_only
def test_window_waits_for_a_service_that_closes_longer_than_four_seconds(
    tmp_path, monkeypatch, qapp
):
    """CF2-6. Ключевое требование: ярлык открывает окно, даже если служба закрывается дольше 4 с.

    Что видит человек: в Desktop Mode работает служба MDA, у неё идёт
    загрузка. Он нажимает ярлык MDA: служба по просьбе уступить окну
    закрывается — останавливает загрузку, выходит из комнаты, — а окно так
    и не появляется. Служба тоже исчезла; только второе нажатие открывает
    приложение.

    Причина: `src/mediadl/app/main.py:99-118` — после просьбы оконный запуск
    ждёт замок ровно 4 с, срок угадан. Сама служба по своему же устройству
    вправе закрываться дольше: `Application._on_quit` ждёт остановки
    загрузок до 8 с (`queue/manager.py:619`, `waitForDone(8000)`), и всё это
    время держит замок. Не дождавшись, запуск уходит через `else: return 0`.
    """
    from mediadl.app import main as app_main
    from mediadl.services import linux_integration
    from mediadl.utils import paths

    deck = _Deck(tmp_path, monkeypatch)
    monkeypatch.setenv("MDA_TEST_QUIT_DELAY", "5")
    monkeypatch.setattr(paths, "app_data_dir", lambda: deck.data / "MDA")
    service = deck.start_service()
    try:
        deck.wait_ready(service)
        opened: list[list[str]] = []

        class WindowApplication:
            """Оконная часть приложения: всё, что идёт после замка."""

            qt_app = qapp

            def create(self, _arguments):
                return qapp

            def attach(self, _boot):
                return None

            def show_window(self):
                return None

            def run(self, arguments):
                opened.append(list(arguments))
                return 0

        monkeypatch.setattr(sys, "excepthook", sys.excepthook)
        # main() дописывает SSL_CERT_FILE через setdefault: вернуть как было.
        monkeypatch.setenv("SSL_CERT_FILE", "")
        monkeypatch.delenv("SSL_CERT_FILE")
        monkeypatch.setattr(app_main, "Application", WindowApplication)
        monkeypatch.setattr(app_main, "bootstrap", lambda: object())
        monkeypatch.setattr(app_main, "block_foreign_injections", lambda: False)
        monkeypatch.setattr(app_main.crash_reports, "start_fault_log", lambda: False)
        monkeypatch.setattr(linux_integration, "remember_launcher", lambda: None)

        started = time.monotonic()
        result = app_main.main(["MDA"])
        waited = time.monotonic() - started

        service.wait(timeout=30)
        assert service.returncode == 0, "служба уступила ядро по просьбе окна"
        assert opened, (
            f"служба закрывалась 5 с и ушла, а окно не открылось: main вернул "
            f"{result} через {waited:.1f} с — оконный запуск ждёт замок только 4 с"
        )
    finally:
        if service.poll() is None:
            service.kill()
            service.wait(timeout=5)
        deck.cleanup()
