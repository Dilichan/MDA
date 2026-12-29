"""Physical child writers, cancellation and shared room partials in one Qt process.

Network responses alone are controlled; stores, fsync, files, native threads,
Qt pools, gateway lifecycle and signals remain real. Holds always have teardown.
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
import subprocess
import sys
import threading
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlsplit
from urllib.request import ProxyHandler, build_opener

import pytest
from PySide6.QtCore import QTimer

from mediadl.downloader.exceptions import DownloadError
from mediadl.watch import pinned_http

URL = "https://example.invalid/media/ABCDEF/abcdef/room.mp4"
PAYLOAD = b"owned fragment bytes" * 6


@pytest.fixture
def sources(request, tmp_path, monkeypatch):
    from mediadl.downloader import ytdlp_cli
    from mediadl.utils import processes
    from mediadl.watch import fragmented, local_copy

    revision = request.config.getoption("--quiescence-baseline-revision")
    if not revision:
        return SimpleNamespace(fragment=fragmented, copy=local_copy, processes=processes)
    root = Path(__file__).resolve().parents[2]
    export = root / "tests/.pytest_cache/quiescence-baselines" / revision

    def load(relative, name):
        archived = export / relative
        if archived.is_file():
            data = archived.read_bytes()
            expected = json.loads((export / "manifest.json").read_text(encoding="utf-8"))
            assert hashlib.sha256(data).hexdigest() == expected[relative]
        else:
            data = subprocess.run(
                ["git", "-c", f"safe.directory={root}", "show", f"{revision}:src/mediadl/{relative}"],
                cwd=root, check=True, capture_output=True,
            ).stdout
        file = tmp_path / "baseline" / relative
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_bytes(data)
        spec = importlib.util.spec_from_file_location(name, file)
        assert spec and spec.loader
        module = importlib.util.module_from_spec(spec)
        monkeypatch.setitem(sys.modules, name, module)
        spec.loader.exec_module(module)
        return module

    fragment = load("watch/fragmented.py", "quiescence_baseline_fragment")
    copy = load("watch/local_copy.py", "quiescence_baseline_copy")
    process_owner = load("utils/processes.py", "quiescence_baseline_processes")
    monkeypatch.setattr(ytdlp_cli, "processes", process_owner)
    copy.fragmented = fragment
    return SimpleNamespace(fragment=fragment, copy=copy, processes=process_owner)


def start_owner(work):
    returned = threading.Event()
    results = []

    def run():
        try:
            work()
        except BaseException as error:
            results.append(error)
        finally:
            returned.set()

    thread = threading.Thread(target=run, name="fragment-test-owner", daemon=True)
    thread.start()
    return thread, returned, results


@pytest.fixture
def engine(sources, settings, tmp_path, monkeypatch, qtbot):
    before_threads = set(threading.enumerate())
    copies = []
    media = []
    schedulers = []
    gates = []
    range_calls = []
    child_errors = []
    remote = pinned_http.RemoteFile(size=len(PAYLOAD), etag='"fixture-etag"', content_type="video/mp4")
    monkeypatch.setattr(pinned_http, "probe_file", lambda *_args, **_kwargs: remote)

    def read_range(_url, _pin, start, finish, **_kwargs):
        range_calls.append((start, finish))
        return PAYLOAD[start:finish + 1]

    monkeypatch.setattr(pinned_http, "read_range", read_range)
    monkeypatch.setattr(threading, "excepthook", lambda args: child_errors.append(args.exc_value))
    native_media = sources.fragment.FragmentedMedia

    class ObservedMedia(native_media):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            media.append(self)

    monkeypatch.setattr(sources.fragment, "FragmentedMedia", ObservedMedia)

    def make_copy():
        copy = sources.copy.LocalCopy(settings)
        copies.append(copy)
        return copy

    def make_scheduler(*, count=3):
        folder = tmp_path / f"scheduler-{len(schedulers)}"
        store = sources.fragment.ChunkStore(folder, URL, remote, chunk_size=max(1, len(PAYLOAD) // count))
        scheduler = sources.fragment.ChunkScheduler(store, "", lambda: False, None, None)
        schedulers.append(scheduler)
        return scheduler

    def hold_fsync(phase="data"):
        entered, release = threading.Event(), threading.Event()
        gates.append(release)
        native = sources.fragment.os.fsync
        calls = []
        target = 1 if phase == "data" else 2

        def fsync(descriptor):
            if threading.current_thread().name.startswith("mda-room-fragment-"):
                calls.append(descriptor)
                if len(calls) == target:
                    entered.set()
                    assert release.wait(8), "owned fsync barrier was not released"
            return native(descriptor)

        monkeypatch.setattr(sources.fragment.os, "fsync", fsync)
        return entered, release

    yield SimpleNamespace(
        sources=sources, make_copy=make_copy, make_scheduler=make_scheduler,
        hold_fsync=hold_fsync, gates=gates, copies=copies, media=media,
        schedulers=schedulers, range_calls=range_calls, child_errors=child_errors,
    )
    # Install cleanup before any operation; all test and baseline failures
    # release their native writers, pools and gateway threads.
    for release in gates:
        release.set()
    for copy in copies:
        begin = getattr(copy, "begin_shutdown", None)
        if begin is None:
            copy.cancel()
        else:
            begin()
    for item in media:
        item.close()
    for scheduler in schedulers:
        scheduler.stop()
    for copy in copies:
        assert copy._pool.waitForDone(4000), "owned Qt fetch task did not drain"
        copy.release()
        if hasattr(copy, "drained"):
            qtbot.waitUntil(lambda copy=copy: copy.drained, timeout=4000)
    for item in media:
        schedulers.append(item.scheduler)
    for scheduler in schedulers:
        for worker in scheduler._workers:
            if worker.ident is not None:
                worker.join(3)
                assert not worker.is_alive(), "fragment writer survived teardown"
    for thread in set(threading.enumerate()) - before_threads:
        if thread.name.startswith(("mda-room-", "fragment-test-owner")):
            thread.join(3)
            assert not thread.is_alive(), f"owned helper survived teardown: {thread.name}"
    qtbot.wait(10)


def gui_stays_responsive(qtbot):
    pulses = []
    timer = QTimer()
    timer.setInterval(5)
    timer.timeout.connect(lambda: pulses.append(True))
    timer.start()
    try:
        qtbot.waitUntil(lambda: len(pulses) >= 8, timeout=1500)
    finally:
        timer.stop()


@pytest.mark.parametrize("phase", ["data", "manifest"])
def test_cancelled_scheduler_does_not_return_while_a_child_is_in_fsync(engine, phase, qtbot):
    scheduler = engine.make_scheduler()
    entered, release = engine.hold_fsync(phase)
    scheduler.start()
    qtbot.waitUntil(entered.is_set, timeout=3000)
    owner, returned, errors = start_owner(scheduler.wait_complete)
    try:
        scheduler.stop()
        gui_stays_responsive(qtbot)
        assert not returned.is_set(), "wait_complete abandoned a live disk writer after stop"
    finally:
        release.set()
        owner.join(3)
    assert returned.is_set()
    assert len(errors) == 1 and isinstance(errors[0], pinned_http.Stopped)
    assert all(not worker.is_alive() for worker in scheduler._workers)


def test_success_waits_for_the_last_child_to_close_its_session(engine, monkeypatch, qtbot):
    scheduler = engine.make_scheduler(count=1)
    entered, release = threading.Event(), threading.Event()
    engine.gates.append(release)
    native_close = pinned_http.RangeSession.close

    def held_close(session):
        if threading.current_thread().name.startswith("mda-room-fragment-"):
            entered.set()
            assert release.wait(8), "session close barrier was not released"
        return native_close(session)

    monkeypatch.setattr(pinned_http.RangeSession, "close", held_close)
    scheduler.start()
    qtbot.waitUntil(entered.is_set, timeout=3000)
    owner, returned, errors = start_owner(scheduler.wait_complete)
    try:
        gui_stays_responsive(qtbot)
        assert not returned.is_set(), "success was reported before the download child exited"
    finally:
        release.set()
        owner.join(3)
    assert returned.is_set() and errors == []
    assert scheduler.store.complete() and scheduler.store.data.read_bytes() == PAYLOAD


@pytest.mark.parametrize("action", ["cancel", "discard", "shutdown"])
def test_local_copy_terminal_follows_writer_exit_and_discard_cannot_resurrect_partial(
    engine, action, qtbot,
):
    copy = engine.make_copy()
    entered, release = engine.hold_fsync()
    copy.fetch(URL, "")
    signals = copy._signals
    terminal = []
    signals.finished.connect(lambda: terminal.append(True))
    qtbot.waitUntil(entered.is_set, timeout=3000)
    partial = engine.sources.copy.partial_dir(URL)
    manifest = engine.media[0].store.manifest
    try:
        if action == "shutdown":
            copy.shutdown()
        else:
            copy.cancel(discard_partial=action == "discard")
        gui_stays_responsive(qtbot)
        assert terminal == [], "fetch terminal released its lease before child fsync exited"
        assert partial.is_dir() and manifest.is_file(), "cancel removed a live writer's partial"
    finally:
        release.set()
    qtbot.waitUntil(lambda: bool(terminal), timeout=3000)
    assert all(not worker.is_alive() for item in engine.media for worker in item.scheduler._workers)
    if action == "discard":
        assert not partial.exists(), "late writer resurrected a discarded room partial"
    else:
        saved = json.loads(manifest.read_text(encoding="utf-8"))
        assert saved["completed"], "normal cancel lost the durable completed fragment"
        assert engine.media[0].store.data.read_bytes() == PAYLOAD


def test_two_copy_pools_share_one_partial_owner_and_retry_uses_saved_bytes(engine, qtbot):
    first, second = engine.make_copy(), engine.make_copy()
    deliveries = []
    second.ready.connect(lambda path, _title: deliveries.append(("ready", path)))
    second.complete.connect(lambda path, _title: deliveries.append(("complete", path)))
    entered, release = engine.hold_fsync()
    first.fetch(URL, "")
    qtbot.waitUntil(entered.is_set, timeout=3000)
    first_media = engine.media[0]
    second.fetch(URL, "")
    try:
        gui_stays_responsive(qtbot)
        assert len(engine.media) == 1, "independent pools opened the same store while its writer was live"
        first.cancel()
        assert len(engine.media) == 1
    finally:
        release.set()
    qtbot.waitUntil(lambda: bool(second.path) and not second.busy, timeout=4000)
    assert len(engine.media) == 2
    assert all(not worker.is_alive() for worker in first_media.scheduler._workers)
    media = engine.media[1]
    # _on_complete has always allowed the durable file if Qt delivers it
    # before playable. Accept only these two exact owned public boundaries,
    # never an arbitrary local file or network URL.
    if second.path == media.playback_url:
        assert urlsplit(second.path).hostname == "127.0.0.1"
        with build_opener(ProxyHandler({})).open(second.path, timeout=3) as response:
            assert response.read() == PAYLOAD
    else:
        assert second.path == str(media.store.data), deliveries
        assert media.store.data.parent == second._folder
        assert second.download_map.complete
        assert media.store.data.read_bytes() == PAYLOAD
    assert [phase for phase, _path in deliveries].count("ready") == 1
    assert [phase for phase, _path in deliveries].count("complete") == 1
    assert engine.range_calls == [(0, len(PAYLOAD) - 1)], "retry downloaded durable bytes again"


def test_trim_leaves_another_copy_pools_live_partial_untouched(engine, qtbot):
    copy = engine.make_copy()
    entered, release = engine.hold_fsync()
    copy.fetch(URL, "")
    qtbot.waitUntil(entered.is_set, timeout=3000)
    partial = engine.sources.copy.partial_dir(URL)
    manifest = engine.media[0].store.manifest
    try:
        engine.sources.copy.trim_partials(URL + "?different=1", keep=0)
        assert partial.is_dir() and manifest.is_file(), "trim removed a currently owned partial"
    finally:
        copy.cancel()
        release.set()
    assert copy._pool.waitForDone(3000)
    assert partial.exists()


def test_cancelling_a_queued_retry_defers_discard_until_its_predecessor_exits(engine, qtbot):
    copy = engine.make_copy()
    entered, release = engine.hold_fsync()
    copy.fetch(URL, "")
    qtbot.waitUntil(entered.is_set, timeout=3000)
    partial = engine.sources.copy.partial_dir(URL)
    manifest = engine.media[0].store.manifest
    copy.fetch(URL, "")
    try:
        copy.cancel(discard_partial=True)
        gui_stays_responsive(qtbot)
        assert partial.is_dir() and manifest.is_file(), "queued retry discarded its predecessor's live files"
        assert len(engine.media) == 1, "queued retry was admitted before the previous writer exited"
    finally:
        release.set()
    assert copy._pool.waitForDone(3000)
    qtbot.wait(10)
    assert not partial.exists(), "late writes resurrected the explicitly discarded partial"


@pytest.mark.parametrize("owner", ["scheduler", "copy"])
def test_unexpected_child_exception_finishes_its_owner_and_releases_every_writer(
    engine, owner, monkeypatch, qtbot,
):
    def broken_read(*_args, **_kwargs):
        raise RuntimeError("controlled native child failure")

    monkeypatch.setattr(pinned_http, "read_range", broken_read)
    if owner == "scheduler":
        scheduler = engine.make_scheduler()
        scheduler.start()
        thread, returned, errors = start_owner(scheduler.wait_complete)
        try:
            qtbot.waitUntil(returned.is_set, timeout=1500)
            assert len(errors) == 1 and isinstance(errors[0], DownloadError)
            assert all(not worker.is_alive() for worker in scheduler._workers)
        finally:
            scheduler.stop()
            thread.join(3)
    else:
        copy = engine.make_copy()
        errors = []
        copy.failed.connect(errors.append)
        copy.fetch(URL, "")
        qtbot.waitUntil(lambda: bool(errors), timeout=1500)
        qtbot.waitUntil(lambda: not copy.busy and copy.active_workers == 0, timeout=3000)
        assert all(not worker.is_alive() for item in engine.media for worker in item.scheduler._workers)
    assert engine.child_errors == [], "unexpected exception escaped the owned child boundary"


@pytest.mark.parametrize("action", ["twice", "after-stop"])
def test_scheduler_start_is_idempotent_and_cannot_reopen_after_stop(engine, action, monkeypatch, qtbot):
    scheduler = engine.make_scheduler()
    release = threading.Event()
    engine.gates.append(release)

    def held_read(_url, _pin, start, finish, *, stopped, **_kwargs):
        while not release.wait(0.01):
            if stopped():
                raise pinned_http.Stopped
        return PAYLOAD[start:finish + 1]

    monkeypatch.setattr(pinned_http, "read_range", held_read)
    if action == "after-stop":
        scheduler.stop()
        scheduler.start()
        assert scheduler._workers == [], "stopped scheduler created a new thread batch"
    else:
        scheduler.start()
        count = len(scheduler._workers)
        assert count > 0
        scheduler.start()
        assert len(scheduler._workers) == count, "repeated start created duplicate native workers"


def test_partial_thread_start_failure_is_drained_before_copy_failure(engine, monkeypatch, qtbot):
    native_start = threading.Thread.start
    started = []
    monkeypatch.setattr(pinned_http, "probe_file", lambda *_args, **_kwargs: pinned_http.RemoteFile(
        size=4 * 1024 * 1024 + len(PAYLOAD), etag='"fixture-etag"', content_type="video/mp4",
    ))

    def fail_second(thread):
        if thread.name.startswith("mda-room-fragment-"):
            started.append(thread)
            if len(started) == 2:
                raise RuntimeError("controlled native thread admission failure")
        return native_start(thread)

    monkeypatch.setattr(threading.Thread, "start", fail_second)
    copy = engine.make_copy()
    failures = []
    copy.failed.connect(failures.append)
    copy.fetch(URL, "")
    qtbot.waitUntil(lambda: bool(failures), timeout=3000)
    qtbot.waitUntil(lambda: not copy.busy and copy.active_workers == 0, timeout=3000)
    assert len(started) == 2 and started[1].ident is None
    assert not started[0].is_alive(), "copy failed before the previously admitted child exited"
