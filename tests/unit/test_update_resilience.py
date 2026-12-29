"""Updater/build/install boundaries, using owned native resources and offline inputs."""

from __future__ import annotations

import ast
import ctypes
import hashlib
import http.server
import importlib.util
import inspect
import json
import os
import re
import shutil
import socket
import ssl
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path
from types import SimpleNamespace

import pytest
from PySide6.QtCore import QCoreApplication, QEvent

from mediadl.services import app_update as actual_app
from mediadl.services import component_update as actual_component
from mediadl.ui.controllers import update_controller as actual_controller
from mediadl.utils import network, processes
from tests.unit.test_pinned_http import certificate as tls_certificate  # noqa: F401

ROOT = Path(__file__).resolve().parents[2]
PYTHON = sys.executable
_BASE = {}
SOURCE_FILES = [
    "scripts/publish_release.py", "scripts/setup.ps1", "scripts/fetch_components.ps1",
    "scripts/build.ps1", "packaging/mda.spec", "packaging/installer.iss",
    "packaging/uninstall_wait.iss", "linux/installer/uninstall.sh",
    "src/mediadl/services/component_update.py", "src/mediadl/services/app_update.py",
    "src/mediadl/ui/controllers/update_controller.py", "src/mediadl/app/application.py",
]


@pytest.fixture
def sources(request, tmp_path, monkeypatch):
    revision = request.config.getoption("--update-baseline-revision")
    exported = ROOT / "tests/.pytest_cache" / f"update-baseline-{revision}"

    def source(relative):
        if not revision:
            return ROOT / relative
        if exported.is_dir():
            manifest = json.loads((exported / "manifest.json").read_text(encoding="utf-8"))
            content = (exported / relative).read_bytes()
            assert manifest["revision"] == revision
            assert hashlib.sha256(content).hexdigest() == manifest["files"][relative]
        else:
            content = subprocess.run(["git", "-c", f"safe.directory={ROOT}", "show", f"{revision}:{relative}"],
                                     cwd=ROOT, capture_output=True, check=True).stdout
        file = tmp_path / "immutable" / relative
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_bytes(content)
        return file

    def load(relative, name):
        key = revision, relative
        if key not in _BASE:
            spec = importlib.util.spec_from_file_location(name, source(relative))
            assert spec and spec.loader
            module = importlib.util.module_from_spec(spec)
            monkeypatch.setitem(sys.modules, name, module)
            spec.loader.exec_module(module)
            _BASE[key] = module
        return _BASE[key]

    if revision:
        component = load("src/mediadl/services/component_update.py", "mediadl.services.update_baseline_component")
        app = load("src/mediadl/services/app_update.py", "mediadl.services.update_baseline_app")
        app.component_update = component
        controller = load("src/mediadl/ui/controllers/update_controller.py", "mediadl.ui.controllers.update_baseline_controller")
        controller.app_update = app
    else:
        component, app, controller = actual_component, actual_app, actual_controller
    publisher = load("scripts/publish_release.py", "update_test_publisher_" + (revision or "working"))
    application = load("src/mediadl/app/application.py", "mediadl.app.update_test_application_" + (revision or "working"))
    # The working KEY_FILE is never passed to any publisher operation.
    return SimpleNamespace(source=source, revision=revision, component=component, app=app,
                           controller=controller, publisher=publisher, application=application)


def own_process(command, **kwargs):
    return processes.popen_owned(command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                 text=True, encoding="utf-8", errors="replace", **kwargs)


def finish(process, timeout=20):
    try:
        output, _unused = process.communicate(timeout=timeout)
        return process.returncode, output
    finally:
        if process.poll() is None:
            processes.stop_tree(process)
        process.wait(timeout=3)
        processes.release_owned(process)
        if process.stdout is not None:
            process.stdout.close()


def thread_call(work):
    answers, errors = [], []

    def run():
        try:
            answers.append(work())
        except BaseException as error:
            errors.append(error)

    thread = threading.Thread(target=run, name="update-test-operation", daemon=True)
    thread.start()
    return thread, answers, errors


def test_publisher_cli_help_does_not_open_or_create_a_signing_key(sources, tmp_path):
    home = tmp_path / "cli-home"
    home.mkdir()
    env = {**os.environ, "HOME": str(home), "USERPROFILE": str(home), "PYTHONDONTWRITEBYTECODE": "1"}
    result, output = finish(own_process([PYTHON, str(sources.source("scripts/publish_release.py")), "--help"], env=env))
    assert result == 0 and "usage:" in output.lower(), output
    assert list(home.iterdir()) == []


@pytest.mark.skipif(os.name == "nt", reason="POSIX key privacy; Windows retains native ACLs")
def test_new_publisher_key_is_private_before_first_byte_and_rejects_insecure_reload(sources, tmp_path, monkeypatch):
    publisher = sources.publisher
    target = tmp_path / "only-test-key" / "private.pem"
    before_write = []
    original_fdopen = os.fdopen

    def observe(descriptor, *args, **kwargs):
        before_write.append((os.fstat(descriptor).st_mode & 0o777, target.parent.stat().st_mode & 0o777))
        return original_fdopen(descriptor, *args, **kwargs)

    monkeypatch.setattr(os, "fdopen", observe)
    mask = os.umask(0o022)
    try:
        public = publisher.create_key(target)
        assert public and publisher.public_part(publisher.load_key(target)) == public
        assert target.stat().st_mode & 0o777 == 0o600
        assert target.parent.stat().st_mode & 0o777 == 0o700
        assert before_write and all(pair == (0o600, 0o700) for pair in before_write)
        target.chmod(0o644)
        with pytest.raises(SystemExit):
            publisher.load_key(target)
        target.chmod(0o600)
        target.parent.chmod(0o755)
        with pytest.raises(SystemExit):
            publisher.load_key(target)
    finally:
        os.umask(mask)


def test_concurrent_key_creation_has_one_owner_and_never_overwrites_a_winner(sources, tmp_path, monkeypatch):
    publisher = sources.publisher
    target = tmp_path / "publisher" / "key.pem"
    ready = threading.Barrier(2)
    original = publisher.Ed25519PrivateKey.generate

    def generate():
        key = original()
        ready.wait(timeout=3)
        return key

    monkeypatch.setattr(publisher.Ed25519PrivateKey, "generate", generate)
    first, one, first_errors = thread_call(lambda: publisher.create_key(target))
    second, two, second_errors = thread_call(lambda: publisher.create_key(target))
    first.join(4)
    second.join(4)
    assert not first.is_alive() and not second.is_alive()
    assert len(one) + len(two) == 1, "two publishers both claimed the same private key path"
    assert len(first_errors) + len(second_errors) == 1
    assert publisher.public_part(publisher.load_key(target)) == (one or two)[0]


@pytest.fixture
def endpoint(request, monkeypatch, sources):
    certificate, key, _pin = request.getfixturevalue("tls_certificate")
    state = SimpleNamespace(phase="ok", begun=threading.Event(), release=threading.Event(),
                            stop=threading.Event(), connections=[], requests=[], sent=0)
    payload = b"MDA-update-test" * 80000  # More than the production 1MiB minimum.

    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, *_args):
            pass

        def do_GET(self):
            state.requests.append(self.path)
            state.connections.append(self.connection)
            state.begun.set()
            if state.phase == "headers":
                state.release.wait(5)
            if state.stop.is_set():
                return
            if state.phase in {"redirect", "downgrade", "loop"}:
                if state.phase == "downgrade":
                    location = "http://localhost:" + str(self.server.server_port) + "/plain"
                elif state.phase == "loop":
                    location = self.path
                else:
                    location = "/MDA-Setup-9.0.0.1.exe"
                    state.phase = "ok"
                self.send_response(302)
                self.send_header("Location", location)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            self.send_response(200)
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            try:
                if state.phase == "body":
                    self.wfile.write(payload[:32])
                    self.wfile.flush()
                    state.release.wait(5)
                elif state.phase == "drip":
                    for offset in range(0, len(payload), 1024):
                        if state.stop.wait(0.04):
                            return
                        self.wfile.write(payload[offset:offset + 1024])
                        self.wfile.flush()
                        state.sent += 1024
                else:
                    self.wfile.write(payload)
            except (OSError, ssl.SSLError):
                pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.daemon_threads = False
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(str(certificate), str(key))
    server.socket = context.wrap_socket(server.socket, server_side=True)
    serving = threading.Thread(target=lambda: server.serve_forever(poll_interval=0.02), name="update-test-tls")
    serving.start()
    client_context = ssl.create_default_context(cafile=str(certificate))
    monkeypatch.setattr(sources.component.ssl, "create_default_context", lambda **_kwargs: client_context)
    for name in ("HTTPS_PROXY", "HTTP_PROXY", "ALL_PROXY", "https_proxy", "http_proxy", "all_proxy"):
        monkeypatch.delenv(name, raising=False)
    state.url = f"https://localhost:{server.server_port}/MDA-Setup-9.0.0.1.exe"
    state.payload = payload
    try:
        yield state
    finally:
        state.stop.set()
        state.release.set()
        for connection in state.connections:
            network.close_socket(connection)
        server.shutdown()
        server.server_close()
        serving.join(3)
        assert not serving.is_alive()


def download(sources, endpoint, tmp_path, kind, monkeypatch, cancelled=None):
    digest = hashlib.sha256(endpoint.payload).hexdigest()
    if kind == "app":
        release = sources.app.AppRelease("9.0.0", 1, endpoint.url, len(endpoint.payload), digest)
        # Patch only our temporary update destination; no setup is executed.
        monkeypatch.setattr(sources.app, "update_dir", lambda: tmp_path / "update")
        options = {} if cancelled is None else {"cancelled": cancelled}
        return sources.app.download(release, **options)
    options = {} if cancelled is None else {"cancelled": cancelled}
    return sources.component.download_verified(endpoint.url, tmp_path / "component.part", sha256=digest,
                                              size=len(endpoint.payload), **options)


@pytest.mark.parametrize("kind", ["app", "component"])
@pytest.mark.parametrize("phase", ["dns", "headers", "body", "drip"])
def test_update_cancel_or_total_deadline_closes_real_transport_and_app_partial(
    sources, endpoint, tmp_path, monkeypatch, kind, phase,
):
    stopped, dns_release, dns_started = threading.Event(), threading.Event(), threading.Event()
    endpoint.phase = phase
    # Windows' localhost IPv6->IPv4 fallback can consume a second before
    # TLS starts. Keep a real total deadline, with enough setup budget for
    # the deliberately endless response to actually begin.
    deadline = (3.0 if os.name == "nt" else 1.0) if phase == "drip" else 4.0
    monkeypatch.setattr(sources.component, "DOWNLOAD_TIMEOUT", deadline)
    original_dns = socket.getaddrinfo
    dns_threads = []
    if phase == "dns":
        def held_dns(*args, **kwargs):
            dns_threads.append(threading.current_thread())
            dns_started.set()
            dns_release.wait(5)
            return original_dns(*args, **kwargs)
        monkeypatch.setattr(socket, "getaddrinfo", held_dns)
    # Old public API has no cancellation argument. In reverse runs this
    # is the real old operation, not an intentional TypeError.
    supports_cancel = "cancelled" in inspect.signature(sources.app.download if kind == "app" else sources.component.download_verified).parameters

    def work():
        return download(sources, endpoint, tmp_path, kind, monkeypatch, stopped.is_set if supports_cancel else None)

    worker, answers, errors = thread_call(work)
    try:
        assert (dns_started if phase == "dns" else endpoint.begun).wait(3)
        if phase != "drip":
            stopped.set()
        worker.join(deadline + 0.8 if phase == "drip" else 1.8)
        assert not worker.is_alive(), ("update transport ignored cancellation/total deadline", kind, phase)
        assert errors or answers in ([None], [False])
        if phase == "drip":
            assert endpoint.sent > 0
        if kind == "app":
            assert not list((tmp_path / "update").glob("*.part"))
            assert not list((tmp_path / "update").glob("*.exe"))
    finally:
        stopped.set()
        dns_release.set()
        endpoint.stop.set()
        endpoint.release.set()
        for connection in endpoint.connections:
            network.close_socket(connection)
        worker.join(6)
        for thread in dns_threads:
            thread.join(2)
        assert not worker.is_alive() and all(not thread.is_alive() for thread in dns_threads)


@pytest.mark.parametrize("phase", ["ok", "redirect", "downgrade", "loop"])
def test_redirects_preserve_https_hash_and_loop_bound(sources, endpoint, tmp_path, monkeypatch, phase):
    endpoint.phase = phase
    result = download(sources, endpoint, tmp_path, "app", monkeypatch)
    if phase in {"ok", "redirect"}:
        assert result and result.read_bytes() == endpoint.payload
    else:
        assert result is None
        assert "/plain" not in endpoint.requests
        assert len(endpoint.requests) <= 11


@pytest.mark.parametrize("phase", ["check", "download"])
def test_qt_quit_cancels_check_and_download_and_ignores_all_late_signals(
    sources, qtbot, monkeypatch, tmp_path, endpoint, phase,
):
    entered, release = threading.Event(), threading.Event()

    def find(*, cancelled=None):
        entered.set()
        while not release.wait(0.01):
            if cancelled is not None and cancelled():
                return None
        return None

    monkeypatch.setattr(sources.app, "sweep", lambda: None)
    monkeypatch.setattr(sources.app, "find_newer_release", find)
    controller = sources.controller.UpdateController()
    setup = tmp_path / "never-executed.exe"
    setup.write_bytes(b"dummy")
    installed = []
    monkeypatch.setattr(sources.app, "start_installer", lambda path: installed.append(path) or True)
    found = sources.app.AppRelease("9.0.0", 1, endpoint.url, len(endpoint.payload), hashlib.sha256(endpoint.payload).hexdigest())
    monkeypatch.setattr(sources.app, "update_dir", lambda: tmp_path / "update")
    endpoint.phase = "body"
    try:
        if phase == "check":
            controller._check()
            assert entered.wait(1)
        else:
            controller._on_found(found)
            controller.install()
            assert endpoint.begun.wait(3)
        app = sources.application.Application()
        app._controllers["update"] = controller
        started = time.monotonic()
        app._on_quit()
        assert time.monotonic() - started < 0.15
        assert app._shutdown_complete
        controller._found.emit(found)
        controller._received.emit(888)
        controller._downloaded.emit(setup)
        controller.install()
        qtbot.wait(50)
        assert controller._pool.waitForDone(1200), "quit left the update check alive"
        assert not installed and controller._received_bytes == 0
        assert controller.state != sources.controller.OFFERED
        assert not list((tmp_path / "update").glob("*.part"))
    finally:
        release.set()
        endpoint.release.set()
        endpoint.stop.set()
        for connection in endpoint.connections:
            network.close_socket(connection)
        shutdown = getattr(controller, "shutdown", None)
        if shutdown is not None:
            shutdown()
        assert controller._pool.waitForDone(4000)
        controller.deleteLater()
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)


@pytest.mark.skipif(sys.platform == "win32", reason="Linux flock/uninstall contract")
@pytest.mark.parametrize("purge", [False, True])
def test_linux_uninstall_refuses_a_live_owner_and_keeps_the_same_lock_inode(sources, tmp_path, monkeypatch, qapp, purge):
    import fcntl

    from mediadl.app import single_instance

    install = tmp_path / "isolated-install"
    data = install / "share/MDA"
    app = install / "app"
    app.mkdir(parents=True)
    data.mkdir(parents=True)
    payload = app / "MDA.AppImage"
    payload.write_bytes(b"own test payload")
    user_data = data / "history.db"
    user_data.write_bytes(b"retained user records")
    lock = data / ".mda-single-instance.lock"
    monkeypatch.setattr(single_instance.paths, "app_data_dir", lambda: data)
    previous_owner = single_instance.SingleInstance()
    try:
        assert not previous_owner._already_running()
        assert lock.read_bytes() == str(os.getpid()).encode("ascii")
    finally:
        previous_owner.release()
    assert lock.read_bytes(), "the released native owner must leave its real PID bytes"
    descriptor = os.open(lock, os.O_RDWR | os.O_CREAT, 0o600)
    inode = os.fstat(descriptor).st_ino
    env = {**os.environ, "HOME": str(tmp_path / "home"), "MDA_INSTALL_ROOT": str(install),
           "DISPLAY": "", "WAYLAND_DISPLAY": ""}
    Path(env["HOME"]).mkdir()
    command = ["sh", str(sources.source("linux/installer/uninstall.sh")), "--yes",
               "--purge-data" if purge else "--keep-data"]
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        result, output = finish(own_process(command, env=env))
        assert result != 0 and payload.exists() and user_data.exists(), output
        fcntl.flock(descriptor, fcntl.LOCK_UN)
        # Hold the actual destructive step (including the purge's rm) and
        # compete for the same native flock while uninstall is in progress.
        held, released = tmp_path / "rm-held", tmp_path / "rm-release"
        binary = tmp_path / "bin"
        binary.mkdir()
        rm = binary / "rm"
        rm.write_text(
            '#!/bin/sh\ncase "$*" in *' + ("history.db" if purge else "MDA.AppImage") + '*)\n'
            '  : > "$PROBE_HELD"\n  while [ ! -f "$PROBE_RELEASE" ]; do sleep 0.02; done;;\nesac\n'
            'exec /bin/rm "$@"\n', encoding="utf-8",
        )
        rm.chmod(0o700)
        env.update(PATH=str(binary) + os.pathsep + env["PATH"], PROBE_HELD=str(held), PROBE_RELEASE=str(released))
        removing = own_process(command, env=env)
        try:
            until = time.monotonic() + 4
            while not held.exists() and removing.poll() is None and time.monotonic() < until:
                time.sleep(0.01)
            assert held.exists(), "destructive-step observer did not run"
            assert lock.stat().st_ino == inode
            contender = os.open(lock, os.O_RDWR)
            try:
                with pytest.raises(BlockingIOError):
                    fcntl.flock(contender, fcntl.LOCK_EX | fcntl.LOCK_NB)
            finally:
                os.close(contender)
        finally:
            released.touch()
            result, output = finish(removing)
        assert result == 0 and not payload.exists(), output
        assert lock.stat().st_ino == inode
        assert (not user_data.exists()) == purge
        if purge:
            # Both native locks retain their inode through destructive work;
            # neither is user data and deleting either admits a competing owner.
            assert {item.name for item in data.iterdir()} == {
                lock.name, ".mda-maintenance.lock",
            }
            assert lock.read_bytes() == b""
    finally:
        os.close(descriptor)


def temp_workspace(tmp_path, sources):
    work = tmp_path / "workspace"
    for relative in ["scripts/fetch_components.ps1", "scripts/setup.ps1", "scripts/build.ps1", "packaging/mda.spec"]:
        target = work / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(sources.source(relative), target)
    if not sources.revision:
        shutil.copyfile(ROOT / "scripts/vendor_integrity.py", work / "scripts/vendor_integrity.py")
    return work


def component_manifest(content=b"pinned offline component"):
    return {"name": "tiny", "title": "Tiny test component", "version": "1",
            "url": "https://example.invalid/tiny.bin", "sha256": hashlib.sha256(content).hexdigest(),
            "archive": "file", "destination": ".", "files": [{"name": "tiny.bin", "target": "tiny/tiny.exe"}]}


@pytest.mark.skipif(sys.platform != "win32", reason="Windows PowerShell vendor/setup paths")
@pytest.mark.parametrize("mutation", ["tampered", "identity", "fresh"])
def test_fetch_repairs_vendor_from_verified_cache_and_never_trusts_filenames(sources, tmp_path, mutation):
    work = temp_workspace(tmp_path, sources)
    payload = b"pinned offline component"
    component = component_manifest(payload)
    manifest = work / "packaging/components.json"
    manifest.write_text(json.dumps({"components": [component]}), encoding="utf-8")
    cache = work / "vendor/.cache"
    cache.mkdir(parents=True)
    (cache / "tiny.bin").write_bytes(payload)
    target = work / "vendor/tiny/tiny.exe"
    target.parent.mkdir()
    target.write_bytes(b"old unrelated file")
    wrapper = work / "scripts/fetch-probe.ps1"
    wrapper.write_text(
        "$ErrorActionPreference='Stop'\n"
        "function Invoke-WebRequest { throw 'network forbidden in vendor test' }\n"
        "function Invoke-RestMethod { return [pscustomobject]@{ tag_name='1';assets=@([pscustomobject]@{name='tiny.bin';digest='sha256:" + component["sha256"] + "';browser_download_url='" + component["url"] + "'}) } }\n"
        "& (Join-Path $PSScriptRoot 'fetch_components.ps1') " + ("-Fresh" if mutation == "fresh" else "") + "\n",
        encoding="utf-8-sig",
    )
    component["свежее"] = {"вид": "github", "хранилище": "offline/test", "файл": "tiny.bin"}
    manifest.write_text(json.dumps({"components": [component]}), encoding="utf-8")
    # Give only the helper's Python lookup an executable; real vendor is never referenced.
    env = {**os.environ, "PATH": str(Path(PYTHON).parent) + os.pathsep + os.environ["PATH"],
           # The parent is pwsh; Windows PowerShell 5 must load its own
           # Utility/Get-FileHash instead of inheriting the v7 module path.
           "PSModulePath": str(Path(os.environ["SYSTEMROOT"]) / "System32/WindowsPowerShell/v1.0/Modules")}
    result, output = finish(own_process(["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(wrapper)], cwd=work, env=env))
    assert result == 0 and target.read_bytes() == payload, output
    if mutation == "tampered":
        target.write_bytes(b"tampered same path")
    elif mutation == "identity":
        component["version"] = "2"
        manifest.write_text(json.dumps({"components": [component]}), encoding="utf-8")
    else:
        # Fresh must not accept the existing same-name extracted payload.
        target.write_bytes(b"tampered before Fresh")
    result, output = finish(own_process(["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(wrapper)], cwd=work, env=env))
    assert result == 0 and target.read_bytes() == payload, output
    stamp = json.loads((work / "vendor/integrity.json").read_text(encoding="utf-8"))
    assert stamp["tiny"]["identity"]["version"] == component["version"]


@pytest.mark.parametrize("mutation", ["valid", "unstamped", "tampered", "identity"])
def test_packaging_spec_refuses_vendor_not_proven_by_the_current_manifest(sources, tmp_path, monkeypatch, mutation):
    work = temp_workspace(tmp_path, sources)
    component = component_manifest()
    (work / "packaging/components.json").write_text(json.dumps({"components": [component]}), encoding="utf-8")
    target = work / "vendor/tiny/tiny.exe"
    target.parent.mkdir(parents=True)
    target.write_bytes(b"pinned offline component")
    if mutation != "unstamped":
        identity = {key: component[key] for key in ("name", "version", "url", "sha256", "archive", "files")}
        (work / "vendor/integrity.json").write_text(json.dumps({"tiny": {
            "identity": identity, "files": {"tiny/tiny.exe": hashlib.sha256(target.read_bytes()).hexdigest()},
        }}), encoding="utf-8")
    if mutation == "tampered":
        target.write_bytes(b"tampered extracted file")
    elif mutation == "identity":
        component["version"] = "2"
        (work / "packaging/components.json").write_text(json.dumps({"components": [component]}), encoding="utf-8")
    # Execute only the real data/verification section, before PyInstaller's
    # Analysis/EXE actions. No build and no source vendor are touched.
    tree = ast.parse((work / "packaging/mda.spec").read_text(encoding="utf-8"))
    prefix = []
    for statement in tree.body:
        if isinstance(statement, ast.Assign) and isinstance(statement.value, ast.Call) and isinstance(statement.value.func, ast.Name) and statement.value.func.id == "Analysis":
            break
        prefix.append(statement)
    monkeypatch.syspath_prepend(str(work / "scripts"))
    monkeypatch.delitem(sys.modules, "vendor_integrity", raising=False)
    def execute():
        exec(compile(ast.Module(body=prefix, type_ignores=[]), "isolated-mda.spec", "exec"), {"SPECPATH": str(work / "packaging")})

    if mutation == "valid":
        execute()
    else:
        with pytest.raises(SystemExit):
            execute()


@pytest.mark.skipif(sys.platform != "win32", reason="PowerShell setup/build integration")
@pytest.mark.parametrize("mode", ["python-only", "launcher", "explicit", "keep-components"])
def test_setup_python_selection_and_keep_components_validation_are_real_script_contracts(sources, tmp_path, mode):
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    binary = tmp_path / "bin"
    binary.mkdir()
    python = binary / "python.cmd"
    python.write_text("@echo off\necho 3.12\n", encoding="ascii")
    launcher = binary / "py.cmd"
    if mode == "launcher":
        launcher.write_text('@echo off\nif "%1"=="-3.12" exit /b 1\necho ' + str(python) + "\n", encoding="ascii")
    marker = tmp_path / "fetch-called"
    (scripts / "fetch_components.ps1").write_text("[IO.File]::WriteAllText('" + str(marker).replace("'", "''") + "','validated')\nexit 0\n", encoding="utf-8-sig")
    source = sources.source("scripts/build.ps1" if mode == "keep-components" else "scripts/setup.ps1")
    query = (
        "$node=$tree.Find({param($n) $n -is [System.Management.Automation.Language.IfStatementAst] -and $n.Extent.Text -like '*$KeepComponents*fetch_components.ps1*'},$true);$KeepComponents=$true;$required=@($PSCommandPath);[IO.File]::WriteAllText($env:PROBE_EXTRACT,$node.Extent.Text,[Text.UTF8Encoding]::new($true));& $env:PROBE_EXTRACT; if(-not(Test-Path -LiteralPath $env:PROBE_MARKER)){throw 'KeepComponents skipped validation'}"
        if mode == "keep-components" else
        "$node=$tree.Find({param($n) $n -is [System.Management.Automation.Language.FunctionDefinitionAst] -and $n.Name -eq 'Find-Python'},$true);Invoke-Expression $node.Extent.Text;$found=Find-Python -Explicit $env:PROBE_EXPLICIT;if($found -ne $env:PROBE_EXPECTED){throw ('wrong Python '+$found)}"
    )
    wrapper = scripts / "probe.ps1"
    wrapper.write_text("$ErrorActionPreference='Stop'\nfunction Write-Ok($text){}\nfunction Write-Warn($text){}\n$tree=[System.Management.Automation.Language.Parser]::ParseFile($env:PROBE_SOURCE,[ref]$null,[ref]$null)\n" + query + "\n", encoding="utf-8-sig")
    env = {**os.environ, "PATH": str(binary), "PROBE_SOURCE": str(source), "PROBE_MARKER": str(marker),
           "PROBE_EXPLICIT": str(python) if mode == "explicit" else "", "PROBE_EXPECTED": str(python),
           "PROBE_EXTRACT": str(scripts / "extracted-build-contract.ps1")}
    powershell = Path(os.environ["SYSTEMROOT"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"
    result, output = finish(own_process([str(powershell), "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(wrapper)], cwd=tmp_path, env=env))
    assert result == 0, output


@pytest.fixture
def inno_stub(sources, tmp_path):
    if sys.platform != "win32":
        pytest.skip("native Inno Setup contract")
    # USERPROFILE is intentionally isolated by the platform runner. The
    # installed Python's sibling Programs directory locates the compiler
    # without consulting or changing any installed MDA or publisher key.
    candidates = [Path(sys.base_prefix).parent.parent / "Inno Setup 6/ISCC.exe"]
    candidates.extend(Path(os.environ.get(name, "")) / "Inno Setup 6/ISCC.exe"
                      for name in ("PROGRAMFILES", "PROGRAMFILES(X86)"))
    compiler = next((path for path in candidates if path.is_file()), None)
    assert compiler is not None
    assert compiler.is_file(), "native Inno compiler is required, not a copied Pascal mock"
    folder = tmp_path / "native-inno"
    folder.mkdir()
    include = folder / "uninstall_wait.iss"
    shutil.copyfile(sources.source("packaging/uninstall_wait.iss"), include)
    installer = sources.source("packaging/installer.iss").read_text(encoding="utf-8-sig")
    # Use the real Setup callback too. Unrelated upgrade helpers below are
    # inert because this stub never searches registry or an installed MDA.
    callback = re.search(r"function InitializeSetup\(\): Boolean;.*?\nend;", installer, re.S)
    assert callback is not None
    (folder / "payload.txt").write_text("test owned payload", encoding="utf-8")
    script = folder / "stub.iss"
    script.write_text(
        '#define AppVersion "1"\n[Setup]\n'
        'AppId={{' + str(uuid.uuid4()).upper() + '}\nAppName=MDA independent wait probe\nAppVersion=1\n'
        'DefaultDirName=' + str(folder / "unused-default") + '\nPrivilegesRequired=lowest\n'
        'DisableProgramGroupPage=yes\nDisableDirPage=yes\nCreateUninstallRegKey=no\n'
        'OutputDir=' + str(folder) + '\nOutputBaseFilename=probe\nCompression=none\n'
        '[Files]\nSource: "payload.txt"; DestDir: "{app}"\n[Code]\n'
        '#include "' + str(include) + '"\n'
        'function RecoverInterruptedUserData(): Boolean; begin Result := True; end;\n'
        "function InstalledVersion(): String; begin Result := ''; end;\n" + callback.group(0) + '\n',
        encoding="utf-8-sig",
    )
    result, output = finish(own_process([str(compiler), "/Q", str(script)], cwd=folder), timeout=30)
    assert result == 0, output
    setup = folder / "probe.exe"
    installed = []
    silent = ["/VERYSILENT", "/SUPPRESSMSGBOXES", "/NORESTART", "/SP-"]

    def command(target, *, uninstall=False, after=None):
        if uninstall:
            executable = target / "unins000.exe"
        else:
            executable = setup
            if target not in installed:
                installed.append(target)
        return [str(executable), *silent, f"/DIR={target}", *([] if after is None else [f"/AFTERPID={after}"])]

    try:
        yield SimpleNamespace(folder=folder, command=command)
    finally:
        # No uninstall registry entry is ever created. Own directories are
        # also registered with the platform runner before this fixture runs.
        for target in installed:
            # A successful Inno uninstaller can leave its own executable
            # briefly until its self-delete helper exits. Do not start that
            # already-completed uninstall a second time.
            if (target / "payload.txt").is_file() and (target / "unins000.exe").is_file():
                result, output = finish(own_process(command(target, uninstall=True)), timeout=15)
                assert result == 0, output


@pytest.mark.skipif(sys.platform != "win32", reason="native Inno Setup callback")
@pytest.mark.parametrize("state", ["alive-over-30s", "access-denied", "already-exited", "gone-pid"])
def test_real_setup_and_uninstall_require_confirmed_process_exit(inno_stub, state):
    probe = inno_stub
    removed = probe.folder / "to-remove"
    created = probe.folder / "to-create"
    result, output = finish(own_process(probe.command(removed)), timeout=15)
    assert result == 0 and (removed / "payload.txt").is_file(), output
    victim = own_process([PYTHON, "-c", "import time;time.sleep(65)"])
    setup = uninstall = None
    try:
        if state in {"already-exited", "gone-pid"}:
            victim.terminate()
            victim.wait(3)
            if state == "gone-pid":
                processes.release_owned(victim)
                victim._handle.Close()
                kernel = ctypes.WinDLL("kernel32", use_last_error=True)
                kernel.OpenProcess.argtypes = [ctypes.c_ulong, ctypes.c_int, ctypes.c_ulong]
                kernel.OpenProcess.restype = ctypes.c_void_p
                assert not kernel.OpenProcess(0x00100000, False, victim.pid) and ctypes.get_last_error() == 87
        elif state == "access-denied":
            from ctypes import wintypes

            advapi, kernel = ctypes.WinDLL("advapi32", use_last_error=True), ctypes.WinDLL("kernel32", use_last_error=True)
            security = ctypes.c_void_p()
            advapi.ConvertStringSecurityDescriptorToSecurityDescriptorW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, ctypes.POINTER(ctypes.c_void_p), ctypes.c_void_p]
            advapi.ConvertStringSecurityDescriptorToSecurityDescriptorW.restype = wintypes.BOOL
            advapi.SetKernelObjectSecurity.argtypes = [wintypes.HANDLE, wintypes.DWORD, ctypes.c_void_p]
            advapi.SetKernelObjectSecurity.restype = wintypes.BOOL
            kernel.LocalFree.argtypes = [ctypes.c_void_p]
            kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
            kernel.OpenProcess.restype = wintypes.HANDLE
            assert advapi.ConvertStringSecurityDescriptorToSecurityDescriptorW("D:(D;;0x00100000;;;WD)(A;;GA;;;OW)", 1, ctypes.byref(security), None)
            try:
                assert advapi.SetKernelObjectSecurity(int(victim._handle), 4, security)
            finally:
                kernel.LocalFree(security)
            opened = kernel.OpenProcess(0x00100000, False, victim.pid)
            assert not opened and ctypes.get_last_error() == 5, "fixture did not actually deny SYNCHRONIZE"
        started = time.monotonic()
        # These two real executables share the same still-live process. They
        # must both refuse, not merely skip their own wait in a unit mock.
        setup = own_process(probe.command(created, after=victim.pid))
        uninstall = own_process(probe.command(removed, uninstall=True, after=victim.pid))
        setup_result, setup_output = finish(setup, timeout=42)
        setup = None
        uninstall_result, uninstall_output = finish(uninstall, timeout=10)
        uninstall = None
        if state in {"already-exited", "gone-pid"}:
            assert setup_result == 0 and uninstall_result == 0, (setup_output, uninstall_output)
            assert (created / "payload.txt").is_file() and not (removed / "payload.txt").exists()
        else:
            if state == "alive-over-30s":
                assert time.monotonic() - started >= 29.5 and victim.poll() is None
            assert setup_result != 0 and uninstall_result != 0, (setup_result, uninstall_result, setup_output, uninstall_output)
            assert not (created / "payload.txt").exists() and (removed / "payload.txt").is_file()
    finally:
        for process in (setup, uninstall):
            if process is not None:
                processes.stop_tree(process)
                finish(process, timeout=5)
        if victim.poll() is None:
            victim.terminate()
        finish(victim, timeout=5)
