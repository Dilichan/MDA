"""Execute check isolation, cleanup and gate refusals inside owned outer profiles.

Historical checks never inherit a real HOME, portable directory or TEMP. The
outer platform runner owns all fixtures before any tested program starts, and
every program under test runs as a real child process: live checks, the Deck
runner with its supervisor, the PowerShell SSH caller and the build smoke gate.
Faults are injected only at library/OS boundaries (process start, socket
connect, file open) with the same exception a real refusal raises.
"""

from __future__ import annotations

import base64
import contextlib
import io
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tarfile
import threading
import time
import uuid
from pathlib import Path
from types import SimpleNamespace

import psutil
import pytest

ROOT = Path(__file__).resolve().parents[2]
SAMPLE = ROOT / "tests" / "media" / "mda_room_sample.mp4"
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
LINUX_ONLY = pytest.mark.skipif(
    not sys.platform.startswith("linux"), reason="native Linux session and bash runner",
)
WINDOWS_ONLY = pytest.mark.skipif(sys.platform != "win32", reason="Windows PowerShell caller")
OUTER_PROFILE = (
    "HOME", "USERPROFILE", "APPDATA", "LOCALAPPDATA", "XDG_DATA_HOME", "XDG_CONFIG_HOME",
    "XDG_CACHE_HOME", "XDG_RUNTIME_DIR", "MDA_INSTALL_ROOT",
)


@pytest.fixture(scope="module")
def infra_source(request, tmp_path_factory):
    revision = request.config.getoption("--infrastructure-baseline-revision")
    if not revision:
        return ROOT
    saved = ROOT / f"tests/.pytest_cache/infrastructure-baseline-{revision}.tar"
    if saved.is_file():
        packed = saved.read_bytes()
    else:
        packed = subprocess.run(
            ["git", "archive", revision, "checks", "scripts"], cwd=ROOT,
            check=True, capture_output=True,
        ).stdout
    target = tmp_path_factory.mktemp("immutable-infrastructure")
    with tarfile.open(fileobj=io.BytesIO(packed)) as archive:
        archive.extractall(target, filter="data")
    return target


def _owned_process(pid, born):
    """The live, non-zombie process with this exact birth, or None."""
    try:
        process = psutil.Process(pid)
        if process.create_time() == born and process.status() != psutil.STATUS_ZOMBIE:
            return process
    except psutil.NoSuchProcess:
        pass
    return None


def _same_process(pid, born):
    return _owned_process(pid, born) is not None


def _stop_owned(pid, born):
    # Signal the very object whose identity was checked: psutil itself then
    # refuses a reused PID.
    process = _owned_process(pid, born)
    if process is None:
        return
    try:
        process.terminate()
        try:
            process.wait(2)
        except psutil.TimeoutExpired:
            if _same_process(pid, born):
                process.kill()
                process.wait(2)
    except psutil.NoSuchProcess:
        # It exited after the identity check: nothing is left to stop.
        # AccessDenied and every other refusal still fail the caller.
        return


def _write(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(text.encode("utf-8"))


def _norm(path):
    return os.path.normcase(os.path.realpath(path))


def _inside(path, root):
    path, root = _norm(path), _norm(root)
    return path == root or path.startswith(root.rstrip(os.sep) + os.sep)


def _snapshot(*roots):
    state = {}
    for root in {_norm(item) for item in roots}:
        for path in sorted(Path(root).rglob("*")):
            state[str(path)] = path.read_bytes() if path.is_file() else None
    return state


def _files_under(root):
    return sorted(str(path) for path in Path(root).rglob("*") if not path.is_dir())


@pytest.fixture
def outer(tmp_path, infra_source):
    env = os.environ.copy()
    for name, folder in {
        "HOME": "home", "USERPROFILE": "home", "LOCALAPPDATA": "local",
        "APPDATA": "config", "XDG_DATA_HOME": "data", "XDG_CONFIG_HOME": "config",
        "XDG_CACHE_HOME": "cache", "XDG_RUNTIME_DIR": "runtime", "TEMP": "temp",
        "TMP": "temp", "TMPDIR": "temp", "MDA_INSTALL_ROOT": "install",
    }.items():
        path = tmp_path / folder
        path.mkdir(mode=0o700, exist_ok=True)
        env[name] = str(path)
    for name in ("MEDIADL_PORTABLE", "MDA_CHECK_RUN_ROOT", "MDA_TEST_RUN_ROOT",
                 "MDA_TEST_SESSION_HELPER_B64", "PYTEST_ADDOPTS"):
        env.pop(name, None)
    env["PYTHONPATH"] = os.pathsep.join([str(infra_source), str(ROOT / "src")])
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["PYTHONUNBUFFERED"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    owner = uuid.uuid4().hex
    env["MDA_INFRA_TEST_OWNER"] = owner
    state = SimpleNamespace(
        root=tmp_path, env=env, owner=owner, processes=[], identities=[],
        source=infra_source, temp=tmp_path / "temp",
    )
    yield state
    # Registered before launch. A historical gate may intentionally leave a
    # descendant; only this run's exact inherited nonce or recorded birth owns it.
    identities = set(state.identities)
    for process in psutil.process_iter(["pid", "create_time"]):
        try:
            if process.environ().get("MDA_INFRA_TEST_OWNER") == owner:
                identities.add((process.pid, process.create_time()))
        except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess, OSError):
            continue
    for pid, born in identities:
        _stop_owned(pid, born)
    for process in state.processes:
        if process.poll() is None:
            process.kill()
        process.wait(timeout=5)


def _start(outer, arguments, *, env=None, cwd=None, **kwargs):
    if sys.platform == "win32":
        kwargs.setdefault("creationflags", NO_WINDOW)
    process = subprocess.Popen(
        arguments, env=env or outer.env, cwd=cwd or outer.root, stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8",
        errors="replace", **kwargs,
    )
    outer.processes.append(process)
    with contextlib.suppress(psutil.NoSuchProcess):
        outer.identities.append((process.pid, psutil.Process(process.pid).create_time()))
    return process


def _run(outer, arguments, *, timeout=120, **kwargs):
    process = _start(outer, arguments, **kwargs)
    stdout, stderr = process.communicate(timeout=timeout)
    return SimpleNamespace(returncode=process.returncode, out=stdout + stderr)


def _wait_json(path, process=None, timeout=30):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            if process is not None and process.poll() is not None:
                stdout, stderr = process.communicate()
                raise AssertionError("owned child exited before its ready record:\n"
                                     + stdout + stderr) from None
            time.sleep(0.02)
    raise AssertionError("owned child did not publish its ready record")


def _source_install(outer, *, sample=False):
    """A source tree in runner temp: checks under test plus the current app.

    Source runs resolve the portable directory from the tree that contains
    ``src``. A private copy keeps markers and portable data out of the repo.
    """
    install = outer.root / "mda-source"
    ignore = shutil.ignore_patterns("__pycache__")
    shutil.copytree(outer.source / "checks", install / "checks", ignore=ignore)
    shutil.copytree(ROOT / "src" / "mediadl", install / "src" / "mediadl", ignore=ignore)
    manifest = ROOT / "packaging" / "components.json"
    (install / "packaging").mkdir()
    shutil.copyfile(manifest, install / "packaging" / manifest.name)
    if sample:
        (install / "tests" / "media").mkdir(parents=True)
        shutil.copyfile(SAMPLE, install / "tests" / "media" / SAMPLE.name)
    outer.env["PYTHONPATH"] = os.pathsep.join([str(install), str(install / "src")])
    return install


def _outer_profile(outer):
    return [outer.env[name] for name in OUTER_PROFILE]


def _app_data_dir(outer):
    """Where the app itself stores data under this outer environment."""
    probe = _run(outer, [sys.executable, "-c",
                         "from mediadl.utils import paths; print(paths.app_data_dir())"])
    assert probe.returncode == 0, probe.out
    return Path(probe.out.strip().splitlines()[-1])


# ------------------------------------------------------------ 2. isolation

ISOLATION_CHILD = r'''
import json, os, sys
from pathlib import Path

mode, report = sys.argv[1], Path(sys.argv[2])
if mode == "cached":
    # Another MDA import already resolved the profile in this process.
    from mediadl.utils import paths as early
    early.app_data_dir()
from checks import common
from mediadl.app.bootstrap import bootstrap
from mediadl.utils import paths

boot = bootstrap()  # real settings, file log, fault log and SQLite
boot.settings.save()
names = ("HOME", "USERPROFILE", "APPDATA", "LOCALAPPDATA", "XDG_DATA_HOME",
         "XDG_CONFIG_HOME", "XDG_CACHE_HOME", "XDG_RUNTIME_DIR", "MDA_INSTALL_ROOT",
         "TEMP", "TMP", "TMPDIR")
state = {
    "sandbox": str(common.SANDBOX), "data": str(paths.app_data_dir()),
    "database": str(paths.database_path()), "logs": str(paths.logs_dir()),
    "portable": paths.is_portable(),
    "environment": {name: os.environ.get(name) for name in names},
}
state["finish"] = common.Report("owned isolation").finish()
report.write_bytes(json.dumps(state).encode("utf-8"))
sys.exit(state["finish"])
'''


@pytest.mark.parametrize("mode", ["plain", "cached", "portable-env", "portable-marker"])
def test_checks_isolate_before_import_and_preserve_outer_profile(outer, mode):
    install = _source_install(outer)
    if mode == "portable-env":
        outer.env["MEDIADL_PORTABLE"] = "1"
    if mode == "portable-marker":
        _write(install / "portable.txt", "")
    # The profile the app would really use here gets a user's sentinel.
    profile = _app_data_dir(outer)
    if mode.startswith("portable"):
        assert _inside(profile, install)
    _write(profile / "settings.json", '{"sentinel": "original-user-settings"}')
    _write(profile / "logs" / "mda.log", "user diagnostic history\n")
    before = _snapshot(profile, *_outer_profile(outer))

    child = outer.root / "isolation_child.py"
    _write(child, ISOLATION_CHILD)
    report = outer.root / "isolation.json"
    result = _run(outer, [sys.executable, str(child), mode, str(report)])

    assert _snapshot(profile, *_outer_profile(outer)) == before, (
        "the live check changed the outer user profile\n" + result.out)
    assert _files_under(outer.temp) == [], "the live check left files in the outer TEMP"
    if mode == "portable-marker":
        assert result.returncode != 0, "a portable marker was silently accepted\n" + result.out
        assert not report.exists()
        assert "portable" in result.out.lower(), result.out
        return
    assert result.returncode == 0, result.out
    state = json.loads(report.read_text(encoding="utf-8"))
    sandbox = state["sandbox"]
    for key in ("data", "database", "logs"):
        assert _inside(state[key], sandbox), f"{key} escaped the check sandbox: {state[key]}"
    escaped = {name: value for name, value in state["environment"].items()
               if not value or not _inside(value, sandbox)}
    assert not escaped, f"check environment still points outside its sandbox: {escaped}"
    assert not state["portable"] and state["finish"] == 0
    assert not Path(sandbox).exists(), "successful live check left its owned profile"


# ------------------------------------------------------------ 3. cleanup

RESOURCE_CHILD = r'''
import json, os, subprocess, sys, time
from pathlib import Path

report, mode = Path(sys.argv[1]), sys.argv[2]
from checks import common
import psutil
from PySide6.QtCore import QCoreApplication, QTimer
from mediadl.app.bootstrap import bootstrap

app = QCoreApplication([])
boot = bootstrap()  # real file log, fault log and SQLite inside the profile
timer = QTimer()
timer.start(50)
sandbox = Path(common.SANDBOX)

def save(state):
    temporary = report.with_suffix(".tmp")
    temporary.write_bytes(json.dumps(state).encode("utf-8"))
    os.replace(temporary, report)

def close_qt():
    timer.stop()
    marker = report.with_suffix(".closed")
    marker.write_bytes(json.dumps({"sandbox_present": sandbox.exists()}).encode("utf-8"))

register = getattr(common, "register_cleanup", None)
if register is not None:
    register(close_qt)
state = {"sandbox": str(sandbox), "pid": os.getpid()}
if mode == "helper":
    # A helper of this check is still alive and inherits its environment.
    helper = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(300)"],
                              stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                              stderr=subprocess.DEVNULL)
    state["helper"] = [helper.pid, psutil.Process(helper.pid).create_time()]
save(state)
if mode == "hold":
    while True:
        app.processEvents()
        time.sleep(0.02)
code = common.Report("owned resources").finish()
root = os.path.normcase(os.path.realpath(sandbox))
held = [item.path for item in psutil.Process().open_files()
        if os.path.normcase(os.path.realpath(item.path)).startswith(root)]
state.update(finish=code, held=held, removed=not sandbox.exists())
save(state)
sys.exit(code)
'''


def _resource_child(outer):
    child = outer.root / "resource_child.py"
    if not child.exists():
        _write(child, RESOURCE_CHILD)
    return child


def test_report_finish_closes_real_qt_sqlite_and_logging_before_cleanup(outer):
    _source_install(outer)
    report = outer.root / "resources.json"
    result = _run(outer, [sys.executable, str(_resource_child(outer)), str(report), "normal"])
    assert result.returncode == 0, result.out
    state = json.loads(report.read_text(encoding="utf-8"))
    closed = report.with_suffix(".closed")
    assert closed.is_file(), "registered Qt resources were not closed by the check"
    assert json.loads(closed.read_text(encoding="utf-8"))["sandbox_present"], (
        "Qt resources were closed after their profile had been removed")
    assert state["held"] == [], f"SQLite/log/fault files stayed open: {state['held']}"
    assert state["finish"] == 0 and state["removed"], result.out
    assert not Path(state["sandbox"]).exists()
    assert _files_under(outer.temp) == []


def test_cleanup_refusal_is_reported_and_next_run_recovers_profile(outer):
    _source_install(outer)
    report = outer.root / "refused.json"
    result = _run(outer, [sys.executable, str(_resource_child(outer)), str(report), "helper"])
    state = json.loads(report.read_text(encoding="utf-8"))
    outer.identities.append(tuple(state["helper"]))
    assert result.returncode != 0, "cleanup under a live helper was reported as success\n" + result.out
    assert state["finish"] != 0
    sandbox = Path(state["sandbox"])
    assert sandbox.exists(), "the profile was removed under a live helper of the check"
    _stop_owned(*state["helper"])
    next_report = outer.root / "after-refusal.json"
    recovered = _run(outer, [sys.executable, str(_resource_child(outer)), str(next_report),
                             "normal"])
    assert recovered.returncode == 0, recovered.out
    assert not sandbox.exists(), "the next run did not recover the released profile"
    assert not Path(json.loads(next_report.read_text(encoding="utf-8"))["sandbox"]).exists()


@pytest.mark.skipif(sys.platform == "win32", reason="Windows has no catchable SIGTERM")
def test_terminate_closes_resources_and_removes_profile_immediately(outer):
    _source_install(outer)
    report = outer.root / "terminated.json"
    child = _start(outer, [sys.executable, str(_resource_child(outer)), str(report), "hold"])
    state = _wait_json(report, child, timeout=60)
    child.send_signal(signal.SIGTERM)
    stdout, stderr = child.communicate(timeout=30)
    assert child.returncode != 0, stdout + stderr
    closed = report.with_suffix(".closed")
    assert closed.is_file(), "TERM skipped the registered Qt cleanup\n" + stdout + stderr
    assert not Path(state["sandbox"]).exists(), "TERM left the owned check profile"
    assert _files_under(outer.temp) == []


def test_killed_profile_is_recovered_without_touching_foreign_or_live_runs(outer):
    _source_install(outer)
    killed_report = outer.root / "killed.json"
    killed = _start(outer, [sys.executable, str(_resource_child(outer)), str(killed_report),
                            "hold"])
    old = Path(_wait_json(killed_report, killed, timeout=60)["sandbox"])
    killed.kill()
    killed.communicate(timeout=10)
    assert old.exists()

    # A concurrent check is still running and owns its own profile.
    live_report = outer.root / "live.json"
    live = _start(outer, [sys.executable, str(_resource_child(outer)), str(live_report), "hold"])
    running = Path(_wait_json(live_report, live, timeout=60)["sandbox"])
    # The same layout without a matching marker belongs to someone else.
    prefix = re.fullmatch(r"(.*[-.])[^-.]+", old.name)[1]
    foreign = old.parent / f"{prefix}{'0' * 16}"
    _write(foreign / ".owner.json", '{"signature": "foreign"}')
    _write(foreign / "keep.txt", "untouched")
    # Legacy profiles from older checks are never part of the sweep.
    legacy = outer.temp / "mediadl-check-legacy0"
    _write(legacy / "MDA" / "logs" / "mda.log", "legacy")

    next_report = outer.root / "recovered.json"
    recovered = _run(outer, [sys.executable, str(_resource_child(outer)), str(next_report),
                             "normal"])
    assert recovered.returncode == 0, recovered.out
    assert not old.exists(), "the killed check's owned profile was not recovered"
    assert running.exists(), "recovery removed the profile of a running check"
    assert (foreign / "keep.txt").read_bytes() == b"untouched"
    assert (legacy / "MDA" / "logs" / "mda.log").read_bytes() == b"legacy"
    assert not Path(json.loads(next_report.read_text(encoding="utf-8"))["sandbox"]).exists()
    assert live.poll() is None


ALLOCATION_CHILD = r'''
import errno, os, sys
from pathlib import Path

temp = os.path.normcase(os.path.realpath(os.environ["TEMP"]))
WRITE = os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_APPEND | os.O_TRUNC

def allocated(path):
    # Files inside directories below TEMP: TEMP itself stays writable, so no
    # caller can fall back to a system temporary directory.
    path = os.path.normcase(os.path.realpath(os.fsdecode(path)))
    return path.startswith(temp + os.sep) and os.path.dirname(path) != temp

def volume_full_after_mkdir(event, args):
    # The run directory is created, then the disk refuses its first file data.
    if event == "open" and isinstance(args[0], (str, bytes, os.PathLike)):
        mode, flags = args[1], args[2]
        writing = any(c in mode for c in "wax+") if isinstance(mode, str) else bool(flags & WRITE)
        if writing and allocated(args[0]):
            raise OSError(errno.ENOSPC, "No space left on device", os.fsdecode(args[0]))
    elif event in {"os.rename", "os.replace"} and allocated(args[1]):
        raise OSError(errno.ENOSPC, "No space left on device", os.fsdecode(args[1]))

sys.addaudithook(volume_full_after_mkdir)
from checks import common
print("check started with profile", common.SANDBOX)
'''


def test_allocation_failure_leaves_no_unconfirmed_profile(outer):
    _source_install(outer)
    child = outer.root / "allocation_child.py"
    _write(child, ALLOCATION_CHILD)
    result = _run(outer, [sys.executable, str(child)])
    assert result.returncode != 0, "a profile without a written owner marker was used\n" + result.out
    assert _files_under(outer.temp) == []
    nested = [str(path) for path in outer.temp.rglob("*")
              if path.is_dir() and path.parent != outer.temp]
    assert nested == [], f"failed allocation left an unconfirmed run directory: {nested}"


# ------------------------------------------------------------ 4. leak gate

OBSERVER = r'''
"""Test-owned audit observer: records process, socket and file events."""
import json
import os
import sys
import weakref

_log = os.environ.get("MDA_INFRA_OBSERVE")
if _log:
    _fd = os.open(_log, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
    _fault = os.environ.get("MDA_INFRA_FAULT", "")
    _sample = os.environ.get("MDA_INFRA_SAMPLE_NAME", "")
    _listeners = weakref.WeakSet()

    # Every Python route that creates a process. Windows audits a command-line
    # string, POSIX an argument list; both are flattened before matching.
    _SPAWN = {"subprocess.Popen", "_winapi.CreateProcess", "os.system", "os.startfile",
              "os.spawn", "os.posix_spawn", "os.exec"}

    def _text(value):
        if isinstance(value, (list, tuple)):
            return " ".join(_text(item) for item in value)
        if isinstance(value, (bytes, os.PathLike)):
            return os.fsdecode(value)
        return "" if value is None else str(value)

    def _record(kind, **data):
        data.update(kind=kind, pid=os.getpid())
        os.write(_fd, (json.dumps(data) + "\n").encode("utf-8"))

    def _observe(event, args):
        if event in _SPAWN:
            player = "--player-host" in _text(args[:3])
            if event == "subprocess.Popen":
                _record("spawn", player=player)
            if player and _fault == "refuse-player":
                # The same refusal CreateProcess/execve gives under a policy.
                raise PermissionError(13, "Player launch refused by the test policy")
        elif event == "socket.bind":
            _listeners.add(args[0])
        elif event == "socket.connect":
            address = args[1]
            if isinstance(address, tuple) and address[0] in {"127.0.0.1", "::1", "localhost"}:
                own = set()
                for listener in list(_listeners):
                    try:
                        own.add(listener.getsockname()[1])
                    except OSError:
                        pass
                local = address[1] in own
                _record("connect", own_listener=local)
                if local and _fault == "refuse-own-listener":
                    raise ConnectionRefusedError(111, "Connection refused")
        elif event == "open" and _sample and isinstance(args[0], (str, bytes, os.PathLike)):
            if os.path.basename(os.fsdecode(args[0])) == _sample:
                _record("sample-open")

    sys.addaudithook(_observe)

    def _after_import(frame, event, _argument):
        if (event != "return" or frame.f_code.co_name != "<module>"
                or frame.f_globals.get("__name__") != "mediadl.watch.player_proxy"
                or frame.f_code.co_filename != frame.f_globals.get("__file__")):
            return
        player_type = frame.f_globals["PlayerProcess"]
        original = player_type._handle

        def handle(player, message):
            before = player.position
            result = original(player, message)
            after = player.position
            if (message.get("t") == "state" and after > before and player.ready_to_play
                    and os.path.basename(player._url) == _sample):
                process = player._process
                _record("player-progress", position=after,
                        owner_pid=None if process is None else process.pid)
            return result

        player_type._handle = handle
        sys.setprofile(None)  # No profile overhead during the measured leak rounds.

    if "--player-host" not in sys.argv:
        sys.setprofile(_after_import)
'''


class PlayerWatch:
    """Poll the gate's process tree for real player hosts and their files."""

    def __init__(self, pid, sample, *, forbid=False):
        self._root = psutil.Process(pid)
        self._sample = _norm(sample)
        self._forbid = forbid
        self.players = {}
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def _run(self):
        while not self._stop.is_set():
            try:
                children = self._root.children(recursive=True)
            except psutil.NoSuchProcess:
                return
            for child in children:
                try:
                    if "--player-host" not in child.cmdline():
                        continue
                    key = (child.pid, child.create_time())
                    if self._forbid:
                        # Safety net: a refused player must never reach the desktop.
                        child.kill()
                        self.players[key] = False
                        continue
                    opened = any(_norm(item.path) == self._sample for item in child.open_files())
                    self.players[key] = self.players.get(key, False) or opened
                except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess):
                    continue
            self._stop.wait(0.02)

    def close(self):
        self._stop.set()
        self._thread.join(5)


REFUSAL_PREFLIGHT = r'''
import subprocess, sys
# A harmless interpreter that exits at once stands in for the player.
command = [sys.executable, "-c", "raise SystemExit(0)", "--player-host", "0", "preflight"]
for form in (command, subprocess.list2cmdline(command)):
    try:
        subprocess.Popen(form, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL).wait()
    except PermissionError:
        continue
    raise SystemExit(f"player refusal did not hold for a {type(form).__name__} command")
print("refused")
'''


def _gate_environment(outer, install, fault):
    # The real player is never allowed on the person's Windows desktop.
    assert sys.platform != "win32" or fault == "refuse-player"
    observer = outer.root / "observer"
    _write(observer / "sitecustomize.py", OBSERVER)
    log = outer.root / f"observed-{uuid.uuid4().hex}.jsonl"
    env = dict(outer.env)
    env["PYTHONPATH"] = os.pathsep.join([str(observer), str(install), str(install / "src")])
    env.update(MDA_INFRA_OBSERVE=str(log), MDA_INFRA_SAMPLE_NAME=SAMPLE.name,
               MDA_INFRA_FAULT=fault)
    if sys.platform == "win32":
        tools = [ROOT / "vendor" / "ffmpeg", ROOT / "vendor" / "mpv"]
        env["QT_QPA_PLATFORM"] = "offscreen"
    else:
        tools = [ROOT / "vendor-linux" / "ffmpeg"]
        if fault != "refuse-player":
            if not env.get("DISPLAY"):
                pytest.skip("the real Linux player needs an X server (xvfb-run)")
            env["QT_QPA_PLATFORM"] = "xcb"
    env["PATH"] = os.pathsep.join([*(str(path) for path in tools if path.is_dir()),
                                   env.get("PATH", "")])
    probe = subprocess.run(
        [sys.executable, "-c",
         "from mediadl.utils import paths; from mediadl.services import components; "
         "print(bool(paths.find_binary('ffmpeg')), bool(components.mpv_library_path()))"],
        env={**env, "MDA_INFRA_OBSERVE": ""}, cwd=outer.root, capture_output=True,
        text=True, timeout=60, check=False, creationflags=NO_WINDOW,
    )
    if probe.stdout.split() != ["True", "True"]:
        pytest.skip("FFmpeg and libmpv components are required by the live leak gate")
    if fault == "refuse-player":
        # Prove the refusal in this exact environment before the gate may run.
        preflight = subprocess.run(
            [sys.executable, "-c", REFUSAL_PREFLIGHT],
            env={**env, "MDA_INFRA_OBSERVE": str(outer.root / "preflight.jsonl")},
            cwd=outer.root, capture_output=True, text=True, timeout=60, check=False,
            creationflags=NO_WINDOW,
        )
        assert preflight.returncode == 0 and preflight.stdout.strip() == "refused", (
            "the player refusal is not reliable; the gate was not started\n"
            + preflight.stdout + preflight.stderr)
    return env, log


def _gate_arguments(outer):
    listing = _run(outer, [sys.executable, "-m", "checks.registry", "--level", "full"])
    assert listing.returncode == 0, listing.out
    lines = [line.split() for line in listing.out.splitlines() if "checks.leaks" in line]
    assert len(lines) == 1, "the full build level does not run checks.leaks\n" + listing.out
    return lines[0]


def _run_gate(outer, install, arguments, *, fault="", timeout=900):
    env, log = _gate_environment(outer, install, fault)
    process = _start(outer, [sys.executable, *arguments], env=env)
    watch = PlayerWatch(process.pid, install / "tests" / "media" / SAMPLE.name,
                        forbid=fault == "refuse-player")
    try:
        stdout, stderr = process.communicate(timeout=timeout)
    finally:
        watch.close()
    events = []
    if log.is_file():
        events = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]
    for key in watch.players:
        outer.identities.append(key)
    return SimpleNamespace(code=process.returncode, out=stdout + stderr, events=events,
                           players=watch.players)


def _player_spawns(result):
    return [event for event in result.events if event["kind"] == "spawn" and event["player"]]


def _own_transfers(result):
    return [event for event in result.events
            if event["kind"] == "connect" and event["own_listener"]]


def _assert_parent_source_and_native_progress(result, record_property):
    """The decoder advances through bytes selected and opened only by its parent."""
    assert result.players, "no actual native player was observed"
    assert not any(result.players.values()), "the isolated decoder opened the source itself"
    progress = [event for event in result.events if event["kind"] == "player-progress"]
    assert any(event["position"] > 0.3 for event in progress), "no accepted native playback progress"
    observed_players = {pid for pid, _born in result.players}
    assert any(event["owner_pid"] in observed_players for event in progress), (
        "progress did not belong to an observed native child")
    parents = {event["pid"] for event in progress}
    assert any(event["kind"] == "sample-open" and event["pid"] in parents
               for event in result.events), "the selected source was not opened by the playback parent"
    record_property("parent_source_native_progress", json.dumps({
        "children": len(result.players), "child_source_pins": sum(result.players.values()),
        "accepted_progress": len(progress), "max_position": max(event["position"] for event in progress),
        "source_parents": sorted(parents),
    }))


def _assert_refused_by_report(result):
    assert result.code not in (0, None), "the leak gate passed\n" + result.out
    assert "Traceback (most recent call last)" not in result.out, result.out
    assert "== Итог ==" in result.out, "the gate did not finish its report\n" + result.out


def _assert_gate_cleaned(outer, result):
    survivors = [key for key in result.players if _same_process(*key)]
    assert survivors == [], f"player hosts survived the leak gate: {survivors}"
    assert _files_under(outer.temp) == [], "the leak gate left files in the outer TEMP"


@LINUX_ONLY
def test_default_leak_gate_plays_sample_and_transfers_locally(outer, record_property):
    install = _source_install(outer, sample=True)
    arguments = _gate_arguments(outer)
    assert "--clip" not in arguments and "--link" not in arguments
    rounds = int(arguments[arguments.index("--rounds") + 1])
    result = _run_gate(outer, install, arguments)
    assert result.code == 0, result.out
    assert len(_player_spawns(result)) >= rounds + 1, "a cycle did not start the real player"
    _assert_parent_source_and_native_progress(result, record_property)
    assert len(_own_transfers(result)) >= rounds + 1, "a cycle skipped the local transfer"
    assert any(event["kind"] == "sample-open" for event in result.events), (
        "the local source never served the repository sample")
    _assert_gate_cleaned(outer, result)
    print(f"rounds {rounds}: player launches {len(_player_spawns(result))}, "
          f"player hosts seen {len(result.players)}, forbidden child source pins "
          f"{sum(result.players.values())}, own loopback transfers {len(_own_transfers(result))}")
    print("\n".join(line for line in result.out.splitlines()
                    if "круг" in line or "дескрипторы" in line))


@pytest.mark.parametrize("variant", ["default", "explicit-clip"])
def test_leak_gate_fails_when_player_cannot_start(outer, variant):
    install = _source_install(outer, sample=True)
    arguments = _gate_arguments(outer)
    if variant == "explicit-clip":
        arguments += ["--rounds", "1", "--clip", str(install / "tests" / "media" / SAMPLE.name)]
    result = _run_gate(outer, install, arguments, fault="refuse-player")
    assert _player_spawns(result), "the gate never tried to start the real player\n" + result.out
    assert result.players == {}, "a refused player process was started anyway"
    _assert_refused_by_report(result)
    _assert_gate_cleaned(outer, result)


@LINUX_ONLY
def test_leak_gate_fails_when_local_source_gives_no_bytes(outer, record_property):
    install = _source_install(outer, sample=True)
    arguments = _gate_arguments(outer)
    result = _run_gate(outer, install, arguments, fault="refuse-own-listener")
    _assert_parent_source_and_native_progress(result, record_property)
    assert _own_transfers(result), "the gate never tried its local transfer\n" + result.out
    _assert_refused_by_report(result)
    _assert_gate_cleaned(outer, result)


# ------------------------------------------------------------ 1 and 6. Deck runner


def _deck_checkout(outer, *, deliver_helper=False):
    checkout = outer.root / "deck-checkout"
    (checkout / "tests" / "unit").mkdir(parents=True)
    (checkout / "tests" / "regression").mkdir()
    _write(checkout / "CLAUDE.md", "")
    shell = checkout / "scripts" / "deck_check.sh"
    _write(shell, (outer.source / "scripts" / "deck_check.sh").read_text(encoding="utf-8-sig"))
    helper = outer.source / "scripts" / "deck_check_session.py"
    if helper.is_file():
        if deliver_helper:
            # An older Deck checkout receives the matching helper from the caller.
            outer.env["MDA_TEST_SESSION_HELPER_B64"] = base64.b64encode(
                helper.read_bytes()).decode("ascii")
        else:
            shutil.copyfile(helper, checkout / "scripts" / helper.name)
    return checkout, shell


DESCENDANT_TEST = r'''
"""Spawn TERM-resistant descendants that outlive the pytest leader."""
import json, os, subprocess, sys, time
from pathlib import Path

import psutil

STUBBORN = """
import os, signal, sys, time
signal.signal(signal.SIGTERM, signal.SIG_IGN)
ready = sys.argv[1]
if len(sys.argv) > 2:
    # Detach like a daemon: double fork around a new session.
    if os.fork():
        os._exit(0)
    os.setsid()
    if os.fork():
        os._exit(0)
fd = os.open(ready + ".tmp", os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
os.write(fd, str(os.getpid()).encode())
os.close(fd)
os.replace(ready + ".tmp", ready)
while True:
    time.sleep(1)
"""


def _ready(path):
    deadline = time.monotonic() + 20
    while not path.exists():
        assert time.monotonic() < deadline, "descendant did not report readiness"
        time.sleep(0.02)
    return int(path.read_text())


def test_descendants_outlive_leader(tmp_path):
    # Descendants drop the run marker from their real exec environment.
    clean = {k: v for k, v in os.environ.items() if k != "MDA_TEST_RUN_ROOT"}
    found = []
    for name, extra in (("group", []), ("detached", ["detach"])):
        ready = tmp_path / name
        subprocess.Popen([sys.executable, "-c", STUBBORN, str(ready), *extra], env=clean,
                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL)
        pid = _ready(ready)
        found.append({"name": name, "pid": pid, "born": psutil.Process(pid).create_time(),
                      "sid": os.getsid(pid)})
    leader = psutil.Process()
    record = Path(os.environ["MDA_INFRA_RECORD"])
    temporary = record.with_suffix(".tmp")
    temporary.write_text(json.dumps({
        "descendants": found, "root": os.environ["MDA_TEST_RUN_ROOT"],
        "leader": [leader.pid, leader.create_time()], "sid": os.getsid(0),
    }))
    temporary.replace(record)
    release = Path(os.environ["MDA_INFRA_RELEASE"])
    deadline = time.monotonic() + 90
    while not release.exists():
        assert time.monotonic() < deadline, "outer test never released the leader"
        time.sleep(0.02)
    assert os.environ["MDA_INFRA_CODE"] == "0"
'''

AFTER_TEST = r'''
"""The next file starts only after the previous session was cleaned."""
import json, os
from pathlib import Path

import psutil


def _alive(pid, born):
    try:
        process = psutil.Process(pid)
        return process.create_time() == born and process.status() != psutil.STATUS_ZOMBIE
    except psutil.NoSuchProcess:
        return False


def test_previous_file_was_cleaned():
    record = json.loads(Path(os.environ["MDA_INFRA_RECORD"]).read_text())
    survivors = [item["name"] for item in record["descendants"]
                 if _alive(item["pid"], item["born"])]
    Path(os.environ["MDA_INFRA_SECOND"]).write_text(json.dumps({"survivors": survivors}))
'''


def _start_deck_session(outer, *, code, deliver_helper=False):
    checkout, shell = _deck_checkout(outer, deliver_helper=deliver_helper)
    _write(checkout / "tests" / "unit" / "test_descendants.py", DESCENDANT_TEST)
    _write(checkout / "tests" / "unit" / "test_after.py", AFTER_TEST)
    files = SimpleNamespace(record=outer.root / "record.json", release=outer.root / "release",
                            second=outer.root / "second.json")
    outer.env.update(MDA_INFRA_RECORD=str(files.record), MDA_INFRA_RELEASE=str(files.release),
                     MDA_INFRA_SECOND=str(files.second), MDA_INFRA_CODE=str(code))
    # The person's own profile and data must stay byte-identical.
    _write(Path(outer.env["XDG_DATA_HOME"]) / "MDA" / "settings.json", '{"user": true}')
    _write(Path(outer.env["HOME"]) / ".config" / "keep", "user")
    profile = _snapshot(*_outer_profile(outer))
    runner = _start(outer, ["bash", str(shell), "tests/unit/test_descendants.py",
                            "tests/unit/test_after.py"], cwd=checkout)
    state = _wait_json(files.record, runner, timeout=60)
    for item in state["descendants"]:
        outer.identities.append((item["pid"], item["born"]))
    outer.identities.append(tuple(state["leader"]))
    # Same user, started during the run, outside the runner's session.
    foreign = _start(outer, [sys.executable, "-c", "import time; time.sleep(300)"],
                     start_new_session=True)
    foreign_run = Path(state["root"]).parent / "run.FOREIGN0"
    _write(foreign_run / "keep", "foreign")
    return SimpleNamespace(runner=runner, state=state, files=files, profile=profile,
                           foreign=foreign, foreign_run=foreign_run)


def _assert_deck_session_cleaned(outer, session):
    state = session.state
    survivors = [item["name"] for item in state["descendants"]
                 if _same_process(item["pid"], item["born"])]
    assert survivors == [], f"owned descendants survived the Deck runner: {survivors}"
    assert not _same_process(*state["leader"]), "the pytest leader survived"
    assert not Path(state["root"]).exists(), "the owned Deck run directory was left"
    assert session.foreign.poll() is None, "the runner killed a foreign process of the same user"
    assert (session.foreign_run / "keep").read_bytes() == b"foreign"
    assert _snapshot(*_outer_profile(outer)) == session.profile


@LINUX_ONLY
@pytest.mark.parametrize("code", [0, 1])
def test_deck_runner_reaps_descendants_after_pytest_exits(outer, code):
    session = _start_deck_session(outer, code=code, deliver_helper=code == 1)
    _write(session.files.release, "")
    stdout, stderr = session.runner.communicate(timeout=90)
    assert session.runner.returncode == code, stdout + stderr
    _assert_deck_session_cleaned(outer, session)
    if code == 0:
        after = json.loads(session.files.second.read_text(encoding="utf-8"))
        assert after["survivors"] == [], "the next test file started beside live descendants"
    else:
        assert not session.files.second.exists(), "a failed file did not stop the runner"


@LINUX_ONLY
def test_deck_runner_interruption_stops_owned_session_within_bound(outer):
    session = _start_deck_session(outer, code=0)
    started = time.monotonic()
    session.runner.send_signal(signal.SIGTERM)
    stdout, stderr = session.runner.communicate(timeout=60)
    elapsed = time.monotonic() - started
    assert session.runner.returncode == 128 + signal.SIGTERM, stdout + stderr
    _assert_deck_session_cleaned(outer, session)
    assert not session.files.second.exists()
    assert elapsed < 20, f"interrupted runner needed {elapsed:.1f}s to clean up"


PROBE_TEST = r'''
import os
from pathlib import Path


def test_probe():
    Path(os.environ["MDA_INFRA_EXECUTED"]).write_text("ran")
'''

DECK_PATHS = {
    "regression": "tests/regression/test_probe.py",
    "absolute": "@OUTSIDE@",
    "traversal": "tests/regression/../../../outside.py",
    "parent": "../outside.py",
}


@LINUX_ONLY
@pytest.mark.parametrize("kind", list(DECK_PATHS))
def test_deck_shell_allows_regression_and_rejects_external_paths(outer, kind):
    checkout, shell = _deck_checkout(outer)
    _write(checkout / "tests" / "regression" / "test_probe.py", PROBE_TEST)
    # Accepting any external spelling would execute this file.
    _write(outer.root / "outside.py", PROBE_TEST)
    executed = outer.root / "executed"
    outer.env["MDA_INFRA_EXECUTED"] = str(executed)
    path = DECK_PATHS[kind].replace("@OUTSIDE@", str(outer.root / "outside.py"))
    result = _run(outer, ["bash", str(shell), path], cwd=checkout, timeout=90)
    if kind == "regression":
        assert result.returncode == 0, result.out
        assert executed.read_bytes() == b"ran"
    else:
        assert result.returncode == 2, result.out
        assert not executed.exists(), "an external test path was executed"
    assert _files_under(outer.temp) == [], "the Deck runner left its run directory"


def _powershell_engines():
    found = []
    for name in ("powershell.exe", "pwsh"):
        executable = shutil.which(name)
        found.append(pytest.param(executable, id=name, marks=pytest.mark.skipif(
            executable is None, reason=f"{name} is not installed")))
    return found


REMOTE_DRIVER = r'''
param([string]$Runner,[string]$Key,[string]$TestFile,[string]$Report)
$ErrorActionPreference='Stop'
[Console]::OutputEncoding = [Text.UTF8Encoding]::new($false)
function global:ssh {
    begin { $received=[Text.StringBuilder]::new() }
    process { [void]$received.AppendLine([string]$_) }
    end {
        [ordered]@{ arguments=@($args); stdin=$received.ToString() } |
            ConvertTo-Json -Depth 6 | Set-Content -LiteralPath $Report -Encoding utf8
        $global:LASTEXITCODE=0
    }
}
& $Runner -Action Check -DeckHost own-test.invalid -IdentityFile $Key `
    -RepoPath /owned/test-checkout -TestFiles @($TestFile)
'''

REMOTE_PATHS = {
    "regression": "tests/regression/test_probe.py",
    "windows-absolute": "C:/outside.py",
    "posix-absolute": "/home/deck/outside.py",
    "traversal": "tests/regression/../../outside.py",
    "parent": "../outside.py",
}


@WINDOWS_ONLY
@pytest.mark.parametrize("engine", _powershell_engines())
@pytest.mark.parametrize("kind", list(REMOTE_PATHS))
def test_deck_remote_allows_regression_and_rejects_external_paths(outer, engine, kind):
    key = outer.root / "dummy-public-fixture"
    _write(key, "not a real SSH key")
    driver = outer.root / "remote-driver.ps1"
    driver.write_bytes(b"\xef\xbb\xbf" + REMOTE_DRIVER.encode("utf-8"))
    report = outer.root / "ssh-invocation.json"
    result = _run(outer, [engine, "-NoProfile", "-NonInteractive", "-File", str(driver),
                          str(outer.source / "scripts" / "deck_remote.ps1"), str(key),
                          REMOTE_PATHS[kind], str(report)], timeout=60)
    if kind != "regression":
        assert result.returncode != 0, result.out
        assert not report.exists(), "an external test path reached the Deck over SSH"
        return
    assert result.returncode == 0, result.out
    data = json.loads(report.read_text(encoding="utf-8-sig"))
    shell = (outer.source / "scripts" / "deck_check.sh").read_text(encoding="utf-8-sig")
    assert data["stdin"].replace("\r\n", "\n").strip() == shell.replace("\r\n", "\n").strip()
    command = data["arguments"][-1]
    assert command.rstrip().endswith(REMOTE_PATHS[kind]), command
    prefix = "MDA_TEST_SESSION_HELPER_B64='"
    assert prefix in command, "matching supervisor was not delivered to the remote checkout"
    encoded = command.split(prefix, 1)[1].split("'", 1)[0]
    delivered = base64.b64decode(encoded).decode("utf-8")
    helper = (outer.source / "scripts" / "deck_check_session.py").read_text(encoding="utf-8")
    assert delivered == helper.replace("\r\n", "\n")


# ------------------------------------------------------------ 5. smoke gate

SMOKE_EXE = r'''
using System;
using System.IO;
using System.Text;
using System.Threading;
class Probe {
    const string Ready = "Главное окно создано\n";
    const string Activation = "Второй запуск: получена просьба владельцу\n";
    static void Append(string path, string text) {
        for (int attempt = 0; ; attempt++) {
            try { File.AppendAllText(path, text, new UTF8Encoding(false)); return; }
            catch (IOException) { if (attempt > 500) throw; Thread.Sleep(5); }
        }
    }
    static int Main() {
        string directory = Path.Combine(Environment.GetEnvironmentVariable("LOCALAPPDATA"), "MDA", "logs");
        Directory.CreateDirectory(directory);
        string log = Path.Combine(directory, "mda.log");
        string first = Path.Combine(directory, "first.state");
        string request = Path.Combine(directory, "activate.request");
        string ack = Path.Combine(directory, "activate.ack");
        string mode = Environment.GetEnvironmentVariable("MDA_SMOKE_CASE");
        int self = System.Diagnostics.Process.GetCurrentProcess().Id;
        bool owner = false;
        try { using (new FileStream(first, FileMode.CreateNew, FileAccess.Write)) { owner = true; } }
        catch (IOException) { }
        Append(Environment.GetEnvironmentVariable("MDA_SMOKE_RECORD"), (owner ? "owner " : "second ") + self + "\n");
        if (owner) {
            // A stale confirmation must not count for the coming second launch.
            if (mode == "no-activation") Append(log, Activation);
            if (mode != "no-ready") Append(log, Ready);
            for (;;) {
                if (mode != "no-activation" && File.Exists(request)) {
                    File.Delete(request);
                    Append(log, Activation);
                    File.WriteAllText(ack, "ack");
                }
                Thread.Sleep(20);
            }
        }
        if (mode == "exit-23") return 23;  // a refusal that leaves at once
        if (mode == "no-activation") return 0;
        File.WriteAllText(request, "show");
        if (mode == "fast-healthy") return 0;
        DateTime deadline = DateTime.UtcNow.AddSeconds(5);
        while (!File.Exists(ack) && DateTime.UtcNow < deadline) Thread.Sleep(10);
        if (!File.Exists(ack)) return 2;
        return mode == "handoff-exit-one" ? 1 : 0;
    }
}
'''


@pytest.fixture(scope="module")
def smoke_executable(tmp_path_factory):
    if sys.platform != "win32":
        pytest.skip("Windows native executable smoke gate")
    compiler = shutil.which("powershell.exe")
    assert compiler is not None, "Windows PowerShell C# compiler is required for the native smoke proof"
    directory = tmp_path_factory.mktemp("smoke-executable")
    source, executable = directory / "Probe.cs", directory / "Probe.exe"
    source.write_bytes(b"\xef\xbb\xbf" + SMOKE_EXE.encode("utf-8"))
    driver = directory / "compile.ps1"
    driver.write_bytes(
        b"\xef\xbb\xbf"
        b"param([string]$Source,[string]$Output)\n$ErrorActionPreference='Stop'\n"
        b"Add-Type -TypeDefinition (Get-Content -LiteralPath $Source -Raw -Encoding UTF8) "
        b"-Language CSharp -OutputAssembly $Output -OutputType WindowsApplication\n",
    )
    # A GUI-subsystem probe without windows: Start-Process opens no console.
    compilation = subprocess.run([compiler, "-NoProfile", "-NonInteractive", "-File", str(driver),
                                  str(source), str(executable)],
                                 capture_output=True, text=True, timeout=60, check=False,
                                 creationflags=NO_WINDOW)
    assert compilation.returncode == 0 and executable.is_file(), compilation.stderr
    return executable


@pytest.mark.parametrize("engine", _powershell_engines())
@pytest.mark.parametrize("case,success", [
    ("no-ready", False), ("exit-23", False), ("handoff-exit-one", False),
    ("no-activation", False), ("healthy", True), ("fast-healthy", True),
])
def test_build_smoke_requires_ready_successful_handoff_and_new_activation(
    outer, smoke_executable, engine, case, success,
):
    text = (outer.source / "scripts" / "build.ps1").read_text(encoding="utf-8-sig")
    start = text.index("$realLocalAppData = $env:LOCALAPPDATA")
    stop = text.index("# ---------------------------------------------------------------- 7.", start)
    block = text[start:stop]
    assert block.count(".AddSeconds(90)") == 1 and block.count(".WaitForExit(30000)") == 1
    # Only shorten the test's outer waiting bounds. All actual readiness,
    # process, exit code and activation branches are the shipped script.
    block = block.replace(".AddSeconds(90)", ".AddSeconds(3)")
    block = block.replace(".WaitForExit(30000)", ".WaitForExit(8000)")
    driver = outer.root / "smoke-driver.ps1"
    driver.write_bytes(b"\xef\xbb\xbf" + (
        "param([string]$appExe)\n$ErrorActionPreference='Stop'\n"
        "$ProgressPreference='SilentlyContinue'\n"
        "[Console]::OutputEncoding = [Text.UTF8Encoding]::new($false)\n"
        "function Write-Ok($text) { Write-Output \"OK $text\" }\n"
        "function Write-Warn($text) { Write-Output \"WARN $text\" }\n" + block
    ).encode("utf-8"))
    record = outer.root / "smoke-launches.txt"
    outer.env.update(MDA_SMOKE_CASE=case, MDA_SMOKE_RECORD=str(record))
    result = _run(outer, [engine, "-NoProfile", "-NonInteractive", "-File", str(driver),
                          str(smoke_executable)], timeout=90)
    launches = [line.split() for line in record.read_text(encoding="utf-8").splitlines()]
    roles = sorted(role for role, _ in launches)
    assert roles == (["owner"] if case == "no-ready" else ["owner", "second"]), launches
    assert (result.returncode == 0) is success, result.out
    if success:
        assert "Второй запуск вернул окно" in result.out, result.out
    if case == "exit-23":
        # The quickly finished second process keeps its real exit code.
        assert re.search(r"(?<![\d.,])23(?![\d.,])", result.out), result.out
    for _role, pid in launches:
        try:
            alive = psutil.Process(int(pid)).name().lower() == "probe.exe"
        except psutil.NoSuchProcess:
            alive = False
        assert not alive, "the smoke gate left a probe process running"
    assert _files_under(outer.temp) == [], "the smoke gate left its probe profile"
