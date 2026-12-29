"""Исправления финального критика 2: передача владения между службой и окном.

Что видит человек на Linux/SteamOS. Служба MDA (`--service`, для Gaming
Mode) и обычное окно делят один замок каталога данных. Нажатый ярлык
просит работающую службу уступить: она закрывает API, останавливает
загрузки (до 8 с — `QueueManager.shutdown`) и выходит, а окно занимает
замок и открывается.

* Окно ждёт службу, пока она жива (`SingleInstance.wait_for_release`,
  коммит bc6c36f): раньше ждало ровно 4 с и уходило молча — ни службы, ни
  окна. Зависшая служба не держит человека вечно: через
  `HANDOVER_LIMIT_SECONDS` он видит «Приложение уже запущено, но не
  отвечает…» (`app/main.py`). По правилу CLAUDE.md «Решения — по флагам, а
  не по времени» истечение этого предохранителя — честный отказ: видимое
  человеку сообщение, строка в журнал, ненулевой код; а ждать «ухода»
  можно только владельца, который действительно служба.
* Вторая `--service`, не получив замка, выходит с 0 и владельца не будит
  (коммит 32945a9). Случай «владелец — служба» закрыт проверкой критика
  CF2-2; здесь — владелец-окно: его окно не должно всплывать от того, что
  Decky или systemd ещё раз запустили службу.

Настоящие здесь `app/main.py` целиком, `SingleInstance` (flock, номер
владельца в файле замка, канал Qt), `LocalApiBridge` и процессы. Вместо
`Application` — стенд, который делает то же, что настоящий там, где это
касается замка: служба открывает API и закрывает его первым на выходе,
потом «останавливает загрузки» заданное время; окно крутит цикл событий и
записывает каждую просьбу показаться. `bootstrap()` не нужен — он идёт
после замка.

Требуют Linux (`fcntl`, Unix-сокеты): гоняются в контейнере `mda-linux-test`.
"""

from __future__ import annotations

import os
import signal
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SRC = ROOT / "src"

linux_only = pytest.mark.skipif(
    not sys.platform.startswith("linux"), reason="замок flock и Unix-сокеты — Linux"
)

_STAND = r'''
import os
import sys
import time
import types
from pathlib import Path

from PySide6.QtCore import QCoreApplication, QTimer

from mediadl.app import main as app_main
from mediadl.ui.bridge import LocalApiBridge

record = Path(os.environ["MDA_TEST_RECORD"])
me = os.getpid()
role = "service" if "--service" in sys.argv else "window"
# Сколько служба закрывается после просьбы уступить: `Application._on_quit`
# ждёт остановки загрузок до 8 с.
quit_delay = float(os.environ.get("MDA_TEST_QUIT_DELAY", "0"))


def note(name, text=""):
    (record / f"{name}-{me}").write_text(text, encoding="utf-8")


note("started", role)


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


class StandApplication:
    qt_app = None

    def create(self, arguments):
        self.qt_app = QCoreApplication.instance() or QCoreApplication(list(arguments))
        return self.qt_app

    def attach(self, _boot):
        # Сюда доходит только владелец замка.
        note("owner", role)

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
        # Порядок `Application._on_quit`: сначала API, потом очередь загрузок.
        self.qt_app.aboutToQuit.connect(bridge.close)
        self.qt_app.aboutToQuit.connect(lambda: note("yielding", role))
        self.qt_app.aboutToQuit.connect(lambda: time.sleep(quit_delay))
        note("ready", role)
        return self.qt_app.exec()

    def show_window(self):
        with (record / f"shown-{me}").open("a", encoding="utf-8") as file:
            file.write("show\n")

    def run(self, _arguments):
        stop = record / "stop"
        turns = [0]

        def turn():
            # Счётчик оборотов цикла событий: проверка узнаёт по нему, что
            # всё, что пришло в канал раньше, окно уже обработало.
            turns[0] += 1
            (record / f"turns-{me}").write_text(str(turns[0]), encoding="utf-8")
            if stop.exists():
                self.qt_app.quit()

        timer = QTimer(self.qt_app)
        timer.timeout.connect(turn)
        timer.start(100)
        note("ready", role)
        return self.qt_app.exec()


app_main.Application = StandApplication
app_main.bootstrap = lambda: object()
if "MDA_TEST_HANDOVER_LIMIT" in os.environ:
    # Предохранитель ожидания владельца у окна и у службы — разные числа
    # (`SERVICE_HANDOVER_LIMIT_SECONDS` не короче худшего холодного старта
    # службы), и какое из них ждёт ярлык, решает владелец. Подменяем оба:
    # иначе при владельце-службе стенд ждал бы настоящие 120 с.
    limit = float(os.environ["MDA_TEST_HANDOVER_LIMIT"])
    app_main.HANDOVER_LIMIT_SECONDS = limit
    app_main.SERVICE_HANDOVER_LIMIT_SECONDS = limit
if os.environ.get("MDA_TEST_RECORD_DIALOGS"):
    # Решение «сказать человеку, что приложение зависло» — записать, а не показывать.
    app_main._show_fatal_dialog = lambda message: note("dialog", message)
code = app_main.main([sys.argv[0], *sys.argv[1:]])
note("exited", str(code))
sys.exit(code)
'''


class _Desktop:
    """Сеанс одного пользователя: каталог данных, каталог сессии, стенд MDA."""

    def __init__(self, root: Path, monkeypatch) -> None:
        self.data = root / "home" / ".local" / "share"
        runtime = root / "run-user"
        self.record = root / "record"
        for folder in (self.data, self.record):
            folder.mkdir(parents=True)
        runtime.mkdir(mode=0o700)
        self.stand = root / "stand.py"
        self.stand.write_text(_STAND, encoding="utf-8")
        self.processes: list[subprocess.Popen] = []

        monkeypatch.setenv("HOME", str(root / "home"))
        monkeypatch.setenv("XDG_DATA_HOME", str(self.data))
        monkeypatch.setenv("XDG_RUNTIME_DIR", str(runtime))
        monkeypatch.delenv("APPIMAGE", raising=False)
        monkeypatch.setenv("PYTHONPATH", str(SRC))
        monkeypatch.setenv("MDA_TEST_RECORD", str(self.record))
        monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")

    def launch(self, *arguments: str) -> subprocess.Popen:
        process = subprocess.Popen(
            [sys.executable, str(self.stand), *arguments],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        self.processes.append(process)
        return process

    def has(self, name: str, process: subprocess.Popen) -> bool:
        return (self.record / f"{name}-{process.pid}").exists()

    def shown(self, process: subprocess.Popen) -> int:
        path = self.record / f"shown-{process.pid}"
        return len(path.read_text(encoding="utf-8").splitlines()) if path.exists() else 0

    def wait_for(self, name: str, process: subprocess.Popen, timeout: float = 30.0) -> None:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if self.has(name, process):
                return
            if process.poll() is not None:
                raise AssertionError(f"процесс вышел (код {process.returncode}), не дойдя до «{name}»")
            time.sleep(0.05)
        raise AssertionError(f"процесс не дошёл до «{name}» за {timeout} с")

    def turns(self, process: subprocess.Popen) -> int:
        path = self.record / f"turns-{process.pid}"
        text = path.read_text(encoding="utf-8").strip() if path.exists() else ""
        return int(text) if text.isdigit() else 0

    def wait_turns(self, process: subprocess.Popen, count: int, timeout: float = 30.0) -> None:
        """Дождаться, пока цикл событий окна сделает ещё `count` оборотов."""
        target = self.turns(process) + count
        deadline = time.monotonic() + timeout
        while self.turns(process) < target:
            if process.poll() is not None or time.monotonic() > deadline:
                raise AssertionError("цикл событий окна встал")
            time.sleep(0.05)

    def cleanup(self) -> None:
        (self.record / "stop").write_bytes(b"")
        for process in self.processes:
            if process.poll() is None:
                process.send_signal(signal.SIGKILL)
            process.wait(timeout=10)


def _open_window_in_process(
    desktop: _Desktop, monkeypatch, qapp, *, record_dialogs: bool = True
) -> dict[str, object]:
    """Нажать ярлык: настоящий `main(["MDA"])` в этом процессе.

    Возвращает, что увидел человек: открылось ли окно и когда, какие
    системные окна об ошибке показаны и что вернул запуск. Без
    ``record_dialogs`` окно об ошибке остаётся настоящим `_show_fatal_dialog`.
    """
    from mediadl.app import main as app_main
    from mediadl.app.single_instance import SingleInstance
    from mediadl.services import linux_integration
    from mediadl.utils import paths

    seen: dict[str, object] = {"opened_at": None, "dialogs": []}

    class WindowApplication:
        """Оконная часть приложения: всё, что идёт после замка."""

        qt_app = qapp

        def create(self, _arguments):
            return qapp

        def attach(self, _boot):
            return None

        def show_window(self):
            return None

        def run(self, _arguments):
            seen["opened_at"] = time.monotonic()
            return 0

    # Тот же каталог данных, что у службы: делят каталог — делят и замок.
    monkeypatch.setattr(paths, "app_data_dir", lambda: desktop.data / "MDA")
    monkeypatch.setattr(sys, "excepthook", sys.excepthook)
    # main() дописывает SSL_CERT_FILE через setdefault: вернуть как было.
    monkeypatch.setenv("SSL_CERT_FILE", "")
    monkeypatch.delenv("SSL_CERT_FILE")
    monkeypatch.setattr(app_main, "Application", WindowApplication)
    monkeypatch.setattr(app_main, "bootstrap", lambda: object())
    monkeypatch.setattr(app_main, "block_foreign_injections", lambda: False)
    monkeypatch.setattr(app_main.crash_reports, "start_fault_log", lambda: False)
    monkeypatch.setattr(linux_integration, "remember_launcher", lambda: None)
    if record_dialogs:
        monkeypatch.setattr(
            app_main, "_show_fatal_dialog", lambda message: seen["dialogs"].append(message)  # type: ignore[union-attr]
        )
    try:
        seen["clicked_at"] = time.monotonic()
        seen["result"] = app_main.main(["MDA"])
        seen["returned_at"] = time.monotonic()
    finally:
        # Замок этого запуска живёт в объекте, привязанном к общему qapp:
        # отпустить, чтобы он не пережил проверку.
        for guard in qapp.findChildren(SingleInstance):
            guard.release()
            guard.setParent(None)
            guard.deleteLater()
    return seen


@linux_only
def test_window_waits_for_a_service_stopping_downloads_for_eight_seconds(tmp_path, monkeypatch, qapp):
    """Ключевое требование: ярлык открывает окно после службы, которая закрывается 8 с, — и сразу.

    Служба работает в Desktop Mode, у неё идут загрузки. Человек жмёт
    ярлык MDA: служба уступает и 8 с останавливает загрузки — столько ей
    разрешает `QueueManager.shutdown`. Окно обязано дождаться её, а не уйти
    через угаданные 4 с, и открыться, как только она ушла, — не досиживая
    предел для зависших.
    """
    desktop = _Desktop(tmp_path, monkeypatch)
    monkeypatch.setenv("MDA_TEST_QUIT_DELAY", "8")
    service = desktop.launch("--service")
    try:
        desktop.wait_for("ready", service)
        gone: dict[str, float] = {}

        def watch_service() -> None:
            service.wait(timeout=60)
            gone["at"] = time.monotonic()

        watcher = threading.Thread(target=watch_service, daemon=True)
        watcher.start()

        seen = _open_window_in_process(desktop, monkeypatch, qapp)
        watcher.join(timeout=60)

        assert desktop.has("yielding", service) and service.returncode == 0, (
            f"служба не уступила по просьбе окна (код {service.returncode})"
        )
        opened_at = seen["opened_at"]
        waited = float(seen["returned_at"]) - float(seen["clicked_at"])  # type: ignore[arg-type]
        assert opened_at is not None, (
            f"служба закрывалась 8 с и ушла, а окно не открылось: main вернул "
            f"{seen['result']} через {waited:.1f} с, системные окна: {seen['dialogs']}"
        )
        late = float(opened_at) - gone["at"]  # type: ignore[arg-type]
        assert late < 1.5, (
            f"служба ушла, а окно открылось только через {late:.1f} с после этого — "
            "ждало предела, а не ухода владельца"
        )
        assert seen["dialogs"] == [], f"человеку показано окно об ошибке: {seen['dialogs']}"
    finally:
        desktop.cleanup()


@linux_only
def test_window_tells_about_a_service_that_never_lets_go(tmp_path, monkeypatch, qapp):
    """Ключевое требование: служба жива, но замок не отпускает — человек видит объяснение, а не тишину.

    Служба получила просьбу уступить и повисла на остановке загрузок
    (сетевой диск, зависший FFmpeg). Окно ждёт её до предела
    `HANDOVER_LIMIT_SECONDS` и показывает «Приложение уже запущено, но не
    отвечает…». Раньше запуск через 4 с уходил с кодом 0 молча: человек
    щёлкал ярлык и не получал ни окна, ни слова. Предел здесь уменьшен до
    3 с, чтобы проверка не ждала 30.
    """
    from mediadl.app import main as app_main

    desktop = _Desktop(tmp_path, monkeypatch)
    monkeypatch.setenv("MDA_TEST_QUIT_DELAY", "300")
    monkeypatch.setattr(app_main, "HANDOVER_LIMIT_SECONDS", 3.0, raising=False)
    # Владелец — служба: ярлык ждёт её по её собственному пределу.
    monkeypatch.setattr(app_main, "SERVICE_HANDOVER_LIMIT_SECONDS", 3.0, raising=False)
    service = desktop.launch("--service")
    try:
        desktop.wait_for("ready", service)

        seen = _open_window_in_process(desktop, monkeypatch, qapp)

        assert desktop.has("yielding", service) and service.poll() is None, (
            "проверка не про то: служба должна была получить просьбу и повиснуть живой"
        )
        assert seen["opened_at"] is None, "окно открылось при живом владельце замка"
        dialogs = [str(text) for text in seen["dialogs"]]  # type: ignore[union-attr]
        assert any("уже запущено, но не отвечает" in text for text in dialogs), (
            f"служба жива и держит замок, а запуск ушёл молча: main вернул {seen['result']}, "
            f"системных окон {dialogs}"
        )
    finally:
        desktop.cleanup()


class _FakeProgram:
    """Запущенная программа сообщений: договор `subprocess.Popen` в объёме `run`/`call`."""

    def __init__(self, args, *_rest, **_options) -> None:
        self.args = args
        self.pid = 0
        self.returncode = 0
        self.stdin = self.stdout = self.stderr = None

    def communicate(self, *_args, **_kwargs):
        return (b"", b"")

    def wait(self, *_args, **_kwargs) -> int:
        return 0

    def poll(self) -> int:
        return 0

    def kill(self) -> None:
        return None

    def terminate(self) -> None:
        return None

    def __enter__(self):
        return self

    def __exit__(self, *_exc) -> bool:
        return False


@linux_only
def test_hung_service_message_reaches_a_person_without_a_terminal(
    tmp_path, monkeypatch, qapp, capsys
):
    """Ключевое требование: про зависшую службу человек узнаёт, даже запустив MDA ярлыком.

    На Linux ярлык рабочего стола запускает MDA без терминала: всё, что
    напечатано в stderr, уходит в журнал сеанса, и человек его не видит.
    Служба есть только на Linux, и сообщение «Приложение уже запущено, но
    не отвечает…» должно дойти до человека видимым путём — окном на экране
    или программой сообщений рабочего стола, — а не строкой в stderr, иначе
    запуск для него так же молчит, как раньше. Предел ожидания здесь
    уменьшен до 3 с. Окна на настоящий экран не выходят: платформа Qt —
    offscreen, а программы сообщений только записываются, не запускаются.
    """
    from PySide6.QtCore import QTimer
    from PySide6.QtGui import QGuiApplication

    from mediadl.app import main as app_main

    desktop = _Desktop(tmp_path, monkeypatch)
    monkeypatch.setenv("MDA_TEST_QUIT_DELAY", "300")
    monkeypatch.setattr(app_main, "HANDOVER_LIMIT_SECONDS", 3.0, raising=False)
    # Владелец — служба: ярлык ждёт её по её собственному пределу.
    monkeypatch.setattr(app_main, "SERVICE_HANDOVER_LIMIT_SECONDS", 3.0, raising=False)
    service = desktop.launch("--service")
    try:
        desktop.wait_for("ready", service)

        before = set(QGuiApplication.topLevelWindows())
        windows: list[str] = []
        programs: list[list[str]] = []

        def recording_program(args, *rest, **options):
            programs.append([str(part) for part in (args if isinstance(args, (list, tuple)) else [args])])
            return _FakeProgram(args, *rest, **options)

        def look_at_the_screen() -> None:
            for window in QGuiApplication.topLevelWindows():
                if window not in before and window.isVisible():
                    windows.append(window.title() or type(window).__name__)
                    window.close()

        monkeypatch.setattr(subprocess, "Popen", recording_program)
        # Ярлык нажат в сеансе рабочего стола: на Steam Deck это Plasma
        # Wayland. Признак сеанса задаём сами, а не берём у окружения
        # прогона: Xvfb контейнера давал `DISPLAY`, а прогон на Deck идёт без
        # него. Имя — несуществующего композитора: программы сообщений только
        # записываются, а Qt проверки уже работает на offscreen.
        monkeypatch.delenv("DISPLAY", raising=False)
        monkeypatch.setenv("WAYLAND_DISPLAY", str(tmp_path / "нет-композитора"))
        # Ярлык — не служба Gaming Mode: её признак молчит окнами по договору.
        monkeypatch.delenv("MDA_BROWSER_PLAYER", raising=False)
        screen = QTimer()
        screen.timeout.connect(look_at_the_screen)
        screen.start(50)
        try:
            seen = _open_window_in_process(desktop, monkeypatch, qapp, record_dialogs=False)
            look_at_the_screen()
        finally:
            screen.stop()

        assert service.poll() is None and seen["opened_at"] is None, (
            "проверка не про то: служба должна была повиснуть живой, а окно — не открыться"
        )
        told = [argv for argv in programs if any("не отвечает" in part for part in argv)]
        printed = capsys.readouterr().err.strip()
        assert windows or told, (
            "служба жива и держит замок, а человеку без терминала не показано ничего: "
            f"окон на экране нет, программ сообщений не запущено ({programs}); "
            f"сообщение ушло только в stderr: «{printed}»"
        )
    finally:
        desktop.cleanup()


@linux_only
def test_handover_safeguard_expiry_is_an_honest_refusal(tmp_path, monkeypatch):
    """Ключевое требование: истёк предохранитель ожидания службы — честный отказ, а не выход «всё хорошо».

    CLAUDE.md, «Решения — по флагам, а не по времени», условие 2: истечение
    срока — понятное сообщение, строка в журнал и ненулевой код. Служба
    повисла, ярлык ждал её до предела (здесь 3 с) и сдался. Владелец здесь
    служба, а её ярлык ждёт по своему пределу — `SERVICE_HANDOVER_LIMIT_SECONDS`
    (120 с, не короче холодного старта службы, который терпит Decky), а не по
    `HANDOVER_LIMIT_SECONDS` окна. Поэтому стенд подменяет оба: подмена одного
    оконного предела оставляла ярлыку настоящие 120 с, и проверка падала по
    своему сроку, не дойдя до требования.
    Поддержка ищет причину в `mda.log` («Где что искать при поломке:
    приложение не запускается»), а ярлык рабочего стола и systemd отличают
    неудачный запуск по коду выхода. Запуск — отдельный процесс, как с
    ярлыка: настоящий `main()` и настоящий журнал в каталоге данных.
    """
    desktop = _Desktop(tmp_path, monkeypatch)
    monkeypatch.setenv("MDA_TEST_QUIT_DELAY", "300")
    service = desktop.launch("--service")
    try:
        desktop.wait_for("ready", service)
        monkeypatch.setenv("MDA_TEST_HANDOVER_LIMIT", "3")
        shortcut = desktop.launch()
        shortcut.wait(timeout=60)

        assert desktop.has("yielding", service) and service.poll() is None, (
            "проверка не про то: служба должна была получить просьбу и повиснуть живой"
        )
        assert not desktop.has("owner", shortcut), "окно прошло замок при живом владельце"
        journal = desktop.data / "MDA" / "logs" / "mda.log"
        text = journal.read_text(encoding="utf-8", errors="replace") if journal.exists() else ""
        complaints = [
            line for line in text.splitlines()
            if any(f"| {level}" in line for level in ("WARNING", "ERROR", "CRITICAL"))
        ]
        assert shortcut.returncode != 0 and complaints, (
            f"служба не уступила за предел, а запуск вышел с кодом {shortcut.returncode} "
            f"и {'оставил в журнале: ' + '; '.join(complaints) if complaints else 'ничего не записал в mda.log'}"
        )
    finally:
        desktop.cleanup()


@linux_only
def test_second_service_leaves_the_running_window_alone(tmp_path, monkeypatch):
    """Ключевое требование: вторая `--service` при работающем окне выходит с 0 и окно не трогает.

    MDA открыта и свёрнута в трей. Decky или systemd запускают службу ещё
    раз. Она обязана понять, что каталог занят, и уйти, не дёргая
    владельца: просьба показаться развернула бы окно поверх того, чем
    человек занят, — без всякой его команды. Раньше вторая служба будила
    владельца так же, как ярлык.
    """
    desktop = _Desktop(tmp_path, monkeypatch)
    window = desktop.launch()
    try:
        desktop.wait_for("ready", window)

        second = desktop.launch("--service")
        second.wait(timeout=30)
        # Просьба показаться, если её прислали, уже лежит в канале: вторая
        # служба вышла. Три оборота цикла событий окна — и она обработана.
        desktop.wait_turns(window, 3)

        assert second.returncode == 0 and not desktop.has("owner", second), (
            f"вторая служба при занятом каталоге: код {second.returncode}, "
            f"{'прошла замок' if desktop.has('owner', second) else 'замок не прошла'}"
        )
        assert window.poll() is None, f"работающее окно закрылось (код {window.returncode})"
        assert desktop.shown(window) == 0, (
            f"вторая служба разбудила работающее приложение: окно показано {desktop.shown(window)} раз"
        )

        # Обратная сторона: обычный ярлык окно будит. Иначе тишина выше
        # могла бы значить, что канал просто не работает.
        shortcut = desktop.launch()
        shortcut.wait(timeout=30)
        desktop.wait_turns(window, 3)
        assert desktop.shown(window) == 1, "ярлык не разбудил работающее окно — канал не работает"
    finally:
        desktop.cleanup()


@linux_only
def test_shortcut_with_a_stale_service_socket_wakes_the_running_window(tmp_path, monkeypatch):
    """Ключевое требование: «владелец — служба» узнаётся по факту, а не по файлу, оставшемуся от упавшей службы.

    Служба MDA упала (её убил systemd-oomd или аварийное завершение) и
    оставила в каталоге сессии файл сокета API: Qt убирает его только при
    штатном закрытии. Потом человек открыл MDA ярлыком — работает окно,
    свёрнутое в трей. Он жмёт ярлык ещё раз: окно должно развернуться, а
    второй запуск — уйти сразу, без «Приложение уже запущено, но не
    отвечает…». Владелец — окно, уступать место оно не будет, и ждать его
    «ухода» нечего. Предел ожидания здесь 3 с.
    """
    desktop = _Desktop(tmp_path, monkeypatch)
    window = desktop.launch()
    try:
        desktop.wait_for("ready", window)
        # Ровно то, что оставляет упавшая служба: файл сокета без слушателя.
        stale = Path(os.environ["XDG_RUNTIME_DIR"]) / "mda" / "control.sock"
        leftover = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        leftover.bind(str(stale))
        leftover.close()

        monkeypatch.setenv("MDA_TEST_HANDOVER_LIMIT", "3")
        monkeypatch.setenv("MDA_TEST_RECORD_DIALOGS", "1")
        shortcut = desktop.launch()
        shortcut.wait(timeout=60)
        desktop.wait_turns(window, 3)

        dialog = desktop.record / f"dialog-{shortcut.pid}"
        told = dialog.read_text(encoding="utf-8") if dialog.exists() else ""
        assert not told, (
            "работающее окно объявлено зависшим только потому, что от упавшей службы "
            f"остался файл сокета: «{told.splitlines()[0] if told else ''}»"
        )
        assert desktop.shown(window) == 1 and shortcut.returncode == 0, (
            f"окно показано {desktop.shown(window)} раз, второй запуск вышел с кодом {shortcut.returncode}"
        )
    finally:
        desktop.cleanup()
