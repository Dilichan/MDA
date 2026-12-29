r"""Остановка службы MDA: AppImage успевает закрыться раньше, чем гаснет её образ.

Что видит человек на Steam Deck: служба Gaming Mode останавливается —
обновление MDA, выход из сеанса, `systemctl --user stop mda.service`. Раньше
MDA при каждой такой остановке падала: systemd записывал
`Result=core-dump`, `status=7/BUS`, а в журнале после «MDA завершил работу»
стоял «Bus error» без единого кадра Python.

Почему: AppImage живёт двумя процессами в одном cgroup юнита — сама MDA
(`$MAINPID`) и FUSE-демон в своём сеансе, на котором смонтирован образ с её
кодом. `KillMode=control-group` по умолчанию шлёт SIGTERM обоим разом;
демон отмонтирует образ, пока MDA ещё закрывается, и первая неподгруженная
страница кода роняет её с SIGBUS.

Договор исправления (`linux_integration._install_service`, юнит из
`remember_launcher`): при остановке SIGTERM сначала получает только главный
процесс, и systemd ждёт его выхода; лишь затем прежний `control-group` гасит
остальное cgroup. Ожидание ограничено `TimeoutStopSec`: дальше, как и
прежде, SIGTERM всему cgroup и SIGKILL ещё через `TimeoutStopSec`.
Если MDA уже вышла сама, `$MAINPID` пуст, и остановка не ждёт.

Две части проверки:

* переносимая (Windows, Linux Docker): юнит, который пишет приложение,
  проходит через модель остановки по systemd.service(5) («ExecStop=»,
  «TimeoutStopSec=») и systemd.kill(5) («KillMode=»). Переменные и кавычки
  в `ExecStop=` читает разбор из `test_systemd_unit_regression_r2`, а
  программы `ExecStop=` (kill, tail) — модели по их договорам. Незнакомая
  программа в `ExecStop=` — провал с просьбой дописать её договор, а не
  молчаливый успех. Модель сама сверяется с ответами Steam Deck;
* живая (Linux с менеджером systemd пользователя): тот же юнит, кроме
  `ExecStart=`, запускает настоящий systemd через `systemd-run --user`.
  Строки `[Service]` берутся из юнита, который записал `_install_service`;
  `ExecStart=` из него же указывает на поддельную AppImage.

Поддельная AppImage соблюдает договор настоящей. Главный процесс
порождает «FUSE-демона» в отдельном сеансе (тот же cgroup) и работает,
пока тот держит «образ» — файл в каталоге записей. По SIGTERM главный
закрывается ещё секунду и всё это время читает образ; пропал образ —
падает, как настоящая MDA от SIGBUS. Падает он по SIGKILL: SIGBUS на
SteamOS ушёл бы в обработчик падений системы (`kernel.core_pattern` —
отправка отчётов), а для systemd это тот же провал — `Result=signal`
вместо `success`. Демон по SIGTERM удаляет образ и выходит; SIGKILL
оставляет образ на месте — мёртвое монтирование. Самостоятельный выход
главного (пункт «Выход» в трее) — SIGUSR1: он так же закрывается секунду
и выходит с кодом 0. Итог systemd записывает наблюдатель в
`ExecStopPost=` по переменным `SERVICE_RESULT`, `EXIT_CODE`,
`EXIT_STATUS` (systemd.exec(5)).

Время в живых проверках — только предохранитель от зависания; решения
ждут фактов: записей процессов, итога наблюдателя, ответа `systemctl`.

Живая проверка пропускается, если `systemd-run --user` недоступен (Windows,
Docker без systemd, изолированный `XDG_RUNTIME_DIR`). На Steam Deck тесты
идут с отдельными `XDG_RUNTIME_DIR` и `XDG_DATA_HOME`, поэтому каталог
сессии менеджера передаётся отдельно:

    MDA_TEST_SYSTEMD_USER_RUNTIME=/run/user/1000 python -m pytest <этот файл>

Временные юниты называются `mda-tester-…`, настоящую службу проверка не
трогает.
"""

from __future__ import annotations

import json
import os
import secrets
import shutil
import signal
import subprocess
import sys
import time
from collections.abc import Callable
from pathlib import Path

import pytest

from mediadl.services import linux_integration
from tests.regression.test_systemd_unit_regression_r2 import (
    _exec_argv,
    _exec_start,
    _specifiers,
    _words,
    systemd_launches,
)

# Полные пути — заранее: пока юнит пишется, в PATH пустой каталог.
SYSTEMCTL = shutil.which("systemctl")
SYSTEMD_RUN = shutil.which("systemd-run")


def _generated_unit(monkeypatch, tmp_path: Path, appimage: Path) -> Path:
    """Юнит, который пишет само приложение для этого AppImage."""
    config = tmp_path / "config"
    with monkeypatch.context() as patch:
        patch.setenv("XDG_CONFIG_HOME", str(config))
        # Без systemctl в PATH: daemon-reload настоящему менеджеру не нужен.
        patch.setenv("PATH", str(tmp_path / "no-tools"))
        linux_integration._install_service(appimage)
    unit = config / "systemd" / "user" / linux_integration.SERVICE_NAME
    assert unit.is_file(), "приложение не записало юнит службы"
    return unit


def _service_section(unit_text: str) -> list[tuple[str, str]]:
    """Строки `[Service]` по порядку: ключ и значение как есть."""
    section = ""
    items: list[tuple[str, str]] = []
    for raw in unit_text.splitlines():
        line = raw.strip()
        if not line or line.startswith(("#", ";")):
            continue
        if line.startswith("["):
            section = line
            continue
        if section == "[Service]":
            key, _, value = line.partition("=")
            items.append((key.strip(), value.strip()))
    return items


# ------------------------------------------------------ модель остановки

MAIN_PID = "4242"
DONE = "успех"
REFUSED = "отказ"
WAITS = "ждёт без конца"
FOREVER = "остановка зависла навсегда"

MAIN_EXITED = "вышла с кодом 0"
MAIN_CRASHED = "упала: SIGBUS"
HELPER_UNMOUNTED = "отмонтировал образ и вышел"
HELPER_KILLED = "убит SIGKILL, монтирование мёртвое"


class Stand:
    """Две части AppImage в cgroup службы — по договору настоящих.

    MDA по SIGTERM закрывается и выходит с кодом 0, но всё время закрытия
    читает свой код с образа: умер демон — SIGBUS. Демон по SIGTERM
    отмонтирует образ и выходит, по SIGKILL оставляет мёртвое
    монтирование. Зависшая MDA SIGTERM не слышит и кода не читает.
    «Время идёт» — шаг модели, а не секунды.
    """

    def __init__(self, *, quit_itself: bool = False, hangs: bool = False) -> None:
        self.main = MAIN_EXITED if quit_itself else "работает"
        self.helper = "работает"
        self.hangs = hangs
        self.log: list[str] = []

    def main_alive(self) -> bool:
        return self.main in ("работает", "закрывается")

    def alive(self) -> list[str]:
        living = []
        if self.main_alive():
            living.append("main")
        if self.helper == "работает":
            living.append("helper")
        return living

    def signal(self, who: str, name: str) -> bool:
        """Сигнал процессу; False — такого процесса уже нет (ESRCH)."""
        if who not in self.alive():
            return False
        self.log.append(f"{name} → {who}")
        if who == "main" and name == "SIGKILL":
            self.main = "убита SIGKILL"
        elif who == "main":
            if not self.hangs:
                self.main = "закрывается"
        else:
            self.helper = HELPER_KILLED if name == "SIGKILL" else HELPER_UNMOUNTED
        if self.main == "закрывается" and "helper" not in self.alive():
            self.main = MAIN_CRASHED
            self.log.append("SIGBUS → main: образа больше нет")
        return True

    def time_passes(self) -> None:
        if self.main == "закрывается":
            self.main = MAIN_EXITED
            self.log.append("main вышла с кодом 0")


_SIGNALS = {"TERM": "SIGTERM", "SIGTERM": "SIGTERM", "15": "SIGTERM",
            "KILL": "SIGKILL", "SIGKILL": "SIGKILL", "9": "SIGKILL"}


def _kill(arguments: list[str], stand: Stand) -> str:
    """kill(1) util-linux (SteamOS) и procps: `kill [-СИГНАЛ | -s СИГНАЛ] [--] PID...`.

    Без номера процесса — отказ «not enough arguments», код 1 (util-linux
    2.41 на Steam Deck). Нет такого процесса — отказ «No such process».
    """
    rest = list(arguments)
    name = "SIGTERM"
    if rest[:1] in (["-s"], ["--signal"]) and len(rest) > 1:
        name, rest = rest[1], rest[2:]
    elif rest and rest[0].startswith("-") and rest[0] != "--":
        name, rest = rest[0][1:], rest[1:]
    if rest[:1] == ["--"]:
        rest = rest[1:]
    if name.upper() not in _SIGNALS:
        pytest.fail(f"kill {arguments}: модель знает только SIGTERM и SIGKILL")
    if not rest:
        return REFUSED
    delivered = [pid == MAIN_PID and stand.signal("main", _SIGNALS[name.upper()]) for pid in rest]
    return DONE if all(delivered) else REFUSED


def _tail(arguments: list[str], stand: Stand) -> str:
    """tail(1) GNU coreutils: `--pid=PID` действует только вместе с `-f`.

    Неверный PID (пустой, не число) — отказ «invalid PID», код 1 (coreutils
    9.7 на Steam Deck). Без `-f` tail печатает конец файла и выходит сразу.
    С `-f` и живым PID — ждёт его выхода; процесса уже нет — выходит сразу;
    с `-f` без PID — ждёт без конца.
    """
    follow = False
    pid: str | None = None
    rest = list(arguments)
    while rest:
        word = rest.pop(0)
        if word in ("-f", "-F", "--follow") or word.startswith("--follow="):
            follow = True
        elif word.startswith("--pid="):
            pid = word.removeprefix("--pid=")
        elif word == "--pid":
            pid = rest.pop(0) if rest else ""
        elif word == "--":
            break
        elif word.startswith("-") and word != "-":
            pytest.fail(f"tail {arguments}: модель не знает ключа {word}")
    if pid is not None and not pid.isdigit():
        return REFUSED
    if not follow:
        return DONE
    if pid is None:
        return WAITS
    if pid != MAIN_PID or not stand.main_alive():
        return DONE
    stand.time_passes()
    return WAITS if stand.main_alive() else DONE


_PROGRAMS: dict[str, Callable[[list[str], Stand], str]] = {
    "/usr/bin/kill": _kill, "/bin/kill": _kill, "/usr/bin/tail": _tail, "/bin/tail": _tail,
}


def _settings(service: list[tuple[str, str]]) -> dict[str, list[str]]:
    """Значения `[Service]`; пустое присваивание сбрасывает накопленный список."""
    values: dict[str, list[str]] = {}
    for key, value in service:
        if value:
            values.setdefault(key, []).append(value)
        else:
            values[key] = []
    return values


def _last(values: dict[str, list[str]], key: str, default: str) -> str:
    return values[key][-1] if values.get(key) else default


def systemd_stop(service: list[tuple[str, str]], stand: Stand) -> str:
    """`systemctl stop` юнита по systemd.service(5) и systemd.kill(5): итог `Result=`.

    1. `ExecStop=` по порядку; `$MAINPID` есть, только пока главный жив.
       Отказ без приставки `-` — `Result=exit-code`, остальные строки
       пропускаются. Команда ждёт дольше `TimeoutStopSec` — `Result=timeout`,
       остальные строки пропускаются.
    2. `KillSignal=` (SIGTERM): `control-group` — всем оставшимся в cgroup,
       `mixed` и `process` — только главному, `none` — никому. systemd ждёт.
    3. `mixed`: после выхода главного всем оставшимся — SIGKILL.
    4. Кто из ожидаемых жив и после `TimeoutStopSec` — `Result=timeout` и
       SIGKILL, если `SendSIGKILL=` не выключен.
    """
    values = _settings(service)
    mode = _last(values, "KillMode", "control-group")
    if _last(values, "KillSignal", "SIGTERM").upper() not in ("SIGTERM", "TERM", "15"):
        pytest.fail("модель знает только KillSignal=SIGTERM")
    if mode not in ("control-group", "mixed", "process", "none"):
        pytest.fail(f"KillMode={mode}: модель его не знает")
    bounded = _last(values, "TimeoutStopSec", "90s") not in ("infinity", "0")
    send_sigkill = _last(values, "SendSIGKILL", "yes").lower() not in ("no", "false", "off", "0")

    result = "success"
    for line in values.get("ExecStop", []):
        body = line.lstrip("-@:+!")
        prefix = line[: len(line) - len(body)]
        if set(prefix) - {"-", ":", "+", "!"}:
            pytest.fail(f"ExecStop={line}: приставку «@» модель не повторяет")
        words = [_specifiers(word) for word in _words(body)]
        environment = {"MAINPID": MAIN_PID} if stand.main_alive() else {}
        argv = words if ":" in prefix else _exec_argv(words, environment)
        program = _PROGRAMS.get(argv[0]) if argv else None
        if program is None:
            pytest.fail(
                f"ExecStop={line} запускает {argv[:1]}: договора этой программы модель "
                "не знает — допишите его по документации программы"
            )
        outcome = program(argv[1:], stand)
        stand.log.append(f"ExecStop {argv}: {outcome}")
        if outcome == WAITS:
            if not bounded:
                return FOREVER
            result = "timeout"
            break
        if outcome == REFUSED and "-" not in prefix:
            result = "exit-code"
            break

    if mode == "control-group":
        for who in stand.alive():
            stand.signal(who, "SIGTERM")
    elif mode in ("mixed", "process"):
        stand.signal("main", "SIGTERM")
    stand.time_passes()
    if mode == "mixed" and not stand.main_alive():
        for who in stand.alive():
            stand.signal(who, "SIGKILL")

    def waited() -> list[str]:
        if mode in ("control-group", "mixed"):
            return stand.alive()
        return [who for who in stand.alive() if who == "main" and mode == "process"]

    if waited():
        if not bounded:
            return FOREVER
        result = "timeout" if result == "success" else result
        if send_sigkill:
            for who in waited():
                stand.signal(who, "SIGKILL")
    if stand.main == MAIN_CRASHED and result == "success":
        # На Steam Deck — `core-dump`: для человека это тот же провал.
        result = "signal"
    return result


def _story(stand: Stand) -> str:
    return "\n  ".join(stand.log) or "ничего не произошло"


# -------------------------------------------- переносимые: юнит приложения


def _app_service(monkeypatch, tmp_path: Path) -> list[tuple[str, str]]:
    appimage = tmp_path / "Applications" / "MDA.AppImage"
    appimage.parent.mkdir(parents=True)
    appimage.write_bytes(b"app")
    unit = _generated_unit(monkeypatch, tmp_path, appimage.resolve())
    return _service_section(unit.read_text(encoding="utf-8"))


def test_stop_lets_mda_exit_before_its_image_goes_away(monkeypatch, tmp_path):
    """Ключевое требование: `systemctl stop` — MDA выходит с кодом 0, и только потом гаснет демон образа.

    Человек обновляет MDA или выходит из сеанса, служба останавливается.
    MDA должна закрыться штатно, пока образ с её кодом смонтирован, а после
    остановки в cgroup не должно остаться ни одного процесса и ни одного
    мёртвого монтирования.
    """
    stand = Stand()

    result = systemd_stop(_app_service(monkeypatch, tmp_path), stand)

    assert stand.main == MAIN_EXITED and result == "success", (
        f"MDA при остановке: {stand.main}, Result={result}\n  {_story(stand)}"
    )
    assert stand.helper == HELPER_UNMOUNTED and stand.alive() == [], (
        f"демон образа: {stand.helper}; после остановки живы {stand.alive()}\n  {_story(stand)}"
    )
    assert stand.log.index("main вышла с кодом 0") < stand.log.index("SIGTERM → helper"), (
        f"демон образа получил SIGTERM раньше, чем MDA вышла\n  {_story(stand)}"
    )


def test_stop_after_mda_quit_by_itself_does_not_wait(monkeypatch, tmp_path):
    """Ключевое требование: MDA уже вышла сама — остановка доходит до конца без ожидания и с успехом.

    Человек нажал «Выход» в трее: главный процесс вышел с кодом 0, systemd
    сам начинает остановку, `$MAINPID` пуст. Строки `ExecStop=` не должны
    ни ждать до `TimeoutStopSec`, ни превращать штатный выход в провал;
    демон образа гасится, cgroup пустеет.
    """
    stand = Stand(quit_itself=True)

    result = systemd_stop(_app_service(monkeypatch, tmp_path), stand)

    assert result == "success", f"остановка после самостоятельного выхода: Result={result}\n  {_story(stand)}"
    assert stand.helper == HELPER_UNMOUNTED and stand.alive() == [], (
        f"демон образа: {stand.helper}; после остановки живы {stand.alive()}\n  {_story(stand)}"
    )


def test_hung_mda_is_still_stopped_by_the_timeout(monkeypatch, tmp_path):
    """Ключевое требование: зависшая MDA не держит остановку вечно — предохранитель SIGKILL на месте.

    MDA не отвечает на SIGTERM. Ожидание её выхода обязано кончиться по
    `TimeoutStopSec`, после чего systemd гасит cgroup, а оставшееся — SIGKILL.
    """
    stand = Stand(hangs=True)

    result = systemd_stop(_app_service(monkeypatch, tmp_path), stand)

    assert result == "timeout" and stand.alive() == [], (
        f"зависшая MDA: Result={result}, после остановки живы {stand.alive()}\n  {_story(stand)}"
    )


# Ответы Steam Deck (systemd 257, установленная AppImage 1.26.0 во временном
# user-unit с изолированными HOME/XDG, 13.10.2026, docs/TASKS_OPEN.md):
# `control-group` без ExecStop — 3/3 `Result=core-dump`, `status=7/BUS`;
# `KillMode=mixed` — 3/3 без падения, но мёртвые монтирования; `process` —
# 4/4 без падения, но «remains running»; ExecStop с SIGTERM только
# `$MAINPID` и `tail --pid` — 4/4 успех, пустой cgroup; самостоятельный выход
# MDA — пустой `$MAINPID` не задерживает остановку.
_PROBED_STOP = [
    ("ExecStop", "-/usr/bin/kill -TERM $MAINPID"),
    ("ExecStop", "-/usr/bin/tail --pid=${MAINPID} -f /dev/null"),
]
_DECK_ANSWERS = {
    "control-group": ([], {}, (MAIN_CRASHED, HELPER_UNMOUNTED), "signal"),
    "mixed": ([("KillMode", "mixed")], {}, (MAIN_EXITED, HELPER_KILLED), "success"),
    "process": ([("KillMode", "process")], {}, (MAIN_EXITED, "работает"), "success"),
    "ExecStop": (_PROBED_STOP, {}, (MAIN_EXITED, HELPER_UNMOUNTED), "success"),
    "ExecStop-сама": (_PROBED_STOP, {"quit_itself": True}, (MAIN_EXITED, HELPER_UNMOUNTED), "success"),
}


@pytest.mark.parametrize("variant", list(_DECK_ANSWERS))
def test_stop_model_matches_what_the_deck_showed(variant):
    """Модель сама себя сверяет: для юнитов, проверенных на Steam Deck, она отвечает как устройство.

    Иначе переносимые проверки выше судили бы не по systemd.
    """
    lines, options, (main, helper), expected = _DECK_ANSWERS[variant]
    service = [("Type", "simple"), ("ExecStart", '"/home/deck/Applications/MDA.AppImage" --service'),
               ("Restart", "on-failure"), *lines]
    stand = Stand(**options)

    result = systemd_stop(service, stand)

    assert (stand.main, stand.helper, result) == (main, helper, expected), (
        f"{variant}: модель ответила {stand.main}, {stand.helper}, Result={result}\n  {_story(stand)}"
    )


# ------------------------------------- живые: настоящий systemd пользователя

# Поддельная AppImage: главный процесс и «FUSE-демон» (см. описание модуля).
# Записи — строки «кто событие» в одном файле с O_APPEND: порядок строк —
# порядок событий.
_STAND = r'''
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

record = Path(RECORD)
image = record / "image"
# Столько MDA закрывается по SIGTERM или «Выходу»: остановка загрузок, база.
CLOSING = 1.0
REQUESTS = {signal.SIGTERM, signal.SIGUSR1}
helper = sys.argv[1:] == ["--helper"]


def note(event):
    line = f"{'helper' if helper else 'main'} {event}\n".encode()
    descriptor = os.open(record / "events", os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
    try:
        os.write(descriptor, line)
    finally:
        os.close(descriptor)


def run_helper():
    def unmount(_signum, _frame):
        note("term")
        image.unlink(missing_ok=True)
        note("unmounted")
        os._exit(0)

    signal.signal(signal.SIGTERM, unmount)
    # Маска сигналов наследуется от главного: демон снимает её после
    # обработчика, иначе ранний SIGTERM убил бы его без отмонтирования.
    signal.pthread_sigmask(signal.SIG_SETMASK, [])
    fresh = record / "image.new"
    fresh.write_text("код MDA", encoding="utf-8")
    fresh.replace(image)
    note("mounted")
    while True:
        signal.pause()


def close_and_exit():
    # Всё закрытие MDA читает свой код с образа.
    deadline = time.monotonic() + CLOSING
    while time.monotonic() < deadline:
        if not image.exists():
            note("bus")
            os.kill(os.getpid(), signal.SIGKILL)
        time.sleep(0.02)
    note("exit 0")
    os._exit(0)


def run_main():
    signal.pthread_sigmask(signal.SIG_BLOCK, REQUESTS)
    note("argv " + " ".join(sys.argv[1:]))
    (record / "cgroup").write_text(Path("/proc/self/cgroup").read_text(), encoding="utf-8")
    daemon = subprocess.Popen(
        [sys.executable, __file__, "--helper"], start_new_session=True,
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    (record / "pids").write_text(f"{os.getpid()} {daemon.pid}", encoding="utf-8")
    while not image.exists():
        if daemon.poll() is not None:
            note("no image")
            sys.exit(1)
        time.sleep(0.02)
    note("ready")
    while True:
        received = signal.sigwaitinfo(REQUESTS).si_signo
        if received == signal.SIGUSR1:
            note("quit")
            close_and_exit()
        note("term")
        if MODE != "hung":
            close_and_exit()


if helper:
    run_helper()
else:
    run_main()
'''

# Наблюдатель `ExecStopPost=`: итог службы глазами systemd.
_OBSERVER = r'''
import json
import os
import sys
from pathlib import Path

record = Path(sys.argv[1])
names = ("SERVICE_RESULT", "EXIT_CODE", "EXIT_STATUS")
fresh = record / "verdict.new"
fresh.write_text(json.dumps({name: os.environ.get(name, "") for name in names}), encoding="utf-8")
fresh.replace(record / "verdict")
'''

# Предохранители самой проверки; решения ждут фактов. Ожидание остановки
# короче `TimeoutStopSec` по умолчанию (90 с): зависание до таймаута поймается.
READY_GUARD = 30.0
STOPPED_GUARD = 60.0


@pytest.fixture
def user_manager() -> dict[str, str]:
    """Окружение для `systemctl --user` и `systemd-run --user` настоящего менеджера пользователя."""
    if not sys.platform.startswith("linux"):
        pytest.skip("systemd — Linux")
    if SYSTEMCTL is None or SYSTEMD_RUN is None:
        pytest.skip("в системе нет systemctl или systemd-run")
    runtime = os.environ.get("MDA_TEST_SYSTEMD_USER_RUNTIME") or os.environ.get("XDG_RUNTIME_DIR", "")
    environment = {**os.environ, "XDG_RUNTIME_DIR": runtime}
    probe = subprocess.run(
        [SYSTEMCTL, "--user", "show", "--property=Version", "--value"],
        env=environment, capture_output=True, text=True, timeout=30, check=False,
    )
    if probe.returncode != 0 or not probe.stdout.strip():
        pytest.skip(f"systemd-run --user недоступен: {probe.stderr.strip() or 'менеджер не ответил'}")
    return environment


def _alive(pid: int) -> bool:
    try:
        state = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8").rsplit(")", 1)[1].split()[0]
    except (OSError, IndexError):
        return False
    return state != "Z"


class LiveService:
    """Временный user-unit `mda-tester-…` со строками `[Service]` юнита приложения."""

    def __init__(self, environment: dict[str, str], monkeypatch, tmp_path: Path, mode: str) -> None:
        self.environment = environment
        self.record = tmp_path / "record"
        self.record.mkdir()
        self.appimage = tmp_path / "Applications" / "MDA.AppImage"
        self.appimage.parent.mkdir()
        self.appimage.write_text(
            f"#!{sys.executable}\nRECORD = {str(self.record)!r}\nMODE = {mode!r}\n{_STAND}",
            encoding="utf-8",
        )
        self.appimage.chmod(0o755)
        self.observer = tmp_path / "observer.py"
        self.observer.write_text(_OBSERVER, encoding="utf-8")
        self.unit = _generated_unit(monkeypatch, tmp_path, self.appimage)
        self.name = f"mda-tester-stop-{os.getpid()}-{secrets.token_hex(4)}.service"

    def _systemctl(self, *arguments: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [str(SYSTEMCTL), "--user", *arguments], env=self.environment,
            capture_output=True, text=True, timeout=120, check=False,
        )

    def start(self, *extra: str) -> None:
        """`systemd-run --user`: всё из `[Service]` юнита приложения, кроме `ExecStart=`.

        Значения передаются как есть: systemd-run режет их на слова по тем же
        правилам кавычек и экранирования, что и файл юнита, а переменные
        (`$MAINPID`) раскрывает менеджер при запуске команды.
        """
        launch = systemd_launches(_exec_start(self.unit), {})
        properties = []
        for key, value in _service_section(self.unit.read_text(encoding="utf-8")):
            if key != "ExecStart":
                properties += ["-p", f"{key}={value}"]
        observer = f'"{sys.executable}" "{self.observer}" "{self.record}"'
        command = [
            str(SYSTEMD_RUN), "--user", "--quiet", f"--unit={self.name}",
            "--description=MDA tester: порядок остановки службы",
            *properties, *extra, "-p", f"ExecStopPost={observer}",
            "--", launch.file, *launch.args,
        ]
        started = subprocess.run(
            command, env=self.environment, capture_output=True, text=True, timeout=60, check=False,
        )
        assert started.returncode == 0, f"systemd-run не запустил юнит: {started.stderr.strip()}"
        deadline = time.monotonic() + READY_GUARD
        while "main ready" not in self.events():
            state = self.state()
            assert state in ("active", "activating"), (
                f"служба не дошла до готовности: {state}; записи {self.events()}"
            )
            assert time.monotonic() < deadline, f"служба не готова за {READY_GUARD:.0f} с: {self.events()}"
            time.sleep(0.05)
        assert self.events()[0] == "main argv --service", f"AppImage запущена не так: {self.events()}"

    def state(self) -> str:
        return self._systemctl("show", self.name, "--property=ActiveState", "--value").stdout.strip()

    def events(self) -> list[str]:
        path = self.record / "events"
        return path.read_text(encoding="utf-8").splitlines() if path.exists() else []

    def pids(self) -> tuple[int, int]:
        main, helper = (self.record / "pids").read_text(encoding="utf-8").split()
        return int(main), int(helper)

    def stop(self) -> None:
        stopped = self._systemctl("stop", self.name)
        assert stopped.returncode == 0, f"systemctl stop: {stopped.stderr.strip()}"

    def wait_stopped(self) -> None:
        """Остановка дошла до конца: наблюдатель записал итог и юнит неактивен."""
        deadline = time.monotonic() + STOPPED_GUARD
        while not (self.record / "verdict").exists() or self.state() not in ("inactive", "failed"):
            assert time.monotonic() < deadline, (
                f"остановка не кончилась и за {STOPPED_GUARD:.0f} с: {self.state()}; записи {self.events()}"
            )
            time.sleep(0.05)

    def verdict(self) -> dict[str, str]:
        path = self.record / "verdict"
        assert path.exists(), f"ExecStopPost не записал итог службы; записи {self.events()}"
        return json.loads(path.read_text(encoding="utf-8"))

    def leftovers(self) -> list[str]:
        """Что осталось после остановки: живые процессы, cgroup, мёртвый образ."""
        found = [f"процесс {pid}" for pid in self.pids() if _alive(pid)]
        # cgroup v2: строка «0::/user.slice/…/mda-tester-….service».
        branch = (self.record / "cgroup").read_text(encoding="utf-8").strip().split("::", 1)[1]
        procs = Path("/sys/fs/cgroup", branch.lstrip("/"), "cgroup.procs")
        members = procs.read_text(encoding="utf-8").split() if procs.exists() else []
        if members:
            found.append(f"в cgroup {branch} процессы {members}")
        if (self.record / "image").exists():
            found.append("мёртвое монтирование образа")
        return found

    def cleanup(self) -> None:
        """Снять только своё: юнит по имени, процессы — по номеру и пути подделки."""
        if self.state() in ("active", "activating", "deactivating", "reloading"):
            self._systemctl("kill", "--signal=SIGKILL", self.name)
            self._systemctl("stop", self.name)
        if (self.record / "pids").exists():
            for pid in self.pids():
                try:
                    command = Path(f"/proc/{pid}/cmdline").read_bytes()
                except OSError:
                    continue
                if str(self.appimage).encode() in command:
                    os.kill(pid, signal.SIGKILL)
        self._systemctl("reset-failed", self.name)


@pytest.fixture
def live(user_manager, monkeypatch, tmp_path):
    """Фабрика временных юнитов; после проверки каждый снимается по имени."""
    services: list[LiveService] = []

    def make(mode: str = "normal") -> LiveService:
        root = tmp_path / f"unit{len(services)}"
        root.mkdir()
        service = LiveService(user_manager, monkeypatch, root, mode)
        services.append(service)
        return service

    yield make
    for service in services:
        service.cleanup()


def _assert_clean_stop(service: LiveService, what: str) -> None:
    verdict, events = service.verdict(), service.events()
    assert "main bus" not in events and verdict == {
        "SERVICE_RESULT": "success", "EXIT_CODE": "exited", "EXIT_STATUS": "0",
    }, f"{what}: systemd записал {verdict}; события {events}"
    order = [event for event in events if event in ("main exit 0", "helper term", "helper unmounted")]
    assert order == ["main exit 0", "helper term", "helper unmounted"], (
        f"{what}: MDA вышла и демон образа погашен не по порядку; события {events}"
    )
    assert service.leftovers() == [], f"{what}: после остановки осталось {service.leftovers()}"


@pytest.mark.parametrize("variant", ["stop", "quit-during-stop"])
def test_real_systemd_stop_lets_mda_exit_first(variant, live):
    """Ключевое требование: настоящий systemd останавливает юнит приложения, и MDA выходит с кодом 0.

    `stop` — штатная остановка работающей службы. `quit-during-stop` —
    действия внахлёст: человек нажал «Выход», MDA ещё закрывается, и тут
    приходит остановка (выход из сеанса). В обоих случаях демон образа
    получает SIGTERM только после выхода MDA, итог systemd — `success`,
    cgroup пуст, мёртвых монтирований нет.
    """
    service = live()
    service.start()
    if variant == "quit-during-stop":
        os.kill(service.pids()[0], signal.SIGUSR1)

    service.stop()

    _assert_clean_stop(service, variant)


def test_real_systemd_stop_after_mda_quit_by_itself_does_not_hang(live):
    """Ключевое требование: MDA вышла сама — systemd доводит остановку до конца без ожидания.

    `$MAINPID` пуст, строки `ExecStop=` отказывают сразу. Остановка обязана
    кончиться раньше `TimeoutStopSec` (90 с) с итогом `success`, погасив
    демон образа.
    """
    service = live()
    service.start()

    os.kill(service.pids()[0], signal.SIGUSR1)
    service.wait_stopped()

    _assert_clean_stop(service, "самостоятельный выход")


def test_real_systemd_kills_a_hung_mda_by_the_stop_timeout(live):
    """Ключевое требование: зависшая MDA не держит остановку вечно — SIGKILL по `TimeoutStopSec`.

    MDA не слышит SIGTERM. Здесь `TimeoutStopSec` уменьшен до 2 с, чтобы
    проверка не ждала 90: ожидание выхода MDA обрывается, cgroup гасится,
    зависшая MDA получает SIGKILL, демон образа успевает отмонтироваться.
    """
    service = live("hung")
    service.start("-p", "TimeoutStopSec=2")

    service.stop()

    verdict, events = service.verdict(), service.events()
    assert verdict == {"SERVICE_RESULT": "timeout", "EXIT_CODE": "killed", "EXIT_STATUS": "KILL"}, (
        f"зависшая MDA: systemd записал {verdict}; события {events}"
    )
    assert "helper unmounted" in events and service.leftovers() == [], (
        f"после остановки осталось {service.leftovers()}; события {events}"
    )
