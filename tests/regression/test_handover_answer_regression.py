"""Служба, уступающая окну, отвечает до своей остановки; сбой подготовки — отказ.

Что видит человек на Steam Deck. В Desktop Mode работает служба MDA
(`--service`). Человек жмёт ярлык: окно просит службу уступить
(`SingleInstance.ask_owner`), служба отвечает ANSWER и уходит, а окно по
отклику ждёт её замок (`wait_for_release`) и открывается, как только она
ушла. Уходя, служба останавливает загрузки — до 8 с.

* Отклик должен прийти сразу, по факту принятой просьбы. Раньше служба в
  слоте просьбы вызывала `quit()`, а в Qt 6 `QCoreApplication::exit()`
  испускает `aboutToQuit` синхронно: вся остановка службы проходила внутри
  слота, до записи ANSWER. Окно получало отклик лишь после неё, а с
  пределом короче остановки считало службу молчащей (`silent`).
* Сбой подготовки передачи (`prepare_room_handoff` бросил исключение) —
  честный отказ BUSY: служба остаётся, окно сразу говорит «повторите позже».
  Раньше служба всё равно отвечала ANSWER («ухожу»), оставалась жить, а окно
  ждало её ухода до предела.

Настоящие здесь `app/main.py` целиком, `SingleInstance` (flock, номер
владельца в файле замка, канал Qt), `LocalApiBridge`, журнал `setup_logging`
и процессы. Служба — отдельный процесс с `--service` в командной строке:
так `owner_is_service()` у окна истинно, как на Deck. Вместо `Application` —
стенд: он открывает API, закрывает его первым на выходе и потом
«останавливает загрузки» заданное время (`MDA_TEST_QUIT_DELAY`), а
подготовку передачи по `MDA_TEST_HANDOFF=raise` проваливает исключением.
Окно — эта проверка: те же вызовы `SingleInstance`, что делает `main()`
ярлыка, но с раздельными пределами, чтобы отклик и уход службы были видны
порознь.

Решают факты: ответ канала, замок, код процесса, ответ API, строка журнала.
Время — только предохранитель. Требуют Linux (`fcntl`, Unix-сокеты):
гоняются в контейнере `mda-linux-test` (`scripts/test_linux.ps1`).
"""

from __future__ import annotations

import json
import signal
import socket
import subprocess
import sys
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SRC = ROOT / "src"

linux_only = pytest.mark.skipif(
    not sys.platform.startswith("linux"), reason="замок flock и Unix-сокеты — Linux"
)

# Служба уходит 8 с — столько `QueueManager.shutdown` ждёт загрузки. Отклик
# на просьбу — дело одного оборота цикла событий, поэтому окно ждёт его
# заметно меньше этой остановки: пришедший до предела отклик пришёл до
# ухода службы.
QUIT_DELAY = 8.0
ANSWER_LIMIT = 5.0
RELEASE_LIMIT = 30.0

_STAND = r'''
import os
import sys
import time
import types
from pathlib import Path

from PySide6.QtCore import QCoreApplication

from mediadl.app import main as app_main
from mediadl.ui.bridge import LocalApiBridge
from mediadl.utils.logging import setup_logging

record = Path(os.environ["MDA_TEST_RECORD"])
me = os.getpid()
role = "service" if "--service" in sys.argv else "window"
quit_delay = float(os.environ.get("MDA_TEST_QUIT_DELAY", "0"))
handoff = os.environ.get("MDA_TEST_HANDOFF", "ok")


def note(name, text=""):
    (record / f"{name}-{me}").write_text(text, encoding="utf-8")


note("started", role)


def _queue():
    return types.SimpleNamespace(
        activeCount=0, paused=False, totalSpeedText="",
        model=types.SimpleNamespace(items=[]),
    )


def _watch():
    # Поля, которые читает снимок `LocalApiBridge.snapshot()`; комнаты нет.
    return types.SimpleNamespace(
        servers=[], publicRooms=[], connected=False, status="", roomCode="",
        inRoom=False, roomReserved=False, isHost=False, roomPrivate=False,
        canControl=False, members=[], queue=[], roomRunning=False,
        playbackReady=False, position=0.0, duration=0.0, volume=60,
        downloading=False, downloadProgress=0.0, downloadText="",
        browserPlayerUrl="", overlayVisible=False, fullscreenExitRevision=0,
    )


def _bootstrap():
    # Журнал — как у настоящей подготовки: mda.log в каталоге данных.
    setup_logging(to_console=False)
    return object()


class StandApplication:
    qt_app = None

    def create(self, arguments):
        self.qt_app = QCoreApplication.instance() or QCoreApplication(list(arguments))
        return self.qt_app

    def attach(self, _boot):
        note("owner", role)

    def prepare_room_handoff(self):
        note("asked", role)
        if handoff == "raise":
            # Так выглядит сбой связи с сервером комнат посреди подготовки.
            raise RuntimeError("сервер комнат оборвал подготовку передачи")
        return True

    def run_service(self, _arguments):
        bridge = LocalApiBridge({"queue": _queue(), "watch": _watch()}, self.qt_app)
        if not bridge.start():
            raise RuntimeError("локальный API не открыт")
        # Порядок `Application._on_quit`: сначала API, потом очередь загрузок.
        self.qt_app.aboutToQuit.connect(bridge.close)
        self.qt_app.aboutToQuit.connect(lambda: note("yielding", role))
        self.qt_app.aboutToQuit.connect(lambda: time.sleep(quit_delay))
        note("ready", role)
        return self.qt_app.exec()

    def run(self, _arguments):
        raise RuntimeError("окно в этой проверке — сам тест, а не стенд")


app_main.Application = StandApplication
app_main.bootstrap = _bootstrap
code = app_main.main([sys.argv[0], *sys.argv[1:]])
note("exited", str(code))
sys.exit(code)
'''


class _Desktop:
    """Сеанс одного пользователя: каталог данных, каталог сессии, служба MDA."""

    def __init__(self, root: Path, monkeypatch) -> None:
        self.data = root / "home" / ".local" / "share"
        self.runtime = root / "run-user"
        self.record = root / "record"
        for folder in (self.data, self.record):
            folder.mkdir(parents=True)
        self.runtime.mkdir(mode=0o700)
        self.stand = root / "stand.py"
        self.stand.write_text(_STAND, encoding="utf-8")
        self.processes: list[subprocess.Popen] = []

        monkeypatch.setenv("HOME", str(root / "home"))
        monkeypatch.setenv("XDG_DATA_HOME", str(self.data))
        monkeypatch.setenv("XDG_RUNTIME_DIR", str(self.runtime))
        monkeypatch.delenv("APPIMAGE", raising=False)
        monkeypatch.setenv("PYTHONPATH", str(SRC))
        monkeypatch.setenv("MDA_TEST_RECORD", str(self.record))
        monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")

    def launch_service(self) -> subprocess.Popen:
        process = subprocess.Popen(
            [sys.executable, str(self.stand), "--service"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        self.processes.append(process)
        return process

    def has(self, name: str, process: subprocess.Popen) -> bool:
        return (self.record / f"{name}-{process.pid}").exists()

    def wait_for(self, name: str, process: subprocess.Popen, timeout: float = 30.0) -> None:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if self.has(name, process):
                return
            if process.poll() is not None:
                raise AssertionError(
                    f"процесс вышел (код {process.returncode}), не дойдя до «{name}»; "
                    f"журнал:\n{self.journal()[-3000:]}"
                )
            time.sleep(0.05)
        raise AssertionError(f"процесс не дошёл до «{name}» за {timeout} с")

    def journal(self) -> str:
        path = self.data / "MDA" / "logs" / "mda.log"
        return path.read_text(encoding="utf-8", errors="replace") if path.exists() else ""

    def api_hello(self) -> dict:
        """Запрос плагина Decky к API службы; срок — предохранитель."""
        from mediadl.ui.bridge import API_VERSION, SOCKET_FILE

        request = {"version": API_VERSION, "id": 7, "method": "hello", "params": {}}
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
            client.settimeout(10)
            client.connect(str(self.runtime / "mda" / SOCKET_FILE))
            client.sendall(json.dumps(request).encode("utf-8") + b"\n")
            data = b""
            while not data.endswith(b"\n"):
                chunk = client.recv(65536)
                if not chunk:
                    break
                data += chunk
        return json.loads(data.decode("utf-8"))

    def cleanup(self) -> None:
        for process in self.processes:
            if process.poll() is None:
                process.send_signal(signal.SIGKILL)
            process.wait(timeout=10)


def _window_guard(desktop: _Desktop, monkeypatch):
    """Замок окна, нажатого ярлыком: тот же каталог данных, что у службы."""
    from mediadl.app.single_instance import SingleInstance
    from mediadl.utils import paths

    monkeypatch.setattr(paths, "app_data_dir", lambda: desktop.data / "MDA")
    return SingleInstance()


def _drop(guard) -> None:
    if guard is not None:
        guard.release()
        guard.deleteLater()


@linux_only
def test_service_answers_before_it_stops_and_the_window_takes_the_lock(
    tmp_path, monkeypatch, qapp
):
    """Ключевое требование: отклик службы приходит сразу, а замок — когда она ушла.

    Служба уходит 8 с. Окно ждёт отклика не дольше 5 с: исправная служба
    отвечает за один оборот цикла событий и только потом закрывается.
    Получив отклик, окно ждёт её замок, пока она жива, и занимает его,
    как только она вышла.
    """
    desktop = _Desktop(tmp_path, monkeypatch)
    monkeypatch.setenv("MDA_TEST_QUIT_DELAY", str(QUIT_DELAY))
    service = desktop.launch_service()
    guard = None
    try:
        desktop.wait_for("ready", service)
        guard = _window_guard(desktop, monkeypatch)
        assert not guard.acquire(), "служба не держит замок каталога данных"
        assert guard.owner_is_service(), "владелец замка не узнан как служба"

        verdict = guard.ask_owner(ANSWER_LIMIT)
        service_alive = service.poll() is None

        assert verdict == "shown", (
            f"служба уходит {QUIT_DELAY:.0f} с, а отклика за {ANSWER_LIMIT:.0f} с нет: "
            f"окно получило «{verdict}» — остановка прошла раньше ответа"
        )
        assert service_alive, "отклик пришёл уже после ухода службы"
        assert desktop.has("asked", service)

        assert guard.wait_for_release(RELEASE_LIMIT), (
            "служба ушла, а окно не заняло замок"
        )
        assert service.wait(timeout=10) == 0, f"служба вышла с кодом {service.returncode}"
        assert desktop.has("yielding", service), "служба вышла, не закрывшись штатно"
    finally:
        _drop(guard)
        desktop.cleanup()


@linux_only
def test_failed_handoff_preparation_is_refused_and_the_service_stays(
    tmp_path, monkeypatch, qapp
):
    """Ключевое требование: сбой подготовки — отказ BUSY, служба остаётся и отвечает.

    Подготовка передачи бросила исключение. Отклик ANSWER значил бы «ухожу»
    при остающейся службе — окно ждало бы её до предела. Окно получает
    отказ сразу, служба продолжает отвечать плагину Decky, а сбой виден в
    её журнале.
    """
    desktop = _Desktop(tmp_path, monkeypatch)
    monkeypatch.setenv("MDA_TEST_HANDOFF", "raise")
    service = desktop.launch_service()
    guard = None
    try:
        desktop.wait_for("ready", service)
        guard = _window_guard(desktop, monkeypatch)
        assert not guard.acquire(), "служба не держит замок каталога данных"

        verdict = guard.ask_owner(ANSWER_LIMIT)

        assert desktop.has("asked", service), "просьба до подготовки передачи не дошла"
        assert verdict == "refused", (
            f"подготовка передачи сорвалась, а окно получило «{verdict}» вместо отказа"
        )
        assert service.poll() is None, f"служба вышла (код {service.returncode})"
        assert not desktop.has("yielding", service), "служба начала уходить после сбоя"

        answer = desktop.api_hello()
        assert answer.get("id") == 7 and answer.get("ok") is True, (
            f"служба не отвечает плагину после сбоя: {answer}"
        )
        journal = desktop.journal()
        assert "сервер комнат оборвал подготовку передачи" in journal, (
            "сбой подготовки не записан в журнал службы"
        )
        assert any(
            "| ERROR" in line or "| CRITICAL" in line for line in journal.splitlines()
        ), "сбой подготовки записан не как ошибка"

        # Отказ не ломает канал: следующая просьба снова получает ответ.
        assert guard.ask_owner(ANSWER_LIMIT) == "refused"
        assert service.poll() is None
    finally:
        _drop(guard)
        desktop.cleanup()
