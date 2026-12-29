"""One bounded, read-only owner snapshot through the existing trusted SSH owner."""

from __future__ import annotations

import hashlib
import json
import logging
import math
import shlex
import ssl
import time
import uuid
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any
from urllib.parse import urlsplit

from mediadl.core.owner_statistics import OWNER_FRACTIONAL as _FRACTIONAL
from mediadl.core.owner_statistics import OWNER_NUMBERS as _NUMBERS
from mediadl.core.owner_statistics import clean_owner_history as parse_owner_history
from mediadl.services.statistics import feature_event
from mediadl.services.vps_install import PASSWORD_REQUIRED, InstallError, Remote
from mediadl.utils.formatting import format_duration, format_size
from mediadl.utils.network import HttpTransfer
from mediadl.watch import protocol, servers

log = logging.getLogger(__name__)
SNAPSHOT_TIMEOUT_SECONDS = 15.0
MAX_SNAPSHOT_BYTES = 1024 * 1024

# Executed in memory: no uploaded file, changed service, or public admin route.
# Only aggregate numbers leave the machine; names, environment and paths do not.
OWNER_SCRIPT = r'''
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import time
import sqlite3
import hashlib
import ssl
from datetime import datetime, timezone
from pathlib import Path

started = time.monotonic()
debug_enabled = sys.argv[1:] == ['1']
properties = {}
try:
    names = 'LoadState,ActiveState,SubState,MainPID,NRestarts,ActiveEnterTimestampMonotonic,Environment'
    if debug_enabled:
        names += ',CPUUsageNSec,MemoryCurrent,MemoryMax,TasksCurrent,TasksMax,CPUQuotaPerSecUSec,ControlGroup'
    command = ['systemctl', 'show', 'watchsync.service', '--no-pager',
        '--property=' + names]
    result = subprocess.run(command, stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL, timeout=4, check=False)
    if result.returncode == 0 and len(result.stdout) <= 65536:
        properties = dict(line.split('=', 1) for line in
            result.stdout.decode('utf-8', 'replace').splitlines() if '=' in line)
except (OSError, subprocess.TimeoutExpired):
    pass

def integer(value):
    try:
        number = int(value)
        return number if 0 <= number < 2**63 - 1 else None
    except (ValueError, TypeError):
        return None

def interval(value):
    units = {'us': .000001, 'ms': .001, 's': 1, 'min': 60, 'h': 3600}
    value = str(value).replace('\u00b5', 'u').replace('\u03bc', 'u')
    parts = re.findall(r'(\d+(?:\.\d+)?)\s*(us|ms|min|s|h)', value)
    if not parts or re.sub(r'\d+(?:\.\d+)?\s*(?:us|ms|min|s|h)\s*', '', value):
        return None
    return sum(float(amount) * units[unit] for amount, unit in parts)

environment = {}
try:
    environment = dict(part.split('=', 1) for part in
        shlex.split(properties.get('Environment', '')) if '=' in part)
except ValueError:
    pass
# Docker's CLI supervisor is not the Python process. Inspect only the exact
# labelled container, without returning its environment or host configuration.
docker_uptime = None
if environment.get('MDA_DEPLOYMENT') == 'docker':
    for key in ('MainPID', 'CPUUsageNSec', 'MemoryCurrent', 'MemoryMax',
                'TasksCurrent', 'TasksMax', 'CPUQuotaPerSecUSec', 'ControlGroup'):
        properties.pop(key, None)
    try:
        template = '{{json .State}}\n{{json .HostConfig}}\n{{json .Id}}\n{{index .Config.Labels "xyz.mda.service"}}'
        result = subprocess.run(['docker', 'inspect', '--format', template, 'mda-watchsync'],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=4, check=False)
        if result.returncode or len(result.stdout) > 65536:
            raise ValueError('container unavailable')
        state_raw, limits_raw, identity_raw, label = result.stdout.decode().splitlines()
        state, limits, identity = json.loads(state_raw), json.loads(limits_raw), json.loads(identity_raw)
        if label != 'watchsync' or not re.fullmatch('[a-f0-9]{64}', identity):
            raise ValueError('container owner mismatch')
        running = state.get('Running') is True
        properties.update(ActiveState='active' if running else 'inactive',
            SubState='running' if running else 'dead', MainPID=str(state.get('Pid', 0)))
        if running:
            process = integer(state.get('Pid'))
            if not process:
                raise ValueError('missing container process')
            memberships = Path('/proc/%d/cgroup' % process).read_text().splitlines()
            group = next((line.rsplit(':', 1)[-1] for line in memberships
                if identity in line.rsplit(':', 1)[-1]), '')
            if not group:
                raise ValueError('container process ownership changed')
            properties['ControlGroup'] = group
            fields = Path('/proc/%d/stat' % process).read_text()
            fields = fields[fields.rfind(')') + 2:].split()
            docker_uptime = max(0, float(Path('/proc/uptime').read_text().split()[0])
                - int(fields[19]) / os.sysconf('SC_CLK_TCK'))
            # --init owns PID 1; identify its sole application child for CPU/RSS.
            children_path = Path('/proc/%d/task/%d/children' % (process, process))
            children = children_path.read_text().split()
            if len(children) == 1 and children[0].isdigit():
                properties['MainPID'] = children[0]
            if debug_enabled:
                root = Path('/sys/fs/cgroup') / group.lstrip('/')
                if root.is_dir():
                    properties['MemoryCurrent'] = (root / 'memory.current').read_text().strip()
                    properties['TasksCurrent'] = (root / 'pids.current').read_text().strip()
                    usage = dict(line.split() for line in (root / 'cpu.stat').read_text().splitlines())
                    properties['CPUUsageNSec'] = str(int(usage['usage_usec']) * 1000)
        memory, tasks, nanos = limits.get('Memory'), limits.get('PidsLimit'), limits.get('NanoCpus')
        properties['MemoryMax'] = str(memory) if integer(memory) else 'infinity'
        properties['TasksMax'] = str(tasks) if integer(tasks) else 'infinity'
        properties['CPUQuotaPerSecUSec'] = str(nanos / 1000000000) + 's' if integer(nanos) else 'infinity'
    except (OSError, ValueError, TypeError, KeyError, IndexError, subprocess.TimeoutExpired):
        properties.update(ActiveState='unknown', SubState='unknown')
        properties.pop('MainPID', None)
media_root = Path(environment.get('WATCHSYNC_UPLOAD_DIR', '/var/lib/watchsync/uploads'))
reports_root = Path(environment.get('WATCHSYNC_DIAGNOSTICS_DIR', '/var/lib/watchsync/diagnostics'))
analytics_path = Path(environment.get('WATCHSYNC_ANALYTICS_DB', '/var/lib/watchsync/analytics/analytics.sqlite3'))
public_base = environment.get('WATCHSYNC_PUBLIC_BASE', '').rstrip('/')
probe_fingerprint = ''
certificate_path = environment.get('WATCHSYNC_TLS_CERT', '')
if certificate_path:
    try:
        with Path(certificate_path).open() as stream:
            certificate = stream.read(65537)
        if len(certificate) > 65536:
            raise ValueError('certificate limit')
        probe_fingerprint = hashlib.sha256(ssl.PEM_cert_to_DER_cert(certificate)).hexdigest()
    except (OSError, ValueError):
        pass
properties.pop('Environment', None)
environment.clear()

# One shared work budget bounds even a large or concurrently changing tree.
scan_deadline = time.monotonic() + 2.0
remaining = 10000
def scan(root):
    global remaining
    counts = {'bytes': None, 'files': None, 'partial_bytes': None,
        'partial_files': None, 'incomplete': False}
    if not root.is_absolute() or root.is_symlink():
        counts['incomplete'] = True
        return counts
    try:
        if not root.is_dir():
            return counts
        stack = [(root, 0)]
        total = files = partial = partial_files = 0
        while stack:
            directory, depth = stack.pop()
            with os.scandir(directory) as entries:
                for entry in entries:
                    if remaining <= 0 or time.monotonic() >= scan_deadline:
                        counts['incomplete'] = True
                        stack.clear()
                        break
                    remaining -= 1
                    try:
                        if entry.is_symlink():
                            counts['incomplete'] = True
                        elif entry.is_dir(follow_symlinks=False):
                            if depth < 8:
                                stack.append((Path(entry.path), depth + 1))
                            else:
                                counts['incomplete'] = True
                        elif entry.is_file(follow_symlinks=False):
                            size = entry.stat(follow_symlinks=False).st_size
                            total += size
                            files += 1
                            if entry.name.endswith('.part'):
                                partial += size
                                partial_files += 1
                    except OSError:
                        counts['incomplete'] = True
        counts.update(bytes=total, files=files, partial_bytes=partial,
            partial_files=partial_files)
    except OSError:
        counts['incomplete'] = True
    return counts

media = scan(media_root)
diagnostics = scan(reports_root)
disk_total = disk_free = disk_used = None
try:
    disk_root = media_root
    while not disk_root.exists() and disk_root != disk_root.parent:
        disk_root = disk_root.parent
    if media_root.is_absolute():
        usage = shutil.disk_usage(disk_root)
        disk_total, disk_free, disk_used = usage.total, usage.free, usage.used
except OSError:
    pass

pid = integer(properties.get('MainPID'))
cpu_seconds = rss_bytes = None
if pid and debug_enabled:
    try:
        group = properties.get('ControlGroup', '')
        memberships = Path('/proc/%d/cgroup' % pid).read_text().splitlines()
        if not group or not any(line.rsplit(':', 1)[-1] == group for line in memberships):
            raise ValueError('process no longer belongs to the service')
        before = Path('/proc/%d/stat' % pid).read_text()
        fields = before[before.rfind(')') + 2:].split()
        cpu_seconds = (int(fields[11]) + int(fields[12])) / os.sysconf('SC_CLK_TCK')
        rss_bytes = int(Path('/proc/%d/statm' % pid).read_text().split()[1]) * os.sysconf('SC_PAGE_SIZE')
        after = Path('/proc/%d/stat' % pid).read_text()
        if fields[19] != after[after.rfind(')') + 2:].split()[19]:
            cpu_seconds = rss_bytes = None
    except (OSError, ValueError, IndexError):
        cpu_seconds = rss_bytes = None
uptime = None
entered = integer(properties.get('ActiveEnterTimestampMonotonic'))
if properties.get('ActiveState') == 'active' and entered:
    uptime = max(0, time.monotonic() - entered / 1000000)
if docker_uptime is not None:
    uptime = docker_uptime
quota = interval(properties.get('CPUQuotaPerSecUSec'))
analytics = {'schema': 1, 'available': False, 'reason': 'server_upgrade_required'}
if analytics_path.is_absolute() and analytics_path.is_file() and not analytics_path.is_symlink():
    try:
        sys.dont_write_bytecode = True
        sys.path.insert(0, '/opt/watchsync')
        from app.analytics import read_owner
        connection = sqlite3.connect(analytics_path.resolve().as_uri() + '?mode=ro', uri=True, timeout=2)
        connection.row_factory = sqlite3.Row
        try:
            analytics = read_owner(connection, 30)
        finally:
            connection.close()
    except (OSError, ValueError, sqlite3.Error, ImportError):
        analytics = {'schema': 1, 'available': False, 'reason': 'history_unavailable'}
payload = {
    'schema': 1, 'debug_enabled': debug_enabled,
    'captured_utc': datetime.now(timezone.utc).isoformat(timespec='seconds'),
    'load_state': properties.get('LoadState', 'unknown'),
    'active_state': properties.get('ActiveState', 'unknown'),
    'sub_state': properties.get('SubState', 'unknown'),
    'pid': pid, 'uptime_seconds': uptime,
    'restarts': integer(properties.get('NRestarts')),
    'process_cpu_seconds': cpu_seconds, 'process_rss_bytes': rss_bytes,
    'service_cpu_seconds': (integer(properties.get('CPUUsageNSec')) / 1000000000
        if integer(properties.get('CPUUsageNSec')) is not None else None),
    'service_memory_bytes': integer(properties.get('MemoryCurrent')),
    'memory_limit_bytes': integer(properties.get('MemoryMax')),
    'memory_unlimited': properties.get('MemoryMax') == 'infinity',
    'tasks': integer(properties.get('TasksCurrent')),
    'tasks_limit': integer(properties.get('TasksMax')),
    'tasks_unlimited': properties.get('TasksMax') == 'infinity',
    'cpu_quota_percent': quota * 100 if quota is not None else None,
    'cpu_unlimited': properties.get('CPUQuotaPerSecUSec') == 'infinity',
    'disk_total_bytes': disk_total, 'disk_free_bytes': disk_free, 'disk_used_bytes': disk_used,
    'media': media, 'diagnostics': diagnostics,
    'analytics': analytics,
    'public_probe': {'url': public_base + '/healthz' if public_base else '', 'fingerprint': probe_fingerprint},
    'elapsed_seconds': time.monotonic() - started,
}
print(json.dumps(payload, separators=(',', ':'), allow_nan=False))
'''

def parse_snapshot(raw: bytes) -> dict[str, Any]:
    """Accept bounded known fields only, never forward remote text to the UI."""
    if len(raw) > MAX_SNAPSHOT_BYTES:
        raise InstallError("Снимок состояния сервера превышает допустимый размер.")
    try:
        data = json.loads(raw)
    except (ValueError, UnicodeDecodeError, RecursionError) as error:
        raise InstallError("Сервер не вернул корректный снимок состояния.") from error
    if not isinstance(data, dict) or type(data.get("schema")) is not int or data["schema"] != 1:
        raise InstallError("Формат снимка состояния сервера не поддерживается.")
    snapshot: dict[str, Any] = {"schema": 1, "debug_enabled": data.get("debug_enabled") is True}
    for name in _NUMBERS:
        value = data.get(name)
        snapshot[name] = (
            value if (type(value) is int or (name in _FRACTIONAL and type(value) is float))
            and 0 <= value < 2**63 - 1
            and math.isfinite(value) else None
        )
    for name in ("memory_unlimited", "tasks_unlimited", "cpu_unlimited"):
        snapshot[name] = data.get(name) is True
    for name, allowed in {
        "load_state": {"loaded", "not-found", "error", "masked"},
        "active_state": {"active", "inactive", "failed", "activating", "deactivating", "reloading"},
        "sub_state": {"running", "dead", "failed", "exited", "auto-restart", "start", "stop"},
    }.items():
        value = data.get(name)
        snapshot[name] = value if isinstance(value, str) and value in allowed else "unknown"
    stamp = data.get("captured_utc")
    snapshot["captured_utc"] = (
        stamp if isinstance(stamp, str)
        and len(stamp) <= 32 and all(char in "0123456789-:T+.Z" for char in stamp) else ""
    )
    for name in ("media", "diagnostics"):
        category = data.get(name)
        category = category if isinstance(category, dict) else {}
        result: dict[str, Any] = {"incomplete": category.get("incomplete") is True}
        for field in ("bytes", "files", "partial_bytes", "partial_files"):
            value = category.get(field)
            result[field] = value if type(value) is int and 0 <= value < 2**63 - 1 else None
        snapshot[name] = result
    snapshot["analytics"] = parse_owner_history(data.get("analytics"))
    candidate = data.get("public_probe")
    if isinstance(candidate, dict):
        url = candidate.get("url")
        fingerprint = candidate.get("fingerprint")
        if isinstance(url, str) and len(url) <= 2048:
            parts = urlsplit(url)
            if parts.scheme in {"http", "https"} and parts.hostname and not parts.username and not parts.fragment and not parts.query:
                snapshot["public_probe"] = {"url": url, "fingerprint": servers.clean_fingerprint(fingerprint)}
    snapshot["rows"] = snapshot_rows(snapshot)
    return snapshot


def snapshot_rows(snapshot: dict[str, Any]) -> list[dict[str, Any]]:
    """Presentation uses the common size/time formatters and explicit unknowns."""
    rows: list[dict[str, Any]] = []

    def add(label: str, value: object, *, hint: str = "") -> None:
        rows.append({"label": label, "value": str(value) if value is not None else "Нет данных",
                     "known": value is not None, "hint": hint, "requiredLevel": "INFO"})

    def size(label: str, key: str, *, hint: str = "") -> None:
        value = snapshot.get(key)
        add(label, format_size(value) if value is not None else None, hint=hint)

    states = {"active": "Работает", "inactive": "Остановлена", "failed": "Ошибка",
              "activating": "Запускается", "deactivating": "Останавливается",
              "reloading": "Перечитывает настройки"}
    add("Служба watchsync", states.get(snapshot["active_state"]))
    if snapshot["load_state"] == "not-found":
        rows[-1].update(value="Служба не установлена", known=True)
    duration = snapshot.get("uptime_seconds")
    add("Время текущего запуска", format_duration(duration) if duration is not None else None)
    add("Перезапуски systemd", snapshot.get("restarts"), hint="Счётчик systemd, не история всех аварий")
    add("PID процесса", snapshot.get("pid") or None)
    resource_start = len(rows)
    cpu = snapshot.get("process_cpu_seconds")
    add("CPU процесса, накоплено", format_duration(cpu) if cpu is not None else None,
        hint="CPU-время текущего PID; процент нагрузки требует двух измерений")
    size("RSS процесса", "process_rss_bytes", hint="RSS не равна уникальной физической памяти")
    size("Память службы / cgroup", "service_memory_bytes")
    add("Лимит памяти", "Без ограничения" if snapshot["memory_unlimited"] else
        format_size(snapshot["memory_limit_bytes"]) if snapshot["memory_limit_bytes"] is not None else None)
    quota = snapshot.get("cpu_quota_percent")
    add("Лимит CPU", "Без ограничения" if snapshot["cpu_unlimited"] else
        f"{quota:g}% одного ядра" if quota is not None else None)
    tasks, limit = snapshot.get("tasks"), snapshot.get("tasks_limit")
    add("Задачи службы / лимит", f"{tasks} / {limit}" if tasks is not None and limit is not None
        else f"{tasks} / без ограничения" if tasks is not None and snapshot["tasks_unlimited"] else None)
    for row in rows[resource_start:]:
        row["requiredLevel"] = "DEBUG"
    if not snapshot["debug_enabled"]:
        for row in rows[resource_start:]:
            row.update(value="Нужен снимок при DEBUG", known=False,
                       hint="Выберите DEBUG в настройках и получите новый снимок")
    size("Диск: всего", "disk_total_bytes")
    size("Диск: занято", "disk_used_bytes", hint="Весь файловый раздел, включая другие службы")
    size("Диск: свободно", "disk_free_bytes", hint="Не равно квоте и доступному месту комнаты")
    for name, title in (("media", "Временные медиа"), ("diagnostics", "Отчёты диагностики")):
        category = snapshot[name]
        value = category.get("bytes")
        prefix = "Не менее " if category["incomplete"] else ""
        add(title, prefix + format_size(value) if value is not None else None,
            hint="Обход ограничен; часть файлов не учтена" if category["incomplete"] else "Размер файлов, без имён и содержимого")
        part = category.get("partial_bytes")
        add(title + ": .part", prefix + format_size(part) if part is not None else None)
        add(title + ": без .part", prefix + format_size(max(0, value - part))
            if value is not None and part is not None else None)
    history = snapshot.get("analytics", {})
    if history.get("available"):
        add("История службы", "Сохраняется между перезапусками",
            hint="Подтверждённые интервалы согласившихся клиентов; пропуски не равны нулю")
        viewer_ms, shared_ms = history.get("viewer_ms"), history.get("shared_ms")
        add("Обслужено зрительского времени", format_duration(viewer_ms / 1000) if viewer_ms is not None else None)
        add("Комнаты с совместным просмотром", history.get("rooms_with_shared_play"))
        add("Подтверждённое время вместе", format_duration(shared_ms / 1000) if shared_ms is not None else None)
        for row in history.get("metrics", []):
            if row["value"] is None:
                continue
            labels = {"rooms_created": "Создано комнат", "uploads_committed": "Принято публикаций",
                "upload_unique_bytes": "Принято уникальных байтов", "upload_transport_bytes": "Получено байтов транспорта",
                "cleanup_deleted_bytes": "Освобождено при очистке", "diagnostics_accepted": "Принято отчётов",
                "wait_person_seconds": "Человеко-секунды ожидания", "observation_gap_seconds": "Пропуски наблюдения, с"}
            if row["metric"] in labels:
                number = row["value"]
                add(labels[row["metric"]] + (" / " + row["label"] if row["label"] else ""),
                    format_size(number) if row["metric"].endswith("_bytes") else f"{number:g}")
            if row["metric"] in {"media_response_bytes", "http_response_bytes", "ws_response_bytes", "ws_request_bytes"}:
                title = {"media_response_bytes": "Выдано медиа", "http_response_bytes": "Выдано HTTP",
                    "ws_response_bytes": "Выдано WebSocket", "ws_request_bytes": "Получено WebSocket"}[row["metric"]]
                add(title + (" / " + row["label"] if row["label"] else ""), format_size(row["value"]),
                    hint="Байты тела приложения за период, без TLS/TCP заголовков")
            if row["metric"] in {"rss_bytes", "analytics_queue", "fds", "loop_lag_ms"} and row["maximum"] is not None:
                title = {"rss_bytes": "Пик памяти службы", "analytics_queue": "Пик очереди аналитики",
                    "fds": "Пик открытых файлов", "loop_lag_ms": "Пик задержки цикла, мс"}[row["metric"]]
                add(title, format_size(row["maximum"]) if row["metric"] == "rss_bytes" else f"{row['maximum']:g}",
                    hint="Наблюдения с интервалом около 5 секунд; пропуски учитываются отдельно")
        cost = history.get("cost", {})
        if cost.get("available") and cost.get("estimated_cost") is not None:
            add("Расчёт по тарифу", f"{cost['estimated_cost']:.2f} {cost['currency']}",
                hint="По заданному тарифу и измеренным байтам приложения; это не счёт провайдера")
    else:
        add("История службы", None, hint="Нужен сервер с поддержкой analytics/v1; текущий VPS не обновлялся")
    probe = snapshot.get("external_probe")
    if isinstance(probe, dict):
        add("Внешняя доступность", "Отвечает" if probe.get("outcome") == "success" else "Проба не удалась",
            hint="Одна независимая проба с этого компьютера; это не процент доступности за месяц")
    return rows


def external_probe(url: str, fingerprint: str, cancelled: Callable[[], bool]) -> dict[str, Any]:
    """A bounded probe from the owner's computer, separate from service ready."""
    began = time.monotonic()
    result: dict[str, Any] = {"schema": 1, "id": uuid.uuid4().hex,
        "captured_utc": datetime.now(UTC).isoformat(timespec="seconds"),
        "external": True, "outcome": "failed", "observation_seconds": 0,
        "continuous_availability": None}
    def verify(certificate: bytes) -> None:
        if fingerprint and not servers.certificate_trusted(certificate, fingerprint):
            raise OSError("owner probe certificate mismatch")
    context = ssl.create_default_context()
    if fingerprint:
        context.check_hostname = False
        context.verify_mode = ssl.CERT_NONE
    try:
        transfer = HttpTransfer(cancelled)
        with transfer.open_response(url, timeout=5, ssl_context=context,
                verify_peer=verify, redirects=False, use_proxy=False) as response:
            if response.status != 200:
                raise OSError("owner probe response status")
            # The health body may contain a public room list. Discard it after
            # checking the protocol and never copy it into owner analytics.
            raw = transfer.read_bytes(response, maximum=2 * 1024 * 1024)
            data = json.loads(raw)
            if (not isinstance(data, dict) or data.get("status") != "ok"
                    or data.get("version") != protocol.PROTOCOL_VERSION):
                raise ValueError("owner probe protocol")
            result["outcome"] = "success"
    except InterruptedError:
        result["outcome"] = "cancelled"
    except (OSError, ValueError, RecursionError):
        result["outcome"] = "failed"
    result["elapsed_ms"] = round((time.monotonic() - began) * 1000)
    return result


class VpsOwnerSnapshot(Remote):
    """Use the same SSH trust, cancellation and password lifetime as VPS actions."""

    def run(self, password: str, client: Any | None = None) -> dict[str, Any]:
        if not password:
            raise InstallError(PASSWORD_REQUIRED)
        if not log.isEnabledFor(logging.INFO):
            raise InstallError("Для статистики сервера выберите INFO или DEBUG в настройках журналирования.")
        detailed = log.isEnabledFor(logging.DEBUG)
        command = "python3 -c " + shlex.quote(OWNER_SCRIPT) + (" 1" if detailed else " 0")
        if self._target.user != "root":
            command = "sudo -S -p '' " + command
        began = time.monotonic()
        owner_identity = ""
        with self._session(password, client) as connection:
            transport = connection.get_transport() if hasattr(connection, "get_transport") else None
            if transport is not None and transport.is_authenticated():
                key = transport.get_remote_server_key()
                owner_identity = hashlib.sha256(b"MDA owner statistics\0" + key.asbytes()).hexdigest()[:32]
            self._tell("Читаю состояние службы и размеры файлов; настройки VPS не меняются")
            deadline = time.monotonic() + SNAPSHOT_TIMEOUT_SECONDS
            stdin, stdout, _stderr = connection.exec_command(
                command + " 2>/dev/null", timeout=SNAPSHOT_TIMEOUT_SECONDS,
            )
            if self._target.user != "root":
                stdin.write(password + "\n")
                stdin.flush()
            channel = stdout.channel
            output = bytearray()
            try:
                while True:
                    self._check_active()
                    if time.monotonic() >= deadline:
                        raise InstallError("Сервер не завершил чтение состояния за 15 секунд.")
                    while channel.recv_ready():
                        output.extend(channel.recv(min(4096, MAX_SNAPSHOT_BYTES + 1 - len(output))))
                        if len(output) > MAX_SNAPSHOT_BYTES:
                            raise InstallError("Снимок состояния сервера превышает допустимый размер.")
                        self._check_active()
                        if time.monotonic() >= deadline:
                            raise InstallError("Сервер не завершил чтение состояния за 15 секунд.")
                    if channel.exit_status_ready() and not channel.recv_ready():
                        if channel.recv_exit_status() != 0:
                            raise InstallError("Не удалось прочитать состояние сервера. Проверьте права SSH/sudo.")
                        break
                    self._cancelled.wait(0.05)
                snapshot = parse_snapshot(bytes(output))
            finally:
                channel.close()
        if owner_identity:
            # This provenance is local to the authenticated SSH session. Never
            # accept an identity supplied by the remote JSON payload itself.
            snapshot["owner_identity"] = owner_identity
        if owner_identity and snapshot["active_state"] == "active" and snapshot["pid"]:
            feature_event("owner_verified", event_id=owner_identity)
        probe = snapshot.pop("public_probe", None)
        if probe and owner_identity:
            self._check_active()
            snapshot["external_probe"] = external_probe(probe["url"], probe["fingerprint"], self._cancelled.is_set)
            snapshot["external_probe"].update(server_id=snapshot["analytics"].get("server_id") or owner_identity,
                local_ready=snapshot["active_state"] == "active" and bool(snapshot["pid"]))
            self._check_active()
            snapshot["rows"] = snapshot_rows(snapshot)
        # No host, peer, title, path or credentials enter these structured records.
        basic = {key: snapshot[key] for key in (
            "captured_utc", "load_state", "active_state", "sub_state", "pid",
            "uptime_seconds", "restarts", "disk_total_bytes", "disk_free_bytes",
            "disk_used_bytes", "media", "diagnostics", "debug_enabled",
        )}
        basic.update({"schema": 1, "outcome": "success",
            "elapsed_ms": round((time.monotonic() - began) * 1000),
        })
        log.info("owner_snapshot %s", json.dumps(basic, separators=(",", ":")))
        log.debug("owner_measurement %s", json.dumps({key: snapshot[key] for key in
            sorted(_NUMBERS)}, separators=(",", ":")))
        return snapshot
