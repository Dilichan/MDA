"""Threads created by Qt, not Python, must not leave Python thread objects behind.

CPython 3.12 creates a ``threading._DummyThread`` the first time a foreign
thread (a ``QThreadPool`` worker, a libmpv callback) calls
``threading.current_thread()``. The application code, ``logging`` (the
``threadName`` of every record) and ``Thread.start()``/``join()`` all do that.
Before 3.13 the object was never removed: on Windows every new pool thread
left one object with a lock, a kernel Semaphore handle; on Linux a new thread
that received a recycled thread number got the object of a dead thread.

Every scenario runs in a fresh isolated child process with a plain Qt core
application and no window, so the counts start from a clean interpreter. The
child imports the package exactly like the application does. With
``--foreign-thread-baseline-revision REV`` the child imports the sources of
``REV`` instead, for the reverse check; the archive may be stored beforehand in
``tests/.pytest_cache/foreign-thread-baseline-REV.tar`` for a container without
git. The parent reports the child's real outcome: a skipped child is a skip,
not a pass.

Only behaviour is checked: ``threading.enumerate()``, ``current_thread()``,
log records, OS thread lists and process handle counts.
"""

from __future__ import annotations

import ast
import gc
import importlib
import io
import json
import logging
import os
import re
import socket
import subprocess
import sys
import tarfile
import threading
import time
import uuid
import wave
import weakref
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import psutil
import pytest
from PySide6.QtCore import QCoreApplication, QEvent, QRunnable, QThreadPool

from tests.unit.isolated_child import run_isolated_child

ROOT = Path(__file__).resolve().parents[2]
SAMPLE = ROOT / "tests" / "media" / "mda_room_sample.mp4"
CHILD_FLAG = "MDA_FOREIGN_THREAD_CHILD"
EXPECTED_SOURCE = "MDA_FOREIGN_THREAD_SOURCE"
WINDOWS = sys.platform == "win32"
LINUX_ONLY = pytest.mark.skipif(
    not sys.platform.startswith("linux"),
    reason="Linux recycles thread numbers; Windows does not reuse them within a run",
)

# A new pool thread is created per round; one leaked object per thread is a
# straight line well above these budgets.
WARMUP_ROUNDS = 3
FRESH_ROUNDS = 24
# Handles a run may gain without a per-thread leak (lazy Qt/OS bookkeeping).
FRESH_HANDLE_BUDGET = 6
CANCEL_ROUNDS = 6
CANCEL_HANDLE_BUDGET = 12
CANCEL_FD_BUDGET = 6
CANCEL_SYNC_BUDGET = 3
# Bounds of waits on a state; reaching one is a failure, never a result.
STATE_BOUND = 10.0
CHILD_BOUND = 300.0
EXPIRY_MS = 10


# --------------------------------------------------------------- parent side


@pytest.fixture(scope="module")
def child_source(request, tmp_path_factory):
    """``src`` the child imports: this copy, or an immutable baseline revision."""
    revision = request.config.getoption("--foreign-thread-baseline-revision")
    if not revision:
        return None
    if not re.fullmatch(r"[0-9a-f]{7,40}", revision):
        raise pytest.UsageError("--foreign-thread-baseline-revision expects a commit hash")
    saved = ROOT / "tests" / ".pytest_cache" / f"foreign-thread-baseline-{revision}.tar"
    if saved.is_file():
        packed = saved.read_bytes()
    else:
        packed = subprocess.run(
            ["git", "archive", revision, "src"], cwd=ROOT, check=True, capture_output=True,
        ).stdout
    target = tmp_path_factory.mktemp("foreign-thread-baseline")
    with tarfile.open(fileobj=io.BytesIO(packed)) as archive:
        archive.extractall(target, filter="data")
    source = target / "src"
    assert (source / "mediadl" / "__init__.py").is_file(), "baseline archive has no src/mediadl"
    return source


def _in_child(request, tmp_path: Path, child_source: Path | None) -> bool:
    """True inside the isolated child; in the parent run it and mirror its outcome."""
    if os.environ.get(CHILD_FLAG) == request.node.name:
        return True
    source = child_source or ROOT / "src"
    env = os.environ.copy()
    for name in ("PYTEST_ADDOPTS", "PYTEST_PLUGINS", "MEDIADL_PORTABLE", "MDA_CHECK_RUN_ROOT"):
        env.pop(name, None)
    profile = tmp_path / "profile"
    for name, folder in {
        "HOME": "home", "USERPROFILE": "home", "APPDATA": "config", "LOCALAPPDATA": "local",
        "XDG_DATA_HOME": "data", "XDG_CONFIG_HOME": "config", "XDG_CACHE_HOME": "cache",
        "XDG_RUNTIME_DIR": "runtime", "TEMP": "temp", "TMP": "temp", "TMPDIR": "temp",
        "MDA_INSTALL_ROOT": "install",
    }.items():
        path = profile / folder
        path.mkdir(mode=0o700, parents=True, exist_ok=True)
        env[name] = str(path)
    # The baseline goes first; this copy's ``src`` stays on the path only so
    # the shared conftest does not prepend it again.
    env["PYTHONPATH"] = os.pathsep.join(dict.fromkeys([str(source), str(ROOT / "src")]))
    env[CHILD_FLAG] = request.node.name
    env[EXPECTED_SOURCE] = str(source)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    env["QT_QPA_PLATFORM"] = "offscreen"
    run_isolated_child(
        Path(__file__).resolve(), request.node.name, tmp_path, timeout=CHILD_BOUND, env=env,
        cwd=ROOT, pytest_args=["-o", "pythonpath=", "--basetemp", str(tmp_path / "child-pytest")],
    )
    return False


# ---------------------------------------------------------------- child side


def _imported_package():
    """Import the package like the application and prove which sources it is."""
    import mediadl

    expected = Path(os.environ[EXPECTED_SOURCE]).resolve()
    assert Path(mediadl.__file__).resolve().is_relative_to(expected), (
        f"child imported {mediadl.__file__}, expected sources under {expected}"
    )
    return mediadl


@dataclass(frozen=True)
class Seen:
    """What one foreign task saw about its own thread."""

    native: int
    reported_native: int | None
    ident_matches: bool
    stable: bool
    listed: bool
    name: str
    parked_listed: bool
    main_ok: bool


class _Job(QRunnable):
    def __init__(self, work, errors: list[str]) -> None:
        super().__init__()
        self._work = work
        self._errors = errors

    def run(self) -> None:
        try:
            self._work()
        except BaseException as exc:  # reported by the probe, never swallowed
            self._errors.append(f"{type(exc).__name__}: {exc}")


class _Capture(logging.Handler):
    def __init__(self, sink: list[tuple[str, int]]) -> None:
        super().__init__(logging.INFO)
        self._sink = sink

    def emit(self, record: logging.LogRecord) -> None:
        self._sink.append((record.threadName, threading.get_native_id()))


class _Probe:
    """Foreign-thread work, observations and measurements of one child."""

    def __init__(self) -> None:
        self.app = QCoreApplication.instance() or QCoreApplication([])
        self.main = threading.main_thread()
        self.errors: list[str] = []
        self.unraisable: list[str] = []
        self.seen: list[Seen] = []
        self.records: list[tuple[str, int]] = []
        self.parked: list[threading.Thread] = []
        self._saved_hook = sys.unraisablehook
        sys.unraisablehook = self._on_unraisable
        self.logger = logging.getLogger(f"mda.test.foreign.{uuid.uuid4().hex}")
        self.logger.setLevel(logging.INFO)
        self.logger.propagate = False
        self._capture = _Capture(self.records)
        self.logger.addHandler(self._capture)

    def close(self) -> None:
        self.logger.removeHandler(self._capture)
        sys.unraisablehook = self._saved_hook

    def _on_unraisable(self, info) -> None:
        self.unraisable.append(f"{info.exc_type.__name__}: {info.exc_value!r} in {info.object!r}")

    # The work every foreign task does: what the application, logging and a
    # helper thread do on a pool thread.
    def work(self) -> None:
        me = threading.current_thread()
        native = threading.get_native_id()
        listed = me in threading.enumerate()
        helper = threading.Thread(target=lambda: None, name="mda-foreign-helper")
        helper.start()
        helper.join()
        self.logger.info("foreign task on %s", native)
        self.logger.info("foreign task finished")
        listing = threading.enumerate()
        self.seen.append(Seen(
            native=native,
            reported_native=me.native_id,
            ident_matches=me.ident == threading.get_ident(),
            stable=threading.current_thread() is me,
            listed=listed,
            name=me.name,
            parked_listed=all(thread in listing for thread in self.parked),
            main_ok=threading.main_thread() is self.main and self.main in listing,
        ))

    def pump_until(self, predicate, what: str, bound: float = STATE_BOUND) -> None:
        deadline = time.monotonic() + bound
        while True:
            QCoreApplication.processEvents()
            # deleteLater of signal objects, as the application's event loop does
            QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
            if predicate():
                return
            if time.monotonic() > deadline:
                pytest.fail(f"no state within {bound:.0f} s: {what}")
            time.sleep(0.005)

    def fresh_thread_round(self, pool: QThreadPool) -> int:
        """One task on a new pool thread; ``waitForDone`` retires the thread."""
        before = len(self.seen)
        pool.start(_Job(self.work, self.errors))
        assert pool.waitForDone(int(STATE_BOUND * 1000)), "pool task did not finish"
        assert len(self.seen) == before + 1, f"task did not complete: {self.errors}"
        native = self.seen[-1].native
        self.pump_until(lambda: native not in os_threads(), "retired pool thread exits")
        return native

    def expiring_thread_round(self, pool: QThreadPool) -> int:
        """One task on a pool thread that ends by ``expiryTimeout``."""
        before = len(self.seen)
        pool.start(_Job(self.work, self.errors))
        self.pump_until(
            lambda: len(self.seen) > before or bool(self.errors), "expiring pool task ran",
        )
        assert not self.errors, self.errors
        native = self.seen[-1].native
        self.pump_until(lambda: native not in os_threads(), "idle pool thread expires")
        return native

    def measure(self) -> dict[str, object]:
        gc.collect()
        return {
            "foreign objects": len(foreign_objects()),
            "live": threading.active_count(),
            "handles": handles(),
            "sync objects": sync_objects(),
            "dead listed": dead_listed(),
        }

    def assert_seen_correct(self) -> None:
        assert not self.errors, f"foreign task raised: {self.errors}"
        wrong = [item for item in self.seen if item.reported_native != item.native]
        assert not wrong, (
            f"{len(wrong)} of {len(self.seen)} foreign threads got the thread object of "
            f"another thread (native ids seen/actual): "
            f"{[(item.reported_native, item.native) for item in wrong[:8]]}"
        )
        broken = [item for item in self.seen if not (
            item.ident_matches and item.stable and item.listed and item.main_ok
        )]
        assert not broken, f"current_thread() inconsistent inside a running task: {broken[:4]}"
        assert not self.unraisable, f"errors while threads were cleaned up: {self.unraisable}"


def os_threads() -> set[int]:
    return {thread.id for thread in psutil.Process().threads()}


def foreign_objects() -> list[threading.Thread]:
    return [thread for thread in threading.enumerate()
            if isinstance(thread, threading._DummyThread)]


def dead_listed() -> list[tuple[str, int]]:
    """Thread objects listed by ``threading`` whose OS thread no longer exists."""
    before = os_threads()
    listed = threading.enumerate()
    alive = before | os_threads()
    return [(thread.name, thread.native_id) for thread in listed
            if thread.native_id is not None and thread.native_id not in alive]


def handles() -> int:
    process = psutil.Process()
    return process.num_handles() if WINDOWS else process.num_fds()


_SYNC_TYPES = (threading.Thread, threading.Event, threading.Condition, threading.Semaphore)


def sync_objects() -> int:
    """Live ``threading`` objects; each holds locks (a Semaphore handle on Windows)."""
    return sum(1 for item in gc.get_objects() if isinstance(item, _SYNC_TYPES))


def _growth(first: dict[str, object], last: dict[str, object], key: str) -> int:
    return int(last[key]) - int(first[key])  # type: ignore[call-overload]


def _accumulation(label: str, first, last, budget: int, rounds: int) -> list[str]:
    """Every accumulation criterion that failed, with the measured values."""
    problems = []
    if last["dead listed"]:
        problems.append(
            f"{label}: threading lists objects of exited threads: {last['dead listed'][:8]}"
        )
    if _growth(first, last, "foreign objects") > 0:
        problems.append(
            f"{label}: +{_growth(first, last, 'foreign objects')} foreign thread objects "
            f"over {rounds} pool threads"
        )
    if WINDOWS and _growth(first, last, "handles") > budget:
        problems.append(
            f"{label}: +{_growth(first, last, 'handles')} process handles over {rounds} "
            f"pool threads (budget {budget})"
        )
    if problems:
        problems.append(f"{label}: {first} -> {last}")
    return problems


# ----------------------------------------------------------------- scenario 1


def test_new_pool_threads_leave_no_thread_objects_or_handles(request, tmp_path, child_source):
    """Scenario 1: ``waitForDone`` and ``expiryTimeout`` retire threads without traces."""
    if not _in_child(request, tmp_path, child_source):
        return
    _imported_package()
    probe = _Probe()
    problems: list[str] = []
    try:
        for label, expiring in (("waitForDone", False), ("expiryTimeout", True)):
            pool = QThreadPool()
            pool.setMaxThreadCount(1)
            if expiring:
                pool.setExpiryTimeout(EXPIRY_MS)
            run = probe.expiring_thread_round if expiring else probe.fresh_thread_round
            for _ in range(WARMUP_ROUNDS):
                run(pool)
            first = probe.measure()
            natives = [run(pool) for _ in range(FRESH_ROUNDS)]
            last = probe.measure()
            assert pool.waitForDone(int(STATE_BOUND * 1000))
            problems += _accumulation(label, first, last, FRESH_HANDLE_BUDGET, len(natives))
        assert not problems, "\n".join(problems)
        probe.assert_seen_correct()
    finally:
        probe.close()


def test_reused_pool_threads_work_as_before(request, tmp_path, child_source):
    """Scenario 1: threads kept by the pool keep one consistent thread object."""
    if not _in_child(request, tmp_path, child_source):
        return
    _imported_package()
    probe = _Probe()
    try:
        first = probe.measure()
        pool = QThreadPool()
        pool.setMaxThreadCount(2)
        pool.setExpiryTimeout(60_000)
        for batch in range(4):
            expected = len(probe.seen) + 8
            for _ in range(8):
                pool.start(_Job(probe.work, probe.errors))
            probe.pump_until(
                lambda expected=expected: (
                    len(probe.seen) + len(probe.errors) >= expected
                    and pool.activeThreadCount() == 0
                ),
                f"batch {batch} of reused pool tasks finished",
            )
        workers = {item.native for item in probe.seen}
        assert 1 <= len(workers) <= 2, f"pool did not reuse its threads: {sorted(workers)}"
        assert workers <= os_threads(), "reused pool threads ended before the pool did"
        probe.assert_seen_correct()
        assert len(probe.seen) == 32
        assert pool.waitForDone(int(STATE_BOUND * 1000))
        probe.pump_until(lambda: not workers & os_threads(), "pool threads exit with the pool")
        last = probe.measure()
        problems = _accumulation("reused threads", first, last, FRESH_HANDLE_BUDGET, 2)
        assert not problems, "\n".join(problems)
    finally:
        probe.close()


# ----------------------------------------------------------------- scenario 2


@LINUX_ONLY
def test_new_foreign_thread_gets_its_own_native_id(request, tmp_path, child_source):
    """Scenario 2: a recycled thread number never hands out a dead thread's object."""
    if not _in_child(request, tmp_path, child_source):
        return
    _imported_package()
    probe = _Probe()
    try:
        pool = QThreadPool()
        pool.setMaxThreadCount(1)
        natives = [probe.fresh_thread_round(pool) for _ in range(30)]
        assert len(set(natives)) == len(natives), "rounds did not run on new OS threads"
        probe.assert_seen_correct()
    finally:
        probe.close()


# ----------------------------------------------------------------- scenario 3


def test_log_records_name_the_thread_that_wrote_them(request, tmp_path, child_source):
    """Scenario 3: ``threadName`` of a pool-thread record is that thread's own name."""
    if not _in_child(request, tmp_path, child_source):
        return
    _imported_package()
    probe = _Probe()
    try:
        pool = QThreadPool()
        pool.setMaxThreadCount(1)
        natives = [probe.fresh_thread_round(pool) for _ in range(16)]
        probe.assert_seen_correct()
        by_thread: dict[int, set[str]] = {}
        for name, native in probe.records:
            by_thread.setdefault(native, set()).add(name)
        assert set(by_thread) == set(natives)
        own = {item.native: item.name for item in probe.seen}
        for native, names in by_thread.items():
            assert names == {own[native]}, f"record names {names} for thread {native}"
            assert own[native] and own[native] != "None"
        first_owner: dict[str, int] = {}
        repeated = []
        for native in natives:
            name = own[native]
            if name in first_owner:
                repeated.append((name, first_owner[name], native))
            first_owner.setdefault(name, native)
        assert not repeated, (
            f"log records of new threads carry the name of an exited thread "
            f"(name, first thread, new thread): {repeated[:8]}"
        )
    finally:
        probe.close()


def test_enumerate_and_main_thread_keep_live_python_threads(request, tmp_path, child_source):
    """Scenario 3: live Python threads stay listed while foreign threads come and go."""
    if not _in_child(request, tmp_path, child_source):
        return
    _imported_package()
    probe = _Probe()
    release = threading.Event()
    try:
        probe.parked = [
            threading.Thread(target=release.wait, name=f"mda-parked-{index}")
            for index in range(3)
        ]
        for thread in probe.parked:
            thread.start()
        fresh = QThreadPool()
        fresh.setMaxThreadCount(1)
        expiring = QThreadPool()
        expiring.setMaxThreadCount(1)
        expiring.setExpiryTimeout(EXPIRY_MS)
        for _ in range(8):
            probe.fresh_thread_round(fresh)
            probe.expiring_thread_round(expiring)
            gc.collect()
            listing = threading.enumerate()
            assert all(thread in listing for thread in probe.parked), listing
            assert threading.main_thread() is probe.main and probe.main in listing
        assert all(item.parked_listed for item in probe.seen), "a live Python thread vanished"
        probe.assert_seen_correct()
        assert expiring.waitForDone(int(STATE_BOUND * 1000))
    finally:
        release.set()
        for thread in probe.parked:
            thread.join(STATE_BOUND)
        probe.close()
    assert not any(thread.is_alive() for thread in probe.parked)
    listing = threading.enumerate()
    assert not any(thread in listing for thread in probe.parked), "joined thread still listed"
    assert threading.main_thread() is probe.main and probe.main in listing


def _package_import_modules(package) -> list[object]:
    """Modules the package's own ``__init__`` imports, found from its source."""
    tree = ast.parse(Path(package.__file__).read_text(encoding="utf-8"))
    names: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            if node.module.split(".")[0] == package.__name__:
                for alias in node.names:
                    module = f"{node.module}.{alias.name}"
                    names.append(module if module in sys.modules else node.module)
        elif isinstance(node, ast.Import):
            names.extend(alias.name for alias in node.names
                         if alias.name.split(".")[0] == package.__name__)
    return [sys.modules[name] for name in dict.fromkeys(names) if name in sys.modules]


def test_reimport_and_reinstall_keep_cleanup_working(request, tmp_path, child_source):
    """Scenario 3: importing the package again changes nothing about foreign threads."""
    if not _in_child(request, tmp_path, child_source):
        return
    package = _imported_package()
    probe = _Probe()
    try:
        pool = QThreadPool()
        pool.setMaxThreadCount(1)
        for _ in range(WARMUP_ROUNDS):
            probe.fresh_thread_round(pool)
        for _ in range(2):
            for module in _package_import_modules(package):
                importlib.reload(module)  # type: ignore[arg-type]
            package = importlib.reload(package)
            importlib.import_module(package.__name__)
        first = probe.measure()
        natives = [probe.fresh_thread_round(pool) for _ in range(FRESH_ROUNDS)]
        expiring = QThreadPool()
        expiring.setMaxThreadCount(1)
        expiring.setExpiryTimeout(EXPIRY_MS)
        natives += [probe.expiring_thread_round(expiring) for _ in range(8)]
        last = probe.measure()
        problems = _accumulation("after reimport", first, last, FRESH_HANDLE_BUDGET, len(natives))
        assert not problems, "\n".join(problems)
        probe.assert_seen_correct()
        assert expiring.waitForDone(int(STATE_BOUND * 1000))
    finally:
        probe.close()


# ----------------------------------------------------------------- scenario 4


class _SlowClip:
    """Own slow loopback source of the sample clip with the room-server contract.

    Range, ETag and If-Match with 412 on a foreign ETag; bytes go out in small
    portions with pauses so a cancel lands in the middle. The address carries
    a random token, other paths get 404. A closed ``gate`` holds every answer
    after its first portion: a stalled server, as a sleeping VPS looks.
    """

    def __init__(self, clip: Path, pause: float = 0.05) -> None:
        self._stop = threading.Event()
        self._lock = threading.Lock()
        self._sent = 0
        self._active = 0
        self._blocked = 0
        self._pause = pause
        self.gate = threading.Event()
        self.gate.set()
        self.requested: list[str] = []
        described = clip.stat()
        size = described.st_size
        etag = f'"{described.st_size:x}-{described.st_mtime_ns:x}"'
        source = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                with source._lock:
                    source._active += 1
                try:
                    self._answer()
                finally:
                    with source._lock:
                        source._active -= 1

            def _answer(self) -> None:
                if not re.fullmatch(r"/[0-9a-f]{32}/clip\.mp4", self.path):
                    self.send_error(404)
                    return
                with source._lock:
                    source.requested.append(self.path.split("/")[1])
                wanted = self.headers.get("If-Match")
                if wanted is not None and wanted != etag:
                    self.send_error(412)
                    return
                match = re.fullmatch(r"bytes=(\d+)-(\d*)", self.headers.get("Range", ""))
                start = int(match[1]) if match else 0
                end = min(size - 1, int(match[2]) if match and match[2] else size - 1)
                if start > end:
                    self.send_error(416)
                    return
                self.send_response(206 if match else 200)
                self.send_header("Content-Type", "video/mp4")
                self.send_header("Content-Length", str(end - start + 1))
                self.send_header("Accept-Ranges", "bytes")
                self.send_header("ETag", etag)
                if match:
                    self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
                self.end_headers()
                try:
                    with clip.open("rb") as stream:
                        stream.seek(start)
                        remaining = end - start + 1
                        while remaining and not source._stop.is_set():
                            chunk = stream.read(min(32 * 1024, remaining))
                            if not chunk:
                                return
                            self.wfile.write(chunk)
                            self.wfile.flush()
                            with source._lock:
                                source._sent += len(chunk)
                            remaining -= len(chunk)
                            if not source.gate.is_set():
                                source._hold()
                            elif source._pause:
                                source._stop.wait(source._pause)
                except OSError:
                    pass  # the client drops the answer on purpose: that is the cancel

            def log_message(self, _format: str, *args: object) -> None:
                pass

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._server.daemon_threads = True
        self._thread = threading.Thread(
            target=self._server.serve_forever, name="mda-test-slow-clip",
        )
        self._thread.start()

    def _hold(self) -> None:
        with self._lock:
            self._blocked += 1
        try:
            while not self.gate.wait(0.05) and not self._stop.is_set():
                pass
        finally:
            with self._lock:
                self._blocked -= 1

    def url(self) -> str:
        return f"http://127.0.0.1:{self._server.server_port}/{uuid.uuid4().hex}/clip.mp4"

    @property
    def sent(self) -> int:
        with self._lock:
            return self._sent

    @property
    def active(self) -> int:
        with self._lock:
            return self._active

    @property
    def blocked(self) -> int:
        with self._lock:
            return self._blocked

    def close(self) -> None:
        self._stop.set()
        self.gate.set()
        self._server.shutdown()
        self._thread.join(STATE_BOUND)
        self._server.server_close()
        assert not self._thread.is_alive(), "slow clip source did not stop"


def _cancel_round(probe: _Probe, copy, local_copy, source: _SlowClip, released=None) -> None:
    """``LocalCopy.fetch`` → ``cancel(discard_partial=True)`` → ``release``."""
    before = source.sent
    url = source.url()
    copy.fetch(url, pin="")
    if released is not None:
        released.capture_runnables("LocalCopy task")
    probe.pump_until(lambda: (
        copy.busy and copy.active_workers > 0 and source.sent > before
        and copy.download_map.downloaded > 0 and not copy.download_map.complete
    ), "local download received real bytes")
    if released is not None:
        from mediadl.watch import fragmented

        released.capture_instances(fragmented.FragmentedMedia, "FragmentedMedia")
    copy.cancel(discard_partial=True)
    copy.release()
    partial = local_copy.partial_dir(url)
    probe.pump_until(lambda: (
        copy.active_workers == 0 and not copy.busy and not partial.exists()
        and source.active == 0
    ), "cancel stopped the download and freed its files")


def test_local_copy_cancel_rounds_keep_handles_flat(request, tmp_path, child_source):
    """Scenario 4: the leak circuit of ``checks.leaks`` without player or window."""
    if not _in_child(request, tmp_path, child_source):
        return
    _imported_package()
    from mediadl.config.settings import AppSettings
    from mediadl.watch import local_copy

    assert SAMPLE.is_file(), SAMPLE
    probe = _Probe()
    root = logging.getLogger()
    saved_level = root.level
    application_log: list[tuple[str, int]] = []
    capture = _Capture(application_log)
    root.addHandler(capture)
    root.setLevel(logging.INFO)  # as in the application: every record names its thread
    source = _SlowClip(SAMPLE)
    copy = local_copy.LocalCopy(AppSettings())
    series: list[dict[str, object]] = []
    try:
        for number in range(WARMUP_ROUNDS + CANCEL_ROUNDS):
            _cancel_round(probe, copy, local_copy, source)
            if number >= WARMUP_ROUNDS - 1:
                series.append(probe.measure())
        copy.shutdown()
        probe.pump_until(lambda: copy.active_workers == 0, "local copy shut down")
    finally:
        copy.shutdown()
        source.close()
        root.removeHandler(capture)
        root.setLevel(saved_level)
        probe.close()
    assert application_log, "the download wrote no log records"
    assert not probe.unraisable, probe.unraisable
    first, last = series[0], series[-1]
    problems = []
    if last["dead listed"]:
        problems.append(f"threading lists objects of exited threads: {last['dead listed'][:8]}")
    if _growth(first, last, "foreign objects") > 0:
        problems.append(f"+{_growth(first, last, 'foreign objects')} foreign thread objects")
    budget = CANCEL_HANDLE_BUDGET if WINDOWS else CANCEL_FD_BUDGET
    if _growth(first, last, "handles") > budget:
        problems.append(
            f"+{_growth(first, last, 'handles')} {'handles' if WINDOWS else 'descriptors'} "
            f"(budget {budget})"
        )
    # Platform-neutral view of the same resource: every kept threading object
    # holds locks, and those are the Semaphore handles on Windows.
    if _growth(first, last, "sync objects") > CANCEL_SYNC_BUDGET:
        problems.append(
            f"+{_growth(first, last, 'sync objects')} live threading objects "
            f"(budget {CANCEL_SYNC_BUDGET})"
        )
    trace = "\n".join(str(item) for item in series)
    assert not problems, (
        f"over {CANCEL_ROUNDS} cancel rounds: " + "; ".join(problems) + "\n" + trace
    )


# ----------------------------------------------------------------- scenario 5


class _Released:
    """Weak references to pool tasks and their payload while an owner works.

    Tasks are found the way a leak hunter finds them: every live ``QRunnable``
    the owner created. Only weak references are kept, so the test itself never
    holds a finished task alive.
    """

    def __init__(self) -> None:
        self._refs: list[tuple[str, weakref.ref]] = []

    def _known(self, item: object) -> bool:
        return any(ref() is item for _label, ref in self._refs)

    def capture(self, label: str, item: object) -> None:
        if not self._known(item):
            self._refs.append((label, weakref.ref(item)))

    def capture_instances(self, kind: type, label: str) -> int:
        found = [item for item in gc.get_objects() if isinstance(item, kind)]
        fresh = [item for item in found if not self._known(item)]
        for item in fresh:
            self._refs.append((label, weakref.ref(item)))
        return len(fresh)

    def capture_runnables(self, label: str) -> int:
        return self.capture_instances(QRunnable, label)

    def count(self, label: str) -> int:
        return sum(1 for name, _ref in self._refs if name == label)

    def alive(self) -> list[str]:
        gc.collect()
        return [label for label, ref in self._refs if ref() is not None]

    def first(self, label: str):
        return next(ref() for name, ref in self._refs if name == label)


def _settle(probe: _Probe, released: _Released, owner: str) -> None:
    """Every captured task and payload is freed once its owner is idle."""
    deadline = time.monotonic() + STATE_BOUND
    while True:
        QCoreApplication.processEvents()
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        left = released.alive()
        if not left:
            return
        if time.monotonic() > deadline:
            counts = {label: left.count(label) for label in dict.fromkeys(left)}
            pytest.fail(f"{owner}: finished pool tasks or their payload stay alive: {counts}")
        time.sleep(0.01)


class _TrackedPath(type(Path())):  # type: ignore[misc]
    """A path the test can follow by a weak reference into the task."""

    __slots__ = ("__weakref__",)


class _Healthz:
    """Own room-server ``/healthz`` on loopback; ``stall-*`` names wait at a gate."""

    def __init__(self, version: int) -> None:
        self.gate = threading.Event()
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self.names: list[str] = []
        self._active = 0
        self._blocked = 0
        body = json.dumps({"version": version, "peers": 1, "rooms": 1}).encode()
        source = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                match = re.fullmatch(r"/([a-z0-9-]+)/healthz", self.path)
                if match is None:
                    self.send_error(404)
                    return
                with source._lock:
                    source.names.append(match[1])
                    source._active += 1
                try:
                    if match[1].startswith("stall"):
                        with source._lock:
                            source._blocked += 1
                        try:
                            while not source.gate.wait(0.05) and not source._stop.is_set():
                                pass
                        finally:
                            with source._lock:
                                source._blocked -= 1
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                except OSError:
                    pass  # the asking side gave up: a cancel
                finally:
                    with source._lock:
                        source._active -= 1

            def log_message(self, _format: str, *args: object) -> None:
                pass

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._server.daemon_threads = True
        self._thread = threading.Thread(target=self._server.serve_forever, name="mda-test-healthz")
        self._thread.start()

    def ws_url(self, name: str) -> str:
        return f"ws://127.0.0.1:{self._server.server_port}/{name}/ws"

    @property
    def active(self) -> int:
        with self._lock:
            return self._active

    @property
    def blocked(self) -> int:
        with self._lock:
            return self._blocked

    def asked(self, name: str) -> bool:
        with self._lock:
            return name in self.names

    def close(self) -> None:
        self._stop.set()
        self.gate.set()
        self._server.shutdown()
        self._thread.join(STATE_BOUND)
        self._server.server_close()
        assert not self._thread.is_alive(), "healthz source did not stop"


def _closed_port() -> int:
    with socket.socket() as probe_socket:
        probe_socket.bind(("127.0.0.1", 0))
        return probe_socket.getsockname()[1]


def _owner_local_copy(probe: _Probe, released: _Released, tmp_path: Path) -> int:
    from mediadl.config.settings import AppSettings
    from mediadl.watch import fragmented, local_copy

    slow, fast = _SlowClip(SAMPLE), _SlowClip(SAMPLE, pause=0.0)
    copy = local_copy.LocalCopy(AppSettings())
    try:
        for _ in range(3):
            _cancel_round(probe, copy, local_copy, slow, released)
        # A finished download: the media serves the player until ``release``.
        copy.fetch(fast.url(), pin="")
        released.capture_runnables("LocalCopy task")
        probe.pump_until(lambda: bool(copy.path) and not copy.busy, "local download completed")
        released.capture_instances(fragmented.FragmentedMedia, "FragmentedMedia")
        copy.release()
        probe.pump_until(lambda: copy.active_workers == 0 and fast.active == 0, "copy idle")
        assert released.count("FragmentedMedia") >= 4
        return 4
    finally:
        copy.shutdown()
        # shutdown starts asynchronous folder cleanup. Keep its QObject owner
        # alive until the actual worker and queued completion have drained.
        try:
            probe.pump_until(lambda: copy.drained, "local copy shutdown drained")
        finally:
            slow.close()
            fast.close()


def _owner_queue(probe: _Probe, released: _Released, tmp_path: Path) -> int:
    from types import SimpleNamespace

    from mediadl.config.settings import AppSettings
    from mediadl.core.models import MediaFormat, MediaInfo
    from mediadl.database.connection import Database, set_database
    from mediadl.queue.manager import QueueManager

    database = Database(tmp_path / "queue.db")
    database.open()
    set_database(database)
    # The folder for downloads cannot exist: a file stands in its way. The
    # worker refuses before any network, as with a removed flash drive.
    obstacle = tmp_path / "removed-drive"
    obstacle.write_bytes(b"not a folder")
    settings = AppSettings()
    settings.general.download_directory = str(obstacle / "Видео")
    manager = QueueManager(settings, None, SimpleNamespace(ffmpeg_path=None, ffprobe_path=None))
    native_start = manager._pool.start

    def start(task, *args):
        # Admission now follows the durable queue ACK. Capture the real worker
        # at submission, before its fast failure can destroy the wrapper.
        released.capture("DownloadWorker", task)
        return native_start(task, *args)

    manager._pool.start = start
    info = MediaInfo(
        id="clip", title="Ролик", url="https://example.invalid/clip",
        formats=[MediaFormat(
            format_id="18", extension="mp4", container="mp4", width=640, height=360,
            video_codec="avc1.42001E", audio_codec="mp4a.40.2", file_size=1_000_000,
            has_video=True, has_audio=True, protocol="https",
        )],
    )
    try:
        for index in range(3):
            task_id, error = manager.add(
                f"https://example.invalid/clip-{index}", media_info=info, allow_duplicate=True,
            )
            assert task_id, error
            probe.pump_until(
                lambda task_id=task_id: (
                    ((task := manager.task(task_id)) is None or task.status.is_final)
                    and manager.running_count == 0
                ),
                "download task finished",
            )
        return 3
    finally:
        manager.shutdown()
        probe.pump_until(lambda: manager.drained, "queue workers and storage writer drained")
        set_database(None)  # type: ignore[arg-type]
        database.close()


def _owner_converter(probe: _Probe, released: _Released, tmp_path: Path) -> int:
    from types import SimpleNamespace

    from mediadl.config.settings import AppSettings
    from mediadl.ui.controllers.converter_controller import ConverterController
    from mediadl.utils.paths import find_binary

    def tool(name: str) -> Path | None:
        # A baseline tree lives in runner temp, away from this copy's vendor folders.
        exe = f"{name}.exe" if WINDOWS else name
        shipped = [ROOT / folder / "ffmpeg" / exe for folder in ("vendor", "vendor-linux")]
        return find_binary(name) or next((path for path in shipped if path.is_file()), None)

    ffmpeg, ffprobe = tool("ffmpeg"), tool("ffprobe")
    if ffmpeg is None or ffprobe is None:
        pytest.skip("the converter path needs real FFmpeg and FFprobe")
    source = tmp_path / "tone.wav"
    with wave.open(str(source), "wb") as tone:
        tone.setnchannels(1)
        tone.setsampwidth(2)
        tone.setframerate(8000)
        tone.writeframes(b"\x00\x10" * 4000)
    output = tmp_path / "converted"
    output.mkdir()
    controller = ConverterController(
        AppSettings(), SimpleNamespace(ffmpeg_path=ffmpeg, ffprobe_path=ffprobe),
    )
    try:
        for index in range(2):
            assert controller.selectFile(str(source))
            probe.pump_until(lambda: not controller.analyzing, "file analysed")
            assert controller.canConvert, controller.stage
            controller.setOutputDirectory(str(output))
            controller.setOutputStem(f"tone-{index}")
            controller.start()
            released.capture_runnables("ConversionWorker")
            probe.pump_until(lambda: not controller.converting, "conversion finished")
            assert controller.completed, controller.stage
        return 2
    finally:
        controller.shutdown()


def _owner_server_load(probe: _Probe, released: _Released, tmp_path: Path) -> int:
    from mediadl.watch import protocol
    from mediadl.watch.server_load import ServerLoad

    server = _Healthz(protocol.PROTOCOL_VERSION)
    load = ServerLoad()
    heard: list[str] = []
    load.updated.connect(lambda server_id, _people, _rooms: heard.append(server_id))
    load.unreachable.connect(lambda server_id, _room, _verdict: heard.append(server_id))
    try:
        names = [f"answer-{index}" for index in range(3)]
        for name in names:
            load.check(name, server.ws_url(name), "")
            released.capture_runnables("ServerLoad question")
            probe.pump_until(lambda name=name: name in heard, f"{name} answered")
        load.check("closed", f"ws://127.0.0.1:{_closed_port()}/ws", "")
        released.capture_runnables("ServerLoad question")
        probe.pump_until(lambda: "closed" in heard, "a closed port was reported")
        probe.pump_until(lambda: server.active == 0, "healthz idle")
        return 4
    finally:
        load.shutdown()
        server.close()


def _owner_track_choice(probe: _Probe, released: _Released, tmp_path: Path) -> int:
    from mediadl.watch.track_choice import Looker

    def unreadable(_path: Path) -> None:
        return None  # a file FFprobe did not understand stays a row without choice

    looker = Looker(unreadable)
    answers: list[int] = []
    looker.ready.connect(lambda clips: answers.append(len(clips)))
    try:
        for index in range(3):
            paths = [_TrackedPath(tmp_path / f"серия-{index}-{part}.mkv") for part in range(2)]
            for path in paths:
                released.capture("looked-at path", path)
            looker.look(paths)
            del paths
            released.capture_runnables("Looker task")
            probe.pump_until(lambda index=index: len(answers) > index, "tracks looked at")
        assert answers == [2, 2, 2]
        return 3
    finally:
        assert looker.wait(int(STATE_BOUND * 1000))


OWNERS = {
    "local_copy": (_owner_local_copy, "LocalCopy task"),
    "queue": (_owner_queue, "DownloadWorker"),
    "converter": (_owner_converter, "ConversionWorker"),
    "server_load": (_owner_server_load, "ServerLoad question"),
    "track_choice": (_owner_track_choice, "Looker task"),
}


@pytest.mark.parametrize("owner", list(OWNERS))
def test_finished_pool_tasks_of_owners_are_released(request, tmp_path, child_source, owner):
    """Scenario 5: a task its owner has finished with does not stay alive in the pool."""
    if not _in_child(request, tmp_path, child_source):
        return
    _imported_package()
    run, label = OWNERS[owner]
    probe = _Probe()
    released = _Released()
    try:
        started = run(probe, released, tmp_path)
        assert released.count(label) >= started, (
            f"{owner}: saw {released.count(label)} tasks for {started} starts"
        )
        _settle(probe, released, owner)
        assert not probe.unraisable, probe.unraisable
    finally:
        probe.close()


def test_local_copy_cancel_of_a_queued_task_releases_it(request, tmp_path, child_source):
    """Scenario 5: a task taken from the pool before it started is freed, never run."""
    if not _in_child(request, tmp_path, child_source):
        return
    _imported_package()
    from mediadl.config.settings import AppSettings
    from mediadl.watch import local_copy

    probe = _Probe()
    released = _Released()
    source = _SlowClip(SAMPLE)
    copy = local_copy.LocalCopy(AppSettings())
    try:
        source.gate.clear()
        first = source.url()
        copy.fetch(first, pin="")
        released.capture_runnables("LocalCopy task")
        # The server stalls the first download. Qt events are not processed
        # here on purpose: a new choice of clip arrives before the UI thread
        # has heard about the first stream, so cancelling cannot close it.
        deadline = time.monotonic() + STATE_BOUND
        while source.blocked == 0:
            assert time.monotonic() < deadline, "first download never reached the server"
            time.sleep(0.005)
        second = source.url()
        copy.fetch(second, pin="")  # the stalled first still holds the only thread
        released.capture_runnables("LocalCopy task")
        # Cancellation also queues a LatestJob cache-cleanup runnable. Count
        # the download workers specifically, but still retain weak references
        # to every runnable so the later leak assertion covers the new owner.
        assert sum(
            isinstance(ref(), local_copy._FetchTask)
            for label, ref in released._refs if label == "LocalCopy task"
        ) == 2
        copy.cancel(discard_partial=True)  # takes the queued second task
        assert not copy.busy
        source.gate.set()
        probe.pump_until(
            lambda: copy.active_workers == 0 and not copy.busy and source.active == 0,
            "the stalled first download ended after cancel",
        )
        copy.release()
        assert second.split("/")[3] not in source.requested, "a task taken before start ran"
        # The owner keeps working after taking a queued task.
        _cancel_round(probe, copy, local_copy, source, released)
        _settle(probe, released, "LocalCopy")
        assert not probe.unraisable, probe.unraisable
    finally:
        copy.shutdown()
        source.close()
        probe.close()


def _wait_deleted_by_qt(task, what: str) -> None:
    """Wait without Qt events until Qt itself deleted a finished task."""
    import shiboken6

    deadline = time.monotonic() + STATE_BOUND
    while shiboken6.isValid(task):
        if time.monotonic() > deadline:
            pytest.fail(f"{what}: Qt never deleted the finished task (it stays owned)")
        time.sleep(0.005)


def test_server_load_cancel_of_queued_and_finished_questions(request, tmp_path, child_source):
    """Scenario 5: cancel takes a queued question; after finish it takes nothing else."""
    if not _in_child(request, tmp_path, child_source):
        return
    _imported_package()
    from mediadl.watch import protocol
    from mediadl.watch.server_load import ServerLoad

    probe = _Probe()
    released = _Released()
    server = _Healthz(protocol.PROTOCOL_VERSION)
    load = ServerLoad()
    try:
        stalled = [f"stall-{index}" for index in range(4)]
        for name in stalled:
            load.check(name, server.ws_url(name), "")
        probe.pump_until(lambda: server.blocked == 4, "four questions hold all pool threads")
        load.check("queued", server.ws_url("queued"), "")
        released.capture_runnables("ServerLoad question")
        load.cancel("queued")  # taken before start
        for name in stalled:
            load.cancel(name)
        server.gate.set()
        probe.pump_until(lambda: server.active == 0, "stalled questions ended")
        assert not server.asked("queued"), "a question taken before start was asked"
        _settle(probe, released, "ServerLoad, queued question taken")

        # A question that finished while its 'finished' signal still waits in
        # the UI thread's queue, and a foreign question queued behind others.
        server.gate.clear()
        load.check("done", server.ws_url("done"), "")
        assert released.capture_runnables("done question") == 1
        done = released.first("done question")
        _wait_deleted_by_qt(done, "finished question")
        del done
        again = [f"stall-again-{index}" for index in range(4)]
        for name in again:
            load.check(name, server.ws_url(name), "")
        deadline = time.monotonic() + STATE_BOUND
        while server.blocked < 4:
            assert time.monotonic() < deadline, "stalled questions did not hold the pool"
            time.sleep(0.005)
        load.check("foreign", server.ws_url("foreign"), "")
        released.capture_runnables("ServerLoad question")
        load.cancel("done")  # after finish, before its signal: no error, nothing else taken
        server.gate.set()
        probe.pump_until(lambda: server.asked("foreign"), "the foreign question still ran")
        probe.pump_until(lambda: server.active == 0, "healthz idle")
        load.shutdown()
        _settle(probe, released, "ServerLoad")
        assert not probe.unraisable, probe.unraisable
    finally:
        load.shutdown()
        server.close()
        probe.close()


class _Queued(QRunnable):
    def __init__(self, payload: object) -> None:
        super().__init__()
        self.payload = payload
        self.ran = threading.Event()
        self.cleaned = False

    def run(self) -> None:
        self.ran.set()

    def clean_up(self) -> str:
        """Python-side cleanup an owner runs after taking the task."""
        self.cleaned = True
        return type(self.payload).__name__


class _Payload:
    pass


def test_take_queued_frees_a_queued_task_and_spares_others(request, tmp_path, child_source):
    """Scenario 5: the pool helper takes only a queued task, frees it, keeps Python state."""
    if not _in_child(request, tmp_path, child_source):
        return
    _imported_package()
    from mediadl.utils.threads import take_queued  # the package's single owner of taking

    probe = _Probe()
    pool = QThreadPool()
    pool.setMaxThreadCount(1)
    errors: list[str] = []
    try:
        gate, holding = threading.Event(), threading.Event()

        def hold() -> None:
            holding.set()
            gate.wait(STATE_BOUND)

        blocker = _Job(hold, errors)
        pool.start(blocker)
        assert holding.wait(STATE_BOUND)
        payload = _Payload()
        queued = _Queued(payload)
        pool.start(queued)
        assert take_queued(pool, queued) is True
        assert queued.payload is payload and queued.clean_up() == "_Payload" and queued.cleaned
        assert take_queued(pool, queued) is False, "a taken task was taken twice"
        gate.set()
        assert pool.waitForDone(int(STATE_BOUND * 1000))
        assert not queued.ran.is_set(), "a taken task ran"
        task_ref, payload_ref = weakref.ref(queued), weakref.ref(payload)
        del queued, payload
        gc.collect()
        assert task_ref() is None and payload_ref() is None, "a taken task stays alive"

        finished = _Queued(_Payload())
        pool.start(finished)
        assert finished.ran.wait(STATE_BOUND)
        _wait_deleted_by_qt(finished, "finished task")
        gate2, holding2 = threading.Event(), threading.Event()

        def hold_again() -> None:
            holding2.set()
            gate2.wait(STATE_BOUND)

        pool.start(_Job(hold_again, errors))
        assert holding2.wait(STATE_BOUND)
        foreign = _Queued(_Payload())
        pool.start(foreign)
        assert take_queued(pool, finished) is False
        gate2.set()
        assert foreign.ran.wait(STATE_BOUND), "taking a finished task removed another one"
        assert pool.waitForDone(int(STATE_BOUND * 1000))
        assert not errors, errors
        assert not probe.unraisable, probe.unraisable
    finally:
        pool.waitForDone(int(STATE_BOUND * 1000))
        probe.close()
