"""Финальный критик 3: Linux и SteamOS — передача ядра от службы окну.

Настоящие здесь `app/main.py` целиком (замок `SingleInstance` с номером
владельца, канал передачи окна, проводка `guard.activated`), локальный API
`LocalApiBridge`, процессы и Unix-сокеты. Подменены только AppImage
(скрипт, запускающий тот же `main()` с флагом `--service`) и тяжёлая
подготовка `bootstrap()` — её заменяет пауза той же длины, что холодный
запуск, стоящая там же: после замка и до открытия API (как в проверках
финального критика 2).

Требуют Linux (`fcntl`, Unix-сокеты): гоняются в контейнере
`mda-linux-test`.
"""

from __future__ import annotations

import contextlib
import json
import os
import signal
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

# Служба MDA: настоящий `mediadl.app.main.main([..., "--service"])`. Вместо
# `Application` — стенд, который делает то же, что `Application.run_service`:
# поднимает настоящий `LocalApiBridge`, закрывает его на выходе и крутит
# настоящий цикл событий Qt. `bootstrap()` — пауза холодного запуска.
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
    # комнаты, ни входа, ждущего ответа.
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
        # Без этого метода просьба окна роняла слот `hand_over_to_window`,
        # служба оставалась жить, и проверка проходила лишь по ветке
        # «служба жива», прождав предел ярлыка в 120 с.
        return True

    def run_service(self, _arguments):
        bridge = LocalApiBridge({"queue": _queue(), "watch": _watch()}, self.qt_app)
        if not bridge.start():
            raise RuntimeError("Не удалось открыть локальный API Decky")
        # Как `Application._on_quit`: API закрывается первым.
        self.qt_app.aboutToQuit.connect(bridge.close)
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


class _Deck:
    """Steam Deck одного пользователя: каталоги, AppImage, launcher.json."""

    def __init__(self, root: Path, monkeypatch) -> None:
        self.home = root / "home"
        self.data = self.home / ".local" / "share"
        self.runtime = root / "run-user"
        self.record = root / "record"
        for folder in (self.home, self.data, self.record):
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
        monkeypatch.setenv("PYTHONPATH", str(SRC))
        monkeypatch.setenv("MDA_TEST_RECORD", str(self.record))
        monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")

    def lock_owner(self) -> str:
        try:
            return (self.data / "MDA" / ".mda-single-instance.lock").read_text().strip()
        except OSError:
            return ""

    def start_service(self) -> subprocess.Popen:
        return subprocess.Popen(
            [str(self.appimage), "--service"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )


def _wait(predicate, seconds: float) -> bool:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.05)
    return predicate()


@linux_only
def test_shortcut_pressed_while_the_service_starts_leaves_a_window_or_the_service(
    tmp_path, monkeypatch, qapp
):
    """CF3-4. Ключевое требование: ярлык, нажатый пока служба запускается, не оставляет человека ни с чем.

    Что видит человек: на Steam Deck служба MDA только что поднята (Decky
    при входе в Gaming Mode или systemd после её падения) и ещё
    готовится — холодный запуск AppImage идёт секунды. В эти секунды он
    открывает MDA ярлыком. Окна нет, ни ошибки, ни объяснения; через
    мгновение пропадает и служба: в панели Decky «Служба MDA не
    запустилась», загрузки стоят.

    Причина: `src/mediadl/app/main.py:102-123` — «владелец — служба»
    решается по живому слушателю её API (`bridge.service_listening()`,
    после 182e054; до него — по файлу сокета). Но API служба открывает
    только в конце запуска (`Application.run_service` →
    `LocalApiBridge.start`) и закрывает первым делом при выходе
    (`_on_quit`). В окне между замком и API запуск считает владельца
    окном: будит его (`wake_running_instance` — подключение к каналу
    замка, он уже слушает) и уходит через `else: return 0` (`main.py:123`),
    не дожидаясь замка. Просьба лежит в очереди канала; служба, войдя в
    цикл событий, понимает её как «уступи окну» (`main.py:150`,
    `guard.activated → qt_app.quit`) и закрывается. API — признак
    готовности службы, а не того, что владелец замка — служба. Факт,
    который знает ответ точно, рядом: номер владельца в файле замка
    (`single_instance`) и его командная строка с `--service` — так же
    решает плагин (`linux/decky/main.py`, `service_owns_data`).
    """
    from mediadl.app import main as app_main
    from mediadl.services import linux_integration
    from mediadl.utils import paths

    deck = _Deck(tmp_path, monkeypatch)
    monkeypatch.setenv("MDA_TEST_START_DELAY", "5")
    monkeypatch.setattr(paths, "app_data_dir", lambda: deck.data / "MDA")
    service = deck.start_service()
    try:
        # Служба взяла замок и готовится: API ещё нет.
        assert _wait(lambda: deck.lock_owner() == str(service.pid), 30), (
            "служба не взяла замок"
        )
        assert not (deck.record / f"ready-{service.pid}").exists()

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

        # Служба доготовилась и вошла в цикл событий.
        _wait(lambda: service.poll() is not None, 15)
        service_alive = service.poll() is None
        assert opened or service_alive, (
            "ярлык нажат, пока служба запускалась (замок взят, API ещё нет): "
            f"main вернул {result} через {waited:.1f} с, окно не открылось; "
            f"служба после пробуждения закрылась (код {service.returncode}). "
            "Не осталось ни окна, ни службы: владельца приняли за окно, потому "
            "что его API ещё не слушает"
        )
    finally:
        if service.poll() is None:
            service.send_signal(signal.SIGKILL)
            service.wait(timeout=5)
        for path in deck.record.glob("started-*"):
            pid = int(path.name.split("-", 1)[1])
            with contextlib.suppress(ProcessLookupError):
                os.kill(pid, signal.SIGKILL)
