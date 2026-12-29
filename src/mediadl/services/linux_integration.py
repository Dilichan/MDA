"""Установка связки AppImage ↔ пользовательская служба ↔ Decky."""

from __future__ import annotations

import json
import logging
import os
import subprocess
import sys
from pathlib import Path

from mediadl import full_version
from mediadl.utils import paths, processes

log = logging.getLogger(__name__)

SERVICE_NAME = "mda.service"
LAUNCHER_FILE = "launcher.json"


def appimage_path() -> Path | None:
    """Настоящий файл AppImage, а не временный путь внутри mountpoint."""
    raw = os.environ.get("APPIMAGE", "").strip()
    if not raw:
        return None
    candidate = Path(raw).expanduser()
    return candidate.resolve() if candidate.is_file() else None


def desktop_session_ending() -> bool:
    """Узнать у Plasma, закрывает ли KWin окно ради выхода из Wayland-сеанса.

    На Wayland KWin посылает окнам обычный xdg_toplevel.close. Без этого
    различения настройка «свернуть в трей» скрывает окно, а выход из Desktop
    Mode ждёт его закрытия. Отказ D-Bus не меняет обычное поведение окна.
    """
    if sys.platform == "win32":
        return False
    try:
        from PySide6.QtDBus import QDBus, QDBusConnection, QDBusMessage

        bus = QDBusConnection.sessionBus()
        if not bus.isConnected():
            return False
        message = QDBusMessage.createMethodCall(
            "org.kde.ksmserver", "/KSMServer",
            "org.kde.KSMServerInterface", "isShuttingDown",
        )
        # Только при закрытии окна: короткий предел не задержит действие
        # человека, если сеанс D-Bus или ksmserver перестал отвечать.
        reply = bus.call(message, QDBus.CallMode.Block, 250)
        values = reply.arguments()
        return (
            reply.type() == QDBusMessage.MessageType.ReplyMessage
            and len(values) == 1
            and type(values[0]) is bool
            and values[0]
        )
    except (ImportError, RuntimeError, TypeError) as exc:
        log.debug("Состояние сеанса Plasma недоступно: %s", exc)
        return False


def remember_launcher() -> Path | None:
    """Запомнить исполняемый файл и поставить unit, который зовёт Decky."""
    if sys.platform == "win32":
        return None
    executable = appimage_path()
    if executable is None:
        return None
    descriptor = paths.app_data_dir() / LAUNCHER_FILE
    value = {
        "schema": 1,
        "version": full_version(),
        "appimage": str(executable),
        "service": str(_service_file()),
    }
    _replace_text(descriptor, json.dumps(value, ensure_ascii=False, indent=2) + "\n")
    _install_service(executable)
    return descriptor


def _service_file() -> Path:
    return paths.xdg_config_dir() / "systemd" / "user" / SERVICE_NAME


def _quote_systemd(path: Path) -> str:
    """Начало `ExecStart=`, которое systemd прочтёт как запуск этого файла.

    Имя программы systemd читает не так, как аргументы
    (systemd.service(5) «Command lines»): в нём раскрываются спецификаторы
    (`%%` → `%`), но не переменные — `$` остаётся как есть, а кавычка,
    обратная косая и управляющие знаки запрещены вовсе: юнит не грузится.
    Такой путь передаётся аргументом исполнителю, а в аргументах работают
    и `\\`, и `\"`, и `$$`, и `%%`. Исполнитель — `nice -n 0`: он запускает
    программу с тем же приоритетом и аргументы не толкует. `env` для этого
    не годится: путь со знаком `=` он принимает за присваивание переменной
    и запускает уже `--service`.
    """
    text = str(path)
    if not any(char in "\"'\\" or ord(char) < 32 or ord(char) == 127 for char in text):
        return '"' + text.replace("%", "%%") + '"'
    escaped = "".join(
        f"\\x{ord(char):02x}" if ord(char) < 32 or ord(char) == 127 else char
        for char in text.replace("\\", "\\\\").replace('"', '\\"')
    )
    return '/usr/bin/nice -n 0 "' + escaped.replace("%", "%%").replace("$", "$$") + '"'


def _install_service(executable: Path) -> None:
    """Поставить user-unit службы.

    AppImage живёт двумя процессами: сама MDA и FUSE-демон, на котором
    смонтирован образ с её кодом. `stop` по умолчанию шлёт SIGTERM всему
    cgroup разом; демон отмонтирует образ, пока MDA ещё закрывается, и
    первая же неподгруженная страница кода роняет её с SIGBUS (Steam Deck,
    systemd 257: три остановки из трёх, `Result=core-dump`). Поэтому
    `ExecStop` сначала останавливает только главный процесс и ждёт его
    выхода, а остальное cgroup systemd гасит уже после. Ожидание ограничено
    штатным `TimeoutStopSec` (90 с): если MDA не вышла и за это время,
    systemd шлёт SIGTERM всему cgroup, включая демон, и через тот же срок —
    SIGKILL. Зависшая на выходе MDA тогда может упасть по-старому, но не
    остаётся висеть. Если MDA уже вышла сама, `$MAINPID` пуст: обе команды
    отказывают, и `-` это допускает.
    """
    unit = _service_file()
    content = (
        "[Unit]\n"
        "Description=MDA Decky background service\n"
        "After=network-online.target\n\n"
        "[Service]\n"
        "Type=simple\n"
        f"ExecStart={_quote_systemd(executable)} --service\n"
        "ExecStop=-/usr/bin/kill -TERM $MAINPID\n"
        "ExecStop=-/usr/bin/tail --pid=${MAINPID} -f /dev/null\n"
        "Restart=on-failure\n"
        "RestartSec=2\n"
        "Environment=QT_QPA_PLATFORM=offscreen\n"
        "Environment=MDA_BROWSER_PLAYER=1\n\n"
        "[Install]\n"
        "WantedBy=default.target\n"
    )
    changed = not unit.is_file() or unit.read_text(encoding="utf-8", errors="replace") != content
    if not changed:
        return
    _replace_text(unit, content)
    try:
        subprocess.run(
            ["systemctl", "--user", "daemon-reload"],
            check=False,
            env=processes.foreign_env(),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=10,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        log.info("systemd пользователя пока недоступен: %s", exc)


def _replace_text(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".new")
    temporary.write_text(content, encoding="utf-8", newline="\n")
    temporary.replace(path)
