"""Общие фикстуры тестов сервера.

Сервер живёт отдельно от приложения и запускается на VPS как самостоятельный
пакет ``app``, поэтому корень сервера добавляется в путь импорта.
"""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path

import pytest

SERVER_ROOT = Path(__file__).resolve().parents[1]
if str(SERVER_ROOT) not in sys.path:
    sys.path.insert(0, str(SERVER_ROOT))

from app.rooms import Peer, RoomRegistry  # noqa: E402


def pytest_addoption(parser):
    parser.addoption(
        "--server-baseline-revision", default="",
        help="Read immutable server sources into runner temp for reverse regression tests",
    )


@pytest.fixture
def registry() -> RoomRegistry:
    return RoomRegistry()


@pytest.fixture
def make_peer():
    """Фабрика участников: ``make_peer("Аня")``."""
    counter = {"value": 0}

    def factory(name: str = "Гость") -> Peer:
        counter["value"] += 1
        peer = Peer(id=f"peer{counter['value']}", name=name)
        return peer

    return factory


class ServedConnections:
    """Сколько WebSocket-соединений сервер уже обработал до конца.

    Закрывая сокет, клиент получает ответный CLOSE раньше, чем сервер
    дойдёт до ``finally`` своего обработчика, а именно там обрыв становится
    удержанием места, паузой комнаты или уходом. Проверка «после обрыва
    ничего не случилось» без этой точки смотрела бы в момент, когда сервер
    ещё ничего не решил, и проходила бы на любом коде.
    """

    def __init__(self) -> None:
        self.finished = 0
        self.errors: list[str] = []
        self._changed: asyncio.Event | None = None

    def done(self) -> None:
        self.finished += 1
        if self._changed is not None:
            self._changed.set()

    async def until(self, count: int, *, timeout: float = 5.0) -> None:
        """Дождаться, пока сервер дообработает ``count`` соединений.

        Решает событие конца обработчика; срок только ограничивает ожидание.
        """

        async def wait() -> None:
            while self.finished < count:
                self._changed = asyncio.Event()
                await self._changed.wait()

        try:
            await asyncio.wait_for(wait(), timeout)
        except asyncio.TimeoutError:  # на 3.10 это не встроенный TimeoutError
            raise AssertionError(
                f"сервер дообработал {self.finished} соединений из {count}"
            ) from None


@pytest.fixture
def served(monkeypatch) -> ServedConnections:
    """Отметка конца каждого обработчика ``/ws``.

    Обёртка ставится до ``create_app``: маршрут запоминает функцию при
    создании приложения. Поэтому от неё зависит фикстура ``client``.
    """
    from app import main as server_main

    watch = ServedConnections()
    original = server_main.websocket_handler

    async def observed(request):
        try:
            return await original(request)
        except BaseException as exc:
            watch.errors.append(repr(exc))
            raise
        finally:
            watch.done()

    monkeypatch.setattr(server_main, "websocket_handler", observed)
    return watch


@pytest.fixture
def certificate(tmp_path):
    """Одноразовая пара «сертификат и ключ» на время теста.

    Готовую пару в репозитории не держим: закрытый ключ в git выглядит
    утечкой, даже когда он игрушечный, и первый же сканер секретов поднимет
    тревогу. Без openssl тест пропускается — проверять нечем.
    """
    import shutil
    import subprocess

    openssl = shutil.which("openssl")
    if openssl is None:
        pytest.skip("нужен openssl")

    cert, key = tmp_path / "cert.pem", tmp_path / "key.pem"
    subprocess.run(
        [openssl, "req", "-x509", "-newkey", "rsa:2048", "-sha256", "-days", "1",
         "-nodes", "-keyout", str(key), "-out", str(cert),
         "-subj", "/CN=127.0.0.1", "-addext", "subjectAltName=IP:127.0.0.1"],
        check=True, capture_output=True,
    )
    return cert, key
