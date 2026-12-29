"""Exercise the live-check bodies inside the infrastructure runner's owned profile.

Qt pools and the server's real storage constructors run. Network admission and
native media metadata are controlled boundaries; no SSH, player host or
installer is launched. Historical checks are extracted by infra_source only
inside pytest's runner-owned temporary directory.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

from tests.unit import test_infrastructure_resilience as infrastructure

ROOT = infrastructure.ROOT
infra_source = infrastructure.infra_source
outer = infrastructure.outer
_run = infrastructure._run
_snapshot = infrastructure._snapshot
_write = infrastructure._write


def _body(outer, source, *arguments):
    child = outer.root / "check_body.py"
    report = outer.root / "body.json"
    _write(child, source)
    result = _run(outer, [sys.executable, str(child), str(report), *arguments])
    assert result.returncode == 0, result.out
    assert report.is_file(), result.out
    return json.loads(report.read_text(encoding="utf-8")), result.out


QUALITY_CHILD = r'''
import json, sys
from pathlib import Path
from checks import common, quality
from mediadl.media.ffprobe_service import FFprobeService, ProbeResult, StreamInfo

report, mode = Path(sys.argv[1]), sys.argv[2]
source = common.SANDBOX / "source.webm"
source.write_bytes(b"owned input")
probe = ProbeResult(source, duration=10, size=11, bitrate=800_000, streams=[
    StreamInfo(kind="video", codec="h264", width=640, height=360, fps=25,
               pixel_format="yuv420p", bitrate=700_000),
    StreamInfo(index=1, kind="audio", codec="aac", channels=2, bitrate=100_000),
    # The preview's default excludes subtitles, so this real planner must
    # produce a remux command rather than the otherwise valid as-is result.
    StreamInfo(index=2, kind="subtitle", codec="subrip"),
])
# A real _PrepareWorker consumes an FFprobe result. FFmpeg is already the
# check's documented dry-run boundary; neither binary is launched here.
FFprobeService.probe = lambda self, path, **kwargs: probe if mode == "valid" else None
quality.FFMPEG = quality.FFPROBE = Path(sys.executable)
sys.argv = ["checks.quality", str(source)]
code = quality.main()
state = {"code": code, "sandbox": str(common.SANDBOX)}
common.cleanup_sandbox()
state["removed"] = not common.SANDBOX.exists()
report.write_text(json.dumps(state), encoding="utf-8")
'''


@pytest.mark.parametrize("mode", ["valid", "refused"])
def test_quality_body_uses_current_worker_outcome_and_reports_refusal(outer, mode):
    state, output = _body(outer, QUALITY_CHILD, mode)
    assert state["code"] == (0 if mode == "valid" else 1), output
    if mode == "valid":
        assert "аргументы FFmpeg" in output, output
    else:
        assert "СБОЙ" in output, output
    assert state["removed"], output


SERVER_CHILD = r'''
import asyncio, json, os, sys
from pathlib import Path
from aiohttp import web

report, server_root, mode, foreign = Path(sys.argv[1]), sys.argv[2], sys.argv[3], Path(sys.argv[4])
# The explicit inherited diagnostics location represents a deployed server.
# It is itself an outer-fixture directory, never a system path in this test.
os.environ["WATCHSYNC_DIAGNOSTICS_DIR"] = str(foreign)
sys.path.insert(0, server_root)
from app import main as app_main
from checks import server

state = {"served": False}
async def serve_without_listener():
    app = app_main.create_app()
    runner = web.AppRunner(app, shutdown_timeout=1)
    try:
        await runner.setup()
        storage = app[app_main.STORAGE_KEY]
        diagnostics = app[app_main.DIAGNOSTICS_KEY]
        analytics = app[app_main.analytics_api.ANALYTICS_KEY]
        state.update(served=True, uploads=str(storage.root), diagnostics=str(diagnostics.root),
                     analytics=str(analytics.path))
        (storage.root / "owned-probe").write_bytes(b"upload")
        (diagnostics.root / "owned-probe").write_bytes(b"diagnostic")
    finally:
        # The controlled native boundary omits listening only. Keep the real
        # aiohttp lifecycle so its SQLite actor physically closes before the
        # enclosing check removes its sandbox, as web.run_app does in service.
        await runner.cleanup()
    state["analytics_closed"] = analytics.closed
    state["background_done"] = all(task.done() for task in app[app_main.TASKS_KEY])
def serve():
    asyncio.run(serve_without_listener())
app_main.main = serve
sys.argv = ["checks.server"]
if mode == "external":
    sys.argv += ["--uploads", str(foreign)]
try:
    state["code"] = server.main()
except SystemExit as exc:
    state["code"] = exc.code
from checks import sandbox
state["sandbox"] = str(sandbox.ROOT)
sandbox.cleanup()
state["removed"] = not sandbox.ROOT.exists()
report.write_text(json.dumps(state), encoding="utf-8")
'''


@pytest.mark.parametrize("mode", ["default", "external"])
def test_server_body_owns_both_stores_and_preserves_explicit_foreign_folder(outer, mode):
    foreign = outer.root / "foreign-server"
    _write(foreign / "user-report.json", "preserve me")
    before = _snapshot(foreign)
    state, output = _body(outer, SERVER_CHILD, str(ROOT / "server"), mode, str(foreign))
    assert _snapshot(foreign) == before, output
    if mode == "external":
        assert state["code"] != 0 and not state["served"], output
    else:
        assert state["code"] == 0 and state["served"], output
        assert state["analytics_closed"] and state["background_done"], state
        for name in ("uploads", "diagnostics", "analytics"):
            assert Path(state[name]).is_relative_to(Path(state["sandbox"])), state
            assert not Path(state[name]).exists(), state
    assert state["removed"], output


INNO_CHILD = r'''
import json, os, sys
from pathlib import Path

report, expected = Path(sys.argv[1]), Path(sys.argv[2])
os.environ["PATH"] = ""
os.environ["PROGRAMFILES"] = os.environ["PROGRAMFILES(X86)"] = str(expected.parent / "absent")
from checks import common, uninstall
found = uninstall.compiler()
common.cleanup_sandbox()
report.write_text(json.dumps({"found": str(found), "removed": not common.SANDBOX.exists()}), encoding="utf-8")
'''


def test_uninstall_finds_per_user_compiler_after_profile_redirection(outer):
    compiler = Path(outer.env["USERPROFILE"]) / "AppData/Local/Programs/Inno Setup 6/ISCC.exe"
    _write(compiler, "an owned discovery sentinel, never executed")
    before = _snapshot(compiler.parent)
    state, output = _body(outer, INNO_CHILD, str(compiler))
    assert state["found"] == str(compiler), output
    assert _snapshot(compiler.parent) == before
    assert state["removed"], output


ROOM_LAB = r'''
import importlib, json, sys, threading
from pathlib import Path
from types import SimpleNamespace
from checks import common
from PySide6.QtCore import QObject, QRunnable, QTimer, Signal
from mediadl.watch import protocol
from mediadl.watch.room_client import FAILED_WRONG_SERVER
from mediadl.watch.upload_queue import UploadQueue

report, name, mode = Path(sys.argv[1]), sys.argv[2], sys.argv[3]
module = importlib.import_module("checks." + name)
loop = common.Loop()
real_wait = loop.wait_for
source = common.SANDBOX / "input.mp4"
source.write_bytes(b"owned input")
module.parse_arguments = lambda: SimpleNamespace(
    server="wss://owned.invalid/ws", clip=source, fingerprint="sha256:" + "01" * 32,
)
module.require_components = lambda report: True
if name == "media":
    module.probe_duration = lambda path: 10.0
module.Loop = lambda: loop
state = {}
owners = []
release, started, exited = threading.Event(), threading.Event(), threading.Event()

class EndJourney(Exception):
    pass

class Room(QObject):
    failed = Signal(str, str, str)
    sourceReceived = Signal(dict)
    queueItemAdded = Signal(str, str)
    queueAddRejected = Signal(str, str)
    queueChanged = Signal()
    connectionChanged = Signal()
    credentialsChanged = Signal()
    def __init__(self):
        super().__init__()
        self.connected = True
        self.room_code = "owned"
        self.upload_token = "token"
        self.is_host = True
        self.queue = [dict(id="personal", kind=protocol.ITEM_PERSONAL,
                           state=protocol.ITEM_READY, ownerName="Аня", mine=False)]
    def open(self, address, nickname, fingerprint=""):
        if nickname == "Чужой":
            self.connected = False
            if mode == "refused":
                self.failed.emit(FAILED_WRONG_SERVER, "wrong certificate", "")
            elif mode == "other-error":
                self.failed.emit("Нет связи", "connection refused", "")
    def close(self):
        self.connected = False
    def __getattr__(self, name):
        return lambda *args, **kwargs: None

module.RoomClient = Room

class RecordingReport(common.Report):
    def check(self, label, ok, detail=""):
        if label == "с чужим отпечатком не пускает":
            state["accepted"] = bool(ok)
            raise EndJourney()
        if owners:
            return super().check(label, ok, detail)
        # This lab controls remote protocol admission. Only the certificate
        # decision and real pool cleanup are this journey's assertions.
        return True

module.Report = RecordingReport
loop.pump = lambda seconds: None
def wait(condition, seconds=20):
    if owners and owners[0]._closing:
        return real_wait(condition, seconds)
    return False if owners else bool(condition())
loop.wait_for = wait

if name == "room" and mode != "worker":
    module.UploadQueue = lambda *args: SimpleNamespace(
        add_file=lambda path: None, busy=False, begin_shutdown=lambda: None, drained=True,
    )
else:
    class Held(QRunnable):
        def run(self):
            started.set()
            release.wait(3)
            state["root_at_exit"] = common.SANDBOX.exists()
            state["qt_released"] = release.is_set()
            exited.set()

    def create(room, *args):
        owner = UploadQueue(room, None, None)
        owners.append(owner)
        shutdown = owner.begin_shutdown
        def begin_shutdown():
            state["sealed"] = True
            shutdown()
            # Only pumping the real Qt loop can release this physical job.
            QTimer.singleShot(40, release.set)
        owner.begin_shutdown = begin_shutdown
        def add_file(path):
            owner._pool.start(Held())
            assert started.wait(2)
            if name == "room":
                raise EndJourney()
        owner.add_file = add_file
        return owner
    module.UploadQueue = create

try:
    code = module.main()
except EndJourney:
    code = common.Report("exception exit").finish()
finally:
    state["exit_before_finish"] = exited.is_set()
    state["drained_before_finish"] = all(owner.drained for owner in owners)
    state["removed"] = not common.SANDBOX.exists()
    # A RED body may not own the job; release it before the isolated child exits.
    release.set()
    for owner in owners:
        owner.begin_shutdown()
        assert real_wait(lambda: owner.drained, 4)
    common.cleanup_sandbox()
report.write_text(json.dumps(state), encoding="utf-8")
'''


@pytest.mark.parametrize("mode", ["stalled", "other-error", "refused"])
def test_room_body_requires_certificate_refusal_not_silence_or_other_failure(outer, mode):
    state, output = _body(outer, ROOM_LAB, "room", mode)
    assert state["accepted"] is (mode == "refused"), output


@pytest.mark.parametrize("module", ["room", "room_space", "media"])
def test_room_body_drains_physical_upload_pool_before_early_exit_cleanup(outer, module):
    state, output = _body(outer, ROOM_LAB, module, "worker")
    assert state.get("sealed"), output
    assert state["exit_before_finish"] and state["drained_before_finish"], state
    assert state["qt_released"] and state["root_at_exit"], state
    assert state["removed"], output
