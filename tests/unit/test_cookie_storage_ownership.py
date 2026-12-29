"""Independent A7 cookie/settings boundary checks with actual filesystem gates.

Application's common A8 binding and device UI are outside this module. Each
scenario shares a real SettingsController, CookieService and settings writer.
"""

from __future__ import annotations

import hashlib
import importlib
import importlib.util
import io
import json
import os
import stat
import sys
import tarfile
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest
from PySide6.QtCore import QObject, QTimer

ROOT = Path(__file__).resolve().parents[2]
COOKIE = b"# Netscape HTTP Cookie File\n.example.test\tTRUE\t/\tTRUE\t1800000000\tSID\t"


@pytest.fixture(scope="session", autouse=True)
def cookie_sources(request, tmp_path_factory):
    revision = request.config.getoption("--cookie-storage-baseline-revision")
    if not revision:
        yield
        return
    archive = ROOT / "tests/.pytest_cache" / f"cookie-storage-baseline-{revision}.tar"
    payload = archive.read_bytes()
    assert hashlib.sha256(payload).hexdigest() == archive.with_suffix(".sha256").read_text().strip()
    exported = tmp_path_factory.mktemp("cookie-storage-baseline")
    with tarfile.open(fileobj=io.BytesIO(payload)) as source:
        assert source.pax_headers.get("comment", "").startswith(revision)
        source.extractall(exported, filter="data")
    saved = {name: module for name, module in sys.modules.items()
             if name == "mediadl" or name.startswith("mediadl.")}
    for name in saved:
        del sys.modules[name]
    package = exported / "src/mediadl"
    spec = importlib.util.spec_from_file_location("mediadl", package / "__init__.py",
                                               submodule_search_locations=[str(package)])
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
def api(cookie_sources, tmp_path, monkeypatch, qapp, qtbot):
    from mediadl.config import settings as config
    from mediadl.services import cookies
    from mediadl.services import settings_persistence as persistence
    from mediadl.ui.controllers import settings_controller as controller
    from mediadl.utils import paths, state_file

    directory = tmp_path / "data"
    directory.mkdir(mode=0o700)
    target, legacy = directory / "settings.json", directory / "cookies.txt"
    monkeypatch.setattr(paths, "app_data_dir", lambda: directory)
    monkeypatch.setattr(paths, "settings_path", lambda: target)
    monkeypatch.setattr(paths, "cookies_store_path", lambda: legacy)
    model = config.AppSettings()
    model.save(target)
    store = persistence.SettingsPersistence(model)
    service = cookies.CookieService(model)
    boot = SimpleNamespace(ffmpeg_path=None, ffprobe_path=None, ffmpeg_available=False,
                           ytdlp_version_text="test", warnings=())
    controls, releases, timers = [], [], []

    def control():
        options = {"settings_store": store} if "settings_store" in controller.SettingsController.__init__.__annotations__ else {}
        # Baseline has no injected cookie durability owner. Its real sync
        # implementation still runs, so failure maps to behavior, not TypeError.
        value = controller.SettingsController(model, service, boot, **options)
        controls.append(value)
        return value

    def gate():
        entered, release = threading.Event(), threading.Event()
        releases.append(release)
        return entered, release

    def source(name):
        value = tmp_path / f"user-{name}.txt"
        value.write_bytes(COOKIE + name.encode() + b"\n")
        return value

    def heartbeat():
        beats = []
        timer = QTimer()
        timer.setInterval(1)
        timer.timeout.connect(lambda: beats.append(threading.get_ident()))
        timer.start()
        timers.append(timer)
        return beats

    def idle(value):
        jobs = value._cookie_jobs
        return jobs.idle if hasattr(jobs, "idle") else jobs._active is None and jobs._pending is None

    def settled(value):
        return idle(value) and not getattr(value, "_cookie_cleanup_pending", False)

    def quit(value):
        getattr(value, "seal_shutdown", lambda: None)()
        value.shutdown()
        store.begin_shutdown()

    yield SimpleNamespace(config=config, cookies=cookies, persistence=persistence,
                          module=controller, paths=paths, state=state_file,
                          model=model, store=store, service=service, control=control,
                          source=source, gate=gate, heartbeat=heartbeat,
                          target=target, legacy=legacy, directory=directory,
                          gui=threading.get_ident(), idle=idle, settled=settled, quit=quit,
                          source_root=cookie_sources or ROOT)
    for release in releases:
        release.set()
    for timer in timers:
        timer.stop()
    for value in controls:
        getattr(value, "seal_shutdown", lambda: None)()
        value.shutdown()
    store.begin_shutdown()
    qtbot.waitUntil(lambda: store.drained, timeout=6000)
    for value in controls:
        qtbot.waitUntil(lambda value=value: bool(getattr(value, "drained", idle(value))), timeout=6000)


def durable_file(store):
    snapshot = getattr(store, "durable_snapshot", None)
    assert snapshot is not None, "actual published snapshot must precede committed(int)"
    return json.loads(snapshot.payload)["cookies"]["file"]


def persisted(api):
    return json.loads(api.state.read_text(api.target))


class ReadGate:
    def __init__(self, stream, pause):
        self.stream, self.pause = stream, pause

    def __enter__(self):
        self.stream.__enter__()
        return self

    def __exit__(self, *args):
        return self.stream.__exit__(*args)

    def read(self, *args):
        self.pause()
        return self.stream.read(*args)


def hold_cookie_io(api, monkeypatch, phase, selected):
    entered, release = api.gate()
    threads, timed_out = [], []

    def pause():
        if entered.is_set():
            return
        threads.append(threading.get_ident())
        entered.set()
        # The deadline only prevents the baseline GUI implementation from
        # hanging the runner. It never counts as operation completion.
        if not release.wait(2):
            timed_out.append(True)

    if phase == "read":
        native = Path.open

        def opening(path, *args, **kwargs):
            stream = native(path, *args, **kwargs)
            return ReadGate(stream, pause) if path == selected and args and args[0] == "rb" else stream

        monkeypatch.setattr(Path, "open", opening)
    elif phase == "fsync":
        descriptors = set()
        native_create, native_sync = api.cookies.tempfile.mkstemp, os.fsync

        def create(*args, **kwargs):
            descriptor, name = native_create(*args, **kwargs)
            if kwargs.get("prefix") == ".cookies-":
                descriptors.add(descriptor)
            return descriptor, name

        def sync(descriptor):
            if descriptor in descriptors:
                pause()
            return native_sync(descriptor)

        monkeypatch.setattr(api.cookies.tempfile, "mkstemp", create)
        monkeypatch.setattr(os, "fsync", sync)
    else:
        native = Path.replace

        def replace(path, target):
            if path.name.startswith(".cookies-"):
                pause()
            return native(path, target)

        monkeypatch.setattr(Path, "replace", replace)
    return entered, release, threads, timed_out


@pytest.mark.parametrize("phase", ["read", "fsync", "replace"])
def test_held_import_browser_disable_latest_file_and_quit_share_one_owner(api, qtbot, monkeypatch, phase):
    control = api.control()
    qtbot.waitUntil(lambda: api.settled(control), timeout=3000)
    first, latest = api.source("A"), api.source("C")
    notices = []
    control.notice.connect(lambda text, kind: notices.append((text, kind)))
    monkeypatch.setattr(api.cookies.CookieService, "check_browser",
                        lambda _self, _browser, **_kwargs: (True, "browser B"))
    entered, release, threads, timed_out = hold_cookie_io(api, monkeypatch, phase, first)
    beats = api.heartbeat()
    try:
        assert control.setCookieFile(str(first))
        qtbot.waitUntil(entered.is_set, timeout=3000)
        assert threads == [api.gui] or not timed_out
        assert threads != [api.gui], f"{phase} ran in GUI and prevented its release callback"
        qtbot.waitUntil(lambda: len(beats) >= 2, timeout=1000)
        assert not release.is_set() and not timed_out
        assert control.setCookieBrowser("firefox")
        assert control.forgetCookies()
        assert control.setCookieFile(str(latest))
        assert control._cookie_jobs._pending is not None
        assert api.model.cookies.file == "" and api.model.cookies.browser == ""
        assert not any(kind == "success" for _, kind in notices)
    finally:
        release.set()
    qtbot.waitUntil(lambda: bool(api.model.cookies.file), timeout=4000)
    selected = Path(api.model.cookies.file)
    qtbot.waitUntil(lambda: any(kind == "success" for _, kind in notices), timeout=4000)
    qtbot.waitUntil(lambda: api.settled(control), timeout=4000)
    assert selected != api.legacy and selected.read_bytes() == latest.read_bytes()
    assert durable_file(api.store) == str(selected)
    assert persisted(api)["cookies"]["file"] == str(selected)
    assert first.read_bytes() == COOKIE + b"A\n"
    assert latest.read_bytes() == COOKIE + b"C\n"
    assert not api.legacy.exists()
    assert set(api.directory.glob(".mda-cookie-*.txt")) == {selected}
    assert not list(api.directory.glob(".cookies-*"))
    assert [kind for _, kind in notices if kind == "success"] == ["success"]
    api.quit(control)
    qtbot.waitUntil(lambda: control.drained and api.store.drained, timeout=4000)
    before = api.store.revision
    assert not control.setCookieFile(str(first))
    assert not control.setCookieBrowser("chrome")
    assert not control.forgetCookies()
    control.shutdown()
    api.store.begin_shutdown()
    assert api.store.revision == before and selected.exists()


@pytest.mark.parametrize("failure", ["read", "validation", "size", "fsync", "replace"])
def test_sync_contract_preserves_working_copy_and_source_on_failure(api, tmp_path, monkeypatch, failure):
    first, broken = api.source("working"), api.source("replacement")
    assert api.service.set_file(first)[0]
    old_bytes = api.legacy.read_bytes()
    if failure == "validation":
        broken.write_bytes(b"shopping list")
    elif failure == "size":
        broken.write_bytes(COOKIE + b"x" * api.cookies.MAX_FILE_BYTES)
    original = broken.read_bytes()
    source_mode = stat.S_IMODE(broken.stat().st_mode)
    if failure == "read":
        native = Path.open

        def opening(path, *args, **kwargs):
            if path == broken:
                raise PermissionError("controlled read refusal")
            return native(path, *args, **kwargs)

        monkeypatch.setattr(Path, "open", opening)
    elif failure == "fsync":
        monkeypatch.setattr(os, "fsync", lambda _descriptor: (_ for _ in ()).throw(OSError("controlled fsync refusal")))
    elif failure == "replace":
        native = Path.replace

        def replace(path, target):
            if target == api.legacy:
                raise OSError("controlled replace refusal")
            return native(path, target)

        monkeypatch.setattr(Path, "replace", replace)
    ok, message = api.service.set_file(broken)
    assert not ok and message
    assert api.model.cookies.file == str(api.legacy)
    assert api.legacy.read_bytes() == old_bytes
    assert not list(api.directory.glob(".cookies-*"))
    if failure == "read":
        with native(broken, "rb") as stream:
            assert stream.read() == original
    else:
        assert broken.read_bytes() == original
    assert stat.S_IMODE(broken.stat().st_mode) == source_mode


@pytest.mark.skipif(os.name == "nt", reason="actual POSIX permissions")
def test_real_private_copy_is_0600_from_creation_and_uses_common_sync_async_helper(api, qtbot, monkeypatch):
    native = api.cookies.tempfile.mkstemp
    modes, helpers = [], []
    copy = getattr(api.cookies, "copy_cookie_file", None)
    assert copy is not None, "sync and async imports must use one validator/copier"

    def create(*args, **kwargs):
        descriptor, name = native(*args, **kwargs)
        if kwargs.get("prefix") == ".cookies-":
            modes.append(stat.S_IMODE(os.fstat(descriptor).st_mode))
        return descriptor, name

    def copying(*args, **kwargs):
        helpers.append(threading.get_ident())
        return copy(*args, **kwargs)

    monkeypatch.setattr(api.cookies.tempfile, "mkstemp", create)
    monkeypatch.setattr(api.cookies, "copy_cookie_file", copying)
    source = api.source("private")
    source.chmod(0o644)
    assert api.service.set_file(source)[0]
    control = api.control()
    assert control.setCookieFile(str(source))
    qtbot.waitUntil(lambda: api.model.cookies.file != str(api.legacy), timeout=3000)
    qtbot.waitUntil(lambda: api.settled(control) and api.store.saved, timeout=3000)
    assert modes == [0o600, 0o600]
    assert helpers[0] == api.gui and helpers[1] != api.gui
    assert stat.S_IMODE(Path(api.model.cookies.file).stat().st_mode) == 0o600
    assert stat.S_IMODE(source.stat().st_mode) == 0o644
    assert source.read_bytes() == COOKIE + b"private\n"


@pytest.mark.parametrize("final_failure", [False, True])
@pytest.mark.parametrize("held_phase", ["fsync", "replace"])
@pytest.mark.parametrize("selection", ["file", "forget"])
def test_settings_ack_names_actual_snapshot_and_never_retires_durable_file(api, qtbot, monkeypatch, final_failure, held_phase, selection):
    control = api.control()
    qtbot.waitUntil(lambda: api.settled(control), timeout=3000)
    entered, release = api.gate()
    native = api.state.replace
    publications, acks, notices = [], [], []
    control.notice.connect(lambda text, kind: notices.append((text, kind)))

    def replace(source, target):
        if Path(target) == api.target:
            publications.append(json.loads(Path(source).read_text(encoding="utf-8")))
            if len(publications) == 1 and held_phase == "replace":
                entered.set()
                assert release.wait(5)
            elif len(publications) > 1 and final_failure:
                raise OSError("controlled final settings publication refusal")
        return native(source, target)

    monkeypatch.setattr(api.state, "replace", replace)
    if held_phase == "fsync":
        descriptors = {}
        native_create, native_sync = api.cookies.tempfile.mkstemp, os.fsync

        def create(*args, **kwargs):
            descriptor, name = native_create(*args, **kwargs)
            descriptors[descriptor] = Path(name).name
            return descriptor, name

        def sync(descriptor):
            if descriptors.get(descriptor, "").startswith(".settings.json-") and not entered.is_set():
                entered.set()
                assert release.wait(5)
            return native_sync(descriptor)

        monkeypatch.setattr(api.cookies.tempfile, "mkstemp", create)
        monkeypatch.setattr(os, "fsync", sync)
    def acknowledged(revision):
        snapshot = getattr(api.store, "durable_snapshot", None)
        file = json.loads(snapshot.payload)["cookies"]["file"] if snapshot is not None else None
        acks.append((revision, file, threading.get_ident()))

    api.store.committed.connect(acknowledged)
    failures = []
    api.store.failed.connect(failures.append)
    try:
        assert control.setCookieFile(str(api.source("A")))
        qtbot.waitUntil(entered.is_set, timeout=3000)
        old = Path(api.model.cookies.file)
        snapshot_a = api.store._last_snapshot
        assert old.exists() and api.store.durable_revision == 0
        assert not any(kind == "success" for _, kind in notices)
        assert control.setCookieFile(str(api.source("C")))
        qtbot.waitUntil(lambda: api.model.cookies.file != str(old), timeout=3000)
        current = Path(api.model.cookies.file)
        if selection == "forget":
            assert control.forgetCookies()
        api.model.general.download_directory = "unrelated revision"
        final_revision = api.model.request_save()
        assert final_revision == (3 if selection == "file" else 4)
        assert old.exists() and current.exists()
    finally:
        release.set()
    qtbot.waitUntil(lambda: api.store._jobs.idle, timeout=5000)
    qtbot.waitUntil(lambda: api.settled(control), timeout=5000)
    assert acks[0] == (1, str(old), api.gui)
    assert len(publications) == 2
    if final_failure:
        assert failures == [final_revision] and api.store.durable_revision == 1
        assert durable_file(api.store) == str(old) and old.exists() and current.exists()
        assert persisted(api)["cookies"]["file"] == str(old)
        assert not any(kind == "success" for _, kind in notices)
    else:
        selected = str(current) if selection == "file" else ""
        assert acks == [(1, str(old), api.gui), (final_revision, selected, api.gui)]
        assert durable_file(api.store) == selected and not old.exists()
        assert current.exists() == (selection == "file")
        assert persisted(api)["cookies"]["file"] == selected
        assert any(kind == "success" for _, kind in notices)
        api.store._finished.emit(1, True, snapshot_a)
        qtbot.waitUntil(lambda: api.settled(control), timeout=3000)
        assert api.store.durable_revision == final_revision and durable_file(api.store) == selected
        assert current.exists() == (selection == "file") and not old.exists()
    api.quit(control)
    qtbot.waitUntil(lambda: control.drained and api.store.drained, timeout=5000)
    if final_failure and selection == "forget":
        assert old.exists(), "failed settings publication deleted the real durable source"
        assert not current.exists(), "terminal cleanup kept a non-current file that can no longer publish"


def test_disable_waits_for_settings_and_real_unlink_ack_while_latest_import_queues(api, qtbot, monkeypatch):
    first = api.source("loaded")
    assert api.service.set_file(first)[0]
    qtbot.waitUntil(lambda: api.store.saved, timeout=3000)
    control = api.control()
    qtbot.waitUntil(lambda: api.settled(control), timeout=3000)
    ordinary = api.directory / "personal.txt"
    ordinary.write_bytes(b"user owned")
    native = Path.unlink
    entered, release = api.gate()
    threads, notices = [], []

    def unlink(path, *args, **kwargs):
        if path == api.legacy and not entered.is_set():
            threads.append(threading.get_ident())
            entered.set()
            assert release.wait(5)
        return native(path, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", unlink)
    control.notice.connect(lambda text, kind: notices.append((text, kind)))
    beats = api.heartbeat()
    try:
        assert control.forgetCookies()
        qtbot.waitUntil(entered.is_set, timeout=3000)
        qtbot.waitUntil(lambda: len(beats) >= 2, timeout=1000)
        assert threads != [api.gui] and api.legacy.exists()
        assert not any(kind == "success" for _, kind in notices)
        assert control.setCookieFile(str(api.source("C")))
        assert control._cookie_jobs._pending is not None
    finally:
        release.set()
    qtbot.waitUntil(lambda: bool(api.model.cookies.file), timeout=3000)
    qtbot.waitUntil(lambda: api.settled(control) and api.store.saved, timeout=4000)
    current = Path(api.model.cookies.file)
    assert current.read_bytes() == COOKIE + b"C\n" and current != api.legacy
    assert durable_file(api.store) == str(current) and not api.legacy.exists()
    assert ordinary.read_bytes() == b"user owned" and first.read_bytes() == COOKIE + b"loaded\n"
    assert [text for text, kind in notices if kind == "success"] == ["Файл cookies принят"]


def test_pending_settings_burst_bounds_files_and_latest_job_then_cleans_all_obligations(api, qtbot, monkeypatch):
    control = api.control()
    qtbot.waitUntil(lambda: api.settled(control), timeout=3000)
    entered, release = api.gate()
    native = api.state.replace

    def replace(source, target):
        if Path(target) == api.target and not entered.is_set():
            entered.set()
            assert release.wait(10)
        return native(source, target)

    monkeypatch.setattr(api.state, "replace", replace)
    created, previous = [], ""
    try:
        for index in range(32):
            assert control.setCookieFile(str(api.source(str(index))))
            qtbot.waitUntil(lambda previous=previous: api.model.cookies.file != previous, timeout=3000)
            previous = api.model.cookies.file
            created.append(Path(previous))
            assert len(control._cookie_waiting_files) <= 32
            assert len(control._cookie_retired) <= 64
            assert len(control.findChildren(QObject)) < 20
        assert entered.is_set() and api.store._jobs._active is not None
        assert api.store._jobs._pending is not None
        assert len(set(created)) == 32 and all(path.exists() for path in created)
        assert not control.setCookieFile(str(api.source("rejected")))
        assert len(control._cookie_waiting_files) == 32
    finally:
        release.set()
    qtbot.waitUntil(lambda: api.store.saved and api.settled(control), timeout=5000)
    assert durable_file(api.store) == str(created[-1])
    assert set(api.directory.glob(".mda-cookie-*.txt")) == {created[-1]}
    assert not control._cookie_waiting_files and len(control._cookie_retired) <= 1


def test_cleanup_is_bounded_and_only_deletes_exact_own_names(api, monkeypatch):
    clean = getattr(api.cookies, "clean_cookie_files", None)
    assert clean is not None, "async owner needs bounded, explicitly owned retirement"
    keep = api.directory / (".mda-cookie-" + "a" * 32 + ".txt")
    own = api.directory / (".mda-cookie-" + "b" * 32 + ".txt")
    foreign = api.directory / ".mda-cookie-not-a-cookie.txt"
    outside = api.directory.parent / (".mda-cookie-" + "c" * 32 + ".txt")
    for path in (keep, own, foreign, outside, api.legacy):
        path.write_bytes(b"preserve unless owned retired")
    native = os.scandir
    scanned = []

    class Entries:
        def __enter__(self):
            self.iterator = native(api.directory)
            return self

        def __exit__(self, *_args):
            self.iterator.close()

        def __iter__(self):
            for entry in self.iterator:
                scanned.append(entry.name)
                yield entry

    for index in range(90):
        (api.directory / f"unrelated-{index}").write_bytes(b"x")
    monkeypatch.setattr(os, "scandir", lambda _folder: Entries())
    removed, failed = clean(api.legacy, (own, foreign, outside), frozenset({keep, api.legacy}))
    assert len(scanned) == 64 and failed == ()
    assert own in removed and not own.exists()
    assert all(path.exists() for path in (keep, foreign, outside, api.legacy))
    assert len(list(api.directory.glob("unrelated-*"))) == 90


def test_queued_import_reply_before_quit_cannot_adopt_or_delete_loaded_durable_source(api, qtbot, monkeypatch):
    assert api.service.set_file(api.source("loaded"))[0]
    qtbot.waitUntil(lambda: api.store.saved, timeout=3000)
    control = api.control()
    qtbot.waitUntil(lambda: api.settled(control), timeout=3000)
    notices = []
    control.notice.connect(lambda *args: notices.append(args))
    entered, _release = api.gate()
    native = api.cookies.copy_cookie_file if hasattr(api.cookies, "copy_cookie_file") else None
    assert native is not None, "import completion must be queued from an owned worker"

    def copy(*args, **kwargs):
        result = native(*args, **kwargs)
        entered.set()
        return result

    monkeypatch.setattr(api.cookies, "copy_cookie_file", copy)
    assert control.setCookieFile(str(api.source("unadopted")))
    assert entered.wait(3)
    assert control._cookie_jobs._pool.waitForDone(3000)
    assert api.model.cookies.file == str(api.legacy), "worker changed the GUI model before queued ACK"
    unadopted = set(api.directory.glob(".mda-cookie-*.txt"))
    assert len(unadopted) == 1
    api.quit(control)
    control.shutdown()
    assert not control.drained
    qtbot.waitUntil(lambda: control.drained and api.store.drained, timeout=5000)
    assert notices == [] and api.model.cookies.file == str(api.legacy)
    assert api.legacy.read_bytes() == COOKIE + b"loaded\n"
    assert not any(path.exists() for path in unadopted)
    assert durable_file(api.store) == str(api.legacy)


def test_seal_phase_has_no_reentrant_admission_before_peer_flags_close(api, qtbot, monkeypatch):
    control = api.control()
    qtbot.waitUntil(lambda: api.settled(control), timeout=3000)
    first = api.source("held")
    entered, release, threads, timed_out = hold_cookie_io(api, monkeypatch, "read", first)
    peer = SimpleNamespace(closing=False, accepted=[])
    callbacks = []

    def callback():
        callbacks.append(True)
        if not peer.closing:
            peer.accepted.append("new work during common seal")

    try:
        assert control.setCookieFile(str(first))
        qtbot.waitUntil(entered.is_set, timeout=3000)
        assert threads != [api.gui] and not timed_out
        assert control.cookieChecking
        control.cookieAnswerChanged.connect(callback)
        getattr(control, "seal_shutdown", lambda: pytest.fail("baseline has no admission seal"))()
        peer.closing = True
        control.shutdown()
        api.store.begin_shutdown()
        assert not callbacks and not peer.accepted, "seal emitted before the remaining owners closed admission"
    finally:
        release.set()
    qtbot.waitUntil(lambda: control.drained and api.store.drained, timeout=5000)


@pytest.mark.parametrize("signal,action", [("cookieAnswerChanged", "file"), ("settingsChanged", "forget"),
                                           ("notice", "browser"), ("cookieAnswerChanged", "quit")])
def test_reentrant_import_handlers_keep_newest_source_and_suppress_obsolete_success(api, qtbot, monkeypatch, signal, action):
    control = api.control()
    qtbot.waitUntil(lambda: api.settled(control), timeout=3000)
    first, latest = api.source("A"), api.source("C")
    monkeypatch.setattr(api.cookies.CookieService, "check_browser", lambda _self, _browser, **_kw: (True, "browser current"))
    invoked, notices = [], []

    def callback(*args):
        if invoked:
            return
        # Reenter at adoption, rather than at the initial busy label.
        if signal == "cookieAnswerChanged" and control.cookieAnswer != "Сохраняю выбор cookies…":
            return
        if signal == "notice" and args[1] != "success":
            return
        invoked.append(True)
        if action == "file":
            assert control.setCookieFile(str(latest))
        elif action == "forget":
            assert control.forgetCookies()
        elif action == "browser":
            assert control.setCookieBrowser("firefox")
        else:
            api.quit(control)

    getattr(control, signal).connect(callback)
    control.notice.connect(lambda text, kind: notices.append((text, kind)))
    assert control.setCookieFile(str(first))
    qtbot.waitUntil(lambda: bool(invoked), timeout=4000)
    qtbot.waitUntil(lambda: api.settled(control) and api.store._jobs.idle, timeout=5000)
    if action == "file":
        assert Path(api.model.cookies.file).read_bytes() == latest.read_bytes()
        assert [text for text, kind in notices if kind == "success"] == ["Файл cookies принят"]
    elif action == "forget":
        assert api.model.cookies.file == "" and api.model.cookies.browser == ""
        assert not list(api.directory.glob(".mda-cookie-*.txt"))
        assert not any(text == "Файл cookies принят" for text, _ in notices)
    elif action == "browser":
        assert api.model.cookies.browser == "firefox" and api.model.cookies.file == ""
        assert control.cookieAnswer == "browser current"
    else:
        qtbot.waitUntil(lambda: control.drained and api.store.drained, timeout=5000)
        assert notices == []
    assert first.read_bytes() == COOKIE + b"A\n"


def test_browser_worker_uses_captured_settings_and_cancellation_callback(api, qtbot, monkeypatch):
    control = api.control()
    qtbot.waitUntil(lambda: api.settled(control), timeout=3000)
    entered, release = api.gate()
    native = api.cookies.CookieService.check_browser
    snapshots, workers, cancelled = [], [], []

    def check(service, browser, **kwargs):
        workers.append(threading.get_ident())
        entered.set()
        assert release.wait(5)
        return native(service, browser, **kwargs)

    def arguments(settings):
        snapshots.append((settings.network.force_ipv4, settings.cookies.browser))
        return []

    def run(arguments, **kwargs):
        cancelled.append(kwargs["cancelled"])
        jar = Path(arguments[arguments.index("--cookies") + 1])
        jar.write_bytes(COOKIE + b"browser\n")
        return api.cookies.ytdlp_cli.Finished(1, "", "local peer refused")

    monkeypatch.setattr(api.cookies.CookieService, "check_browser", check)
    monkeypatch.setattr(api.cookies, "browser_home", lambda _name: api.directory)
    monkeypatch.setattr(api.cookies.ytdlp_cli, "base_arguments", arguments)
    monkeypatch.setattr(api.cookies.ytdlp_cli, "run", run)
    api.model.network.force_ipv4 = True
    try:
        assert control.setCookieBrowser("firefox")
        qtbot.waitUntil(entered.is_set, timeout=3000)
        api.model.network.force_ipv4 = False
        api.model.cookies.browser = "chrome"
        assert control.forgetCookies()
    finally:
        release.set()
    qtbot.waitUntil(lambda: api.settled(control), timeout=4000)
    assert snapshots == [(True, "firefox")]
    assert workers != [api.gui] and len(cancelled) == 1 and callable(cancelled[0])
    assert cancelled[0]()


def test_held_file_stat_is_off_gui_and_stale_result_cannot_override_disable_or_quit(api, qtbot, monkeypatch):
    assert api.service.set_file(api.source("loaded"))[0]
    qtbot.waitUntil(lambda: api.store.saved, timeout=3000)
    control = api.control()
    qtbot.waitUntil(lambda: api.settled(control), timeout=3000)
    entered, release = api.gate()
    native = Path.is_file
    threads, timed_out, notices = [], [], []

    def is_file(path):
        if path == api.legacy and not entered.is_set():
            threads.append(threading.get_ident())
            entered.set()
            if not release.wait(2):
                timed_out.append(True)
        return native(path)

    monkeypatch.setattr(Path, "is_file", is_file)
    control.notice.connect(lambda *args: notices.append(args))
    beats = api.heartbeat()
    try:
        control.checkCookies()
        qtbot.waitUntil(entered.is_set, timeout=3000)
        assert threads != [api.gui] and not timed_out, "file stat blocked GUI"
        qtbot.waitUntil(lambda: len(beats) >= 2, timeout=1000)
        assert control.forgetCookies()
        api.quit(control)
        assert not control.drained
    finally:
        release.set()
    qtbot.waitUntil(lambda: control.drained and api.store.drained, timeout=5000)
    assert api.model.cookies.file == "" and durable_file(api.store) == ""
    assert not api.legacy.exists() and notices == []
    assert "на месте" not in control.cookieAnswer


def test_cancelled_browser_checker_releases_actual_owned_child_before_drain(api, qtbot, monkeypatch):
    import psutil

    cli = api.cookies.ytdlp_cli
    control = api.control()
    qtbot.waitUntil(lambda: api.settled(control), timeout=3000)
    children, released, notices = [], [], []
    native_spawn, native_release = cli.processes.popen_owned, cli.processes.release_owned

    def spawn(_command, **kwargs):
        child = native_spawn([sys.executable, "-c", "import threading; threading.Event().wait(60)"], **kwargs)
        children.append(child)
        return child

    def release(child):
        released.append(child.pid)
        return native_release(child)

    monkeypatch.setattr(cli, "binary", lambda: Path(sys.executable))
    monkeypatch.setattr(api.cookies, "browser_home", lambda _browser: api.directory)
    monkeypatch.setattr(cli.processes, "popen_owned", spawn)
    monkeypatch.setattr(cli.processes, "release_owned", release)
    control.notice.connect(lambda *args: notices.append(args))
    beats = api.heartbeat()
    try:
        assert control.setCookieBrowser("firefox")
        qtbot.waitUntil(lambda: len(children) == 1, timeout=3000)
        qtbot.waitUntil(lambda: len(beats) >= 2, timeout=1000)
        assert children[0].poll() is None
        assert control.forgetCookies()
        api.quit(control)
        qtbot.waitUntil(lambda: control.drained and api.store.drained, timeout=5000)
        assert children[0].returncode is not None and not psutil.pid_exists(children[0].pid)
        assert released == [children[0].pid] and notices == []
    finally:
        for child in children:
            if child.poll() is None:
                cli.processes.stop_tree(child)
            child.communicate(timeout=3)


def test_shutdown_requires_terminal_cleanup_ack_and_physical_cookie_worker_exit(api, qtbot, monkeypatch):
    from mediadl.services import background_jobs

    assert api.service.set_file(api.source("loaded"))[0]
    qtbot.waitUntil(lambda: api.store.saved, timeout=3000)
    control = api.control()
    qtbot.waitUntil(lambda: api.settled(control), timeout=3000)
    cleanup = getattr(api.cookies, "clean_cookie_files", None)
    assert cleanup is not None, "shutdown requires an explicit terminal cleanup obligation"
    orphan = api.directory / (".mda-cookie-" + "f" * 32 + ".txt")
    orphan.write_bytes(b"orphan")
    entered, release = api.gate()
    native = background_jobs._LatestTask.run

    def run(task):
        native(task)
        if task.owner is control._cookie_jobs:
            entered.set()
            assert release.wait(5)

    monkeypatch.setattr(background_jobs._LatestTask, "run", run)
    beats = api.heartbeat()
    try:
        api.quit(control)
        qtbot.waitUntil(entered.is_set, timeout=3000)
        qtbot.waitUntil(lambda: control._cookie_jobs._active is None, timeout=3000)
        qtbot.waitUntil(lambda: len(beats) >= 2, timeout=1000)
        assert not orphan.exists() and api.legacy.exists()
        assert not control.drained, "queued terminal completion is not physical worker exit"
        assert not control._cookie_cleanup_pending
        assert not control._cookie_jobs._pool.waitForDone(0)
        assert not control.setCookieFile(str(api.source("forbidden")))
    finally:
        release.set()
    qtbot.waitUntil(lambda: control.drained and api.store.drained, timeout=5000)
    assert control._cookie_jobs.idle and not control.cookieCleanupFailed


def test_failed_retirement_accumulates_bounded_obligations_and_quit_reports_physical_drain(api, qtbot, monkeypatch):
    control = api.control()
    qtbot.waitUntil(lambda: api.settled(control), timeout=3000)
    assert hasattr(control, "_cookie_retired"), "retirement obligations must survive latest-wins coalescing"
    native = Path.unlink

    def unlink(path, *args, **kwargs):
        if path.name.startswith(".mda-cookie-"):
            raise PermissionError("controlled retirement refusal")
        return native(path, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", unlink)
    previous, imported = "", []
    for index in range(65):
        assert control.setCookieFile(str(api.source(f"bound-{index}")))
        qtbot.waitUntil(lambda previous=previous: api.model.cookies.file != previous, timeout=3000)
        previous = api.model.cookies.file
        imported.append(Path(previous))
        qtbot.waitUntil(lambda: api.store.saved and api.settled(control), timeout=3000)
        assert len(control._cookie_retired) <= 64
    assert len(control._cookie_retired) == 64 and control.cookieCleanupFailed
    assert not control.setCookieFile(str(api.source("over-bound")))
    assert all(path.exists() for path in imported)
    api.quit(control)
    qtbot.waitUntil(lambda: control.drained and api.store.drained, timeout=5000)
    assert control.cookieCleanupFailed and durable_file(api.store) == str(imported[-1])
    assert imported[-1].exists()


def test_qml_import_does_not_inspect_previous_file_after_acceptance(api):
    qml = (api.source_root / "src/mediadl/ui/qml/pages/SettingsPage.qml").read_text(encoding="utf-8")
    handler = qml[qml.index("id: cookieFileDialog"):]
    handler = handler[:handler.index("\n    FileDialog")]
    assert "setCookieFile" in handler
    accepted = handler[handler.index("setCookieFile"):handler.index("setCookieFile") + 220]
    assert "checkCookies()" not in accepted, "accepted import is async; the old source cannot be checked immediately"
