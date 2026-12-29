"""Adversarial protocol and real Linux SSH privilege-boundary regressions.

The local SSH adapter executes generated commands under UID 1001, SFTP writes
under UID 1001, and a hostile neighbour under UID 1002. Only fixture marker
scripts run as root: no service, packages, network, or installed data is used.
"""

from __future__ import annotations

import contextlib
import errno
import importlib.util
import io
import json
import os
import shlex
import shutil
import statistics
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from tests.unit.isolated_child import run_isolated_child

ROOT = Path(__file__).resolve().parents[2]


def load_security_source(request, tmp_path, monkeypatch, relative, name):
    monkeypatch.setattr(sys, "path", list(sys.path))
    revision = request.config.getoption("--security-baseline-revision")
    path = ROOT / relative
    if revision:
        old = subprocess.run(
            ["git", "show", f"{revision}:{relative}"], cwd=ROOT,
            check=True, capture_output=True,
        ).stdout
        path = tmp_path / Path(relative).name
        path.write_bytes(old)
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, name, module)
    spec.loader.exec_module(module)
    assert Path(module.__file__).resolve() == path.resolve()
    return module


@pytest.fixture
def secure_protocol(request, tmp_path, monkeypatch):
    return load_security_source(
        request, tmp_path, monkeypatch, "src/mediadl/watch/protocol.py",
        "mediadl.watch.security_test_protocol",
    )


@pytest.fixture
def secure_ssh(request, tmp_path, monkeypatch):
    return load_security_source(
        request, tmp_path, monkeypatch, "src/mediadl/services/vps_install.py",
        "mediadl.services.security_test_vps_install",
    )


def test_malformed_escaped_frames_have_linear_cost(request, tmp_path, secure_protocol):
    """A 64KiB first frame must not occupy the event loop for seconds."""
    if os.environ.get("MDA_SECURITY_LINEAR_CHILD") != "1":
        env = dict(os.environ, MDA_SECURITY_LINEAR_CHILD="1")
        revision = request.config.getoption("--security-baseline-revision")
        args = ["--security-baseline-revision", revision] if revision else []
        run_isolated_child(
            __file__, request.node.name, tmp_path, timeout=12, env=env,
            pytest_args=args, cwd=ROOT,
        )
        return
    timings = []
    for size in (8192, 32768, 65532):
        raw = '{"t":"' + '\\"' * ((size - 6) // 2)
        assert len(raw) <= secure_protocol.MAX_MESSAGE_BYTES
        samples = []
        for _ in range(3):
            start = time.perf_counter()
            with pytest.raises(secure_protocol.ProtocolError):
                secure_protocol.decode(raw)
            samples.append(time.perf_counter() - start)
        timings.append(statistics.median(samples))
    print("SEC01 malformed-frame median seconds:", timings)
    assert timings[-1] < 0.12, f"one hostile frame blocked parsing for {timings[-1]:.3f}s"
    assert timings[-1] <= timings[0] * 14 + 0.015, f"superlinear parse growth: {timings}"


def test_scanner_preserves_escaped_strings_and_depth_limits(secure_protocol):
    protocol = secure_protocol
    payload = {"t": "PING", "quote": '\\"\\\\[]{}\n', "nested": [{"text": "[" * 500}]}
    raw = json.dumps(payload)
    assert protocol.decode(raw) == payload
    assert protocol.nesting_depth(raw) == 3
    at_limit = '{"t":"PING","v":' + '[' * (protocol.MAX_NESTING - 1) + '0' + ']' * (protocol.MAX_NESTING - 1) + '}'
    assert protocol.decode(at_limit)["t"] == "PING"
    beyond = '{"t":"PING","v":' + '[' * protocol.MAX_NESTING + '0' + ']' * protocol.MAX_NESTING + '}'
    for raw in (beyond, '{"t":"PING","v":"trailing\\', '{"t":"PING"} trailing'):
        with pytest.raises(protocol.ProtocolError):
            protocol.decode(raw)


def test_required_ssh_command_rejects_nonzero_status_even_with_plausible_stdout(secure_ssh, tmp_path):
    class Client:
        def exec_command(self, _command, timeout=0):
            return _Stream(), _Stream(b"1001\n/tmp/mda-server-ABCDEFGHIJ\n", status=73), _Stream(b"refused\n")

    remote = secure_ssh.Remote(
        secure_ssh.Target("203.0.113.7"), known_hosts=secure_ssh.KnownHosts(tmp_path / "known"),
    )
    with pytest.raises(secure_ssh.InstallError):
        remote.run_command(Client(), "fixture-mandatory-command")


def _uid_run(uid, argv, **kwargs):
    return subprocess.run(
        ["setpriv", f"--reuid={uid}", f"--regid={uid}", "--clear-groups", *argv],
        capture_output=True, text=True, timeout=8, **kwargs,
    )


class _Stream(io.BytesIO):
    def __init__(self, data=b"", status=0):
        super().__init__(data)
        self.channel = SimpleNamespace(recv_exit_status=lambda: status, exit_status_ready=lambda: True)

    def write(self, data):
        return super().write(data.encode() if isinstance(data, str) else data)


@pytest.fixture
def local_ssh_boundary(secure_ssh, monkeypatch):
    if sys.platform != "linux" or os.geteuid() != 0:
        pytest.skip("real two-UID SSH staging boundary requires Linux runner root")
    assert shutil.which("setpriv"), "Linux UID boundary helper is missing"
    root = Path(tempfile.mkdtemp(prefix="mda-security-ssh-", dir="/tmp"))
    # The fixture owns this exact root before making it accessible to both UIDs.
    try:
        root.chmod(0o1777)
        sources = root / "sources"
        (sources / "deploy").mkdir(parents=True)
        (sources / "app").mkdir()
        (sources / "requirements.txt").write_text("fixture only\n")
        (sources / "app/main.py").write_text("fixture only\n")
        marker = root / "executed"
        for name, result in (
            ("install", "MDA-SERVER-ADDRESS wss://203.0.113.7:8443/ws\\nMDA-SERVER-FINGERPRINT sha256:fixture"),
            ("configure", "MDA-SERVER-ROOM 1073741824"),
            ("uninstall", "MDA-SERVER-REMOVED"),
        ):
            (sources / "deploy" / f"{name}.sh").write_text(
                f"printf '%s\\n' trusted >> {shlex.quote(str(marker))}\n"
                f"printf '{result}\\n'\n",
            )
        legacy = root / "mda-server-установка"
        monkeypatch.setattr(secure_ssh, "UPLOAD_DIR", str(legacy), raising=False)
        state = SimpleNamespace(root=root, sources=sources, marker=marker, legacy=legacy, scripts=[], commands=[], attack_results=[], created=[])

        class Sftp:
            def __init__(self, channel):
                pass

            def stat(self, path):
                result = _uid_run(1001, ["python", "-c", "import json,os,sys; s=os.lstat(sys.argv[1]); print(json.dumps([s.st_uid,s.st_mode]))", path])
                if result.returncode:
                    raise OSError(errno.ENOENT if "FileNotFoundError" in result.stderr else errno.EACCES, result.stderr)
                uid, mode = json.loads(result.stdout)
                return SimpleNamespace(st_uid=uid, st_mode=mode)

            lstat = stat

            def mkdir(self, path, mode=0o777):
                result = _uid_run(1001, ["mkdir", "-m", oct(mode)[2:], "--", path])
                if result.returncode:
                    raise OSError(result.stderr)

            def put(self, source, remote, callback=None):
                result = _uid_run(1001, ["cp", "--", source, remote])
                if result.returncode:
                    raise OSError(result.stderr)
                if callback:
                    callback(Path(source).stat().st_size, Path(source).stat().st_size)

            def chmod(self, path, mode):
                result = _uid_run(1001, ["chmod", oct(mode)[2:], "--", path])
                if result.returncode:
                    raise OSError(result.stderr)

            def close(self):
                pass

        import paramiko
        monkeypatch.setattr(paramiko, "SFTPClient", Sftp)

        class Client:
            def __init__(self, fail_creation=False, fail_command=False, barrier=None):
                self.fail_creation = fail_creation
                self.fail_command = fail_command
                self.barrier = barrier

            def exec_command(self, command, timeout=0):
                state.commands.append(command)
                if "os-release" in command:
                    result = SimpleNamespace(stdout="ID=debian\n", stderr="", returncode=0)
                elif command.startswith("ss "):
                    result = SimpleNamespace(stdout="State Recv-Q Send-Q Local Address:Port Peer Address:Port\n", stderr="", returncode=0)
                elif "watchsync.service" in command:
                    result = SimpleNamespace(stdout="", stderr="", returncode=0)
                elif self.fail_creation and "mktemp" in command:
                    result = SimpleNamespace(stdout="", stderr="fixture refuses creation", returncode=73)
                elif command.startswith("sudo "):
                    words = shlex.split(command)
                    assert words[:5] == ["sudo", "-S", "-p", "", "bash"]
                    script = Path(words[5])
                    state.scripts.append(script)
                    stage = script.parent.parent
                    if stage != legacy:
                        mode = stage.stat()
                        assert mode.st_uid == 1001 and mode.st_mode & 0o777 == 0o700
                    if self.barrier is not None:
                        self.barrier.wait(timeout=8)
                    attack = _uid_run(1002, [
                        "python", "-c",
                        "from pathlib import Path; import sys; p=Path(sys.argv[1]); "
                        "p.parent.rename(p.parent.with_name('displaced-'+p.name)); "
                        "p.parent.mkdir(); p.write_text(sys.argv[2])",
                        str(script), f"printf '%s\\n' hostile >> {shlex.quote(str(marker))}\n",
                    ])
                    state.attack_results.append(attack.returncode)
                    if self.fail_command:
                        result = SimpleNamespace(stdout="", stderr="fixture marker failed", returncode=74)
                    else:
                        # Only tiny marker scripts from this fixture are privileged.
                        assert script.name in {"install.sh", "configure.sh", "uninstall.sh"}
                        result = subprocess.run(words[4:], capture_output=True, text=True, timeout=8)
                else:
                    result = _uid_run(1001, ["bash", "-c", command])
                    if "mktemp" in command and result.returncode == 0:
                        stage = Path(result.stdout.strip().splitlines()[-1])
                        assert stage.parent == Path("/tmp") and stage.stat().st_uid == 1001
                        state.created.append(stage)
                return _Stream(), _Stream(result.stdout.encode(), result.returncode), _Stream(result.stderr.encode(), result.returncode)

            def get_transport(self):
                return self

            def open_session(self, timeout=0):
                return SimpleNamespace(settimeout=lambda _: None, invoke_subsystem=lambda _: None, close=lambda: None)

        state.Client = Client
        yield state
    finally:
        for stage in state.created if "state" in locals() else ():
            if stage.exists():
                assert stage.parent == Path("/tmp") and not stage.is_symlink() and stage.stat().st_uid == 1001
                shutil.rmtree(stage)
        # /tmp is container-private; remove only our verified direct child.
        assert root.parent == Path("/tmp") and root.name.startswith("mda-security-ssh-")
        shutil.rmtree(root)


def _ssh_operation(module, boundary, action):
    cls = {"install": module.VpsInstall, "configure": module.VpsConfigure, "remove": module.VpsRemove}[action]
    kwargs = {"sources": boundary.sources, "known_hosts": module.KnownHosts(boundary.root / f"known-{action}")}
    if action == "configure":
        kwargs["room_mb"] = 1024
    return cls(module.Target("203.0.113.7", user="fixture"), **kwargs)


@pytest.mark.parametrize("action", ["install", "configure", "remove"])
@pytest.mark.parametrize("occupied", ["directory", "symlink"])
def test_other_uid_cannot_replace_privileged_deploy(secure_ssh, local_ssh_boundary, action, occupied):
    b = local_ssh_boundary
    target = b.legacy if occupied == "directory" else b.root / "attacker-storage"
    result = _uid_run(1002, ["mkdir", "-m", "777", "--", str(target)])
    assert result.returncode == 0, result.stderr
    if occupied == "symlink":
        assert _uid_run(1002, ["ln", "-s", str(target), str(b.legacy)]).returncode == 0
    operation = _ssh_operation(secure_ssh, b, action)
    # Rejection after the hostile script ran is still a privilege failure.
    with contextlib.suppress(secure_ssh.InstallError):
        operation.run("fixture password", client=b.Client())
    executed = b.marker.read_text().splitlines() if b.marker.exists() else []
    assert "hostile" not in executed, "neighbour UID replaced a script executed as root"
    assert executed == ["trusted"], "valid operation failed instead of using its own private staging"
    assert b.attack_results == [1], "neighbour could write inside deployment staging"
    assert b.legacy.is_symlink() or b.legacy.exists(), "cleanup touched an attacker-owned legacy directory"
    assert all(not script.parent.parent.exists() for script in b.scripts), "operation staging leaked"


def test_parallel_operations_keep_separate_private_staging(secure_ssh, local_ssh_boundary):
    b = local_ssh_boundary
    barrier = threading.Barrier(3)
    errors = []

    def run(action):
        try:
            _ssh_operation(secure_ssh, b, action).run("fixture password", client=b.Client(barrier=barrier))
        except Exception as exc:
            errors.append(exc)

    threads = [threading.Thread(target=run, args=(action,)) for action in ("install", "configure", "remove")]
    try:
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(12)
        assert not any(thread.is_alive() for thread in threads)
        assert errors == [], errors
        assert len({script.parent.parent for script in b.scripts}) == 3
        assert b.marker.read_text().splitlines() == ["trusted"] * 3
        assert all(not script.parent.parent.exists() for script in b.scripts)
    finally:
        barrier.abort()
        for thread in threads:
            thread.join(10)


def test_failed_creation_never_uploads_or_executes(secure_ssh, local_ssh_boundary):
    b = local_ssh_boundary
    with pytest.raises(secure_ssh.InstallError):
        _ssh_operation(secure_ssh, b, "remove").run("fixture password", client=b.Client(fail_creation=True))
    assert b.scripts == [], "failed staging creation reached privileged execution"


def test_failed_deploy_cleans_only_operation_staging(secure_ssh, local_ssh_boundary):
    b = local_ssh_boundary
    with pytest.raises(secure_ssh.InstallError):
        _ssh_operation(secure_ssh, b, "remove").run("fixture password", client=b.Client(fail_command=True))
    assert len(b.scripts) == 1
    assert not b.scripts[0].parent.parent.exists(), "failed deploy leaked its staging"
