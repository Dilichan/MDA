"""Local deployment operations; no public administration endpoint or Qt.

Configuration is data, never shell input. Backup/restore explicitly stop the
single service owner before taking a consistent view of SQLite and its WAL.
"""

from __future__ import annotations

import argparse
import contextlib
import ipaddress
import json
import math
import os
import re
import shlex
import shutil
import sqlite3
import ssl
import subprocess
import sys
import tarfile
import tempfile
import time
from collections.abc import Iterator
from pathlib import Path
from urllib.request import HTTPSHandler, ProxyHandler, build_opener

APP = Path("/opt/watchsync")
CONFIG = Path("/etc/watchsync")
DATA = Path("/var/lib/watchsync")
UNIT = Path("/etc/systemd/system/watchsync.service")
SAFE_KEY = re.compile(r"[A-Z_][A-Z0-9_]*\Z")
LOCK = Path("/run/lock/mda-watchsync-deploy.lock")
INSTALL_STATE = APP.parent / ".mda-watchsync-install.env"
BACKUP_STATE = DATA.parent / ".mda-watchsync-backup.env"


@contextlib.contextmanager
def deployment_lock() -> Iterator[None]:
    import fcntl

    # Shell install/configure/uninstall keep fd 9 across their entire cutover.
    # A nested Python operation may borrow that same open file description.
    inherited = os.environ.get("MDA_DEPLOY_LOCK_FD") == "9"
    if inherited:
        current, expected = os.fstat(9), LOCK.stat()
        if (current.st_dev, current.st_ino) != (expected.st_dev, expected.st_ino):
            raise ValueError("deployment lock ownership changed")
        fcntl.flock(9, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield
        return
    descriptor = os.open(LOCK, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield
    finally:
        os.close(descriptor)


def sync_directory(path: Path) -> None:
    descriptor = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def read_env(path: Path) -> dict[str, str]:
    if not path.is_file() or path.is_symlink():
        return {}
    if path.stat().st_size > 64 * 1024:
        raise ValueError("configuration exceeds 64 KiB")
    result: dict[str, str] = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line or line.startswith("#"):
            continue
        key, separator, value = line.partition("=")
        if not separator or not SAFE_KEY.fullmatch(key) or key in result:
            raise ValueError("invalid configuration")
        result[key] = value
    return result


def write_env(path: Path, values: dict[str, str]) -> None:
    for key, value in values.items():
        if not SAFE_KEY.fullmatch(key) or any(char in value for char in "\r\n\0"):
            raise ValueError("invalid configuration value")
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=".mda-env-", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as stream:
            stream.write("".join(f"{key}={value}\n" for key, value in sorted(values.items())))
            stream.flush()
            os.fsync(stream.fileno())
        Path(temporary).replace(path)
        sync_directory(path.parent)
    finally:
        with contextlib.suppress(FileNotFoundError):
            Path(temporary).unlink()


def legacy_environment() -> dict[str, str]:
    result = subprocess.run(["systemctl", "show", "watchsync.service", "--property=Environment",
                             "--value"], capture_output=True, timeout=10, check=False)
    if result.returncode or len(result.stdout) > 64 * 1024:
        return {}
    return dict(part.split("=", 1) for part in shlex.split(result.stdout.decode())
                if "=" in part and part.startswith(("WATCHSYNC_", "AIOHTTP_")))


def unit_metadata(environment: dict[str, str]) -> None:
    # The full env file is root-only. Only these nonsecret fields are exposed
    # through systemctl for the existing trusted SSH owner and port picker.
    keys = ("WATCHSYNC_HOST", "WATCHSYNC_PORT", "WATCHSYNC_PUBLIC_BASE", "WATCHSYNC_UPLOAD_DIR",
            "WATCHSYNC_DIAGNOSTICS_DIR", "WATCHSYNC_ANALYTICS_DB", "WATCHSYNC_TLS_CERT",
            "WATCHSYNC_TLS_KEY", "WATCHSYNC_MAX_FILE_BYTES")
    lines = ["Environment=MDA_DEPLOYMENT=docker"]
    for key in keys:
        if key in environment:
            assignment = key + "=" + environment[key]
            escaped = assignment.replace("\\", "\\\\").replace('"', '\\"').replace("%", "%%")
            lines.append('Environment="' + escaped + '"')
    template = (APP / "deploy/watchsync.service").read_text(encoding="utf-8")
    UNIT.write_text(template.replace("__METADATA__", "\n".join(lines)), encoding="utf-8")
    UNIT.chmod(0o644)


def install_configuration(options: argparse.Namespace) -> None:
    import pwd

    if not 1 <= options.port <= 65535:
        raise ValueError("invalid listening port")
    if options.room < 0 or 0 < options.room < options.minimum or options.room > (2**63 - 1) // 2**20:
        raise ValueError("invalid room size")
    if options.mode == "standalone":
        address = options.address
        try:
            ipaddress.ip_address(address)
        except ValueError:
            if len(address) > 253 or not re.fullmatch(r"[A-Za-z0-9](?:[A-Za-z0-9.-]*[A-Za-z0-9])?", address):
                raise ValueError("invalid server address") from None
        authority = "[" + address + "]" if ":" in address else address
        public = f"https://{authority}:{options.port}"
    else:
        if not re.fullmatch(r"[A-Za-z0-9](?:[A-Za-z0-9.-]*[A-Za-z0-9])?", options.address):
            raise ValueError("invalid nginx server name")
        public = "https://" + options.address + "/watch"
    account = pwd.getpwnam("watchsync")
    old = read_env(CONFIG / "server.env") or legacy_environment()
    expected = {"WATCHSYNC_UPLOAD_DIR": str(DATA / "uploads"),
                "WATCHSYNC_DIAGNOSTICS_DIR": str(DATA / "diagnostics"),
                "WATCHSYNC_ANALYTICS_DB": str(DATA / "analytics/analytics.sqlite3")}
    if any(old.get(key, default) != default for key, default in expected.items()):
        raise ValueError("custom legacy data paths require an explicit data migration")
    limit = options.room * 2**20
    if getattr(options, "preserve_room_limit", False) and "WATCHSYNC_MAX_FILE_BYTES" in old:
        previous = old["WATCHSYNC_MAX_FILE_BYTES"]
        if not re.fullmatch(r"[0-9]+", previous) or not 0 <= int(previous) < 2**63:
            raise ValueError("invalid previous room size")
        limit = int(previous)
    old.update(WATCHSYNC_HOST="0.0.0.0" if options.mode == "standalone" else "127.0.0.1",
               WATCHSYNC_PORT=str(options.port), WATCHSYNC_LOG=old.get("WATCHSYNC_LOG", "INFO"),
               WATCHSYNC_PUBLIC_BASE=public, WATCHSYNC_UPLOAD_DIR=str(DATA / "uploads"),
               WATCHSYNC_DIAGNOSTICS_DIR=str(DATA / "diagnostics"),
               WATCHSYNC_ANALYTICS_DB=str(DATA / "analytics/analytics.sqlite3"),
               WATCHSYNC_MAX_FILE_BYTES=str(limit))
    if options.mode == "standalone":
        old.update(WATCHSYNC_TLS_CERT=str(CONFIG / "tls/cert.pem"),
                   WATCHSYNC_TLS_KEY=str(CONFIG / "tls/key.pem"), AIOHTTP_NOSENDFILE="1")
    else:
        for key in ("WATCHSYNC_TLS_CERT", "WATCHSYNC_TLS_KEY", "AIOHTTP_NOSENDFILE"):
            old.pop(key, None)
    compose = read_env(CONFIG / "compose.env")
    # Preserve explicit pre-Docker systemd resource overrides. The original
    # deployment defaults are 128 MiB, 40% of one CPU and 64 tasks.
    if not compose:
        result = subprocess.run(["systemctl", "show", "watchsync.service", "--property=LoadState,MemoryMax,TasksMax,CPUQuotaPerSecUSec"],
                                capture_output=True, timeout=10, check=False)
        properties = dict(line.split("=", 1) for line in result.stdout.decode().splitlines() if "=" in line)
        if properties.get("LoadState") != "loaded":
            properties = {}
        memory, tasks = properties.get("MemoryMax", ""), properties.get("TasksMax", "")
        if memory.isdecimal() and int(memory) > 0:
            compose["MDA_MEMORY_LIMIT"] = memory
        elif memory == "infinity":
            compose["MDA_MEMORY_LIMIT"] = "0"
        if tasks.isdecimal() and int(tasks) > 0:
            compose["MDA_PIDS_LIMIT"] = tasks
        elif tasks == "infinity":
            compose["MDA_PIDS_LIMIT"] = "-1"
        quota = properties.get("CPUQuotaPerSecUSec", "")
        match = re.fullmatch(r"([0-9.]+)(us|ms|s)", quota)
        if match:
            compose["MDA_CPU_LIMIT"] = str(float(match[1]) * {"us": .000001, "ms": .001, "s": 1}[match[2]])
        elif quota == "infinity":
            compose["MDA_CPU_LIMIT"] = "0"
    compose.update(MDA_IMAGE=options.image, MDA_UID=str(account.pw_uid), MDA_GID=str(account.pw_gid))
    write_env(CONFIG / "server.env", old)
    write_env(CONFIG / "compose.env", compose)
    unit_metadata(old)


def health() -> None:
    environment = dict(os.environ)
    environment.update(read_env(CONFIG / "server.env"))
    port = int(environment.get("WATCHSYNC_PORT", "8123"))
    tls = bool(environment.get("WATCHSYNC_TLS_CERT"))
    context = ssl._create_unverified_context() if tls else ssl.create_default_context()
    # This is a loopback liveness/readiness probe, not external certificate
    # verification. The desktop still pins the real server certificate.
    opener = build_opener(ProxyHandler({}), HTTPSHandler(context=context))
    with opener.open(f"{'https' if tls else 'http'}://127.0.0.1:{port}/healthz", timeout=3) as response:
        data = response.read(64 * 1024 + 1)
        if response.status != 200 or len(data) > 64 * 1024:
            raise ValueError("health response unavailable")
        value = json.loads(data)
    sys.path.insert(0, str(APP))
    from app.protocol import PROTOCOL_VERSION
    if not isinstance(value, dict) or value.get("version") != PROTOCOL_VERSION or value.get("status") != "ok":
        raise ValueError("server protocol not ready")


def service(*arguments: str) -> None:
    subprocess.run(["systemctl", *arguments, "watchsync.service"], check=True, timeout=660)


def active_service() -> bool:
    result = subprocess.run(["systemctl", "is-active", "--quiet", "watchsync.service"], check=False, timeout=10)
    return result.returncode == 0


def stopped() -> bool:
    if active_service():
        service("stop")
        return True
    return False


def stop_container_writer() -> None:
    """Distinguish a missing container from an unavailable daemon, fail closed."""
    result = subprocess.run(["docker", "inspect", "--format",
                             '{{index .Config.Labels "xyz.mda.service"}}', "mda-watchsync"],
                            capture_output=True, check=False, timeout=10)
    if result.returncode == 0:
        if result.stdout.strip() != b"watchsync":
            raise ValueError("container ownership changed")
        subprocess.run(["docker", "stop", "--time", "600", "mda-watchsync"], check=True, timeout=630)
    else:
        subprocess.run(["docker", "info"], stdout=subprocess.DEVNULL,
                       stderr=subprocess.DEVNULL, check=True, timeout=10)
    remaining = subprocess.run(["docker", "ps", "--quiet", "--filter", "name=^/mda-watchsync$",
                                "--filter", "status=running"], capture_output=True, check=True, timeout=10)
    if remaining.stdout.strip():
        raise ValueError("container writer has not stopped")


def ready() -> None:
    deadline = time.monotonic() + 150
    while time.monotonic() < deadline:
        check = subprocess.run([str(APP / "deploy/docker.sh"), "health"], stdout=subprocess.DEVNULL,
                               stderr=subprocess.DEVNULL, check=False, timeout=10)
        if check.returncode == 0:
            return
        time.sleep(1)
    raise TimeoutError("service did not become ready")


def configure(limit: int) -> None:
    if not 0 <= limit < 2**63:
        raise ValueError("invalid file size")
    before = read_env(CONFIG / "server.env")
    if not before or not (CONFIG / "compose.env").is_file():
        raise ValueError("upgrade the old service to Docker before configuring it")
    after = {**before, "WATCHSYNC_MAX_FILE_BYTES": str(limit)}
    try:
        write_env(CONFIG / "server.env", after)
        unit_metadata(after)
        subprocess.run(["systemctl", "daemon-reload"], check=True, timeout=15)
        service("restart")
        ready()
    except BaseException:
        write_env(CONFIG / "server.env", before)
        unit_metadata(before)
        subprocess.run(["systemctl", "daemon-reload"], check=True, timeout=15)
        service("restart")
        raise


def safe_archive_path(path: Path) -> Path:
    path = path.absolute()
    if path.is_symlink() or not path.parent.is_dir() or path.parent.is_symlink():
        raise ValueError("archive path must have an existing real parent")
    resolved = path.parent.resolve() / path.name
    if any(resolved == root or root in resolved.parents for root in (APP, DATA, CONFIG)):
        raise ValueError("archive must be outside the service's directories")
    return resolved


def backup(path: Path) -> None:
    destination = safe_archive_path(path)
    if destination.exists():
        raise ValueError("backup destination already exists")
    if BACKUP_STATE.exists():
        raise ValueError("another backup owns the recovery record")
    active = active_service()
    temporary: str | None = None
    recorded = False
    try:
        fd, temporary = tempfile.mkstemp(prefix=".mda-backup-", dir=destination.parent)
        identity = os.fstat(fd)
        os.close(fd)
        state = {"PID": str(os.getpid()), "START": process_identity(os.getpid()),
                 "PART": temporary, "DEV": str(identity.st_dev), "INO": str(identity.st_ino),
                 "ACTIVE": "1" if active else "0"}
        # Publish the lease before stopping the writer or writing archive data.
        write_env(BACKUP_STATE, state)
        recorded = True
        if active:
            service("stop")
        paths = [(root, item) for root in (DATA, CONFIG) for item in root.rglob("*")]
        if any(item.is_symlink() or not (item.is_file() or item.is_dir()) for _, item in paths):
            raise ValueError("backup refuses links and special files")
        needed = sum(item.stat().st_size + 1024 for _, item in paths if item.is_file()) + 64 * 2**20
        if shutil.disk_usage(destination.parent).free < needed:
            raise OSError("not enough free space for backup")
        with tarfile.open(temporary, "w:gz") as archive:
            for root, item in paths:
                archive.add(item, arcname=("data" if root == DATA else "config") + "/" + str(item.relative_to(root)),
                            recursive=False)
        with Path(temporary).open("rb") as stream:
            os.fsync(stream.fileno())
        # A concurrent backup must never replace an existing archive.
        os.link(temporary, destination)
        destination.chmod(0o600)
        sync_directory(destination.parent)
    finally:
        if recorded:
            recover_backup()
        elif temporary:
            with contextlib.suppress(FileNotFoundError):
                Path(temporary).unlink()


RESTORE_STATE = DATA.parent / ".mda-watchsync-restore.env"


def process_identity(pid: int) -> str:
    try:
        raw = Path(f"/proc/{pid}/stat").read_text()
        return raw[raw.rfind(")") + 2:].split()[19]
    except (OSError, IndexError):
        return ""


def operation_alive(state: dict[str, str]) -> bool:
    pid = state.get("PID", "")
    return bool(pid.isdecimal() and state.get("START") and int(pid) != os.getpid()
                and process_identity(int(pid)) == state["START"])


def take_recovery_ownership(path: Path, state: dict[str, str]) -> None:
    state.update(PID=str(os.getpid()), START=process_identity(os.getpid()))
    write_env(path, state)


def recover_backup(*, supervisor: bool = False) -> None:
    state = read_env(BACKUP_STATE)
    if not state or operation_alive(state):
        return
    part = safe_archive_path(Path(state.get("PART", "")))
    if not re.fullmatch(r"\.mda-backup-[A-Za-z0-9_-]+", part.name) or state.get("ACTIVE") not in {"0", "1"}:
        raise ValueError("invalid backup recovery record")
    take_recovery_ownership(BACKUP_STATE, state)
    try:
        identity = part.lstat()
    except FileNotFoundError:
        identity = None
    if identity and part.is_file() and (str(identity.st_dev), str(identity.st_ino)) == (state.get("DEV"), state.get("INO")):
        part.unlink()
        sync_directory(part.parent)
    if state["ACTIVE"] == "1":
        # start, unlike restart, is idempotent if interrupted after its ACK.
        if not supervisor:
            service("start")
        state["ACTIVE"] = "0"
        write_env(BACKUP_STATE, state)
    BACKUP_STATE.unlink()
    sync_directory(BACKUP_STATE.parent)


def file_identity(path: Path) -> str:
    if path.is_symlink():
        raise ValueError("deployment path must not be a link")
    try:
        identity = path.stat()
    except FileNotFoundError:
        return ""
    return f"{identity.st_dev}:{identity.st_ino}"


def install_transaction(state: dict[str, str]) -> Path:
    root = Path(state.get("TXN", ""))
    if (root.parent != APP.parent or not re.fullmatch(r"\.mda-install-[A-Za-z0-9]{10}", root.name)
            or (root.exists() and file_identity(root) != state.get("TXN_ID"))):
        raise ValueError("invalid install recovery record")
    return root


def begin_install(root: Path, owner: int, active: str, site: str) -> None:
    if INSTALL_STATE.exists() or active not in {"0", "1"} or owner != os.getppid():
        raise ValueError("another install owns the recovery record")
    state = {"PHASE": "preparing", "CUTOVER": "0", "NGINX_CHANGED": "0",
             "PID": str(owner), "START": process_identity(owner), "ACTIVE": active,
             "TXN": str(root), "TXN_ID": file_identity(root), "APP_ID": file_identity(APP),
             "NEW_APP_ID": file_identity(root / "new"), "CONFIG_ID": file_identity(CONFIG),
             "NGINX_ID": file_identity(Path("/etc/nginx/watchsync.d")),
             "HAD_UNIT": "1" if UNIT.is_file() else "0",
             "SITE": str(Path(site).resolve(strict=True)) if site else ""}
    install_transaction(state)
    if not state["START"] or not state["NEW_APP_ID"]:
        raise ValueError("install owner or candidate unavailable")
    write_env(INSTALL_STATE, state)


def mark_install(phase: str) -> None:
    state = read_env(INSTALL_STATE)
    if not state or state.get("PID") != str(os.getppid()) or process_identity(os.getppid()) != state.get("START"):
        raise ValueError("install ownership changed")
    root = install_transaction(state)
    if phase == "prepared":
        state["OLD_CONFIG_ID"] = file_identity(root / "old-config")
        state["OLD_NGINX_ID"] = file_identity(root / "old-nginx")
        if state["SITE"]:
            shutil.copy2(Path(state["SITE"]), root / "nginx-site")
        for item in root.rglob("*"):
            if item.is_file() and not item.is_symlink():
                with item.open("rb") as stream:
                    os.fsync(stream.fileno())
        for item in sorted((item for item in root.rglob("*") if item.is_dir() and not item.is_symlink()),
                           key=lambda item: len(item.parts), reverse=True):
            sync_directory(item)
        sync_directory(root)
        state["PHASE"] = "prepared"
    elif phase == "cutover":
        state["CUTOVER"] = "1"
    elif phase == "nginx":
        state["NGINX_CHANGED"] = "1"
    elif phase == "committed":
        state["PHASE"] = "committed"
    else:
        raise ValueError("invalid install transition")
    write_env(INSTALL_STATE, state)
    if phase == "committed":
        recover_install(force=True)


def recover_install_directory(live: Path, saved: Path, *, saved_identity: str,
                              live_identities: set[str], had_previous: bool) -> None:
    current = file_identity(live)
    previous = file_identity(saved)
    if previous:
        if previous != saved_identity:
            raise ValueError("install rollback directory identity changed")
        if current:
            if current not in live_identities:
                raise ValueError("a different owner replaced the deployment directory")
            live.rename(saved.parent / ("rejected-" + saved.name))
        saved.rename(live)
        sync_directory(saved.parent)
        sync_directory(live.parent)
    elif had_previous:
        if current != saved_identity:
            raise ValueError("install rollback source is unavailable")
    elif current:
        if live_identities and current not in live_identities:
            raise ValueError("a different owner replaced the deployment directory")
        live.rename(saved.parent / ("rejected-" + saved.name))
        sync_directory(saved.parent)
        sync_directory(live.parent)


def recover_install(*, force: bool = False, supervisor: bool = False) -> None:
    state = read_env(INSTALL_STATE)
    if not state or (operation_alive(state) and not force):
        return
    if force and operation_alive(state) and state.get("PID") != str(os.getppid()):
        raise ValueError("install rollback belongs to another active owner")
    root = install_transaction(state)
    if state.get("PHASE") not in {"preparing", "prepared", "committed"}:
        raise ValueError("invalid install recovery phase")
    take_recovery_ownership(INSTALL_STATE, state)
    if state["PHASE"] != "committed":
        if state.get("CUTOVER") == "1":
            # No source/config/rollback cleanup before an acknowledged stop.
            # A failure retains the candidate and the exact durable transaction.
            # ExecStart recovery already owns this unit's activation. Calling
            # systemctl stop/start on itself would wait for its own job.
            # A first installation may fail before publishing any unit.
            # Stopping a nonexistent unit fails permanently on every retry;
            # no previous systemd owner exists in this precise case. Docker
            # still has to confirm its physical writer is gone below.
            if not supervisor and (UNIT.exists() or state["HAD_UNIT"] == "1" or state["ACTIVE"] == "1"):
                service("stop")
            stop_container_writer()
            recover_install_directory(APP, root / "old-app", saved_identity=state["APP_ID"],
                                      live_identities={state["NEW_APP_ID"], state["APP_ID"]},
                                      had_previous=bool(state["APP_ID"]))
            recover_install_directory(CONFIG, root / "old-config", saved_identity=state.get("OLD_CONFIG_ID", ""),
                                      live_identities={state["CONFIG_ID"]} if state["CONFIG_ID"] else set(),
                                      had_previous=bool(state["CONFIG_ID"]))
            if state["HAD_UNIT"] == "1":
                shutil.copy2(root / "old-unit", UNIT)
            else:
                UNIT.unlink(missing_ok=True)
            if state.get("NGINX_CHANGED") == "1":
                recover_install_directory(Path("/etc/nginx/watchsync.d"), root / "old-nginx",
                    saved_identity=state.get("OLD_NGINX_ID", ""),
                    live_identities={state["NGINX_ID"]} if state["NGINX_ID"] else set(),
                    had_previous=bool(state["NGINX_ID"]))
                shutil.copy2(root / "nginx-site", Path(state["SITE"]))
                subprocess.run(["nginx", "-t"], check=True, timeout=15)
                subprocess.run(["systemctl", "reload", "nginx"], check=True, timeout=15)
            subprocess.run(["systemctl", "daemon-reload"], check=True, timeout=15)
        if state["PHASE"] == "prepared" and state["ACTIVE"] == "1" and not supervisor:
            service("start")
        state["PHASE"] = "committed"
        write_env(INSTALL_STATE, state)
    if root.exists():
        shutil.rmtree(root)
    INSTALL_STATE.unlink()
    sync_directory(INSTALL_STATE.parent)


def recover_restore() -> None:
    state = read_env(RESTORE_STATE)
    if not state:
        return
    if operation_alive(state):
        return # An active restore is testing the new service's readiness.
    if state.get("PHASE") not in {"prepared", "committed"}:
        raise ValueError("invalid restore phase")
    roots = (Path(state.get("DATA", "")), Path(state.get("CONFIG", "")))
    for root, parent, prefix in zip(roots, (DATA.parent, CONFIG.parent),
                                    (".mda-restore-data-", ".mda-restore-config-"), strict=True):
        if (root.parent != parent or not root.name.startswith(prefix) or root.is_symlink() or
                (state["PHASE"] == "prepared" and not root.is_dir())):
            raise ValueError("invalid restore recovery record")
    data_stage, config_stage = roots
    if state.get("PHASE") != "committed":
        # A supervisor restart after kill/power loss cannot race a writer while
        # rolling directory names back. Never stop a foreign named container.
        stop_container_writer()
        for live, stage in ((DATA, data_stage), (CONFIG, config_stage)):
            previous = stage / "previous"
            if previous.is_dir():
                if live.exists():
                    live.rename(stage / "rejected")
                previous.rename(live)
                sync_directory(stage)
                sync_directory(live.parent)
        previous_unit = config_stage / "unit-before"
        if previous_unit.is_file():
            UNIT.write_bytes(previous_unit.read_bytes())
            UNIT.chmod(0o644)
            subprocess.run(["systemctl", "daemon-reload"], check=True, timeout=15)
        state["PHASE"] = "committed" # rollback complete; only cleanup remains
        write_env(RESTORE_STATE, state)
    # Remove the journal last. If cleanup fails, another startup can finish it.
    for root in roots:
        if root.exists():
            shutil.rmtree(root)
    RESTORE_STATE.unlink(missing_ok=True)
    sync_directory(RESTORE_STATE.parent)


def restore(path: Path) -> None:
    import pwd

    source = safe_archive_path(path)
    if not source.is_file():
        raise ValueError("backup not found")
    if RESTORE_STATE.exists():
        raise ValueError("another restore is still active")
    account = pwd.getpwnam("watchsync")
    data_stage = Path(tempfile.mkdtemp(prefix=".mda-restore-data-", dir=DATA.parent))
    config_stage = Path(tempfile.mkdtemp(prefix=".mda-restore-config-", dir=CONFIG.parent))
    new_data, new_config = data_stage / "new", config_stage / "new"
    new_data.mkdir(mode=0o700)
    new_config.mkdir(mode=0o700)
    active = False
    recorded = False
    committed = False
    try:
        with tarfile.open(source, "r:gz") as archive:
            members = archive.getmembers()
            if len(members) > 100000:
                raise ValueError("backup has too many entries")
            seen: set[str] = set()
            sizes = {"data": 0, "config": 0}
            for member in members:
                name = Path(member.name)
                normal = name.as_posix()
                if (name.is_absolute() or ".." in name.parts or len(name.parts) < 2 or
                        name.parts[0] not in sizes or normal in seen or
                        not (member.isfile() or member.isdir())):
                    raise ValueError("unsafe backup member")
                seen.add(normal)
                sizes[name.parts[0]] += member.size + 1024
            for root, kind in ((data_stage, "data"), (config_stage, "config")):
                if shutil.disk_usage(root).free < sizes[kind] + 64 * 2**20:
                    raise OSError("not enough free space to restore backup")
            for member in members:
                name = Path(member.name)
                root = new_data if name.parts[0] == "data" else new_config
                target = root.joinpath(*name.parts[1:])
                target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                if member.isdir():
                    target.mkdir(mode=0o700, exist_ok=True)
                else:
                    stream = archive.extractfile(member)
                    if stream is None:
                        raise ValueError("invalid backup data")
                    with stream, target.open("xb") as output:
                        shutil.copyfileobj(stream, output, 1024 * 1024)
                        output.flush()
                        os.fsync(output.fileno())
                    target.chmod(0o600)
            server = read_env(new_config / "server.env")
            if not server or any(key not in server for key in ("WATCHSYNC_PORT", "WATCHSYNC_PUBLIC_BASE")):
                raise ValueError("backup has no supported Docker configuration")
        # The archive cannot select an image, local account or resource limits.
        write_env(new_config / "compose.env", read_env(CONFIG / "compose.env"))
        for item in [new_data, *new_data.rglob("*")]:
            os.chown(item, account.pw_uid, account.pw_gid)
        tls = new_config / "tls"
        if tls.is_dir():
            for item in [tls, *tls.rglob("*")]:
                os.chown(item, account.pw_uid, account.pw_gid)
        for root in (new_data, new_config):
            for directory in sorted((item for item in root.rglob("*") if item.is_dir()),
                                    key=lambda item: len(item.parts), reverse=True):
                sync_directory(directory)
            sync_directory(root)
        (config_stage / "unit-before").write_bytes(UNIT.read_bytes())
        state = {"PHASE": "prepared", "PID": str(os.getpid()),
                 "START": process_identity(os.getpid()),
                 "DATA": str(data_stage), "CONFIG": str(config_stage)}
        write_env(RESTORE_STATE, state)
        recorded = True
        active = stopped()
        DATA.rename(data_stage / "previous")
        CONFIG.rename(config_stage / "previous")
        new_data.rename(DATA)
        new_config.rename(CONFIG)
        for root in (data_stage, config_stage, DATA.parent, CONFIG.parent):
            sync_directory(root)
        unit_metadata(server)
        subprocess.run(["systemctl", "daemon-reload"], check=True, timeout=15)
        if active:
            service("start")
            ready()
        state["PHASE"] = "committed"
        write_env(RESTORE_STATE, state)
        committed = True
    finally:
        if recorded:
            if not committed:
                service("stop")
            recover_restore()
            if active and not committed:
                service("start")
        else:
            shutil.rmtree(data_stage)
            shutil.rmtree(config_stage)

def tariff(path: Path) -> None:
    if path.stat().st_size > 4096:
        raise ValueError("tariff exceeds 4 KiB")
    value = json.loads(path.read_text(encoding="utf-8"))
    fields = {"currency", "period_days", "direction", "included_bytes", "fixed_cost", "cost_per_gib"}
    if not isinstance(value, dict) or set(value) != fields:
        raise ValueError("invalid tariff fields")
    if not isinstance(value["currency"], str) or not re.fullmatch(r"[A-Z]{3}", value["currency"]):
        raise ValueError("invalid tariff currency")
    if value["direction"] not in {"ingress", "egress", "both"}:
        raise ValueError("invalid tariff direction")
    if type(value["period_days"]) is not int or type(value["included_bytes"]) is not int:
        raise ValueError("tariff period and included bytes must be integers")
    for key in fields - {"currency", "direction"}:
        number = value[key]
        if type(number) not in (int, float) or not 0 <= number < 2**53 or not math.isfinite(number):
            raise ValueError("invalid tariff number")
    if not 1 <= value["period_days"] <= 366:
        raise ValueError("invalid tariff period")
    database = DATA / "analytics/analytics.sqlite3"
    if database.is_symlink():
        raise ValueError("analytics database must not be a link")
    import pwd
    account = pwd.getpwnam("watchsync")
    os.setegid(account.pw_gid)
    os.seteuid(account.pw_uid)
    try:
        with sqlite3.connect(database.resolve().as_uri() + "?mode=rw", uri=True, timeout=5) as connection:
            connection.execute("INSERT INTO meta(key,value) VALUES('tariff',?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                               (json.dumps(value, separators=(",", ":"), allow_nan=False),))
    finally:
        os.seteuid(0)
        os.setegid(0)


def recover_operations(*, supervisor: bool = False) -> None:
    """Single dispatcher used by startup and every modifying admin operation."""
    recover_install(supervisor=supervisor)
    recover_backup(supervisor=supervisor)
    recover_restore()


def recovery_required() -> bool:
    return any(state and not operation_alive(state)
               for state in (read_env(path) for path in (INSTALL_STATE, BACKUP_STATE, RESTORE_STATE)))


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("health")
    sub.add_parser("recover").add_argument("--supervisor", action="store_true")
    sub.add_parser("configure").add_argument("limit", type=int)
    begin = sub.add_parser("install-begin")
    begin.add_argument("transaction", type=Path)
    begin.add_argument("owner", type=int)
    begin.add_argument("active", choices=("0", "1"))
    begin.add_argument("site")
    sub.add_parser("install-mark").add_argument("phase", choices=("prepared", "cutover", "nginx", "committed"))
    sub.add_parser("install-rollback")
    install = sub.add_parser("install-config")
    install.add_argument("mode", choices=("standalone", "nginx"))
    install.add_argument("port", type=int)
    install.add_argument("address")
    install.add_argument("room", type=int)
    install.add_argument("minimum", type=int)
    install.add_argument("image")
    install.add_argument("--preserve-room-limit", action="store_true")
    for name in ("backup", "restore", "tariff"):
        sub.add_parser(name).add_argument("path", type=Path)
    options = parser.parse_args()
    if options.command == "health":
        health()
    elif os.geteuid() != 0:
        raise PermissionError("deployment operations require root")
    elif options.command == "recover":
        # Active admin jobs may be waiting for this supervisor's readiness.
        # Do not wait for their lock, and never rewrite their live journals.
        if recovery_required():
            with deployment_lock():
                recover_operations(supervisor=options.supervisor)
    else:
        with deployment_lock():
            recover_operations()
            if options.command == "install-config":
                install_configuration(options)
            elif options.command == "install-begin":
                begin_install(options.transaction, options.owner, options.active, options.site)
            elif options.command == "install-mark":
                mark_install(options.phase)
            elif options.command == "install-rollback":
                recover_install(force=True)
            elif options.command == "configure":
                configure(options.limit)
            else:
                {"backup": backup, "restore": restore, "tariff": tariff}[options.command](options.path)


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, RecursionError, tarfile.TarError, sqlite3.Error, subprocess.SubprocessError):
        print("MDA: операция не завершена; исходные данные сохранены.", file=sys.stderr)
        raise SystemExit(1) from None
