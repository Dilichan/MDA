"""A failed partial GUI graph still owns accepted disk, SQL and native work.

The real entry point and Application construct their usual owners. Only the
external startup probes and controlled disk boundaries are replaced. Every
hold is released during teardown even on the immutable leaking baseline.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import threading
import time
from pathlib import Path

import pytest

from tests.unit.isolated_child import run_isolated_child

ROOT = Path(__file__).resolve().parents[2]
SOURCES = (
    "src/mediadl/app/application.py",
    "src/mediadl/app/main.py",
    "src/mediadl/services/settings_persistence.py",
    "src/mediadl/ui/controllers/settings_controller.py",
    "src/mediadl/queue/manager.py",
    "src/mediadl/queue/persistence.py",
    "src/mediadl/services/diagnostics.py",
)
CASES = ("window_early", "service_early", "service_late")


@pytest.mark.parametrize("case", CASES)
def test_failed_startup_drains_partial_graph(case, request, tmp_path, monkeypatch, settings, database):
    if os.environ.get("MDA_STARTUP_FAILURE_GUI_CHILD") != case:
        run_isolated_child(
            __file__, request.node.name, tmp_path, timeout=40,
            env={**os.environ, "MDA_STARTUP_FAILURE_GUI_CHILD": case,
                 "QT_QPA_PLATFORM": "offscreen", "QT_QUICK_BACKEND": "software"},
            pytest_args=("-c", str(ROOT / "pyproject.toml")), cwd=ROOT,
        )
        return
    _failure_journey(case, tmp_path, monkeypatch, settings, database)


def _failure_journey(case, tmp_path, monkeypatch, settings, database):
    from PySide6.QtCore import QCoreApplication, QEvent, QObject, QTimer, Signal
    from PySide6.QtGui import QGuiApplication

    import mediadl
    from mediadl.app import application, main
    from mediadl.app.bootstrap import BootstrapResult
    from mediadl.config.settings import SettingsSnapshot
    from mediadl.database.settings_repository import QueueStateRepository
    from mediadl.queue.manager import QueueManager
    from mediadl.services import background_jobs, cookies, diagnostics
    from mediadl.ui.controllers import settings_controller, watch_controller
    from mediadl.utils import paths

    assert QCoreApplication.instance() is None, "QGuiApplication must be first in its isolated child"
    assert Path(mediadl.__file__).resolve() == ROOT / "src/mediadl/__init__.py"
    assert Path(application.__file__).resolve() == ROOT / SOURCES[0]
    assert Path(main.__file__).resolve() == ROOT / SOURCES[1]
    print("STARTUP_SOURCE_IDENTITY", json.dumps({
        "root": str(ROOT), "cwd": str(Path.cwd()),
        "sha256": {name: hashlib.sha256((ROOT / name).read_bytes()).hexdigest() for name in SOURCES},
    }), flush=True)

    gui = threading.get_ident()
    before_threads = set(threading.enumerate())
    owners, gates, timers = [], [], []
    captured, entered, physical = {}, {}, {}
    callbacks, closes, heartbeats, violations = [], [], [], []
    settings_target = tmp_path / "persisted/settings.json"
    monkeypatch.setattr(paths, "settings_path", lambda: settings_target)
    owner = application.Application()
    boot = BootstrapResult(settings, database, tmp_path / "mda.log", None, None)

    def gate(name):
        incoming, release = threading.Event(), threading.Event()
        gates.append(release)
        entered[name] = incoming
        return incoming, release

    cookie_entered, cookie_release = gate("cookie")
    sql_entered, sql_release = gate("sql")
    write_entered, write_release = gate("settings")
    epilogue_entered, epilogue_release = gate("physical epilogue")
    reporter_entered, reporter_release = gate("reporter")
    _cookie_finish_entered, cookie_finish_release = gate("cookie physical finish")
    epilogue_wait = {"deadline": 0.0, "timer": None}
    physical["settings"] = threading.Event()
    physical["cookie"] = threading.Event()
    physical["sql"] = threading.Event()

    native_clean = cookies.clean_cookie_files
    native_write = SettingsSnapshot.write
    native_save = QueueStateRepository.save_task
    native_task_run = background_jobs._LatestTask.run
    native_queue_init = QueueManager.__init__
    native_settings_init = settings_controller.SettingsController.__init__
    native_close = database.close

    def clean(*args, **kwargs):
        cookie_entered.set()
        assert cookie_release.wait(5), "cookie cleanup was held while Qt could not run"
        # Deterministically model cleanup taking longer than the old 70ms
        # scheduling guess between the late callback and physical release.
        assert cookie_finish_release.wait(5), "delayed physical cookie cleanup was abandoned"
        result = native_clean(*args, **kwargs)
        physical["cookie"].set()
        return result

    def write(snapshot):
        write_entered.set()
        assert write_release.wait(5), "settings publication was held while Qt could not run"
        result = native_write(snapshot)
        physical["settings"].set()
        return result

    def save(repository, **kwargs):
        sql_entered.set()
        assert sql_release.wait(5), "queue SQL was held while Qt could not run"
        result = native_save(repository, **kwargs)
        physical["sql"].set()
        return result

    def task_run(task):
        native_task_run(task)
        control = captured.get("settings")
        if control is not None and task.owner is control._cookie_jobs:
            # The completion signal is already queued; the native QRunnable
            # is deliberately still physically alive underneath it.
            epilogue_entered.set()
            assert epilogue_release.wait(5), "physical Qt epilogue was abandoned"

    def queue_init(queue, *args, **kwargs):
        native_queue_init(queue, *args, **kwargs)
        owners.append(queue)
        captured["queue"] = queue
        queue.pause_all()
        accepted, error = queue.add("https://example.invalid/accepted-before-startup-refusal")
        assert accepted and not error

    def settings_init(control, *args, **kwargs):
        native_settings_init(control, *args, **kwargs)
        owners.append(control)
        captured["settings"] = control
        control.set("general.download_directory", str(tmp_path / "accepted-final-directory"))

    monkeypatch.setattr(cookies, "clean_cookie_files", clean)
    monkeypatch.setattr(SettingsSnapshot, "write", write)
    monkeypatch.setattr(QueueStateRepository, "save_task", save)
    monkeypatch.setattr(background_jobs._LatestTask, "run", task_run)
    monkeypatch.setattr(QueueManager, "__init__", queue_init)
    monkeypatch.setattr(settings_controller.SettingsController, "__init__", settings_init)

    class Lock(QObject):
        activated = Signal()

        def acquire(self):
            return True

    monkeypatch.setattr(main, "SingleInstance", Lock)
    monkeypatch.setattr(main, "Application", lambda: owner)
    monkeypatch.setattr(main, "bootstrap", lambda: boot)
    monkeypatch.setattr(main, "install_excepthook", lambda: None)
    monkeypatch.setattr(main, "block_foreign_injections", lambda: None)
    monkeypatch.setattr(main.crash_reports, "start_fault_log", lambda: None)
    monkeypatch.setattr(owner, "open_startup_window", lambda: None)
    monkeypatch.setattr(owner, "update_components", lambda: None)
    monkeypatch.setattr(owner, "_count_graphics_attempt", lambda: None)
    if os.sys.platform != "win32":
        from mediadl.services import linux_integration

        monkeypatch.setattr(linux_integration, "remember_launcher", lambda: None)

    late = case.endswith("late")
    if late:
        from mediadl.services.vps_install import VpsInstaller

        native_reporter_init = diagnostics.DiagnosticReporter.__init__
        native_enqueue = diagnostics.DiagnosticOutbox.enqueue
        native_resource_init = application.ResourceMonitor.__init__

        def enqueue(outbox, *args, **kwargs):
            reporter_entered.set()
            assert reporter_release.wait(5), "diagnostic collector was abandoned"
            return native_enqueue(outbox, *args, **kwargs)

        def reporter_init(reporter, *args, **kwargs):
            native_reporter_init(reporter, *args, **kwargs)
            owners.append(reporter)
            captured["reporter"] = reporter
            reporter.update(diagnostics.Destination(
                "startup-fixture", "wss://example.invalid/ws", "sha256:" + "a" * 64,
                consent=True, connected=False, debug_logs=True,
            ))

        def resource_init(monitor, *args, **kwargs):
            native_resource_init(monitor, *args, **kwargs)
            owners.append(monitor)
            captured["resources"] = monitor

        monkeypatch.setattr(diagnostics.DiagnosticReporter, "__init__", reporter_init)
        monkeypatch.setattr(diagnostics.DiagnosticOutbox, "enqueue", enqueue)
        monkeypatch.setattr(application.ResourceMonitor, "__init__", resource_init)
        fail_target, fail_attribute = VpsInstaller, "__init__"
    else:
        fail_target, fail_attribute = watch_controller, "WatchController"

    def check(condition, message):
        if not condition:
            violations.append(message)

    def during_drain():
        control, queue = captured["settings"], captured["queue"]
        callbacks.append("late callback")
        check(owner._closing, "partial graph did not enter shutdown before late callbacks")
        check(not closes, "DB closed before accepted disk/SQL work exited")
        old_directory = settings.general.download_directory
        control.set("general.download_directory", "late callback must be rejected")
        check(settings.general.download_directory == old_directory, "late settings callback remained admitted")
        check(queue.add("https://example.invalid/late-after-startup-refusal")[0] == "",
              "late queue callback remained admitted")
        # Post the actual Qt quit event while the shared nested drain is live.
        QCoreApplication.postEvent(owner.qt_app, QEvent(QEvent.Type.Quit))
        cookie_release.set()
        sql_release.set()
        write_release.set()
        reporter_release.set()

    def release_epilogue():
        if not epilogue_entered.is_set() and time.monotonic() < epilogue_wait["deadline"]:
            check(not closes, "DB closed while awaiting the physical cookie epilogue")
            epilogue_wait["timer"].start(5)
            return
        callbacks.append("physical release")
        check(epilogue_entered.is_set(), "Qt did not process queued cookie completion before physical exit")
        check(not closes, "queued completion closed DB before native Qt epilogue exit")
        epilogue_release.set()

    def fail_constructor(*_args, **_kwargs):
        wanted = [cookie_entered, sql_entered, write_entered] + ([reporter_entered] if late else [])
        assert all(event.wait(2) for event in wanted), "real partial owners never started their accepted work"
        assert isinstance(owner.qt_app, QGuiApplication)
        epilogue_wait["deadline"] = time.monotonic() + 2.5
        for delay, callback in ((30, during_drain), (100, release_epilogue), (200, cookie_finish_release.set)):
            timer = QTimer(owner.qt_app)
            timer.setSingleShot(True)
            timer.timeout.connect(callback)
            timers.append(timer)
            if callback is release_epilogue:
                epilogue_wait["timer"] = timer
            timer.start(delay)
        pulse = QTimer(owner.qt_app)
        pulse.setInterval(5)
        pulse.timeout.connect(lambda: heartbeats.append(1))
        timers.append(pulse)
        pulse.start()
        raise RuntimeError("controlled later constructor refusal")

    monkeypatch.setattr(fail_target, fail_attribute, fail_constructor)

    def close():
        closes.append({
            "thread": threading.get_ident(),
            "physical": all(event.is_set() for event in physical.values()),
            "epilogue": epilogue_release.is_set(),
            "queue_drained": captured["queue"].drained,
            "settings_drained": captured["settings"].drained,
            "reporter_drained": not late or captured["reporter"].drained,
        })
        return native_close()

    monkeypatch.setattr(database, "close", close)
    fatal = []
    monkeypatch.setattr(main, "_show_fatal_dialog", lambda message: fatal.append(message))
    watchdog = threading.Timer(3, lambda: [release.set() for release in gates])
    watchdog.start()
    try:
        result = main.main(["mda-startup-failure"] + ([main.SERVICE_FLAG] if case.startswith("service") else []))
        check(result != 0 and bool(fatal), "failed startup did not report a nonzero fatal result")
        check(owner._shutdown_complete, "entry point returned without confirming partial graph drain")
        check(callbacks == ["late callback", "physical release"], "startup failure skipped the live Qt drain barrier")
        check(len(heartbeats) >= 8, "GUI heartbeat did not run throughout startup failure drain")
        check(len(closes) == 1, "startup failure did not close storage exactly once")
        for recorded in closes:
            check(recorded["thread"] != gui, "DB close ran on GUI thread")
            check(all(recorded[key] for key in recorded if key != "thread"),
                  "DB closed before every accepted owner physically drained")
        check(database._conn is None, "startup failure returned with SQLite still open")
        check(all(getattr(item, "drained", True) for item in owners), "partial owner survived entry point return")
        if settings_target.exists():
            check(json.loads(settings_target.read_text(encoding="utf-8"))["general"]["download_directory"]
                  == str(tmp_path / "accepted-final-directory"), "late callback replaced accepted final settings")
        else:
            check(False, "accepted final settings were lost on startup refusal")
        print("STARTUP_RESULT", json.dumps({"case": case, "result": result, "callbacks": callbacks,
              "heartbeats": len(heartbeats), "closes": closes, "violations": violations}), flush=True)
    finally:
        for timer in timers:
            timer.stop()
        for release in gates:
            release.set()
        watchdog.cancel()
        watchdog.join()
        monkeypatch.setattr(database, "close", native_close)
        # Baseline intentionally loses its local owners. Independent teardown
        # releases those captured real objects so the failing proof leaks none.
        for item in owners:
            with contextlib.suppress(Exception):
                stop = getattr(item, "begin_shutdown", None) or getattr(item, "shutdown", None)
                stop()
        if owner._settings_store is not None:
            owner._settings_store.begin_shutdown()
        deadline = time.monotonic() + 6
        while time.monotonic() < deadline:
            owner.qt_app.processEvents()
            if all(getattr(item, "drained", True) for item in owners):
                break
            time.sleep(0.005)
        for item in owners:
            assert getattr(item, "drained", True), "independent teardown left an owned worker"
            if isinstance(item, QObject):
                for job in item.findChildren(background_jobs.LatestJob):
                    assert job._pool.waitForDone(1000), "independent teardown left a Qt runnable"
        new_threads = [thread for thread in threading.enumerate()
                       if thread not in before_threads and not thread.name.startswith("Dummy-")]
        for thread in new_threads:
            thread.join(1)
            assert not thread.is_alive(), "independent teardown left a native worker"
        print("STARTUP_CLEANUP", json.dumps({"case": case, "native_threads": 0, "owned_jobs": 0}), flush=True)
    assert not violations, "\n".join(violations)
