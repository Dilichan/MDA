"""Handoff snapshots and destructive cleanup share the real Qt/cache owners.

Only slow disk/network boundaries are held. One isolated Qt journey crosses
cancel/reselect, a shared writer, old-room retirement and physical shutdown.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import tarfile
import threading
from pathlib import Path

import pytest

from tests.unit.isolated_child import run_isolated_child
from tests.unit.test_local_copy_cache_ownership import Lab as CacheLab

ROOT = Path(__file__).resolve().parents[2]
EVIDENCE = ROOT / "Windows/work/local-copy-lifecycle-evidence"
REVISION = "eeaaab8a45fb4fd6eb44c7d477af55ade5ac490c"
CASES = ("snapshot", "publish_failure", "discard_many", "shared_writer",
         "same_url", "same_url_fault", "room_scope")


@pytest.fixture(scope="module")
def lifecycle_sources(request, tmp_path_factory):
    revision = request.config.getoption("--media-baseline-revision")
    if not revision:
        return ROOT
    assert revision == REVISION
    archive = EVIDENCE / "baseline-eeaaab8.tar"
    assert hashlib.sha256(archive.read_bytes()).hexdigest() == archive.with_suffix(".sha256").read_text().strip()
    target = tmp_path_factory.mktemp("local-copy-lifecycle-immutable")
    with tarfile.open(archive) as saved:
        assert saved.pax_headers["comment"] == REVISION
        saved.extractall(target, filter="data")
    shutil.copyfile(__file__, target / "tests/unit" / Path(__file__).name)
    return target


@pytest.mark.parametrize("case", CASES)
def test_handoff_and_room_cleanup_keep_physical_ownership(
    case, lifecycle_sources, request, tmp_path, monkeypatch, settings,
):
    if os.environ.get("MDA_COPY_LIFECYCLE_CHILD") != case:
        run_isolated_child(
            lifecycle_sources / "tests/unit" / Path(__file__).name, request.node.name,
            tmp_path, timeout=40, env={**os.environ, "MDA_COPY_LIFECYCLE_CHILD": case},
            pytest_args=("-c", str(lifecycle_sources / "pyproject.toml")), cwd=lifecycle_sources,
        )
        return
    import mediadl
    from mediadl.ui.controllers import watch_controller
    from mediadl.watch import local_copy

    assert Path(mediadl.__file__).resolve() == ROOT / "src/mediadl/__init__.py"
    assert Path(local_copy.__file__).resolve() == ROOT / "src/mediadl/watch/local_copy.py"
    assert Path(watch_controller.__file__).resolve() == ROOT / "src/mediadl/ui/controllers/watch_controller.py"
    sources = {str(Path(module.__file__).relative_to(ROOT)):
               hashlib.sha256(Path(module.__file__).read_bytes()).hexdigest()
               for module in (local_copy, watch_controller)}
    print("LIFECYCLE_SOURCES", json.dumps({"root": str(ROOT), "cwd": str(Path.cwd()), **sources}), flush=True)
    lab = Lab(tmp_path, monkeypatch, settings)
    try:
        {"snapshot": _snapshot, "publish_failure": _publish_failure,
         "discard_many": _discard_many, "shared_writer": _shared_writer,
         "same_url": _same_url, "same_url_fault": _same_url,
         "room_scope": _room_scope}[case](lab, monkeypatch, case)
        print("LIFECYCLE_RESULT", json.dumps({"case": case, "io": lab.io,
              "violations": lab.violations}), flush=True)
    finally:
        lab.cleanup()
    assert not lab.violations, "\n".join(lab.violations)


class Lab(CacheLab):
    def __init__(self, root, monkeypatch, settings):
        super().__init__(root, monkeypatch, settings)
        self.controllers = []

    def idle(self, owner):
        self.wait(lambda: not owner._live_signals and owner._pool.waitForDone(0))

    def ready(self, copy):
        owner = self.owner()
        owner.fetch(copy.url)
        self.wait(lambda: owner.path == str(copy.file))
        self.idle(owner)
        return owner

    def partial(self, url, *, payload=b"old complete partial", etag='"old"'):
        from mediadl.watch import fragmented, pinned_http

        folder = self.local.partial_dir(url)
        store = fragmented.ChunkStore(folder, url, pinned_http.RemoteFile(
            size=len(payload), etag=etag, content_type="video/mp4",
        ))
        store.write(0, payload)
        return folder

    def cleanup(self):
        for release in self.gates:
            release.set()
        for controller in self.controllers:
            controller.shutdown()
        for controller in self.controllers:
            self.wait(lambda controller=controller: controller.drained, seconds=8)
        super().cleanup()
        assert not self.local._PARTIAL_USES, "a physical partial owner leaked from its registry"
        print("LIFECYCLE_CLEANUP", json.dumps({"controllers": 0, "partial_owners": 0}), flush=True)


def _snapshot(lab, monkeypatch, _case):
    from mediadl.downloader import ytdlp_cli
    from tests.unit.test_local_copy_cache_ownership import _native_download

    first = lab.seed("https://example.invalid/lifecycle/A", "A")
    second = lab.seed("https://example.invalid/lifecycle/B", "B")
    keep_b = lab.lease(second.folder)
    owner = lab.ready(first)
    entered, release = lab.gate()
    native_read = lab.local.read_copy

    def read(folder):
        if folder == first.folder:
            if threading.get_ident() == lab.gui:
                lab.held("handoff copy JSON/stat", entered, release)
            else:
                lab.io.append(("worker copy JSON/stat", threading.get_ident()))
        return native_read(folder)

    monkeypatch.setattr(lab.local, "read_copy", read)
    name = owner.handoff_copy_name()
    lab.check(name == first.folder.name, "ready current copy was omitted from handoff snapshot")
    with owner.preserve_for_handoff(name):
        owner.release()
        # A handoff context owns the exact previous copy after current changes.
        lab.check(not lab.local._evict_copy(first.folder), "handoff lost the old source lease during release")
        owner.fetch(second.url)
        lab.wait(lambda: owner.path == str(second.file))
        lab.idle(owner)
        lab.check(owner.handoff_copy_name() == second.folder.name, "handoff snapshot retained the retired source")
    release.set()
    lab.turns()
    # A fresh publication may finish after cancel/reselect; its validated
    # record and ready signal belong to the retired fetch, not current B.
    published, publish_release = lab.gate()
    native_remember = lab.local.remember_copy
    url_c = "https://example.invalid/lifecycle/late-C"

    def remember(folder, file, url, title, *args, **kwargs):
        result = native_remember(folder, file, url, title, *args, **kwargs)
        if url == url_c:
            lab.held("retired worker copy publication", published, publish_release)
        return result

    monkeypatch.setattr(lab.local, "remember_copy", remember)
    monkeypatch.setattr(ytdlp_cli, "run_download", _native_download)
    owner.fetch(url_c)
    lab.wait(published.is_set)
    owner.cancel()
    owner.fetch(second.url)
    lab.turns()
    publish_release.set()
    lab.wait(lambda: owner.path == str(second.file))
    lab.idle(owner)
    lab.check(owner.handoff_copy_name() == second.folder.name,
              "a late worker publication replaced the current handoff snapshot")
    lab.check(all(thread != lab.gui for _label, thread in lab.io), "handoff reread copy metadata on Qt GUI")
    keep_b.close()


def _network(lab, monkeypatch, payload):
    from mediadl.watch import pinned_http

    monkeypatch.setattr(pinned_http, "probe_file", lambda *_a, **_k: pinned_http.RemoteFile(
        size=len(payload), etag='"new"', content_type="video/mp4",
    ))
    monkeypatch.setattr(pinned_http, "read_range", lambda _url, _pin, start, end, **_k: payload[start:end + 1])


def _publish_failure(lab, monkeypatch, _case):
    from mediadl.downloader.exceptions import DownloadError, ErrorCode
    from mediadl.watch import fragmented

    payload = b"complete physical fragments stay readable"
    _network(lab, monkeypatch, payload)

    def refused(_media, _target):
        raise DownloadError(ErrorCode.NO_WRITE_ACCESS, "controlled publication refusal")

    monkeypatch.setattr(fragmented.FragmentedMedia, "publish", refused)
    owner = lab.owner()
    completed = []
    owner.complete.connect(lambda path, _title: completed.append(path))
    owner.fetch("https://example.invalid/media/lifecycle/publish.mp4", pin="")
    lab.wait(lambda: bool(completed), "publication failure interrupted complete playable partial")
    lab.idle(owner)
    entered, release = lab.gate()
    native_read = lab.local.read_copy

    def read(folder):
        lab.held("failed publication handoff JSON/stat", entered, release)
        return native_read(folder)

    monkeypatch.setattr(lab.local, "read_copy", read)
    lab.check(owner.handoff_copy_name() == "", "unpublished partial became a transferable ready copy")
    with owner.preserve_for_handoff("missing"):
        lab.check(Path(completed[-1]).read_bytes() == payload, "failed copy publication lost its playable source")
    release.set()
    lab.turns()
    lab.check(all(thread != lab.gui for _label, thread in lab.io), "failed publication performed handoff disk probe in Qt")


def _discard_many(lab, monkeypatch, _case):
    copies = [lab.seed(f"https://example.invalid/lifecycle/discard/{name}", name) for name in "ABC"]
    for copy in copies:
        lab.lease(copy.folder)
    owner = lab.ready(copies[0])
    partials = [lab.partial(copy.url) for copy in copies]
    entered, release = lab.gate()
    native_remove = lab.local.cleanup.remove_path
    returned = threading.Event()

    def remove(folder):
        if folder in partials:
            if folder == partials[0]:
                lab.held("first accepted partial removal", entered, release)
            else:
                lab.io.append(("later accepted partial removal", threading.get_ident()))
            result = native_remove(folder)
            if folder == partials[0]:
                returned.set()
            return result
        return native_remove(folder)

    monkeypatch.setattr(lab.local.cleanup, "remove_path", remove)
    owner.cancel(discard_partial=True)
    lab.wait(entered.is_set)
    lab.turns()
    lab.check(not returned.is_set(), "cancel blocked Qt until physical deletion returned")
    for copy in copies[1:]:
        owner.fetch(copy.url)
        lab.wait(lambda copy=copy: owner.path == str(copy.file))
        lab.idle(owner)
        owner.cancel(discard_partial=True)
    owner.shutdown()
    lab.check(not owner.drained, "quit completed while accepted partial removal still owned a runnable")
    lab.turns()
    release.set()
    lab.wait(lambda: owner.drained)
    lab.check(all(not partial.exists() for partial in partials), "LatestJob superseded an accepted discard obligation")
    lab.check(all(thread != lab.gui for _label, thread in lab.io), "partial cancellation deleted files on Qt GUI")


def _shared_writer(lab, monkeypatch, _case):
    from mediadl.watch import pinned_http

    url = "https://example.invalid/media/lifecycle/shared.mp4"
    payload = b"physical writer is held until all owners cancel"
    _network(lab, monkeypatch, payload)
    entered, release = lab.gate()

    def read(_url, _pin, start, end, **_kwargs):
        lab.held("shared fragment writer", entered, release)
        return payload[start:end + 1]

    monkeypatch.setattr(pinned_http, "read_range", read)
    first, second = lab.owner(), lab.owner()
    first.fetch(url, pin="")
    lab.wait(entered.is_set)
    second.fetch(url, pin="")
    lab.turns()
    first.cancel(discard_partial=True)
    second.cancel(discard_partial=True)
    first.shutdown()
    second.shutdown()
    lab.turns()
    lab.check(not first.drained, "shared source owner quit before physical writer exit")
    lab.check(lab.local.partial_dir(url).exists(), "cancel unlinked a partial under its physical writer")
    release.set()
    lab.wait(lambda: first.drained and second.drained)
    lab.check(not lab.local.partial_dir(url).exists(), "shared writer exit lost accepted discard")


def _same_url(lab, monkeypatch, case):
    from mediadl.watch import pinned_http

    url = "https://example.invalid/media/lifecycle/repeat.mp4"
    previous = lab.seed(url, "previous")
    owner = lab.ready(previous)
    partial = lab.partial(url)
    entered, release = lab.gate()
    read_entered, read_release = lab.gate()
    returned = threading.Event()
    native_remove = lab.local.cleanup.remove_path
    fault = case.endswith("_fault")
    failures = []

    def remove(folder):
        if folder == partial and not entered.is_set():
            lab.held("old exact partial cleanup", entered, release)
            if fault:
                failures.append("OSError")
                raise OSError("controlled partial cleanup refusal")
            result = native_remove(folder)
            returned.set()
            return result
        return native_remove(folder)

    monkeypatch.setattr(lab.local.cleanup, "remove_path", remove)
    try:
        owner.cancel(discard_partial=True)
    except OSError:
        lab.violations.append("partial disk error escaped the GUI cancel owner")
    lab.wait(entered.is_set)
    owner.release()
    native_remove(previous.folder)
    payload = b"new writer owns this replacement partial and map"
    _network(lab, monkeypatch, payload)

    def read(_url, _pin, start, end, **_kwargs):
        lab.held("new same-URL fragment writer", read_entered, read_release)
        return payload[start:end + 1]

    monkeypatch.setattr(pinned_http, "read_range", read)
    new = lab.owner()
    complete = []
    new.complete.connect(lambda path, _title: complete.append(path))
    new.fetch(url, pin="")
    lab.turns()
    lab.check(not read_entered.is_set(), "new same-URL writer passed a still-held destructive cleanup claim")
    lab.check(not returned.is_set(), "old partial deletion completed inside GUI cancel")
    release.set()
    lab.wait(read_entered.is_set, "a failed/retired partial claim stranded the replacement writer")
    lab.turns()
    lab.check(partial.exists(), "old cleanup deleted the replacement writer's new partial map")
    read_release.set()
    lab.wait(lambda: complete and new.download_map.complete)
    lab.idle(new)
    lab.check(Path(complete[-1]).read_bytes() == payload, "late old cleanup corrupted the replacement source")
    lab.check(bool(failures) == fault, "the intended physical cleanup fault was not reached")
    lab.check(all(thread != lab.gui for _label, thread in lab.io), "same-URL destructive cleanup ran on Qt GUI")


def _room_scope(lab, monkeypatch, _case):
    from mediadl.services.cookies import CookieService
    from mediadl.ui.controllers.watch_controller import WatchController
    from tests.unit.test_personal_publication_ownership import publish_prepared

    controller = WatchController(lab.settings, CookieService(lab.settings), object())
    lab.controllers.append(controller)
    lab.owners.append(controller._copy)
    source_a, source_b = lab.root.parent / "user-A.mp4", lab.root.parent / "user-B.mp4"
    source_a.write_bytes(b"user-owned room A source")
    source_b.write_bytes(b"user-owned room B source")
    url_a, url_b = "https://example.invalid/lifecycle/room/A", "https://example.invalid/lifecycle/room/B"
    publish_prepared(controller, source_a, url_a, "A", ours=False)
    old = lab.local.find_copy(url_a)
    assert old is not None
    entered, release = lab.gate()
    returned = threading.Event()
    native_drop = lab.local.drop_unshown

    def drop(*args, **kwargs):
        if not entered.is_set():
            lab.held("old-room unshown cache scan/remove", entered, release)
        result = native_drop(*args, **kwargs)
        returned.set()
        return result

    monkeypatch.setattr(lab.local, "drop_unshown", drop)
    controller._stop_session()
    lab.wait(entered.is_set)
    lab.turns()
    lab.check(not returned.is_set(), "room leave waited for disk cleanup in Qt")
    publish_prepared(controller, source_b, url_b, "B", ours=False)
    current = lab.local.find_copy(url_b)
    assert current is not None
    release.set()
    lab.wait(returned.is_set)
    lab.wait(lambda: not old.folder.exists())
    lab.check(current.folder.exists() and lab.local.find_copy(url_b) is not None,
              "late cleanup of the old room erased a new room's personal copy")
    lab.check(source_a.exists() and source_b.exists(), "cache retirement deleted a person's original file")
    lab.check(all(thread != lab.gui for _label, thread in lab.io), "room leave scanned/removed cache files on Qt")
