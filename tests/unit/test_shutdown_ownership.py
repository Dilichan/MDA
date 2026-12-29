"""One Qt shutdown boundary owns accepted disk, SQL, HTTP and child work.

External peer/probe input alone is controlled. SQLite, fsync/replace, queued
Qt replies, native worker epilogues, sockets and the harmless Python child are
real. Every hold is registered for cleanup before the work can start.
"""

from __future__ import annotations

import contextlib
import hashlib
import importlib
import importlib.util
import io
import json
import os
import socket
import sqlite3
import subprocess
import sys
import tarfile
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from PySide6.QtCore import QCoreApplication, QEvent, QObject, QTimer

ROOT = Path(__file__).resolve().parents[2]
URL = "https://example.invalid/media/room/current.mp4"
_NATIVE_GRAPH_APP = None


@pytest.fixture(scope="session", autouse=True)
def shutdown_sources(request, tmp_path_factory):
    revision = request.config.getoption("--shutdown-baseline-revision")
    if not revision:
        yield
        return
    archive = ROOT / "tests/.pytest_cache" / f"shutdown-baseline-{revision}.tar"
    data = archive.read_bytes()
    assert hashlib.sha256(data).hexdigest() == archive.with_suffix(".sha256").read_text().strip()
    target = tmp_path_factory.mktemp("shutdown-baseline")
    with tarfile.open(fileobj=io.BytesIO(data)) as source:
        assert source.pax_headers.get("comment", "").startswith(revision)
        source.extractall(target, filter="data")
    saved = {name: module for name, module in sys.modules.items()
             if name == "mediadl" or name.startswith("mediadl.")}
    for name in saved:
        del sys.modules[name]
    package = target / "src/mediadl"
    spec = importlib.util.spec_from_file_location(
        "mediadl", package / "__init__.py", submodule_search_locations=[str(package)],
    )
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules["mediadl"] = module
    spec.loader.exec_module(module)
    try:
        yield
    finally:
        for name in list(sys.modules):
            if name == "mediadl" or name.startswith("mediadl."):
                del sys.modules[name]
        sys.modules.update(saved)


def begin(owner):
    method = getattr(owner, "begin_shutdown", None)
    if method is None:
        method = getattr(owner, "shutdown", None) or getattr(owner, "close", None) or owner.stop
    return method()


def native_graph_in_child(request, tmp_path):
    """Real font registration requires a GUI app from the process's start."""
    global _NATIVE_GRAPH_APP
    if os.environ.get("MDA_SHUTDOWN_NATIVE_GRAPH_CHILD") == request.node.name:
        from PySide6.QtGui import QGuiApplication

        app = QCoreApplication.instance()
        if app is None:
            app = QGuiApplication(["mda-shutdown-native-graph"])
        assert isinstance(app, QGuiApplication)
        _NATIVE_GRAPH_APP = app
        return True
    from tests.unit.isolated_child import run_isolated_child

    revision = request.config.getoption("--shutdown-baseline-revision")
    args = (f"--shutdown-baseline-revision={revision}",) if revision else ()
    run_isolated_child(
        __file__, request.node.name, tmp_path, timeout=35,
        env={**os.environ, "MDA_SHUTDOWN_NATIVE_GRAPH_CHILD": request.node.name},
        pytest_args=args,
    )
    return False


@pytest.fixture
def lab(shutdown_sources, settings, database, tmp_path, monkeypatch, qapp, qtbot):
    from mediadl.app import application, bootstrap
    from mediadl.services import (
        background_jobs,
        cleanup,
        decky_install,
        diagnostics,
        resource_monitor,
        settings_persistence,
    )
    from mediadl.utils import paths, state_file
    from mediadl.watch import (
        browser_player,
        fragmented,
        handoff,
        local_copy,
        pinned_http,
        player_proxy,
        wayland_hotkeys,
    )

    before_threads = set(threading.enumerate())
    gates, owners, apps, children, native_threads = [], [], [], [], []
    copy_root = tmp_path / "copies"
    settings_file = tmp_path / "settings/settings.json"
    monkeypatch.setattr(local_copy, "copies_root", lambda: copy_root)
    monkeypatch.setattr(paths, "settings_path", lambda: settings_file)
    monkeypatch.setattr(decky_install, "detect_offer", lambda **_kwargs: None)
    local_copy._IN_USE.clear()
    boot = bootstrap.BootstrapResult(settings, database, tmp_path / "mda.log", None, None)

    def gate():
        entered, release = threading.Event(), threading.Event()
        gates.append(release)
        return entered, release

    def app(*, controllers=False):
        owner = application.Application(boot)
        owner._app = qapp
        apps.append(owner)
        if controllers:
            owner.build_controllers()
        return owner

    yield SimpleNamespace(
        app=app, apps=apps, owners=owners, children=children, native_threads=native_threads,
        gate=gate, gates=gates, settings=settings, database=database, boot=boot,
        gui=threading.get_ident(), target=settings_file, application=application,
        jobs=background_jobs, cleanup=cleanup, diagnostics=diagnostics,
        resources=resource_monitor, stores=settings_persistence, state=state_file,
        paths=paths, local=local_copy, browser=browser_player, fragment=fragmented,
        handoff=handoff, http=pinned_http, proxy=player_proxy, portal=wayland_hotkeys,
    )
    # Cleanup is registered by the platform runner and here before any held work.
    for release in gates:
        release.set()
    for child in children:
        if child.poll() is None:
            child.kill()
        child.wait(timeout=4)
    for owner in owners:
        with contextlib.suppress(Exception):
            begin(owner)
    for owner in apps:
        if not owner._closing:
            owner._on_quit()
    for owner in owners:
        if hasattr(owner, "drained"):
            qtbot.waitUntil(lambda owner=owner: owner.drained, timeout=5000)
    for child in children:
        player_proxy.processes.release_owned(child)  # No-op once its owner retired it.
    native_threads.extend(thread for thread in threading.enumerate()
                          if thread not in before_threads and not thread.name.startswith("Dummy-"))
    until = time.monotonic() + 5
    while time.monotonic() < until:
        qapp.processEvents()
        if all(not thread.is_alive() for thread in native_threads):
            break
        time.sleep(0.005)
    for thread in native_threads:
        thread.join(timeout=1)
        assert not thread.is_alive(), "test left an owned native worker"
    for owner in owners:
        if isinstance(owner, QObject):
            for job in owner.findChildren(background_jobs.LatestJob):
                assert job._pool.waitForDone(4000), "test left an owned Qt runnable"
    qtbot.wait(50)
    local_copy._IN_USE.clear()


def test_application_binds_runtime_settings_and_drains_sql_fsync_epilogue_before_close(
    request, tmp_path, monkeypatch,
):
    if not native_graph_in_child(request, tmp_path):
        return
    lab, qtbot = request.getfixturevalue("lab"), request.getfixturevalue("qtbot")
    owner = lab.app(controllers=True)
    store = getattr(owner, "_settings_store", None)
    # Run actual runtime actions rather than asserting only a new class exists.
    threads, closed, events, callbacks = [], [], [], []
    entered, release = lab.gate()
    fsync_entered, fsync_release = lab.gate()
    epilogue, epilogue_release = lab.gate()
    native_fsync, native_close = os.fsync, lab.database.close
    native_run = lab.jobs._LatestTask.run
    job = lab.jobs.LatestJob(owner._controllers["history"])

    def work(_stop):
        threads.append(threading.get_ident())
        lab.database.execute("CREATE TABLE shutdown_probe (value TEXT)")
        lab.database.execute("INSERT INTO shutdown_probe VALUES ('accepted')")
        entered.set()
        assert release.wait(5)
        lab.database.execute("INSERT INTO shutdown_probe VALUES ('accepted before close')")

    def physical_run(task):
        native_run(task)
        if task.owner is job:
            epilogue.set()
            assert epilogue_release.wait(5)

    def fsync(descriptor):
        threads.append(threading.get_ident())
        fsync_entered.set()
        assert fsync_release.wait(5)
        return native_fsync(descriptor)

    def close():
        assert lab.database.query_one("SELECT COUNT(*) AS n FROM shutdown_probe")["n"] == 2
        closed.append((threading.get_ident(), epilogue_release.is_set(),
                       json.loads(lab.target.read_text())["general"]["download_directory"]))
        return native_close()

    monkeypatch.setattr(lab.jobs._LatestTask, "run", physical_run)
    monkeypatch.setattr(os, "fsync", fsync)
    monkeypatch.setattr(lab.database, "close", close)
    job.submit(work)
    qtbot.waitUntil(entered.is_set)
    lab.settings.general.download_directory = "final snapshot"
    # The UI requests a runtime save through the same configured model.
    def during_drain():
        callbacks.append(owner._closing)
        events.append("qt alive")
        assert not closed, "database closed underneath an accepted writer"
        release.set()
        fsync_release.set()
        epilogue_timer.start(40)

    def finish_epilogue():
        events.append("physical release")
        assert epilogue.is_set()
        assert not job.idle, "queued completion is not physical runnable exit"
        assert not closed
        epilogue_release.set()

    drain_timer, epilogue_timer = QTimer(), QTimer()
    for timer in (drain_timer, epilogue_timer):
        timer.setSingleShot(True)
    drain_timer.timeout.connect(during_drain)
    epilogue_timer.timeout.connect(finish_epilogue)
    drain_timer.start(40)
    # A non-Qt watchdog bounds a broken synchronous baseline and makes it fail
    # by the observed ordering, rather than hang the entire run.
    watchdog = threading.Timer(0.8, lambda: (release.set(), fsync_release.set(), epilogue_release.set()))
    watchdog.start()
    try:
        began = time.monotonic()
        lab.settings.request_save()
        runtime_elapsed = time.monotonic() - began
        owner._on_quit()
        assert runtime_elapsed < 0.3, "runtime settings request blocked the GUI on fsync"
        assert store is not None, "runtime settings still use the synchronous standalone path"
        assert callbacks == [True] and events == ["qt alive", "physical release"]
        assert closed == [(closed[0][0], True, "final snapshot")]
        assert closed[0][0] != lab.gui, "SQLite optimize/close ran on the GUI thread"
        assert all(thread != lab.gui for thread in threads), "fsync or SQL blocked the GUI thread"
        assert lab.database._conn is None
        assert store.saved and store.drained
        assert owner._shutdown_complete
        assert job.idle
        assert lab.database.path.exists()
    finally:
        watchdog.cancel()
        drain_timer.stop()
        epilogue_timer.stop()
        release.set()
        fsync_release.set()
        epilogue_release.set()
        watchdog.join()
        # The recorder is only for the application close, not fixture teardown.
        monkeypatch.setattr(lab.database, "close", native_close)


def test_shutdown_seals_all_entry_owners_before_local_api_close_callback(request, tmp_path):
    if not native_graph_in_child(request, tmp_path):
        return
    lab = request.getfixturevalue("lab")
    owner = lab.app(controllers=True)
    seen = []
    controller = owner._controllers["player"]
    queue = owner._services["queue_manager"]
    queue._paused = True
    initial = controller.playlistCount

    class Bridge:
        def close(self):
            seen.append(controller.addLink("https://example.invalid/late-video"))
            seen.append(queue.add("https://example.invalid/late-queued-video")[0] == "")
            seen.append(owner._controllers["app"]._closing)

    owner._services["local_api"] = Bridge()
    owner._on_quit()
    assert seen == [False, True, True], "shutdown exposed a signal while another owner still admitted work"
    assert controller.playlistCount == initial


def test_clean_application_exit_persists_final_settings_as_positive_control(lab):
    owner = lab.app()
    lab.settings.general.download_directory = "clean ordinary exit"
    owner._on_quit()
    assert lab.database._conn is None
    assert json.loads(lab.target.read_text())["general"]["download_directory"] == "clean ordinary exit"


@pytest.mark.parametrize("failure", ["optimize", "close"])
def test_sqlite_finalizer_preserves_real_connection_on_close_failure_and_still_closes_after_optimize_failure(
    lab, failure, caplog,
):
    connection = lab.database._conn
    closed = []

    class Connection:
        def execute(self, sql):
            if failure == "optimize":
                raise sqlite3.OperationalError("injected optimize refusal")
            return connection.execute(sql)

        def close(self):
            if failure == "close":
                raise sqlite3.OperationalError("injected close refusal")
            connection.close()
            closed.append(True)

    proxy = Connection()
    lab.database._conn = proxy
    try:
        lab.database.close()
        if failure == "close":
            assert lab.database._conn is proxy, "failed close lost its only live connection owner"
            assert not closed
            assert connection.execute("SELECT 1").fetchone()[0] == 1
        else:
            assert closed == [True], "optimize failure skipped the actual SQLite close"
            assert lab.database._conn is None
            with pytest.raises(sqlite3.ProgrammingError, match="closed"):
                connection.execute("SELECT 1")
        assert caplog.records
    finally:
        # Restore the same real connection so normal fixture cleanup owns it.
        lab.database._conn = connection
        if closed:
            lab.database._conn = None


def test_failed_final_settings_publication_is_explicit_not_clean_shutdown(lab, monkeypatch, caplog):
    owner = lab.app()
    lab.settings.general.download_directory = "unpublishable"

    def refuse(*_args, **_kwargs):
        raise OSError("injected replacement refusal")

    monkeypatch.setattr(lab.state, "replace", refuse)
    owner._on_quit()
    assert not getattr(owner, "_shutdown_complete", True), "failed final settings publication reported clean shutdown"
    assert not lab.target.exists()
    assert "Последние настройки не сохранены" in caplog.text
    assert lab.database._conn is None


@pytest.mark.parametrize("handoff_enabled", [False, True])
def test_both_playback_controllers_and_late_global_trim_share_application_handoff_lease(
    request, monkeypatch, tmp_path, handoff_enabled,
):
    if not native_graph_in_child(request, tmp_path):
        return
    lab, qtbot = request.getfixturevalue("lab"), request.getfixturevalue("qtbot")
    owner = lab.app(controllers=True)
    watch, player = owner._controllers["watch"], owner._controllers["player"]
    source = tmp_path / "source.mp4"
    source.write_bytes(b"complete media for another mode")
    prepared = lab.local.keep_as_copy(URL, source, "Room clip")
    assert prepared is not None
    found = lab.local.find_copy(URL)
    assert found is not None
    watch._copy.fetch(URL, pin="")
    qtbot.waitUntil(lambda: watch._copy.path == str(found.file), timeout=3000)
    assert watch._copy.path == str(found.file)
    watch._handoff_saved = handoff_enabled
    ticket = {"copy_dir": found.folder.name} if handoff_enabled else None
    monkeypatch.setattr(lab.handoff, "read", lambda: ticket)
    if handoff_enabled:
        # The application sees a confirmed file owner snapshot, not a bool
        # plus a synchronous reread that the production path no longer does.
        monkeypatch.setattr(lab.handoff, "save", lambda _ticket: True)
        watch._handoff_file.publish(ticket)
        qtbot.waitUntil(lambda: all(job.idle for job in watch.findChildren(lab.jobs.LatestJob)))
    entered, release = lab.gate()
    late = lab.jobs.LatestJob(player)
    observations = []

    def late_cleanup(_stop):
        entered.set()
        assert release.wait(5)
        lab.local.trim_cache(keep=0)
        observations.append(found.file.is_file())

    late.submit(late_cleanup)
    qtbot.waitUntil(entered.is_set)
    QTimer.singleShot(60, release.set)
    watchdog = threading.Timer(0.8, release.set)
    watchdog.start()
    try:
        owner._on_quit()
        assert observations == [handoff_enabled]
        assert found.file.is_file() is handoff_enabled
        owner._on_quit()
        assert found.file.is_file() is handoff_enabled
        assert watch._copy.active_workers == 0 and player._copy.active_workers == 0
        if handoff_enabled:
            # A fresh process marker plus the confirmed ticket adopts the same
            # bytes, and a network attempt is an immediate test failure.
            monkeypatch.setattr(lab.cleanup, "_RUN_MARKER", "recipient000")
            lab.local._IN_USE.clear()
            lab.local.sweep_orphans()
            monkeypatch.setattr(lab.local._FetchTask, "_take_from_room",
                                lambda *_a, **_kw: pytest.fail("handoff downloaded again"))
            adopted = lab.local.LocalCopy(lab.settings)
            lab.owners.append(adopted)
            adopted.fetch(URL, pin="")
            qtbot.waitUntil(lambda: bool(adopted.path), timeout=3000)
            assert adopted.path
            assert Path(adopted.path).read_bytes() == b"complete media for another mode"
    finally:
        release.set()
        watchdog.cancel()
        watchdog.join()


def test_shutdown_timeout_keeps_storage_and_lease_without_claiming_drain(lab, monkeypatch, caplog):
    owner = lab.app()
    entered = []

    class HeldOwner(QObject):
        drained = False

    class Lease:
        def __enter__(self):
            entered.append("hold")

        def __exit__(self, *_args):
            entered.append("released")

    class Watch(HeldOwner):
        def preserve_handoff_copy(self):
            return Lease()

        def shutdown(self):
            pass

    owner._controllers["watch"] = Watch()
    monkeypatch.setattr(lab.application, "SHUTDOWN_DEADLINE_MS", 70, raising=False)
    owner._on_quit()
    assert lab.database._conn is not None, "timeout closed storage under an undrained owner"
    assert entered == ["hold"], "timeout released the shared handoff protection"
    assert "фактический выход не подтверждён" in caplog.text
    assert not owner._shutdown_complete
    # Release only after the failed-boundary assertions, so the test does not
    # leave a deliberate held ExitStack in its own environment.
    if getattr(owner, "_shutdown_preservation", None) is not None:
        owner._shutdown_preservation.close()


def test_real_qt_quit_repeated_during_worker_drain_does_not_break_nested_loop(
    request, tmp_path, monkeypatch,
):
    if os.environ.get("MDA_SHUTDOWN_CHILD") != "1":
        from tests.unit.isolated_child import run_isolated_child

        revision = request.config.getoption("--shutdown-baseline-revision")
        args = (f"--shutdown-baseline-revision={revision}",) if revision else ()
        run_isolated_child(
            __file__, request.node.name, tmp_path, timeout=30,
            env={**os.environ, "MDA_SHUTDOWN_CHILD": "1"}, pytest_args=args,
        )
        return
    from mediadl.app import application
    from mediadl.services.background_jobs import LatestJob

    owner = application.Application()
    app = owner.create(["mda-shutdown-test"])
    gate, release = threading.Event(), threading.Event()
    after_signal, pulses = [], []

    class Service(QObject):
        def __init__(self):
            super().__init__(app)
            self.job = LatestJob(self)

        def work(self, _stop):
            gate.set()
            assert release.wait(5)
            after_signal.append("physical work returned")

    service = Service()
    owner._services["held"] = service
    service.job.submit(service.work)
    assert gate.wait(3)
    pulse = QTimer()
    pulse.setInterval(10)
    pulse.timeout.connect(lambda: pulses.append(1))
    pulse.start()
    QTimer.singleShot(10, app.quit)
    QTimer.singleShot(30, app.quit)
    QTimer.singleShot(45, lambda: QCoreApplication.postEvent(app, QEvent(QEvent.Type.Quit)))
    QTimer.singleShot(100, release.set)
    watchdog = threading.Timer(1.0, release.set)
    watchdog.start()
    try:
        app.exec()
        assert after_signal == ["physical work returned"], "real Qt quit abandoned the accepted worker"
        assert len(pulses) >= 5, "quit drain blocked Qt or a repeated quit exited its nested loop"
        assert service.job.idle, "application returned before the runnable physically exited"
    finally:
        release.set()
        pulse.stop()
        watchdog.cancel()
        watchdog.join()
        assert service.job._pool.waitForDone(4000)


def test_player_reaps_real_helper_and_async_release_before_drain(lab, qtbot, tmp_path, monkeypatch):
    player = lab.proxy.PlayerProcess()
    lab.owners.append(player)
    permit = tmp_path / "allow-child-exit"
    code = "import pathlib,time,sys\np=pathlib.Path(sys.argv[1])\nwhile not p.exists(): time.sleep(.005)\n"
    flags = {"creationflags": subprocess.CREATE_NO_WINDOW} if sys.platform == "win32" else {}
    # The player's child always belongs to the common process owner.
    child = lab.proxy.processes.popen_owned([sys.executable, "-c", code, str(permit)], **flags)
    lab.children.append(child)
    player._process = child
    entered, release = lab.gate()

    def release_source(_source):
        entered.set()
        assert release.wait(5)

    monkeypatch.setattr(lab.proxy, "_wait_for_windows_file_release", release_source)
    watchdog = threading.Timer(0.8, lambda: (permit.touch(), release.set()))
    watchdog.start()
    try:
        start = time.monotonic()
        begin(player)
        assert time.monotonic() - start < 0.3, "quit synchronously waited for the child"
        assert player._process is child and child.poll() is None
        assert not getattr(player, "drained", False)
        assert not player.start(), "shutdown restarted its child"
        permit.touch()
        qtbot.waitUntil(entered.is_set, timeout=2500)
        assert child.returncode is not None
        assert not player.drained, "PID exit incorrectly stood in for source release"
        release.set()
        qtbot.waitUntil(lambda: player.drained, timeout=2500)
        assert player._process is None
        begin(player)
        assert player.drained
    finally:
        permit.touch()
        release.set()
        watchdog.cancel()
        watchdog.join()


def test_application_reaps_retired_player_and_tolerates_its_deleted_qt_children(
    request, tmp_path, caplog,
):
    if not native_graph_in_child(request, tmp_path):
        return
    lab = request.getfixturevalue("lab")
    owner = lab.app(controllers=True)
    controller = owner._controllers["player"]
    player = lab.proxy.PlayerProcess(controller)
    controller._player = player
    permit = tmp_path / "release-retired-player"
    code = "import pathlib,time,sys\np=pathlib.Path(sys.argv[1])\nwhile not p.exists(): time.sleep(.005)\n"
    flags = {"creationflags": subprocess.CREATE_NO_WINDOW} if sys.platform == "win32" else {}
    child = lab.proxy.processes.popen_owned([sys.executable, "-c", code, str(permit)], **flags)
    lab.children.append(child)
    player._process = child
    pulses = []
    heartbeat = QTimer()
    heartbeat.setInterval(15)
    heartbeat.timeout.connect(lambda: pulses.append(1))
    heartbeat.start()
    QTimer.singleShot(120, permit.touch)
    watchdog = threading.Timer(0.8, permit.touch)
    watchdog.start()
    try:
        owner._on_quit()
        assert child.poll() is not None
        assert len(pulses) >= 3, "retired player reap blocked the GUI event loop"
        assert getattr(owner, "_shutdown_complete", True), caplog.text
        assert lab.database._conn is None
        assert not controller._retired_players
    finally:
        permit.touch()
        heartbeat.stop()
        watchdog.cancel()
        watchdog.join()


@pytest.mark.parametrize("owner_kind", ["browser", "fragment"])
def test_http_handler_physical_epilogue_is_part_of_owner_drain(
    lab, qtbot, monkeypatch, tmp_path, owner_kind,
):
    if owner_kind == "browser":
        owner = lab.browser.BrowserPlayer()
        assert owner.start()
        server = owner._server
        target = owner.page_url
    else:
        payload = b"fragment bytes" * 20
        remote = lab.http.RemoteFile(size=len(payload), etag='"owned"', content_type="video/mp4")
        monkeypatch.setattr(lab.http, "probe_file", lambda *_a, **_kw: remote)
        monkeypatch.setattr(lab.http, "read_range", lambda _u, _p, start, end, **_kw: payload[start:end + 1])
        owner = lab.fragment.FragmentedMedia(URL, tmp_path / "stream", "", stopped=lambda: False)
        owner.start()
        server = owner._gateway
        target = owner.playback_url
    lab.owners.append(owner)
    entered, release = lab.gate()
    native_finish = server._finished_request
    returned = threading.Event()

    def finish(request):
        native_finish(request)
        entered.set()
        assert release.wait(5)
        returned.set()

    monkeypatch.setattr(server, "_finished_request", finish)
    from urllib.parse import urlsplit

    address = urlsplit(target)
    connection = socket.create_connection(("127.0.0.1", address.port), timeout=2)
    try:
        connection.sendall(f"GET {address.path} HTTP/1.0\r\nHost: localhost\r\n\r\n".encode())
        while connection.recv(16384):
            pass
        assert entered.wait(2)
        start = time.monotonic()
        begin(owner)
        assert time.monotonic() - start < 0.3, "HTTP owner joined in the GUI thread"
        qtbot.wait(100)
        assert not getattr(owner, "drained", False), "closed socket hid a still-running HTTP handler"
        application = lab.app()
        application._services["http_owner"] = owner
        QTimer.singleShot(60, release.set)
        application._on_quit()
        assert returned.is_set(), "application abandoned an accepted HTTP handler after socket close"
        assert owner.drained and server.drained
        begin(owner)
        assert owner.drained
    finally:
        connection.close()
        release.set()


def test_diagnostic_collector_sender_and_resource_worker_physically_drain_together(
    lab, qtbot, monkeypatch, tmp_path,
):
    destination = lab.diagnostics.Destination(
        "test", "wss://example.invalid/ws", "sha256:" + "a" * 64,
        token="test", consent=True, connected=True, debug_logs=True,
    )
    collector, collect_release = lab.gate()
    sender, send_release = lab.gate()
    sampled, sample_release = lab.gate()
    outbox = lab.diagnostics.DiagnosticOutbox(tmp_path / "diagnostics")
    native_enqueue = outbox.enqueue
    callbacks = []

    def enqueue(*args, **kwargs):
        collector.set()
        assert collect_release.wait(5)
        return native_enqueue(*args, **kwargs)

    def post(_url, _fp, _token, payload, _stopped=None):
        sender.set()
        assert send_release.wait(5)
        return payload["id"]

    class Sampler:
        def sample(self):
            sampled.set()
            assert sample_release.wait(5)
            return {"processes": []}

        def reset(self):
            pass

    # Seed a durable packet before holding the next accepted collection.
    native_enqueue(destination, "accepted old packet")
    monkeypatch.setattr(outbox, "enqueue", enqueue)
    reporter = lab.diagnostics.DiagnosticReporter(
        lambda: destination, outbox, lab.diagnostics.DiagnosticSender(outbox, post=post),
    )
    monitor = lab.resources.ResourceMonitor(sampler=Sampler(), interval_seconds=30)
    lab.owners.extend([reporter, monitor])
    reporter.set_save_callback(lambda *_args: callbacks.append("save"))
    reporter.set_delivery_callback(lambda *_args: callbacks.append("send"))
    reporter.update(destination)
    monitor.set_enabled(True)
    qtbot.waitUntil(lambda: collector.is_set() and sender.is_set() and sampled.is_set(), timeout=2000)
    lab.native_threads.extend([*getattr(reporter, "_threads", ()), monitor._thread])
    watchdog = threading.Timer(0.8, lambda: (collect_release.set(), send_release.set(), sample_release.set()))
    watchdog.start()
    try:
        started = time.monotonic()
        begin(reporter)
        begin(monitor)
        assert time.monotonic() - started < 0.3, "quit joined collector/sampler in the GUI thread"
        assert not getattr(reporter, "drained", False) and not getattr(monitor, "drained", False)
        assert reporter.snapshot_now() == ""
        collect_release.set()
        send_release.set()
        sample_release.set()
        qtbot.waitUntil(lambda: reporter.drained and monitor.drained, timeout=2500)
        assert callbacks == [], "closed diagnostics published a late UI result"
        assert monitor.snapshot() is None
        assert outbox.pending(destination), "late ACK erased retryable accepted diagnostics"
    finally:
        collect_release.set()
        send_release.set()
        sample_release.set()
        watchdog.cancel()
        watchdog.join()


def test_late_created_fragment_is_retained_until_its_gateway_exits(lab, qtbot, monkeypatch):
    local = lab.local.LocalCopy(lab.settings)
    lab.owners.append(local)
    created, release = lab.gate()
    held, finish = lab.gate()
    returned = threading.Event()
    streams = []
    remote = lab.http.RemoteFile(size=10, etag='"late"', content_type="video/mp4")
    monkeypatch.setattr(lab.http, "probe_file", lambda *_a, **_kw: remote)
    monkeypatch.setattr(lab.http, "read_range", lambda *_a, **_kw: b"0123456789")
    original = lab.fragment.FragmentedMedia

    class LateMedia(original):
        def __init__(self, *args, **kwargs):
            created.set()
            assert release.wait(5)
            super().__init__(*args, **kwargs)
            streams.append(self)
            native_close = self._close_gateway

            def close_gateway():
                held.set()
                assert finish.wait(5)
                native_close()
                returned.set()

            self._close_gateway = close_gateway
            # owned/attached may reach Qt before _FetchTask calls start().
            # This scenario holds an already running gateway's physical
            # exit, so establish that precondition before publishing it.
            self.start()

    monkeypatch.setattr(lab.fragment, "FragmentedMedia", LateMedia)
    local.fetch(URL, pin="")
    qtbot.waitUntil(created.is_set, timeout=2000)
    begin(local)
    release.set()
    qtbot.waitUntil(held.is_set, timeout=2500)
    assert not getattr(local, "drained", False), "cancel forgot a stream created after shutdown"
    assert streams and not returned.is_set()
    application = lab.app()
    application._services["copy_owner"] = local
    QTimer.singleShot(60, finish.set)
    application._on_quit()
    assert returned.is_set(), "application abandoned a cancelled stream's late-created gateway"
    assert local.drained
    assert streams[0].drained
    assert local.active_workers == 0


def test_rebinding_portal_keeps_one_old_thread_and_latest_pending_until_physical_exit(
    lab, qtbot, monkeypatch,
):
    entered, release = lab.gate()
    runs = []

    class Run:
        def __init__(self, _bindings, publish, activate):
            self.publish, self.activate = publish, activate
            self.cancelled = threading.Event()
            self._thread = threading.Thread(target=self.work, daemon=True)
            runs.append(self)
            lab.native_threads.append(self._thread)

        def work(self):
            entered.set()
            assert release.wait(5)
            self.publish({"toggle": "Ctrl+Space"}, False, "")
            self.activate("toggle")

        def start(self):
            self._thread.start()

        def cancel(self):
            self.cancelled.set()

        @property
        def drained(self):
            return not self._thread.is_alive()

    monkeypatch.setattr(lab.portal, "_PortalRun", Run)
    owner = lab.portal.WaylandPortalHotkeys()
    lab.owners.append(owner)
    calls = []
    owner.assignedChanged.connect(lambda *_args: calls.append("assigned"))
    owner.triggered.connect(lambda *_args: calls.append("triggered"))
    owner.register_all({"toggle": "Ctrl+Space"})
    assert entered.wait(2)
    for number in range(30):
        owner.register_all({"toggle": f"Ctrl+F{number % 10 + 1}"})
    assert len(runs) == 1, "rebinding spawned uncontrolled retired portal threads"
    begin(owner)
    assert not getattr(owner, "drained", False)
    begin(owner)
    release.set()
    qtbot.waitUntil(lambda: owner.drained, timeout=2500)
    assert calls == [], "retired portal delivered a stale activation after shutdown"
    assert len(runs) == 1
