"""Воспроизведение настоящим процессом плеера — стенд для зависаний.

Комната подделана, но её опорная точка идёт по настоящим часам, как у
сервера, а плеер настоящий: отдельный процесс, своё окно, Direct3D 11 и
аппаратное декодирование. Именно в этой связке возникают жалобы вида
«зависает и постоянно перематывается на одно место».

Стенд отвечает на один вопрос: доходит ли воспроизведение до нужной
секунды или упирается. Ключ ``--old`` возвращает прежнее поведение сверки
(не смотреть на буферизацию) — так проверяется, виновата ли она.

Запуск::

    .venv\\Scripts\\python.exe -m checks.playback https://хост/видео.mp4 --start 240 --seconds 150
"""

from __future__ import annotations

import argparse
import sys
import time

from checks.common import Loop, Report, require_components

from mediadl.watch import protocol  # isort: skip
from mediadl.watch.player_proxy import PlayerProcess  # isort: skip
from mediadl.watch.session import WatchSession  # isort: skip
from mediadl.watch.sync import ServerClock  # isort: skip

from PySide6.QtCore import QObject, Signal  # isort: skip

# Уровень для сборщика (см. checks/registry.py).
# Стенд для разбора зависаний: адрес задаёт человек.
BUILD_CHECK = "manual"



class FakeRoom(QObject):
    """Комната с настоящими часами, но без сети."""

    sourceReceived = Signal(dict)
    playbackReceived = Signal(dict)
    roomEntered = Signal(dict)

    def __init__(self) -> None:
        super().__init__()
        self.peer_id = "me"
        self.is_host = False
        self.clock = ServerClock()
        self.clock.observe(1000, 1000, 1000)
        self.clock.observe(2000, 2000, 2000)

    def server_now_ms(self) -> float:
        return time.time() * 1000

    def send_control(self, action: str, position: float) -> None:
        pass

    def set_source(self, url: str, title: str = "") -> None:
        pass

    def set_loaded_revision(self, revision: int) -> None:
        pass

    def update_local_state(self, position: float, paused: bool) -> None:
        pass


class Port:
    """Переходник до сеанса и заодно тумблер прежнего поведения."""

    def __init__(self, process: PlayerProcess, *, blind: bool) -> None:
        self._process = process
        self._blind = blind

    @property
    def position(self) -> float:
        return self._process.position

    @property
    def paused(self) -> bool:
        return self._process.paused

    @property
    def ready_to_play(self) -> bool:
        return self._process.ready_to_play

    @property
    def buffering(self) -> bool:
        return False if self._blind else self._process.buffering

    @property
    def seeking(self) -> bool:
        return False if self._blind else self._process.seeking

    @property
    def seekable(self) -> bool:
        return self._process.seekable

    def load(self, url: str) -> None:
        self._process.load(url, "")

    def unload(self) -> None:
        self._process.unload()

    def set_paused(self, paused: bool) -> None:
        self._process.set_paused(paused)

    def seek(self, position: float, *, exact: bool = False) -> bool:
        return self._process.seek(position, exact=exact)

    def set_speed(self, speed: float) -> None:
        self._process.set_speed(speed)


def parse_arguments() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("url", help="адрес видео: файл на сервере или прямая ссылка")
    parser.add_argument("--start", type=float, default=0.0, help="с какой секунды комната играет")
    parser.add_argument("--seconds", type=float, default=150.0, help="сколько наблюдать")
    parser.add_argument("--old", action="store_true", help="прежнее поведение: не видеть буфер")
    return parser.parse_args()


def main() -> int:
    arguments = parse_arguments()
    report = Report("Воспроизведение настоящим плеером")
    if not require_components(report):
        return report.finish()

    loop = Loop()
    process = PlayerProcess()
    if not report.check("процесс плеера запустился", process.start()):
        return report.finish()

    loop.pump(3)
    process.set_volume(0)
    process.set_click_through(True)
    process.set_geometry(40, 40, 480, 270)
    process.set_visible(True)

    room = FakeRoom()
    port = Port(process, blind=arguments.old)
    session = WatchSession(room, port)
    port.load(arguments.url)
    if not report.check("файл открылся", loop.wait_for(lambda: port.ready_to_play, 60)):
        process.stop()
        return report.finish()

    report.note(f"длительность {process.duration:.1f} с, "
                f"поведение сверки: {'прежнее' if arguments.old else 'текущее'}")

    room.playbackReceived.emit(protocol.message(
        protocol.PLAYBACK, action=protocol.PLAY,
        position=arguments.start, paused=False, at_ms=int(time.time() * 1000),
    ))

    report.section(f"Наблюдение {arguments.seconds:.0f} с со старта {arguments.start:.0f} с")
    deadline = time.monotonic() + arguments.seconds
    last_print = 0.0
    top = 0.0
    while time.monotonic() < deadline:
        loop.app.processEvents()
        session.tick()
        top = max(top, process.position)
        now = time.monotonic()
        if now - last_print >= 20.0:
            last_print = now
            report.note(
                f"позиция {process.position:7.1f} | буфер {process.cache_duration:5.1f} с"
                f" | пауза {process.paused} | буферизация {process.buffering}"
            )
        loop.pump(0.25)

    expected = arguments.start + arguments.seconds * 0.5
    report.check("воспроизведение движется, а не стоит", top >= expected,
                 f"дальше всего {top:.1f} с, ожидалось хотя бы {expected:.1f}")

    process.set_visible(False)
    process.stop()
    loop.pump(2)
    return report.finish()


if __name__ == "__main__":
    sys.exit(main())
