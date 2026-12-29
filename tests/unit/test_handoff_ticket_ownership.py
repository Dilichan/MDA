"""Protected tickets cross real Watch/RoomClient and physical Qt file jobs."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import stat
import tarfile
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

from tests.unit.isolated_child import run_isolated_child
from tests.unit.test_local_copy_cache_ownership import Lab as CacheLab

ROOT = Path(__file__).resolve().parents[2]
EVIDENCE = ROOT / "Windows/work/handoff-ticket-evidence"
REVISION = "0c92354e16c70029361ea9a31b1fe46f90e7f551"
CASES = ("prepare_cancel", "prepare_leave", "prepare_quit", "prepare_timeout",
         "restore_cancel", "rotated_cancel", "rotated_failure", "preserve_cached", "clear_failure",
         "ordinary_quit")
SERVER = "wss://ticket.example.invalid/ws"
NEW_SERVER = "wss://new-ticket.example.invalid/ws"
CODE = "ACD-34F"
NEW_CODE = "KLM-679"
PEER = "owned-ticket-peer"
TOKEN = "owned-old-token"
ROTATED = "owned-rotated-token"


@pytest.fixture(scope="module")
def ticket_sources(request, tmp_path_factory):
    revision = request.config.getoption("--media-baseline-revision")
    if not revision:
        return ROOT
    assert revision == REVISION
    archive = EVIDENCE / "baseline-0c92354.tar"
    assert hashlib.sha256(archive.read_bytes()).hexdigest() == archive.with_suffix(".sha256").read_text().strip()
    target = tmp_path_factory.mktemp("handoff-ticket-immutable")
    with tarfile.open(archive) as saved:
        assert saved.pax_headers["comment"] == REVISION
        saved.extractall(target, filter="data")
    shutil.copyfile(__file__, target / "tests/unit" / Path(__file__).name)
    return target


@pytest.mark.parametrize("case", CASES)
def test_ticket_cancellation_and_shutdown_keep_durable_ownership(
    case, ticket_sources, request, tmp_path, monkeypatch, settings,
):
    if os.environ.get("MDA_TICKET_CHILD") != case:
        run_isolated_child(
            ticket_sources / "tests/unit" / Path(__file__).name, request.node.name,
            tmp_path, timeout=35, env={**os.environ, "MDA_TICKET_CHILD": case},
            pytest_args=("-c", str(ticket_sources / "pyproject.toml")), cwd=ticket_sources,
        )
        return
    import mediadl
    from mediadl.ui.controllers import watch_controller
    from mediadl.watch import handoff

    for module, relative in ((mediadl, "src/mediadl/__init__.py"),
                             (handoff, "src/mediadl/watch/handoff.py"),
                             (watch_controller, "src/mediadl/ui/controllers/watch_controller.py")):
        assert Path(module.__file__).resolve() == ROOT / relative
    print("TICKET_SOURCES", json.dumps({"root": str(ROOT), "cwd": str(Path.cwd()), **{
        str(Path(module.__file__).relative_to(ROOT)): hashlib.sha256(Path(module.__file__).read_bytes()).hexdigest()
        for module in (handoff, watch_controller)}}), flush=True)
    lab = TicketLab(tmp_path, monkeypatch, settings, emulate_posix=case != "ordinary_quit")
    try:
        if case.startswith("prepare_"):
            _prepare(lab, monkeypatch, case)
        elif case == "restore_cancel":
            _restore_cancel(lab, monkeypatch)
        elif case.startswith("rotated_"):
            _rotation(lab, monkeypatch, case)
        elif case == "clear_failure":
            _clear_failure(lab, monkeypatch)
        elif case == "ordinary_quit":
            _ordinary_quit(lab, monkeypatch)
        else:
            _preserve(lab, monkeypatch)
        print("TICKET_RESULT", json.dumps({"case": case, "io": lab.io,
              "events": lab.events, "violations": lab.violations}), flush=True)
    finally:
        lab.cleanup()
    assert not lab.violations, "\n".join(lab.violations)


class TicketLab(CacheLab):
    def __init__(self, root, monkeypatch, settings, *, emulate_posix=True):
        from PySide6.QtCore import QRect

        from mediadl.services.cookies import CookieService
        from mediadl.ui.controllers import playback_controller, watch_controller
        from mediadl.watch import handoff, room_client
        from tests.unit.room_client_state import CurrentSocket
        from tests.unit.test_room_handoff import _RoomSocket

        super().__init__(root, monkeypatch, settings)
        self.ticket, self.events, self.controllers, self.timers = handoff, [], [], []
        self.file = root / "ticket" / "room-handoff.json"
        self.file.parent.mkdir(mode=0o700)
        if emulate_posix:
            monkeypatch.setattr(handoff, "_directory", lambda: self.file.parent)
        else:
            runtime = root / "runtime"
            runtime.mkdir(mode=0o700)
            monkeypatch.setattr(handoff.paths, "runtime_dir", lambda: runtime)
            self.file = runtime / "mda" / "room-handoff.json"
        ticket_os = dict(vars(os))
        if os.name == "nt" and emulate_posix:
            # The Linux-only security metadata is an OS boundary here. Bytes,
            # open/read/replace/fsync/unlink remain the actual private file.
            native_stat = os.fstat

            def metadata(fd):
                value = native_stat(fd)
                return SimpleNamespace(st_mode=stat.S_IFREG | 0o600, st_uid=1, st_size=value.st_size)

            ticket_os.update(getuid=lambda: 1, fstat=metadata)
        # Hold only the ticket's native syscall boundary. Settings may save
        # in the same ROOM callback and share the process-wide os module.
        monkeypatch.setattr(handoff, "os", SimpleNamespace(**ticket_os))
        self.native_save, self.native_read, self.native_clear = handoff.save, handoff.read, handoff.clear
        self.sockets = []

        def socket_factory(**kwargs):
            current = _RoomSocket(**kwargs)
            self.sockets.append(current)
            current.answer = self.answer
            return current

        monkeypatch.setattr(room_client, "QWebSocket", socket_factory)
        monkeypatch.setattr(room_client.qt_pinning, "peer_trusted", lambda *_a: True)
        monkeypatch.delenv("MDA_BROWSER_PLAYER", raising=False)
        monkeypatch.setattr(playback_controller.components, "mpv_library_path", lambda: Path("test-unused-mpv"))
        monkeypatch.setattr(playback_controller, "saved_geometry", lambda _s: QRect(10, 20, 480, 270))
        monkeypatch.setattr(playback_controller.PlaybackController, "_install_hotkeys", lambda _s: None)
        # Discovery is outside the ticket transaction. No real remote server.
        monkeypatch.setattr(watch_controller.ServerLoad, "check", lambda *_a, **_k: None)
        self.watch = watch_controller.WatchController(settings, CookieService(settings), object())
        self.controllers.append(self.watch)
        self.room = self.watch._room
        self.socket = CurrentSocket(self.room, self.sockets)
        from mediadl.config.settings import ServerEntry

        settings.watch.servers = [ServerEntry(id="ticket-server", url=SERVER),
                                  ServerEntry(id="new-server", url=NEW_SERVER)]
        settings.watch.current_server = "ticket-server"
        self.copy_a = self.seed("https://example.invalid/ticket/A", "A")
        self.copy_b = self.seed("https://example.invalid/ticket/B", "B")
        keep_a, keep_b = self.lease(self.copy_a.folder), self.lease(self.copy_b.folder)
        current = self.owner()
        current.fetch(self.copy_a.url)
        self.wait(lambda: current.path == str(self.copy_a.file))
        self.idle(current)
        unused = self.watch._copy
        unused.shutdown()
        self.wait(lambda: unused.drained)
        self.watch._copy = current
        current.setParent(self.watch)
        second = self.owner()
        second.fetch(self.copy_b.url)
        self.wait(lambda: second.path == str(self.copy_b.file))
        self.idle(second)
        self.second = second
        keep_a.close()
        keep_b.close()

    def idle(self, owner):
        self.wait(lambda: not owner._live_signals and owner._pool.waitForDone(0))

    def answer(self, frame):
        from PySide6.QtCore import QTimer

        from mediadl.watch import protocol

        if frame["t"] == protocol.HANDOFF_PREPARE:
            QTimer.singleShot(0, lambda: self.room._on_message(
                protocol.encode(protocol.message(protocol.HANDOFF_READY))))

    def message(self, kind, **fields):
        from mediadl.watch import protocol

        self.room._on_message(protocol.encode(protocol.message(kind, **fields)))

    def connect(self, server=SERVER, *, restored=False, token=TOKEN, code=CODE):
        from mediadl.watch import protocol

        copy_lease = self.lease(self.copy_a.folder) if server == SERVER else None
        if not restored:
            self.room.open(server, "Ticket owner", "")
        self.socket.accept()
        self.room._on_connected()
        self.message(protocol.WELCOME, peer_id=PEER, version=protocol.PROTOCOL_VERSION,
                     resume_token=token, upload_token="owned-upload")
        if not restored:
            self.room.join_room(code)
        self.message(protocol.ROOM, code=code, host=PEER, private=False,
                     members=[{"id": PEER, "host": True, "canControl": True}],
                     queue=[], queue_revision=1)
        assert self.room.in_room and self.room.room_code == code
        if copy_lease is not None:
            # A real empty ROOM resets the previous playback selection.
            # Admit the cached copy after that reset, as a download would.
            self.watch._copy.fetch(self.copy_a.url)
            self.wait(lambda: self.watch._copy.path == str(self.copy_a.file))
            self.idle(self.watch._copy)
            copy_lease.close()

    def saved_ticket(self):
        from mediadl.watch import protocol

        return {"protocol": protocol.PROTOCOL_VERSION, "server_id": "ticket-server",
                "server_binding": self.ticket.server_binding(SERVER, ""), "peer_id": PEER,
                "resume_token": TOKEN, "room_code": CODE, "copy_dir": self.copy_a.folder.name}

    def schedule(self, milliseconds, callback):
        from PySide6.QtCore import QTimer

        timer = QTimer()
        timer.setSingleShot(True)
        timer.timeout.connect(callback)
        self.timers.append(timer)
        timer.start(milliseconds)

    def when(self, predicate, callback):
        from PySide6.QtCore import QTimer

        timer = QTimer()
        timer.setInterval(2)

        def check():
            if predicate():
                timer.stop()
                callback()

        timer.timeout.connect(check)
        self.timers.append(timer)
        timer.start()

    def track_io(self, monkeypatch):
        for name in ("save", "read", "clear"):
            native = getattr(self.ticket, name)

            def observed(*args, _native=native, _name=name):
                self.io.append((_name, threading.get_ident()))
                self.events.append(_name + "-start")
                result = _native(*args)
                self.events.append(_name + "-done")
                return result

            monkeypatch.setattr(self.ticket, name, observed)

    def cleanup(self):
        for timer in self.timers:
            timer.stop()
        for gate in self.gates:
            gate.set()
        for owner in self.controllers:
            owner.shutdown()
        self.wait(lambda: all(owner.drained for owner in self.controllers), seconds=8)
        from mediadl.services.background_jobs import LatestJob

        for owner in self.controllers:
            for job in owner.findChildren(LatestJob):
                self.wait(lambda job=job: job.idle)
                assert job._pool.waitForDone(1000)
        super().cleanup()
        print("TICKET_CLEANUP", json.dumps({"controllers": 0, "qt_jobs": 0, "leases": 0}), flush=True)

    def check_io(self):
        self.check(all(thread != self.gui for _name, thread in self.io), "protected ticket I/O ran on Qt GUI")


def _prepare(lab, monkeypatch, case):
    from mediadl.app.application import Application
    from mediadl.services import background_jobs
    from mediadl.watch import protocol

    lab.connect()
    lab.track_io(monkeypatch)
    incoming, release = lab.gate()
    exit_entered, exit_release = lab.gate()
    native_fsync = lab.ticket.os.fsync
    local = threading.local()

    def fsync(fd):
        local.ticket = True
        lab.held("ticket fsync", incoming, release)
        return native_fsync(fd)

    monkeypatch.setattr(lab.ticket.os, "fsync", fsync)
    if case == "prepare_timeout":
        monkeypatch.setattr(lab.ticket, "FILE_ACK_LIMIT_MS", 65, raising=False)
    if case == "prepare_quit":
        native_run = background_jobs._LatestTask.run

        def run(task):
            local.ticket = False
            native_run(task)
            if local.ticket:
                lab.held("ticket physical pool epilogue", exit_entered, exit_release)

        monkeypatch.setattr(background_jobs._LatestTask, "run", run)
    application = Application()
    application._app = lab.app
    application._controllers = {"watch": lab.watch}
    action_done = []
    before = len(lab.beats)

    def act():
        if case != "prepare_timeout":
            lab.check(lab.watch.prepare_handoff() is False, "second prepare was accepted during pending file ACK")
        if case == "prepare_leave":
            lab.watch.leaveRoom()
        elif case in {"prepare_cancel", "prepare_quit"}:
            # Main.qml forceQuit() calls cancelSessionHandoff -> this exact
            # Watch slot before Qt.quit/Application's physical drain barrier.
            lab.watch.cancel_handoff()
        if case == "prepare_cancel":
            lab.room.close()
            # This read cannot supersede the mandatory clear queued behind
            # the still physically running save.
            lab.watch.restore_handoff()
            lab.settings.watch.current_server = "new-server"
            lab.connect(NEW_SERVER, code=NEW_CODE)
        if case == "prepare_quit":
            lab.schedule(45, lambda: lab.check(not application._shutdown_complete,
                                              "quit completed under a live file writer"))
            lab.schedule(125, lambda: lab.check(not application._shutdown_complete,
                                               "quit completed before the runnable physically exited"))
            application._on_quit()
            lab.check(application._shutdown_complete, "normal quit did not drain its accepted latest clear")
        else:
            lab.watch._copy.cancel()
            lab.watch._copy.release()
            lab.check(not lab.local._evict_copy(lab.copy_a.folder),
                      "pending save lost exact copy A lease after cancel/release")
        action_done.append(True)

    def held():
        lab.schedule(25, act)
        lab.schedule(100, release.set)
        lab.schedule(200, exit_release.set)

    lab.when(incoming.is_set, held)
    result = lab.watch.prepare_handoff()
    lab.wait(lambda: bool(action_done))
    release.set()
    exit_release.set()
    lab.turns()
    lab.check(result is False, "cancel/leave/quit/deadline still reported a durable transferable ticket")
    lab.check(len(lab.beats) >= before + 5, "ticket wait blocked Qt heartbeat")
    lab.wait(lambda: not lab.file.exists(), "cancelled save resurrected the protected ticket")
    lab.check(lab.copy_b.file.is_file(), "retiring A erased unrelated current copy B")
    lab.check(not lab.socket.sent(SERVER, protocol.HANDOFF_COMPLETE), "cancelled prepare sent HANDOFF_COMPLETE")
    if case == "prepare_cancel":
        lab.check(lab.room.room_code == NEW_CODE, "old save changed the new room")
    if case == "prepare_quit":
        lab.check(exit_entered.is_set(), "physical runnable epilogue was not exercised")
    lab.check_io()


def _restore_cancel(lab, monkeypatch):
    assert lab.native_save(lab.saved_ticket())
    incoming, release = lab.gate()
    native_read = lab.ticket.read

    def read():
        value = native_read()
        lab.held("ticket restore read", incoming, release)
        return value

    monkeypatch.setattr(lab.ticket, "read", read)
    lab.track_io(monkeypatch)
    lab.watch.restore_handoff()
    lab.wait(incoming.is_set)
    lab.check(not lab.socket.opened, "restore blocked Qt and adopted disk data before cancellation could run")
    lab.watch.cancel_handoff()
    lab.settings.watch.current_server = "new-server"
    lab.connect(NEW_SERVER, code=NEW_CODE)
    lab.turns()
    release.set()
    lab.watch.shutdown()
    lab.wait(lambda: lab.watch.drained)
    lab.check(lab.socket.opened == [NEW_SERVER], "late old ticket opened a retired server")
    lab.check(not lab.file.exists(), "late restore retained a cancelled disk ticket")
    lab.check(all(TOKEN not in json.dumps(frame) for address, frame in lab.socket.frames if address == NEW_SERVER),
              "old ticket token crossed into a new server")
    lab.check_io()


def _rotation(lab, monkeypatch, case):
    from mediadl.watch import protocol

    assert lab.native_save(lab.saved_ticket())
    old_bytes = lab.file.read_bytes()
    lab.watch.restore_handoff()
    lab.wait(lambda: lab.socket.opened == [SERVER])
    incoming, release = lab.gate()
    native_fsync = lab.ticket.os.fsync
    failed = []

    def fsync(fd):
        lab.held("rotated ticket fsync", incoming, release)
        if case == "rotated_failure":
            failed.append(True)
            raise OSError("controlled atomic ticket commit refusal")
        return native_fsync(fd)

    monkeypatch.setattr(lab.ticket.os, "fsync", fsync)
    lab.track_io(monkeypatch)
    lab.connect(restored=True, token=ROTATED)
    lab.wait(incoming.is_set)
    lab.check(not lab.socket.sent(SERVER, protocol.HANDOFF_COMPLETE), "room completed before rotated durable ACK")
    lab.turns()
    lab.check(lab.file.read_bytes() == old_bytes, "held/uncommitted rotation overwrote the old durable ticket")
    if case == "rotated_cancel":
        lab.watch.cancel_handoff()
        lab.settings.watch.current_server = "new-server"
        lab.connect(NEW_SERVER, code=NEW_CODE)
    release.set()
    if case == "rotated_cancel":
        lab.wait(lambda: not lab.file.exists())
        lab.turns()
        lab.check(not lab.socket.sent(SERVER, protocol.HANDOFF_COMPLETE), "late rotated save completed a retired room")
        lab.check(lab.room.room_code == NEW_CODE, "late rotated save replaced current room")
    else:
        lab.wait(lambda: bool(failed))
        lab.turns()
        lab.check(lab.file.read_bytes() == old_bytes, "failed rotated commit destroyed the previous ticket")
        lab.check(not lab.socket.sent(SERVER, protocol.HANDOFF_COMPLETE), "failed rotation sent HANDOFF_COMPLETE")
        # Retry through the same actual restore path. Completion must follow
        # the second durable rotation, not the failed first callback.
        monkeypatch.setattr(lab.ticket.os, "fsync", native_fsync)
        lab.room.close()
        lab.watch.restore_handoff()
        lab.wait(lambda: len(lab.socket.opened) == 2)
        lab.connect(restored=True, token=ROTATED)
        lab.wait(lambda: len(lab.socket.sent(SERVER, protocol.HANDOFF_COMPLETE)) == 1)
        lab.check(json.loads(lab.file.read_bytes())["resume_token"] == ROTATED,
                  "HANDOFF_COMPLETE preceded the durable rotated identity")
    lab.check_io()


def _preserve(lab, monkeypatch):
    from mediadl.app.application import Application

    lab.connect()
    lab.track_io(monkeypatch)
    assert lab.watch.prepare_handoff()
    ticket = json.loads(lab.file.read_bytes())
    assert ticket["copy_dir"] == lab.copy_a.folder.name
    incoming, release = lab.gate()
    native_read = lab.ticket.read

    def read():
        lab.held("preservation ticket reread", incoming, release)
        return native_read()

    monkeypatch.setattr(lab.ticket, "read", read)
    application = Application()
    application._app = lab.app
    application._controllers = {"watch": lab.watch}
    application._on_quit()
    lab.check(application._shutdown_complete, "confirmed handoff failed physical shutdown")
    lab.check(lab.copy_a.file.is_file(), "confirmed durable handoff erased its copied source")
    lab.check(not incoming.is_set(), "preserve/shutdown reread protected ticket instead of confirmed snapshot")
    lab.check_io()


def _clear_failure(lab, monkeypatch):
    from mediadl.app.application import Application

    lab.connect()
    lab.track_io(monkeypatch)
    assert lab.watch.prepare_handoff()
    before = lab.file.read_bytes()
    native_unlink = Path.unlink
    refused = []

    def unlink(path, *args, **kwargs):
        if path == lab.file:
            refused.append(threading.get_ident())
            raise OSError("controlled protected ticket unlink refusal")
        return native_unlink(path, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", unlink)
    lab.watch.cancel_handoff()
    lab.room.close()
    lab.wait(lambda: bool(refused))
    lab.turns()
    lab.watch.restore_handoff()
    lab.turns()
    lab.check(lab.socket.opened == [SERVER], "failed clear allowed a cancelled token to restore the room")
    lab.check(lab.file.read_bytes() == before, "failed atomic unlink changed the previous protected bytes")
    application = Application()
    application._app = lab.app
    application._controllers = {"watch": lab.watch}
    application._on_quit()
    lab.check(lab.watch.drained, "failed clear never reached physical drain")
    lab.check(not application._shutdown_complete, "failed latest ticket clear reported successful shutdown")
    lab.check_io()


def _ordinary_quit(lab, monkeypatch):
    from mediadl.app.application import Application

    # Keep the real platform getuid capability. Windows has no protected
    # Linux ticket to revoke; ordinary cancellation must still drain cleanly.
    assert getattr(lab.ticket.os, "getuid", None) is getattr(os, "getuid", None)
    lab.track_io(monkeypatch)
    lab.watch.cancel_handoff()
    application = Application()
    application._app = lab.app
    application._controllers = {"watch": lab.watch}
    application._on_quit()
    lab.check(lab.watch.drained, "ordinary cancellation failed physical shutdown")
    lab.check(application._shutdown_complete, "unsupported protected ticket failed ordinary platform shutdown")
    lab.check(not lab.file.exists(), "ordinary shutdown created a protected ticket")
