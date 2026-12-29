"""Export only the installed server's bounded service journal over trusted SSH."""

from __future__ import annotations

import contextlib
import io
import json
import logging
import shlex
import subprocess
import sys
import time
import zipfile
from pathlib import Path
from types import SimpleNamespace

import pytest
from PySide6.QtCore import QCoreApplication

from mediadl.services import vps_install
from mediadl.services.vps_install import InstallError, KnownHosts, Target, UntrustedHostKeyError

LIMIT = 5 * 1024 * 1024
REPORT_LIMIT = 33 * 1024 * 1024
TOTAL_LIMIT = 40 * 1024 * 1024
HOST = "203.0.113.7"
PASSWORD = "учебный-пароль-не-сохранять"


class _Output(io.BytesIO):
    def __init__(self, data: bytes, status: int = 0, *, report: bool = False,
                 broken: bool = False) -> None:
        super().__init__(data)
        self.channel = SimpleNamespace(recv_exit_status=lambda: status, close=lambda: None)
        self.max_read = REPORT_LIMIT + 1 if report else LIMIT + 1
        self.broken = broken

    def read(self, size: int = -1) -> bytes:
        assert 0 <= size <= self.max_read, "журнал читается без ограничения размера"
        if self.broken:
            raise OSError("SSH stream broke")
        return super().read(size)

    def readline(self, size: int = -1) -> bytes:
        assert 0 <= size <= self.max_read, "журнал читается по строкам без предела"
        return super().readline(size)


class _Ssh:
    def __init__(self, journal: bytes, status: int = 0, *, reports: bytes = b"",
                 report_status: int = 0, report_broken: bool = False) -> None:
        self.journal = journal
        self.status = status
        self.reports = reports
        self.report_status = report_status
        self.report_broken = report_broken
        self.commands: list[tuple[str, float]] = []
        self.closed = False

    def exec_command(self, command: str, timeout: float = 0):
        self.commands.append((command, timeout))
        if len(self.commands) == 1:
            return io.BytesIO(), _Output(self.journal, self.status), _Output(b"failure\n")
        assert len(self.commands) == 2, "экспорт выполнил лишнюю удалённую команду"
        return (io.BytesIO(), _Output(self.reports, self.report_status,
                                      report=True, broken=self.report_broken),
                _Output(b"diagnostic failure\n"))

    def close(self) -> None:
        self.closed = True


def _exporter(tmp_path: Path):
    assert hasattr(vps_install, "VpsLogs"), "нет выгрузки журнала сервера"
    return vps_install.VpsLogs(
        Target(HOST), known_hosts=KnownHosts(tmp_path / "known_hosts.json")
    )


def test_export_reads_only_watchsync_journal_and_keeps_user_logs_separate(tmp_path, caplog):
    """The downloaded file contains server journal entries, not local client logs."""
    user_logs = tmp_path / "user_logs"
    user_logs.mkdir()
    (user_logs / "mda.log").write_text("local private journal\n", encoding="utf-8")
    destination = tmp_path / "server_logs" / "watchsync.log"
    ssh = _Ssh(b"2026-10-07 watchsync started\n")

    with caplog.at_level(logging.INFO, logger="mediadl.services.vps_install"):
        result = _exporter(tmp_path).run(PASSWORD, destination, client=ssh)

    assert result == destination
    assert "2026-10-07 watchsync started\n" in destination.read_text(encoding="utf-8")
    with zipfile.ZipFile(destination.with_suffix(".zip")) as archive:
        assert archive.read("server.log") == b"2026-10-07 watchsync started\n"
        assert json.loads(archive.read("report-index.json"))["reports"] == []
    assert (user_logs / "mda.log").read_text(encoding="utf-8") == "local private journal\n"
    assert len(ssh.commands) == 2
    command, timeout = ssh.commands[0]
    assert "journalctl" in command and "watchsync.service" in command
    shell = shlex.split(command)
    assert shell[:2] == ["sh", "-c"] and len(shell) == 4
    assert shell[3] == "2>&1"
    assert shell[2].startswith("if test -f /etc/watchsync/compose.env; then ")
    assert "/opt/watchsync/deploy/docker.sh logs; else " in shell[2]
    assert shell[2].endswith("journalctl -u watchsync.service -n 2000 --no-pager --output=short-iso; fi")
    assert "user" not in command.lower() and "mda.log" not in command
    assert PASSWORD not in command
    assert timeout > 0
    report_command, report_timeout = ssh.commands[1]
    assert "python" in report_command
    assert "/var/lib/watchsync/diagnostics" in report_command
    assert PASSWORD not in report_command
    assert report_timeout > 0
    assert not ssh.closed, "чужое SSH-соединение закрыто выгрузкой"
    assert PASSWORD not in caplog.text
    assert "watchsync started" not in caplog.text


def test_reports_are_separate_section_bounded_sanitized_and_not_logged(tmp_path, caplog):
    marker = "client-diagnostic-private-marker"
    remote = (
        f'=== report abc ===\n{{"id":"abc","error":"{marker} '
        f'{PASSWORD} https://example.invalid/private?token=private-token"}}\n'
    ).encode()
    ssh = _Ssh(b"2026-10-07 watchsync started\n", reports=remote)
    destination = tmp_path / "server_logs" / "watchsync.log"

    with caplog.at_level(logging.INFO, logger="mediadl.services.vps_install"):
        _exporter(tmp_path).run(PASSWORD, destination, client=ssh)

    content = destination.read_text(encoding="utf-8")
    assert "watchsync started" in content
    assert "Пользовательские отчёты" in content
    assert "abc" in content and marker in content
    assert content.index("watchsync started") < content.index("Пользовательские отчёты")
    assert PASSWORD not in content
    assert "private-token" not in content and "/private" not in content
    assert marker not in caplog.text
    assert destination.stat().st_size <= TOTAL_LIMIT


def test_old_server_without_diagnostics_directory_still_exports_service_journal(tmp_path):
    destination = tmp_path / "server_logs" / "watchsync.log"
    ssh = _Ssh(b"service journal\n", reports=b"")

    _exporter(tmp_path).run(PASSWORD, destination, client=ssh)

    assert "service journal\n" in destination.read_text(encoding="utf-8")
    assert len(ssh.commands) == 2
    with zipfile.ZipFile(destination.with_suffix(".zip")) as archive:
        assert archive.read("server.log") == b"service journal\n"
        assert json.loads(archive.read("report-index.json"))["reports"] == []
        assert not any(name.startswith("reports/") for name in archive.namelist())


@pytest.mark.parametrize("ssh", [
    "oversize", "status", "stream",
])
def test_report_overflow_or_ssh_failure_never_publishes_partial_export(tmp_path, ssh):
    if ssh == "oversize":
        ssh = _Ssh(b"service\n", reports=b"x" * (REPORT_LIMIT + 1))
    elif ssh == "status":
        ssh = _Ssh(b"service\n", reports=b"partial", report_status=1)
    else:
        ssh = _Ssh(b"service\n", reports=b"partial", report_broken=True)
    destination = tmp_path / "server_logs" / "watchsync.log"
    destination.parent.mkdir()
    destination.write_bytes(b"previous complete export")

    with pytest.raises((InstallError, OSError)):
        _exporter(tmp_path).run(PASSWORD, destination, client=ssh)

    assert destination.read_bytes() == b"previous complete export"
    assert list(destination.parent.iterdir()) == [destination]


def test_size_limit_applies_after_password_masking(tmp_path):
    destination = tmp_path / "server_logs" / "watchsync.log"
    destination.parent.mkdir()
    destination.write_bytes(b"previous complete export")
    # 3 MiB of one-character password fit the raw 33 MiB report limit, but
    # replacing each occurrence with the mask expands the final text beyond 40 MiB.
    ssh = _Ssh(b"service\n", reports=b"x" * (3 * 1024 * 1024))

    with pytest.raises(InstallError):
        _exporter(tmp_path).run("x", destination, client=ssh)

    assert destination.read_bytes() == b"previous complete export"
    assert list(destination.parent.iterdir()) == [destination]


def test_remote_report_script_reads_only_valid_regular_json_files(tmp_path):
    root = tmp_path / "remote-diagnostics"
    root.mkdir()
    report_id = "report-A_7"
    (root / f"{report_id}.json").write_text('{"id":"safe"}', encoding="utf-8")
    (root / "invalid!.json").write_text('{"id":"wrong-name"}', encoding="utf-8")
    outside = tmp_path / "outside.json"
    outside.write_text('{"id":"outside-secret"}', encoding="utf-8")
    link = root / ("b" * 32 + ".json")
    # Creating symlinks needs a privilege on some Windows runners.
    with contextlib.suppress(OSError):
        link.symlink_to(outside)
    script = vps_install.SERVER_REPORT_SCRIPT.replace(
        "Path('/var/lib/watchsync/diagnostics')", f"Path({str(root.as_posix())!r})",
    )
    result = subprocess.run(
        [sys.executable, "-c", script], capture_output=True, text=True, timeout=10,
    )

    assert result.returncode == 0, result.stderr
    assert report_id in result.stdout and '"safe"' in result.stdout
    assert "wrong-name" not in result.stdout and "outside-secret" not in result.stdout


def test_export_rejects_oversized_or_failed_journal_without_publishing_file(tmp_path):
    """An incomplete SSH result must not masquerade as a complete download."""
    destination = tmp_path / "server_logs" / "watchsync.log"
    destination.parent.mkdir()
    destination.write_bytes(b"previous complete export")
    exporter = _exporter(tmp_path)

    for ssh in (_Ssh(b"x" * (LIMIT + 1)), _Ssh(b"partial\n", status=1)):
        with pytest.raises(InstallError):
            exporter.run(PASSWORD, destination, client=ssh)
        assert destination.read_bytes() == b"previous complete export"
        assert list(destination.parent.iterdir()) == [destination]


def test_remote_failure_cannot_echo_the_ssh_password(tmp_path):
    """Remote diagnostic text can be shown and logged, so it must hide credentials."""
    destination = tmp_path / "server_logs" / "watchsync.log"
    ssh = _Ssh(f"journalctl failed: {PASSWORD}\n".encode(), status=1)

    with pytest.raises(InstallError) as failure:
        _exporter(tmp_path).run(PASSWORD, destination, client=ssh)

    assert PASSWORD not in str(failure.value)
    assert not destination.exists()


def test_successful_export_removes_reflected_password_from_file(tmp_path):
    """A remote log line must not turn SSH credentials into an exported artifact."""
    destination = tmp_path / "server_logs" / "watchsync.log"
    ssh = _Ssh(f"watchsync event: {PASSWORD}\n".encode())

    _exporter(tmp_path).run(PASSWORD, destination, client=ssh)

    content = destination.read_text(encoding="utf-8")
    assert "watchsync event" in content
    assert PASSWORD not in content


def test_changed_host_key_stops_before_password_and_leaves_no_file(tmp_path, monkeypatch):
    """The SSH trust decision precedes authentication and journal retrieval."""
    import paramiko

    known = KnownHosts(tmp_path / "known_hosts.json")
    known.remember(HOST, "SHA256:previous-key")
    sent_passwords: list[str] = []
    commands: list[str] = []
    clients: list[object] = []

    class Key:
        def asbytes(self) -> bytes:
            return b"different-server-key"

    class Client:
        def __init__(self) -> None:
            self.policy = None
            self.closed = False
            clients.append(self)

        def set_missing_host_key_policy(self, policy) -> None:
            self.policy = policy

        def connect(self, **kwargs) -> None:
            assert self.policy is not None
            self.policy.missing_host_key(self, kwargs["hostname"], Key())
            sent_passwords.append(kwargs["password"])

        def exec_command(self, command: str, timeout: float = 0):
            commands.append(command)
            raise AssertionError("SSH command ran before host-key confirmation")

        def close(self) -> None:
            self.closed = True

    monkeypatch.setattr(paramiko, "SSHClient", Client)
    destination = tmp_path / "server_logs" / "watchsync.log"
    exporter = vps_install.VpsLogs(Target(HOST), known_hosts=known)

    with pytest.raises(UntrustedHostKeyError):
        exporter.run(PASSWORD, destination)

    assert clients
    assert not sent_passwords and not commands
    assert not destination.exists()


def test_qt_export_uses_downloads_and_clears_password_after_background_work(
    tmp_path, monkeypatch, caplog,
):
    """The UI gets a path only after success, and the task forgets SSH credentials."""
    application = QCoreApplication.instance() or QCoreApplication([])
    downloads = tmp_path / "Downloads"
    user_logs = tmp_path / "user_logs"
    user_logs.mkdir()
    (user_logs / "mda.log").write_text("user log", encoding="utf-8")
    monkeypatch.setattr(
        vps_install, "QStandardPaths",
        SimpleNamespace(
            StandardLocation=SimpleNamespace(DownloadLocation=object()),
            writableLocation=lambda _kind: str(downloads),
        ),
        raising=False,
    )
    calls: list[tuple[str, Path]] = []

    class FakeLogs:
        def __init__(self, target, **_kwargs):
            assert target.host == HOST

        def run(self, password, destination, client=None):
            assert client is None
            path = Path(destination)
            calls.append((password, path))
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("server journal", encoding="utf-8")
            return path

    monkeypatch.setattr(vps_install, "VpsLogs", FakeLogs, raising=False)
    assert hasattr(vps_install, "_LogsTask"), "нет фоновой задачи выгрузки"
    tasks: list[object] = []
    real_task = vps_install._LogsTask

    class WatchedTask(real_task):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            tasks.append(self)

    monkeypatch.setattr(vps_install, "_LogsTask", WatchedTask)
    installer = vps_install.VpsInstaller()
    ready: list[str] = []
    failed: list[str] = []
    installer.logsReady.connect(ready.append)
    installer.failed.connect(failed.append)

    with caplog.at_level(logging.INFO, logger="mediadl.services.vps_install"):
        installer.downloadLogs(HOST, "root", PASSWORD)
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline and not (ready or failed):
            application.processEvents()
            time.sleep(0.01)
        application.processEvents()

    assert failed == []
    assert len(ready) == len(calls) == len(tasks) == 1
    assert calls[0][0] == PASSWORD
    assert Path(ready[0]) == calls[0][1]
    assert downloads in Path(ready[0]).parents
    assert user_logs not in Path(ready[0]).parents
    assert (user_logs / "mda.log").read_text(encoding="utf-8") == "user log"
    assert installer.busy is False
    assert PASSWORD not in repr(vars(tasks[0]))
    assert PASSWORD not in repr(vars(installer))
    assert PASSWORD not in caplog.text


def test_qt_failed_export_never_announces_a_ready_file(tmp_path, monkeypatch):
    """An SSH failure must reach the UI as failure, without a false download path."""
    application = QCoreApplication.instance() or QCoreApplication([])
    downloads = tmp_path / "Downloads"
    monkeypatch.setattr(
        vps_install, "QStandardPaths",
        SimpleNamespace(
            StandardLocation=SimpleNamespace(DownloadLocation=object()),
            writableLocation=lambda _kind: str(downloads),
        ),
        raising=False,
    )

    class BrokenLogs:
        def __init__(self, _target, **_kwargs):
            pass

        def run(self, _password, _destination, client=None):
            assert client is None
            raise InstallError("SSH connection closed")

    monkeypatch.setattr(vps_install, "VpsLogs", BrokenLogs, raising=False)
    installer = vps_install.VpsInstaller()
    ready: list[str] = []
    failed: list[str] = []
    installer.logsReady.connect(ready.append)
    installer.failed.connect(failed.append)

    installer.downloadLogs(HOST, "root", PASSWORD)
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline and not failed:
        application.processEvents()
        time.sleep(0.01)
    application.processEvents()

    assert failed == ["SSH connection closed"]
    assert ready == []
    assert installer.busy is False
    assert not list(downloads.rglob("*"))
