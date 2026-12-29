"""Application integration for the independently verified A7/A8 owners.

One isolated process owns the real controller graph, cookie service, settings
writer and SQLite database. This checks their constructor/shutdown connection;
cookie races and the other individual A8 owners have their own prior evidence.
"""

from __future__ import annotations

import json
import os
import threading
from pathlib import Path

COOKIE = b"# Netscape HTTP Cookie File\n.example.test\tTRUE\t/\tTRUE\t1800000000\tSID\t"
CHILD_FLAG = "MDA_COOKIE_APPLICATION_CHILD"


def test_real_application_quit_drains_shared_cookie_settings_owner_before_sqlite_close(
    request, tmp_path, monkeypatch, settings, database,
):
    if os.environ.get(CHILD_FLAG) != "1":
        from tests.unit.isolated_child import run_isolated_child

        run_isolated_child(
            __file__, request.node.name, tmp_path, timeout=45,
            env={**os.environ, CHILD_FLAG: "1"},
        )
        return

    from PySide6.QtCore import QCoreApplication, QEvent, QEventLoop, QTimer

    from mediadl.app import application, bootstrap
    from mediadl.services import cookies, decky_install, settings_persistence
    from mediadl.utils import paths, state_file

    assert QCoreApplication.instance() is None, "this boundary requires its own real Qt application"
    gui = threading.get_ident()
    folder = tmp_path / "private-cookies"
    folder.mkdir(mode=0o700)
    legacy, settings_file = folder / "cookies.txt", tmp_path / "settings.json"
    user_loaded, user_current, user_pending = [tmp_path / f"user-{name}.txt"
                                               for name in ("loaded", "current", "pending")]
    for path, marker in ((user_loaded, b"loaded"), (user_current, b"current"),
                         (user_pending, b"pending")):
        path.write_bytes(COOKIE + marker + b"\n")
    monkeypatch.setattr(paths, "cookies_store_path", lambda: legacy)
    monkeypatch.setattr(paths, "settings_path", lambda: settings_file)
    monkeypatch.setattr(decky_install, "detect_offer", lambda **_kwargs: None)
    # This boundary creates no window; native rendering has separate tests.
    monkeypatch.setattr(application, "configure_graphics", lambda: "test")
    assert cookies.CookieService(settings).set_file(user_loaded)[0]
    database.execute("CREATE TABLE cookie_quit_probe (value TEXT)")
    database.execute("INSERT INTO cookie_quit_probe VALUES ('accepted before quit')")
    boot = bootstrap.BootstrapResult(settings, database, tmp_path / "mda.log", None, None)

    gates = {name: (threading.Event(), threading.Event())
             for name in ("import", "fsync", "replace", "unlink")}
    expired, errors, born, notices, close_observations = [], [], [], [], []
    import_threads, settings_threads, cleanup_threads = [], [], []
    settings_publications, acks = [], []
    pulses, external_calls, settings_signal_rounds = [], [], []
    phase = {"name": "waiting for seal"}
    final_directory = str(tmp_path / "final accepted directory")
    native_store_init = settings_persistence.SettingsPersistence.__init__

    def construct_store(store, *args, **kwargs):
        native_store_init(store, *args, **kwargs)
        born.append(store)

    monkeypatch.setattr(settings_persistence.SettingsPersistence, "__init__", construct_store)
    owner = application.Application(boot)
    app = owner.create(["mda-cookie-application-boundary"])
    timers = []

    def release_all():
        for _entered, release in gates.values():
            release.set()

    def deadline():
        expired.append("safety deadline released a held operation")
        release_all()

    watchdog = threading.Timer(10, deadline)
    watchdog.daemon = True

    def wait_for(ready, label):
        if ready():
            return
        loop, polling, limit = QEventLoop(), QTimer(), QTimer()
        polling.setInterval(2)
        limit.setSingleShot(True)
        polling.timeout.connect(lambda: loop.quit() if ready() else None)
        limit.timeout.connect(loop.quit)
        polling.start()
        limit.start(4000)
        try:
            loop.exec()
        finally:
            polling.stop()
            limit.stop()
        assert ready(), label

    native_close = database.close
    built = False
    try:
        owner.build_controllers()
        built = True
        control = owner._controllers["settings"]
        store = owner._settings_store
        service = owner._services["cookies"]
        assert isinstance(control._cookies, cookies.CookieService)
        assert control._cookies is service and service._settings is settings
        assert len(born) == 1 and born[0] is store
        assert owner._services["settings_store"] is store
        assert owner._controllers["app"]._settings_store is store
        assert control._cookie_store is store, "Application omitted its existing settings_store injection"
        assert store._settings is settings
        wait_for(lambda: control._cookie_jobs.idle and not control._cookie_cleanup_pending,
                 "initial cookie cleanup did not acknowledge")

        pulse = QTimer()
        pulse.setInterval(2)
        pulse.timeout.connect(lambda: pulses.append((phase["name"], threading.get_ident())))
        pulse.start()
        timers.append(pulse)
        control.notice.connect(lambda text, kind: notices.append((text, kind)))
        store.committed.connect(lambda revision: acks.append(
            (revision, json.loads(store.durable_snapshot.payload)["cookies"]["file"],
             threading.get_ident())))

        descriptors = {}
        native_create, native_sync = cookies.tempfile.mkstemp, os.fsync
        native_open, native_replace, native_unlink = Path.open, state_file.replace, Path.unlink

        def mkstemp(*args, **kwargs):
            descriptor, name = native_create(*args, **kwargs)
            descriptors[descriptor] = Path(name)
            return descriptor, name

        def fsync(descriptor):
            name = descriptors.get(descriptor)
            if name is not None and name.name.startswith(".settings.json-"):
                settings_threads.append(threading.get_ident())
                entered, release = gates["fsync"]
                if not entered.is_set():
                    entered.set()
                    assert release.wait(12), "settings fsync was never explicitly released"
            return native_sync(descriptor)

        class PendingRead:
            def __init__(self, stream):
                self.stream = stream

            def __enter__(self):
                self.stream.__enter__()
                return self

            def __exit__(self, *args):
                return self.stream.__exit__(*args)

            def read(self, *args):
                import_threads.append(threading.get_ident())
                entered, release = gates["import"]
                entered.set()
                assert release.wait(12), "cookie read was never explicitly released"
                return self.stream.read(*args)

        def opening(path, *args, **kwargs):
            stream = native_open(path, *args, **kwargs)
            return PendingRead(stream) if path == user_pending and args and args[0] == "rb" else stream

        def replace(source, target):
            if Path(target) == settings_file:
                payload = json.loads(Path(source).read_text(encoding="utf-8"))
                settings_publications.append(payload)
                if payload["general"]["download_directory"] == final_directory:
                    entered, release = gates["replace"]
                    entered.set()
                    assert release.wait(12), "final settings replace was never explicitly released"
            return native_replace(source, target)

        def unlink(path, *args, **kwargs):
            if path == legacy and path.exists():
                cleanup_threads.append(threading.get_ident())
                entered, release = gates["unlink"]
                entered.set()
                assert release.wait(12), "retired cookie unlink was never explicitly released"
            return native_unlink(path, *args, **kwargs)

        monkeypatch.setattr(cookies.tempfile, "mkstemp", mkstemp)
        monkeypatch.setattr(os, "fsync", fsync)
        monkeypatch.setattr(Path, "open", opening)
        monkeypatch.setattr(Path, "unlink", unlink)
        monkeypatch.setattr(state_file, "replace", replace)
        watchdog.start()

        assert control.setCookieFile(str(user_current))
        wait_for(lambda: gates["fsync"][0].is_set() and settings.cookies.file != str(legacy),
                 "accepted current file never reached its shared settings writer")
        current = Path(settings.cookies.file)
        assert current.read_bytes() == COOKIE + b"current\n"
        assert legacy.exists() and store.durable_revision == 0
        assert notices == []
        assert control.setCookieFile(str(user_pending))
        wait_for(gates["import"][0].is_set, "second import never reached its actual read")
        assert control.cookieChecking and settings.cookies.file == str(current)
        assert import_threads and all(number != gui for number in import_threads + settings_threads)
        settings.general.download_directory = final_directory
        initial_round = control._cookie_round
        sealed_snapshot = settings.model_dump_json()

        def external_settings_signal():
            settings_signal_rounds.append(control._cookie_round)
            external_calls.extend([
                control.setCookieFile(str(user_pending)), control.forgetCookies(),
                control.setCookieBrowser("firefox"),
                control.setDownloadDirectory(str(tmp_path / "forbidden after seal")),
            ])
            control.set("general.download_directory", "late settings signal")
            control.resetSettings()

        control.settingsChanged.connect(external_settings_signal)

        def close_database():
            durable = json.loads(store.durable_snapshot.payload)
            disk = json.loads(state_file.read_text(settings_file))
            close_observations.append({
                "thread": threading.get_ident(), "control_drained": control.drained,
                "store_drained": store.drained, "cookie_job_idle": control._cookie_jobs.idle,
                "cookie_cleanup_pending": control._cookie_cleanup_pending,
                "durable_file": durable["cookies"]["file"],
                "disk_file": disk["cookies"]["file"],
                "disk_directory": disk["general"]["download_directory"],
                "published_file_exists": current.is_file(),
                "retired_file_exists": legacy.exists(),
                "managed_files": set(folder.glob(".mda-cookie-*.txt")),
                "rows": database.query_one("SELECT COUNT(*) AS n FROM cookie_quit_probe")["n"],
            })
            return native_close()

        monkeypatch.setattr(database, "close", close_database)

        def advance():
            if phase["name"] == "waiting for seal":
                if not (owner._closing and control._shutdown_started and store._closing):
                    return
                assert not close_observations and database._conn is not None
                assert not control.drained and not store.drained
                assert all(not release.is_set() for _entered, release in gates.values())
                phase["name"] = "sealed with both workers held"
                phase["pulse_count"] = len(pulses)
                control.settingsChanged.emit()
                control._cookiesChecked.emit(initial_round - 1, True, "obsolete browser success", True)
                app.quit()
                QCoreApplication.postEvent(app, QEvent(QEvent.Type.Quit))
                owner._on_quit()
                assert external_calls == [False, False, False, False]
                assert settings.model_dump_json() == sealed_snapshot
                assert control._cookie_round == initial_round + 1
                assert not (tmp_path / "forbidden after seal").exists()
            elif phase["name"] == "sealed with both workers held":
                if len(pulses) < phase["pulse_count"] + 3:
                    return
                assert not close_observations and not control.drained
                gates["fsync"][1].set()
                phase["name"] = "waiting for final settings publication"
            elif phase["name"] == "waiting for final settings publication":
                if not (gates["replace"][0].is_set() and store.durable_revision >= 1):
                    return
                assert not close_observations and not store.drained and not control.drained
                assert json.loads(store.durable_snapshot.payload)["cookies"]["file"] == str(current)
                assert not gates["import"][1].is_set()
                gates["import"][1].set()
                phase["name"] = "waiting for actual retired cookie unlink"
            elif phase["name"] == "waiting for actual retired cookie unlink":
                if not gates["unlink"][0].is_set():
                    return
                assert not close_observations and database._conn is not None
                assert not control.drained and not store.drained
                assert legacy.exists() and current.exists()
                assert not gates["replace"][1].is_set()
                phase["name"] = "cookie unlink held with final settings"
                phase["pulse_count"] = len(pulses)
            elif phase["name"] == "cookie unlink held with final settings":
                if len(pulses) < phase["pulse_count"] + 3:
                    return
                assert not close_observations and not control.drained
                gates["unlink"][1].set()
                phase["name"] = "waiting for cookie cleanup while final settings held"
            elif phase["name"] == "waiting for cookie cleanup while final settings held":
                if not (control._cookie_jobs.idle and not control._cookie_cleanup_pending):
                    return
                assert not close_observations and not control.drained and not store.drained
                assert not legacy.exists() and current.exists()
                assert settings.cookies.file == str(current)
                assert control._cookie_round == initial_round + 1
                assert notices == [] and settings_signal_rounds == [initial_round + 1]
                gates["replace"][1].set()
                phase["name"] = "all accepted work explicitly released"

        def drive():
            try:
                advance()
            except BaseException as error:
                errors.append(error)
                phase["name"] = "failed"
                release_all()

        driver = QTimer()
        driver.setInterval(2)
        driver.timeout.connect(drive)
        driver.start()
        timers.append(driver)
        QTimer.singleShot(0, app.quit)
        app.exec()

        assert not errors, repr(errors)
        assert not expired, expired
        assert phase["name"] == "all accepted work explicitly released"
        assert owner._shutdown_complete and owner._quit_allowed
        assert control.drained and store.drained and store.saved
        assert len(born) == 1 and len(close_observations) == 1
        observed = close_observations[0]
        assert observed["thread"] != gui and observed["rows"] == 1
        assert observed["control_drained"] and observed["store_drained"] and observed["cookie_job_idle"]
        assert not observed["cookie_cleanup_pending"] and observed["published_file_exists"]
        assert not observed["retired_file_exists"] and observed["managed_files"] == {current}
        assert observed["durable_file"] == observed["disk_file"] == str(current)
        assert observed["disk_directory"] == final_directory
        assert database._conn is None and not control.cookieCleanupFailed
        assert len(acks) == 2 and acks[-1][0] == store.revision
        assert all(file == str(current) and number == gui for _revision, file, number in acks)
        assert len(settings_publications) == 2
        assert not legacy.exists() and set(folder.glob(".mda-cookie-*.txt")) == {current}
        assert not list(folder.glob(".cookies-*")) and not notices
        assert cleanup_threads and all(number != gui for number in cleanup_threads)
        for path, marker in ((user_loaded, b"loaded"), (user_current, b"current"),
                             (user_pending, b"pending")):
            assert path.read_bytes() == COOKIE + marker + b"\n"
        assert any(name == "sealed with both workers held" for name, _number in pulses)
        assert any(name == "cookie unlink held with final settings" for name, _number in pulses)
        assert all(number == gui for _name, number in pulses)
    finally:
        release_all()
        watchdog.cancel()
        if watchdog.ident is not None:
            watchdog.join(timeout=3)
        for timer in timers:
            timer.stop()
        monkeypatch.setattr(database, "close", native_close)
        if built and not owner._closing:
            owner._on_quit()
        # A failed assertion still leaves every registered worker released.
        for value in born:
            value.begin_shutdown()
            wait_for(lambda value=value: value.drained, "settings worker remained live during cleanup")
        if built:
            controller = owner._controllers["settings"]
            controller.shutdown()
            wait_for(lambda: controller.drained, "cookie worker remained live during cleanup")
