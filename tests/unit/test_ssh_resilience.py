"""SSH lifecycle package against an offline Paramiko endpoint, with owned cleanup."""

from __future__ import annotations

import contextlib
import hashlib
import importlib.util
import json
import socket
import stat
import subprocess
import sys
import threading
import time
import traceback
from pathlib import Path
from types import SimpleNamespace

import paramiko
import pytest
from PySide6.QtCore import QCoreApplication, QEvent, QTimer

from mediadl.app import application
from mediadl.services import vps_install as vps

_OLD_MODULES = {}


@pytest.fixture(autouse=True)
def historical_sources(request, tmp_path_factory, monkeypatch):
    revision = request.config.getoption("--ssh-baseline-revision")
    if not revision:
        return
    root = Path(__file__).resolve().parents[2]
    folder = tmp_path_factory.mktemp("ssh-baseline") if revision not in _OLD_MODULES else None
    cached = _OLD_MODULES.setdefault(revision, {})
    for relative, variable in [("services/vps_install.py", "vps"), ("app/application.py", "application")]:
        module = cached.get(variable)
        name = "mediadl." + relative.removesuffix(".py").replace("/", ".")
        alias = name.rsplit(".", 1)[0] + ".ssh_baseline_" + variable
        if module is None:
            exported = root / "tests" / ".pytest_cache" / f"ssh-baseline-{revision}"
            if exported.is_dir():
                manifest = json.loads((exported / "manifest.json").read_text(encoding="utf-8"))
                source = (exported / relative).read_bytes()
                assert manifest["revision"] == revision
                assert hashlib.sha256(source).hexdigest() == manifest["files"][relative]
            else:
                source = subprocess.run(
                    ["git", "-c", f"safe.directory={root}", "show", f"{revision}:src/mediadl/{relative}"],
                    cwd=root, check=True, capture_output=True,
                ).stdout
            file = folder / relative
            file.parent.mkdir(parents=True, exist_ok=True)
            file.write_bytes(source)
            spec = importlib.util.spec_from_file_location(alias, file)
            assert spec and spec.loader
            module = importlib.util.module_from_spec(spec)
            monkeypatch.setitem(sys.modules, alias, module)
            spec.loader.exec_module(module)
            cached[variable] = module
        monkeypatch.setitem(sys.modules, alias, module)
        monkeypatch.setitem(globals(), variable, module)


def background(callback):
    values, errors = [], []

    def run():
        try:
            values.append(callback())
        except BaseException as error:
            errors.append(error)

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    return thread, values, errors


def cancel(remote):
    method = getattr(remote, "cancel", None)
    if method is not None:
        method()


@pytest.fixture
def endpoint(tmp_path):
    key = paramiko.RSAKey.generate(1024)
    state = SimpleNamespace(
        phase="normal", begun=threading.Event(), release=threading.Event(),
        stop=threading.Event(), transports=[], sockets=[], handlers=[], command_threads=[],
        files={}, auth_seen=0, bytes_written=0, slow_window=False, native_received=0, drip_sent=0,
        directories={"/tmp/mda-server-ABCDEFGHIJ"},
    )

    def hold(phase):
        if state.phase == phase:
            state.begun.set()
            state.release.wait(5)

    class Handle(paramiko.SFTPHandle):
        def __init__(self, path):
            super().__init__()
            self.path = path
            state.files[path] = bytearray()

        def write(self, offset, data):
            hold("put")
            target = state.files[self.path]
            target[offset:offset + len(data)] = data
            state.bytes_written += len(data)
            return paramiko.SFTP_OK

        def stat(self):
            attr = paramiko.SFTPAttributes()
            attr.st_size = len(state.files[self.path])
            return attr

    class Files(paramiko.SFTPServerInterface):
        def stat(self, path):
            hold("stat")
            if path not in state.files and path not in state.directories:
                return paramiko.SFTP_NO_SUCH_FILE
            attr = paramiko.SFTPAttributes()
            attr.st_mode = (stat.S_IFREG | 0o600) if path in state.files else (stat.S_IFDIR | 0o700)
            attr.st_uid = 0
            attr.st_gid = 0
            attr.st_size = len(state.files.get(path, b""))
            return attr

        lstat = stat

        def mkdir(self, path, attr):
            hold("mkdir")
            assert attr.st_mode == 0o700
            state.directories.add(path)
            return paramiko.SFTP_OK

        def chattr(self, path, attr):
            assert attr.st_mode == 0o600
            return paramiko.SFTP_OK

        def open(self, path, flags, attr):
            hold("open")
            return Handle(path)

    class Sftp(paramiko.SFTPServer):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            state.handlers.append(self)

        def _send_packet(self, kind, packet):
            if state.phase == "drip_response" and kind in {
                paramiko.sftp.CMD_ATTRS, paramiko.sftp.CMD_STATUS,
            }:
                body = bytes([kind]) + packet.asbytes()
                self._write_all(len(body).to_bytes(4, "big"))
                state.begun.set()
                for value in body:
                    if state.release.wait(0.05):
                        return
                    self._write_all(bytes([value]))
                    state.drip_sent += 1
                return
            return super()._send_packet(kind, packet)

        def start_subsystem(self, name, transport, channel):
            original_recv = channel.recv

            def paced_recv(count):
                if state.slow_window and count > 1024:
                    time.sleep(0.04)
                    result = original_recv(min(count, 1024))
                    state.native_received += len(result)
                    return result
                return original_recv(count)

            channel.recv = paced_recv
            return super().start_subsystem(name, transport, channel)

    class Server(paramiko.ServerInterface):
        def check_auth_password(self, username, password):
            state.auth_seen += 1
            return paramiko.AUTH_FAILED if state.phase == "auth" else paramiko.AUTH_SUCCESSFUL

        def get_allowed_auths(self, username):
            return "password"

        def check_channel_request(self, kind, chanid):
            hold("session")
            return paramiko.OPEN_SUCCEEDED

        def check_channel_subsystem_request(self, channel, name):
            hold("subsystem")
            return super().check_channel_subsystem_request(channel, name)

        def check_channel_exec_request(self, channel, command):
            command = command.decode()
            if command.startswith("cat /etc/os-release"):
                answer = b"ID=ubuntu\n"
            elif "mktemp -d" in command:
                answer = b"0\n/tmp/mda-server-ABCDEFGHIJ\n"
            elif "install.sh" in command:
                answer = (b"MDA-SERVER-ADDRESS wss://offline.invalid:8443/ws\n"
                          b"MDA-SERVER-FINGERPRINT sha256:" + b"ab" * 32 + b"\n")
            elif "configure.sh" in command:
                answer = b"MDA-SERVER-ROOM 1572864000\n"
            elif command.startswith("journalctl") or (
                command.startswith("sh -c ")
                and "/etc/watchsync/compose.env" in command
                and "/opt/watchsync/deploy/docker.sh logs" in command
                and "journalctl -u watchsync.service -n 2000 --no-pager --output=short-iso" in command
            ):
                answer = b"offline service log\n"
            else:
                answer = b""

            def respond():
                time.sleep(0.02)  # ACK the exec request before closing its channel.
                with contextlib.suppress(OSError, EOFError):
                    if answer:
                        channel.sendall(answer)
                    channel.send_exit_status(0)
                    channel.shutdown_write()
                    channel.close()

            writer = threading.Thread(target=respond, daemon=True)
            state.command_threads.append(writer)
            writer.start()
            return True

    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen()
    listener.settimeout(0.1)
    state.port = listener.getsockname()[1]
    state.target = vps.Target("127.0.0.1", "root", state.port)
    state.known = vps.KnownHosts()
    for host in ["127.0.0.1", f"[127.0.0.1]:{state.port}"]:
        state.known.remember(host, vps.key_fingerprint(key))

    def serve():
        while not state.stop.is_set():
            try:
                connection, _address = listener.accept()
            except TimeoutError:
                continue
            except OSError:
                return
            state.sockets.append(connection)
            if state.phase == "banner":
                state.begun.set()
                state.release.wait(5)
                connection.close()
                continue
            transport = paramiko.Transport(
                connection, default_window_size=32768 if state.slow_window else 2097152,
                default_max_packet_size=4096 if state.slow_window else 32768,
            )
            state.transports.append(transport)
            transport.add_server_key(key)
            transport.set_subsystem_handler("sftp", Sftp, Files)
            with contextlib.suppress(OSError, EOFError, paramiko.SSHException):
                transport.start_server(server=Server())

    service = threading.Thread(target=serve, daemon=True)
    service.start()
    try:
        yield state
    finally:
        state.release.set()
        state.stop.set()
        listener.close()
        for transport in state.transports:
            transport.close()
        for connection in state.sockets:
            connection.close()
        service.join(3)
        assert not service.is_alive()
        for thread in [*state.transports, *state.handlers, *state.command_threads]:
            if thread.ident is not None:
                thread.join(3)
                assert not thread.is_alive()


@pytest.fixture
def sources(tmp_path):
    root = tmp_path / "sources"
    for name in ("app/main.py", "deploy/install.sh", "deploy/configure.sh", "requirements.txt"):
        file = root / name
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_bytes(b"offline-source\n" * 20)
    return root


@pytest.mark.parametrize("failure", ["auth", "untrusted", "connect"])
def test_failed_connect_closes_the_real_paramiko_client_and_transport(failure, endpoint, monkeypatch):
    clients = []
    original = paramiko.SSHClient

    class Client(original):
        closes = 0

        def __init__(self):
            super().__init__()
            clients.append(self)

        def close(self):
            self.closes += 1
            return super().close()

    monkeypatch.setattr(paramiko, "SSHClient", Client)
    endpoint.phase = failure
    known = endpoint.known
    target = endpoint.target
    if failure == "untrusted":
        known = vps.KnownHosts(Path(known._path).parent / "untrusted.json")
    elif failure == "connect":
        refused = socket.socket()
        refused.bind(("127.0.0.1", 0))
        target = vps.Target("127.0.0.1", "root", refused.getsockname()[1])
        refused.close()
    remote = vps.Remote(target, known_hosts=known)
    try:
        with pytest.raises(vps.InstallError):
            remote.connect("offline-test-password")
        assert clients and clients[0].closes >= 1
        assert clients[0].get_transport() is None
        if failure == "untrusted":
            assert endpoint.auth_seen == 0, "password crossed an untrusted SSH host key"
    finally:
        for client in clients:
            client.close()


@pytest.mark.parametrize("phase", ["subsystem", "stat", "mkdir", "open", "put", "drip_response"])
@pytest.mark.parametrize("action", ["idle", "cancel"])
def test_stalled_sftp_is_bounded_and_cancel_does_not_wait_in_gui(
    phase, action, endpoint, sources, monkeypatch,
):
    endpoint.phase = phase
    monkeypatch.setattr(vps, "SFTP_IDLE_TIMEOUT_SEC", 0.25, raising=False)
    source = sources / "big.bin"
    source.write_bytes(b"x" * (4 * 1024 * 1024))
    remote = vps.Remote(endpoint.target, known_hosts=endpoint.known)

    def upload():
        with remote._session("offline-test-password", None) as client:
            remote._upload(client, [(source, "app/big.bin")])

    worker, answers, errors = background(upload)
    try:
        assert endpoint.begun.wait(3)
        assert endpoint.transports and endpoint.transports[0].is_active()
        if action == "cancel":
            started = time.monotonic()
            cancel(remote)
            assert time.monotonic() - started < 0.1
        worker.join(1.5)
        assert not worker.is_alive(), f"{phase} retained an SSH/SFTP worker after {action}"
        assert errors and not answers
    finally:
        cancel(remote)
        endpoint.release.set()
        for transport in endpoint.transports:
            transport.close()
        worker.join(3)
        assert not worker.is_alive()


@pytest.mark.parametrize("phase", ["before", "banner"])
def test_cancel_before_connect_or_during_real_handshake_releases_worker(phase, endpoint, monkeypatch):
    endpoint.phase = "banner"
    monkeypatch.setattr(vps, "COMMAND_TIMEOUT_SEC", 5.0)
    remote = vps.Remote(endpoint.target, known_hosts=endpoint.known)
    if phase == "before":
        cancel(remote)

    def connect():
        with remote._session("offline-test-password", None):
            return "must not enter a cancelled session"

    worker, answers, errors = background(connect)
    try:
        if phase == "banner":
            assert endpoint.begun.wait(2)
            cancel(remote)
        worker.join(1.2)
        assert not worker.is_alive(), "cancel waited for the SSH banner timeout"
        assert errors and not answers
        if phase == "before":
            assert not endpoint.sockets
    finally:
        cancel(remote)
        endpoint.release.set()
        worker.join(6)
        assert not worker.is_alive()


def test_progressing_put_can_outlast_idle_deadline_and_preserves_borrowed_client(
    endpoint, sources, monkeypatch,
):
    monkeypatch.setattr(vps, "SFTP_IDLE_TIMEOUT_SEC", 0.25, raising=False)
    source = sources / "progress.bin"
    source.write_bytes(b"x" * (8 * 32768))
    original_put = paramiko.SFTPClient.put
    progress = []

    def paced_put(self, local, remote, callback=None, **kwargs):
        def acknowledge(sent, total):
            time.sleep(0.08)
            progress.append(sent)
            if callback is not None:
                callback(sent, total)
        return original_put(self, local, remote, callback=acknowledge, **kwargs)

    monkeypatch.setattr(paramiko.SFTPClient, "put", paced_put)
    remote = vps.Remote(endpoint.target, known_hosts=endpoint.known)
    client = remote.connect("offline-test-password")
    try:
        started = time.monotonic()
        with remote._session("offline-test-password", client) as borrowed:
            remote._upload(borrowed, [(source, "app/progress.bin")])
        assert time.monotonic() - started > 0.5
        assert progress == sorted(set(progress)) and progress[-1] == source.stat().st_size
        assert endpoint.bytes_written == source.stat().st_size
        assert client.get_transport().is_active(), "normal borrowed client ownership was stolen"
    finally:
        client.close()


def test_repeated_identical_progress_does_not_extend_a_stalled_transfer_forever(
    endpoint, sources, monkeypatch,
):
    monkeypatch.setattr(vps, "SFTP_IDLE_TIMEOUT_SEC", 0.25, raising=False)
    remote = vps.Remote(endpoint.target, known_hosts=endpoint.known)
    repeated = threading.Event()

    def stalled_put(self, local, target, callback=None, **_kwargs):
        channel = self.get_channel()
        repeated.set()
        while not channel.closed and not endpoint.release.wait(0.03):
            if callback is not None:
                callback(0, 100)
        raise OSError("owned SFTP channel closed")

    monkeypatch.setattr(paramiko.SFTPClient, "put", stalled_put)

    def upload():
        with remote._session("offline-test-password", None) as client:
            remote._upload(client, [(sources / "app/main.py", "app/main.py")])

    worker, answers, errors = background(upload)
    try:
        assert repeated.wait(3)
        worker.join(1.2)
        assert not worker.is_alive(), "unchanged byte count kept an idle SFTP session alive"
        assert errors and not answers
    finally:
        cancel(remote)
        endpoint.release.set()
        worker.join(3)
        assert not worker.is_alive()


def test_native_window_progress_can_be_slower_than_one_sftp_callback(endpoint, sources, monkeypatch):
    endpoint.slow_window = True
    monkeypatch.setattr(vps, "SFTP_IDLE_TIMEOUT_SEC", 0.25, raising=False)
    source = sources / "small-window.bin"
    source.write_bytes(b"x" * (3 * 32768))
    remote = vps.Remote(endpoint.target, known_hosts=endpoint.known)

    def upload():
        with remote._session("offline-test-password", None) as client:
            remote._upload(client, [(source, "app/small-window.bin")])

    worker, answers, errors = background(upload)
    try:
        worker.join(7)
        assert not worker.is_alive(), "bounded test SSH endpoint did not drain its healthy window"
        for error in errors:
            traceback.print_exception(error)
        assert not errors, ("live SSH window adjustment was mistaken for SFTP silence", errors,
                            endpoint.native_received, endpoint.bytes_written)
        assert answers == [None] and endpoint.bytes_written == source.stat().st_size
        assert endpoint.native_received > 32768
    finally:
        cancel(remote)
        endpoint.release.set()
        for transport in endpoint.transports:
            transport.close()
        worker.join(3)
        assert not worker.is_alive()


def test_install_configure_logs_and_application_quit_share_one_offline_environment(
    endpoint, sources, tmp_path, monkeypatch, qtbot,
):
    monkeypatch.setattr(vps.paths, "server_sources", lambda: sources)
    install = vps.VpsInstall(endpoint.target, sources=sources, known_hosts=endpoint.known)
    assert install.run("offline-test-password").address == "wss://offline.invalid:8443/ws"
    configure = vps.VpsConfigure(endpoint.target, room_mb=1500, sources=sources, known_hosts=endpoint.known)
    assert configure.run("offline-test-password") == 1572864000
    logs = vps.VpsLogs(endpoint.target, sources=sources, known_hosts=endpoint.known)
    destination = tmp_path / "export" / "offline.txt"
    assert logs.run("offline-test-password", destination) == destination
    assert "offline service log" in destination.read_text(encoding="utf-8")
    endpoint.phase = "stat"
    endpoint.begun.clear()
    monkeypatch.setattr(vps, "SFTP_IDLE_TIMEOUT_SEC", 5.0, raising=False)
    installer = vps.VpsInstaller()
    results = []
    installer.configured.connect(lambda *_args: results.append("configured"))
    installer.failed.connect(lambda *_args: results.append("failed"))
    app = application.Application()
    app._vps_installer = installer
    work_exited = threading.Event()
    allow_worker_exit = threading.Event()
    original_work = vps._ConfigureTask._work

    def observed_work(task, password):
        try:
            return original_work(task, password)
        finally:
            work_exited.set()
            # Keep the real SSH task physically alive until the GUI observes
            # its cancellation. The deadline only prevents a broken test hang.
            allow_worker_exit.wait(3)

    monkeypatch.setattr(vps._ConfigureTask, "_work", observed_work)
    heartbeats = []
    heartbeat = QTimer()
    heartbeat.setInterval(1)

    def acknowledge_drain():
        if (app._closing and not app._shutdown_complete and work_exited.is_set()
                and installer._pool.activeThreadCount() > 0):
            heartbeats.append("Qt processed cancellation before physical worker exit")
            allow_worker_exit.set()

    heartbeat.timeout.connect(acknowledge_drain)
    try:
        installer.configure("127.0.0.1", "root", "offline-test-password", endpoint.port, 1500)
        qtbot.waitUntil(lambda: endpoint.begun.is_set(), timeout=3000)
        task = installer._task if hasattr(installer, "_task") else None
        heartbeat.start()
        try:
            app._on_quit()
        finally:
            heartbeat.stop()
        assert heartbeats, "GUI did not process events while the cancelled SSH worker drained"
        assert app._shutdown_complete
        assert work_exited.is_set() and installer._pool.waitForDone(0)
        installer._result.emit("set", 42)
        qtbot.wait(20)
        assert results == [], "a cancelled/late SSH result changed a closing interface"
        if task is not None:
            assert task._password == ""
    finally:
        heartbeat.stop()
        allow_worker_exit.set()
        shutdown = getattr(installer, "shutdown", None)
        if shutdown is not None:
            shutdown()
        endpoint.release.set()
        for transport in endpoint.transports:
            transport.close()
        assert installer._pool.waitForDone(4000)
        installer.deleteLater()
        qtbot.wait(20)
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
