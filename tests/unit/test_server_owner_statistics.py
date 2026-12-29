"""Owner statistics are a bounded authenticated read, with no remote mutation."""

from __future__ import annotations

import hashlib
import importlib
import json
import logging
import shlex
import sqlite3
import subprocess
import sys
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

from mediadl.services import vps_install
from tests.unit import test_ssh_resilience

ROOT = Path(__file__).resolve().parents[2]
endpoint = test_ssh_resilience.endpoint


@pytest.fixture
def owner_api(request):
    revision = request.config.getoption("--player-baseline-revision")
    if revision:
        source = subprocess.run(["git", "show", f"{revision}:src/mediadl/services/server_owner.py"],
                                cwd=ROOT, capture_output=True)
        if source.returncode:
            return None
        pytest.fail("the directed owner baseline must precede the owner collector")
    module = importlib.import_module("mediadl.services.server_owner")
    assert Path(module.__file__).resolve() == ROOT / "src/mediadl/services/server_owner.py"
    return module


def encoded(**values):
    return json.dumps({"schema": 1, "debug_enabled": True, "active_state": "active",
                       "load_state": "loaded", "sub_state": "running", "pid": 123,
                       "uptime_seconds": 120, "restarts": 2, "process_cpu_seconds": 3.5,
                       "process_rss_bytes": 1024, "service_memory_bytes": 2048,
                       "memory_limit_bytes": 4096, "tasks": 3, "tasks_limit": 4,
                       "cpu_quota_percent": 150, "disk_total_bytes": 10000,
                       "disk_used_bytes": 6000, "disk_free_bytes": 4000,
                       "media": {"bytes": 1000, "files": 4, "partial_bytes": 100, "partial_files": 1},
                       "diagnostics": {"bytes": 200, "files": 2, "partial_bytes": 50, "partial_files": 1},
                       "captured_utc": "2026-10-27T10:00:00+00:00", **values}).encode()


@pytest.mark.parametrize("debug", [False, True])
def test_owner_producer_reads_real_files_once_without_writes_or_private_names(
    owner_api, tmp_path, monkeypatch, capsys, debug,
):
    assert owner_api is not None, "published application has no authenticated owner statistics collector"
    media, reports = tmp_path / "private-media-root", tmp_path / "private-report-root"
    media.mkdir()
    reports.mkdir()
    (media / "secret-movie-title.mp4").write_bytes(b"x" * 100)
    (media / "private-upload.part").write_bytes(b"x" * 30)
    (reports / "private-report.json").write_bytes(b"x" * 12)
    before = {str(path): hashlib.sha256(path.read_bytes()).hexdigest()
              for path in tmp_path.rglob("*") if path.is_file()}
    calls = []

    def systemctl(command, **kwargs):
        calls.append((command, kwargs))
        return SimpleNamespace(returncode=0, stdout=(
            "LoadState=loaded\nActiveState=active\nSubState=running\nMainPID=0\nNRestarts=2\n"
            "ActiveEnterTimestampMonotonic=1\nMemoryCurrent=2048\nMemoryMax=infinity\n"
            "CPUQuotaPerSecUSec=1s 500ms\nTasksCurrent=3\nTasksMax=4\n"
            f"Environment=WATCHSYNC_UPLOAD_DIR={shlex.quote(str(media))} "
            f"WATCHSYNC_DIAGNOSTICS_DIR={shlex.quote(str(reports))} PRIVATE_TOKEN=hidden-token\n"
        ).encode())

    monkeypatch.setattr(subprocess, "run", systemctl)
    monkeypatch.setattr(sys, "argv", ["owner-snapshot", "1" if debug else "0"])
    exec(compile(owner_api.OWNER_SCRIPT, "<actual-owner-producer>", "exec"), {})
    raw = capsys.readouterr().out.encode()
    snapshot = owner_api.parse_snapshot(raw)
    assert len(calls) == 1 and calls[0][0][:3] == ["systemctl", "show", "watchsync.service"]
    assert calls[0][1]["timeout"] == 4 and not calls[0][1].get("shell")
    assert ("CPUUsageNSec" in calls[0][0][-1]) is debug
    assert snapshot["media"] == {"bytes": 130, "files": 2, "partial_bytes": 30,
                                  "partial_files": 1, "incomplete": False}
    assert snapshot["diagnostics"]["bytes"] == 12 and snapshot["debug_enabled"] is debug
    assert snapshot["cpu_quota_percent"] == 150 and snapshot["memory_unlimited"] is True
    assert all(secret.encode() not in raw for secret in (
        "secret-movie-title", "private-upload", "private-report", "hidden-token", str(media), str(reports),
    ))
    after = {str(path): hashlib.sha256(path.read_bytes()).hexdigest()
             for path in tmp_path.rglob("*") if path.is_file()}
    assert before == after, "read-only owner snapshot changed remote file content or names"


@pytest.mark.parametrize("value", [None, True, -1, float("nan"), float("inf"), "private-token", 2**80])
def test_owner_reader_rejects_invalid_metrics_without_forwarding_untrusted_text(owner_api, value):
    assert owner_api is not None
    result = owner_api.parse_snapshot(encoded(pid=value, process_rss_bytes=value,
                                             active_state="<script>private-token</script>",
                                             captured_utc="private-token", private_token="private-token"))
    assert result["pid"] is None and result["process_rss_bytes"] is None
    assert result["active_state"] == "unknown" and result["captured_utc"] == ""
    assert "private-token" not in repr(result)
    assert any(not row["known"] and row["value"] == "Нет данных" for row in result["rows"])


@pytest.mark.parametrize("raw", [b"[]", b"not JSON", b'{"schema":true}', b'{"schema":2}', b"x" * 16385])
def test_owner_reader_refuses_unknown_or_unbounded_envelopes(owner_api, raw):
    assert owner_api is not None
    with pytest.raises(vps_install.InstallError):
        owner_api.parse_snapshot(raw)


def test_owner_rows_distinguish_unknown_zero_incomplete_and_debug_requirements(owner_api):
    assert owner_api is not None
    info = owner_api.parse_snapshot(encoded(debug_enabled=False, disk_free_bytes=0,
                                            media={"bytes": 10, "partial_bytes": 3, "incomplete": True}))
    debug_rows = [row for row in info["rows"] if row["requiredLevel"] == "DEBUG"]
    assert debug_rows and all(not row["known"] and "DEBUG" in row["value"] for row in debug_rows)
    assert next(row for row in info["rows"] if row["label"] == "Диск: свободно")["known"]
    partial = next(row for row in info["rows"] if row["label"] == "Временные медиа")
    assert partial["known"] and partial["value"].startswith("Не менее ")
    missing = owner_api.parse_snapshot(encoded(load_state="not-found", active_state="unknown"))
    assert missing["rows"][0]["value"] == "Служба не установлена"
    detailed = owner_api.parse_snapshot(encoded())
    assert all(row["known"] for row in detailed["rows"] if row["requiredLevel"] == "DEBUG")
    assert all("%" not in row["value"] for row in detailed["rows"] if "CPU процесса" in row["label"])


class Channel:
    def __init__(self, raw, *, status=0, hold=False):
        self.raw, self.offset, self.status, self.hold = raw, 0, status, hold
        self.entered = threading.Event()
        self.closed = False

    def recv_ready(self):
        self.entered.set()
        return not self.hold and self.offset < len(self.raw)

    def recv(self, count):
        data = self.raw[self.offset:self.offset + count]
        self.offset += len(data)
        return data

    def exit_status_ready(self):
        return not self.hold

    def recv_exit_status(self):
        return self.status

    def close(self):
        self.closed = True


class Connection:
    def __init__(self, channel):
        self.channel = channel
        self.commands, self.password_input = [], []

    def exec_command(self, command, **kwargs):
        self.commands.append((command, kwargs))
        return SimpleNamespace(write=self.password_input.append, flush=lambda: None), SimpleNamespace(channel=self.channel), None

    def open_sftp(self):
        pytest.fail("owner read unexpectedly requested an SFTP write channel")


@pytest.mark.parametrize("user", ["root", "ordinary-user"])
def test_owner_ssh_read_uses_one_quoted_command_and_password_only_on_sudo_stdin(owner_api, user, caplog):
    assert owner_api is not None
    caplog.set_level(logging.DEBUG, logger=owner_api.__name__)
    channel = Channel(encoded())
    connection = Connection(channel)
    owner = owner_api.VpsOwnerSnapshot(vps_install.Target("offline.invalid", user))
    result = owner.run("temporary-private-password", client=connection)
    assert result["pid"] == 123 and channel.closed and len(connection.commands) == 1
    command, kwargs = connection.commands[0]
    assert kwargs["timeout"] == 15 and "temporary-private-password" not in command
    words = shlex.split(command)
    start = words.index("python3")
    assert words[start + 1] == "-c" and words[start + 2] == owner_api.OWNER_SCRIPT
    assert words[start + 3] == "1"
    assert connection.password_input == ([] if user == "root" else ["temporary-private-password\n"])
    assert "temporary-private-password" not in caplog.text and "offline.invalid" not in caplog.text
    assert "owner_snapshot" in caplog.text and "owner_measurement" in caplog.text


def test_disabled_owner_level_does_not_connect_or_write_password(owner_api, caplog):
    assert owner_api is not None
    caplog.set_level(logging.WARNING, logger=owner_api.__name__)
    connection = Connection(Channel(encoded()))
    owner = owner_api.VpsOwnerSnapshot(vps_install.Target("offline.invalid"))
    with pytest.raises(vps_install.InstallError, match="INFO"):
        owner.run("temporary-private-password", client=connection)
    assert not connection.commands and not connection.password_input


@pytest.mark.parametrize("failure", ["oversized", "remote-status", "cancel"])
def test_owner_channel_is_closed_on_refusal_and_cancellation(owner_api, caplog, failure):
    assert owner_api is not None
    caplog.set_level(logging.INFO, logger=owner_api.__name__)
    channel = Channel(b"x" * (owner_api.MAX_SNAPSHOT_BYTES + 1) if failure == "oversized" else encoded(),
                      status=2 if failure == "remote-status" else 0, hold=failure == "cancel")
    connection = Connection(channel)
    owner = owner_api.VpsOwnerSnapshot(vps_install.Target("offline.invalid"))
    errors = []

    def run():
        try:
            owner.run("private-password", client=connection)
        except BaseException as error:
            errors.append(error)

    thread = threading.Thread(target=run)
    thread.start()
    try:
        assert channel.entered.wait(3)
        if failure == "cancel":
            owner.cancel()
        thread.join(3)
        assert not thread.is_alive() and len(errors) == 1
        assert isinstance(errors[0], vps_install.InstallError) and channel.closed
        assert channel.offset <= owner_api.MAX_SNAPSHOT_BYTES + 1
    finally:
        owner.cancel()
        thread.join(3)


def test_owner_reuses_real_ssh_host_key_gate_before_sending_credentials(owner_api, endpoint, tmp_path, caplog):
    assert owner_api is not None
    caplog.set_level(logging.INFO, logger=owner_api.__name__)
    owner = owner_api.VpsOwnerSnapshot(endpoint.target, known_hosts=vps_install.KnownHosts(tmp_path / "empty-hosts.json"))
    with pytest.raises(vps_install.UntrustedHostKeyError):
        owner.run("private-password-never-authenticated")
    assert endpoint.auth_seen == 0
    assert "private-password" not in caplog.text


@pytest.mark.parametrize("shutdown", [False, True])
def test_owner_qt_task_serializes_work_clears_password_and_discards_shutdown_delivery(
    owner_api, monkeypatch, qtbot, shutdown,
):
    assert owner_api is not None
    entered, release = threading.Event(), threading.Event()
    calls, results, failures = [], [], []
    gui_thread = threading.get_ident()

    def remote_boundary(remote, password):
        calls.append((remote._target.host, threading.get_ident(), password))
        entered.set()
        assert release.wait(5)
        return owner_api.parse_snapshot(encoded())

    monkeypatch.setattr(owner_api.VpsOwnerSnapshot, "run", remote_boundary)
    installer = vps_install.VpsInstaller()
    installer.ownerSnapshotReady.connect(lambda value: results.append((value, threading.get_ident(), installer.busy)))
    installer.failed.connect(failures.append)
    try:
        installer.inspectServer("offline.invalid", "root", "private-password")
        qtbot.waitUntil(entered.is_set)
        task = installer._task
        installer.inspectServer("another.invalid", "root", "second-password")
        assert len(calls) == 1 and installer.busy
        assert calls[0][1] != gui_thread
        if shutdown:
            installer.shutdown()
            assert task._password == ""
        release.set()
        assert installer._pool.waitForDone(5000)
        qtbot.wait(10)
        assert task._password == "" and not failures
        if shutdown:
            assert not results
            installer.inspectServer("after-close.invalid", "root", "third-password")
            assert len(calls) == 1
        else:
            qtbot.waitUntil(lambda: not installer.busy)
            assert len(results) == 1 and results[0][1:] == (gui_thread, True)
    finally:
        release.set()
        installer.shutdown()
        assert installer._pool.waitForDone(5000)


def test_authenticated_running_owner_counts_public_key_once_without_private_identity(
    owner_api, tmp_path, monkeypatch, caplog,
):
    from mediadl.services import statistics

    assert owner_api is not None, "published application has no authenticated owner statistics collector"
    monkeypatch.setattr(logging.getLogger(), "level", logging.INFO)
    monkeypatch.setattr(logging.getLogger(owner_api.__name__), "level", logging.INFO)
    caplog.set_level(logging.INFO)
    archive = statistics.ArchiveHandler(tmp_path / "owner.sqlite", track_activity=False, interval_seconds=0.01)
    monkeypatch.setattr(statistics, "get_archive", lambda: archive)

    def read(*, key=b"controlled-public-key-one", authenticated=True, **fields):
        connection = Connection(Channel(encoded(**fields)))
        connection.get_transport = lambda: SimpleNamespace(
            is_authenticated=lambda: authenticated,
            get_remote_server_key=lambda: SimpleNamespace(asbytes=lambda: key),
        )
        owner = owner_api.VpsOwnerSnapshot(vps_install.Target("private-owner.invalid"))
        result = owner.run("private-owner-password", client=connection)
        assert result["schema"] == 1

    try:
        read(authenticated=False)
        read(active_state="inactive")
        read(pid=0)
        assert archive.drain(5) and archive.snapshot()["playback"] == {}
        read()
        read()
        read(key=b"controlled-public-key-two")
        assert archive.drain(5) and archive.snapshot()["playback"]["owner_servers"] == 2
        with sqlite3.connect(archive.path) as conn:
            identities = conn.execute("SELECT id FROM feature_events WHERE kind='owner_verified'").fetchall()
        assert len(identities) == 2
        assert all(len(row[0]) == 32 and set(row[0]) <= set("0123456789abcdef") for row in identities)
        assert not any(secret in caplog.text for secret in (
            "private-owner.invalid", "private-owner-password", "controlled-public-key",
        ))
    finally:
        archive.begin_shutdown()
        assert archive.drain(5)
        archive.close()
        assert archive.drained
