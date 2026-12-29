"""Adversarial startup/component/Decky ownership, without a user's environment.

Only publisher and OS command boundaries are redirected. Qt delivery, disk
transactions, native process trees, sockets and asyncio task lifetimes are real.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import hashlib
import importlib.util
import inspect
import io
import json
import logging
import os
import socket
import subprocess
import sys
import tarfile
import threading
import time
import types
import zipfile
from dataclasses import replace as dataclass_replace
from pathlib import Path
from types import SimpleNamespace

import psutil
import pytest

from tests.unit.native_tool_interception import redirect_native_tool

ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture(scope="session", autouse=True)
def startup_sources(request, tmp_path_factory):
    revision = request.config.getoption("--startup-baseline-revision")
    if not revision:
        yield ROOT
        return
    cached = ROOT / "tests/.pytest_cache" / f"startup-baseline-{revision}.tar"
    if cached.is_file():
        archive = cached.read_bytes()
        assert hashlib.sha256(archive).hexdigest() == cached.with_suffix(".sha256").read_text().strip()
    else:
        archive = subprocess.run(
            ["git", "-c", f"safe.directory={ROOT}", "archive", revision, "src", "linux/decky/main.py"],
            cwd=ROOT, capture_output=True, check=True,
        ).stdout
        # A verified source archive lets the read-only Linux runner reverse
        # check the same revision without adding git to its runtime image.
        cached.parent.mkdir(parents=True, exist_ok=True)
        cached.write_bytes(archive)
        cached.with_suffix(".sha256").write_text(hashlib.sha256(archive).hexdigest() + "\n")
    exported = tmp_path_factory.mktemp("startup-baseline")
    with tarfile.open(fileobj=io.BytesIO(archive)) as source:
        assert source.pax_headers.get("comment", "").startswith(revision)
        source.extractall(exported, filter="data")
    saved = {name: module for name, module in sys.modules.items()
             if name == "mediadl" or name.startswith("mediadl.")}
    for name in saved:
        del sys.modules[name]
    package = exported / "src/mediadl"
    spec = importlib.util.spec_from_file_location(
        "mediadl", package / "__init__.py", submodule_search_locations=[str(package)],
    )
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules["mediadl"] = module
    spec.loader.exec_module(module)
    try:
        yield exported
    finally:
        for name in list(sys.modules):
            if name == "mediadl" or name.startswith("mediadl."):
                del sys.modules[name]
        sys.modules.update(saved)


@pytest.fixture
def api(startup_sources, qapp, monkeypatch):
    from mediadl.app import application, bootstrap
    from mediadl.downloader import ytdlp_cli
    from mediadl.media import ffmpeg_service, hardware_encoder
    from mediadl.services import component_update, decky_install
    from mediadl.ui.controllers import app_controller, startup_controller
    from mediadl.utils import processes

    decky = types.ModuleType("decky")
    decky.logger = logging.getLogger("test.startup-ownership.decky")
    monkeypatch.setitem(sys.modules, "decky", decky)
    spec = importlib.util.spec_from_file_location("ownership_decky", startup_sources / "linux/decky/main.py")
    assert spec and spec.loader
    plugin = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, plugin)
    spec.loader.exec_module(plugin)
    return SimpleNamespace(
        application=application, bootstrap=bootstrap, ytdlp=ytdlp_cli,
        ffmpeg=ffmpeg_service, hardware=hardware_encoder, component=component_update,
        decky=decky_install, app=app_controller, startup=startup_controller,
        processes=processes, plugin=plugin,
    )


def thread_call(work):
    results, errors = [], []

    def run():
        try:
            results.append(work())
        except BaseException as error:
            errors.append(error)

    thread = threading.Thread(target=run, name="startup-test-owner", daemon=True)
    thread.start()
    return thread, results, errors


def cancel_call(work, *args, **kwargs):
    """Use the old signature too, then assert its actual uncancelled effects.

    The immutable baseline predates cancellation parameters. Dropping only
    those absent parameters permits the same operation to reach disk/socket/
    child boundaries; it does not implement any cancellation for old code.
    """
    parameters = inspect.signature(work).parameters
    for name in ("stop", "cancelled"):
        if name not in parameters:
            kwargs.pop(name, None)
    return work(*args, **kwargs)


def close_controller(controller):
    shutdown = getattr(controller, "shutdown", None)
    if shutdown is not None:
        shutdown()


def drain_controller(controller, qtbot):
    close_controller(controller)
    for name in ("_jobs", "_decky_jobs"):
        jobs = getattr(controller, name, None)
        if jobs is not None:
            assert jobs._pool.waitForDone(4000), "owned Qt work did not drain"
    if hasattr(controller, "finished") and not hasattr(controller, "_jobs"):
        from PySide6.QtCore import QThreadPool

        assert QThreadPool.globalInstance().waitForDone(4000)
    qtbot.wait(10)


def test_startup_plain_message_is_a_positive_control(api):
    controller = api.startup.StartupController()
    controller.say("Fixture preparation", 0.4)
    assert controller.what == "Fixture preparation" and controller.share == 0.4


def test_startup_repeats_keep_one_active_and_only_the_latest_result(api, qtbot):
    controller = api.startup.StartupController()
    entered, release = threading.Event(), threading.Event()
    active, cancelled, changed, results, order = [], [], [], [], []
    gui = threading.get_ident()
    controller.changed.connect(lambda: changed.append((threading.get_ident(), controller.what)))
    controller.finished.connect(lambda: results.append((threading.get_ident(), getattr(controller, "result", None))))

    def first(stop=None):
        stop = stop or threading.Event()
        active.append(threading.get_ident())
        entered.set()
        assert release.wait(4)
        cancelled.append(stop.is_set())
        cancel_call(controller.say, "stale worker message", 0.9, stop=stop)
        order.append("first exited")
        return "stale result"

    def latest(stop=None):
        stop = stop or threading.Event()
        assert not stop.is_set()
        order.append("latest entered")
        cancel_call(controller.say, "latest message", 0.7, stop=stop)
        return ("latest result",)

    try:
        controller.start(first)
        qtbot.waitUntil(entered.is_set, timeout=2000)
        controller.start(lambda _stop=None: order.append("discarded middle"))
        controller.start(latest)
        qtbot.wait(30)
        assert order == [], "a later request overlapped the active operation"
        release.set()
        qtbot.waitUntil(lambda: bool(results), timeout=3000)
        assert cancelled == [True]
        assert order == ["first exited", "latest entered"]
        assert results == [(gui, ("latest result",))]
        assert changed == [(gui, "latest message")]
        assert active[0] != gui
    finally:
        release.set()
        drain_controller(controller, qtbot)


def test_shutdown_discards_already_queued_worker_messages_and_completion(api, qtbot):
    controller = api.startup.StartupController()
    queued, release = threading.Event(), threading.Event()
    visible = []
    controller.changed.connect(lambda: visible.append(controller.what))

    def work(stop=None):
        cancel_call(controller.say, "queued after shutdown", 0.8, stop=stop)
        queued.set()
        assert release.wait(3)
        return "late result"

    try:
        controller.start(work)
        assert queued.wait(2), "worker did not enqueue its Qt message"
        close_controller(controller)
        close_controller(controller)
    finally:
        release.set()
        drain_controller(controller, qtbot)
    assert visible == []
    assert controller.result is None


def test_component_preparation_and_optional_install_share_one_worker_owner(api, settings, monkeypatch, qtbot):
    gui = threading.get_ident()
    observed = []
    required = api.component.Release("required", "2", "https://example.invalid/a", "file", ())
    optional = api.component.Release("deno", "2", "https://example.invalid/b", "file", (), startup_required=False)
    boot = SimpleNamespace(settings=settings,
                           refresh_tools=lambda **_kwargs: observed.append(("refresh", threading.get_ident())))
    app = api.application.Application(boot)
    monkeypatch.setattr(api.component, "drop_broken", lambda: observed.append(("cleanup", threading.get_ident())))
    monkeypatch.setattr(api.component, "what_is_new", lambda **_kwargs: [optional, required])

    def install(item, **_kwargs):
        observed.append((item.name, threading.get_ident()))
        return True

    monkeypatch.setattr(api.component, "install", install)
    try:
        app.update_components()
        assert isinstance(app._background_updates, tuple)
        assert app._background_updates == (optional,)
        assert [name for name, _thread in observed] == ["cleanup", "required", "refresh"]
        assert all(identity != gui for _name, identity in observed)
        app._start_background_component_updates()
        qtbot.waitUntil(lambda: any(name == "deno" for name, _thread in observed), timeout=2000)
        assert app._background_updates == ()
        assert all(identity != gui for _name, identity in observed)
    finally:
        drain_controller(app.startup(), qtbot)


def test_quit_during_actual_nested_startup_prevents_building_controllers(
    request, startup_sources, settings, tmp_path, monkeypatch,
):
    if os.environ.get("MDA_STARTUP_QUIT_CHILD") != "1":
        from tests.unit.isolated_child import run_isolated_child

        revision = request.config.getoption("--startup-baseline-revision")
        args = [f"--startup-baseline-revision={revision}"] if revision else []
        run_isolated_child(__file__, request.node.name, tmp_path, timeout=20,
                           env={**os.environ, "MDA_STARTUP_QUIT_CHILD": "1"}, pytest_args=args)
        return
    from PySide6.QtCore import QTimer

    from mediadl.app import application

    entered, stopped = threading.Event(), threading.Event()
    calls = []
    app = application.Application(SimpleNamespace(settings=settings))
    qt = app.create(["startup-ownership-test"])
    monkeypatch.setattr(app, "open_startup_window", lambda: app.startup())
    monkeypatch.setattr(app, "_count_graphics_attempt", lambda: None)
    monkeypatch.setattr(
        application, "shutdown", lambda _boot, **_kwargs: calls.append("boot shutdown") or True,
    )

    def work(stop=None):
        stop = stop or threading.Event()
        entered.set()
        if stop.wait(3):
            stopped.set()
        return ()

    def forbidden_build():
        calls.append("postquit build")
        raise RuntimeError("controllers were built after startup quit")

    monkeypatch.setattr(app, "_ask_and_install", work)
    monkeypatch.setattr(app, "build_controllers", forbidden_build)
    outcomes, errors = [], []

    def run():
        try:
            outcomes.append(app.run(["startup-ownership-test"]))
        except BaseException as error:
            errors.append(error)

    poll = QTimer()
    poll.setInterval(5)
    poll.timeout.connect(lambda: qt.quit() if entered.is_set() else None)
    poll.start()
    guard = QTimer()
    guard.setSingleShot(True)
    guard.timeout.connect(qt.quit)
    guard.start(5000)
    QTimer.singleShot(0, run)
    qt.exec()
    poll.stop()
    guard.stop()
    assert entered.is_set()
    assert stopped.wait(2), "startup worker did not receive application's quit cancellation"
    assert errors == [] and outcomes == [0]
    assert calls == ["boot shutdown"]
    assert app._controllers == {} and app._background_updates == ()
    app._on_quit()
    assert calls == ["boot shutdown"], "quit must be idempotent"


@pytest.fixture
def component_store(api, tmp_path, monkeypatch):
    cu = api.component
    binary, work = tmp_path / "components", tmp_path / "component-work"
    binary.mkdir()
    monkeypatch.setattr(cu, "bin_dir", lambda: binary)
    monkeypatch.setattr(cu, "work_root", lambda: work)
    monkeypatch.setattr(cu, "_state", lambda: tmp_path / "versions.json")
    # Exercise the real minimum-size, SHA and archive checks as well.
    copies = cu.LEAST_SIZE // 5 + 1
    payloads = {"tool-a.exe": b"NEW:a" * copies, "tool-b.exe": b"NEW:b" * copies}
    packed = io.BytesIO()
    with zipfile.ZipFile(packed, "w", zipfile.ZIP_STORED) as archive:
        for name, value in payloads.items():
            archive.writestr(name, value)
    payload = packed.getvalue()
    release = cu.Release("fixture", "2", "https://example.invalid/component.zip", "zip",
                         tuple(payloads), sha256=hashlib.sha256(payload).hexdigest(), download_size=len(payload))
    for name in payloads:
        (binary / name).write_bytes(b"OLD:" + name.encode())
    assert cu.remember_version(release.name, "1")
    gates = []
    phase = {"value": "", "entered": threading.Event(), "release": threading.Event()}
    gates.append(phase["release"])

    class Answer(io.BytesIO):
        def __init__(self, value):
            super().__init__(value)
            self.headers = {}

        def geturl(self):
            return release.url

        def read(self, size=-1):
            if phase["value"] == "download" and not phase["entered"].is_set():
                phase["entered"].set()
                assert phase["release"].wait(4)
            return super().read(size)

    monkeypatch.setattr(cu, "_open_url", lambda *_a, **_k: Answer(payload))

    def valid(file, called="", **_kwargs):
        assert called == file.name
        if phase["value"] == "validation" and not phase["entered"].is_set():
            phase["entered"].set()
            assert phase["release"].wait(4)
        return file.read_bytes() == payloads[file.name]

    monkeypatch.setattr(cu, "fit_for_us", valid)
    copy_name = "copy_capped" if hasattr(cu, "copy_capped") else "_copy_capped"
    native_copy = getattr(cu, copy_name)

    def copied(source, target, **kwargs):
        if phase["value"] == "unpack" and "распаковано" in str(target):
            phase["entered"].set()
            assert phase["release"].wait(4)
        return native_copy(source, target, **kwargs)

    monkeypatch.setattr(cu, copy_name, copied)
    yield SimpleNamespace(cu=cu, binary=binary, work=work, release=release, payloads=payloads, phase=phase)
    for gate in gates:
        gate.set()


def test_component_verified_zip_install_is_a_positive_control(component_store):
    store = component_store
    assert store.cu.install(store.release, into=store.binary)
    assert {name: (store.binary / name).read_bytes() for name in store.payloads} == store.payloads
    assert store.cu.installed_versions()[store.release.name] == "2"


@pytest.mark.parametrize("phase", ["download", "unpack", "validation"])
def test_cancel_before_publication_retains_previous_complete_component_set(component_store, phase):
    store = component_store
    store.phase["value"] = phase
    stop = threading.Event()
    thread, results, errors = thread_call(lambda: cancel_call(store.cu.install, store.release, into=store.binary, stop=stop))
    try:
        assert store.phase["entered"].wait(2), errors
        stop.set()
    finally:
        store.phase["release"].set()
        thread.join(4)
    assert not thread.is_alive() and errors == []
    assert results == [False]
    assert all((store.binary / name).read_bytes() == b"OLD:" + name.encode() for name in store.payloads)
    assert store.cu.installed_versions()[store.release.name] == "1"
    assert sorted(path.name for path in store.binary.iterdir()) == sorted(store.payloads)
    assert not store.work.exists() or list(store.work.iterdir()) == []


@pytest.mark.parametrize("fails", [False, True])
def test_cancel_after_atomic_publication_begins_finishes_or_rolls_back_the_whole_set(
    component_store, monkeypatch, fails,
):
    store = component_store
    stop = threading.Event()
    native = Path.replace
    published = []

    def replace(source, target):
        if source.parent == store.binary and source.name.startswith(store.cu.STAGED_FILE_PREFIX):
            published.append(Path(target).name)
            stop.set()
            if fails and len(published) == 2:
                raise OSError("controlled second-file publication failure")
        return native(source, target)

    monkeypatch.setattr(Path, "replace", replace)
    result = cancel_call(store.cu.install, store.release, into=store.binary, stop=stop)
    assert len(published) == 2, "cancellation left a partly published set"
    if fails:
        assert result is False
        assert all(not (store.binary / name).exists() for name in store.payloads)
        assert store.release.name not in store.cu.installed_versions()
    else:
        assert result is True
        assert {name: (store.binary / name).read_bytes() for name in store.payloads} == store.payloads
        assert store.cu.installed_versions()[store.release.name] == "2"
    assert not list(store.binary.glob(f"{store.cu.STAGED_FILE_PREFIX}*"))


@pytest.fixture
def native_tree(tmp_path):
    script = tmp_path / "owned_tool.py"
    identity = tmp_path / "identities.json"
    script.write_text(
        "import json,os,subprocess,sys,time,psutil\n"
        "from pathlib import Path\n"
        "if len(sys.argv)>2 and sys.argv[2]=='child':\n"
        " if os.name!='nt': os.setsid()\n"
        " Path(sys.argv[1]+'.child').write_text(str(os.getpid()))\n"
        " while True: time.sleep(.05)\n"
        "child=subprocess.Popen([sys.executable,__file__,sys.argv[1],'child'],"
        "stdin=subprocess.DEVNULL,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)\n"
        "while not Path(sys.argv[1]+'.child').exists(): time.sleep(.005)\n"
        "published=Path(sys.argv[1]+'.tmp')\n"
        "published.write_text(json.dumps([[os.getpid(),psutil.Process().create_time()],"
        "[child.pid,psutil.Process(child.pid).create_time()]]))\n"
        "published.replace(Path(sys.argv[1]))\n"
        "while True: time.sleep(.05)\n", encoding="utf-8",
    )
    known = []
    tree = SimpleNamespace(command=[sys.executable, str(script), str(identity)], file=identity, known=known)
    yield tree
    cleanup_native_tree(tree)


def cleanup_native_tree(tree):
    # Exact process identities, never an unverified recycled numeric PID.
    if tree.file.exists():
        for pid, created in json.loads(tree.file.read_text()):
            with contextlib.suppress(psutil.Error):
                process = psutil.Process(pid)
                if process.create_time() == created:
                    tree.known.append(process)
    for process in tree.known:
        with contextlib.suppress(psutil.Error):
            if process.is_running() and process.status() != psutil.STATUS_ZOMBIE:
                process.kill()
    psutil.wait_procs(tree.known, timeout=3)


def assert_tree_gone(tree, qtbot):
    identities = []
    for pid, created in json.loads(tree.file.read_text()):
        with contextlib.suppress(psutil.Error):
            process = psutil.Process(pid)
            if process.create_time() == created:
                identities.append(process)
    tree.known.extend(identities)

    def gone():
        for process in identities:
            with contextlib.suppress(psutil.Error):
                if process.is_running():
                    return False
        return True

    qtbot.waitUntil(gone, timeout=3000)


@pytest.mark.parametrize("action", ["cancel", "deadline"])
def test_owned_tool_reaps_its_native_tree_including_a_detached_grandchild(
    api, native_tree, action, qtbot,
):
    stop = threading.Event()
    thread, results, errors = thread_call(lambda: api.processes.run_owned(
        native_tree.command, timeout=0.8 if action == "deadline" else 8,
        cancelled=stop.is_set, text=True, **api.processes.quiet_kwargs(),
    ))
    try:
        qtbot.waitUntil(native_tree.file.exists, timeout=2000)
        native_tree.known.extend(psutil.Process(pid) for pid, _created in json.loads(native_tree.file.read_text()))
        if action == "cancel":
            stop.set()
        thread.join(4)
        assert not thread.is_alive() and results == []
        assert len(errors) == 1
        assert isinstance(errors[0], InterruptedError if action == "cancel" else subprocess.TimeoutExpired)
        assert_tree_gone(native_tree, qtbot)
    finally:
        stop.set()
        thread.join(4)


@pytest.mark.parametrize("timeout", [0, -1, float("inf"), float("nan")])
def test_invalid_owned_tool_deadline_does_not_spawn(api, monkeypatch, timeout):
    calls = []
    monkeypatch.setattr(api.processes, "popen_owned", lambda *_a, **_k: calls.append(True))
    with pytest.raises(ValueError):
        api.processes.run_owned([sys.executable, "-c", "raise RuntimeError('must not run')"], timeout=timeout)
    assert calls == []


def test_owned_tool_collects_real_child_output_on_success(api):
    result = api.processes.run_owned(
        [sys.executable, "-c", "print('owned success')"], timeout=3,
        text=True, **api.processes.quiet_kwargs(),
    )
    assert result.returncode == 0 and result.stdout == "owned success\n" and result.stderr == ""


@pytest.mark.skipif(sys.platform != "linux", reason="Linux ownership before pidfd registration")
def test_pidfd_refusal_after_spawn_retires_the_root_and_detached_descendant(
    api, native_tree, monkeypatch, qtbot, record_property,
):
    original_pidfd = os.pidfd_open
    refused = []
    root_pid = []

    def unavailable(pid, *args, **kwargs):
        if pid == os.getpid() or (root_pid and pid != root_pid[0]):
            # Keep preflight and descendant pinning/cleanup positive controls.
            return original_pidfd(pid, *args, **kwargs)
        if root_pid:
            raise OSError(24, "controlled pidfd exhaustion after native descendant creation")
        root_pid.append(pid)
        native_tree.known.append(psutil.Process(pid))
        qtbot.waitUntil(native_tree.file.exists, timeout=2000)
        identities = json.loads(native_tree.file.read_text())
        assert identities[0][0] == pid and len(identities) == 2
        native_tree.known.extend(psutil.Process(child_pid) for child_pid, _created in identities)
        refused.append(time.monotonic())
        raise OSError(24, "controlled pidfd exhaustion after native descendant creation")

    with monkeypatch.context() as setup:
        setup.setattr(os, "pidfd_open", unavailable)
        with pytest.raises(OSError, match="controlled pidfd exhaustion"):
            api.processes.popen_owned(native_tree.command, stdin=subprocess.DEVNULL,
                                      stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    assert len(refused) == 1 and time.monotonic() - refused[0] < 2.5
    states = []
    for pid, created in json.loads(native_tree.file.read_text()):
        try:
            process = psutil.Process(pid)
            state = process.status() if process.create_time() == created else "replaced"
        except psutil.NoSuchProcess:
            state = "gone"
        states.append({"pid": pid, "created": created, "state_before_test_cleanup": state})
    record_property("actual_failed_setup_tree", json.dumps(states))
    assert_tree_gone(native_tree, qtbot)


@pytest.mark.parametrize("caller", ["ytdlp-version", "ffmpeg-version", "hardware", "component-validation", "tar"])
def test_version_validation_and_unpack_share_cancellable_native_ownership(
    api, native_tree, caller, tmp_path, monkeypatch, qtbot,
):
    stop = threading.Event()
    launched = []

    def record(arguments, _child):
        launched.append(list(arguments))

    # Current owned and immutable legacy callers execute the same real tree.
    redirect_native_tool(monkeypatch, api.processes, lambda _arguments: native_tree.command, record)
    fake = tmp_path / "fixture-tool.exe"
    fake.write_bytes(b"fixture")
    if caller == "ytdlp-version":
        def work():
            return cancel_call(api.ytdlp.version_of, fake, cancelled=stop.is_set)
    elif caller == "ffmpeg-version":
        def work():
            return cancel_call(api.ffmpeg.FFmpegService(fake).version, cancelled=stop.is_set)
    elif caller == "hardware":
        def work():
            return api.hardware.HardwareEncoderDetector(fake)._run([str(fake)], timeout=8, stop=stop)
    elif caller == "component-validation":
        def work():
            return cancel_call(api.component._say, fake, ["--version"], stop=stop)
    else:
        tar = tmp_path / "system/System32/tar.exe"
        tar.parent.mkdir(parents=True)
        tar.write_bytes(b"fixture")
        monkeypatch.setattr(api.component.paths, "system_root", lambda: tar.parents[1])
        release = api.component.Release("fixture", "2", "https://example.invalid/a.7z", "7z", ("tool.exe",))
        def work():
            return cancel_call(api.component._unpack, fake, release, tmp_path / "unpacked", stop=stop)
    thread, results, errors = thread_call(work)
    try:
        qtbot.waitUntil(native_tree.file.exists, timeout=2000)
        native_tree.known.extend(psutil.Process(pid) for pid, _created in json.loads(native_tree.file.read_text()))
        stop.set()
        thread.join(4)
        assert not thread.is_alive() and len(launched) == 1
        if caller == "hardware":
            assert len(errors) == 1 and isinstance(errors[0], InterruptedError)
        else:
            assert errors == [] and results == [False if caller == "tar" else ""]
        assert_tree_gone(native_tree, qtbot)
    finally:
        stop.set()
        cleanup_native_tree(native_tree)
        thread.join(4)


@pytest.fixture
def silent_peer():
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen()
    listener.settimeout(0.1)
    entered, release, received = threading.Event(), threading.Event(), threading.Event()
    peers, errors = [], []
    mode = {"value": "tls", "routes": []}

    def serve():
        try:
            while not release.is_set():
                try:
                    peer, _address = listener.accept()
                    break
                except TimeoutError:
                    continue
            else:
                return
            peers.append(peer)
            peer.settimeout(0.1)
            if mode["value"] == "websocket":
                header = bytearray()
                while b"\r\n\r\n" not in header:
                    header.extend(peer.recv(4096))
                key = next(line.split(b":", 1)[1].strip() for line in header.split(b"\r\n")
                           if line.lower().startswith(b"sec-websocket-key:"))
                accepted = base64.b64encode(hashlib.sha1(key + b"258EAFA5-E914-47DA-95CA-C5AB0DC85B11").digest())
                peer.sendall(b"HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\n"
                             b"Connection: Upgrade\r\nSec-WebSocket-Accept: " + accepted + b"\r\n\r\n")
            entered.set()
            while not release.is_set():
                try:
                    if not peer.recv(4096):
                        return
                    received.set()
                except TimeoutError:
                    continue
        except OSError:
            if not release.is_set():
                errors.append("peer closed during fixture request")
        finally:
            for peer in peers:
                peer.close()

    worker = threading.Thread(target=serve, name="startup-test-peer", daemon=True)
    worker.start()
    def close():
        release.set()
        listener.close()
        for peer in peers:
            with contextlib.suppress(OSError):
                peer.shutdown(socket.SHUT_RDWR)
        worker.join(3)
        assert not worker.is_alive(), "owned loopback peer survived teardown"

    yield SimpleNamespace(port=listener.getsockname()[1], entered=entered, mode=mode,
                          worker=worker, received=received, close=close)
    close()


def test_component_lookup_can_cancel_a_real_silent_tls_handshake(api, silent_peer, qtbot):
    stop = threading.Event()
    thread, _results, errors = thread_call(lambda: cancel_call(api.component._ask_json,
        f"https://127.0.0.1:{silent_peer.port}/release", stop=stop,
    ))
    try:
        qtbot.waitUntil(silent_peer.entered.is_set, timeout=2000)
        stop.set()
        thread.join(2)
        assert not thread.is_alive(), "startup lookup retained a silent native TLS connection after quit"
        assert len(errors) == 1
    finally:
        stop.set()
        if thread.is_alive():
            silent_peer.close()
        thread.join(3)


@pytest.mark.parametrize("phase", ["handshake", "reply"])
def test_decky_socket_cancel_interrupts_real_native_reads(api, silent_peer, phase, qtbot, monkeypatch):
    stop = threading.Event()
    if phase == "reply":
        silent_peer.mode["value"] = "websocket"
    monkeypatch.setattr(api.decky, "_DECKY_PORT", silent_peer.port)

    def work():
        connection = cancel_call(api.decky._DeckySocket, "only-a-fixture-token", stop=stop)
        try:
            return connection.receive_json(10)
        finally:
            connection.close()

    thread, results, errors = thread_call(work)
    try:
        qtbot.waitUntil(silent_peer.entered.is_set, timeout=2000)
        stop.set()
        thread.join(2)
        assert not thread.is_alive() and results == []
        assert len(errors) == 1 and isinstance(errors[0], InterruptedError)
    finally:
        stop.set()
        if thread.is_alive():
            silent_peer.close()
        thread.join(3)


def test_decky_send_preserves_cancellation_after_real_websocket_handshake(api, silent_peer, monkeypatch):
    stop = threading.Event()
    silent_peer.mode["value"] = "websocket"
    monkeypatch.setattr(api.decky, "_DECKY_PORT", silent_peer.port)
    connection = cancel_call(api.decky._DeckySocket, "fixture-token", stop=stop)
    try:
        assert silent_peer.entered.wait(1)
        stop.set()
        with pytest.raises(InterruptedError):
            connection.send_json({"type": 0, "id": 1, "route": "fixture/cancelled"})
    finally:
        connection.close()


def test_decky_uninstall_preserves_cancellation_of_its_real_socket(
    api, silent_peer, tmp_path, qtbot, monkeypatch,
):
    stop = threading.Event()
    silent_peer.mode["value"] = "websocket"
    monkeypatch.setattr(api.decky, "_DECKY_PORT", silent_peer.port)
    monkeypatch.setattr(api.decky, "_read_auth_token", lambda: "fixture-token")
    homebrew = tmp_path / "homebrew"
    plugin = homebrew / "plugins/MDA"
    plugin.mkdir(parents=True)
    metadata = plugin / "plugin.json"
    metadata.write_text(json.dumps({"name": "MDA", "author": "Dilichan"}))
    thread, results, errors = thread_call(lambda: cancel_call(api.decky.uninstall_plugin, homebrew, stop=stop))
    try:
        qtbot.waitUntil(silent_peer.received.is_set, timeout=2000)
        stop.set()
        thread.join(2)
        assert not thread.is_alive() and results == []
        assert len(errors) == 1 and isinstance(errors[0], InterruptedError)
        assert metadata.is_file(), "fixture peer never acknowledged a real uninstall"
    finally:
        stop.set()
        if thread.is_alive():
            # Allow the uncancellable immutable baseline to finish after the
            # failed assertion, without leaving its 15 s poll in the runner.
            silent_peer.close()
            metadata.unlink(missing_ok=True)
            plugin.rmdir()
        thread.join(3)
        assert not thread.is_alive()


@pytest.fixture
def managed_decky(api, tmp_path, settings, monkeypatch):
    settings.general.theme = "dark"
    homebrew = tmp_path / "homebrew"
    plugin = homebrew / "plugins/MDA"
    plugin.mkdir(parents=True)
    (plugin / "plugin.json").write_text(json.dumps({"name": "MDA", "author": "Dilichan"}))
    (plugin / "package.json").write_text(json.dumps({"version": "1"}))
    archive = tmp_path / "MDA.zip"
    archive.write_bytes(b"test archive")
    offer = api.decky.DeckyOffer(archive, homebrew, "1", "1")
    monkeypatch.setattr(api.decky, "detect_offer", lambda **_kwargs: offer)
    controller = api.app.AppController(SimpleNamespace(settings=settings))
    yield controller, homebrew
    shutdown = getattr(controller, "shutdown", None)
    if shutdown is not None:
        shutdown()


def test_one_quit_cancels_real_optional_publication_and_decky_reinstall_together(
    api, component_store, managed_decky, settings, monkeypatch, qtbot,
):
    from PySide6.QtCore import QTimer

    store = component_store
    controller, _homebrew = managed_decky
    app = api.application.Application(SimpleNamespace(settings=settings))
    app._controllers["app"] = controller
    startup = app.startup()
    store.phase["value"] = "download"
    app._background_updates = (dataclass_replace(store.release, startup_required=False),)
    entered, release = threading.Event(), threading.Event()
    component_done, decky_done = threading.Event(), threading.Event()
    calls, changes, closed = [], [], []
    native_component, native_reinstall = api.component.install, api.decky.reinstall_plugin

    def component(item, **kwargs):
        try:
            return native_component(item, **kwargs)
        finally:
            component_done.set()

    def reinstall(offer, **kwargs):
        try:
            return native_reinstall(offer, **kwargs)
        finally:
            decky_done.set()

    def uninstall(_homebrew, **_kwargs):
        calls.append("uninstall")
        entered.set()
        assert release.wait(4)

    monkeypatch.setattr(api.component, "install", component)
    monkeypatch.setattr(api.decky, "reinstall_plugin", reinstall)
    monkeypatch.setattr(api.decky, "uninstall_plugin", uninstall)
    monkeypatch.setattr(api.decky, "install_plugin", lambda *_a, **_k: calls.append("install"))
    def close_boot(_boot, **_kwargs):
        assert component_done.is_set() and decky_done.is_set(), "storage closed under a live installer"
        closed.append(True)
        return True

    monkeypatch.setattr(api.application, "shutdown", close_boot)
    controller.deckyPluginStateChanged.connect(lambda: changes.append(controller.deckyPluginState))
    try:
        app._start_background_component_updates()
        controller.requestDeckyPluginReinstall()
        controller.installDeckyPlugin()
        qtbot.waitUntil(lambda: store.phase["entered"].is_set() and entered.is_set(), timeout=2000)
        QTimer.singleShot(40, store.phase["release"].set)
        QTimer.singleShot(40, release.set)
        app._on_quit()
        before = list(changes)
    finally:
        store.phase["release"].set()
        release.set()
        qtbot.waitUntil(lambda: component_done.is_set() and decky_done.is_set(), timeout=4000)
        drain_controller(startup, qtbot)
        drain_controller(controller, qtbot)
    assert calls == ["uninstall"]
    assert changes == before
    assert all((store.binary / name).read_bytes() == b"OLD:" + name.encode() for name in store.payloads)
    assert store.cu.installed_versions()[store.release.name] == "1"
    assert app._background_updates == ()
    app._on_quit()
    assert closed == [True]


def test_decky_reinstall_shutdown_between_effects_cannot_install_or_publish_late_ui(
    api, managed_decky, monkeypatch, qtbot,
):
    controller, homebrew = managed_decky
    entered, release = threading.Event(), threading.Event()
    calls, changes = [], []
    gui = threading.get_ident()

    def uninstall(folder, **_kwargs):
        assert folder == homebrew and threading.get_ident() != gui
        calls.append("uninstall")
        entered.set()
        assert release.wait(4)

    monkeypatch.setattr(api.decky, "uninstall_plugin", uninstall)
    monkeypatch.setattr(api.decky, "install_plugin", lambda *_a, **_k: calls.append("install"))
    controller.deckyPluginStateChanged.connect(lambda: changes.append(controller.deckyPluginState))
    try:
        controller.requestDeckyPluginReinstall()
        controller.installDeckyPlugin()
        qtbot.waitUntil(entered.is_set, timeout=2000)
        close_controller(controller)
        controller.installDeckyPlugin()
        before = list(changes)
    finally:
        release.set()
        drain_controller(controller, qtbot)
    assert calls == ["uninstall"], "a cancelled reinstall began its next external effect"
    assert changes == before, "a late worker result changed UI after shutdown"


def test_reentrant_decky_shutdown_during_state_signal_submits_no_job(api, managed_decky, monkeypatch, qtbot):
    controller, _homebrew = managed_decky
    calls = []
    monkeypatch.setattr(api.decky, "reinstall_plugin", lambda *_a, **_k: calls.append("reinstall"))
    controller.requestDeckyPluginReinstall()
    controller.deckyPluginStateChanged.connect(
        lambda: close_controller(controller) if controller.deckyPluginBusy else None,
    )
    controller.installDeckyPlugin()
    drain_controller(controller, qtbot)
    assert calls == [], "reentrant shutdown reserved work after the quit signal"


def test_decky_install_intent_is_captured_before_reentrant_state_delivery(api, managed_decky, monkeypatch, qtbot):
    controller, _homebrew = managed_decky
    calls = []
    monkeypatch.setattr(api.decky, "reinstall_plugin", lambda *_a, **_k: calls.append("reinstall"))
    monkeypatch.setattr(api.decky, "install_plugin", lambda *_a, **_k: calls.append("install"))
    controller.requestDeckyPluginReinstall()

    def changed():
        if controller.deckyPluginBusy:
            controller._decky_reinstall = False

    controller.deckyPluginStateChanged.connect(changed)
    try:
        controller.installDeckyPlugin()
        qtbot.waitUntil(lambda: not controller.deckyPluginBusy, timeout=2000)
        assert calls == ["reinstall"]
    finally:
        drain_controller(controller, qtbot)


def test_decky_installed_version_poll_stops_without_waiting_for_the_deadline(api, tmp_path):
    stop = threading.Event()
    stop.set()
    offer = api.decky.DeckyOffer(tmp_path / "MDA.zip", tmp_path / "homebrew", "2", "1")
    with pytest.raises(InterruptedError):
        cancel_call(api.decky._wait_for_installed_version, offer, time.monotonic() + 0.3, stop=stop)


@pytest.mark.asyncio
async def test_plugin_waiter_cancellation_does_not_cancel_shared_recovery(api, monkeypatch):
    module = api.plugin
    plugin = module.Plugin()
    plugin._spawned = None
    entered, release = asyncio.Event(), asyncio.Event()
    calls = []

    async def answers():
        return False

    async def recover():
        calls.append("recovery")
        entered.set()
        await release.wait()

    monkeypatch.setattr(plugin, "_answers", answers)
    monkeypatch.setattr(plugin, "_recover_service", recover)
    first = asyncio.create_task(plugin._ensure_service())
    second = asyncio.create_task(plugin._ensure_service())
    try:
        await asyncio.wait_for(entered.wait(), 2)
        first.cancel()
        with pytest.raises(asyncio.CancelledError):
            await first
        await asyncio.sleep(0)
        assert calls == ["recovery"]
        assert not second.done(), "one RPC cancelled the plugin-owned recovery of another"
        release.set()
        await asyncio.wait_for(second, 2)
        assert calls == ["recovery"]
    finally:
        release.set()
        for task in (first, second):
            if not task.done():
                task.cancel()
        await asyncio.gather(first, second, return_exceptions=True)
        await plugin._unload()


@pytest.mark.asyncio
async def test_plugin_unload_reaps_its_real_systemctl_child_and_starts_no_fallback(
    api, tmp_path, monkeypatch,
):
    module = api.plugin
    plugin = module.Plugin()
    plugin._spawned = None
    created = []
    fallback = []
    original = asyncio.create_subprocess_exec
    ready = tmp_path / "systemctl-ready"

    async def child(*arguments, **kwargs):
        assert arguments[:2] == ("systemctl", "--user")
        assert "stop" not in arguments, "plugin unload must never stop the MDA service"
        process = await original(
            sys.executable, "-c",
            "import sys,time;from pathlib import Path;Path(sys.argv[1]).write_text('ready');time.sleep(30)",
            str(ready), **kwargs,
        )
        created.append(process)
        return process

    async def no_answer():
        return False

    async def launch():
        fallback.append(True)

    monkeypatch.setattr(module.asyncio, "create_subprocess_exec", child)
    # The Linux plugin is imported on Windows too; only its host-session
    # lookup is redirected, while asyncio's subprocess is still native.
    monkeypatch.setattr(module, "session_env", lambda: dict(os.environ))
    monkeypatch.setattr(plugin, "_answers", no_answer)
    monkeypatch.setattr(plugin, "_launch_from_descriptor", launch)
    monkeypatch.setattr(plugin, "_process_alive", lambda: False)
    first = asyncio.create_task(plugin._ensure_service())
    second = asyncio.create_task(plugin._ensure_service())
    try:
        deadline = asyncio.get_running_loop().time() + 3
        while not ready.exists() and asyncio.get_running_loop().time() < deadline:
            await asyncio.sleep(0.01)
        assert ready.exists() and len(created) == 1
        await asyncio.wait_for(plugin._unload(), 2)
        await asyncio.sleep(0.05)
        assert created[0].returncode is not None, "unload abandoned its pending systemctl child"
        assert fallback == []
        for task in (first, second):
            with pytest.raises(asyncio.CancelledError):
                await task
        with pytest.raises(RuntimeError, match="выгружен"):
            await plugin._ensure_service()
    finally:
        for task in (first, second):
            if not task.done():
                task.cancel()
        await asyncio.gather(first, second, return_exceptions=True)
        for process in created:
            if process.returncode is None:
                process.kill()
            await process.wait()


@pytest.mark.asyncio
async def test_plugin_retrieves_failure_when_every_rpc_waiter_has_gone(api, monkeypatch):
    plugin = api.plugin.Plugin()
    plugin._spawned = None
    entered, release = asyncio.Event(), asyncio.Event()
    loop = asyncio.get_running_loop()
    lost = []
    old = loop.get_exception_handler()
    loop.set_exception_handler(lambda _loop, context: lost.append(context))

    async def answers():
        return False

    async def fail():
        entered.set()
        await release.wait()
        raise RuntimeError("controlled recovery refusal")

    monkeypatch.setattr(plugin, "_answers", answers)
    monkeypatch.setattr(plugin, "_recover_service", fail)
    waiter = asyncio.create_task(plugin._ensure_service())
    try:
        await asyncio.wait_for(entered.wait(), 2)
        recovery = getattr(plugin, "_ensure_task", None)
        assert recovery is not None, "recovery must have an owner independent of its RPC waiter"
        waiter.cancel()
        await asyncio.gather(waiter, return_exceptions=True)
        release.set()
        await asyncio.sleep(0.05)
        assert recovery.done() and not recovery.cancelled()
        assert recovery._log_traceback is False, "failed unawaited recovery did not retrieve its exception"
        assert lost == []
    finally:
        release.set()
        waiter.cancel()
        await asyncio.gather(waiter, return_exceptions=True)
        await plugin._unload()
        loop.set_exception_handler(old)
