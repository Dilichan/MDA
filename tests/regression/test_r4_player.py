"""Финальный критик 4: проигрыватель после отказа от перезапусков.

Цепочка настоящая от строки плейлиста до процесса: `PlayerController`
(страница «Плеер») → `PlayerProcess`. Подменён только сам дочерний процесс:
`subprocess.Popen` отдаёт объект по договору `Popen` (`poll`, `terminate`,
`kill`, `wait`) — жив, пока файл его не уронит; падение замечает настоящий
сторож `PlayerProcess`, перезапускает настоящий таймер перезапуска. Время
не подделывается: таймеры срабатывают тем же сигналом, что и по сроку.
"""

from __future__ import annotations

from PySide6.QtCore import QCoreApplication

from mediadl.services.cookies import CookieService
from mediadl.ui.controllers import playback_controller as playback_module
from mediadl.ui.controllers.player_controller import PlayerController
from mediadl.watch import player_ipc as ipc
from mediadl.watch import player_proxy
from mediadl.watch.player_proxy import MAX_RESTARTS, PlayerProcess
from tests.unit.player_fakes import CapturedPlayerPipe, OwnedProcesses
from tests.unit.test_watch_controller_lifecycle import FakeCopy, InstantLooker


class Mpv(CapturedPlayerPipe):
    """Процесс-проигрыватель по договору `subprocess.Popen`."""

    def __init__(self, command) -> None:
        self.command = list(command)
        self.returncode: int | None = None

    def poll(self):
        return self.returncode

    def terminate(self) -> None:
        if self.returncode is None:
            self.returncode = -15

    def kill(self) -> None:
        if self.returncode is None:
            self.returncode = -9

    def wait(self, timeout=None) -> int:
        return self.returncode or 0


def _crash_once(player: PlayerProcess, child: Mpv, children: list, qtbot) -> None:
    """Жизнь процесса: пропуск, READY, падение на файле, сторож, перезапуск по таймеру."""
    player._handle({"t": ipc.HELLO, "token": player._token})
    player._handle({"t": ipc.READY, "window": 0})
    child.returncode = 139                       # файл уронил mpv
    player._watchdog.timeout.emit()              # сторож замечает
    if player._restart_timer.isActive():         # прошли 1,5 с — перезапуск
        player._restart_timer.stop()
        player._restart_timer.timeout.emit()
        # Новый процесс — только после подтверждения выхода прежнего дерева.
        qtbot.waitUntil(lambda: children[-1] is not child, timeout=5000)
    else:
        qtbot.waitUntil(lambda: player._retirement is None, timeout=5000)


def test_after_giving_up_on_one_file_another_file_still_plays(tmp_path, monkeypatch, settings, qtbot):
    """CF4-1. Ключевое требование: отказ от перезапусков на одном файле не хоронит проигрыватель.

    Что видит человек. В «Плеере» сезон. Серия 1 роняет mpv снова и снова;
    после `MAX_RESTARTS` перезапусков приложение честно говорит
    «Проигрыватель не смог восстановиться после нескольких попыток.
    Попробуйте снова или перезапустите приложение». Человек делает, как
    сказано, — «пробует снова»: включает в списке Серию 2 (исправный файл).
    Ничего не происходит: окна нет, звука нет, ошибки нет. То же в комнате
    со следующим роликом. Помогает только перезапуск всего приложения.

    Причина. `watch/player_proxy.py:789-799` (`_check_alive`): после
    последнего падения сторож останавливается, процесса нет (`_process =
    None`), а `PlayerProcess` остаётся. `load()` (`player_proxy.py:269-290`)
    обнуляет счёт падений для другого файла («новый счёт»), но процесс не
    поднимает: `_send` без сокета молча ничего не шлёт. Контроллер
    (`ui/controllers/playback_controller.py:980-983`, `_ensure_player`)
    видит живой объект и считает, что проигрыватель есть.
    """
    QCoreApplication.instance() or QCoreApplication([])
    children: list[Mpv] = []

    def popen(command, *_args, **_kwargs):
        children.append(Mpv(command))
        return children[-1]

    monkeypatch.setattr("mediadl.watch.player_proxy.subprocess.Popen", popen)
    owner = OwnedProcesses(popen).install(monkeypatch, player_proxy)
    library = tmp_path / "libmpv-2.dll"
    library.touch()
    monkeypatch.setattr(playback_module.components, "mpv_library_path", lambda: library)
    monkeypatch.setattr(playback_module, "LocalCopy", FakeCopy)
    FakeCopy.instances.clear()

    season = tmp_path / "Сезон"
    season.mkdir()
    for name in ("Серия 1.mkv", "Серия 2.mkv"):
        (season / name).write_bytes(b"video")

    controller = PlayerController(settings, CookieService(settings), object())
    controller._looker = InstantLooker()
    controller._looker.ready.connect(controller._on_clips_looked_at)
    monkeypatch.setattr(controller, "_install_hotkeys", lambda: None)
    said: list[tuple[str, str]] = []
    controller.notice.connect(lambda text, kind: said.append((text, kind)))
    try:
        controller.addFolder(season.as_uri())
        qtbot.waitUntil(lambda: controller._player is not None and bool(children), timeout=5000)
        player = controller._player
        assert isinstance(player, PlayerProcess) and len(children) == 1, "Серия 1 не открылась"

        for _ in range(MAX_RESTARTS + 1):
            _crash_once(player, children[-1], children, qtbot)
        assert any(kind == "error" and "не смог восстановиться" in text for text, kind in said), (
            f"проигрыватель не отказался от перезапусков на Серии 1: {said}"
        )
        spawned = len(children)

        controller.playItem(controller.playlist[1]["id"])
        qtbot.waitUntil(lambda: len(children) > spawned, timeout=5000)

        assert len(children) > spawned and children[-1].poll() is None, (
            "после отказа на Серии 1 человек включил исправную Серию 2 — и проигрыватель "
            f"не поднялся: процессов запущено {len(children)} (было {spawned}), живого нет, "
            f"источник у порта {player._url!r}. Окно пустое, ошибки нет — «попробуйте "
            "снова» не работает до перезапуска приложения"
        )
    finally:
        controller.shutdown()
        qtbot.waitUntil(lambda: controller.drained, timeout=5000)
        assert owner.qt_thread_calls() == []
