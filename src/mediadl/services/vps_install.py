"""Сервер комнат на чужом VPS: поставить и снять одной кнопкой из приложения.

Человек вводит адрес, имя и пароль, приложение подключается по SSH,
заливает исходники сервера из своего же комплекта и запускает
``install.sh --standalone``. Наружу отдаёт адрес и отпечаток сертификата:
по нему приложение потом и доверяет этому серверу. Снятие идёт тем же
путём и тем же скриптом из комплекта — ``uninstall.sh``.

Пароль от VPS — самое ценное, что появляется в приложении, поэтому правила
жёсткие и без исключений:

* пароль живёт в памяти одного вызова: не в настройках, не в журнале, не во
  временном файле;
* ключ хоста сверяется **до** отправки пароля. Сменился — установка
  прекращается: иначе root-пароль уходит тому, кто встал посередине;
* каждый шаг виден человеку. Тот, кто отдаёт root-пароль, должен видеть,
  что происходит на его машине.

Про Qt модуль не знает: наружу торчат обычные классы, а поток и сигналы
добавляет :class:`VpsInstaller`.
"""

from __future__ import annotations

import base64
import contextlib
import hashlib
import json
import logging
import os
import posixpath
import re
import secrets
import shlex
import stat
import threading
import time
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast

from PySide6.QtCore import (
    Property,
    QObject,
    QRunnable,
    QStandardPaths,
    Qt,
    QThreadPool,
    Signal,
    Slot,
)

from mediadl.utils import paths, state_file
from mediadl.watch import protocol

log = logging.getLogger(__name__)
PASSWORD_REQUIRED = "Введите пароль сервера."

# Система, на которую сервер ставится. Установщик пользуется apt, и
# угадывать чужой пакетный менеджер вместо честного отказа не стоит.
SUPPORTED_SYSTEMS = ("ubuntu", "debian")

# Порт по умолчанию. Прав на привилегированные порты не требует — но
# именно поэтому его любят и другие: VPN, панели, чужие сервисы.
DEFAULT_PORT = 8443

# «Подбери сам». Человек порт не выбирает, пока не захочет: какой на его
# машине свободен, он всё равно не знает, а занятый роняет службу уже
# после установки — с невнятной строчкой в journalctl.
AUTO_PORT = 0

# Откуда брать свободный порт. Соседние с 8443, чтобы адрес оставался
# узнаваемым, и пара запасных повыше.
PORT_LADDER = (8443, 8444, 8445, 8446, 9443, 9444)

# Размер комнаты по умолчанию — столько занимает один ролик. Ноль означает
# «без ограничения»: потолок тогда считает сам сервер по свободному месту.
DEFAULT_ROOM_MB = 1024

# Меньше гигабайта комната не бывает: под такой потолок серия пережимается
# до каши. Число не подгоняется молча — отказывает скрипт на машине, и его
# отказ человек видит целиком. Здесь оно нужно только для подписи поля и
# умолчания: два места, где число «поднимают», разошлись бы, и человек
# увидел бы на карточке не то, что задал.
MIN_ROOM_MB = protocol.MIN_ROOM_MB

# Файл службы на той стороне: по нему видно, что сервер уже стоит, и на
# каком порту он стоит сейчас.
UNIT_PATH = "/etc/systemd/system/watchsync.service"

# mktemp creates a fresh directory atomically under the SSH user's UID.
# No pre-existing shared path can become a privileged script source.
UPLOAD_TEMPLATE = "/tmp/mda-server-XXXXXXXXXX"
_STAGING_PATH = re.compile(r"/tmp/mda-server-[A-Za-z0-9]{10}\Z")

# Сколько ждём саму установку: на медленной машине pip ставит aiohttp
# минуты, и обрывать его на середине хуже, чем подождать.
INSTALL_TIMEOUT_SEC = 900.0
REMOVE_TIMEOUT_SEC = 180.0
# Настройка — правка строки и перезапуск службы. Дольше минуты это не идёт
# даже на самой медленной машине.
CONFIGURE_TIMEOUT_SEC = 120.0
COMMAND_TIMEOUT_SEC = 30.0
SFTP_IDLE_TIMEOUT_SEC = 30.0
LOG_TIMEOUT_SEC = 60.0
MAX_SERVER_LOG_BYTES = 5 * 1024 * 1024
MAX_SERVER_REPORT_BYTES = 33 * 1024 * 1024
MAX_SERVER_EXPORT_BYTES = 40 * 1024 * 1024
SERVER_LOG_COMMAND = (
    "sh -c " + shlex.quote(
        "if test -f /etc/watchsync/compose.env; then "
        "/opt/watchsync/deploy/docker.sh logs; else "
        "journalctl -u watchsync.service -n 2000 --no-pager --output=short-iso; fi"
    )
)
SERVER_REPORT_SCRIPT = """\
import json
import os
import re
import sys
from pathlib import Path
root = Path('/var/lib/watchsync/diagnostics')
def invalid_constant(value):
    raise ValueError('nonfinite JSON constant')
entries = []
for path in root.glob('*.json'):
    try:
        if path.is_symlink() or not path.is_file() or not re.fullmatch(r'[A-Za-z0-9_-]{1,64}\\.json', path.name):
            continue
        entries.append((path.stat().st_mtime, path.name, path))
    except OSError:
        continue
for mtime, name, path in sorted(entries):
    envelope = {'id': path.stem, 'mtime': mtime}
    raw = ''
    try:
        with os.fdopen(os.open(path, os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0)), 'rb') as stream:
            data = stream.read(256 * 1024 + 1)
        raw = data[:256 * 1024].decode('utf-8', 'replace')
        if len(data) > 256 * 1024:
            raise ValueError('report exceeds 256 KiB; raw truncated')
        report = json.loads(raw, parse_constant=invalid_constant)
        if not isinstance(report, dict):
            raise ValueError('report is not an object')
        envelope['report'] = report
    except (OSError, ValueError, RecursionError) as error:
        envelope['parse_error'] = type(error).__name__ + ': ' + str(error)
        envelope['raw'] = raw
    sys.stdout.write(json.dumps(envelope, ensure_ascii=False, separators=(',', ':')) + '\\n')
"""
SERVER_REPORT_COMMAND = "python3 -c " + shlex.quote(SERVER_REPORT_SCRIPT)

# Строки, которыми скрипты сообщают результат.
ADDRESS_MARK = "MDA-SERVER-ADDRESS"
FINGERPRINT_MARK = "MDA-SERVER-FINGERPRINT"
REMOVED_MARK = "MDA-SERVER-REMOVED"
ROOM_MARK = "MDA-SERVER-ROOM"


class InstallError(Exception):
    """Отказ с текстом, готовым к показу человеку."""


class UntrustedHostKeyError(InstallError):
    """SSH показал ключ, который человек ещё явно не подтвердил."""

    def __init__(self, host: str, fingerprint: str, previous: str = "") -> None:
        self.host = host
        self.fingerprint = fingerprint
        self.previous = previous
        if previous:
            message = (
                f"Ключ сервера {host} изменился. Было {previous}, стало "
                f"{fingerprint}. Пароль отправлен не будет без подтверждения."
            )
        else:
            message = (
                f"Сервер {host} подключается впервые. Сверьте его SSH-ключ "
                f"{fingerprint} у провайдера; пароль пока не отправлен."
            )
        super().__init__(message)


# Умолчания SSH: пользователь и порт. Три окна подставляли «root» и 22 сами.
DEFAULT_SSH_USER = "root"
DEFAULT_SSH_PORT = 22


@dataclass(frozen=True, slots=True)
class Target:
    """Куда ставим. Пароля здесь нет намеренно — он не хранится нигде."""

    host: str
    user: str = DEFAULT_SSH_USER
    port: int = DEFAULT_SSH_PORT


@dataclass(frozen=True, slots=True)
class Installed:
    """Что получилось: адрес для приложения и отпечаток сертификата."""

    address: str
    fingerprint: str


def key_fingerprint(key: Any) -> str:
    """Отпечаток ключа хоста в том же виде, что показывает ssh."""
    digest = hashlib.sha256(key.asbytes()).digest()
    return "SHA256:" + base64.b64encode(digest).decode("ascii").rstrip("=")


class KnownHosts:
    """Ключи серверов, которые мы уже видели.

    Смысл не в удобстве, а в защите: первое подключение запоминает ключ, а
    все следующие сверяются с ним. Сменившийся ключ означает либо
    переустановку машины, либо чужого посередине — и во втором случае цена
    ошибки root-пароль, поэтому решает человек, а не приложение.
    """

    def __init__(self, path: Path | None = None) -> None:
        self._path = path or (paths.app_data_dir() / "известные_серверы.json")
        self._keys: dict[str, str] = {}
        self._load_error = ""
        self._load()

    def _load(self) -> None:
        try:
            raw = json.loads(state_file.read_text(self._path))
        except FileNotFoundError:
            return
        except (OSError, ValueError) as exc:
            self._load_error = str(exc)
            return
        if not isinstance(raw, dict) or not all(
            isinstance(host, str) and host and isinstance(value, str) and value
            for host, value in raw.items()
        ):
            self._load_error = "неверный формат файла"
            return
        self._keys = dict(raw)

    def _ensure_usable(self) -> None:
        if self._load_error:
            raise InstallError(
                "Файл доверенных SSH-ключей повреждён или недоступен. "
                "Пароль не отправлен. Удалите файл «известные_серверы.json» "
                "в папке данных MDA и подтвердите ключ сервера заново."
            )

    def remembered(self, host: str) -> str:
        self._ensure_usable()
        return self._keys.get(host, "")

    def remember(self, host: str, fingerprint: str) -> None:
        self._ensure_usable()
        previous = self._keys.get(host)
        self._keys[host] = fingerprint
        try:
            self._save()
        except InstallError:
            if previous is None:
                self._keys.pop(host, None)
            else:
                self._keys[host] = previous
            raise

    def forget(self, host: str) -> None:
        """Забыть ключ — например, машину переустановили начисто."""
        self._ensure_usable()
        previous = self._keys.pop(host, None)
        if previous is None:
            return
        try:
            self._save()
        except InstallError:
            self._keys[host] = previous
            raise

    def _save(self) -> None:
        temporary = self._path.with_name(f".{self._path.name}.mda-part")
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            temporary.unlink(missing_ok=True)
            with temporary.open("w", encoding="utf-8") as target:
                json.dump(self._keys, target, ensure_ascii=False, indent=1)
                target.flush()
                os.fsync(target.fileno())
            state_file.replace(temporary, self._path)
        except OSError as exc:
            with contextlib.suppress(OSError):
                temporary.unlink(missing_ok=True)
            raise InstallError(
                "Не удалось безопасно сохранить доверенный SSH-ключ. "
                "Пароль не будет отправлен."
            ) from exc


def server_files(sources: Path) -> list[tuple[Path, str]]:
    """Что залить на сервер: (файл на диске, путь относительно каталога).

    Берётся не всё подряд: тесты, окружение и кеш Python на чужой машине
    не нужны, а весят больше самого сервера.
    """
    wanted: list[tuple[Path, str]] = []
    for folder in ("app", "deploy"):
        base = sources / folder
        for item in sorted(base.rglob("*")):
            if not item.is_file() or "__pycache__" in item.parts:
                continue
            wanted.append((item, item.relative_to(sources).as_posix()))
    requirements = sources / "requirements.txt"
    if requirements.is_file():
        wanted.append((requirements, "requirements.txt"))
    return wanted


def removal_files(sources: Path) -> list[tuple[Path, str]]:
    """Что залить для снятия: один скрипт. Остального на машине не нужно."""
    script = sources / "deploy" / "uninstall.sh"
    return [(script, "deploy/uninstall.sh")] if script.is_file() else []


def settings_files(sources: Path) -> list[tuple[Path, str]]:
    """Что залить ради настройки: один скрипт.

    Настройка — это одна строка в файле службы и перезапуск. Гонять ради
    неё всю установку с pip и сертификатом значило бы минуты ожидания и
    остановленный на это время просмотр.
    """
    script = sources / "deploy" / "configure.sh"
    return [(script, "deploy/configure.sh")] if script.is_file() else []


def parse_room(output: str) -> int:
    """Новый предел на комнату в байтах — из вывода скрипта.

    Скрипт печатает метку последней строкой и только после того, как сам
    убедился: служба поднялась и работает именно с этим числом. Нулевого
    кода возврата мало — он говорит лишь о том, что скрипт закончился.
    """
    for line in output.splitlines():
        cleaned = line.strip()
        if cleaned.startswith(ROOM_MARK):
            tail = cleaned[len(ROOM_MARK):].strip()
            try:
                return int(tail)
            except ValueError:
                break
    raise InstallError(
        "Размер комнаты изменить не удалось: сервер не подтвердил новый предел. "
        "Похоже, на машине стоит сервер прежней версии — переустановите его."
    )


def parse_result(output: str) -> Installed:
    """Вытащить адрес и отпечаток из вывода установщика."""
    address = fingerprint = ""
    for line in output.splitlines():
        cleaned = line.strip()
        if cleaned.startswith(ADDRESS_MARK):
            address = cleaned[len(ADDRESS_MARK):].strip()
        elif cleaned.startswith(FINGERPRINT_MARK):
            fingerprint = cleaned[len(FINGERPRINT_MARK):].strip()
    if not address or not fingerprint:
        raise InstallError(
            "Установка прошла, но сервер не назвал свой адрес и отпечаток. "
            "Похоже, на машине остался установщик прежней версии."
        )
    return Installed(address=address, fingerprint=fingerprint)


def parse_removal(output: str) -> None:
    """Убедиться, что снятие дошло до конца.

    Нулевой код возврата говорит только о том, что скрипт закончился.
    Метку он печатает последней строкой — уже после того, как сам сверил,
    что на машине ничего нашего не осталось. Один раз этот же скрипт уже
    отчитался «снято», оставив службу в памяти: на слово ему больше не
    верим.
    """
    if REMOVED_MARK not in output:
        raise InstallError(
            "Сервер снять не удалось: скрипт закончил работу, но не отчитался. "
            "Загляните на машину — часть файлов могла остаться."
        )


def system_name(os_release: str) -> str:
    """Название системы из /etc/os-release."""
    for line in os_release.splitlines():
        if line.startswith("ID="):
            return line[3:].strip().strip('"').lower()
    return ""


def busy_ports(listing: str) -> set[int]:
    """Порты, которые на машине уже кто-то слушает. Разбор вывода ``ss -ltn``.

    Чужой порт на VPS — не редкость: 8443 занимают VPN, панели управления
    и прочее, поставленное до нас. Узнать об этом нужно **до** установки,
    иначе служба не поднимется уже после неё, и человек увидит невнятный
    отказ вместо занятого порта.
    """
    taken: set[int] = set()
    for line in listing.splitlines():
        parts = line.split()
        if len(parts) < 4 or parts[0] != "LISTEN":
            continue
        _address, _colon, port = parts[3].rpartition(":")
        if port.isdigit():
            taken.add(int(port))
    return taken


def installed_port(unit: str) -> int:
    """Порт уже стоящего сервера — из файла его службы. Ноль — не стоит."""
    for line in unit.splitlines():
        if line.startswith("Environment="):
            try:
                assignments = shlex.split(line.partition("=")[2])
            except ValueError:
                continue
            value = next((part.partition("=")[2] for part in assignments
                          if part.startswith("WATCHSYNC_PORT=")), "")
            if value.isdigit():
                return int(value)
    return 0


def pick_port(preferred: int, busy: set[int], mine: int = 0) -> int:
    """Порт для сервера: занятый чужим не берём никогда.

    Человек, назвавший порт сам, получает отказ, а не тихую замену: он
    выбирал его зачем-то — может, именно этот открыт у провайдера. Кто
    порт не называл, получает первый свободный.

    Свой же сервер занятым не считается: переустановка обязана оставить
    адрес прежним, иначе розданные друзьям ссылки перестанут работать.
    """
    if preferred:
        if preferred in busy and preferred != mine:
            raise InstallError(
                f"Порт {preferred} на этой машине занят другой программой. "
                f"Освободите его или оставьте поле пустым — подберу свободный."
            )
        return preferred
    if mine:
        return mine
    for candidate in PORT_LADDER:
        if candidate not in busy:
            return candidate
    raise InstallError(
        "Свободного порта не нашлось: заняты все, которые приложение умеет "
        "выбирать. Укажите порт сами."
    )


def as_user(user: str, command: str) -> str:
    """Права root: у самого root они уже есть, остальным — через sudo."""
    if user == "root":
        return command
    # `-S` читает пароль со stdin, `-p ''` убирает приглашение: иначе оно
    # уедет в журнал установки и человек решит, что что-то спрашивают.
    return f"sudo -S -p '' {command}"


def _staged_script(staging: str, script: str) -> str:
    if not _STAGING_PATH.fullmatch(staging):
        raise InstallError("Не удалось создать защищённый каталог установки.")
    return posixpath.join(staging, "deploy", script)


def install_command(user: str, port: int, address: str, room_mb: int, *, staging: str) -> str:
    """Команда установки. Не root — через sudo, пароль придёт в stdin.

    ``room_mb`` — размер комнаты в мегабайтах: столько занимает один
    ролик. Ноль означает «без ограничения», и тогда потолок считает сам
    сервер по свободному месту. Размер уходит всегда: человек видит его в
    поле перед установкой, и молчаливого «оставлю как было» между тем, что
    он видит, и тем, что окажется на машине, быть не должно.
    """
    script = _staged_script(staging, "install.sh")
    # Минимум комнаты уходит вместе с размером: порог один — protocol.MIN_ROOM_MB,
    # скрипт его не знает сам.
    return as_user(user, (
        f"bash {shlex.quote(script)} --standalone "
        f"{shlex.quote(str(port))} {shlex.quote(address)} "
        f"{shlex.quote(str(max(0, int(room_mb))))} {protocol.MIN_ROOM_MB}"
    ))


def configure_command(user: str, room_mb: int, *, staging: str) -> str:
    """Команда настройки: размер комнаты. Ноль — без ограничения."""
    script = _staged_script(staging, "configure.sh")
    return as_user(user, (
        f"bash {shlex.quote(script)} {shlex.quote(str(max(0, int(room_mb))))} "
        f"{protocol.MIN_ROOM_MB}"
    ))


def remove_command(user: str, *, staging: str) -> str:
    """Команда снятия. Тот же скрипт, что едет в комплекте приложения."""
    script = _staged_script(staging, "uninstall.sh")
    return as_user(user, f"bash {shlex.quote(script)}")


class _ProgressChannel:
    """Observe partial window writes, not just SFTP's completed 32KiB chunks."""

    def __init__(
        self, channel: Any, activity: Callable[[], None], response: Callable[[], None],
    ) -> None:
        self._channel = channel
        self._activity = activity
        self._response = response
        self._sent = 0
        self._initial_window = getattr(channel, "out_window_size", None)
        self._consumed = 0

    def __getattr__(self, name: str) -> Any:
        return getattr(self._channel, name)

    def send(self, data: bytes) -> int:
        sent = self._channel.send(data)
        if sent:
            self._sent += sent
            self._activity()
        return sent

    def recv(self, count: int) -> bytes:
        data = self._channel.recv(count)
        if data:
            self._response()
            self._activity()
        return data

    def window_progress(self) -> bool:
        # Paramiko Channel's send credit is reduced on send and replenished
        # by SSH WINDOW_ADJUST when the peer actually consumes channel data.
        # Bound consumption by our sent bytes; unrelated credit cannot keep
        # a silent request alive forever.
        window = getattr(self._channel, "out_window_size", None)
        if not isinstance(window, int) or not isinstance(self._initial_window, int):
            return False
        consumed = min(self._sent, max(0, window - self._initial_window + self._sent))
        if consumed <= self._consumed:
            return False
        self._consumed = consumed
        return True


class Remote:
    """Работа на чужой машине по SSH: подключение, файлы, команды.

    Общее для установки и снятия. Знание про сам сервер комнат живёт в
    наследниках — здесь только дорога до машины.
    """

    def __init__(
        self,
        target: Target,
        *,
        sources: Path | None = None,
        known_hosts: KnownHosts | None = None,
        say: Callable[[str], None] | None = None,
    ) -> None:
        self._target = target
        self._sources = sources or paths.server_sources()
        self._known = known_hosts or KnownHosts()
        self._say = say or (lambda _line: None)
        self._cancelled = threading.Event()
        self._io_lock = threading.Lock()
        self._connection: Any = None
        self._channel: Any = None
        self._sftp_deadline = 0.0
        self._sftp_phase_deadline = 0.0
        self._sftp_sent = 0
        self._progress_channel: _ProgressChannel | None = None
        self._awaiting_sftp_reply = False
        self._sftp_expired = threading.Event()

    def cancel(self) -> None:
        """Only request cancellation on the GUI thread; close runs elsewhere."""
        self._cancelled.set()

    def _check_active(self) -> None:
        if self._cancelled.is_set():
            raise InstallError("Действие с сервером отменено.")
        with self._io_lock:
            now = time.monotonic()
            expired = any(deadline and now >= deadline for deadline in (
                self._sftp_deadline, self._sftp_phase_deadline,
            ))
        if expired or self._sftp_expired.is_set():
            self._sftp_expired.set()
            raise InstallError("Сервер не отвечает при передаче файлов. Проверьте сеть и повторите позже.")

    def _sftp_activity(self) -> None:
        self._check_active()
        with self._io_lock:
            self._sftp_deadline = time.monotonic() + SFTP_IDLE_TIMEOUT_SEC

    def _sftp_progress(self, sent: int, _total: int) -> None:
        self._check_active()
        if sent > self._sftp_sent:
            self._sftp_sent = sent
            self._sftp_activity()

    def _sftp_reply_started(self) -> None:
        with self._io_lock:
            if self._awaiting_sftp_reply and not self._sftp_phase_deadline:
                self._sftp_phase_deadline = time.monotonic() + SFTP_IDLE_TIMEOUT_SEC

    @contextlib.contextmanager
    def _sftp_answer(self, *, after_drain: bool = False) -> Iterator[None]:
        """Small protocol replies need a total bound despite byte trickle."""
        self._sftp_activity()
        with self._io_lock:
            previous = self._sftp_phase_deadline
            awaiting = self._awaiting_sftp_reply
            deadline = time.monotonic() + SFTP_IDLE_TIMEOUT_SEC
            self._awaiting_sftp_reply = after_drain
            self._sftp_phase_deadline = (
                previous if after_drain else min(previous, deadline) if previous else deadline
            )
        try:
            yield
            self._check_active()
        except TimeoutError as error:
            raise InstallError("Сервер не отвечает при передаче файлов. Повторите позже.") from error
        finally:
            with self._io_lock:
                self._sftp_phase_deadline = previous
                self._awaiting_sftp_reply = awaiting

    def _watch_io(self, done: threading.Event) -> None:
        while not done.wait(0.1):
            with self._io_lock:
                now = time.monotonic()
                if (self._progress_channel is not None
                        and self._progress_channel.window_progress()):
                    self._sftp_deadline = now + SFTP_IDLE_TIMEOUT_SEC
                expired = any(deadline and now >= deadline for deadline in (
                    self._sftp_deadline, self._sftp_phase_deadline,
                ))
                target = self._connection if self._connection is not None else self._channel
            if expired:
                self._sftp_expired.set()
            if (expired or self._cancelled.is_set()) and target is not None:
                # Paramiko subsystem requests wait for an event independently
                # of Channel.settimeout(). Closing the owner wakes that wait.
                with contextlib.suppress(Exception):
                    target.close()
                # connect() may not have adopted its Transport yet. Keep
                # cancellation asserted until the session actually exits.

    def _tell(self, line: str) -> None:
        """Шаг работы: и в окно, и в журнал.

        Окно с ходом установки закрывается вместе с последней строкой, а
        вопрос «что там было?» возникает уже после. В журнале строки
        остаются. Пароля в них нет: их печатает скрипт на той стороне, а
        он пароля не знает.
        """
        log.info("VPS: %s", line)
        self._say(line)

    def connect(self, password: str) -> Any:
        import paramiko

        self._tell(f"Подключаюсь к {self._target.host}")
        client = paramiko.SSHClient()
        # Ключ хоста — самая важная строка из всех: по ней человек
        # решает, та ли это машина. В журнале она обязана остаться.
        connected = False
        try:
            with self._io_lock:
                self._connection = client
            self._check_active()
            client.set_missing_host_key_policy(_HostKeyPolicy(self._known, self._tell))
            client.connect(
                hostname=self._target.host,
                port=self._target.port,
                username=self._target.user,
                password=password,
                allow_agent=False,
                look_for_keys=False,
                timeout=COMMAND_TIMEOUT_SEC,
                banner_timeout=COMMAND_TIMEOUT_SEC,
                auth_timeout=COMMAND_TIMEOUT_SEC,
                channel_timeout=COMMAND_TIMEOUT_SEC,
            )
            self._check_active()
            self._tell("Подключение установлено")
            connected = True
        except paramiko.AuthenticationException as exc:
            raise InstallError(
                "Не подошли имя пользователя или пароль."
            ) from exc
        except InstallError:
            raise
        except Exception as exc:
            self._check_active()
            raise InstallError(
                f"Не удалось подключиться к {self._target.host}: "
                f"проверьте адрес, порт и что SSH на машине включён."
            ) from exc
        finally:
            if not connected:
                with contextlib.suppress(Exception):
                    client.close()
                with self._io_lock:
                    if self._connection is client:
                        self._connection = None
        return client

    def _upload(self, client: Any, files: list[tuple[Path, str]]) -> str:
        if not files:
            raise InstallError(
                "В комплекте приложения нет исходников сервера — переустановите приложение."
            )

        created = self.run_command(
            client, f"umask 077; id -u && mktemp -d -- {shlex.quote(UPLOAD_TEMPLATE)}",
        ).splitlines()
        if (len(created) != 2 or not created[0].isdigit()
                or not _STAGING_PATH.fullmatch(created[1])):
            raise InstallError("Сервер не создал защищённый каталог установки.")
        uid, staging = int(created[0]), created[1]
        import paramiko

        sftp = channel = None
        uploaded = False
        try:
            self._sftp_activity()
            transport = client.get_transport()
            if transport is None:
                raise InstallError("Соединение с сервером закрыто.")
            owner = self

            class BoundedSFTP(paramiko.SFTPClient):
                def _read_packet(self):
                    # A pipelined operation may consume several complete
                    # WRITE statuses before its own reply. Bound each frame,
                    # allowing real window progress between complete frames.
                    with owner._sftp_answer(after_drain=True):
                        return super()._read_packet()

            with self._sftp_answer():
                channel = transport.open_session(timeout=min(COMMAND_TIMEOUT_SEC, SFTP_IDLE_TIMEOUT_SEC))
                with self._io_lock:
                    self._channel = channel
                self._check_active()
                # The owner watchdog accounts for WINDOW_ADJUST while a
                # final SFTP reply waits for the peer to drain queued data.
                # A separate recv timeout would ignore that real progress.
                channel.settimeout(None)
                channel.invoke_subsystem("sftp")
                self._progress_channel = _ProgressChannel(
                    channel, self._sftp_activity, self._sftp_reply_started,
                )
                sftp = BoundedSFTP(self._progress_channel)
            for source, relative in files:
                self._sftp_activity()
                if (not relative or relative.startswith("/") or "\\" in relative
                        or any(part in {"", ".", ".."} for part in relative.split("/"))):
                    raise InstallError("В комплекте есть небезопасный путь файла сервера.")
                remote = posixpath.join(staging, relative)
                self._make_dirs(sftp, posixpath.dirname(remote), staging=staging, uid=uid)
                self._sftp_activity()
                self._sftp_sent = 0
                sftp.put(str(source), remote, callback=self._sftp_progress)
                sftp.chmod(remote, 0o600)
            self._check_active()
            uploaded = True
        except Exception:
            self._check_active()
            raise
        finally:
            with contextlib.suppress(Exception):
                if sftp is not None:
                    sftp.close()
                elif channel is not None:
                    channel.close()
            with self._io_lock:
                self._sftp_deadline = 0.0
                self._sftp_phase_deadline = 0.0
                self._progress_channel = None
                self._channel = None
            if not uploaded:
                self._cleanup_staging(client, staging)
        self._tell(f"Загружено файлов: {len(files)}")
        return staging

    def _make_dirs(self, sftp: Any, remote: str, *, staging: str, uid: int) -> None:
        if remote != staging and not remote.startswith(staging + "/"):
            raise InstallError("Путь файла вышел за защищённый каталог установки.")
        path = staging
        suffix = remote[len(staging):].strip("/")
        directories = [staging]
        for part in suffix.split("/") if suffix else ():
            path = posixpath.join(path, part)
            directories.append(path)
        for path in directories:
            self._sftp_activity()
            try:
                entry = sftp.lstat(path)
            except FileNotFoundError:
                if path == staging:
                    raise InstallError("Защищённый каталог установки исчез.") from None
                self._sftp_activity()
                sftp.mkdir(path, mode=0o700)
                entry = sftp.lstat(path)
            if (not stat.S_ISDIR(entry.st_mode) or stat.S_IMODE(entry.st_mode) != 0o700
                    or entry.st_uid != uid):
                raise InstallError("Сервер вернул небезопасный каталог установки.")

    def _execute(
        self, client: Any, command: str, password: str, timeout: float, trouble: str
    ) -> str:
        """Запустить скрипт, показывая его вывод строка за строкой."""
        stdin, stdout, stderr = client.exec_command(command, timeout=timeout)
        errors = _StderrTail(stderr)
        if self._target.user != "root":
            stdin.write(password + "\n")
            stdin.flush()

        collected: list[str] = []
        minutes = max(1, round(timeout / 60))
        with _silence_is_refusal(stdout, f"{trouble} Сервер ничего не сообщал {minutes} мин."):
            for line in _follow(stdout):
                collected.append(line)
                if line.strip():
                    self._tell(line.rstrip())

        status = stdout.channel.recv_exit_status()
        if status != 0:
            tail = errors.tail(3)
            raise InstallError(
                f"{trouble} " + (" ".join(tail) if tail else f"Код {status}.")
            )
        return "".join(collected)

    def run_command(self, client: Any, command: str, *, allow_failure: bool = False) -> str:
        deadline = time.monotonic() + COMMAND_TIMEOUT_SEC
        _stdin, stdout, stderr = client.exec_command(command, timeout=COMMAND_TIMEOUT_SEC)
        _StderrTail(stderr)
        seconds = round(COMMAND_TIMEOUT_SEC)
        with _silence_is_refusal(stdout, f"Сервер не ответил на команду за {seconds} с."):
            output = "".join(_lines(stdout))
            # EOF does not imply SSH exit-status. Paramiko's blocking wait
            # has no timeout, so wait for its ready state under our deadline.
            while not stdout.channel.exit_status_ready():
                self._check_active()
                if time.monotonic() >= deadline:
                    stdout.channel.close()
                    raise InstallError("Сервер не подтвердил завершение подготовительной команды.")
                self._cancelled.wait(0.05)
            status = stdout.channel.recv_exit_status()
        if status != 0 and not allow_failure:
            raise InstallError(f"Сервер не выполнил подготовительную команду. Код {status}.")
        return output

    def _clean_up(self, client: Any, staging: str) -> None:
        _staged_script(staging, "install.sh")  # Validate before any remote deletion.
        self.run_command(client, f"rm -rf -- {shlex.quote(staging)}")

    def _cleanup_staging(self, client: Any, staging: str) -> None:
        try:
            self._clean_up(client, staging)
        except Exception as error:
            # A disconnected server cannot be cleaned synchronously. Keep the
            # original refusal, and never broaden cleanup to another directory.
            log.warning("Временный каталог установки не убран: %s", type(error).__name__)

    @contextlib.contextmanager
    def _session(self, password: str, client: Any | None) -> Iterator[Any]:
        """Соединение: своё — открыть и закрыть, чужое — оставить открытым.

        Одно правило на три сценария (поставить, снять, настроить): пока
        оно было переписано в каждом ``run()``, закрытие при отказе
        правилось бы в одном из трёх.
        """
        owned = client is None
        done = threading.Event()
        watcher = threading.Thread(target=self._watch_io, args=(done,), name="mda-ssh-io", daemon=True)
        watcher.start()
        connection = None
        try:
            self._check_active()
            connection = client if client is not None else self.connect(password)
            yield connection
        finally:
            done.set()
            if owned and connection is not None:
                with contextlib.suppress(Exception):
                    connection.close()
            watcher.join(1.0)
            with self._io_lock:
                self._connection = None

    def _run_script(
        self,
        client: Any,
        password: str,
        files: list[tuple[Path, str]],
        step: str,
        command: Callable[[str], str],
        timeout: float,
        trouble: str,
    ) -> str:
        """Залить скрипт, сказать человеку, запустить, убрать за собой.

        Порядок один на все три сценария. Только созданный этой операцией
        каталог является источником скриптов и целью уборки.
        """
        staging = self._upload(client, files)
        try:
            self._tell(step)
            return self._execute(client, command(staging), password, timeout, trouble)
        finally:
            self._cleanup_staging(client, staging)


class VpsInstall(Remote):
    """Одна установка: подключились, залили, запустили, прочли результат."""

    def __init__(
        self,
        target: Target,
        *,
        sources: Path | None = None,
        port: int = AUTO_PORT,
        room_mb: int = DEFAULT_ROOM_MB,
        known_hosts: KnownHosts | None = None,
        say: Callable[[str], None] | None = None,
    ) -> None:
        super().__init__(target, sources=sources, known_hosts=known_hosts, say=say)
        self._port = port
        # Размер комнаты в мегабайтах. Ноль — без ограничения.
        self._room_mb = room_mb

    def run(self, password: str, client: Any | None = None) -> Installed:
        """Поставить сервер. Пароль нигде не сохраняется."""
        with self._session(password, client) as connection:
            self._check_system(connection)
            port = self._choose_port(connection)
            output = self._run_script(
                connection, password, server_files(self._sources),
                "Ставлю сервер — это займёт пару минут",
                lambda staging: install_command(
                    self._target.user, port, self._target.host, self._room_mb, staging=staging,
                ),
                INSTALL_TIMEOUT_SEC, "Установка не удалась.",
            )
        return parse_result(output)

    def _check_system(self, client: Any) -> None:
        release = self.run_command(client, "cat /etc/os-release")
        name = system_name(release)
        if name not in SUPPORTED_SYSTEMS:
            raise InstallError(
                f"Система «{name or 'неизвестная'}» пока не поддерживается: "
                f"установщик рассчитан на Ubuntu и Debian."
            )
        self._tell(f"Система: {name}")

    def _choose_port(self, client: Any) -> int:
        """Порт, который на этой машине действительно свободен."""
        busy = busy_ports(self.run_command(client, "ss -ltn"))
        mine = installed_port(
            self.run_command(client, f"cat {shlex.quote(UNIT_PATH)} 2>/dev/null", allow_failure=True)
        )
        if not busy:
            # `ss` есть в каждом Ubuntu и Debian. Если он всё же промолчал,
            # честнее сказать об этом, чем делать вид, что порт проверен.
            self._tell("Занятые порты узнать не вышло — беру как есть")

        port = pick_port(self._port, busy, mine)
        if mine and port == mine:
            self._tell(f"Сервер здесь уже стоит, порт {port} — оставляю прежний")
        elif not self._port and port != PORT_LADDER[0]:
            self._tell(f"Порт {PORT_LADDER[0]} занят, беру {port}")
        else:
            self._tell(f"Порт: {port}")
        return port

class VpsRemove(Remote):
    """Снятие сервера: тем же скриптом из комплекта, что и ставили.

    Снимается всё, включая сертификат: он и есть то, чему доверяет
    приложение, и оставлять его ключ на машине, с которой сервер снят,
    незачем. Розданные друзьям ссылки после этого работать перестают —
    новая установка выпишет новый сертификат и новую ссылку.
    """

    def run(self, password: str, client: Any | None = None) -> None:
        """Снять сервер. Пароль спрашивается заново: мы его не храним."""
        with self._session(password, client) as connection:
            output = self._run_script(
                connection, password, removal_files(self._sources), "Снимаю сервер",
                lambda staging: remove_command(self._target.user, staging=staging), REMOVE_TIMEOUT_SEC,
                "Снять сервер не удалось.",
            )
        parse_removal(output)


class VpsConfigure(Remote):
    """Настройка уже поставленного сервера: размер комнаты.

    Идёт тем же путём, что установка и снятие, — по SSH со скриптом из
    комплекта. Пароль спрашивается заново: мы его не храним.
    """

    def __init__(
        self,
        target: Target,
        *,
        room_mb: int,
        sources: Path | None = None,
        known_hosts: KnownHosts | None = None,
        say: Callable[[str], None] | None = None,
    ) -> None:
        super().__init__(target, sources=sources, known_hosts=known_hosts, say=say)
        self._room_mb = room_mb

    def run(self, password: str, client: Any | None = None) -> int:
        """Задать размер комнаты. Возвращает новый предел в байтах."""
        with self._session(password, client) as connection:
            output = self._run_script(
                connection, password, settings_files(self._sources), "Меняю размер комнаты",
                lambda staging: configure_command(self._target.user, self._room_mb, staging=staging),
                CONFIGURE_TIMEOUT_SEC,
                "Настроить сервер не удалось.",
            )
        return parse_room(output)


class VpsLogs(Remote):
    """Скачать журнал службы и отдельные пользовательские отчёты."""

    def run(self, password: str, destination: Path, client: Any | None = None) -> Path:
        if not password:
            raise InstallError(PASSWORD_REQUIRED)
        with self._session(password, client) as connection:
            self._tell("Получаю журнал службы watchsync")
            journal = self._read_export(
                connection, password, SERVER_LOG_COMMAND, MAX_SERVER_LOG_BYTES,
                "Журнал сервера больше 5 МиБ — уменьшите период выгрузки.",
                "Не удалось получить журнал сервера",
            )
            self._tell("Получаю пользовательские отчёты сервера")
            reports = self._read_export(
                connection, password, SERVER_REPORT_COMMAND, MAX_SERVER_REPORT_BYTES,
                "Пользовательские отчёты больше 33 МиБ.",
                "Не удалось получить пользовательские отчёты",
            )

        from mediadl.services.diagnostic_export import ExportRecoveryError, write_export

        try:
            write_export(destination, journal.decode("utf-8", "replace"),
                         reports.decode("utf-8", "replace"), password, MAX_SERVER_EXPORT_BYTES)
        except (ValueError, ExportRecoveryError) as exc:
            raise InstallError(str(exc)) from exc
        self._tell("Журнал сервера сохранён отдельно от журналов приложения")
        return destination

    def _read_export(
        self, connection: Any, password: str, command: str, limit: int,
        too_large: str, failed: str,
    ) -> bytes:
        if self._target.user != "root":
            command = f"sudo -S -p '' {command}"
        # Один поток не даёт удалённому stderr заполнить буфер. Его текст
        # никогда не выводим: он может содержать присланный пароль.
        stdin, stdout, _stderr = connection.exec_command(
            command + " 2>&1", timeout=LOG_TIMEOUT_SEC,
        )
        if self._target.user != "root":
            stdin.write(password + "\n")
            stdin.flush()
        data = stdout.read(limit + 1)
        if len(data) > limit:
            stdout.channel.close()
            raise InstallError(too_large)
        status = stdout.channel.recv_exit_status()
        if status != 0:
            raise InstallError(f"{failed} (код {status}). Проверьте права доступа.")
        return data


def _follow(stream: Any) -> Iterator[str]:
    """Строки потока по мере появления — для скрипта, который идёт минуты.

    `read()` у paramiko без размера ждёт конца потока: человек, отдавший
    root-пароль, минуты видел одну строку «Ставлю сервер», а потом весь
    журнал разом. Заглушка отдавала строки мгновенно, и проверка «строка
    за строкой» на ней не падала.
    """
    while True:
        line = stream.readline()
        if not line:
            return
        if isinstance(line, bytes):
            line = line.decode("utf-8", errors="replace")
        yield line


@contextlib.contextmanager
def _silence_is_refusal(stdout: Any, what: str) -> Iterator[None]:
    """Тишина канала дольше срока — понятный отказ вместо «timed out».

    `timeout` у exec_command — предел тишины канала, а не всей команды.
    Истёк — команда зависла или пропала сеть. Канал закрываем: так
    кончается и чтение stderr, которое иначе ждало бы конца команды.
    """
    try:
        yield
    except TimeoutError as exc:
        stdout.channel.close()
        raise InstallError(f"{what} Проверьте сеть и повторите позже.") from exc


class _StderrTail:
    """Вычитывать stderr удалённой команды параллельно с её stdout.

    Непрочитанный stderr занимает общее окно SSH-канала: многословный отказ
    скрипта останавливал удалённую команду, и stdout не доходил до конца.
    В памяти — только хвост: его хватает объяснению отказа.
    """

    CHUNK = 4096
    KEEP_BYTES = 16 * 1024
    # Строка отказа идёт человеку в окно: длиннее — обрезаем.
    LINE_LIMIT = 300
    # Предохранитель после выхода команды: конец stderr приходит вместе с
    # кодом возврата, ждём именно его, а не срок.
    WAIT_SECONDS = 5.0

    def __init__(self, stream: Any) -> None:
        self._data = b""
        self._lock = threading.Lock()
        self._thread = threading.Thread(target=self._read, args=(stream,), daemon=True)
        self._thread.start()

    def _read(self, stream: Any) -> None:
        while True:
            try:
                # paramiko `read(size)` оставляет полученное в своём буфере,
                # если срок истёк посередине: следующий вызов ничего не теряет.
                chunk = stream.read(self.CHUNK)
            except TimeoutError:
                # Срок канала — предел тишины stdout. У исправной команды
                # stderr молчит и дольше; о зависании скажет чтение stdout,
                # а закрытый канал вернёт здесь пустой блок.
                continue
            except Exception as exc:
                log.debug("stderr удалённой команды не дочитан: %s", type(exc).__name__)
                return
            if not chunk:
                return
            if isinstance(chunk, str):
                chunk = chunk.encode("utf-8")
            with self._lock:
                self._data = (self._data + chunk)[-self.KEEP_BYTES:]

    def tail(self, count: int) -> list[str]:
        self._thread.join(self.WAIT_SECONDS)
        with self._lock:
            text = self._data.decode("utf-8", errors="replace")
        return [
            line if len(line) <= self.LINE_LIMIT else line[:self.LINE_LIMIT] + "…"
            for line in text.strip().splitlines()[-count:]
        ]


def _lines(stream: Any) -> Iterable[str]:
    """Строки короткого ответа целиком — для команд, которые отвечают сразу."""
    data = stream.read()
    if isinstance(data, bytes):
        data = data.decode("utf-8", errors="replace")
    return data.splitlines(keepends=True)


class _HostKeyPolicy:
    """Пропустить лишь ключ, который человек уже явно подтвердил.

    Наследоваться от ``paramiko.MissingHostKeyPolicy`` не нужно: paramiko
    зовёт у политики единственный метод, а лишний импорт ради базового
    класса тащит библиотеку в модуль, который проверяется без неё.
    """

    def __init__(self, known: KnownHosts, say: Callable[[str], None]) -> None:
        self._known = known
        self._say = say

    def missing_host_key(self, _client: Any, hostname: str, key: Any) -> None:
        fingerprint = key_fingerprint(key)
        remembered = self._known.remembered(hostname)
        if not remembered:
            self._say(f"Ключ сервера: {fingerprint}")
            raise UntrustedHostKeyError(hostname, fingerprint)
        if remembered != fingerprint:
            raise UntrustedHostKeyError(hostname, fingerprint, remembered)


class VpsInstaller(QObject):
    """Установка и снятие в фоне: интерфейс не должен ждать чужой apt.

    Сюда добавлены только поток и сигналы — решения остаются в
    :class:`VpsInstall` и :class:`VpsRemove`, которые проверяются без Qt.
    """

    line = Signal(str)
    finished = Signal(str, str)     # адрес, отпечаток
    removed = Signal()
    # Байты — «qint64»: int в сигнале Qt 32-битный, предел больше двух
    # гигабайт в него не влезает.
    configured = Signal("qint64")  # type: ignore[arg-type]  # новый предел на комнату, в байтах
    logsReady = Signal(str)  # готовый файл в отдельном каталоге выгрузок
    ownerSnapshotReady = Signal(dict)
    failed = Signal(str)
    hostKeyConfirmationRequired = Signal(str, str, str)  # хост, новый, прежний
    busyChanged = Signal()
    _result = Signal(str, object)

    def __init__(self, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._pool = QThreadPool(self)
        self._pool.setMaxThreadCount(1)
        self._busy = False
        self._closing = False
        self._task: _Task | None = None
        self._pending_host_key: tuple[str, str] | None = None
        # QRunnable работает вне потока QObject. Все изменения busy и
        # финальные сигналы проходят через очередь событий владельца.
        self._result.connect(self._deliver_result, Qt.ConnectionType.QueuedConnection)

    @Property(bool, notify=busyChanged)
    def busy(self) -> bool:
        return self._busy

    @Property(str, constant=True)
    def defaultUser(self) -> str:
        return DEFAULT_SSH_USER

    @Property(int, constant=True)
    def defaultSshPort(self) -> int:
        return DEFAULT_SSH_PORT

    @Slot(str, str, str, int, int, int)
    def install(self, host: str, user: str, password: str,
                ssh_port: int = 22, server_port: int = AUTO_PORT,
                room_mb: int = DEFAULT_ROOM_MB) -> None:
        """Поставить сервер. Пароль не сохраняется и не уходит в журнал."""
        if self._busy:
            return
        self._start(
            _InstallTask(
                self, _target(host, user, ssh_port), password, server_port, room_mb
            )
        )

    @Slot(str, str, str, int, int)
    def configure(self, host: str, user: str, password: str,
                  ssh_port: int = 22, room_mb: int = DEFAULT_ROOM_MB) -> None:
        """Изменить размер комнаты у уже поставленного сервера."""
        if self._busy:
            return
        self._start(
            _ConfigureTask(self, _target(host, user, ssh_port), password, room_mb)
        )

    @Slot(str, str, str, int)
    def remove(self, host: str, user: str, password: str, ssh_port: int = 22) -> None:
        """Снять сервер с машины. Пароль спрашивается заново: мы его не храним."""
        if self._busy:
            return
        self._start(_RemoveTask(self, _target(host, user, ssh_port), password))

    @Slot(str, str, str, int)
    def downloadLogs(self, host: str, user: str, password: str, ssh_port: int = 22) -> None:
        """Выгрузить журнал собственного VPS в Downloads после ввода пароля."""
        if self._busy:
            return
        if not password:
            self.failed.emit(PASSWORD_REQUIRED)
            return
        downloads = QStandardPaths.writableLocation(
            QStandardPaths.StandardLocation.DownloadLocation
        )
        directory = (Path(downloads) if downloads else Path.home() / "Downloads") / "MDA server logs"
        stamp = datetime.now(UTC).strftime("%Y%m%d-%H%M%S")
        destination = directory / f"mda-server-{stamp}-{secrets.token_hex(3)}.txt"
        self._start(_LogsTask(self, _target(host, user, ssh_port), password, destination))

    @Slot(str, str, str, int)
    def inspectServer(self, host: str, user: str, password: str, ssh_port: int = 22) -> None:
        """Read one owner snapshot; reuse SSH trust and the serial operation owner."""
        if self._busy or self._closing:
            return
        if not password:
            self.failed.emit(PASSWORD_REQUIRED)
            return
        self._start(_OwnerTask(self, _target(host, user, ssh_port), password))

    def _start(self, task: _Task) -> None:
        if self._closing:
            task.cancel()
            return
        self._pending_host_key = None
        self._task = task
        self._busy = True
        self.busyChanged.emit()
        self._pool.start(task)

    def seal_shutdown(self) -> None:
        self._closing = True

    def shutdown(self) -> None:
        self.seal_shutdown()
        self._pending_host_key = None
        if self._task is not None:
            self._task.cancel()

    @Slot(str, object)
    def _deliver_result(self, kind: str, value: object) -> None:
        if self._closing:
            return
        # The accepted dialog owns its target until all terminal callbacks
        # commit their local effects. Publishing idle first permits reentrant
        # show(B) to replace A's fields before A's completion is consumed.
        try:
            if kind == "done":
                address, fingerprint = cast(tuple[str, str], value)
                self._done(address, fingerprint)
            elif kind == "gone":
                self._gone()
            elif kind == "set":
                self._set(cast(int, value))
            elif kind == "logs_ready":
                self._logs_ready(cast(Path, value))
            elif kind == "owner_snapshot":
                self.ownerSnapshotReady.emit(cast(dict[str, Any], value))
            elif kind == "untrusted":
                self._untrusted(cast(UntrustedHostKeyError, value))
            else:
                self._broke(cast(str, value))
        finally:
            # busyChanged may accept another operation: no old state writes
            # are allowed after this final ownership release.
            self._free()

    def _done(self, address: str, fingerprint: str) -> None:
        log.info("Сервер поставлен: %s", address)
        self.finished.emit(address, fingerprint)

    def _gone(self) -> None:
        log.info("Сервер снят с машины")
        self.removed.emit()

    def _set(self, room_bytes: int) -> None:
        log.info("Размер комнаты на сервере: %s байт", room_bytes)
        self.configured.emit(room_bytes)

    def _logs_ready(self, destination: Path) -> None:
        log.info("Журнал сервера выгружен")
        self.logsReady.emit(str(destination))

    def _broke(self, message: str) -> None:
        log.warning("Работа с VPS не удалась: %s", message)
        self.failed.emit(message)

    def _untrusted(self, error: UntrustedHostKeyError) -> None:
        log.warning("SSH-ключ %s ждёт подтверждения: %s", error.host, error.fingerprint)
        self._pending_host_key = (error.host, error.fingerprint)
        self.hostKeyConfirmationRequired.emit(
            error.host, error.fingerprint, error.previous
        )

    @Slot(str, str)
    def trustHostKey(self, host: str, fingerprint: str) -> None:
        """Сохранить только ключ из последнего показанного пользователю вопроса."""
        if self._busy or self._pending_host_key != (host, fingerprint):
            return
        try:
            KnownHosts().remember(host, fingerprint)
        except InstallError as error:
            self.failed.emit(str(error))
            return
        self._pending_host_key = None
        self.line.emit(
            "SSH-ключ подтверждён. Введите пароль ещё раз и повторите действие."
        )

    def _free(self) -> None:
        self._task = None
        self._busy = False
        self.busyChanged.emit()


def _target(host: str, user: str, ssh_port: int) -> Target:
    return Target(host.strip(), user.strip() or DEFAULT_SSH_USER, ssh_port)


class _Task(QRunnable):
    """Одна работа на чужой машине. Пароль не переживает задачу."""

    trouble = "Не получилось"

    def __init__(self, owner: VpsInstaller, target: Target, password: str) -> None:
        super().__init__()
        self.setAutoDelete(True)
        self._owner = owner
        self._target = target
        self._password = password
        self._cancelled = threading.Event()
        self._remote_lock = threading.Lock()
        self._remote: Remote | None = None

    def cancel(self) -> None:
        self._cancelled.set()
        self._password = ""
        with self._remote_lock:
            if self._remote is not None:
                self._remote.cancel()

    def _adopt_remote(self, remote: Remote) -> None:
        with self._remote_lock:
            self._remote = remote
            if self._cancelled.is_set():
                remote.cancel()

    def _work(self, password: str) -> tuple[str, object]:
        raise NotImplementedError

    def run(self) -> None:
        try:
            if self._cancelled.is_set():
                return
            kind, value = self._work(self._password)
        except UntrustedHostKeyError as error:
            kind, value = "untrusted", error
        except InstallError as error:
            kind, value = "broke", str(error)
        except Exception as error:
            log.exception("Работа с чужой машиной сорвалась")
            kind, value = "broke", f"{self.trouble}: {error}"
        finally:
            # Пароль не переживает задачу даже в памяти объекта.
            self._password = ""
            with self._remote_lock:
                self._remote = None
        if not self._cancelled.is_set():
            try:
                self._owner._result.emit(kind, value)
            except RuntimeError:
                log.debug("Результат SSH получен после закрытия интерфейса")


class _InstallTask(_Task):
    trouble = "Установка сорвалась"

    def __init__(self, owner: VpsInstaller, target: Target,
                 password: str, port: int, room_mb: int = DEFAULT_ROOM_MB) -> None:
        super().__init__(owner, target, password)
        self._port = port
        self._room_mb = room_mb

    def _work(self, password: str) -> tuple[str, object]:
        owner = self._owner
        install = VpsInstall(
            self._target, port=self._port, room_mb=self._room_mb,
            say=lambda text: owner.line.emit(text),
        )
        self._adopt_remote(install)
        result = install.run(password)
        return "done", (result.address, result.fingerprint)


class _ConfigureTask(_Task):
    trouble = "Настройка сорвалась"

    def __init__(self, owner: VpsInstaller, target: Target,
                 password: str, room_mb: int) -> None:
        super().__init__(owner, target, password)
        self._room_mb = room_mb

    def _work(self, password: str) -> tuple[str, object]:
        owner = self._owner
        setup = VpsConfigure(
            self._target, room_mb=self._room_mb,
            say=lambda text: owner.line.emit(text),
        )
        self._adopt_remote(setup)
        return "set", setup.run(password)


class _RemoveTask(_Task):
    trouble = "Снятие сорвалось"

    def _work(self, password: str) -> tuple[str, object]:
        owner = self._owner
        remove = VpsRemove(self._target, say=lambda text: owner.line.emit(text))
        self._adopt_remote(remove)
        remove.run(password)
        return "gone", None


class _LogsTask(_Task):
    trouble = "Выгрузка журнала сорвалась"

    def __init__(self, owner: VpsInstaller, target: Target,
                 password: str, destination: Path) -> None:
        super().__init__(owner, target, password)
        self._destination = destination

    def _work(self, password: str) -> tuple[str, object]:
        owner = self._owner
        logs = VpsLogs(self._target, say=lambda text: owner.line.emit(text))
        self._adopt_remote(logs)
        return "logs_ready", logs.run(password, self._destination)


class _OwnerTask(_Task):
    trouble = "Чтение состояния сервера не удалось"

    def _work(self, password: str) -> tuple[str, object]:
        from mediadl.services.server_owner import VpsOwnerSnapshot

        snapshot = VpsOwnerSnapshot(self._target, say=lambda text: self._owner.line.emit(text))
        self._adopt_remote(snapshot)
        try:
            return "owner_snapshot", snapshot.run(password)
        except InstallError:
            log.info('owner_snapshot {"schema":1,"outcome":"refused"}')
            raise
        except Exception as error:
            log.info('owner_snapshot {"schema":1,"outcome":"failed"}')
            raise InstallError("Не удалось прочитать состояние сервера. Проверьте SSH и повторите запрос.") from error
