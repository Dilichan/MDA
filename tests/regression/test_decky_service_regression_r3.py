"""Исправления после тестировщика 2: плагин Decky ждёт службу по фактам, а не по сроку.

Что видит человек на Steam Deck: только что включил приставку и открыл
панель MDA в Gaming Mode. Бэкенд плагина (`linux/decky/main.py`, коммит
278a708) просит `systemctl --user start mda.service`; холодный старт
AppImage с подготовкой (`yt-dlp --version`, база, контроллеры) идёт больше
10 секунд. Раньше бэкенд через 3 с решал, что systemd не справился, и
поднимал из launcher.json вторую службу рядом с живой первой, а через 15 с
сдавался с «Служба MDA не запустилась».

Теперь живой служба считается, пока так говорит хоть один факт: юнит
(`systemctl --user is-active`), запущенный бэкендом процесс
(`Popen.poll() is None`) или замок каталога данных в руках процесса
`--service` (`service_owns_data`). Умерли все — запасной запуск из
launcher.json; не поднялся и он — честный отказ `SERVICE_NOT_STARTED`; жива,
но молчит дольше предохранителя `SERVICE_START_LIMIT` — честный отказ
`SERVICE_NOT_ANSWERING` без второй службы (CLAUDE.md, «Решения — по флагам,
а не по времени»).

Настоящие здесь бэкенд плагина целиком, `app/main.py --service` (замок
`SingleInstance`, номер владельца в файле замка, канал передачи окна),
локальный API `LocalApiBridge`, процессы, Unix-сокеты и `sh`. Подменены по
их договорам:

* `systemctl --user` для юнита `Type=simple` из
  `linux_integration._install_service`: `start` у живого юнита ничего не
  делает и отвечает 0; у неживого — fork/exec и сразу 0, не дожидаясь
  готовности процесса и даже если exec потом провалится (systemd.service(5),
  «Type=simple»); `is-active` — 0, только пока процесс юнита жив, иначе 3.
  Без каталога сессии или без шины — код 1, как у настоящего; при зависшей
  шине не отвечает вовсе, пока процесс не снимут.
  `Restart=on-failure` заглушка не повторяет: перезапуск через 2 с лишь
  добавил бы гонку за замок, проигравший в которой выходит с 0 (коммит
  32945a9), а в случае «AppImage переложили» каждый перезапуск падает так
  же, как первый;
* `Application` — стенд, который делает то же, что настоящий там, где это
  касается плагина: служба поднимает настоящий `LocalApiBridge` по
  настоящему `socket_name()` и крутит цикл событий Qt, окно крутит цикл до
  команды «стоп». `bootstrap()` заменён паузой холодного старта той же
  длины и на том же месте — после замка и до открытия API; служба может
  упасть посреди неё (её убивает SIGKILL — как systemd-oomd);
* сам AppImage — сценарий `sh`, который `exec`-ом запускает стенд.

Тот же факт «замок держит живой `--service`» второй запуск приложения
узнаёт своим `SingleInstance.owner_is_service` (коммит 8b2ab3c): ярлык,
нажатый при работающей службе, ждёт её ухода, а при работающем окне — нет.
Последние проверки ставят каждое состояние владельца настоящими процессами
и спрашивают оба места.

Время в проверках — только предохранитель самой проверки от зависания;
решения ждут фактов: записей стенда, кодов процессов, ответа API. Запуски
служб считаются в момент запуска (`systemctl start`, `Popen` плагина), а не
по записи стенда о себе, которая отстаёт на время старта Python.

Требуют Linux (`fcntl`, `/proc`, Unix-сокеты): гоняются в контейнере
`mda-linux-test`; кроме ответа Windows для `owner_is_service`.
"""

from __future__ import annotations

import asyncio
import contextlib
import importlib.util
import json
import logging
import os
import signal
import socket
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
    not sys.platform.startswith("linux"), reason="замок flock, /proc, Unix-сокеты и Decky — Linux"
)

# Холодный старт дольше 10 с: дольше ожидания самого `systemctl` и дольше
# прежних угаданных сроков (3 с, потом ещё 12 с).
COLD_START = 16.0

# MDA: настоящий `mediadl.app.main.main`. Вместо `Application` — стенд (см.
# описание модуля). Записи в каталоге MDA_TEST_RECORD — факты для проверки:
# started — процесс запущен (кем), booting — замок взят, идёт подготовка,
# ready — API открыт (служба) или цикл событий идёт (окно), exited — код.
_MDA = r'''
import os
import signal
import sys
import time
import types
from pathlib import Path

from PySide6.QtCore import QCoreApplication, QTimer

from mediadl.app import main as app_main
from mediadl.ui.bridge import LocalApiBridge

record = Path(os.environ["MDA_TEST_RECORD"])
me = os.getpid()
by = os.environ.get("MDA_TEST_BY", "launcher.json")
delay = float(os.environ.get("MDA_TEST_START_DELAY", "0"))
quit_delay = float(os.environ.get("MDA_TEST_QUIT_DELAY", "0"))
crashing = by in os.environ.get("MDA_TEST_CRASH", "").split(",")


def note(name, text=""):
    (record / f"{name}-{me}").write_text(text, encoding="utf-8")


note("started", by)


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
        canControl=False, canStartAnyway=False, members=[], queue=[], roomRunning=False,
        playbackReady=False, position=0.0, duration=0.0, volume=60,
        downloading=False, downloadProgress=0.0, downloadText="",
        browserPlayerUrl="", overlayVisible=False, fullscreenExitRevision=0,
    )


class StandApplication:
    qt_app = None

    def create(self, arguments):
        self.qt_app = QCoreApplication.instance() or QCoreApplication(list(arguments))
        return self.qt_app

    def attach(self, _boot):
        return None

    def show_window(self):
        note("shown")

    def prepare_room_handoff(self):
        # Договор `Application.prepare_room_handoff`: служба уступает окну,
        # только если комнату некуда терять или сервер подтвердил передачу.
        # Комнаты у стенда нет (`roomReserved` ложно) — передавать нечего,
        # и `WatchController.prepare_handoff` в этом случае отвечает True.
        return True

    def run_service(self, _arguments):
        bridge = LocalApiBridge({"queue": _queue(), "watch": _watch()}, self.qt_app)
        if not bridge.start():
            raise RuntimeError("локальный API не открыт")
        # Порядок `Application._on_quit`: сначала API, потом остановка
        # загрузок (до 8 с у настоящей), всё это время замок у службы.
        self.qt_app.aboutToQuit.connect(bridge.close)
        self.qt_app.aboutToQuit.connect(lambda: note("yielding", by))
        self.qt_app.aboutToQuit.connect(lambda: time.sleep(quit_delay))
        note("ready", by)
        return self.qt_app.exec()

    def run(self, _arguments):
        stop = record / "stop"
        timer = QTimer(self.qt_app)
        timer.timeout.connect(lambda: stop.exists() and self.qt_app.quit())
        timer.start(100)
        note("ready", "window")
        return self.qt_app.exec()


def cold_bootstrap():
    # Сюда доходит только владелец замка: подготовка идёт после него.
    note("booting", by)
    if crashing:
        time.sleep(1.0)
        os.kill(me, signal.SIGKILL)
    time.sleep(delay)
    return object()


app_main.Application = StandApplication
app_main.bootstrap = cold_bootstrap
code = app_main.main([sys.argv[0], *sys.argv[1:]])
note("exited", str(code))
sys.exit(code)
'''

# `systemctl --user` по договору systemd для юнита `Type=simple` (см. описание модуля).
_SYSTEMCTL = r"""#!/bin/sh
echo "$*" >> "$MDA_TEST_RECORD/systemctl.log"
if [ -z "${XDG_RUNTIME_DIR:-}" ] || [ "${MDA_TEST_SYSTEMCTL:-}" = "no-bus" ]; then
    echo 'Failed to connect to bus: No such file or directory' >&2
    exit 1
fi
if [ "${MDA_TEST_SYSTEMCTL:-}" = "hang" ]; then
    # Шина сессии зависла: systemctl не отвечает вовсе.
    echo "$$" >> "$MDA_TEST_RECORD/hung"
    exec sleep 3600
fi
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
        MDA_TEST_BY=systemd QT_QPA_PLATFORM=offscreen MDA_BROWSER_PLAYER=1 \
            "$MDA_TEST_UNIT_EXEC" --service </dev/null >/dev/null 2>&1 &
        echo $! > "$pidfile"
        echo "systemd $!" >> "$MDA_TEST_RECORD/launches"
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


def _load_backend(monkeypatch) -> types.ModuleType:
    """Бэкенд плагина так, как его грузит Decky Loader: с модулем `decky`."""
    fake = types.ModuleType("decky")
    # `decky.logger` у Decky Loader — `logging.Logger` со всеми уровнями.
    fake.logger = logging.getLogger("decky.mda-test")  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "decky", fake)
    spec = importlib.util.spec_from_file_location("mda_decky_backend_r3_fixes", DECKY_BACKEND)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class _Deck:
    """Steam Deck одного пользователя: каталоги, AppImage, юнит, launcher.json, systemctl."""

    def __init__(
        self, root: Path, monkeypatch, *, backend: types.ModuleType | None = None, unit_exec: str = "appimage"
    ) -> None:
        home = root / "home"
        self.data = home / ".local" / "share"
        self.runtime = root / "run-user"
        self.record = root / "record"
        tools = root / "bin"
        for folder in (home, self.data, self.record, tools):
            folder.mkdir(parents=True)
        self.runtime.mkdir(mode=0o700)
        stand = root / "mda.py"
        stand.write_text(_MDA, encoding="utf-8")
        self.appimage = root / "opt" / "MDA.AppImage"
        self.appimage.parent.mkdir()
        self.appimage.write_text(
            f'#!/bin/sh\nexec "{sys.executable}" "{stand}" "$@"\n', encoding="utf-8"
        )
        self.appimage.chmod(0o755)
        (tools / "systemctl").write_text(_SYSTEMCTL, encoding="utf-8")
        (tools / "systemctl").chmod(0o755)
        launcher = self.data / "MDA" / "launcher.json"
        launcher.parent.mkdir(parents=True)
        launcher.write_text(json.dumps({"schema": 1, "appimage": str(self.appimage)}), encoding="utf-8")
        # Юнит смотрит туда, где AppImage больше нет: его переложили, а
        # launcher.json уже знает новое место.
        moved = root / "old place" / "MDA.AppImage"

        monkeypatch.setenv("HOME", str(home))
        monkeypatch.setenv("XDG_DATA_HOME", str(self.data))
        monkeypatch.setenv("XDG_RUNTIME_DIR", str(self.runtime))
        monkeypatch.delenv("DBUS_SESSION_BUS_ADDRESS", raising=False)
        monkeypatch.delenv("APPIMAGE", raising=False)
        for name in ("MDA_TEST_BY", "MDA_TEST_CRASH", "MDA_TEST_SYSTEMCTL", "MDA_BROWSER_PLAYER"):
            monkeypatch.delenv(name, raising=False)
        monkeypatch.setenv("PATH", f"{tools}{os.pathsep}{os.environ.get('PATH', '')}")
        monkeypatch.setenv("PYTHONPATH", str(SRC))
        monkeypatch.setenv("MDA_TEST_RECORD", str(self.record))
        monkeypatch.setenv("MDA_TEST_UNIT_EXEC", str(moved if unit_exec == "moved" else self.appimage))
        monkeypatch.setenv("MDA_TEST_START_DELAY", str(COLD_START))
        monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
        self.launches = self.record / "launches"
        self.launches.touch()
        if backend is not None:
            # Запуск из launcher.json учитывается в момент `Popen`, а не когда
            # стенд успеет записать о себе: иначе вторая служба, запущенная
            # за миг до ответа, не попала бы в счёт.
            real_popen = subprocess.Popen

            def counted_popen(args, *rest, **options):
                process = real_popen(args, *rest, **options)
                self._count("launcher.json", process.pid)
                return process

            monkeypatch.setattr(
                backend, "subprocess", types.SimpleNamespace(Popen=counted_popen, DEVNULL=subprocess.DEVNULL)
            )

    def _count(self, by: str, pid: int) -> None:
        with self.launches.open("a", encoding="utf-8") as file:
            file.write(f"{by} {pid}\n")

    def started(self) -> list[tuple[str, int]]:
        """Кто запускал MDA и номер процесса — записано в момент запуска.

        `systemctl start` записывает запуск юнита до того, как ответит,
        плагин — в `Popen`, проверка — в `launch`. Запуск, у которого exec
        потом не удался, тоже запуск.
        """
        entries = []
        for line in self.launches.read_text(encoding="utf-8").splitlines():
            by, _, pid = line.rpartition(" ")
            entries.append((by, int(pid)))
        return entries

    def by(self) -> list[str]:
        return sorted(by for by, _pid in self.started())

    @staticmethod
    def alive(pid: int) -> bool:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return False
        try:
            state = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0]
        except OSError:
            return False
        return state != "Z"

    def living(self) -> list[str]:
        return sorted(by for by, pid in self.started() if self.alive(pid))

    def launch(self, *arguments: str, by: str, cold_start: float | None = None) -> subprocess.Popen:
        delay = os.environ["MDA_TEST_START_DELAY"] if cold_start is None else str(cold_start)
        process = subprocess.Popen(
            [str(self.appimage), *arguments],
            env={**os.environ, "MDA_TEST_BY": by, "MDA_TEST_START_DELAY": delay},
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        self._count(by, process.pid)
        return process

    def wait_for(self, name: str, process: subprocess.Popen, timeout: float = 60.0) -> None:
        deadline = time.monotonic() + timeout
        while not (self.record / f"{name}-{process.pid}").exists():
            if process.poll() is not None:
                raise AssertionError(f"процесс вышел (код {process.returncode}), не дойдя до «{name}»")
            if time.monotonic() > deadline:
                raise AssertionError(f"процесс не дошёл до «{name}» за {timeout} с")
            time.sleep(0.05)

    def cleanup(self) -> None:
        (self.record / "stop").write_bytes(b"")
        pids = {pid for _by, pid in self.started()}
        pids |= {int(path.name.split("-", 1)[1]) for path in self.record.glob("started-*")}
        hung = self.record / "hung"
        if hung.exists():
            pids |= {int(line) for line in hung.read_text(encoding="utf-8").split()}
        for pid in pids:
            with contextlib.suppress(ProcessLookupError):
                os.kill(pid, signal.SIGKILL)


def _plugin(backend: types.ModuleType):
    plugin = backend.Plugin()
    plugin._request_id = 0
    plugin._spawned = None
    return plugin


def _answers(backend: types.ModuleType) -> bool:
    """Отвечает ли служба на `hello` — вопрос новым экземпляром плагина."""
    try:
        asyncio.run(_plugin(backend)._request("hello", {}))
    except Exception:
        return False
    return True


async def _guarded(awaitable, guard: float, what: str):
    """Предохранитель проверки: вместо зависания — понятный провал."""
    try:
        return await asyncio.wait_for(awaitable, timeout=guard)
    except TimeoutError:
        pytest.fail(f"{what}: ответа нет и через {guard:.0f} с")


async def _panel(plugin, guard: float) -> dict:
    """Панель MDA: `status()` раз в секунду внахлёст, как фронтенд, — до первого ответа.

    Возвращает первый пришедший ответ (снимок или отказ). Остальные вызовы,
    ещё стоящие в очереди, снимаются: человек увидел ответ первого.
    """
    calls: list[asyncio.Task] = []
    loop = asyncio.get_running_loop()
    deadline = loop.time() + guard
    try:
        while loop.time() < deadline:
            calls.append(asyncio.ensure_future(plugin.status()))
            done, _pending = await asyncio.wait(calls, timeout=1.0, return_when=asyncio.FIRST_COMPLETED)
            if done:
                return calls[min(calls.index(task) for task in done)].result()
        pytest.fail(f"панель не получила ответа и через {guard:.0f} с")
    finally:
        for task in calls:
            task.cancel()
        await asyncio.gather(*calls, return_exceptions=True)


# ------------------------------------------------------------------ (а)


@linux_only
def test_panel_waits_for_a_live_unit_and_starts_no_second_service(tmp_path, monkeypatch):
    """Ключевое требование: пока юнит жив, ни одной службы из launcher.json не запускается.

    Человек открывает панель MDA на только что включённом Steam Deck.
    systemd запустил службу, ей нужно 16 с на холодный старт. Панель
    спрашивает `status()` раз в секунду и должна получить снимок от этой
    службы. Раньше через 3 с бэкенд поднимал вторую из launcher.json рядом
    с живой первой, которая держит замок.
    """
    backend = _load_backend(monkeypatch)
    deck = _Deck(tmp_path, monkeypatch, backend=backend)
    plugin = _plugin(backend)
    try:
        state = asyncio.run(_panel(plugin, guard=COLD_START + 40))
        started, living = deck.by(), deck.living()

        assert "error" not in state, f"служба, которую systemd считает живой, не дождана: {state}"
        assert started == ["systemd"] and plugin._spawned is None, (
            f"пока юнит был жив, запущены службы {started}: бэкенд поднял ещё и из launcher.json"
        )
        assert living == ["systemd"] and _answers(backend), (
            f"после ответа живы {living}, API {'отвечает' if _answers(backend) else 'не отвечает'}"
        )
    finally:
        deck.cleanup()


# ------------------------------------------------------------------ (б)


@linux_only
@pytest.mark.parametrize(
    ("case", "unit_exec", "crash", "expected"),
    [
        ("служба упала посреди холодного старта", "appimage", "systemd", ["launcher.json", "systemd"]),
        ("AppImage переложили, юнит смотрит на старое место", "moved", "", ["launcher.json", "systemd"]),
    ],
    ids=["упала", "переложили"],
)
def test_dead_unit_falls_back_to_launcher_json_which_answers(
    case, unit_exec, crash, expected, tmp_path, monkeypatch
):
    """Ключевое требование: юнит умер — запасной запуск из launcher.json, и панель получает его ответ.

    `systemctl start` у `Type=simple` отвечает 0 и тогда, когда процесс
    юнита тут же умирает. Панель не должна ни сдаться, ни ждать
    предохранителя `SERVICE_START_LIMIT` (90 с), положенного только живой,
    но молчащей службе: юнит умер — это факт (`is-active` = 3), и служба
    поднимается из launcher.json. Предохранитель проверки — 60 с, меньше
    90: ожидание предела вместо факта он и поймает.
    """
    backend = _load_backend(monkeypatch)
    deck = _Deck(tmp_path, monkeypatch, backend=backend, unit_exec=unit_exec)
    monkeypatch.setenv("MDA_TEST_CRASH", crash)
    plugin = _plugin(backend)
    try:
        state = asyncio.run(_panel(plugin, guard=60))
        started, living = deck.by(), deck.living()

        assert "error" not in state, f"{case}: панель получила {state} вместо снимка службы"
        assert started == expected and living == ["launcher.json"], (
            f"{case}: запущены {started}, живы {living}; ожидалась одна живая служба из launcher.json"
        )
        assert _answers(backend), f"{case}: служба из launcher.json жива, но API не отвечает"
    finally:
        deck.cleanup()


# ------------------------------------------------------------------ (в)


@linux_only
@pytest.mark.parametrize(
    ("case", "systemctl", "expected"),
    [
        ("юнит упал, запасная тоже", "", ["launcher.json", "systemd"]),
        ("systemctl без шины, запасная упала", "no-bus", ["launcher.json"]),
    ],
    ids=["юнит-и-запасная", "без-systemd"],
)
def test_fallback_that_dies_too_is_an_honest_refusal(case, systemctl, expected, tmp_path, monkeypatch):
    """Ключевое требование: не поднялся и запасной запуск — честный отказ `SERVICE_NOT_STARTED`, сразу.

    Человек видит в панели «Служба MDA не запустилась…» с советом, а не
    вечное ожидание и не «запущена, но не отвечает»: служб нет ни одной, и
    это факт. Предохранитель проверки — 60 с, меньше `SERVICE_START_LIMIT`.
    """
    backend = _load_backend(monkeypatch)
    deck = _Deck(tmp_path, monkeypatch, backend=backend)
    monkeypatch.setenv("MDA_TEST_CRASH", "systemd,launcher.json")
    if systemctl:
        monkeypatch.setenv("MDA_TEST_SYSTEMCTL", systemctl)
    plugin = _plugin(backend)
    try:
        state = asyncio.run(_guarded(plugin.status(), 60, f"{case}: status()"))
        started = deck.by()

        assert state == {"error": backend.SERVICE_NOT_STARTED}, f"{case}: панель показала {state}"
        assert started == expected and deck.living() == [], (
            f"{case}: запущены {started}, живы {deck.living()}"
        )
    finally:
        deck.cleanup()


# ------------------------------------------------------------------ (г)


@linux_only
@pytest.mark.parametrize(
    "source",
    ["юнит", "запущенный плагином процесс", "служба прежнего экземпляра плагина"],
)
def test_live_silent_service_is_an_honest_refusal_without_a_second_one(source, tmp_path, monkeypatch):
    """Ключевое требование: служба жива, но молчит дольше предохранителя — `SERVICE_NOT_ANSWERING`, второй нет.

    Служба повисла в подготовке (сетевой диск, зависший `yt-dlp`): процесс
    жив и держит замок, API не открыт. Панель обязана честно отказать —
    «Служба MDA запущена, но не отвечает…» — и не запускать запасную рядом
    с живой основной (CLAUDE.md, «Решения — по флагам», условие 2).
    Предохранитель `SERVICE_START_LIMIT` здесь уменьшен до 8 с, чтобы
    проверка не ждала 90.

    Источник «жива» — каждый из трёх фактов бэкенда: юнит (`is-active`),
    процесс, запущенный этим экземпляром плагина, и замок каталога данных
    в руках `--service`. Последний — после перезагрузки плагина Decky
    (обновление, перезапуск Decky): `_unload` забывает запущенный процесс,
    а служба живёт дальше; `systemctl --user` без шины не работает.
    """
    backend = _load_backend(monkeypatch)
    deck = _Deck(tmp_path, monkeypatch, backend=backend)
    monkeypatch.setenv("MDA_TEST_START_DELAY", "3600")
    monkeypatch.setattr(backend, "SERVICE_START_LIMIT", 8.0)
    expected = ["systemd"]
    earlier = None
    if source != "юнит":
        monkeypatch.setenv("MDA_TEST_SYSTEMCTL", "no-bus")
        expected = ["launcher.json"]
    if source == "служба прежнего экземпляра плагина":
        earlier = deck.launch("--service", by="launcher.json")
        deck.wait_for("booting", earlier)
    plugin = _plugin(backend)
    try:
        state = asyncio.run(_guarded(plugin.status(), 60, f"{source}: status()"))
        started, living = deck.by(), deck.living()

        assert state == {"error": backend.SERVICE_NOT_ANSWERING}, f"{source}: панель показала {state}"
        assert started == expected and living == expected, (
            f"{source}: служба жива и молчит, а запущены {started} (живы {living}) — "
            "рядом с живой основной запущена вторая"
        )
    finally:
        deck.cleanup()
        if earlier is not None:
            earlier.wait(timeout=10)


# ------------------------------------------------------------------ (д)


@linux_only
def test_overlapping_status_calls_start_the_service_once(tmp_path, monkeypatch):
    """Ключевое требование: два `status()` внахлёст запускают службу один раз.

    Панель и окно комнаты спрашивают службу раз в секунду, независимо друг
    от друга. `systemctl --user` не работает (нет шины сессии), служба
    поднимается из launcher.json и стартует 16 с. Окно комнаты спрашивает
    через секунду после панели, пока та ещё ждёт. Подняться должна одна
    служба, и оба получить снимок.
    """
    backend = _load_backend(monkeypatch)
    deck = _Deck(tmp_path, monkeypatch, backend=backend)
    monkeypatch.setenv("MDA_TEST_SYSTEMCTL", "no-bus")
    plugin = _plugin(backend)

    async def panel_and_room_window():
        async def room_window():
            # Окно комнаты открывается, когда панель уже ждёт службу: она запущена.
            while not deck.started():
                await asyncio.sleep(0.05)
            return await plugin.status()

        return await asyncio.gather(plugin.status(), room_window())

    try:
        panel, room = asyncio.run(_guarded(panel_and_room_window(), COLD_START + 40, "status() внахлёст"))
        started = deck.by()

        assert "error" not in panel and "error" not in room, f"панель получила {panel}, окно комнаты — {room}"
        assert started == ["launcher.json"], (
            f"два вызова status() внахлёст запустили службы {started} — каждый поднял свою"
        )
    finally:
        deck.cleanup()



# --------------------------------------------------- зависший systemctl


@linux_only
def test_hung_systemctl_is_killed_and_the_service_comes_up_from_launcher_json(tmp_path, monkeypatch):
    """Ключевое требование: зависший `systemctl` снимается, а служба поднимается из launcher.json.

    Шина сессии зависла (так бывает сразу после входа в Gaming Mode):
    `systemctl --user start` не отвечает. Через предохранитель в 10 с бэкенд
    обязан снять этот процесс — иначе каждый следующий вопрос панели
    оставлял бы ещё один висящий `systemctl` — и поднять службу сам.
    """
    backend = _load_backend(monkeypatch)
    deck = _Deck(tmp_path, monkeypatch, backend=backend)
    monkeypatch.setenv("MDA_TEST_SYSTEMCTL", "hang")
    monkeypatch.setenv("MDA_TEST_START_DELAY", "2")
    plugin = _plugin(backend)
    try:
        state = asyncio.run(_guarded(plugin.status(), 60, "status() при зависшем systemctl"))
        hung = [int(line) for line in (deck.record / "hung").read_text(encoding="utf-8").split()]

        assert "error" not in state, f"панель получила {state}"
        assert hung and not any(deck.alive(pid) for pid in hung), (
            f"зависший systemctl остался висеть: живы {[pid for pid in hung if deck.alive(pid)]}"
        )
        assert deck.by() == ["launcher.json"] and deck.living() == ["launcher.json"], (
            f"запущены {deck.by()}, живы {deck.living()}"
        )
    finally:
        deck.cleanup()

# ------------------------------------------------------------------ (е)


# Кто держит замок каталога данных, решают в двух местах по одному правилу:
# плагин (`service_owns_data`, Python Decky не видит кода приложения) и второй
# запуск приложения (`SingleInstance.owner_is_service`, коммит 8b2ab3c).
# Правило: владелец — служба, пока номер в файле замка принадлежит живому
# процессу с ключом `--service`. Файл замка после выхода владельца остаётся,
# API служба открывает только в конце подготовки и закрывает первым при
# выходе, а файл сокета переживает её аварию. Проверки ниже ставят каждое
# состояние настоящими процессами и спрашивают оба места.


def _second_launch(deck: _Deck, monkeypatch):
    """Замок глазами второго запуска с ярлыка: настоящий `SingleInstance` с тем же каталогом."""
    from mediadl.app.single_instance import SingleInstance
    from mediadl.utils import paths

    monkeypatch.setattr(paths, "app_data_dir", lambda: deck.data / "MDA")
    guard = SingleInstance()
    assert guard.acquire() is False, "проверка не про то: замок свободен"
    return guard


def _owner(deck: _Deck) -> str:
    return (deck.data / "MDA" / ".mda-single-instance.lock").read_text(encoding="ascii").strip()


@linux_only
def test_service_is_the_owner_while_it_prepares_and_while_it_leaves(tmp_path, monkeypatch, qapp):
    """Ключевое требование: владелец-служба узнаётся и пока готовится (API нет), и пока уходит (API закрыт).

    Человек в Desktop Mode жмёт ярлык MDA, а замок держит служба Gaming
    Mode. Пока служба готовится, ярлык обязан узнать в ней службу и
    дождаться её ухода, а не уйти молча; пока она уступает место окну и
    останавливает загрузки, — тоже. Плагин в те же моменты обязан считать
    её живой и не запускать вторую.
    """
    backend = _load_backend(monkeypatch)
    deck = _Deck(tmp_path, monkeypatch, backend=backend)
    api = deck.runtime / "mda" / "control.sock"
    preparing = deck.launch("--service", by="проверка", cold_start=3600)
    monkeypatch.setenv("MDA_TEST_QUIT_DELAY", "3600")
    leaving = None
    try:
        deck.wait_for("booting", preparing)
        guard = _second_launch(deck, monkeypatch)
        assert _owner(deck) == str(preparing.pid) and not api.exists()
        assert guard.owner_is_service() is True, "готовящаяся служба (API ещё нет) не узнана вторым запуском"
        assert backend.service_owns_data() is True, "готовящаяся служба не признана плагином живой"

        preparing.kill()
        preparing.wait(timeout=10)
        leaving = deck.launch("--service", by="проверка", cold_start=0)
        deck.wait_for("ready", leaving)
        # Просьба ярлыка показать окно: служба закрывает API и останавливает загрузки.
        assert guard.wake_running_instance() is True
        deck.wait_for("yielding", leaving)
        assert _owner(deck) == str(leaving.pid) and not api.exists() and leaving.poll() is None
        assert guard.owner_is_service() is True, "уходящая служба (API уже закрыт) не узнана вторым запуском"
        assert backend.service_owns_data() is True, "уходящая служба не признана плагином живой"
        guard.deleteLater()
    finally:
        deck.cleanup()
        for process in (preparing, leaving):
            if process is not None:
                process.wait(timeout=10)


@linux_only
def test_window_with_a_stale_service_socket_is_not_a_service(tmp_path, monkeypatch, qapp):
    """Ключевое требование: работающее окно рядом с файлом сокета от упавшей службы — не служба.

    Служба упала и оставила файл сокета API (Qt убирает его только при
    штатном закрытии); потом человек открыл MDA ярлыком. Второе нажатие
    должно развернуть окно, а не ждать «ухода» владельца, который уступать
    не будет. Плагин при этом обязан понять, что службы нет, и запустить её.
    """
    backend = _load_backend(monkeypatch)
    deck = _Deck(tmp_path, monkeypatch, backend=backend)
    window = deck.launch(by="проверка", cold_start=0)
    try:
        deck.wait_for("ready", window)
        stale = deck.runtime / "mda" / "control.sock"
        stale.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        leftover = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        leftover.bind(str(stale))
        leftover.close()
        guard = _second_launch(deck, monkeypatch)

        assert _owner(deck) == str(window.pid) and stale.exists()
        assert guard.owner_is_service() is False, "окно, рядом с которым лежит файл сокета, принято за службу"
        assert backend.service_owns_data() is False, "окно, держащее замок, принято плагином за службу"
        guard.deleteLater()
    finally:
        deck.cleanup()
        window.wait(timeout=10)


@linux_only
def test_dead_process_in_the_lock_file_is_not_a_service(tmp_path, monkeypatch, qapp):
    """Ключевое требование: номер умершего процесса в файле замка — не служба.

    Службу убил systemd-oomd посреди подготовки: файл замка и номер в нём
    остались. Плагин, принявший их за живую службу, ждал бы ответа до
    предохранителя в 90 с вместо запуска; второй запуск ждал бы «ухода»
    того, кого нет. Мусор вместо номера — тоже не служба.
    """
    backend = _load_backend(monkeypatch)
    deck = _Deck(tmp_path, monkeypatch, backend=backend)
    service = deck.launch("--service", by="проверка", cold_start=3600)
    try:
        deck.wait_for("booting", service)
        service.kill()
        service.wait(timeout=10)
        assert _owner(deck) == str(service.pid), "проверка не про то: файл замка исчез"

        from mediadl.app.single_instance import SingleInstance
        from mediadl.utils import paths

        monkeypatch.setattr(paths, "app_data_dir", lambda: deck.data / "MDA")
        guard = SingleInstance()
        assert guard.owner_is_service() is False, "номер умершей службы признан вторым запуском службой"
        assert backend.service_owns_data() is False, "номер умершей службы признан плагином живой службой"

        (deck.data / "MDA" / ".mda-single-instance.lock").write_text("не номер\n", encoding="utf-8")
        assert guard.owner_is_service() is False and backend.service_owns_data() is False
        guard.deleteLater()
    finally:
        deck.cleanup()


@pytest.mark.skipif(sys.platform != "win32", reason="ответ Windows")
def test_owner_is_never_a_service_on_windows(qapp):
    """Ключевое требование: на Windows владелец замка — не служба, какой бы номер ни был в файле.

    Службы Gaming Mode на Windows нет, а ждать «ухода» окна, которое
    уступать не станет, второй запуск не должен.
    """
    from mediadl.app.single_instance import SingleInstance
    from mediadl.utils import paths

    helper = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)", "--service"])
    try:
        (paths.app_data_dir() / ".mda-single-instance.lock").write_text(str(helper.pid), encoding="ascii")
        guard = SingleInstance()
        assert guard.owner_is_service() is False
        guard.deleteLater()
    finally:
        helper.kill()
        helper.wait(timeout=10)
