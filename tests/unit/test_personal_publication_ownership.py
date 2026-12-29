"""Accepted uploads retain their files through native publication and retirement.

Six real Queue/Publisher/Watch journeys. Only HTTP, slow filesystem calls and
the OS command launched by FFprobe are controlled. Qt signals and pool exits
are not replaced with synchronous fake completions.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import sys
import tarfile
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from tests.unit.isolated_child import run_isolated_child
from tests.unit.test_local_copy_cache_ownership import Lab as CacheLab

ROOT = Path(__file__).resolve().parents[2]
EVIDENCE = ROOT / "Windows/work/personal-publication-evidence"
REVISION = "f49129ea369be0bbffe3dc5783944b4750b56267"
CASES = ("publication", "cancel_late", "room_churn", "foreign_fault", "native_probe", "digest_retry")


def publish_prepared(controller, source, url, title, *, ours=False):
    """Existing controller tests enter through a real accepted HTTP reply.

The prepared media is the fixture; Queue, Publisher, storage, cached ACK and
physical retirement use production code. A public completion is never forged.
"""
    from PySide6.QtCore import QCoreApplication

    from tests.qt_http_reply import BufferedReply

    queue = controller._uploads
    assert queue._publisher is None and getattr(queue, "_retiring", None) is None
    queue._active = "owned-publication-fixture"
    queue._copy_scope = controller._copy_scope
    publisher = queue._new_publisher()
    queue._publisher = publisher
    publisher._prepared, publisher._temporary = source, ours
    publisher._prepared_size = publisher._upload_size = source.stat().st_size
    publisher._upload_started = time.monotonic()
    reply = BufferedReply(payload=json.dumps({"url": url, "title": title}).encode())
    publisher._track_reply(reply, publisher._piece_finished, uploading=True)
    reply.finished.emit()
    deadline = time.monotonic() + 6
    while (queue._publisher is not None or getattr(queue, "_retiring", None) is not None
           ) and time.monotonic() < deadline:
        QCoreApplication.processEvents()
        time.sleep(.003)
    assert queue._publisher is None and getattr(queue, "_retiring", None) is None


@pytest.fixture(scope="module")
def personal_sources(request, tmp_path_factory):
    revision = request.config.getoption("--media-baseline-revision")
    if not revision:
        return ROOT
    assert revision == REVISION
    archive = EVIDENCE / "baseline-f49129e.tar"
    assert hashlib.sha256(archive.read_bytes()).hexdigest() == archive.with_suffix(".sha256").read_text().strip()
    target = tmp_path_factory.mktemp("personal-publication-immutable")
    with tarfile.open(archive) as saved:
        assert saved.pax_headers["comment"] == REVISION
        saved.extractall(target, filter="data")
    shutil.copyfile(__file__, target / "tests/unit" / Path(__file__).name)
    return target


@pytest.mark.parametrize("case", CASES)
def test_accepted_personal_video_keeps_its_physical_owner(
    case, personal_sources, request, tmp_path, monkeypatch, settings,
):
    if os.environ.get("MDA_PERSONAL_OWNER_CHILD") != case:
        run_isolated_child(
            personal_sources / "tests/unit" / Path(__file__).name, request.node.name,
            tmp_path, timeout=40, env={**os.environ, "MDA_PERSONAL_OWNER_CHILD": case},
            pytest_args=("-c", str(personal_sources / "pyproject.toml")), cwd=personal_sources,
        )
        return
    from PySide6.QtGui import QGuiApplication

    import mediadl
    from mediadl.media import ffprobe_service
    from mediadl.ui.controllers import watch_controller
    from mediadl.watch import local_copy, personal_video, upload_queue

    gui = QGuiApplication.instance() or QGuiApplication(["personal-ownership-test"])
    assert Path(mediadl.__file__).resolve() == ROOT / "src/mediadl/__init__.py"
    modules = (personal_video, upload_queue, local_copy, watch_controller, ffprobe_service)
    for module in modules:
        assert Path(module.__file__).resolve().is_relative_to(ROOT / "src")
    print("PERSONAL_SOURCES", json.dumps({"root": str(ROOT), "cwd": str(Path.cwd()),
          **{module.__name__: hashlib.sha256(Path(module.__file__).read_bytes()).hexdigest()
             for module in modules}}), flush=True)
    lab = Lab(tmp_path, monkeypatch, settings)
    assert lab.app is gui
    try:
        globals()["_" + case](lab, monkeypatch)
        print("PERSONAL_RESULT", json.dumps({"case": case, "io": lab.io,
              "violations": lab.violations}), flush=True)
    finally:
        lab.cleanup()
    assert not lab.violations, "\n".join(lab.violations)


class Lab(CacheLab):
    def __init__(self, root, monkeypatch, settings):
        from PySide6.QtCore import QThreadPool

        from mediadl.app.application import Application
        from mediadl.services.cookies import CookieService
        from mediadl.ui.controllers import playback_controller, watch_controller
        from mediadl.watch import personal_video
        from tests.unit.room_client_state import joined_room, transport_ready

        super().__init__(root, monkeypatch, settings)
        self.personal = personal_video
        self.publishers, self.pools, self.children, self.escape_files = [], [], [], []
        self.timers, self.requests, self.published, self.sent_sources = [], [], [], []
        self.epilogue_entered, self.epilogue_release = self.gate()
        self.armed_threads, self.armed_types = set(), set()
        self.physical_exited = threading.Event()
        for name in ("_PrepareWorker", "_DigestWorker", "_StorageWorker"):
            worker_type = getattr(personal_video, name, None)
            if worker_type is None:
                continue
            original = worker_type.run

            def run(worker, original=original):
                try:
                    original(worker)
                finally:
                    thread = threading.get_ident()
                    if (thread in self.armed_threads or type(worker).__name__ in self.armed_types
                            ) and not self.epilogue_entered.is_set():
                        self.held("native runnable epilogue", self.epilogue_entered, self.epilogue_release)
                        self.physical_exited.set()

            monkeypatch.setattr(worker_type, "run", run)
        monkeypatch.setattr(watch_controller.ServerLoad, "check", lambda *_args, **_kwargs: None)
        monkeypatch.setattr(playback_controller.PlaybackController, "_install_hotkeys", lambda _self: None)
        self.watch = watch_controller.WatchController(
            settings, CookieService(settings), SimpleNamespace(ffmpeg_path=None, ffprobe_path=Path(sys.executable)),
        )
        self.owners.append(self.watch._copy)
        self.queue, self.room = self.watch._uploads, self.watch._room
        transport_ready(self.room)
        joined_room(self.room)
        self.room._server_url = "wss://personal.example.invalid/ws"
        self.room._upload_token = "owned-test-token"
        self.room._peer_id = "owner"
        self.room._send = lambda _frame: True
        self.room._queue = []
        self.queue.published.connect(lambda *args: self.published.append(args))
        factory = self.queue._new_publisher

        def create():
            publisher = factory()
            self.record(publisher)
            return publisher

        monkeypatch.setattr(self.queue, "_new_publisher", create)
        self.application = Application()
        self.application._app = self.app
        self.application._controllers["watch"] = self.watch
        self.global_pool = QThreadPool.globalInstance()

    def record(self, publisher):
        from PySide6.QtNetwork import QNetworkAccessManager

        from tests.qt_http_reply import BufferedReply

        lab = self

        class Transport(QNetworkAccessManager):
            def get(self, request):
                reply = BufferedReply()
                reply.setParent(self)
                lab.requests.append((request.url().toString(), reply))
                return reply

            def post(self, request, _data):
                return self.get(request)

            def sendCustomRequest(self, request, _verb, _data=None):
                return self.get(request)

        publisher._manager = Transport(publisher)
        self.publishers.append(publisher)
        if publisher._pool not in self.pools:
            self.pools.append(publisher._pool)
        return publisher

    def seed(self, name="A", *, ours=True):
        from mediadl.services import cleanup
        from mediadl.utils import paths
        from mediadl.watch import protocol

        original = self.root.parent / f"user-{name}.mp4"
        original.write_bytes((name + " person's original bytes").encode())
        source = original
        if ours:
            folder = paths.temp_root() / cleanup.own_name("watch-upload-")
            folder.mkdir(parents=True)
            source = folder / f"prepared-{name}.mp4"
            source.write_bytes((name + " prepared accepted bytes").encode())
        item = {"id": name, "owner": "owner", "mine": True, "state": protocol.ITEM_READY,
                "kind": protocol.ITEM_PERSONAL, "title": name}
        self.room._queue.append(item)
        self.queue._files[name] = original
        self.queue._active = name
        self.queue._phase = "upload"
        publisher = self.queue._new_publisher()
        self.queue._publisher = publisher
        self.queue._copy_scope = self.watch._copy_scope
        publisher._prepared = source
        publisher._prepared_size = source.stat().st_size
        publisher._temporary = ours
        publisher._upload_item = name
        publisher._upload_size = source.stat().st_size
        publisher._upload_started = time.monotonic()
        publisher.sent.connect(lambda *_args: self.sent_sources.append(source.exists()))
        return publisher, source, original

    def accept(self, publisher, name="A"):
        from tests.qt_http_reply import BufferedReply

        reply = BufferedReply(payload=json.dumps({"url": self.url(name), "title": name}).encode())
        publisher._track_reply(reply, publisher._piece_finished, uploading=True)
        reply.finished.emit()

    @staticmethod
    def url(name):
        return "https://personal.example.invalid/video/" + name

    def pending(self, name="B"):
        from mediadl.watch import protocol

        file = self.root.parent / f"next-{name}.mp4"
        file.write_bytes(b"next original")
        self.queue._files[name] = file
        self.room._queue.append({"id": name, "owner": "owner", "mine": True, "state": protocol.ITEM_WAITING,
                                 "kind": protocol.ITEM_PERSONAL, "title": name})
        self.queue._start_next()

    def move_gate(self, monkeypatch, source):
        entered, release = self.gate()
        original = self.local.shutil.move
        destinations = []

        def move(src, dst, *args, **kwargs):
            if Path(src) == source:
                self.held("accepted prepared move", entered, release)
                result = original(src, dst, *args, **kwargs)
                destinations.append(Path(dst).parent)
                self.armed_threads.add(threading.get_ident())
                return result
            return original(src, dst, *args, **kwargs)

        monkeypatch.setattr(self.local.shutil, "move", move)
        return entered, release, destinations

    def timer(self, milliseconds, callback):
        from PySide6.QtCore import QTimer

        timer = QTimer()
        timer.setSingleShot(True)
        timer.timeout.connect(callback)
        timer.start(milliseconds)
        self.timers.append(timer)

    def settle(self):
        self.wait(lambda: all(pool.waitForDone(0) for pool in self.pools))
        self.wait(lambda: self.queue._publisher is None and getattr(self.queue, "_retiring", None) is None)

    def cleanup(self):
        from shiboken6 import isValid

        for release in self.gates:
            release.set()
        for path in self.escape_files:
            path.touch()
        for child in self.children:
            if child.poll() is None:
                child.kill()
        for publisher in self.publishers:
            if isValid(publisher):
                publisher.cancel()
        self.watch.shutdown()
        self.wait(lambda: all(not isValid(pool) or pool.waitForDone(0) for pool in self.pools), seconds=8)
        self.wait(lambda: self.watch.drained, seconds=8)
        for child in self.children:
            child.wait(3)
        for timer in self.timers:
            timer.stop()
        super().cleanup()
        print("PERSONAL_CLEANUP", json.dumps({"children": 0, "pools": 0, "leases": 0}), flush=True)


def _publication(lab, monkeypatch):
    publisher, source, _original = lab.seed()
    entered, release, destinations = lab.move_gate(monkeypatch, source)
    lab.accept(publisher)
    lab.wait(entered.is_set)
    assert all(thread != lab.gui for _label, thread in lab.io), "accepted prepared move blocked the Qt GUI"
    lab.turns()
    lab.check(source.exists(), "accepted publisher lost prepared input before held publication finished")
    lab.check(lab.sent_sources == [True], "a later sent listener lost the prepared source")
    lab.check(not lab.published, "public cache completion preceded worker result ACK")
    lab.pending()
    lab.check(len(lab.publishers) == 1, "next upload entered while previous publication owned its source")
    release.set()
    lab.wait(lab.epilogue_entered.is_set)
    lab.turns()
    lab.check(not getattr(publisher, "drained", True), "logical result bypassed native pool physical exit")
    if destinations:
        lab.check(not lab.local._evict_copy(destinations[0]), "queued publication result lost its target lease")
    lab.check(len(lab.publishers) == 1, "queued ACK admitted another publisher before physical exit")
    lab.epilogue_release.set()
    lab.wait(lambda: len(lab.publishers) == 2)
    found = lab.local.find_copy(lab.url("A"))
    lab.check(found is not None and found.file.read_bytes() == b"A prepared accepted bytes",
              "accepted upload did not produce a usable local cache copy")
    lab.check(len(lab.published) == 1, "accepted upload was published more than once")
    lab.check(not lab.publishers[-1]._native_timer.isActive(), "native retirement timer ran during plain HTTP wait")
    lab.check(all(thread != lab.gui for _label, thread in lab.io), "cache publication ran in Qt GUI")


def _cancel_late(lab, monkeypatch):
    publisher, source, _original = lab.seed()
    entered, release, destinations = lab.move_gate(monkeypatch, source)
    lab.accept(publisher)
    lab.wait(entered.is_set)
    release.set()
    # Do not pump Qt: the real result is now queued, with its native run held.
    late = lab.epilogue_entered.wait(0.8)
    lab.check(late, "publication had no owned native result/physical-exit boundary")
    lab.queue.cancel_all()
    lab.queue.cancel_all()
    lab.pending("B")
    lab.turns()
    lab.check(not lab.published, "cancelled result reached the current room")
    lab.check(len(lab.publishers) == 1, "cancel_all dropped the retiring native owner")
    if destinations:
        lab.check(not lab.local._evict_copy(destinations[0]), "cancelled queued result was not pinned until ACK")
    lab.epilogue_release.set()
    lab.wait(lambda: len(lab.publishers) == 2)
    lab.check(lab.local.find_copy(lab.url("A")) is None, "stale accepted result was not exactly cleaned")
    lab.check(all(thread != lab.gui for _label, thread in lab.io), "late cancellation hid GUI file publication")


def _room_churn(lab, monkeypatch):
    publisher, source, _original = lab.seed()
    entered, release, _destinations = lab.move_gate(monkeypatch, source)
    lab.accept(publisher)
    lab.wait(entered.is_set)
    assert all(thread != lab.gui for _label, thread in lab.io), "old-room prepared move blocked the Qt GUI"
    lab.watch._stop_session()
    lab.pending("B")
    lab.local.trim_cache()
    lab.turns()
    lab.check(source.exists(), "room leave deleted the input of an active cache move")
    lab.check(len(lab.publishers) == 1, "new-room native work passed an old-room publication")
    release.set()
    lab.wait(lab.epilogue_entered.is_set)
    lab.turns()
    lab.check(not lab.published, "old-room completion changed new-room UI")
    lab.epilogue_release.set()
    lab.wait(lambda: len(lab.publishers) == 2)
    lab.check(lab.local.find_copy(lab.url("A")) is None, "late old-room publication survived its retired scope")
    lab.check(lab.queue.active_id == "B", "old-room terminal ACK cleared the new active item")
    lab.check(all(thread != lab.gui for _label, thread in lab.io), "room publication blocked GUI heartbeat")


def _foreign_fault(lab, monkeypatch):
    publisher, source, original = lab.seed(ours=False)
    entered, release = lab.gate()
    remember = lab.local.remember_copy

    def fault(folder, file, url, title, **kwargs):
        if url == lab.url("A"):
            lab.held("foreign-file mark failure", entered, release)
            remember(folder, file, url, title, **kwargs)
            raise OSError("controlled publication mark refusal")
        return remember(folder, file, url, title, **kwargs)

    monkeypatch.setattr(lab.local, "remember_copy", fault)
    lab.accept(publisher)
    lab.wait(entered.is_set)
    lab.turns()
    lab.check(not lab.published, "cache failure was reported before worker ACK")
    lab.check(source.exists(), "cache publication removed an ours=False source")
    release.set()
    lab.settle()
    lab.check(original.read_bytes() == b"A person's original bytes", "failed cache publication changed user bytes")
    lab.check(lab.local.find_copy(lab.url("A")) is None, "failed mark left a visible orphan copy")
    lab.check(len(lab.published) == 1 and lab.published[0][-1] is False,
              "accepted server upload was lost/retried after optional cache failure")
    lab.check(not lab.requests, "optional cache failure resent an accepted server upload")
    lab.check(all(thread != lab.gui for _label, thread in lab.io), "failure cleanup used GUI filesystem I/O")
    _standalone_sent_cancel(lab, monkeypatch)


def _standalone_sent_cancel(lab, monkeypatch):
    from mediadl.services import cleanup
    from mediadl.utils import paths

    folder = paths.temp_root() / cleanup.own_name("watch-upload-")
    folder.mkdir(parents=True)
    source = folder / "standalone.mp4"
    source.write_bytes(b"standalone accepted bytes")
    publisher = lab.record(lab.personal.PersonalVideoPublisher(None, None))
    publisher._prepared, publisher._temporary = source, True
    entered, release = lab.gate()
    remove = lab.personal.shutil.rmtree
    seen = []

    def cleanup_source(path, *args, **kwargs):
        if Path(path) == folder and not entered.is_set():
            lab.held("standalone cleanup after all sent listeners", entered, release)
            result = remove(path, *args, **kwargs)
            lab.armed_threads.add(threading.get_ident())
            return result
        return remove(path, *args, **kwargs)

    monkeypatch.setattr(lab.personal.shutil, "rmtree", cleanup_source)
    publisher.sent.connect(lambda *_args: publisher.cancel())
    publisher.sent.connect(lambda *_args: seen.append(source.exists()))
    lab.accept(publisher, "standalone")
    lab.wait(entered.is_set)
    lab.turns()
    lab.check(seen == [True], "reentrant early sent cancellation removed the source before later listeners")
    lab.check(source.exists(), "standalone source disappeared before owned cleanup completed")
    lab.check(not getattr(publisher, "drained", True), "standalone cleanup has no honest drain ownership")
    release.set()
    if all(thread != lab.gui for _label, thread in lab.io):
        lab.wait(lab.epilogue_entered.is_set)
        lab.turns()
        lab.check(not publisher.drained, "standalone terminal ACK bypassed its native cleanup epilogue")
    lab.epilogue_release.set()
    lab.wait(lambda: not source.exists())
    if hasattr(publisher, "drained"):
        lab.wait(lambda: publisher.drained)
        lab.check(not publisher._native_timer.isActive(), "standalone idle kept its retirement timer running")
    lab.check(all(thread != lab.gui for _label, thread in lab.io), "standalone cleanup removed files on Qt GUI")


def _native_probe(lab, monkeypatch):
    from mediadl.media import ffprobe_service

    publisher, source, original = lab.seed()
    # Publication fixture is replaced by an actual prepare/native FFprobe job.
    publisher._prepared = None
    publisher._temporary = False
    shutil.rmtree(source.parent)
    entered, release = lab.root.parent / "probe-entered", lab.root.parent / "probe-release"
    lab.escape_files.append(release)
    popen = ffprobe_service.processes.popen_owned
    script = (
        "import json,pathlib,sys,time; "
        "f=open(sys.argv[1],'rb'); pathlib.Path(sys.argv[2]).write_text('ready'); "
        "end=time.monotonic()+10; "
        "exec('while not pathlib.Path(sys.argv[3]).exists() and time.monotonic()<end: time.sleep(.01)'); "
        "print(json.dumps({'streams':[],'format':{'duration':'1'}})); f.close()"
    )

    def native(_command, **kwargs):
        if kwargs.pop("popen_factory", None) is not None:
            # This fixture deliberately selects Python as its blocking tool,
            # not a codec. The codec sandbox correctly prevents Python from
            # loading its user interpreter files. Replace that OS spawn only;
            # retain the real Job/pidfd owner, brokered input and bounded reader.
            # Atomic creation requires that native factory, so Python uses
            # the ordinary owned Job/pidfd path rather than its private flag.
            kwargs.pop("atomic_job", None)
            assert Path(_command[0]) == Path(sys.executable)
            assert kwargs["stdin"].mode == "rb"
            assert os.fstat(kwargs["stdin"].fileno()).st_size == original.stat().st_size
        process = popen([sys.executable, "-c", script, str(original), str(entered), str(release)], **kwargs)
        lab.children.append(process)
        return process

    monkeypatch.setattr(ffprobe_service.processes, "popen_owned", native)
    lab.armed_types.add("_PrepareWorker")
    publisher.prepare(original, 1024 * 1024)
    lab.wait(entered.exists)
    lab.timer(140, lab.epilogue_release.set)
    lab.timer(550, release.touch)  # bounded escape for the immutable missing-stop runtime
    before = time.monotonic()
    success = lab.application.shutdown()
    elapsed = time.monotonic() - before
    lab.check(success, "real Application ownership barrier did not complete")
    lab.check(lab.children[0].poll() is not None, "Application quit acknowledged a still-running FFprobe process")
    lab.check(lab.physical_exited.is_set(), "Application quit bypassed the prepare worker's physical epilogue")
    lab.check(elapsed < 0.5, "FFprobe cancel did not reach the real native helper promptly")
    lab.check(not release.exists(), "quit needed the test's baseline escape instead of native cancellation")
    lab.check(len(lab.beats) >= 10, "native shutdown suppressed Qt heartbeat")


def _digest_retry(lab, monkeypatch):
    from PySide6.QtCore import QRunnable

    publisher, source, _original = lab.seed()
    entered, release = lab.gate()
    unrelated_entered, unrelated_release = lab.gate()

    class Unrelated(QRunnable):
        def run(self):
            unrelated_entered.set()
            unrelated_release.wait(6)

    lab.global_pool.start(Unrelated())
    lab.wait(unrelated_entered.is_set)
    original_open = Path.open
    reads = []

    class Reader:
        def __init__(self, file):
            self.file = file

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return self.file.__exit__(*args)

        def __getattr__(self, name):
            return getattr(self.file, name)

        def read(self, count=-1):
            reads.append(threading.get_ident())
            lab.held("prepared digest read", entered, release)
            return self.file.read(count)

    def open_file(path, *args, **kwargs):
        file = original_open(path, *args, **kwargs)
        return Reader(file) if path == source and args and args[0] == "rb" else file

    monkeypatch.setattr(Path, "open", open_file)
    lab.armed_types.add("_DigestWorker")
    publisher.send(lab.room._server_url, "token-1", "A")
    lab.wait(entered.is_set)
    for index in range(3):
        publisher.pause_network()
        publisher.send(lab.room._server_url, f"rotated-{index}", "A")
    lab.turns()
    lab.check(len(set(reads)) == 1, "reconnect burst started overlapping readers for one prepared source")
    lab.queue.cancel_all()
    lab.check(source.exists(), "cancel deleted the prepared file while digest still held it open")
    lab.timer(35, release.set)
    lab.timer(140, lab.epilogue_release.set)
    success = lab.application.shutdown()
    lab.check(success, "Application failed to drain its personal upload owner")
    lab.check(lab.physical_exited.is_set(), "digest terminal ACK was mistaken for native physical exit")
    lab.check(not unrelated_release.is_set(), "shutdown depended on an unrelated global-pool task")
    lab.check(not source.parent.exists(), "cancelled prepared folder remained after physical retirement")
    lab.check(not lab.requests, "cancelled/retried digest started a late network upload")
    unrelated_release.set()
    lab.wait(lambda: lab.global_pool.waitForDone(0))
