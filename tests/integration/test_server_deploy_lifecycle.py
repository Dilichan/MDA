"""Bounded filesystem/control checks, deliberately NOT a systemd integration.

Run only through scripts/test_linux.ps1. Shells use real production paths in the
runner's disposable container, with explicit executable control adapters. No
Docker daemon socket is mounted or used. Runtime tests use per-case temp roots.
"""
from __future__ import annotations

import argparse
import contextlib
import importlib.util
import io
import json
import os
import select
import shutil
import signal
import subprocess
import sys
import tarfile
from pathlib import Path
from types import SimpleNamespace

import pytest

REPO = Path(__file__).resolve().parents[2]
BUILT_IMAGE_ID = "sha256:" + "c" * 64
pytestmark = pytest.mark.skipif(
    sys.platform != "linux" or not Path("/.dockerenv").is_file() or Path("/mda") != REPO,
    reason="deployment lifecycle requires the canonical disposable Linux Docker runner",
)


@pytest.fixture
def source(request):
    selected = request.config.getoption("--lifecycle-source")
    return Path(selected) if selected else REPO / "server"


def tree(root):
    return {str(p.relative_to(root)): p.read_bytes() for p in root.rglob("*") if p.is_file()}


@pytest.fixture
def runtime(source, tmp_path, monkeypatch):
    import pwd

    path = source / "deploy/runtime.py"
    assert path.is_file(), "Docker deployment runtime is absent on the baseline"
    spec = importlib.util.spec_from_file_location("mda_lifecycle_runtime", path)
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, module)
    spec.loader.exec_module(module)
    for name, relative in (("APP", "opt/watchsync"), ("DATA", "var/lib/watchsync"),
                           ("CONFIG", "etc/watchsync")):
        root = tmp_path / relative
        root.mkdir(parents=True)
        monkeypatch.setattr(module, name, root)
    monkeypatch.setattr(module, "UNIT", tmp_path / "etc/watchsync.service")
    monkeypatch.setattr(module, "RESTORE_STATE", module.DATA.parent / ".mda-watchsync-restore.env")
    monkeypatch.setattr(module, "LOCK", tmp_path / "deploy.lock")
    for name in ("BACKUP_STATE", "INSTALL_STATE"):
        if hasattr(module, name):
            original = getattr(module, name)
            isolated = tmp_path / original.relative_to("/")
            isolated.parent.mkdir(parents=True, exist_ok=True)
            monkeypatch.setattr(module, name, isolated)
    (module.APP / "deploy").mkdir()
    (module.APP / "deploy/watchsync.service").write_bytes((source / "deploy/watchsync.service").read_bytes())
    module.UNIT.write_text("old-unit\n")
    monkeypatch.setattr(pwd, "getpwnam", lambda _name: SimpleNamespace(pw_uid=os.getuid(), pw_gid=os.getgid()))
    events = []
    service_state = tmp_path / "control-service-state"
    service_state.write_text("active")

    def run(arguments, **kwargs):
        args = list(map(str, arguments))
        events.append(args)
        output = b""
        code = 0
        if args[:3] == ["systemctl", "is-active", "--quiet"]:
            code = 0 if service_state.read_text() == "active" else 3
        elif args[:2] == ["docker", "inspect"]:
            output = b"watchsync\n"
        elif args[:3] == ["systemctl", "show", "watchsync.service"]:
            output = module._legacy if "--property=Environment" in args else module._limits
        elif args[:2] == ["systemctl", "restart"] and module._restart_failures:
            module._restart_failures -= 1
            code = 1
        if args[:2] == ["systemctl", "stop"] or (args[:2] == ["systemctl", "restart"] and code):
            service_state.write_text("inactive")
        elif args[:2] in (["systemctl", "start"], ["systemctl", "restart"]) and not code:
            service_state.write_text("active")
        if code and kwargs.get("check"):
            raise subprocess.CalledProcessError(code, args, output=output)
        return subprocess.CompletedProcess(args, code, stdout=output, stderr=b"")

    monkeypatch.setattr(module.subprocess, "run", run)
    monkeypatch.setattr(module, "ready", lambda: None)
    module._events = events
    module._restart_failures = 0
    module._legacy = b"WATCHSYNC_LOG=DEBUG WATCHSYNC_ADMIN_SECRET='a $value %spec'"
    module._limits = b"LoadState=loaded\nMemoryMax=268435456\nTasksMax=96\nCPUQuotaPerSecUSec=700ms\n"
    return module


def configured(rt):
    for dirname in ("uploads", "analytics", "diagnostics"):
        (rt.DATA / dirname).mkdir(exist_ok=True)
    (rt.DATA / "uploads/old.media").write_bytes(b"old durable media")
    (rt.CONFIG / "tls").mkdir(exist_ok=True)
    (rt.CONFIG / "tls/key.pem").write_bytes(b"old private key")
    rt.write_env(rt.CONFIG / "server.env", {
        "WATCHSYNC_PORT": "8443", "WATCHSYNC_PUBLIC_BASE": "https://old.invalid:8443",
        "WATCHSYNC_MAX_FILE_BYTES": "1073741824", "WATCHSYNC_ADMIN_SECRET": "a $value %spec"})
    rt.write_env(rt.CONFIG / "compose.env", {"MDA_IMAGE": "mda-watchsync:" + "a" * 24,
                                           "MDA_UID": "123", "MDA_GID": "456", "MDA_PIDS_LIMIT": "75"})


def archive(rt, tmp_path):
    path = tmp_path / "incoming.tar.gz"
    values = {"data/uploads/new.media": b"new media",
              "config/server.env": b"WATCHSYNC_PORT=9443\nWATCHSYNC_PUBLIC_BASE=https://new.invalid:9443\n",
              "config/compose.env": b"MDA_IMAGE=foreign:must-not-be-selected\n",
              "config/tls/key.pem": b"restored private key"}
    with tarfile.open(path, "w:gz") as out:
        for name, value in values.items():
            item = tarfile.TarInfo(name)
            item.size = len(value)
            out.addfile(item, io.BytesIO(value))
    return path


def assert_no_restore_staging(rt):
    assert not rt.RESTORE_STATE.exists()
    assert not list(rt.DATA.parent.glob(".mda-restore-data-*"))
    assert not list(rt.CONFIG.parent.glob(".mda-restore-config-*"))


def test_docker_capabilities_present(source):
    for name in ("Dockerfile", "compose.yaml", "docker.sh", "runtime.py"):
        assert (source / "deploy" / name).is_file(), f"Docker capability missing: {name}"


def test_legacy_migration_preserves_secret_limits_and_data(runtime):
    before_data = tree(runtime.DATA)
    runtime.install_configuration(argparse.Namespace(mode="standalone", port=8443, address="example.invalid",
                                                    room=1500, minimum=1024, image="mda-watchsync:" + "b" * 24))
    env = runtime.read_env(runtime.CONFIG / "server.env")
    compose = runtime.read_env(runtime.CONFIG / "compose.env")
    assert env["WATCHSYNC_ADMIN_SECRET"] == "a $value %spec"
    assert env["WATCHSYNC_MAX_FILE_BYTES"] == str(1500 * 2**20)
    assert compose["MDA_MEMORY_LIMIT"] == "268435456"
    assert compose["MDA_PIDS_LIMIT"] == "96"
    assert float(compose["MDA_CPU_LIMIT"]) == pytest.approx(.7)
    assert tree(runtime.DATA) == before_data
    assert "MDA_DEPLOYMENT=docker" in runtime.UNIT.read_text()


def test_custom_legacy_paths_refused_before_configuration_change(runtime):
    runtime._legacy = b"WATCHSYNC_UPLOAD_DIR=/some/other/path"
    before = tree(runtime.CONFIG), runtime.UNIT.read_bytes()
    with pytest.raises(ValueError, match="custom legacy"):
        runtime.install_configuration(argparse.Namespace(mode="nginx", port=8123, address="example.invalid",
                                                        room=1024, minimum=1024, image="mda-watchsync:" + "b" * 24))
    assert (tree(runtime.CONFIG), runtime.UNIT.read_bytes()) == before


@pytest.mark.parametrize("fault", ["restart", "readiness"])
def test_configure_failure_restores_bytes_and_restarts_old_configuration(runtime, monkeypatch, fault):
    configured(runtime)
    runtime.unit_metadata(runtime.read_env(runtime.CONFIG / "server.env"))
    before = tree(runtime.CONFIG), runtime.UNIT.read_bytes(), tree(runtime.DATA)
    if fault == "restart":
        runtime._restart_failures = 1
        expected = subprocess.CalledProcessError
    else:
        monkeypatch.setattr(runtime, "ready", lambda: (_ for _ in ()).throw(TimeoutError("injected readiness")))
        expected = TimeoutError
    with pytest.raises(expected):
        runtime.configure(1500 * 2**20)
    assert (tree(runtime.CONFIG), runtime.UNIT.read_bytes(), tree(runtime.DATA)) == before
    assert sum(event[:2] == ["systemctl", "restart"] for event in runtime._events) == 2


def test_failed_backup_never_publishes_partial_archive_and_restarts_writer(runtime, tmp_path, monkeypatch):
    configured(runtime)
    before = tree(runtime.DATA), tree(runtime.CONFIG)
    def fail(*args, **kwargs):
        raise OSError("injected archive write failure")
    monkeypatch.setattr(tarfile.TarFile, "add", fail)
    destination = tmp_path / "backup.tar.gz"
    with pytest.raises(OSError, match="injected"):
        runtime.backup(destination)
    assert not destination.exists()
    assert not list(tmp_path.glob(".mda-backup-*"))
    assert (tree(runtime.DATA), tree(runtime.CONFIG)) == before
    actions = [e[1] for e in runtime._events if e[0] == "systemctl"]
    assert actions.count("stop") == actions.count("start") == 1
    assert actions.index("stop") < actions.index("start")


def test_backup_restore_roundtrip_preserves_files_and_local_image(runtime, tmp_path):
    configured(runtime)
    before = tree(runtime.DATA), tree(runtime.CONFIG)
    destination = tmp_path / "backup.tar.gz"
    runtime.backup(destination)
    (runtime.DATA / "uploads/old.media").write_bytes(b"later corrupted")
    runtime.restore(destination)
    assert (tree(runtime.DATA), tree(runtime.CONFIG)) == before
    assert destination.stat().st_mode & 0o777 == 0o600
    assert_no_restore_staging(runtime)


def test_sigkill_backup_does_not_publish_partial_archive_or_change_source(runtime, tmp_path, record_property):
    """A killed process cannot execute finally; this proves preservation only."""
    configured(runtime)
    before = tree(runtime.DATA), tree(runtime.CONFIG)
    destination = tmp_path / "interrupted.tar.gz"
    read_fd, write_fd = os.pipe()
    child = os.fork()
    if child == 0:
        os.close(read_fd)
        def pause(*args, **kwargs):
            os.write(write_fd, b"ready")
            while True:
                signal.pause()
        tarfile.TarFile.add = pause
        try:
            runtime.backup(destination)
        except BaseException:
            os._exit(91)
        os._exit(92)
    os.close(write_fd)
    reaped = False
    try:
        available, _, _ = select.select([read_fd], [], [], 10)
        assert available and os.read(read_fd, 5) == b"ready"
        os.kill(child, signal.SIGKILL)
        _, status = os.waitpid(child, 0)
        reaped = True
        assert os.WIFSIGNALED(status)
        assert not destination.exists()
        assert (tree(runtime.DATA), tree(runtime.CONFIG)) == before
        runtime.recover_restore()
        assert (tree(runtime.DATA), tree(runtime.CONFIG)) == before
        # Do not call this proof of availability or automatic backup cleanup.
        record_property("scope", "source preservation only; restart and cleanup checked separately through normal recover command")
    finally:
        os.close(read_fd)
        if not reaped:
            with contextlib.suppress(ProcessLookupError):
                os.kill(child, signal.SIGKILL)
            os.waitpid(child, 0)


def test_sigkill_backup_recover_restarts_writer_and_removes_private_partial(runtime, tmp_path, monkeypatch):
    configured(runtime)
    before = tree(runtime.DATA), tree(runtime.CONFIG)
    destination = tmp_path / "interrupted-recovery.tar.gz"
    read_fd, write_fd = os.pipe()
    child = os.fork()
    if child == 0:
        os.close(read_fd)
        def pause(*args, **kwargs):
            os.write(write_fd, b"ready")
            while True:
                signal.pause()
        tarfile.TarFile.add = pause
        try:
            runtime.backup(destination)
        except BaseException:
            os._exit(91)
        os._exit(92)
    os.close(write_fd)
    reaped = False
    try:
        available, _, _ = select.select([read_fd], [], [], 10)
        assert available and os.read(read_fd, 5) == b"ready"
        os.kill(child, signal.SIGKILL)
        _, status = os.waitpid(child, 0)
        reaped = True
        assert os.WIFSIGNALED(status)
        monkeypatch.setattr(sys, "argv", ["runtime.py", "recover"])
        runtime.main()
        assert not destination.exists()
        assert (tree(runtime.DATA), tree(runtime.CONFIG)) == before
        assert not list(tmp_path.glob(".mda-backup-*")), "recover must clean only its recorded interrupted archive"
        starts = [event for event in runtime._events if event[:2] == ["systemctl", "start"]]
        assert starts == [["systemctl", "start", "watchsync.service"]], "recover must resume the previously active writer"
        runtime.main()
        assert [event for event in runtime._events if event[:2] == ["systemctl", "start"]] == starts
    finally:
        os.close(read_fd)
        if not reaped:
            with contextlib.suppress(ProcessLookupError):
                os.kill(child, signal.SIGKILL)
            os.waitpid(child, 0)


def test_restore_cleanup_never_stops_foreign_named_container(runtime, tmp_path, monkeypatch):
    configured(runtime)
    data_stage = Path(__import__("tempfile").mkdtemp(prefix=".mda-restore-data-", dir=runtime.DATA.parent))
    config_stage = Path(__import__("tempfile").mkdtemp(prefix=".mda-restore-config-", dir=runtime.CONFIG.parent))
    runtime.write_env(runtime.RESTORE_STATE, {"PHASE": "prepared", "PID": "999999999", "START": "dead",
                                            "DATA": str(data_stage), "CONFIG": str(config_stage)})
    before = tree(runtime.DATA), tree(runtime.CONFIG), runtime.RESTORE_STATE.read_bytes()
    events = []
    def foreign(arguments, **kwargs):
        events.append(arguments)
        return subprocess.CompletedProcess(arguments, 0, stdout=b"foreign-owner\n")
    monkeypatch.setattr(runtime.subprocess, "run", foreign)
    with pytest.raises(ValueError, match="ownership changed"):
        runtime.recover_restore()
    assert (tree(runtime.DATA), tree(runtime.CONFIG), runtime.RESTORE_STATE.read_bytes()) == before
    assert len(events) == 1 and events[0][:2] == ["docker", "inspect"]


def test_restore_uses_current_local_image_and_limits(runtime, tmp_path):
    configured(runtime)
    compose = (runtime.CONFIG / "compose.env").read_bytes()
    runtime.restore(archive(runtime, tmp_path))
    assert (runtime.DATA / "uploads/new.media").read_bytes() == b"new media"
    assert not (runtime.DATA / "uploads/old.media").exists()
    assert (runtime.CONFIG / "compose.env").read_bytes() == compose
    assert (runtime.CONFIG / "tls/key.pem").read_bytes() == b"restored private key"
    assert_no_restore_staging(runtime)


def test_restore_readiness_failure_restores_original_unit_data_and_config(runtime, tmp_path, monkeypatch):
    configured(runtime)
    before = tree(runtime.DATA), tree(runtime.CONFIG), runtime.UNIT.read_bytes()
    monkeypatch.setattr(runtime, "ready", lambda: (_ for _ in ()).throw(TimeoutError("injected readiness")))
    with pytest.raises(TimeoutError):
        runtime.restore(archive(runtime, tmp_path))
    assert (tree(runtime.DATA), tree(runtime.CONFIG), runtime.UNIT.read_bytes()) == before
    assert_no_restore_staging(runtime)
    assert runtime._events[-1] == ["systemctl", "start", "watchsync.service"]


@pytest.mark.parametrize("unsafe", ["../outside", "/absolute", "data/../../outside", "symlink", "duplicate"])
def test_unsafe_restore_refuses_before_stopping_writer(runtime, tmp_path, unsafe):
    configured(runtime)
    before = tree(runtime.DATA), tree(runtime.CONFIG), runtime.UNIT.read_bytes()
    path = tmp_path / "unsafe.tar.gz"
    with tarfile.open(path, "w:gz") as out:
        item = tarfile.TarInfo("data/file" if unsafe in {"symlink", "duplicate"} else unsafe)
        if unsafe == "symlink":
            item.type, item.linkname = tarfile.SYMTYPE, "/etc/passwd"
        out.addfile(item)
        if unsafe == "duplicate":
            out.addfile(item)
    with pytest.raises(ValueError, match="unsafe backup"):
        runtime.restore(path)
    assert (tree(runtime.DATA), tree(runtime.CONFIG), runtime.UNIT.read_bytes()) == before
    assert not runtime._events
    assert_no_restore_staging(runtime)


@pytest.mark.parametrize("checkpoint", [0, 1, 2, 3, 4, 5])
def test_sigkill_restore_recovers_at_each_publication_boundary(runtime, tmp_path, checkpoint):
    """Real killed process; 0=prepared, 1..4=renames, 5=durable commit."""
    configured(runtime)
    before = tree(runtime.DATA), tree(runtime.CONFIG), runtime.UNIT.read_bytes()
    incoming = archive(runtime, tmp_path)
    read_fd, write_fd = os.pipe()
    child = os.fork()
    if child == 0:
        os.close(read_fd)
        def pause():
            os.write(write_fd, b"ready")
            while True:
                signal.pause()
        old_write, old_rename = runtime.write_env, Path.rename
        def write(path, values):
            old_write(path, values)
            if path == runtime.RESTORE_STATE and ((checkpoint == 0 and values["PHASE"] == "prepared") or
                                                  (checkpoint == 5 and values["PHASE"] == "committed")):
                pause()
        def rename(path, target):
            nonlocal_count[0] += 1
            result = old_rename(path, target)
            if nonlocal_count[0] == checkpoint:
                pause()
            return result
        nonlocal_count = [0]
        runtime.write_env, Path.rename = write, rename
        try:
            runtime.restore(incoming)
        except BaseException:
            os._exit(91)
        os._exit(92)
    os.close(write_fd)
    reaped = False
    try:
        available, _, _ = select.select([read_fd], [], [], 10)
        assert available and os.read(read_fd, 5) == b"ready", "restore never reached requested boundary"
        os.kill(child, signal.SIGKILL)
        _, status = os.waitpid(child, 0)
        reaped = True
        assert os.WIFSIGNALED(status) and os.WTERMSIG(status) == signal.SIGKILL
        runtime.recover_restore()
        if checkpoint == 5:
            assert (runtime.DATA / "uploads/new.media").read_bytes() == b"new media"
            assert (runtime.CONFIG / "compose.env").read_bytes() == before[1]["compose.env"]
        else:
            assert (tree(runtime.DATA), tree(runtime.CONFIG), runtime.UNIT.read_bytes()) == before
        assert_no_restore_staging(runtime)
        runtime.recover_restore()  # Idempotent following restart.
    finally:
        os.close(read_fd)
        if not reaped:
            with contextlib.suppress(ProcessLookupError):
                os.kill(child, signal.SIGKILL)
            os.waitpid(child, 0)


ADAPTER = '''#!/usr/local/bin/python3
import json, os, sys, signal, subprocess
from pathlib import Path
state = Path(os.environ["MDA_LIFECYCLE_CONTROL"])
control = json.loads(state.read_text())
name, args = Path(sys.argv[0]).name, sys.argv[1:]
with Path(os.environ["MDA_LIFECYCLE_EVENTS"]).open("a") as log:
    log.write(json.dumps([name, *args]) + "\\n")
if name == "docker" and control.get("daemon_unavailable"):
    sys.exit(1)
if name == "docker" and args[0] == "inspect" and control.get("container_absent"):
    sys.exit(1)
if (name == "systemctl" and args[0] == "stop" and control.get("missing_unit_stop_error")
        and not Path("/etc/systemd/system/watchsync.service").is_file()):
    sys.exit(5)
key = name + ":" + (args[0] if args else "")
counts = control.setdefault("counts", {})
counts[key] = counts.get(key, 0) + 1
state.write_text(json.dumps(control))
failures = control.get("fail", {}).get(key, 0)
if failures or counts[key] in control.get("fail_at", {}).get(key, []):
    if failures:
        control["fail"][key] -= 1
    state.write_text(json.dumps(control))
    sys.exit(1)
if name == "mv":
    status = subprocess.run(["/usr/bin/mv", *args]).returncode
    if status: sys.exit(status)
    if control.get("pause_after") == key:
        Path(os.environ["MDA_LIFECYCLE_EVENTS"] + ".ready").write_text("ready")
        while True: signal.pause()
if name == "openssl":
    sys.exit(subprocess.run(["/usr/bin/openssl", *args]).returncode)
if name == "systemctl":
    if args[0] == "is-active": sys.exit(0 if control.get("active", True) else 3)
    if args[0] == "is-failed": sys.exit(0)
    if args[0] == "show":
        print(control.get("legacy", "") if "--property=Environment" in args else
              "LoadState=loaded\\nMemoryMax=268435456\\nTasksMax=96\\nCPUQuotaPerSecUSec=700ms")
elif name == "docker":
    if args[0] == "build" and "--iidfile" in args:
        Path(args[args.index("--iidfile") + 1]).write_text("sha256:" + "c" * 64 + "\\n")
    if args[0] == "inspect":
        if "--format" in args:
            template = args[args.index("--format") + 1]
            if "xyz.mda.service" in template: print("watchsync")
            elif ".State.Running" in template: print("true")
            else: sys.exit(2)
        else:
            print(json.dumps([{"Config": {"Labels": {"xyz.mda.service": "watchsync"}},
                               "State": {"Running": True}}]))
    if args[:2] == ["compose", "version"]: print("2.40.0")
    if args[:2] == ["image", "ls"]: print("\\n".join(control.get("images", [])))
elif name == "ufw": print("Status: inactive")
'''


@pytest.fixture
def shell_case(source, tmp_path, monkeypatch, request):
    assert Path("/.dockerenv").is_file() and Path("/mda") == REPO, "shell tests require canonical disposable Linux runner"
    assert not Path("/var/run/docker.sock").exists(), "never use a host Docker socket"
    roots = [Path("/opt/watchsync"), Path("/etc/watchsync"), Path("/var/lib/watchsync"),
             Path("/etc/nginx/watchsync.d"), Path("/etc/systemd/system/watchsync.service")]
    journals = [Path("/opt/.mda-watchsync-install.env"), Path("/var/lib/.mda-watchsync-backup.env"),
                Path("/var/lib/.mda-watchsync-restore.env")]
    assert not any(p.exists() for p in roots), "refuse preexisting service data"
    assert not any(p.exists() for p in journals), "refuse a preexisting deployment journal"
    assert not list(Path("/opt").glob(".mda-install-*"))
    def cleanup():
        for path in roots + journals + list(Path("/opt").glob(".mda-install-*")):
            if path.is_dir():
                shutil.rmtree(path)
            else:
                path.unlink(missing_ok=True)
    request.addfinalizer(cleanup)  # Registered before creating service data.
    app, config, data, nginx, unit = roots
    app.mkdir(parents=True)
    config.mkdir(parents=True)
    (data / "uploads").mkdir(parents=True)
    (nginx).mkdir(parents=True)
    unit.parent.mkdir(parents=True, exist_ok=True)
    (app / "old-source").write_bytes(b"old source must survive any unsuccessful update")
    subprocess.run(["openssl", "req", "-x509", "-newkey", "ed25519", "-nodes", "-days", "1",
                    "-subj", "/CN=example.invalid", "-keyout", str(config / "key.pem"),
                    "-out", str(config / "cert.pem")], check=True, capture_output=True)
    old_cert, old_key = (config / "cert.pem").read_bytes(), (config / "key.pem").read_bytes()
    (data / "uploads/valuable.media").write_bytes(b"durable personal media")
    (nginx / "room.conf").write_bytes(b"old nginx upstream configuration\n")
    unit.write_text("[Service]\nEnvironment=WATCHSYNC_PORT=8443\n")
    control, events = tmp_path / "control.json", tmp_path / "events.jsonl"
    control.write_text(json.dumps({"active": True, "legacy": "WATCHSYNC_LOG=DEBUG WATCHSYNC_ADMIN_SECRET='safe $secret'"}))
    binary = tmp_path / "bin"
    binary.mkdir()
    for name in ("systemctl", "docker", "apt-get", "ufw", "nginx", "journalctl", "ip", "mv", "openssl"):
        script = binary / name
        script.write_text(ADAPTER)
        script.chmod(0o755)
    monkeypatch.setenv("PATH", str(binary) + os.pathsep + os.environ["PATH"])
    monkeypatch.setenv("MDA_LIFECYCLE_CONTROL", str(control))
    monkeypatch.setenv("MDA_LIFECYCLE_EVENTS", str(events))
    # Source is copied byte for byte, never patched to satisfy the control fake.
    package = tmp_path / "package"
    shutil.copytree(source, package, ignore=shutil.ignore_patterns("venv", ".venv", "__pycache__", ".pytest_cache"))
    def execute(script, args):
        return subprocess.run(["bash", str(package / "deploy" / script), *args], capture_output=True, text=True, timeout=25)
    def update(**values):
        current = json.loads(control.read_text())
        current.update(values)
        control.write_text(json.dumps(current))
    def recorded():
        return [json.loads(line) for line in events.read_text().splitlines()] if events.exists() else []
    return SimpleNamespace(app=app, config=config, data=data, nginx=nginx, unit=unit, old_cert=old_cert, old_key=old_key,
                           execute=execute, update=update, recorded=recorded, tmp=tmp_path, package=package, events=events)


def old_state(case):
    return tree(case.app), tree(case.config), tree(case.data), case.unit.read_bytes(), tree(case.nginx)


@pytest.mark.parametrize("fault", ["build", "stop", "start"])
def test_install_failure_keeps_previous_deployment(shell_case, fault):
    case = shell_case
    before = old_state(case)
    case.update(fail={"docker:build" if fault == "build" else "systemctl:" + fault: 1})
    result = case.execute("install.sh", ["--standalone", "8443", "example.invalid", "1024"])
    assert result.returncode != 0, result.stdout + result.stderr
    assert old_state(case) == before, "failed installation discarded part of the old deployment"
    assert not list(Path("/opt").glob(".mda-install-*"))


def test_install_nginx_validation_failure_restores_previous_fragment(shell_case):
    case = shell_case
    before = old_state(case)
    site = case.tmp / "site.conf"
    original_site = "server {\n server_name example.invalid;\n ssl_certificate /some/cert;\n}\n"
    site.write_text(original_site)
    case.update(fail={"nginx:-t": 1})
    result = case.execute("install.sh", [str(site), "8123", "example.invalid", "1024"])
    assert result.returncode != 0, result.stdout + result.stderr
    assert old_state(case) == before, "rollback must restore the old nginx upstream fragment"
    assert site.read_text() == original_site


def test_install_migration_builds_before_stop_and_preserves_data_certificate(shell_case):
    case = shell_case
    data = tree(case.data)
    result = case.execute("install.sh", ["--standalone", "8443", "example.invalid", "1500"])
    assert result.returncode == 0, result.stdout + result.stderr
    assert tree(case.data) == data
    assert (case.config / "tls/cert.pem").read_bytes() == case.old_cert
    assert (case.config / "tls/key.pem").read_bytes() == case.old_key
    assert "WATCHSYNC_ADMIN_SECRET=safe $secret\n" in (case.config / "server.env").read_text()
    expected_image = "mda-watchsync:" + BUILT_IMAGE_ID.removeprefix("sha256:")[:24]
    assert "MDA_IMAGE=" + expected_image + "\n" in (case.config / "compose.env").read_text(), "runtime tag must identify the actual built image"
    events = case.recorded()
    assert (["docker", "tag", BUILT_IMAGE_ID, expected_image] in events or
            ["docker", "image", "tag", BUILT_IMAGE_ID, expected_image] in events)
    build = next(i for i, e in enumerate(events) if e[:2] == ["docker", "build"])
    stop = next(i for i, e in enumerate(events) if e[:2] == ["systemctl", "stop"])
    assert build < stop
    assert not list(Path("/opt").glob(".mda-install-*"))


def test_uninstall_stop_failure_preserves_all_files(shell_case):
    case = shell_case
    before = old_state(case)
    case.update(fail={"systemctl:disable": 1})
    result = case.execute("uninstall.sh", [str(case.tmp / "no-site")])
    assert result.returncode != 0
    assert old_state(case) == before
    assert not any(e[:2] == ["docker", "image"] for e in case.recorded())
    assert "MDA-SERVER-REMOVED" not in result.stdout


def test_uninstall_removes_only_owned_tag_scope(shell_case, source):
    case = shell_case
    (case.app / "deploy").mkdir()
    shutil.copy2(source / "deploy/docker.sh", case.app / "deploy/docker.sh")
    (case.app / "deploy/docker.sh").chmod(0o755)
    (case.config / "compose.env").write_text("MDA_IMAGE=mda-watchsync:" + "a" * 24 + "\n")
    owned = ["mda-watchsync:" + "a" * 24, "mda-watchsync:" + "b" * 24]
    case.update(images=[*owned, "unrelated:latest", "mda-watchsync:latest", "mda-watchsync:bad"])
    foreign = case.tmp / "unrelated-app"
    foreign.write_bytes(b"do not delete")
    result = case.execute("uninstall.sh", [str(case.tmp / "no-site")])
    assert result.returncode == 0, result.stdout + result.stderr
    assert "MDA-SERVER-REMOVED" in result.stdout
    assert foreign.read_bytes() == b"do not delete"
    assert not any(p.exists() for p in (case.app, case.config, case.data, case.nginx, case.unit))
    image_removals = [e for e in case.recorded() if e[:3] == ["docker", "image", "rm"]]
    assert image_removals == [["docker", "image", "rm", tag] for tag in owned]
    assert not any("prune" in e or "--force" in e or "-f" in e for e in image_removals)


def test_uninstall_missing_unit_still_requires_container_writer_stop(shell_case, source):
    """A missing unit file does not prove the already running writer exited."""
    case = shell_case
    (case.app / "deploy").mkdir()
    shutil.copy2(source / "deploy/docker.sh", case.app / "deploy/docker.sh")
    (case.app / "deploy/docker.sh").chmod(0o755)
    (case.config / "compose.env").write_text("MDA_IMAGE=mda-watchsync:" + "a" * 24 + "\n")
    case.unit.unlink()
    before = tree(case.app), tree(case.config), tree(case.data), tree(case.nginx)
    case.update(fail={"docker:compose": 1})
    result = case.execute("uninstall.sh", [str(case.tmp / "no-site")])
    assert result.returncode != 0, "uninstall must fail if the container writer cannot stop, including when the unit is missing"
    assert (tree(case.app), tree(case.config), tree(case.data), tree(case.nginx)) == before
    assert "MDA-SERVER-REMOVED" not in result.stdout


def test_uninstall_docker_daemon_failure_preserves_data(shell_case, source):
    case = shell_case
    (case.app / "deploy").mkdir()
    shutil.copy2(source / "deploy/docker.sh", case.app / "deploy/docker.sh")
    (case.app / "deploy/docker.sh").chmod(0o755)
    (case.config / "compose.env").write_text("MDA_IMAGE=mda-watchsync:" + "a" * 24 + "\n")
    before = old_state(case)
    case.update(daemon_unavailable=True)
    result = case.execute("uninstall.sh", [str(case.tmp / "no-site")])
    assert result.returncode != 0, "Docker inspect failure is not proof that the container writer stopped"
    assert old_state(case) == before
    assert "MDA-SERVER-REMOVED" not in result.stdout


def test_install_failed_rollback_stop_never_replaces_writer_source(shell_case):
    case = shell_case
    data_before = tree(case.data)
    case.update(fail_at={"systemctl:start": [1], "systemctl:stop": [2]})
    result = case.execute("install.sh", ["--standalone", "8443", "example.invalid", "1024"])
    assert result.returncode != 0
    assert tree(case.data) == data_before
    assert (case.app / "deploy/runtime.py").is_file(), "cannot replace the published source after its writer refused stop"
    transactions = list(Path("/opt").glob(".mda-install-*"))
    assert len(transactions) == 1, "failed writer stop must retain the rollback source and configuration"
    assert (transactions[0] / "old-app/old-source").read_bytes() == b"old source must survive any unsuccessful update"


def test_sigkill_install_before_source_publication_recovers_prior_deployment(shell_case):
    case = shell_case
    before = old_state(case)
    case.update(pause_after="mv:/opt/watchsync")
    child = subprocess.Popen(["bash", str(case.package / "deploy/install.sh"), "--standalone", "8443",
                              "example.invalid", "1024"], stdout=subprocess.DEVNULL,
                             stderr=subprocess.DEVNULL, start_new_session=True)
    try:
        import time
        deadline = time.monotonic() + 15
        marker = Path(str(case.events) + ".ready")
        while not marker.exists() and child.poll() is None and time.monotonic() < deadline:
            time.sleep(.02)
        assert marker.exists(), "installer never reached old-source rename boundary"
        mid_operation = old_state(case)
        for script, arguments in (("configure.sh", ["1500"]),
                                  ("uninstall.sh", [str(case.tmp / "no-site")])):
            concurrent = case.execute(script, arguments)
            assert concurrent.returncode != 0 and "Другая операция MDA" in concurrent.stderr
            assert old_state(case) == mid_operation, "concurrent administration changed an unfinished install"
        os.killpg(child.pid, signal.SIGKILL)
        assert child.wait(timeout=5) == -signal.SIGKILL
        # Retry is allowed to fail its next build, but it must first recover the
        # durable previous deployment rather than silently losing its only path.
        case.update(pause_after="", fail={"docker:build": 1})
        retry = case.execute("install.sh", ["--standalone", "8443", "example.invalid", "1024"])
        assert retry.returncode != 0
        assert old_state(case) == before, "interrupted installer was not recovered before the next operation"
        assert not list(Path("/opt").glob(".mda-install-*"))
    finally:
        if child.poll() is None:
            os.killpg(child.pid, signal.SIGKILL)
        child.wait(timeout=5)


def test_fresh_install_failure_before_unit_publication_allows_normal_retry(shell_case):
    case = shell_case
    for root in (case.app, case.config, case.data, case.nginx):
        shutil.rmtree(root)
    case.unit.unlink()
    case.update(active=False, container_absent=True, missing_unit_stop_error=True,
                fail={"openssl:req": 1})
    first = case.execute("install.sh", ["--standalone", "8443", "example.invalid", "1024"])
    assert first.returncode != 0
    assert not case.unit.exists(), "fault must occur before the candidate unit is published"
    case.update(fail={"docker:build": 1})
    retry = case.execute("install.sh", ["--standalone", "8443", "example.invalid", "1024"])
    assert retry.returncode != 0, "the retry's build failure is intentional"
    observed = {"journal": Path("/opt/.mda-watchsync-install.env").exists(),
                "transactions": len(list(Path("/opt").glob(".mda-install-*"))),
                "candidate_app": case.app.exists(),
                "builds": sum(event[:2] == ["docker", "build"] for event in case.recorded())}
    assert observed == {"journal": False, "transactions": 0, "candidate_app": False, "builds": 2}, (
        "fresh install must recover before the next normal build attempt\n" + first.stderr + retry.stderr)
    assert not tree(case.data), "failed fresh setup must not create media content"


def test_upgrade_without_explicit_room_argument_preserves_existing_byte_limit(shell_case):
    case = shell_case
    original_bytes = 1500 * 2**20 + 37
    before_data = tree(case.data)
    case.update(legacy=f"WATCHSYNC_LOG=DEBUG WATCHSYNC_MAX_FILE_BYTES={original_bytes}")
    result = case.execute("install.sh", ["--standalone", "8443", "example.invalid"])
    assert result.returncode == 0, result.stdout + result.stderr
    assert f"WATCHSYNC_MAX_FILE_BYTES={original_bytes}\n" in (case.config / "server.env").read_text(), (
        "omitting the room argument must preserve the exact previous byte limit")
    assert tree(case.data) == before_data
