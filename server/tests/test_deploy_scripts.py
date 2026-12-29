"""Portable deployment contracts; full lifecycle runs in the isolated Linux suite.

These tests never operate a live systemd service, Docker daemon or VPS. They
exercise actual runtime configuration and shell fragments with private files.
"""
from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import types
from pathlib import Path

import pytest
from packaging.requirements import Requirement
from packaging.version import Version

DEPLOY = Path(__file__).resolve().parents[1] / "deploy"
INSTALL = (DEPLOY / "install.sh").read_text(encoding="utf-8")
UNINSTALL = (DEPLOY / "uninstall.sh").read_text(encoding="utf-8")
CONFIGURE = (DEPLOY / "configure.sh").read_text(encoding="utf-8")
COMPOSE = (DEPLOY / "compose.yaml").read_text(encoding="utf-8")


def working_bash():
    candidates = [shutil.which("bash") or ""]
    git = shutil.which("git")
    if git:
        root = Path(git).resolve().parents[1]
        candidates += [str(root / "bin/bash.exe"), str(root / "usr/bin/bash.exe")]
    for candidate in candidates:
        if not candidate or not Path(candidate).is_file():
            continue
        try:
            result = subprocess.run([candidate, "-c", "echo ready"], capture_output=True, timeout=20)
        except OSError:
            continue
        if result.returncode == 0 and b"ready" in result.stdout:
            return candidate
    return ""


BASH = working_bash()
needs_bash = pytest.mark.skipif(not BASH, reason="no executable bash on this platform")


def bash(script, *arguments, env=None):
    return subprocess.run([BASH, "-c", script, "deploy-test", *arguments], capture_output=True,
                          text=True, encoding="utf-8", errors="replace", timeout=20, env=env)


@pytest.fixture
def runtime(tmp_path, monkeypatch):
    spec = importlib.util.spec_from_file_location("deployment_contract_runtime", DEPLOY / "runtime.py")
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, module)
    spec.loader.exec_module(module)
    for name in ("APP", "DATA", "CONFIG"):
        root = tmp_path / name.lower()
        root.mkdir()
        monkeypatch.setattr(module, name, root)
    monkeypatch.setattr(module, "UNIT", tmp_path / "watchsync.service")
    (module.APP / "deploy").mkdir()
    shutil.copyfile(DEPLOY / "watchsync.service", module.APP / "deploy/watchsync.service")
    if os.name == "nt":
        # POSIX directory fsync is exercised by the separate Linux lifecycle suite.
        monkeypatch.setattr(module, "sync_directory", lambda _path: None)
    pwd = types.ModuleType("pwd")
    pwd.getpwnam = lambda _name: types.SimpleNamespace(pw_uid=123, pw_gid=456)
    monkeypatch.setitem(sys.modules, "pwd", pwd)
    module.events, module.legacy = [], b""
    def run(arguments, **_kwargs):
        module.events.append(list(arguments))
        output = module.legacy if "--property=Environment" in arguments else b"LoadState=not-found\n"
        return subprocess.CompletedProcess(arguments, 0, stdout=output, stderr=b"")
    monkeypatch.setattr(module.subprocess, "run", run)
    monkeypatch.setattr(module, "ready", lambda: module.events.append(["ready"]))
    return module


def install_configuration(runtime, *, mode="standalone", room=1500, preserve=False):
    runtime.install_configuration(argparse.Namespace(
        mode=mode, port=8443 if mode == "standalone" else 8123, address="example.invalid",
        room=room, minimum=1024, image="mda-watchsync:" + "a" * 24, preserve_room_limit=preserve))
    return runtime.read_env(runtime.CONFIG / "server.env")


def assignments(script):
    return dict(re.findall(r"^([A-Z_]+)=(/[^\s\"']*)$", script, re.MULTILINE))


def test_installer_uninstaller_paths_user_and_port_agree(runtime):
    created, removed = assignments(INSTALL), assignments(UNINSTALL)
    for name in ("APP_DIR", "DATA_DIR", "NGINX_DIR", "TLS_DIR"):
        assert created[name] == removed[name]
        assert f'rm -rf "${name}"' in UNINSTALL
    assert created["UNIT"] == removed["UNIT"] == "/etc/systemd/system/watchsync.service"
    assert "id -u watchsync" in INSTALL and "useradd --system" in INSTALL
    assert "SERVICE_USER=watchsync" in UNINSTALL
    install_configuration(runtime)
    environment = runtime.read_env(runtime.CONFIG / "compose.env")
    assert (environment["MDA_UID"], environment["MDA_GID"]) == ("123", "456")
    assert "user: ${MDA_UID:?}:${MDA_GID:?}" in COMPOSE
    assert "ufw allow" in INSTALL and "ufw delete allow" in UNINSTALL
    assert UNINSTALL.index("WATCHSYNC_PORT") < UNINSTALL.index('rm -f "$UNIT"')
    checked, reported = UNINSTALL.index("Осталось на машине"), UNINSTALL.index("MDA-SERVER-REMOVED")
    assert checked < reported and "exit 1" in UNINSTALL[checked:reported]


def test_compose_resource_security_and_persistence_contract():
    for expected in ("mem_limit: ${MDA_MEMORY_LIMIT:-128m}", "cpus: ${MDA_CPU_LIMIT:-0.4}",
                     "pids_limit: ${MDA_PIDS_LIMIT:-64}", "read_only: true", "cap_drop: [ALL]",
                     "no-new-privileges:true", 'restart: "no"', "stop_grace_period: 10m"):
        assert expected in COMPOSE
    for directory in ("uploads", "diagnostics", "analytics"):
        assert f"/var/lib/watchsync/{directory}:/var/lib/watchsync/{directory}" in COMPOSE
    assert "/etc/watchsync/tls:/etc/watchsync/tls:ro" in COMPOSE and "docker.sock" not in COMPOSE


@needs_bash
@pytest.mark.parametrize("mode", ["standalone", "nginx"])
def test_both_argument_branches_survive_set_u_and_preserve_omitted_limit(mode):
    start = INSTALL.index("set -Eeuo pipefail")
    prologue = INSTALL[start:INSTALL.index("\nAPP_DIR=", start)]
    assert prologue.index('ROOM_MB=""') < prologue.index('if [[ "${1:-}"')
    arguments = ["--standalone", "8443", "example.invalid"] if mode == "standalone" else ["/etc/nginx/site", "8123", "example.invalid"]
    result = bash(prologue + '\necho "[$ROOM_MB][$MODE][${ROOM_OPTIONS[*]}]"', *arguments)
    assert result.returncode == 0, result.stderr
    assert f"[1024][{mode}][--preserve-room-limit]" in result.stdout
    explicit = bash(prologue + '\necho "[$ROOM_MB][${ROOM_OPTIONS[*]}]"', *arguments, "0")
    assert explicit.returncode == 0 and "[0][]" in explicit.stdout


@pytest.mark.parametrize("room", [0, 1024, 1500])
def test_room_megabytes_reach_runtime_env_unit_and_compose(runtime, room):
    environment = install_configuration(runtime, room=room)
    expected = str(room * 2**20)
    assert environment["WATCHSYNC_MAX_FILE_BYTES"] == expected
    assert f'Environment="WATCHSYNC_MAX_FILE_BYTES={expected}"' in runtime.UNIT.read_text()
    assert "path: /etc/watchsync/server.env" in COMPOSE and "format: raw" in COMPOSE
    assert "__METADATA__" not in runtime.UNIT.read_text()


@pytest.mark.parametrize("old_limit", ["0", str(1500 * 2**20 + 37)])
def test_omitted_limit_preserves_exact_existing_bytes(runtime, old_limit):
    runtime.legacy = f"WATCHSYNC_MAX_FILE_BYTES={old_limit}".encode()
    assert install_configuration(runtime, room=1024, preserve=True)["WATCHSYNC_MAX_FILE_BYTES"] == old_limit


def test_fresh_omitted_limit_keeps_default(runtime):
    assert install_configuration(runtime, room=1024, preserve=True)["WATCHSYNC_MAX_FILE_BYTES"] == str(1024 * 2**20)


def test_configure_reloads_restarts_checks_and_publishes_the_new_limit(runtime):
    install_configuration(runtime)
    runtime.events.clear()
    runtime.configure(1600 * 2**20)
    assert runtime.read_env(runtime.CONFIG / "server.env")["WATCHSYNC_MAX_FILE_BYTES"] == str(1600 * 2**20)
    assert f'Environment="WATCHSYNC_MAX_FILE_BYTES={1600 * 2**20}"' in runtime.UNIT.read_text()
    assert runtime.events == [["systemctl", "daemon-reload"], ["systemctl", "restart", "watchsync.service"], ["ready"]]
    assert "10#$ROOM_MB * 1024 * 1024" in CONFIGURE


def test_configure_readiness_failure_restores_old_configuration(runtime, monkeypatch):
    install_configuration(runtime)
    before = (runtime.CONFIG / "server.env").read_bytes(), runtime.UNIT.read_bytes()
    def reject():
        raise TimeoutError("readiness not acknowledged")
    monkeypatch.setattr(runtime, "ready", reject)
    with pytest.raises(TimeoutError):
        runtime.configure(1600 * 2**20)
    assert ((runtime.CONFIG / "server.env").read_bytes(), runtime.UNIT.read_bytes()) == before


@needs_bash
def test_configure_never_reports_success_after_runtime_failure():
    tail = CONFIGURE[CONFIGURE.index("python3 /opt/watchsync/deploy/runtime.py configure"):]
    result = bash('set -euo pipefail\nBYTES=1572864000\npython3() { return 1; }\n' + tail)
    assert result.returncode != 0 and "MDA-SERVER-ROOM" not in result.stdout


@needs_bash
@pytest.mark.parametrize("value", ["bad", "-1", "1234567890123"])
def test_configure_nonsense_is_refused_before_touching_files(value):
    start = CONFIGURE.index('[[ "$ROOM_MB" =~')
    validation = CONFIGURE[start:CONFIGURE.index("[[ -f /etc/watchsync", start)]
    result = bash('set -euo pipefail\nROOM_MB="$1"\nMIN_ROOM_MB=1024\n' + validation + '\necho touched', value)
    assert result.returncode != 0 and "touched" not in result.stdout


def test_configure_without_supported_server_refuses_before_touch(runtime):
    with pytest.raises(ValueError, match=r"upgrade.*Docker"):
        runtime.configure(1600 * 2**20)
    assert not list(runtime.CONFIG.iterdir()) and not runtime.UNIT.exists()


def test_minimum_is_supplied_by_the_application():
    from app import protocol
    for name, slot in (("install.sh", 5), ("configure.sh", 2)):
        script = (DEPLOY / name).read_text(encoding="utf-8")
        assert f'MIN_ROOM_MB="${{{slot}:-{protocol.MIN_ROOM_MB}}}"' in script
        assert '-lt "$MIN_ROOM_MB"' in script and "-lt 1024" not in script


def bootstrap_section():
    start = INSTALL.index("MISSING=()")
    end = INSTALL.index("\nfi\n", start) + len("\nfi\n")
    apt_check = next(line for line in INSTALL.splitlines() if line.startswith("command -v apt-get"))
    return apt_check + "\n" + INSTALL[start:end]


@pytest.mark.parametrize("name", ["install.sh", "uninstall.sh", "configure.sh"])
def test_bare_system_never_uses_unprovisioned_tools(name):
    code = "\n".join(line for line in (DEPLOY / name).read_text(encoding="utf-8").splitlines()
                     if not line.lstrip().startswith("#"))
    for tool in ("rsync", "wget", "jq", "git", "unzip", "lsof", "netstat"):
        assert not re.search(rf"\b{tool}\b", code)
    if name == "install.sh":
        assert "for package in python3 openssl curl" in bootstrap_section()
        assert "MISSING+=(iproute2)" in bootstrap_section()
        assert 'apt-get install -y -qq "${MISSING[@]}" ca-certificates' in bootstrap_section()
        assert INSTALL.index('apt-get install -y -qq "${MISSING[@]}"') < INSTALL.index("curl --fail")
    else:
        assert not re.search(r"\bcurl\b", code)


@needs_bash
@pytest.mark.parametrize("has_apt", [True, False])
def test_bare_machine_gets_missing_tools_or_explicit_system_error(tmp_path, has_apt):
    stubs = tmp_path / "bin"
    stubs.mkdir()
    log = tmp_path / "apt.log"
    for name in ("python3", "openssl"):
        (stubs / name).write_text("#!/bin/bash\nexit 0\n", newline="\n")
    if has_apt:
        (stubs / "apt-get").write_text(f'#!/bin/bash\necho "$*" >> "{log.as_posix()}"\n', newline="\n")
    for stub in stubs.iterdir():
        stub.chmod(0o700)
    # Git Bash adds its bundled curl during startup even with a restricted
    # PATH. This adapter models the intended bare OS, where curl/ip are absent.
    missing_tools = 'command() { if [[ "$1" == -v && ( "$2" == curl || "$2" == ip ) ]]; then return 1; fi; builtin command "$@"; }\n'
    result = bash("set -Eeuo pipefail\n" + missing_tools + bootstrap_section() + '\necho ready', env={"PATH": stubs.as_posix()})
    if has_apt:
        assert result.returncode == 0 and "ready" in result.stdout, result.stderr
        assert log.read_text().splitlines() == ["update -qq", "install -y -qq curl iproute2 ca-certificates"]
    else:
        assert result.returncode != 0 and "ready" not in result.stdout
        assert "Debian" in result.stderr and "Ubuntu" in result.stderr and "command not found" not in result.stderr


def test_container_runtime_does_not_require_host_virtualenv():
    assert "FROM python:3.12" in (DEPLOY / "Dockerfile").read_text()
    assert "python3 -m venv" not in INSTALL and ".venv/bin/pip" not in INSTALL


@needs_bash
def test_failure_names_its_current_step():
    tools = INSTALL[INSTALL.index("STEP="):INSTALL.index("[[ $EUID")]
    result = bash('set -Eeuo pipefail\n' + tools + '\nstep "Пробный шаг"\nfalse_tool_that_does_not_exist')
    assert result.returncode != 0
    assert "Пробный шаг" in result.stderr and "false_tool_that_does_not_exist" in result.stderr


@needs_bash
@pytest.mark.parametrize("name", ["install.sh", "uninstall.sh", "configure.sh", "docker.sh"])
def test_all_deployment_scripts_parse_as_bash(name):
    result = subprocess.run([BASH, "-n", str(DEPLOY / name)], capture_output=True)
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize("status,correct_version", [("ok", True), ("starting", True), ("ok", False)])
def test_health_ack_requires_actual_protocol_and_ready_status(runtime, monkeypatch, status, correct_version):
    from app.protocol import PROTOCOL_VERSION
    value = {"status": status, "version": PROTOCOL_VERSION if correct_version else PROTOCOL_VERSION + 1}
    class Response:
        status = 200
        def __enter__(self):
            return self
        def __exit__(self, *args):
            pass
        def read(self, limit):
            return json.dumps(value).encode()[:limit]
    monkeypatch.setattr(runtime, "build_opener", lambda *_args: types.SimpleNamespace(open=lambda *_args, **_kw: Response()))
    if status == "ok" and correct_version:
        runtime.health()
    else:
        with pytest.raises(ValueError, match="protocol not ready"):
            runtime.health()


def test_tested_aiohttp_matches_the_supported_runtime():
    import aiohttp
    requirement = next(Requirement(line) for line in (DEPLOY.parent / "requirements.txt").read_text().splitlines()
                       if line.startswith("aiohttp"))
    installed = Version(aiohttp.__version__)
    bounds = [Version(spec.version) for spec in requirement.specifier if spec.operator == ">="]
    assert installed in requirement.specifier
    assert len(bounds) == 1 and bounds[0].release[:2] == installed.release[:2]


def test_supported_aiohttp_floor_excludes_affected_parser_releases(request, tmp_path):
    source = DEPLOY.parent / "requirements.txt"
    revision = request.config.getoption("--server-baseline-revision")
    if revision:
        assert revision == "5e2aba4b6d2769808eb793f96b1dca17716e57a9"
        archive = DEPLOY.parents[1] / "Windows/work/server-dependency-evidence/requirements-5e2aba4.tar"
        assert hashlib.sha256(archive.read_bytes()).hexdigest() == archive.with_suffix(".sha256").read_text().strip()
        with tarfile.open(archive) as baseline:
            assert baseline.pax_headers["comment"] == revision
            member = baseline.extractfile("server/requirements.txt")
            assert member is not None
            source = tmp_path / "requirements.txt"
            source.write_bytes(member.read())
    requirement = next(Requirement(line) for line in source.read_text().splitlines() if line.startswith("aiohttp"))
    for affected in ("3.14.0", "3.14.1", "3.14.2", "3.14.3", "3.14.4"):
        assert Version(affected) not in requirement.specifier
    assert Version("3.14.5") in requirement.specifier
    assert Version("3.14.99") in requirement.specifier and Version("3.15.0") not in requirement.specifier


@pytest.mark.parametrize("mode", ["standalone", "nginx"])
def test_sendfile_policy_follows_actual_tls_configuration(runtime, mode):
    runtime.legacy = b"AIOHTTP_NOSENDFILE=1 WATCHSYNC_TLS_CERT=/old/cert WATCHSYNC_TLS_KEY=/old/key"
    environment = install_configuration(runtime, mode=mode)
    if mode == "standalone":
        assert environment["AIOHTTP_NOSENDFILE"] == "1"
        assert environment["WATCHSYNC_TLS_CERT"] == str(runtime.CONFIG / "tls/cert.pem")
        assert environment["WATCHSYNC_TLS_KEY"] == str(runtime.CONFIG / "tls/key.pem")
    else:
        assert not any(key in environment for key in ("AIOHTTP_NOSENDFILE", "WATCHSYNC_TLS_CERT", "WATCHSYNC_TLS_KEY"))
        assert environment["WATCHSYNC_HOST"] == "127.0.0.1"
    assert "__METADATA__" not in runtime.UNIT.read_text()
