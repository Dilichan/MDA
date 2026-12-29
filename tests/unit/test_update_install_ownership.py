"""One owned update journey: prepare, GUI admission, publish, acknowledge, drain.

The real UpdateController, Qt pool, Application barrier and Linux raw installer
share one child. Only downloaded bytes and deliberately slow native boundaries
are controlled. The harmless restart helper really inherits the kernel lease.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tarfile
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from tests.unit.isolated_child import run_isolated_child

ROOT = Path(__file__).resolve().parents[2]
EVIDENCE = ROOT / "Windows/work/update-install-owner-evidence"
REVISION = "eeaaab8a45fb4fd6eb44c7d477af55ade5ac490c"
SOURCES = (
    "src/mediadl/ui/controllers/update_controller.py",
    "src/mediadl/ui/controllers/background.py",
    "src/mediadl/services/app_update.py",
    "src/mediadl/services/component_update.py",
    "src/mediadl/services/installer.py",
    "src/mediadl/utils/processes.py",
    "src/mediadl/app/application.py",
    "src/mediadl/app/single_instance.py",
)
CASES = ("owned_cancel", "queued_permit_cancel", "accepted_failure", "raw_success", "raw_cancel",
         "raw_committed", "raw_copy_error", "raw_copy_valueerror", "raw_copy_exception", "stale_reply")


@pytest.fixture(scope="module")
def install_sources(request, tmp_path_factory):
    revision = request.config.getoption("--update-baseline-revision")
    if not revision:
        return ROOT
    assert revision == REVISION
    archive = EVIDENCE / "baseline-eeaaab8.tar"
    assert hashlib.sha256(archive.read_bytes()).hexdigest() == archive.with_suffix(".sha256").read_text().strip()
    target = tmp_path_factory.mktemp("update-install-immutable")
    with tarfile.open(archive) as source:
        assert source.pax_headers["comment"] == REVISION
        source.extractall(target, filter="data")
    shutil.copyfile(__file__, target / "tests/unit" / Path(__file__).name)
    return target


@pytest.mark.parametrize("case", CASES)
def test_update_installation_has_one_cancellable_owner(case, install_sources, request,
                                                       tmp_path, monkeypatch):
    if case.startswith("raw_") and sys.platform != "linux":
        pytest.skip("real raw AppImage and fcntl maintenance lease require Linux")
    if os.environ.get("MDA_INSTALL_OWNER_CHILD") != case:
        record = tmp_path / "native-record"
        record.mkdir()
        try:
            run_isolated_child(
                install_sources / "tests/unit" / Path(__file__).name, request.node.name,
                tmp_path, timeout=35, cwd=install_sources,
                pytest_args=("-c", str(install_sources / "pyproject.toml")),
                env={**os.environ, "MDA_INSTALL_OWNER_CHILD": case,
                     "MDA_INSTALL_OWNER_RECORD": str(record), "QT_QPA_PLATFORM": "offscreen"},
            )
            if case in ("raw_success", "raw_committed"):
                _wait_file(record / "restarted.json")
                result = json.loads((record / "restarted.json").read_text())
                assert result["lockFree"] and not result["inherited"], "new image inherited maintenance ownership"
                assert result["argv"] == [str(record / "image space ' $() ;" / "MDA.AppImage")]
                assert json.loads((record / "helper.json").read_text())["fds"][0] >= 64
        finally:
            _cleanup_restart(record)
        return
    _journey(case, Path(os.environ["MDA_INSTALL_OWNER_RECORD"]), monkeypatch)


def _wait_file(path, seconds=5):
    deadline = time.monotonic() + seconds
    while not path.exists() and time.monotonic() < deadline:
        time.sleep(0.01)
    assert path.exists(), f"owned helper never acknowledged {path.name}"


def _cleanup_restart(record):
    """Registered before the Qt child: release and reap only its recorded PID."""
    (record / "release-exec").touch()
    description = record / "helper.json"
    if not description.exists():
        return
    import psutil

    identity = json.loads(description.read_text())
    try:
        process = psutil.Process(identity["pid"])
        assert process.create_time() == identity["created"], "helper PID was reused"
        try:
            process.wait(timeout=3)
        except psutil.TimeoutExpired:
            processes = [*process.children(recursive=True), process]
            for child in processes:
                with contextlib.suppress(psutil.NoSuchProcess):
                    child.terminate()
            _gone, alive = psutil.wait_procs(processes, timeout=2)
            for child in alive:
                with contextlib.suppress(psutil.NoSuchProcess):
                    child.kill()
            _gone, alive = psutil.wait_procs(alive, timeout=2)
            assert not alive, "test left its harmless update/restart helper"
    except psutil.NoSuchProcess:
        pass


class Lab:
    def __init__(self, case, record, monkeypatch):
        from PySide6.QtCore import QCoreApplication, QTimer
        from PySide6.QtGui import QGuiApplication

        from mediadl.app import application
        from mediadl.services import app_update
        from mediadl.ui.controllers import background, update_controller

        assert QCoreApplication.instance() is None, "isolated child must create its GUI application first"
        self.app = QGuiApplication(["mda-update-owner-test"])
        self.case, self.record, self.module, self.service = case, record, update_controller, app_update
        self.gui = threading.get_ident()
        self.beats, self.io, self.quits, self.violations, self.notices = [], [], [], [], []
        self.gates, self.blockers = [], []
        self.finished = threading.Event()
        self.epilogue, self.release_epilogue = self.gate()
        self.exited = threading.Event()
        self.returned_thread = None
        self.pulse = QTimer()
        self.pulse.setInterval(3)
        self.pulse.timeout.connect(lambda: self.beats.append(time.monotonic()))
        self.pulse.start()
        self.controller = update_controller.UpdateController()
        self.owner = application.Application()
        self.owner._app = self.app
        self.owner._controllers["update"] = self.controller
        self.target = record / "image space ' $() ;" / "MDA.AppImage"
        self.target.parent.mkdir()
        self.old = b"old known working image\n"
        self.target.write_bytes(self.old)
        self.downloaded = record / "new image ' $() ;.AppImage"
        self.downloaded.write_bytes(b"offline verified installer bytes\n")
        self.release = app_update.AppRelease("9.0.0", 1,
            f"{app_update.DOWNLOAD_PREFIX}v9.0.0.1/MDA-Setup-9.0.0.1.exe",
            self.downloaded.stat().st_size, "ab" * 32)
        self.controller.quitRequested.connect(self.on_quit)
        monkeypatch.setattr(update_controller.single_instance, "stop_telling_the_installer", self.suspend)
        if hasattr(update_controller.single_instance, "tell_the_installer_we_are_here"):
            monkeypatch.setattr(update_controller.single_instance, "tell_the_installer_we_are_here",
                                lambda: self.notices.append(("restore", threading.get_ident())))

        def download(_release, progress, *, cancelled):
            assert threading.get_ident() != self.gui
            if cancelled():
                return None
            progress(self.downloaded.stat().st_size)
            return self.downloaded

        monkeypatch.setattr(app_update, "download", download)
        native_run = background.Job.run

        def run(job):
            native_run(job)
            if self.finished.is_set() and self.returned_thread == threading.get_ident() and not self.epilogue.is_set():
                self.held("physical Qt epilogue after ACK", self.epilogue, self.release_epilogue)
                self.exited.set()

        monkeypatch.setattr(background.Job, "run", run)

    def suspend(self):
        self.notices.append(("suspend", threading.get_ident()))
        return True

    def gate(self):
        incoming, release = threading.Event(), threading.Event()
        self.gates.append(release)
        return incoming, release

    def held(self, label, incoming, release):
        self.io.append((label, threading.get_ident()))
        incoming.set()
        if threading.get_ident() == self.gui:
            release.wait(0.18)  # Bounded RED for the old blocking GUI implementation.
        else:
            assert release.wait(6), "test did not release its owned native boundary"

    def check(self, condition, message):
        if not condition:
            self.violations.append(message)

    def wait(self, predicate, message="owned update operation did not finish", seconds=5):
        deadline = time.monotonic() + seconds
        while not predicate() and time.monotonic() < deadline:
            self.app.processEvents()
            time.sleep(0.003)
        assert predicate(), message

    def turns(self, count=8):
        before = len(self.beats)
        self.wait(lambda: len(self.beats) >= before + count, "GUI heartbeat stopped")

    def on_quit(self):
        self.quits.append({"thread": threading.get_ident(), "finished": self.finished.is_set(),
                           "image": self.target.read_bytes().hex()})

    def observe_installer(self, monkeypatch, implementation):
        def start(setup, **kwargs):
            try:
                return implementation(setup, **kwargs)
            finally:
                self.returned_thread = threading.get_ident()
                self.finished.set()

        monkeypatch.setattr(self.service, "start_installer", start)

    def begin(self):
        self.controller._on_found(self.release)
        self.controller.install()

    def shutdown(self, release):
        from PySide6.QtCore import QTimer

        before = len(self.beats)
        QTimer.singleShot(35, release.set)
        QTimer.singleShot(100, self.release_epilogue.set)
        self.check(self.owner.shutdown(), "Application did not acknowledge owned update shutdown")
        self.check(self.exited.is_set(), "quit returned before the physical installer worker exited")
        self.check(len(self.beats) > before, "shutdown blocked the GUI heartbeat")
        self.check(self.owner.shutdown(), "repeat quit bypassed the completed barrier")

    def cleanup(self):
        for release in self.gates:
            release.set()
        self.controller.shutdown()
        self.wait(lambda: self.controller._pool.waitForDone(0), seconds=7)
        self.app.processEvents()
        assert self.controller._pool.waitForDone(1000)
        self.owner.shutdown()
        self.pulse.stop()
        for fd in self.blockers:
            os.close(fd)
        print("INSTALL_CLEANUP", json.dumps({"qt_workers": 0, "test_fds": 0}), flush=True)


def _journey(case, record, monkeypatch):
    import mediadl

    assert Path(mediadl.__file__).resolve() == ROOT / "src/mediadl/__init__.py"
    assert Path.cwd().resolve() == ROOT
    print("INSTALL_SOURCES", json.dumps({"root": str(ROOT), "cwd": str(Path.cwd()),
          "sha256": {name: hashlib.sha256((ROOT / name).read_bytes()).hexdigest() for name in SOURCES}}), flush=True)
    lab = Lab(case, record, monkeypatch)
    try:
        if case.startswith("raw_"):
            _raw_journey(lab, monkeypatch)
        elif case == "accepted_failure":
            _accepted_failure(lab, monkeypatch)
        elif case == "queued_permit_cancel":
            _queued_permit(lab, monkeypatch)
        else:
            _owned_journey(lab, monkeypatch, stale=case == "stale_reply")
        print("INSTALL_RESULT", json.dumps({"case": case, "io": lab.io, "quits": lab.quits,
              "notices": lab.notices, "violations": lab.violations}), flush=True)
    finally:
        lab.cleanup()
    assert not lab.violations, "\n".join(lab.violations)


def _owned_journey(lab, monkeypatch, *, stale):
    entered, release = lab.gate()
    attempts = []

    def installer(_setup, *, stop=None, approve=None):
        attempts.append(threading.get_ident())
        lab.held("external installer preparation", entered, release)
        if stop is not None and stop.is_set():
            return False
        return approve is None or approve()

    lab.observe_installer(monkeypatch, installer)
    if stale:
        lab.controller.shutdown()
        lab.controller._downloaded.emit(lab.downloaded)
        lab.begin()
        lab.turns()
        lab.check(not attempts and not lab.quits and not lab.notices, "stale download reply revived installation")
        lab.check(lab.owner.shutdown(), "idle repeated shutdown failed")
        return
    lab.begin()
    lab.wait(entered.is_set)
    lab.turns()
    lab.check(not lab.finished.is_set(), "installer preparation ran synchronously instead of remaining owned")
    lab.controller.install()
    lab.controller._downloaded.emit(lab.downloaded)
    lab.turns()
    lab.check(len(attempts) == 1, "repeated download/install duplicated the current installation")
    lab.check(not lab.notices, "installer presence guard released before preparation was admitted")
    lab.shutdown(release)
    lab.check(not lab.quits, "cancelled pre-publication installation scheduled application exit")
    lab.check(not lab.notices, "cancelled preparation changed installer presence")
    lab.check(all(thread != lab.gui for _label, thread in lab.io), "installer preparation blocked the GUI thread")


def _queued_permit(lab, monkeypatch):
    from PySide6.QtCore import Qt

    requested = threading.Event()
    published = []
    if hasattr(lab.controller, "_install_requested"):
        lab.controller._install_requested.connect(lambda _receipt: requested.set(), Qt.DirectConnection)

    def installer(_setup, *, stop=None, approve=None):
        if approve is None:
            requested.set()
        if approve is not None and not approve():
            return False
        published.append(True)
        return True

    lab.observe_installer(monkeypatch, installer)
    lab.controller._on_downloaded(lab.downloaded)
    # Do not deliver the queued GUI permit until the owner has been sealed.
    assert requested.wait(3), "worker never requested publication admission"
    lab.controller.shutdown()
    lab.shutdown(threading.Event())
    lab.check(not published and not lab.quits and not lab.notices,
              "late GUI admission revived a sealed installation")


def _accepted_failure(lab, monkeypatch):
    """One admitted launch failure returns Windows' busy guard to its GUI owner."""
    entered, release = lab.gate()
    attempts = []

    def installer(_setup, *, stop=None, approve=None):
        if stop is not None and stop.is_set():
            return False
        if approve is not None and not approve():
            return False
        attempts.append(threading.get_ident())
        lab.held("admitted external installer launch failure", entered, release)
        return False

    lab.observe_installer(monkeypatch, installer)
    lab.begin()
    lab.wait(entered.is_set)
    lab.turns()
    lab.check([action for action, _thread in lab.notices] == ["suspend"],
              "accepted launch did not suspend the busy guard exactly once")
    lab.check(not lab.quits, "quit was requested before launch acceptance")
    release.set()
    lab.wait(lab.finished.is_set)
    lab.turns()
    lab.check(lab.controller.state == lab.module.FAILED and not lab.quits,
              "failed admitted launch closed the app or failed to report refusal")
    lab.check([action for action, _thread in lab.notices] == ["suspend", "restore"],
              "failed admitted launch did not restore its busy guard exactly once")
    lab.check(all(thread == lab.gui for _action, thread in lab.notices),
              "busy guard was suspended or restored outside its GUI owner")
    lab.check(len(attempts) == 1 and attempts[0] != lab.gui,
              "admitted installer failure was duplicated or ran on the GUI thread")
    lab.shutdown(release)


def _raw_journey(lab, monkeypatch):
    import fcntl

    import mediadl
    from mediadl.utils import paths, processes

    record, service = lab.record, lab.service
    profile = record / "profile"
    profile.mkdir()
    lock = profile / ".mda-maintenance.lock"
    monkeypatch.setattr(paths, "app_data_dir", lambda: profile)
    monkeypatch.setattr(paths, "is_frozen", lambda: True)
    monkeypatch.setattr(mediadl, "LINUX_VERSION", "0.4.0")
    monkeypatch.setattr(mediadl, "LINUX_BUILD", "7")
    monkeypatch.setenv("APPIMAGE", str(lab.target))
    lab.blockers = [os.open(os.devnull, os.O_RDONLY) for _ in range(80)]
    lab.downloaded.write_text(
        f"#!{sys.executable}\nimport fcntl,json,os,sys,time\nfrom pathlib import Path\n"
        f"record=Path({str(record)!r})\nlock=Path({str(lock)!r})\n"
        "inherited=[]\nfor entry in Path('/proc/self/fd').iterdir():\n"
        " try:\n  if os.readlink(entry)==str(lock): inherited.append(entry.name)\n"
        " except OSError: pass\n"
        "with lock.open('a+b') as probe:\n"
        " try: fcntl.flock(probe,fcntl.LOCK_EX|fcntl.LOCK_NB); free=True\n"
        " except BlockingIOError: free=False\n"
        "(record/'restarted.json').write_text(json.dumps({'lockFree':free,'inherited':inherited,'argv':sys.argv}))\n"
        "deadline=time.monotonic()+10\n"
        "while not (record/'release-exec').exists() and time.monotonic()<deadline: time.sleep(.01)\n",
    )
    expected = lab.downloaded.read_bytes()
    native_installer = service.start_installer
    lab.observe_installer(monkeypatch, native_installer)
    copy_in, copy_out = lab.gate()
    commit_in, commit_out = lab.gate()
    launch_in, launch_out = lab.gate()
    copies, commits, helpers = [], [], []

    def copy_gate():
        copies.append(threading.get_ident())
        lab.held("raw image copy", copy_in, copy_out)
        if lab.case.startswith("raw_copy_"):
            staged = lab.target.with_name(f".{lab.target.name}.{os.getpid()}.mda-update")
            staged.write_bytes(b"controlled partially copied image")
            error = {"raw_copy_error": OSError, "raw_copy_valueerror": ValueError,
                     "raw_copy_exception": RuntimeError}[lab.case]
            raise error("controlled raw image copy failure")

    native_copy = service.shutil.copyfile

    def copyfile(source, destination, *args, **kwargs):
        if Path(source) == lab.downloaded:
            copy_gate()
        return native_copy(source, destination, *args, **kwargs)

    monkeypatch.setattr(service.shutil, "copyfile", copyfile)
    native_open = Path.open

    class Reader:
        def __init__(self, source):
            self.source, self.entered = source, False

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return self.source.__exit__(*args)

        def read(self, count=-1):
            if not self.entered:
                self.entered = True
                copy_gate()
            return self.source.read(count)

        def __getattr__(self, name):
            return getattr(self.source, name)

    def opened(path, *args, **kwargs):
        source = native_open(path, *args, **kwargs)
        if path == lab.downloaded and args and args[0] == "rb":
            return Reader(source)
        return source

    monkeypatch.setattr(Path, "open", opened)
    native_replace = Path.replace

    def replaced(path, target):
        if Path(target) == lab.target:
            commits.append(threading.get_ident())
            if lab.case == "raw_committed":
                lab.held("admitted atomic rename", commit_in, commit_out)
        return native_replace(path, target)

    monkeypatch.setattr(Path, "replace", replaced)
    native_popen = subprocess.Popen

    def popen(command, **kwargs):
        import psutil

        child = native_popen(command, **kwargs)
        identity = {"pid": child.pid, "created": psutil.Process(child.pid).create_time(),
                    "fds": list(kwargs.get("pass_fds", ()))}
        (record / "helper.json").write_text(json.dumps(identity))
        helpers.append(child)
        return child

    monkeypatch.setattr(processes, "subprocess", SimpleNamespace(**{**vars(subprocess), "Popen": popen}))
    native_launch = processes.launch_detached

    def launch(command, **kwargs):
        native_launch(command, **kwargs)
        if lab.case == "raw_success":
            lab.held("real restart helper acceptance", launch_in, launch_out)

    monkeypatch.setattr(processes, "launch_detached", launch)

    def lease_available():
        with lock.open("a+b") as probe:
            try:
                fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return True
            except BlockingIOError:
                return False

    lab.begin()
    lab.wait(copy_in.is_set)
    lab.turns()
    lab.check(not lab.finished.is_set(), "raw image preparation completed on blocked GUI callback")
    lab.check(not lab.notices, "installer guard released before raw preparation completed")
    lab.controller.install()
    lab.controller._downloaded.emit(lab.downloaded)
    lab.turns()
    lab.check(len(copies) == 1, "repeated callback copied the raw image twice")
    if lab.case == "raw_cancel":
        lab.shutdown(copy_out)
        lab.check(lab.target.read_bytes() == lab.old and not commits and not helpers and not lab.quits,
                  "quit before admission replaced the old image or scheduled restart")
        lab.check(lease_available(), "cancelled copy retained its kernel maintenance lease")
    elif lab.case.startswith("raw_copy_"):
        copy_out.set()
        lab.wait(lab.finished.is_set)
        # The service may throw before the controller logs the traceback and
        # queues its failure ACK. Job's epilogue follows that logical outcome.
        lab.wait(lambda: lab.epilogue.is_set() or lab.returned_thread == lab.gui)
        lab.turns()
        lab.check(lab.controller.state == lab.module.FAILED, "copy refusal did not reach the GUI failure ACK")
        lab.check(lab.target.read_bytes() == lab.old and not commits and not helpers and not lab.quits,
                  "copy failure changed the installed image or scheduled restart")
        lab.shutdown(copy_out)
        lab.check(lease_available(), "failed preparation retained maintenance ownership")
    elif lab.case == "raw_committed":
        copy_out.set()
        lab.wait(commit_in.is_set)
        lab.check(not lab.quits and not helpers, "publication was acknowledged before atomic rename")
        lab.shutdown(commit_out)
        lab.check(lab.target.read_bytes() == expected and len(commits) == 1 and len(helpers) == 1,
                  "quit after admission abandoned or duplicated the accepted publication transaction")
        lab.check(not lab.quits, "closing controller delivered a late UI quit callback")
    else:
        copy_out.set()
        lab.wait(launch_in.is_set)
        lab.turns()
        lab.check(not lab.quits and not lab.finished.is_set(), "quit preceded installer acceptance ACK")
        lab.check(lab.target.read_bytes() == expected and len(commits) == 1 and len(helpers) == 1,
                  "installed acknowledgement did not correspond to one complete atomic image")
        lab.check(not lease_available(), "restart waiter lost the real inherited maintenance FD")
        launch_out.set()
        lab.wait(lambda: bool(lab.quits))
        lab.check(len(lab.quits) == 1 and lab.quits[0]["finished"] and lab.quits[0]["thread"] == lab.gui,
                  "installation ACK was missing, duplicated, premature or outside GUI thread")
        if lab.returned_thread != lab.gui:
            lab.wait(lab.epilogue.is_set)
        else:
            lab.check(False, "installer had no owned physical worker epilogue")
        lab.shutdown(launch_out)
    if helpers:
        lab.check(not (record / "restarted.json").exists(), "helper exec ran before its old Qt owner exited")
        lab.check(not lease_available(), "physical old-owner exit did not retain the waiter lease")
    lab.check(not list(lab.target.parent.glob("*.mda-update")), "preparation left an unowned staged image")
    lab.check(all(thread != lab.gui for _label, thread in lab.io), "raw installation I/O blocked the GUI thread")
    lab.check(all(thread == lab.gui for _action, thread in lab.notices), "installer guard moved outside GUI ownership")
