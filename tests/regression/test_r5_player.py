"""Финальный критик 5: проигрыватель, не успевший представиться при первом запуске.

Цепочка настоящая от строки плейлиста до процесса: `PlayerController`
(страница «Плеер») → `PlayerProcess`. Подменён только сам дочерний процесс:
`subprocess.Popen` отдаёт объект по договору `Popen` (`poll`, `terminate`,
`kill`, `wait`), а провод — объект по договору `QLocalSocket`, через который
процесс получает команды строками и учитывает их, как `player_host._handle`:
`LOAD` открывает файл на паузе (`MpvPlayer.load` ставит `pause`), `PAUSE` и
`VISIBLE` меняют паузу и видимость окна. Время не подделывается: таймеры
срабатывают тем же сигналом, что и по сроку.
"""

from __future__ import annotations

from pathlib import Path

from PySide6.QtCore import QCoreApplication
from PySide6.QtNetwork import QLocalSocket

from mediadl.services.cookies import CookieService
from mediadl.ui.controllers import playback_controller as playback_module
from mediadl.ui.controllers.player_controller import PlayerController
from mediadl.watch import player_ipc as ipc
from mediadl.watch import player_proxy
from mediadl.watch.player_proxy import PlayerProcess
from tests.unit.player_fakes import CapturedPlayerPipe, OwnedProcesses, wait_for_media_load
from tests.unit.test_watch_controller_lifecycle import FakeCopy, InstantLooker


class Mpv(CapturedPlayerPipe):
    """Процесс-проигрыватель: договор `subprocess.Popen` и учёт команд `player_host`."""

    def __init__(self, command) -> None:
        self.command = list(command)
        self.returncode: int | None = None
        self.applied = 0
        self.visible = False          # окно создаётся спрятанным
        self.paused = True
        self.opened = ""

    # --- договор Popen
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

    # --- договор player_host: каждая дошедшая команда учтена по номеру
    def receive(self, data: bytes) -> None:
        if self.returncode is not None:
            return
        for line in bytes(data).splitlines():
            if not line.strip():
                continue
            message = ipc.decode_line(line)
            self.applied = max(self.applied, int(message.get(ipc.COMMAND_NUMBER, 0)))
            kind = message.get("t")
            if kind == ipc.LOAD:
                self.opened = str(message.get("url") or "")
                self.paused = True                 # MpvPlayer.load: pause = yes
            elif kind == ipc.PAUSE:
                self.paused = bool(message.get("paused", True))
            elif kind == ipc.VISIBLE:
                self.visible = bool(message.get("visible", True))


class Wire(QLocalSocket):
    """Соединение с процессом по договору `QLocalSocket`: пишет, пока процесс жив."""

    def __init__(self, mpv: Mpv) -> None:
        super().__init__()
        self._mpv = mpv

    def state(self):
        if self._mpv.returncode is None:
            return QLocalSocket.LocalSocketState.ConnectedState
        return QLocalSocket.LocalSocketState.UnconnectedState

    def write(self, data) -> int:
        self._mpv.receive(bytes(data))
        return len(data)

    def flush(self) -> bool:
        return True

    def waitForBytesWritten(self, _ms: int) -> bool:
        return True

    def abort(self) -> None:
        pass


def _report(player: PlayerProcess, mpv: Mpv, *, ready: bool) -> None:
    """Доклад процесса, как `player_host._send_state`: что открыто и стоит ли на паузе."""
    player._handle({
        "t": ipc.STATE, "position": 0.0, "duration": 1500.0 if ready else 0.0,
        "paused": mpv.paused, "ready": ready, "finished": False, "buffering": False,
        "seeking": False, "seekable": ready, "cache_duration": 0.0, "cache_speed": 0.0,
        ipc.APPLIED_NUMBER: mpv.applied,
    })


def test_player_restarted_after_slow_first_start_does_not_play_in_a_hidden_window(
    tmp_path, monkeypatch, settings, qtbot,
):
    """CF5-3. Ключевое требование: после перезапуска «не ответил вовремя» фильм не играет без окна.

    Что видит человек. Слабый ноутбук, первый за сеанс запуск
    проигрывателя: антивирус проверяет программу, и процесс не успевает
    представиться за `STARTUP_TIMEOUT_MS`. Человек открыл серию в «Плеере».
    Появляется «Проигрыватель не ответил вовремя», следом «Проигрыватель
    неожиданно закрылся — запускаю заново с того же места» — и серия
    начинает играть: звук есть, окна нет. Кнопка «Показать окно» на месте,
    но человек ищет само окно и не понимает, где оно.

    Причина. `watch/player_proxy.py:778-784` (`_on_startup_timeout`): отказ
    процесса сообщается сигналом `failed`, и `playback_controller.
    _on_player_failed` (`ui/controllers/playback_controller.py:1199-1203`)
    прячет окно — `PlayerProcess._visible = False`. Источник при этом не
    забывается (`_process_ready` ложно, `player_proxy.py:660-667`), процесс
    снимается и поднимается сторожем заново, `_restore`
    (`player_proxy.py:748-758`) отдаёт новому процессу `VISIBLE(false)`, файл
    и паузу, а «играть, как откроется» (`player_controller._start_when_open`)
    снимает паузу. Тот же исход у LOAD, не открывшегося за минуту, закрыт
    (95f53a3: источник забывается), у запуска процесса — нет.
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
    episode = season / "Серия 1.mkv"
    episode.write_bytes(b"video")

    controller = PlayerController(settings, CookieService(settings), object())
    controller._looker = InstantLooker()
    controller._looker.ready.connect(controller._on_clips_looked_at)
    monkeypatch.setattr(controller, "_install_hotkeys", lambda: None)
    said: list[tuple[str, str]] = []
    controller.notice.connect(lambda text, kind: said.append((text, kind)))
    try:
        controller.addFolder(season.as_uri())
        qtbot.waitUntil(lambda: controller._folder_jobs._active is None, timeout=5000)
        player = controller._player
        assert isinstance(player, PlayerProcess) and len(children) == 1, "серия не открылась"

        # Первый процесс не представился за отведённый срок.
        player._startup_timer.timeout.emit()
        assert children[0].returncode is not None, "не ответивший процесс не снят"
        # Сторож видит смерть процесса, через паузу — перезапуск.
        player._watchdog.timeout.emit()
        assert player._restart_timer.isActive(), (
            f"проигрыватель не стал подниматься заново: {said}"
        )
        player._restart_timer.stop()
        player._restart_timer.timeout.emit()
        # Второй процесс — только после подтверждения выхода первого дерева.
        qtbot.waitUntil(lambda: len(children) == 2, timeout=5000)
        assert len(children) == 2, "второй процесс не запущен"

        # Второй процесс поднялся вовремя: пропуск, окно, файл открывается и открылся.
        mpv = children[1]
        player._socket = Wire(mpv)
        player._handle({"t": ipc.HELLO, "token": player._token})
        player._handle({"t": ipc.READY, "window": 0})
        wait_for_media_load(player)
        _report(player, mpv, ready=False)
        _report(player, mpv, ready=True)
        _report(player, mpv, ready=True)

        assert mpv.opened, f"перезапущенный проигрыватель не открыл серию: {said}"
        assert mpv.paused or mpv.visible, (
            "первый процесс проигрывателя не успел представиться, приложение сказало "
            f"{[text for text, _kind in said]} и подняло его заново. Перезапущенный "
            f"проигрыватель играет «{Path(mpv.opened).name}» (пауза снята), а окно у него "
            f"спрятано (VISIBLE=false; окно на странице — {controller.overlayVisible}): "
            "звук есть, картинки нет"
        )
    finally:
        controller.shutdown()
        qtbot.waitUntil(lambda: controller.drained, timeout=5000)
        assert owner.qt_thread_calls() == []
