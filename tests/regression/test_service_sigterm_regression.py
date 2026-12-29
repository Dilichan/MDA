"""Служба MDA завершается по SIGTERM сразу, а не при следующем таймере Python.

Что видит человек на Steam Deck. Служба Gaming Mode простаивает: загрузок
нет, комнаты нет. Человек переключается в Desktop Mode, или systemd
останавливает службу (`systemctl --user stop mda.service`, ExecStop ждёт
выхода `$MAINPID`). Служба должна закрыться штатно сразу после SIGTERM.
Раньше она закрывалась через 1–53 с: в замере 14.10.2026 SIGTERM через 7 с
после открытия API давал строку «MDA завершил работу» через 53 с — и в
Docker, и на Steam Deck. Всё это время ждали `systemctl stop` и окно,
которому служба уступает замок.

Причина. `Application.run_service` ставит Python-обработчик SIGTERM, а
Python исполняет обработчик, только когда интерпретатор получает
управление. Цикл Qt спит в C++ до ближайшего события с Python-слотом:
ранние таймеры приложения отрабатывают за первые секунды после старта,
а следующий — пульс диагностики — через минуту.

Как проверяется. Настоящая служба `python -m mediadl.app.main --service`
в изолированных HOME и XDG_* на платформе offscreen. Готовность — строка
журнала «Служба MDA готова», которую служба пишет после установки
обработчиков, прямо перед входом в цикл. Затем ранние таймеры
отрабатывают (`DIAGNOSTIC_IDLE_DELAY_MS` с запасом) — так честно
воспроизведено условие «в цикле Qt нет ближайшего Python-таймера». Решают
факты: код возврата 0, строка «MDA завершил работу» и свободный замок
единственного экземпляра. Время — только предохранитель: служба, не
закрывшаяся за него, — явный отказ, после которого её снимает SIGKILL.

Только Linux: служба Gaming Mode выпускается для SteamOS. Запуск на машине
сборки — `scripts/test_linux.ps1 tests/regression/<этот файл>`.
"""

from __future__ import annotations

import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

pytestmark = pytest.mark.skipif(
    sys.platform == "win32", reason="служба Gaming Mode работает только на Linux"
)

ROOT = Path(__file__).resolve().parents[2]
READY = "Служба MDA готова"
FINISHED = "MDA завершил работу"
# Предохранители, а не решения. Холодный старт службы в Docker — секунды;
# после SIGTERM исправная служба закрывается за доли секунды, а старая ждала
# пульса диагностики (минута).
START_LIMIT = 90.0
STOP_LIMIT = 15.0


class _Service:
    """Настоящая служба в своём профиле: данные, сокет API, журнал, замок."""

    def __init__(self, root: Path) -> None:
        self.home = root / "home"
        self.runtime = root / "runtime"
        self.data = root / "data"
        for folder in (
            self.home, self.runtime, self.data,
            root / "config", root / "cache", root / "temp",
        ):
            folder.mkdir(mode=0o700, parents=True, exist_ok=True)
            folder.chmod(0o700)
        self.env = {
            **os.environ,
            "HOME": str(self.home),
            "XDG_RUNTIME_DIR": str(self.runtime),
            "XDG_DATA_HOME": str(self.data),
            "XDG_CONFIG_HOME": str(root / "config"),
            "XDG_CACHE_HOME": str(root / "cache"),
            "TMPDIR": str(root / "temp"),
            "QT_QPA_PLATFORM": "offscreen",
            "PYTHONPATH": str(ROOT / "src"),
            "PYTHONDONTWRITEBYTECODE": "1",
        }
        self.log = self.data / "MDA" / "logs" / "mda.log"
        self.lock = self.data / "MDA" / ".mda-single-instance.lock"
        self.process: subprocess.Popen | None = None

    def start(self) -> subprocess.Popen:
        self.process = subprocess.Popen(
            [sys.executable, "-m", "mediadl.app.main", "--service"],
            cwd=str(self.home), env=self.env,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        return self.process

    def journal(self) -> str:
        try:
            return self.log.read_text(encoding="utf-8", errors="replace")
        except OSError:
            return ""

    def lock_is_free(self) -> bool:
        """Замок единственного экземпляра свободен: flock берётся без ожидания."""
        import fcntl

        descriptor = os.open(self.lock, os.O_RDWR)
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return False
        finally:
            os.close(descriptor)
        return True

    def kill(self) -> None:
        if self.process is not None and self.process.poll() is None:
            self.process.kill()
            self.process.wait(timeout=10)


def _wait(predicate, seconds: float) -> bool:
    """Ждать факта; срок — только предохранитель."""
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.05)
    return predicate()


def test_idle_service_quits_right_after_sigterm(tmp_path):
    from mediadl.app.application import DIAGNOSTIC_IDLE_DELAY_MS

    service = _Service(tmp_path)
    process = service.start()
    try:
        started = time.monotonic()
        assert _wait(lambda: READY in service.journal() or process.poll() is not None,
                     START_LIMIT), "служба не дошла до цикла событий"
        assert process.poll() is None, (
            f"служба вышла при запуске с кодом {process.returncode}:\n{service.journal()}"
        )
        assert not service.lock_is_free(), "работающая служба не держит замок"
        ready = time.monotonic()
        socket = service.runtime / "mda" / "control.sock"
        assert socket.exists(), "API службы не открыт"

        # Ранние таймеры отрабатывают, дальше цикл Qt спит в C++ до пульса.
        time.sleep(DIAGNOSTIC_IDLE_DELAY_MS / 1000 + 2.0)
        assert process.poll() is None
        assert FINISHED not in service.journal()

        process.send_signal(signal.SIGTERM)
        sent = time.monotonic()
        exited = _wait(lambda: process.poll() is not None, STOP_LIMIT)
        stopped = time.monotonic()
        print(
            f"готова через {ready - started:.2f} с, SIGTERM через {sent - ready:.2f} с, "
            f"выход через {stopped - sent:.2f} с"
        )
        assert exited, (
            f"служба не закрылась за {STOP_LIMIT:.0f} с после SIGTERM: обработчик Python "
            "ждёт ближайшего таймера, а цикл Qt спит в C++"
        )
        assert process.returncode == 0, f"служба вышла с кодом {process.returncode}"
        assert FINISHED in service.journal(), "служба вышла, не закончив работу штатно"
        assert service.lock_is_free(), "замок службы не освобождён"
    finally:
        service.kill()
