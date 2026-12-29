"""A room clip already on disk must survive a confirmed mode handoff."""

from __future__ import annotations

import sys
import time
from types import SimpleNamespace

import pytest
from PySide6.QtCore import QCoreApplication

from mediadl.config.settings import AppSettings
from mediadl.services import cleanup
from mediadl.services.cookies import CookieService
from mediadl.ui.controllers.watch_controller import WatchController
from mediadl.watch import handoff, local_copy, protocol
from tests.unit.test_local_copy import forget_used_folders  # noqa: F401

URL = "https://example.invalid/media/room/current.mp4"
OTHER_URL = "https://example.invalid/media/room/old.mp4"


def _ready_copy(tmp_path, url: str):
    source = tmp_path / "prepared" / ("current.mp4" if url == URL else "old.mp4")
    source.parent.mkdir(parents=True, exist_ok=True)
    source.write_bytes(b"complete-room-clip")
    assert local_copy.keep_as_copy(url, source, "Room clip") is not None
    found = local_copy.find_copy(url)
    assert found is not None
    return found


def _shutdown(copy: local_copy.LocalCopy, *, handoff: bool, url: str) -> None:
    from mediadl.app.application import Application

    # Both phases run on the real controller; the old namespace fabricated
    # only the synchronous call sequence and omitted its physical owners.
    settings = AppSettings()
    controller = WatchController(settings, CookieService(settings), object())
    unused = controller._copy
    unused.begin_shutdown()
    controller._copy = copy
    copy.setParent(controller)
    controller._handoff_saved = handoff
    if handoff:
        # This scenario starts after a confirmed durable transfer. Seed the
        # actual owner through its ACK, rather than only setting a bool.
        from mediadl.watch import handoff as ticket_file

        ticket = ticket_file.read()
        assert ticket is not None
        controller._handoff_file.publish({"protocol": protocol.PROTOCOL_VERSION, **ticket})
        from mediadl.services.background_jobs import LatestJob

        deadline = time.monotonic() + 3
        jobs = controller.findChildren(LatestJob)
        while not all(job.idle for job in jobs) and time.monotonic() < deadline:
            QCoreApplication.instance().processEvents()
            time.sleep(0.003)
        assert all(job.idle for job in jobs)
    assert copy._url == url
    application = Application()
    application._app = QCoreApplication.instance()
    application._controllers = {"watch": controller}
    application._on_quit()
    assert controller.drained and unused.drained
    assert application._shutdown_complete


def _save_ticket(tmp_path, monkeypatch, copy_dir: str) -> None:
    ticket = {
        "protocol": protocol.PROTOCOL_VERSION,
        "server_id": "room-server",
        "server_binding": "a" * 64,
        "peer_id": "room-participant",
        "resume_token": "one-time-token",
        "room_code": "ACD-EFG",
        "copy_dir": copy_dir,
    }
    if sys.platform == "win32":
        # The ticket is Linux-only. Windows checks the same shutdown/startup
        # path with a confirmed ticket, while Docker checks its real file.
        monkeypatch.setattr(handoff, "read", lambda: ticket)
        monkeypatch.setattr(handoff, "save", lambda _ticket: True)
    else:
        runtime = tmp_path / "runtime"
        runtime.mkdir(mode=0o700)
        monkeypatch.setenv("XDG_RUNTIME_DIR", str(runtime))
        assert handoff.save(ticket)
        assert handoff.read() is not None


def test_prepare_writes_the_actual_current_copy_into_the_room_ticket(tmp_path, monkeypatch, qtbot):
    QCoreApplication.instance() or QCoreApplication([])
    monkeypatch.setattr(local_copy, "copies_root", lambda: tmp_path / "copies")
    local_copy._IN_USE.clear()
    try:
        current = _ready_copy(tmp_path, URL)
        copy = local_copy.LocalCopy(settings=None)
        copy.fetch(URL, pin="")
        qtbot.waitUntil(lambda: copy.path == str(current.file), timeout=3000)
        entry = SimpleNamespace(
            id="room-server", url="wss://example.invalid/ws", fingerprint="",
        )
        consent = []
        room = SimpleNamespace(
            room_reserved=True, server_url=entry.url, fingerprint="",
            prepare_handoff=lambda: {
                "peer_id": "room-participant", "resume_token": "one-time-token",
                "room_code": "ACD-EFG",
            },
            close=lambda: None, close_for_handoff=lambda: None,
            set_analytics_consent=lambda enabled, pseudonym: consent.append((enabled, pseudonym)),
        )
        saved: list[dict] = []
        monkeypatch.setattr(handoff, "save", lambda ticket: saved.append(ticket.copy()) or True)
        settings = AppSettings()
        controller = WatchController(settings, CookieService(settings), object())
        unused = controller._copy
        unused.shutdown()
        controller._copy = copy
        copy.setParent(controller)
        controller._room = room
        monkeypatch.setattr(controller, "_current_server", lambda: entry)

        assert WatchController.prepare_handoff(controller)
        assert saved and saved[0]["copy_dir"] == current.folder.name
        assert controller._handoff_saved
        copy.cancel()
        copy.release()
        controller.shutdown()
        qtbot.waitUntil(lambda: controller.drained and unused.drained, timeout=3000)
        assert consent == [(False, "")], "shutdown must revoke analytics before retiring the room"
    finally:
        local_copy._IN_USE.clear()


@pytest.mark.parametrize("playback_path", ["file", "loopback"])
def test_confirmed_handoff_reuses_only_the_current_complete_copy(
    tmp_path, monkeypatch, playback_path, qtbot,
):
    QCoreApplication.instance() or QCoreApplication([])
    monkeypatch.setattr(local_copy, "copies_root", lambda: tmp_path / "copies")
    local_copy._IN_USE.clear()
    try:
        current = _ready_copy(tmp_path, URL)
        old = _ready_copy(tmp_path, OTHER_URL)
        copy = local_copy.LocalCopy(settings=None)
        copy.fetch(URL, pin="")
        qtbot.waitUntil(lambda: copy.path == str(current.file), timeout=3000)
        assert copy.path == str(current.file)
        if playback_path == "loopback":
            # A finished fragmented download can still be playing through
            # the local HTTP window while its complete file is on disk.
            copy._path = "http://127.0.0.1:56789/room/current"
        _save_ticket(tmp_path, monkeypatch, current.folder.name)
        assert handoff.read()["copy_dir"] == current.folder.name

        _shutdown(copy, handoff=True, url=URL)
        assert current.file.is_file(), "the confirmed transfer erased the playing clip"
        assert not old.folder.exists(), "an unrelated old clip crossed the handoff"

        # A new MDA process has a different run marker. Its startup sweep and
        # ready-copy lookup must recognise the transferred file without HTTP.
        monkeypatch.setattr(cleanup, "_RUN_MARKER", "newmode00000")
        local_copy._IN_USE.clear()
        local_copy.sweep_orphans()
        found = local_copy.find_copy(URL)
        assert found is not None and found.file.is_file()

        def unexpected_network(*_args, **_kwargs):
            raise AssertionError("the second process started another download")

        monkeypatch.setattr(local_copy._FetchTask, "_take_from_room", unexpected_network)
        next_copy = local_copy.LocalCopy(settings=None)
        next_copy.fetch(URL, pin="")
        qtbot.waitUntil(lambda: bool(next_copy.path), timeout=3000)
        assert next_copy.path == str(found.file)
        next_copy.cancel()
        next_copy.release()
    finally:
        local_copy._IN_USE.clear()


def test_old_copy_is_swept_without_a_handoff_ticket(tmp_path, monkeypatch):
    monkeypatch.setattr(local_copy, "copies_root", lambda: tmp_path / "copies")
    old = _ready_copy(tmp_path, URL)
    monkeypatch.setattr(cleanup, "_RUN_MARKER", "newmode00000")
    monkeypatch.setattr(handoff, "read", lambda: None)

    assert local_copy.sweep_orphans() == 1
    assert not old.folder.exists()


def test_incomplete_handoff_copy_is_not_adopted(tmp_path, monkeypatch):
    monkeypatch.setattr(local_copy, "copies_root", lambda: tmp_path / "copies")
    folder = local_copy.new_copy_dir()
    folder.mkdir(parents=True)
    local_copy.remember_copy(folder, folder / "missing.mp4", URL, "Missing")
    _save_ticket(tmp_path, monkeypatch, folder.name)
    monkeypatch.setattr(cleanup, "_RUN_MARKER", "newmode00000")

    assert local_copy.sweep_orphans() == 1
    assert not folder.exists()
    assert local_copy.find_copy(URL) is None


@pytest.mark.skipif(sys.platform == "win32", reason="Linux handoff ticket only")
def test_ticket_rejects_copy_path_escape(tmp_path, monkeypatch):
    _save_ticket(tmp_path, monkeypatch, "../outside")
    ticket = handoff.read()
    assert ticket is not None and "copy_dir" not in ticket


def test_normal_exit_discards_a_ready_room_copy(tmp_path, monkeypatch, qtbot):
    QCoreApplication.instance() or QCoreApplication([])
    monkeypatch.setattr(local_copy, "copies_root", lambda: tmp_path / "copies")
    local_copy._IN_USE.clear()
    try:
        current = _ready_copy(tmp_path, URL)
        copy = local_copy.LocalCopy(settings=None)
        copy.fetch(URL, pin="")
        qtbot.waitUntil(lambda: bool(copy.path), timeout=3000)
        assert copy.path == str(current.file)
        _shutdown(copy, handoff=False, url=URL)
        assert not current.folder.exists()
    finally:
        local_copy._IN_USE.clear()
