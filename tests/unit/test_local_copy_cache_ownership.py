"""Cache lookup, eviction and Qt adoption share one physical ownership boundary.

Real cache marks, disk deletion, LocalCopy workers and Qt replies interact in
one isolated process. Only slow disk/native downloader boundaries are held.
Immutable sources are extracted exclusively inside the platform runner temp.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import shutil
import tarfile
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from tests.unit.isolated_child import run_isolated_child

ROOT = Path(__file__).resolve().parents[2]
EVIDENCE = ROOT / "Windows/work/local-copy-cache-evidence"
REVISION = "b7c1b0bcb9f9509ef86d296daaca8cc27d8fc9a7"
CASES = (
    "lookup_latest", "ready_trim", "complete_trim", "eviction_first", "lease_first",
    "trim_failure", "mark_publication", "personal_publication",
)


@pytest.fixture(scope="module")
def cache_sources(request, tmp_path_factory):
    revision = request.config.getoption("--media-baseline-revision")
    if not revision:
        return ROOT
    assert revision == REVISION
    archive = EVIDENCE / "baseline-b7c1b0b.tar"
    assert hashlib.sha256(archive.read_bytes()).hexdigest() == archive.with_suffix(".sha256").read_text().strip()
    target = tmp_path_factory.mktemp("local-copy-cache-immutable")
    with tarfile.open(archive) as source:
        assert source.pax_headers["comment"] == REVISION
        source.extractall(target, filter="data")
    shutil.copyfile(__file__, target / "tests/unit" / Path(__file__).name)
    return target


@pytest.mark.parametrize("case", CASES)
def test_cache_io_and_eviction_share_current_ownership(case, cache_sources, request, tmp_path,
                                                       monkeypatch, settings):
    if os.environ.get("MDA_COPY_CACHE_CHILD") != case:
        run_isolated_child(
            cache_sources / "tests/unit" / Path(__file__).name, request.node.name,
            tmp_path, timeout=35,
            env={**os.environ, "MDA_COPY_CACHE_CHILD": case},
            pytest_args=("-c", str(cache_sources / "pyproject.toml")), cwd=cache_sources,
        )
        return
    _journey(case, tmp_path, monkeypatch, settings)


class Lab:
    def __init__(self, root, monkeypatch, settings):
        from PySide6.QtCore import QCoreApplication, QTimer

        from mediadl.services import background_jobs
        from mediadl.watch import local_copy

        self.local, self.jobs = local_copy, background_jobs
        self.root, self.settings = root / "copies", settings
        self.app = QCoreApplication.instance() or QCoreApplication(["mda-copy-cache-test"])
        self.gui = threading.get_ident()
        self.owners, self.leases, self.gates = [], [], []
        self.io, self.violations, self.beats = [], [], []
        self.before_threads = set(threading.enumerate())
        self.pulse = QTimer()
        self.pulse.setInterval(3)
        self.pulse.timeout.connect(lambda: self.beats.append(1))
        self.pulse.start()
        monkeypatch.setattr(local_copy, "copies_root", lambda: self.root)
        monkeypatch.setattr(local_copy, "partials_root", lambda: root / "partials")

    def gate(self):
        incoming, release = threading.Event(), threading.Event()
        self.gates.append(release)
        return incoming, release

    def held(self, label, incoming, release):
        self.io.append((label, threading.get_ident()))
        incoming.set()
        if threading.get_ident() == self.gui:
            # A synchronous immutable baseline fails by observed affinity and
            # missing heartbeat instead of hanging the platform runner.
            release.wait(0.18)
        else:
            assert release.wait(6), "test did not release its owned disk boundary"

    def check(self, condition, message):
        if not condition:
            self.violations.append(message)

    def wait(self, predicate, message="owned operation never finished", seconds=5):
        deadline = time.monotonic() + seconds
        while not predicate() and time.monotonic() < deadline:
            self.app.processEvents()
            time.sleep(0.003)
        assert predicate(), message

    def turns(self, count=8):
        before = len(self.beats)
        self.wait(lambda: len(self.beats) >= before + count, "Qt heartbeat stopped")

    def owner(self):
        instance = self.local.LocalCopy(self.settings)
        self.owners.append(instance)
        return instance

    def seed(self, url, title):
        folder = self.local.new_copy_dir()
        folder.mkdir(parents=True)
        file = folder / f"{title}.mp4"
        file.write_bytes((title + " accepted cache bytes").encode())
        self.local.remember_copy(folder, file, url, title)
        found = self.local.find_copy(url)
        assert found is not None and found.file == file
        return found

    def lease(self, folder):
        lease = self.local._FolderLease(folder)
        self.leases.append(lease)
        return lease

    def cleanup(self):
        self.pulse.stop()
        for release in self.gates:
            release.set()
        for lease in self.leases:
            lease.close()
        for owner in self.owners:
            owner.shutdown()
        self.wait(lambda: all(owner.drained for owner in self.owners), seconds=7)
        for owner in self.owners:
            assert owner._pool.waitForDone(1000)
            for job in owner.findChildren(self.jobs.LatestJob):
                assert job.idle and job._pool.waitForDone(1000)
        for thread in threading.enumerate():
            if thread not in self.before_threads and not thread.name.startswith("Dummy-"):
                thread.join(1)
                assert not thread.is_alive(), "test left a native cache/media worker"
        assert not self.local._IN_USE, "test left a source/cache lease"
        print("CACHE_CLEANUP", json.dumps({"native_threads": 0, "qt_jobs": 0, "leases": 0}), flush=True)


def _journey(case, tmp_path, monkeypatch, settings):
    import mediadl
    from mediadl.watch import local_copy

    assert Path(mediadl.__file__).resolve() == ROOT / "src/mediadl/__init__.py"
    assert Path(local_copy.__file__).resolve() == ROOT / "src/mediadl/watch/local_copy.py"
    print("CACHE_SOURCES", json.dumps({
        "root": str(ROOT), "cwd": str(Path.cwd()),
        "local_copy": hashlib.sha256(Path(local_copy.__file__).read_bytes()).hexdigest(),
        "cleanup": hashlib.sha256((ROOT / "src/mediadl/services/cleanup.py").read_bytes()).hexdigest(),
        "jobs": hashlib.sha256((ROOT / "src/mediadl/services/background_jobs.py").read_bytes()).hexdigest(),
    }), flush=True)
    lab = Lab(tmp_path, monkeypatch, settings)
    try:
        if case == "lookup_latest":
            _lookup_latest(lab, monkeypatch)
        elif case.endswith("_trim"):
            _runtime_trim(lab, monkeypatch, room=case == "complete_trim")
        elif case == "trim_failure":
            _trim_failure(lab, monkeypatch)
        elif case == "mark_publication":
            _mark_publication(lab, monkeypatch)
        elif case == "personal_publication":
            _personal_publication(lab, monkeypatch)
        else:
            _eviction_order(lab, monkeypatch, eviction_first=case == "eviction_first")
        print("CACHE_RESULT", json.dumps({"case": case, "io": lab.io,
              "violations": lab.violations}), flush=True)
    finally:
        lab.cleanup()
    assert not lab.violations, "\n".join(lab.violations)


def _lookup_latest(lab, monkeypatch):
    first = lab.seed("https://example.invalid/cache/A", "A")
    second = lab.seed("https://example.invalid/cache/B", "B")
    lab.lease(first.folder)
    lab.lease(second.folder)
    entered, release = lab.gate()
    returned = threading.Event()
    native_read = lab.local.read_copy

    def read(folder):
        if folder == first.folder and not entered.is_set():
            lab.held("cache lookup JSON/stat", entered, release)
            result = native_read(folder)
            returned.set()
            return result
        return native_read(folder)

    monkeypatch.setattr(lab.local, "read_copy", read)
    owner = lab.owner()
    ready = []
    owner.ready.connect(lambda path, _title: ready.append(path))
    owner.fetch(first.url)
    lab.wait(entered.is_set)
    owner.cancel()
    owner.fetch(second.url)
    before = len(lab.beats)
    lab.turns()
    lab.check(not returned.is_set(), "cache lookup completed synchronously before Qt could handle cancel/repeat")
    lab.check(len(lab.beats) >= before + 8, "cache scan suppressed Qt heartbeat")
    release.set()
    lab.wait(lambda: owner.path == str(second.file) and bool(ready))
    lab.turns()
    lab.check(ready == [str(second.file)], "late cache result replaced or duplicated the newest selection")
    lab.check(all(thread != lab.gui for _label, thread in lab.io), "cache scan performed disk I/O in GUI")
    owner.shutdown()
    lab.wait(lambda: owner.drained)


def _native_download(arguments, **_kwargs):
    target = Path(arguments[arguments.index("-o") + 1]).parent
    target.mkdir(parents=True, exist_ok=True)
    (target / "fresh.mp4").write_bytes(b"fresh native downloader output")
    return SimpleNamespace(returncode=0)


def _trim_failure(lab, monkeypatch):
    from mediadl.downloader import ytdlp_cli

    junk = lab.local.new_copy_dir()
    junk.mkdir(parents=True)
    (junk / "orphan.part").write_bytes(b"owned cache obligation")
    native_size = lab.local.cleanup.directory_size
    faults, escaped, records = [], [], []
    owner = lab.owner()
    ready = []
    owner.ready.connect(lambda path, _title: ready.append(path))

    class Capture(logging.Handler):
        def emit(self, record):
            records.append(record)

    handler = Capture()
    logger = logging.getLogger(lab.local.__name__)
    logger.addHandler(handler)

    def size(folder, **kwargs):
        if folder == junk and len(faults) < 2:
            error = OSError("controlled cache scandir refusal") if not faults else RuntimeError("controlled cache refusal")
            faults.append(type(error).__name__)
            raise error
        return native_size(folder, **kwargs)

    monkeypatch.setattr(lab.local.cleanup, "directory_size", size)
    monkeypatch.setattr(ytdlp_cli, "run_download", _native_download)
    try:
        # The synchronous baseline raises before admitting the download.
        # Continue only to inspect recovery; the escaped exception stays RED.
        for _attempt in range(3):
            try:
                owner.fetch("https://example.invalid/cache/trim-failure")
                break
            except (OSError, RuntimeError) as error:
                escaped.append(type(error).__name__)
        lab.wait(lambda: bool(ready), "cache trim failure suppressed accepted media ready")
        lab.turns()
        owner.release()
        lab.wait(lambda: len(faults) == 2)
        lab.turns()
        owner.release()
        lab.wait(lambda: not junk.exists(), "next trim did not retry an earlier failed cache obligation")
        lab.check(not escaped, "cache trim exception escaped into GUI instead of its owned worker log")
        lab.check(any(record.levelno >= logging.WARNING and "OSError" in record.getMessage() for record in records),
                  "expected cache I/O failure was not visible in the MDA log")
        lab.check(any(record.levelno >= logging.ERROR and record.exc_info
                      and isinstance(record.exc_info[1], RuntimeError) for record in records),
                  "unexpected cache worker failure was not recorded with its traceback")
        lab.check(len(ready) == 1 and Path(ready[0]).is_file(), "trim failure lost or duplicated accepted ready")
        owner.shutdown()
        lab.wait(lambda: owner.drained)
        lab.turns()
    finally:
        logger.removeHandler(handler)
        handler.close()


def _runtime_trim(lab, monkeypatch, *, room):
    from mediadl.downloader import ytdlp_cli
    from mediadl.watch import pinned_http

    junk = lab.local.new_copy_dir()
    junk.mkdir(parents=True)
    (junk / "unfinished.part").write_bytes(b"abandoned accepted bytes")
    junk_lease = lab.lease(junk)
    size_entered, size_release = lab.gate()
    delete_entered, delete_release = lab.gate()
    epilogue_entered, epilogue_release = lab.gate()
    armed, closing = threading.Event(), threading.Event()
    native_size = lab.local.cleanup.directory_size
    native_remove = lab.local.cleanup.remove_path
    native_remember = lab.local.remember_copy
    native_run = lab.jobs._LatestTask.run
    owner = lab.owner()
    ready = []
    owner.ready.connect(lambda path, _title: ready.append(path))

    def size(folder, **kwargs):
        if folder == junk and armed.is_set():
            lab.held("cache trim recursive size/stat", size_entered, size_release)
        return native_size(folder, **kwargs)

    def remove(folder):
        if folder == junk and armed.is_set():
            lab.held("cache trim physical delete", delete_entered, delete_release)
        return native_remove(folder)

    def remember(*args, **kwargs):
        result = native_remember(*args, **kwargs)
        junk_lease.close()
        armed.set()
        return result

    def run(task):
        native_run(task)
        if task.owner.parent() is owner and closing.is_set():
            epilogue_entered.set()
            assert epilogue_release.wait(6), "test did not release cache worker physical epilogue"

    monkeypatch.setattr(lab.local.cleanup, "directory_size", size)
    monkeypatch.setattr(lab.local.cleanup, "remove_path", remove)
    monkeypatch.setattr(lab.local, "remember_copy", remember)
    monkeypatch.setattr(lab.jobs._LatestTask, "run", run)
    monkeypatch.setattr(ytdlp_cli, "run_download", _native_download)
    if room:
        payload = b"one complete owned room fragment"
        monkeypatch.setattr(pinned_http, "probe_file", lambda *_a, **_k: pinned_http.RemoteFile(
            size=len(payload), etag='"cache-test"', content_type="video/mp4",
        ))
        monkeypatch.setattr(pinned_http, "read_range", lambda _url, _pin, start, end, **_k: payload[start:end + 1])
    owner.fetch("https://example.invalid/media/cache/current.mp4", pin="" if room else None)
    lab.wait(size_entered.is_set)
    lab.turns()
    lab.check(not delete_entered.is_set(), "runtime trim blocked GUI through scan and deletion before heartbeat")
    # User actions arrive while the previous cache job still owns its scan.
    owner.cancel()
    owner.release()
    size_release.set()
    lab.wait(delete_entered.is_set)
    lab.turns()
    closing.set()
    owner.shutdown()
    lab.check(not owner.drained, "shutdown claimed drain while accepted cache deletion remained active")
    delete_release.set()
    lab.wait(epilogue_entered.is_set)
    lab.turns()
    lab.check(not owner.drained, "queued cache completion hid a physically live Qt runnable")
    epilogue_release.set()
    lab.wait(lambda: owner.drained)
    lab.check(not junk.exists(), "accepted cache eviction was lost during cancel/release/shutdown")
    lab.check(all(thread != lab.gui for _label, thread in lab.io), "runtime cache scan/delete performed disk I/O in GUI")


def _eviction_order(lab, monkeypatch, *, eviction_first):
    candidate = lab.seed("https://example.invalid/cache/claim", "candidate")
    actor, trimmer = lab.owner(), lab.owner()
    entered, release = lab.gate()
    native_remove = lab.local.cleanup.remove_path
    ready = []
    actor.ready.connect(lambda path, _title: ready.append(path))

    def remove(folder):
        if folder == candidate.folder:
            lab.held("claimed directory physical delete", entered, release)
        return native_remove(folder)

    monkeypatch.setattr(lab.local.cleanup, "remove_path", remove)
    if eviction_first:
        trimmer.shutdown()
        lab.wait(entered.is_set)
        # The candidate was found before deletion began. The GUI now tries to
        # adopt that exact stale candidate while actual rmtree is held.
        actor._adopt(candidate)
        lab.turns()
        lab.check(actor.path != str(candidate.file), "adoption acquired a source already claimed for eviction")
        lab.check(not ready, "claimed cache candidate was published to the player")
        release.set()
        lab.wait(lambda: trimmer.drained)
        lab.check(not candidate.folder.exists(), "eviction claim was not physically completed")
        lab.check(not actor.path or Path(actor.path).is_file(), "eviction deleted an already adopted player source")
        actor.cancel()
        monkeypatch.setattr(__import__("mediadl.downloader.ytdlp_cli", fromlist=["run_download"]),
                            "run_download", _native_download)
        actor.fetch(candidate.url)
        lab.wait(lambda: bool(actor.path) and Path(actor.path).is_file())
        lab.turns()
        lab.check(str(candidate.file) not in ready, "cancel/repeat retained a callback from the evicted candidate")
    else:
        actor._adopt(candidate)
        trimmer.shutdown()
        lab.wait(lambda: trimmer.drained)
        lab.turns()
        lab.check(not entered.is_set(), "cache eviction ignored a lease acquired before its claim")
        lab.check(candidate.file.is_file() and ready == [str(candidate.file)], "active cache lease lost its selected media")


def _mark_publication(lab, monkeypatch):
    from mediadl.utils import state_file

    candidate = lab.seed("https://example.invalid/cache/atomic-mark", "atomic")
    lab.lease(candidate.folder)
    mark = candidate.folder / lab.local._MARK
    entered, release = lab.gate()
    native_open, native_replace = Path.open, state_file.replace
    temporary, errors = [], []

    def opened(path, mode="r", *args, **kwargs):
        stream = native_open(path, mode, *args, **kwargs)
        if path == mark and "w" in mode:
            # The old publisher has physically truncated the target. Hold
            # before its write so a real reader sees that publication gap.
            try:
                lab.held("mark target opened/truncated", entered, release)
            except BaseException:
                stream.close()
                raise
        return stream

    def replace(source, target):
        if Path(target) == mark:
            temporary.append(str(source))
            lab.held("complete mark waiting for atomic publication", entered, release)
        return native_replace(source, target)

    def publish():
        try:
            lab.local.touch_copy(candidate)
        except BaseException as error:
            errors.append(type(error).__name__)

    monkeypatch.setattr(Path, "open", opened)
    monkeypatch.setattr(state_file, "replace", replace)
    writers = [threading.Thread(target=publish, name=f"cache-mark-publisher-{index}") for index in range(2)]
    try:
        writers[0].start()
        lab.wait(entered.is_set, "real mark publisher never reached its physical write boundary")
        writers[1].start()
        lab.turns(12)
        observed = [lab.local.read_copy(candidate.folder) for _ in range(5)]
        lab.check(all(found is not None and found[1].file == candidate.file for found in observed),
                  "reader observed a truncated/invalid cache mark while a publisher owned its update")
        release.set()
        lab.wait(lambda: all(not writer.is_alive() for writer in writers), "concurrent mark publishers did not exit")
        lab.check(not errors, "concurrent cache publishers raised instead of committing a complete mark")
        lab.check(len(temporary) == 2 and len(set(temporary)) == 2,
                  "concurrent cache publishers did not own distinct atomic temporary files")
        final = lab.local.read_copy(candidate.folder)
        lab.check(final is not None and final[1].shown and final[1].file.is_file(),
                  "completed mark publication lost the selected complete media")
    finally:
        release.set()
        for writer in writers:
            if writer.ident is not None:
                writer.join(2)
                assert not writer.is_alive(), "test left a cache mark publisher"


def _personal_publication(lab, monkeypatch):
    source = lab.root.parent / "prepared-personal.mp4"
    payload = b"complete personal upload prepared before caching"
    source.write_bytes(payload)
    entered, release = lab.gate()
    native_move = lab.local.shutil.move
    folders, published, errors = [], [], []

    def move(from_path, destination, *args, **kwargs):
        if Path(from_path) == source:
            folders.append(Path(destination).parent)
            lab.held("personal cache directory before file publication", entered, release)
        return native_move(from_path, destination, *args, **kwargs)

    def publish():
        try:
            published.append(lab.local.keep_as_copy(
                "https://example.invalid/media/personal/cache.mp4", source, "Personal clip",
            ))
        except BaseException as error:
            errors.append(type(error).__name__)

    monkeypatch.setattr(lab.local.shutil, "move", move)
    trimmer = lab.owner()
    writer = threading.Thread(target=publish, name="personal-cache-publisher")
    try:
        writer.start()
        lab.wait(entered.is_set, "real personal publisher never created its cache directory")
        trimmer.shutdown()
        lab.wait(lambda: trimmer.drained, "sibling eviction did not physically finish")
        lab.turns()
        lab.check(folders[0].is_dir(), "sibling eviction removed a cache directory during personal publication")
        release.set()
        lab.wait(lambda: not writer.is_alive(), "personal publication did not physically exit")
        lab.check(not errors and bool(published) and published[0] is not None,
                  "sibling eviction made accepted personal media publication fail")
        found = lab.local.read_copy(folders[0])
        lab.check(found is not None and found[1].file.read_bytes() == payload,
                  "accepted personal media or its complete cache mark disappeared during eviction")
    finally:
        release.set()
        writer.join(2)
        assert not writer.is_alive(), "test left a personal cache publisher"
