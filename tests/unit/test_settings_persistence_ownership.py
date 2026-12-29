"""Owned immutable settings publication and its shared bounded probe worker.

Qt delivery, fsync, atomic replacement, parallel standalone writers, and the
FFprobe process are real. Gates pause their actual publication/I/O boundaries.
Application binding and the application-wide A8 drain are outside this slice.
"""

from __future__ import annotations

import contextlib
import gc
import hashlib
import importlib
import importlib.util
import io
import json
import os
import shutil
import socket
import sys
import tarfile
import threading
import weakref
from pathlib import Path
from types import SimpleNamespace

import psutil
import pytest
from PySide6.QtCore import QObject, QTimer

ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture(scope="session", autouse=True)
def settings_sources(request, tmp_path_factory):
    revision = request.config.getoption("--settings-baseline-revision")
    if not revision:
        yield
        return
    cached = ROOT / "tests/.pytest_cache" / f"settings-baseline-{revision}.tar"
    payload = cached.read_bytes()
    assert hashlib.sha256(payload).hexdigest() == cached.with_suffix(".sha256").read_text().strip()
    exported = tmp_path_factory.mktemp("settings-baseline")
    with tarfile.open(fileobj=io.BytesIO(payload)) as source:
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
        yield
    finally:
        for name in list(sys.modules):
            if name == "mediadl" or name.startswith("mediadl."):
                del sys.modules[name]
        sys.modules.update(saved)


def thread_call(work):
    values, errors = [], []

    def run():
        try:
            values.append(work())
        except BaseException as error:
            errors.append(error)

    worker = threading.Thread(target=run, name="settings-test-owner", daemon=True)
    worker.start()
    return worker, values, errors


def request_save(model):
    request = getattr(model, "request_save", None)
    if request is not None:
        return request()
    # Let the immutable baseline execute its real synchronous GUI save.
    model.save()
    return 0


@pytest.fixture
def api(settings_sources, settings, tmp_path, monkeypatch, qapp, qtbot):
    from mediadl import __version__
    from mediadl.config import settings as config
    from mediadl.services import cookies, decky_install
    from mediadl.ui.controllers import app_controller, background
    from mediadl.utils import paths, processes, state_file
    from mediadl.watch import track_choice

    try:
        persistence = importlib.import_module("mediadl.services.settings_persistence")
        jobs = importlib.import_module("mediadl.services.background_jobs")
    except ModuleNotFoundError as error:
        assert error.name in {"mediadl.services.settings_persistence", "mediadl.services.background_jobs"}
        persistence = jobs = None
    target = tmp_path / "settings/settings.json"
    monkeypatch.setattr(paths, "settings_path", lambda: target)
    monkeypatch.setattr(decky_install, "detect_offer", lambda **_kwargs: None)
    settings.general.download_directory = "seed"
    settings.save(target)
    owners, releases, controls, lookers = [], [], [], []

    def store(track=True):
        assert persistence is not None, "baseline has no asynchronous settings owner or durability ACK"
        owner = persistence.SettingsPersistence(settings)
        if track:
            owners.append(owner)
        return owner

    def snapshot(model=settings, destination=target):
        capture = getattr(model, "save_snapshot", None)
        assert capture is not None, "baseline has no immutable settings snapshot/durability result"
        return capture(destination)

    def controller(owner=None):
        boot = SimpleNamespace(settings=settings, warnings=[], ffmpeg_available=False)
        control = app_controller.AppController(boot, **({"settings_store": owner} if owner is not None else {}))
        controls.append(control)
        return control

    def gates():
        entered, release = threading.Event(), threading.Event()
        releases.append(release)
        return entered, release

    def looker(*args, **kwargs):
        owner = track_choice.Looker(*args, **kwargs)
        lookers.append(owner)
        return owner

    yield SimpleNamespace(config=config, model=config.AppSettings, settings=settings, target=target,
                          store=store, snapshot=snapshot, controller=controller, gates=gates,
                          persistence=persistence, jobs=jobs, background=background,
                          cookies=cookies, state=state_file, paths=paths, processes=processes,
                          track=track_choice, looker=looker, gui=threading.get_ident(), version=__version__)
    for release in releases:
        release.set()
    for control in controls:
        control.shutdown()
    for owner in owners:
        owner.begin_shutdown()
        qtbot.waitUntil(lambda owner=owner: owner.drained, timeout=5000)
    for owner in lookers:
        shutdown = getattr(owner, "shutdown", owner.drop)
        shutdown()
        assert owner.wait(4000)
    qtbot.wait(10)


def read_settings(api):
    return json.loads(api.state.read_text(api.target))


def test_sync_save_roundtrip_is_a_positive_control(api):
    api.settings.general.download_directory = "synchronous"
    assert api.settings.save(api.target) is None
    assert read_settings(api)["general"]["download_directory"] == "synchronous"


def test_snapshot_captures_values_and_target_before_later_model_mutations(api, monkeypatch, tmp_path):
    api.settings.general.download_directory = "captured"
    snapshot = api.snapshot()
    api.settings.general.download_directory = "too late"
    elsewhere = tmp_path / "elsewhere.json"
    monkeypatch.setattr(api.paths, "settings_path", lambda: elsewhere)
    assert snapshot.write() is True
    assert read_settings(api)["general"]["download_directory"] == "captured"
    assert not elsewhere.exists()


@pytest.mark.parametrize("failure", ["mkdir", "fsync", "replace"])
def test_failed_atomic_snapshot_reports_false_and_preserves_the_old_file(api, monkeypatch, failure):
    old = api.target.read_bytes()
    api.settings.general.download_directory = "must not be published"
    snapshot = api.snapshot()
    native_mkdir, native_replace, native_fsync = Path.mkdir, api.state.replace, os.fsync

    def mkdir(path, *args, **kwargs):
        if path == api.target.parent and failure == "mkdir":
            raise PermissionError("controlled settings directory refusal")
        return native_mkdir(path, *args, **kwargs)

    def replace(source, target):
        if Path(target) == api.target and failure == "replace":
            raise PermissionError("controlled settings replace refusal")
        return native_replace(source, target)

    def fsync(descriptor):
        if failure == "fsync":
            raise OSError("controlled settings fsync refusal")
        return native_fsync(descriptor)

    monkeypatch.setattr(Path, "mkdir", mkdir)
    monkeypatch.setattr(api.state, "replace", replace)
    monkeypatch.setattr(os, "fsync", fsync)
    assert snapshot.write() is False
    assert api.target.read_bytes() == old
    assert sorted(path.name for path in api.target.parent.iterdir()) == [api.target.name]


def test_future_settings_snapshot_refuses_ack_and_keeps_unknown_fields(api):
    future = {"version": api.config.SETTINGS_VERSION + 1,
              "general": {"theme": "dark"}, "future_settings": {"keep": "exact"}}
    api.target.write_text(json.dumps(future), encoding="utf-8")
    previous = api.target.read_bytes()
    loaded = api.model.load(api.target)
    loaded.general.theme = "light"
    assert api.snapshot(loaded).write() is False
    assert request_save(loaded) == -1
    assert api.target.read_bytes() == previous


def test_parallel_standalone_saves_in_one_pid_use_distinct_real_temporary_files(api, monkeypatch):
    barrier = threading.Barrier(4)
    native_fsync, native_replace = os.fsync, api.state.replace
    staged, successful = [], []
    payloads = {f"standalone-{index}" for index in range(4)}

    def fsync(descriptor):
        native_fsync(descriptor)
        barrier.wait(timeout=4)

    def replace(source, target):
        if Path(target) == api.target:
            staged.append(Path(source))
        result = native_replace(source, target)
        if Path(target) == api.target:
            successful.append(True)
        return result

    monkeypatch.setattr(os, "fsync", fsync)
    monkeypatch.setattr(api.state, "replace", replace)
    models = [api.model() for _ in payloads]
    for model, value in zip(models, sorted(payloads), strict=True):
        model.general.download_directory = value
    workers = [thread_call(lambda model=model: model.save(api.target)) for model in models]
    for worker, _values, _errors in workers:
        worker.join(5)
    assert all(not worker.is_alive() and not errors for worker, _values, errors in workers)
    assert len(staged) == len(set(staged)) == len(successful) == 4
    assert read_settings(api)["general"]["download_directory"] in payloads
    assert sorted(path.name for path in api.target.parent.iterdir()) == [api.target.name]


def test_runtime_request_is_owned_off_gui_while_real_fsync_and_qt_are_live(api, monkeypatch, qtbot):
    owner = api.store() if api.persistence is not None else None
    entered, release = api.gates()
    native = os.fsync
    calls, beats = [], []

    def fsync(descriptor):
        calls.append(threading.get_ident())
        entered.set()
        if threading.get_ident() != api.gui:
            assert release.wait(3)
        return native(descriptor)

    monkeypatch.setattr(os, "fsync", fsync)
    timer = QTimer()
    timer.setInterval(1)
    timer.timeout.connect(lambda: beats.append(True))
    timer.start()
    try:
        api.settings.general.download_directory = "runtime"
        revision = request_save(api.settings)
        qtbot.waitUntil(entered.is_set, timeout=2000)
        qtbot.wait(25)
        assert revision > 0 and calls and all(identity != api.gui for identity in calls)
        assert beats and read_settings(api)["general"]["download_directory"] == "seed"
    finally:
        release.set()
        timer.stop()
    qtbot.waitUntil(lambda: owner.durable_revision == revision, timeout=3000)


@pytest.mark.parametrize("phase", ["fsync", "replace"])
def test_held_publication_finishes_and_only_the_latest_pending_snapshot_is_acked(api, monkeypatch, qtbot, phase):
    owner = api.store()
    entered, release = api.gates()
    native_fsync, native_replace = os.fsync, api.state.replace
    published, acks, captures = [], [], []
    capture = api.model.save_snapshot

    def snapshot(model, *args, **kwargs):
        captures.append(threading.get_ident())
        return capture(model, *args, **kwargs)

    def fsync(descriptor):
        if phase == "fsync" and not entered.is_set():
            entered.set()
            assert release.wait(3)
        return native_fsync(descriptor)

    def replace(source, target):
        if Path(target) == api.target:
            if phase == "replace" and not entered.is_set():
                entered.set()
                assert release.wait(3)
            published.append(json.loads(Path(source).read_text(encoding="utf-8"))["general"]["download_directory"])
        return native_replace(source, target)

    monkeypatch.setattr(api.model, "save_snapshot", snapshot)
    monkeypatch.setattr(os, "fsync", fsync)
    monkeypatch.setattr(api.state, "replace", replace)
    owner.committed.connect(lambda revision: acks.append((revision, threading.get_ident())))
    try:
        api.settings.general.download_directory = "first"
        assert request_save(api.settings) == 1
        qtbot.waitUntil(entered.is_set, timeout=2000)
        for index, value in enumerate(("discarded-a", "discarded-b", "latest"), start=2):
            api.settings.general.download_directory = value
            assert request_save(api.settings) == index
        assert not owner.saved and owner.durable_revision == 0
        assert published == []
    finally:
        release.set()
    qtbot.waitUntil(lambda: owner.durable_revision == 4, timeout=3000)
    assert published == ["first", "latest"]
    assert acks == [(1, api.gui), (4, api.gui)]
    assert captures == [api.gui] * 4 and owner.saved
    assert read_settings(api)["general"]["download_directory"] == "latest"


def test_binding_rejects_second_owner_copied_models_and_wrong_thread_capture(api):
    owner = api.store()
    with pytest.raises(RuntimeError, match="owner"):
        api.persistence.SettingsPersistence(api.settings)
    for copied in (api.settings.model_copy(), api.settings.model_copy(deep=True)):
        copied.general = copied.general.model_copy(update={"download_directory": "foreign copy"})
        assert copied.request_save() == -1
    worker, values, errors = thread_call(api.settings.request_save)
    worker.join(2)
    assert not worker.is_alive() and values == [] and len(errors) == 1
    assert isinstance(errors[0], RuntimeError) and owner.revision == 0
    assert api.settings.general.download_directory == "seed"
    assert read_settings(api)["general"]["download_directory"] == "seed"


def test_bound_request_does_not_keep_an_idle_qobject_owner_alive(api):
    owner = api.store(track=False)
    reference = weakref.ref(owner)
    del owner
    gc.collect()
    assert reference() is None, "model's persistence callback retained its former QObject owner"
    assert api.settings.request_save() == -1


def test_shutdown_captures_the_final_model_rejects_new_requests_and_keeps_pending(api, monkeypatch, qtbot):
    owner = api.store()
    entered, release = api.gates()
    native = api.state.replace
    acks, values = [], []

    def replace(source, target):
        if Path(target) == api.target:
            if not entered.is_set():
                entered.set()
                assert release.wait(3)
            values.append(json.loads(Path(source).read_text(encoding="utf-8"))["general"]["download_directory"])
        return native(source, target)

    monkeypatch.setattr(api.state, "replace", replace)
    owner.committed.connect(acks.append)
    try:
        api.settings.general.download_directory = "first"
        assert api.settings.request_save() == 1
        qtbot.waitUntil(entered.is_set, timeout=2000)
        api.settings.general.download_directory = "obsolete pending"
        assert api.settings.request_save() == 2
        api.settings.general.download_directory = "final at quit"
        owner.begin_shutdown()
        assert owner.revision == 3 and not owner.drained and not owner.saved
        owner.begin_shutdown()
        assert owner.revision == 3 and api.settings.request_save() == -1
    finally:
        release.set()
    qtbot.waitUntil(lambda: owner.drained, timeout=3000)
    assert owner.saved and owner.durable_revision == 3
    assert acks == [1, 3] and values == ["first", "final at quit"]
    assert read_settings(api)["general"]["download_directory"] == "final at quit"


def test_drained_waits_for_physical_runnable_exit_after_queued_completion(api, monkeypatch, qtbot):
    owner = api.store()
    exited_work, physical_release = api.gates()
    native = api.jobs._LatestTask.run
    acks = []

    def run(task):
        native(task)
        if task.owner is owner._jobs:
            exited_work.set()
            assert physical_release.wait(3)

    monkeypatch.setattr(api.jobs._LatestTask, "run", run)
    owner.committed.connect(acks.append)
    try:
        assert api.settings.request_save() == 1
        owner.begin_shutdown()
        qtbot.waitUntil(lambda: exited_work.is_set() and acks == [1], timeout=2000)
        qtbot.waitUntil(lambda: owner._jobs._active is None, timeout=2000)
        assert owner.saved and not owner.drained, "queued completion was mistaken for native worker exit"
    finally:
        physical_release.set()
    qtbot.waitUntil(lambda: owner.drained, timeout=2000)


def test_obsolete_runnable_cancelled_before_start_has_no_write_or_ack(api, monkeypatch, qtbot):
    owner = api.store()
    entered, release = api.gates()
    native = api.jobs._LatestTask.run
    acks, published = [], []
    replace = api.state.replace

    def run(task):
        if task.owner is owner._jobs and not entered.is_set():
            entered.set()
            assert release.wait(3)
        native(task)

    def publish(source, target):
        if Path(target) == api.target:
            published.append(json.loads(Path(source).read_text(encoding="utf-8"))["general"]["download_directory"])
        return replace(source, target)

    monkeypatch.setattr(api.jobs._LatestTask, "run", run)
    monkeypatch.setattr(api.state, "replace", publish)
    owner.committed.connect(acks.append)
    try:
        assert api.settings.request_save() == 1
        qtbot.waitUntil(entered.is_set, timeout=2000)
        api.settings.general.download_directory = "only actual write"
        assert api.settings.request_save() == 2
    finally:
        release.set()
    qtbot.waitUntil(lambda: owner.durable_revision == 2, timeout=3000)
    assert acks == [2] and published == ["only actual write"]


def test_shared_latest_job_reexport_is_one_class_and_reports_physical_idle(api):
    assert api.jobs is not None, "shared services worker is absent in the baseline"
    assert api.background.LatestJob is api.jobs.LatestJob
    worker = api.jobs.LatestJob()
    assert worker.idle
    worker.shutdown()
    assert worker.idle


def test_failed_final_save_is_physically_drained_without_claiming_durability(api, monkeypatch, qtbot):
    owner = api.store()
    previous = api.target.read_bytes()
    failures = []
    native = api.state.replace

    def replace(source, target):
        if Path(target) == api.target:
            raise OSError("controlled persistent publication failure")
        return native(source, target)

    monkeypatch.setattr(api.state, "replace", replace)
    owner.failed.connect(failures.append)
    api.settings.general.download_directory = "cannot commit"
    assert api.settings.request_save() == 1
    qtbot.waitUntil(lambda: failures == [1], timeout=3000)
    assert not owner.saved and owner.durable_revision == 0
    owner.begin_shutdown()
    owner.begin_shutdown()
    assert owner.revision == 2 and api.settings.request_save() == -1
    qtbot.waitUntil(lambda: owner.drained, timeout=3000)
    assert failures == [1, 2] and not owner.saved and owner.durable_revision == 0
    assert api.target.read_bytes() == previous
    assert sorted(path.name for path in api.target.parent.iterdir()) == [api.target.name]


def test_cookie_and_controller_mutations_share_one_pending_settings_publication(api, monkeypatch, qtbot):
    owner = api.store()
    control = api.controller(owner)
    cookies = api.cookies.CookieService(api.settings)
    entered, release = api.gates()
    native = api.state.replace
    acks = []

    def replace(source, target):
        if Path(target) == api.target and not entered.is_set():
            entered.set()
            assert release.wait(3)
        return native(source, target)

    monkeypatch.setattr(api.state, "replace", replace)
    owner.committed.connect(acks.append)
    try:
        assert cookies.set_browser("firefox") == (True, "")
        qtbot.waitUntil(entered.is_set, timeout=2000)
        control.themeMode = "dark"
        assert owner.revision == 2 and api.settings.cookies.browser == "firefox"
        assert read_settings(api)["cookies"]["browser"] != "firefox"
    finally:
        release.set()
    qtbot.waitUntil(lambda: owner.durable_revision == 2, timeout=3000)
    saved = read_settings(api)
    assert acks == [1, 2] and saved["cookies"]["browser"] == "firefox"
    assert saved["general"]["theme"] == "dark"


def test_release_note_waits_for_newer_success_after_an_obsolete_failure(api, monkeypatch, qtbot):
    owner = api.store()
    control = api.controller(owner)
    first_entered, first_release = api.gates()
    next_entered, next_release = api.gates()
    native = api.state.replace
    attempts, failed, shown = [], [], []
    startup_flags = []
    owner.failed.connect(failed.append)
    control.releaseNotesRequested.connect(lambda: shown.append(threading.get_ident()))
    control.releaseNotesRequested.connect(lambda: startup_flags.append(control.startupDialogsPending))
    assert control.startupDialogsPending

    def replace(source, target):
        if Path(target) != api.target:
            return native(source, target)
        attempts.append(Path(source))
        if len(attempts) == 1:
            first_entered.set()
            assert first_release.wait(3)
            raise OSError("controlled obsolete settings publication failure")
        next_entered.set()
        assert next_release.wait(3)
        return native(source, target)

    monkeypatch.setattr(api.state, "replace", replace)
    try:
        assert control.request_release_notes_if_needed()
        qtbot.waitUntil(first_entered.is_set, timeout=2000)
        assert not control.request_release_notes_if_needed() and shown == []
        assert control.startupDialogsPending
        api.settings.general.theme = "dark"
        assert api.settings.request_save() == 2
        first_release.set()
        qtbot.waitUntil(lambda: failed == [1] and next_entered.is_set(), timeout=2000)
        assert shown == [] and api.settings.general.release_notes_seen_version == api.version
        assert control.startupDialogsPending, "an obsolete save failure released startup modal priority"
    finally:
        first_release.set()
        next_release.set()
    qtbot.waitUntil(lambda: shown == [api.gui], timeout=3000)
    assert startup_flags == [True] and not control.startupDialogsPending
    assert owner.durable_revision == 2
    assert read_settings(api)["general"]["release_notes_seen_version"] == api.version


def test_latest_failure_rolls_back_release_seen_and_a_new_request_can_retry(api, monkeypatch, qtbot):
    owner = api.store()
    api.settings.general.release_notes_seen_version = "previous"
    control = api.controller(owner)
    assert control.startupDialogsPending
    entered, release = api.gates()
    native = api.state.replace
    attempts, failures, shown = [], [], []
    owner.failed.connect(failures.append)
    control.releaseNotesRequested.connect(lambda: shown.append(True))

    def replace(source, target):
        if Path(target) == api.target:
            attempts.append(True)
            if len(attempts) == 1:
                entered.set()
                assert release.wait(3)
                raise OSError("controlled latest publication failure")
        return native(source, target)

    monkeypatch.setattr(api.state, "replace", replace)
    try:
        assert control.request_release_notes_if_needed()
        qtbot.waitUntil(entered.is_set, timeout=2000)
        assert shown == []
        assert control.startupDialogsPending
    finally:
        release.set()
    qtbot.waitUntil(lambda: failures == [1], timeout=3000)
    assert not owner.saved and owner.durable_revision == 0 and shown == []
    assert api.settings.general.release_notes_seen_version == "previous"
    assert not control.startupDialogsPending, "failed startup persistence blocked notifications forever"
    assert control.request_release_notes_if_needed()
    qtbot.waitUntil(lambda: shown == [True], timeout=3000)
    assert owner.durable_revision == 2 and owner.saved


@pytest.mark.parametrize("after_request", ["changed mark", "quit"])
def test_late_release_ack_cannot_show_for_a_changed_mark_or_closed_ui(api, monkeypatch, qtbot, after_request):
    owner = api.store()
    control = api.controller(owner)
    entered, release = api.gates()
    native = api.state.replace
    shown = []
    control.releaseNotesRequested.connect(lambda: shown.append(True))

    def replace(source, target):
        if Path(target) == api.target and not entered.is_set():
            entered.set()
            assert release.wait(3)
        return native(source, target)

    monkeypatch.setattr(api.state, "replace", replace)
    try:
        assert control.request_release_notes_if_needed()
        qtbot.waitUntil(entered.is_set, timeout=2000)
        if after_request == "changed mark":
            api.settings.general.release_notes_seen_version = "different mark"
            assert api.settings.request_save() == 2
        else:
            control.shutdown()
            owner.begin_shutdown()
            owner.begin_shutdown()
    finally:
        release.set()
    qtbot.waitUntil(lambda: owner.saved, timeout=3000)
    qtbot.wait(20)
    assert shown == []


def test_looker_burst_keeps_qobjects_bounded_and_only_publishes_latest(api, qtbot):
    entered, release = api.gates()
    seen, ready = [], []

    def probe(path):
        seen.append(path)
        if len(seen) == 1:
            entered.set()
            assert release.wait(3)
        return None

    owner = api.looker(probe)
    owner.ready.connect(lambda clips: ready.append((threading.get_ident(), [clip.path for clip in clips])))
    initial_children = len(owner.findChildren(QObject))
    try:
        owner.look([Path("active.mkv")])
        qtbot.waitUntil(entered.is_set, timeout=2000)
        for index in range(40):
            owner.look([Path(f"latest-{index}.mkv")])
        qtbot.wait(20)
        assert len(owner.findChildren(QObject)) <= initial_children + 3, "pending selections retained one QObject each"
        assert seen == [Path("active.mkv")]
    finally:
        release.set()
    assert owner.wait(3000)
    qtbot.waitUntil(lambda: bool(ready), timeout=2000)
    assert seen == [Path("active.mkv"), Path("latest-39.mkv")]
    assert ready == [(api.gui, [Path("latest-39.mkv")])]


def test_looker_compatibility_wait_keeps_qt_alive_to_release_the_real_worker(api, qtbot):
    entered, release = api.gates()
    beats = []

    def probe(_path):
        entered.set()
        assert release.wait(3)
        return None

    owner = api.looker(probe)
    owner.look([Path("held.mkv")])
    qtbot.waitUntil(entered.is_set, timeout=2000)
    QTimer.singleShot(30, lambda: (beats.append(True), release.set()))
    try:
        assert owner.wait(500), "wait blocked delivery of the Qt callback needed by its worker"
        assert beats and owner.drained
        with pytest.raises(ValueError):
            owner.wait(-1)
    finally:
        release.set()


def test_looker_shutdown_discards_a_queued_reply_and_rejects_the_next_selection(api, qtbot):
    probed, delivered = [], []
    owner = api.looker(lambda path: probed.append(path))
    owner.ready.connect(delivered.append)
    owner.look([Path("before shutdown.mkv")])
    pool = owner._jobs._pool if hasattr(owner, "_jobs") else owner._pool
    assert pool.waitForDone(2000), "first runnable did not finish before its queued reply"
    getattr(owner, "shutdown", owner.drop)()
    owner.look([Path("forbidden after shutdown.mkv")])
    assert owner.wait(2000)
    qtbot.wait(20)
    assert probed == [Path("before shutdown.mkv")] and delivered == []


@pytest.fixture
def hls_peer(api, tmp_path):
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen()
    listener.settimeout(0.1)
    entered, release = api.gates()
    peers = []

    def serve():
        while not release.is_set():
            try:
                connection, _address = listener.accept()
                peers.append(connection)
                entered.set()
                release.wait(4)
                return
            except TimeoutError:
                continue
            except OSError:
                return

    worker = threading.Thread(target=serve, name="settings-test-hls-peer", daemon=True)
    worker.start()
    source = tmp_path / "held.m3u8"
    source.write_text(
        "#EXTM3U\n#EXT-X-TARGETDURATION:10\n#EXT-X-MEDIA-SEQUENCE:0\n#EXTINF:10,\n"
        f"http://127.0.0.1:{listener.getsockname()[1]}/held.ts\n#EXT-X-ENDLIST\n",
        encoding="utf-8",
    )
    yield source, entered
    release.set()
    listener.close()
    for connection in peers:
        with contextlib.suppress(OSError):
            connection.shutdown(socket.SHUT_RDWR)
        connection.close()
    worker.join(3)
    assert not worker.is_alive()


@pytest.mark.parametrize("action", ["drop", "shutdown"])
def test_looker_cancels_and_reaps_actual_ffprobe_reading_a_real_local_hls_peer(
    api, hls_peer, tmp_path, monkeypatch, qtbot, action,
):
    from mediadl.media.ffprobe_service import FFprobeService

    binary = ROOT / ("vendor/ffmpeg/ffprobe.exe" if os.name == "nt" else "vendor-linux/ffmpeg/ffprobe")
    assert binary.is_file(), "the platform runner must provide the repository's actual FFprobe"
    if os.name != "nt":
        # Docker mounts the repository read-only. Execute an identical copy
        # from the runner's owned temporary root with private executable mode.
        fixture = binary
        binary = tmp_path / "actual-ffprobe"
        shutil.copyfile(fixture, binary)
        assert hashlib.sha256(binary.read_bytes()).digest() == hashlib.sha256(fixture.read_bytes()).digest()
        binary.chmod(0o700)
    assert binary.is_file(), "the platform runner must provide the actual FFprobe for this native check"
    service = FFprobeService(binary)
    source, entered = hls_peer
    processes, ready = [], []
    native = api.processes.popen_owned

    def spawn(*args, **kwargs):
        arguments = list(args[0])
        # The local HLS fixture deliberately refers to our loopback HTTP
        # peer. FFprobe otherwise restricts a local playlist to file/crypto.
        arguments[1:1] = ["-protocol_whitelist", "file,http,tcp,crypto,data"]
        process = native(arguments, **kwargs)
        processes.append(process)
        return process

    monkeypatch.setattr(api.processes, "popen_owned", spawn)
    owner = api.looker(lambda path: service.probe(path),
                       interruptible_probe=lambda path, stop: service.probe(path, stop=stop))
    owner.ready.connect(ready.append)
    try:
        owner.look([source])
        qtbot.waitUntil(entered.is_set, timeout=3000)
        assert len(processes) == 1 and processes[0].poll() is None
        getattr(owner, action, owner.drop)()
        assert owner.wait(3000)
        qtbot.wait(20)
        assert processes[0].returncode is not None and not psutil.pid_exists(processes[0].pid)
        assert ready == []
    finally:
        owner.drop()
        for process in processes:
            if process.poll() is None:
                api.processes.stop_tree(process)
            process.communicate(timeout=2)
