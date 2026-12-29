"""Второй запуск верит отклику владельца: занятый, умерший и пропавший сразу после ответа владелец.

Требования (исправление финального критика 4, `app/single_instance.py`,
`app/main.py`):

* владелец, чей цикл событий занят несколько секунд, но ответил до предела,
  — это «окно показано», а не отказ «не отвечает»;
* владелец умер, не ответив, — этот запуск открывает окно сам и сразу, не
  дожидаясь предела;
* отклик, записанный владельцем, за которым сразу оборвалось соединение,
  не теряется — ни на Linux, ни на Windows;
* прежний простой стук (`wake_running_instance`) по-прежнему будит окно.

Зависшего владельца с каналом и выходящего владельца (окно открывается
вообще) уже держит `tests/regression/test_r4_single_start.py`;
здесь их не повторяем.

Настоящие здесь оба процесса и вся связь между ними: владелец — отдельный
процесс с настоящим `SingleInstance.acquire()` (flock и номер в файле на
Linux, именованный мьютекс на Windows) и настоящим каналом передачи окна;
второй запуск — отдельный процесс с настоящим `main()` либо настоящим
`SingleInstance`. Решения проверки принимаются по фактам: файл-маркер,
код выхода процесса. Сроки в ожиданиях — только предохранители от
зависшего соседа.
"""

from __future__ import annotations

import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SRC = ROOT / "src"

PLATFORMS = pytest.mark.skipif(
    not (sys.platform == "win32" or sys.platform.startswith("linux")),
    reason="замок и канал передачи окна — Windows и Linux",
)

# Предохранитель ожиданий маркеров: холодный запуск Python с импортом PySide
# на медленной машине занимает секунды; минута — с запасом к худшему
# честному случаю. Истечение — честный отказ проверки с объяснением.
FUSE_SECONDS = 60

# Владелец замка. Режимы — как он поведёт себя, когда второй запуск постучится:
#   busy     — цикл событий занят (до стука и ещё BUSY секунд после), потом
#              обрабатывает просьбу как обычно;
#   dies     — просьбу не обрабатывает: как только постучались, процесс умирает;
#   exits    — настоящий обработчик показывает окно и пишет отклик, и процесс
#              сразу умирает;
#   quits    — как служба Gaming Mode: показ означает «уступи», цикл событий
#              кончается, объекты Qt сносятся, процесс выходит;
#   serves   — обычная работающая MDA.
_OWNER = r'''
import os
import sys
import time

from PySide6.QtCore import QCoreApplication, QTimer

from mediadl.app.single_instance import SingleInstance

mode, ready, shown, stop = sys.argv[1:5]
knocked = sys.argv[5] if len(sys.argv) > 5 else ""
busy = float(sys.argv[6]) if len(sys.argv) > 6 else 0.0

application = QCoreApplication([sys.argv[0]])
guard = SingleInstance()
if not guard.acquire() or guard._server is None:
    sys.exit(3)
server = guard._server
times_shown = []


def show():
    times_shown.append(1)
    with open(shown, "a", encoding="utf-8") as record:
        record.write("показано\n")


guard.activated.connect(show)


def run_until_stop():
    timer = QTimer()
    timer.timeout.connect(lambda: os.path.exists(stop) and application.quit())
    timer.start(50)
    return application.exec()


if mode == "dies":
    # Просьбу показаться обработать некому: процесс умрёт раньше.
    server.newConnection.disconnect()
open(ready, "w").close()

if mode == "busy":
    # Поток интерфейса занят (отрисовка, разбор большой истории): цикл
    # событий не крутится, просьба лежит в канале.
    while not os.path.exists(knocked) and not os.path.exists(stop):
        time.sleep(0.05)
    time.sleep(busy)
    sys.exit(run_until_stop())

if mode == "serves":
    sys.exit(run_until_stop())

if mode == "quits":
    guard.activated.connect(application.quit)
    application.exec()
    import shiboken6

    # Вместе с приложением уходят сервер канала и принятое соединение.
    shiboken6.delete(guard)
    sys.exit(0)

# dies и exits: ждём стука, не крутя цикл событий; обработчик канала
# (если подключён) зовётся изнутри ожидания.
while not os.path.exists(stop):
    arrived, _timed_out = server.waitForNewConnection(100)
    if (mode == "dies" and arrived) or (mode == "exits" and times_shown):
        os._exit(0)
'''

# Второй запуск с ярлыка: настоящий `main()`. Вместо `Application` — стенд,
# до которого второй запуск доходит только в части `create()`; подготовка
# (`bootstrap`) — маркер «окно открывает этот запуск». Окно отказа не
# показываем, а записываем. Стук в канал (`_knock`) — настоящий, после него
# маркер для владельца, который ждёт стука.
_SHORTCUT = r'''
import sys
from pathlib import Path

from PySide6.QtCore import QCoreApplication

from mediadl.app import main as app_main
from mediadl.app import single_instance


class StandApplication:
    qt_app = None

    def create(self, arguments):
        self.qt_app = QCoreApplication.instance() or QCoreApplication(list(arguments))
        return self.qt_app

    def attach(self, _boot):
        raise AssertionError("стенд не должен доходить до attach")


dialog, reached, knocked, limit = sys.argv[1:5]

# До исправления стука отдельной функцией не было — тогда без маркера.
original_knock = getattr(single_instance.SingleInstance, "_knock", None)


def knock(self):
    socket = original_knock(self)
    Path(knocked).write_text("постучался", encoding="utf-8")
    return socket


def no_bootstrap():
    Path(reached).write_text("подготовка", encoding="utf-8")
    raise SystemExit(7)


def record_dialog(message):
    Path(dialog).write_text(message, encoding="utf-8")


if original_knock is not None:
    single_instance.SingleInstance._knock = knock
app_main.Application = StandApplication
app_main.bootstrap = no_bootstrap
app_main._show_fatal_dialog = record_dialog
if limit:
    app_main.HANDOVER_LIMIT_SECONDS = float(limit)
sys.exit(app_main.main([sys.argv[0]]))
'''

# Второй экземпляр на уровне `SingleInstance`:
#   wake       — прежний простой стук; ответ `wake_running_instance()` в файл;
#   after-drop — `ask_owner`, но заглянуть в ответ он успевает только после
#                того, как владелец ответил и пропал, а Qt заметил разрыв
#                (так бывает, когда ответ и разрыв приходят, пока второй
#                запуск ещё дописывает просьбу).
_ASKER = r'''
import os
import sys
import time
from pathlib import Path

from PySide6.QtCore import QCoreApplication
from PySide6.QtNetwork import QLocalSocket

from mediadl.app.single_instance import SingleInstance

mode, out = sys.argv[1:3]
go = sys.argv[3] if len(sys.argv) > 3 else ""
application = QCoreApplication([sys.argv[0]])
guard = SingleInstance()
if guard.acquire():
    Path(out).write_text("замок свободен\n-", encoding="utf-8")
    sys.exit(3)

if mode == "wake":
    Path(out).write_text(str(guard.wake_running_instance()), encoding="utf-8")
    sys.exit(0)

seen = []
original_knock = SingleInstance._knock


def knock(self):
    socket = original_knock(self)
    while not os.path.exists(go):
        time.sleep(0.05)
    if socket is None:
        seen.append("не подключился")
        return socket
    if socket.state() != QLocalSocket.LocalSocketState.UnconnectedState:
        socket.waitForDisconnected(30000)
    unconnected = socket.state() == QLocalSocket.LocalSocketState.UnconnectedState
    seen.append("разрыв замечен" if unconnected else "разрыв не замечен")
    return socket


SingleInstance._knock = knock
verdict = guard.ask_owner(60.0)
Path(out).write_text(f"{verdict}\n{seen[0] if seen else '-'}", encoding="utf-8")
'''


def _environment(tmp_path: Path) -> dict[str, str]:
    environment = {
        "PYTHONPATH": str(SRC),
        "QT_QPA_PLATFORM": "offscreen",
        "LANG": "C.UTF-8",
        "PYTHONIOENCODING": "utf-8",
    }
    if sys.platform == "win32":
        for name in ("SYSTEMROOT", "WINDIR", "PATH", "TEMP", "TMP", "USERPROFILE"):
            if name in os.environ:
                environment[name] = os.environ[name]
        environment["LOCALAPPDATA"] = str(tmp_path / "localappdata")
        environment["APPDATA"] = str(tmp_path / "appdata")
    else:
        runtime = tmp_path / "run-user"
        runtime.mkdir(mode=0o700)
        environment.update({
            "HOME": str(tmp_path / "home"),
            "XDG_DATA_HOME": str(tmp_path / "home" / ".local" / "share"),
            "XDG_CONFIG_HOME": str(tmp_path / "home" / ".config"),
            "XDG_RUNTIME_DIR": str(runtime),
            "PATH": "/usr/bin:/bin",
        })
    return environment


def _script(tmp_path: Path, name: str, text: str) -> str:
    path = tmp_path / name
    path.write_text(text, encoding="utf-8")
    return str(path)


def _wait_for(path: Path, process: subprocess.Popen, what: str) -> None:
    """Дождаться маркера, пока процесс, который его пишет, жив."""
    deadline = time.monotonic() + FUSE_SECONDS
    while not path.exists():
        assert process.poll() is None, f"{what}: процесс вышел с кодом {process.returncode}"
        assert time.monotonic() < deadline, f"{what}: маркера нет за {FUSE_SECONDS} с"
        time.sleep(0.05)


def _start_owner(tmp_path: Path, environment: dict[str, str], mode: str, *extra: str):
    ready, shown, stop = tmp_path / "owner-ready", tmp_path / "owner-shown", tmp_path / "owner-stop"
    owner = subprocess.Popen(
        [sys.executable, _script(tmp_path, "owner.py", _OWNER), mode,
         str(ready), str(shown), str(stop), *extra],
        env=environment,
    )
    _wait_for(ready, owner, "владелец не занял замок и канал")
    return owner, shown, stop


def _finish(owner: subprocess.Popen, stop: Path) -> None:
    stop.write_bytes(b"")
    try:
        owner.wait(timeout=FUSE_SECONDS)
    except subprocess.TimeoutExpired:
        owner.kill()
        owner.wait(timeout=FUSE_SECONDS)


def _shortcut(tmp_path: Path, *, limit: str) -> tuple[list[str], Path, Path, Path]:
    """Команда второго запуска и его маркеры: окно отказа, подготовка, стук."""
    dialog, reached, knocked = (
        tmp_path / "окно-отказа.txt", tmp_path / "дошёл-до-подготовки", tmp_path / "постучался"
    )
    command = [
        sys.executable, _script(tmp_path, "shortcut.py", _SHORTCUT),
        str(dialog), str(reached), str(knocked), limit,
    ]
    return command, dialog, reached, knocked


@PLATFORMS
def test_shortcut_next_to_a_busy_owner_shows_its_window_without_refusal(tmp_path):
    """Ключевое требование: занятый несколько секунд владелец, ответивший до предела, — окно показано, не отказ.

    Что видит человек. MDA работает, но её поток интерфейса пару секунд
    занят — разбирает большую историю, перерисовывает список. Человек жмёт
    ярлык. Окно MDA появляется, как только она освободится, а второй запуск
    уходит молча (код 0). Неверно — «Приложение уже запущено, но не
    отвечает. Закройте MDA через диспетчер задач» поверх окна, которое
    вот-вот покажется: человек послушается и убьёт исправную MDA вместе с
    загрузками.

    Занятость дольше собственного срока подключения стука
    (`CONNECT_TIMEOUT_MS`) и меньше предела ожидания владельца
    (`HANDOVER_LIMIT_SECONDS`): ответ пришёл до предела.
    """
    from mediadl.app.main import HANDOVER_LIMIT_SECONDS
    from mediadl.app.single_instance import CONNECT_TIMEOUT_MS

    busy_seconds = 5.0
    assert CONNECT_TIMEOUT_MS / 1000 < busy_seconds < HANDOVER_LIMIT_SECONDS / 2

    environment = _environment(tmp_path)
    command, dialog, reached, knocked = _shortcut(tmp_path, limit="")
    fuse = HANDOVER_LIMIT_SECONDS + FUSE_SECONDS
    owner, shown, stop = _start_owner(
        tmp_path, environment, "busy", str(knocked), str(busy_seconds)
    )
    try:
        shortcut = subprocess.run(
            command, env=environment, capture_output=True, text=True, encoding="utf-8",
            errors="replace", timeout=fuse, check=False,
        )
        owner_alive = owner.poll() is None
    finally:
        _finish(owner, stop)

    told = dialog.read_text(encoding="utf-8") if dialog.exists() else ""
    assert knocked.exists(), f"второй запуск не постучался в канал. stderr: {shortcut.stderr[-1500:]!r}"
    assert owner_alive, "владелец умер, пока его ждали"
    assert shortcut.returncode == 0 and not told and shown.exists(), (
        f"MDA была занята {busy_seconds:.0f} с и потом обработала просьбу показаться; второй "
        f"запуск вышел с кодом {shortcut.returncode}, окно отказа: {told!r}, окно MDA "
        f"показано: {shown.exists()}, подготовка этим запуском: {reached.exists()}. "
        f"stderr: {shortcut.stderr[-1500:]!r}"
    )


@PLATFORMS
def test_shortcut_when_the_owner_dies_without_answering_opens_the_app_at_once(tmp_path):
    """Ключевое требование: владелец умер, не ответив, — окно открывает этот запуск сразу, не дожидаясь предела.

    Что видит человек. MDA падает (или её снимают) ровно в тот момент,
    когда он жмёт ярлык: просьба ушла в канал, ответа не будет никогда.
    Замок освобождает система в момент смерти владельца — это и есть факт,
    по которому второй запуск открывает окно сам. Ждать предела
    (`HANDOVER_LIMIT_SECONDS`, полминуты) после того, как владельца уже нет,
    — это полминуты без окна и без объяснения.

    Предел здесь поднят до часа: запуск, который его дожидается, не
    закончится и за предохранитель проверки. Проверка выходящего владельца
    критика 4 этого не видит — у неё предел обычный, а ждёт она три минуты.
    """
    environment = _environment(tmp_path)
    fuse = 2 * FUSE_SECONDS
    limit_seconds = 3600
    assert limit_seconds > 10 * fuse
    command, dialog, reached, _knocked = _shortcut(tmp_path, limit=str(limit_seconds))
    owner, shown, stop = _start_owner(tmp_path, environment, "dies")
    try:
        try:
            shortcut = subprocess.run(
                command, env=environment, capture_output=True, text=True, encoding="utf-8",
                errors="replace", timeout=fuse, check=False,
            )
        except subprocess.TimeoutExpired as expired:
            pytest.fail(
                f"MDA умерла, не ответив на стук; второй запуск за {fuse} с так и не открыл окно "
                f"(предел ожидания {limit_seconds} с) — ждёт предела, хотя владельца уже нет. "
                f"Подготовка этим запуском: {reached.exists()}, владелец вышел: "
                f"{owner.poll() is not None}. stderr: {str(expired.stderr)[-1500:]!r}"
            )
        owner_code = owner.wait(timeout=FUSE_SECONDS)
    finally:
        _finish(owner, stop)

    told = dialog.read_text(encoding="utf-8") if dialog.exists() else ""
    assert owner_code == 0, f"владелец не заметил стука (код {owner_code})"
    assert not shown.exists(), "владелец успел обработать просьбу — это не тот случай"
    assert shortcut.returncode == 7 and reached.exists() and not told, (
        "MDA умерла, не ответив на стук; второй запуск вышел с кодом "
        f"{shortcut.returncode}, подготовка этим запуском: {reached.exists()}, окно "
        f"отказа: {told!r}. stderr: {shortcut.stderr[-1500:]!r}"
    )


@PLATFORMS
@pytest.mark.parametrize("how", ["exits", "quits"], ids=["процесс умер", "ушёл как служба"])
def test_an_answer_followed_by_a_dropped_connection_is_not_lost(tmp_path, how):
    """Ключевое требование: отклик, за которым сразу оборвалось соединение, второй запуск читает.

    Владелец обработал просьбу (`_on_connection`: показ и отклик `ANSWER`)
    и тут же пропал: упал сразу после ответа или ушёл, как служба Gaming
    Mode, для которой показ значит «уступи окну», — вместе с приложением
    уходят сервер канала и соединение. Второй запуск заглядывает в ответ,
    когда Qt уже заметил разрыв. Отклик к этому времени лежит в буфере
    сокета: потерять его значит решить «владелец не ответил» про владельца,
    который ответил. Проверяется на Linux и на Windows: каналы у них разные
    (Unix-сокет и именованный канал), и разрыв они переживают по-разному.
    """
    environment = _environment(tmp_path)
    out, go = tmp_path / "ответ-второго.txt", tmp_path / "владелец-ушёл"
    owner, shown, stop = _start_owner(tmp_path, environment, how)
    asker = subprocess.Popen(
        [sys.executable, _script(tmp_path, "asker.py", _ASKER), "after-drop", str(out), str(go)],
        env=environment, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        text=True, encoding="utf-8", errors="replace",
    )
    try:
        try:
            owner_code = owner.wait(timeout=FUSE_SECONDS)
        except subprocess.TimeoutExpired:
            owner_code = None
        go.write_bytes(b"")
        try:
            output, _ = asker.communicate(timeout=3 * FUSE_SECONDS)
        except subprocess.TimeoutExpired:
            asker.kill()
            output, _ = asker.communicate(timeout=FUSE_SECONDS)
    finally:
        _finish(owner, stop)
        if asker.poll() is None:
            asker.kill()
            asker.wait(timeout=FUSE_SECONDS)

    assert owner_code == 0 and shown.exists(), (
        f"владелец не обработал просьбу и не ушёл (код {owner_code}, показ: {shown.exists()}); "
        f"вывод второго: {output[-1500:]!r}"
    )
    verdict, noticed = [*out.read_text(encoding="utf-8").splitlines(), "", ""][:2]
    assert noticed == "разрыв замечен", (
        f"сценарий не сложился: второй запуск не увидел разрыва ({noticed!r}); "
        f"вывод: {output[-1500:]!r}"
    )
    assert verdict == "shown", (
        "владелец показал окно, записал отклик и сразу пропал; второй запуск, заглянув в "
        f"ответ после разрыва, решил {verdict!r} вместо 'shown' — отклик потерян. "
        f"Вывод: {output[-1500:]!r}"
    )


@PLATFORMS
def test_the_plain_knock_still_wakes_the_window(tmp_path):
    """Ключевое требование: прежний простой стук `wake_running_instance()` будит окно, и владелец это переживает.

    Владелец теперь пишет отклик и соединение не закрывает, а простой стук
    отклика не читает: постучался и ушёл. Окно обязано показаться на каждый
    такой стук, а владелец — жить дальше и показать окно и на следующий:
    отклик в оборванное соединение не роняет его и не глушит канал.
    """
    environment = _environment(tmp_path)
    owner, shown, stop = _start_owner(tmp_path, environment, "serves")
    answers: list[str] = []
    try:
        for attempt in (1, 2):
            out = tmp_path / f"стук-{attempt}.txt"
            knock = subprocess.run(
                [sys.executable, _script(tmp_path, "asker.py", _ASKER), "wake", str(out)],
                env=environment, capture_output=True, text=True, encoding="utf-8",
                errors="replace", timeout=3 * FUSE_SECONDS, check=False,
            )
            answers.append(out.read_text(encoding="utf-8") if out.exists() else knock.stderr[-800:])
            assert knock.returncode == 0 and answers[-1] == "True", (
                f"стук {attempt}: wake_running_instance ответил {answers}"
            )
            deadline = time.monotonic() + FUSE_SECONDS
            while not (shown.exists() and len(shown.read_text(encoding="utf-8").splitlines()) >= attempt):
                assert owner.poll() is None, (
                    f"владелец умер после стука {attempt} (код {owner.returncode})"
                )
                assert time.monotonic() < deadline, (
                    f"после стука {attempt} окно MDA не показано за {FUSE_SECONDS} с"
                )
                time.sleep(0.05)
        times = len(shown.read_text(encoding="utf-8").splitlines())
    finally:
        _finish(owner, stop)

    assert times == 2, f"два стука — показов окна {times}"
