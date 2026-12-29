"""Final live-check journeys: folder admission, physical cleanup, theme identity.

Each body executes in the existing infrastructure fixture's isolated child.
The native player boundary is observed and refused; no player host is started.
Qt controllers, metadata jobs, LocalCopy cleanup pools and QML preview are real.
"""

from __future__ import annotations

import pytest

from tests.unit import test_infrastructure_resilience as infrastructure
from tests.unit.test_check_bodies_ownership import _body

infra_source = infrastructure.infra_source
outer = infrastructure.outer


PLAYER_CHILD = r'''
import json, sys
from pathlib import Path
from types import SimpleNamespace
from checks import common, player
from PySide6 import QtGui
from mediadl.media.ffprobe_service import FFprobeService, ProbeResult, StreamInfo
from mediadl.ui.controllers.player_controller import PlayerController
from mediadl.watch import player_proxy

report, mode = Path(sys.argv[1]), sys.argv[2]
count = int(mode) if mode.isdigit() else 3
folder = common.SANDBOX / "folder"
folder.mkdir()
for i in range(count):
    (folder / f"episode{i + 1}.mp4").write_bytes(b"owned clip")
(folder / "noise.txt").write_bytes(b"not a clip")
(folder / "nested").mkdir()
for i in range(3):
    (folder / "nested" / f"ignored{i}.mp4").write_bytes(b"not an immediate child")
argument = folder.relative_to(Path.cwd()) if mode == "3" else folder
player.parse_arguments = lambda: SimpleNamespace(folder=argument, link="https://example.invalid/clip")
player.require_components = lambda report: True
state = {"admissions": 0, "controllers": 0, "apps": 0}
applications, owners = [], []
ActualGui = QtGui.QGuiApplication
class Gui(ActualGui):
    def __init__(self, *args):
        super().__init__(*args)
        state["apps"] += 1
        applications.append(self)
QtGui.QGuiApplication = Gui

def probe(self, path, **kwargs):
    if mode == "shrunk" and path.stem == "episode3":
        path.unlink()
    return ProbeResult(path, duration=5, size=10, streams=[
        StreamInfo(kind="video", codec="h264", width=640, height=360, fps=25),
        StreamInfo(index=1, kind="audio", codec="aac", channels=2),
    ])
FFprobeService.probe = probe

def construct(*args, **kwargs):
    owner = PlayerController(*args, **kwargs)
    owners.append(owner)
    state["controllers"] += 1
    def admission():
        state["admissions"] += 1
        return False
    # The controller and its real async folder/metadata admission execute;
    # this is the native-process boundary, never a fake playback proof.
    owner._ensure_player = admission
    return owner
player.PlayerController = construct
player_proxy.PlayerProcess.start = lambda *args: (_ for _ in ()).throw(AssertionError("native host forbidden"))

class EndJourney(Exception):
    pass
class Report(common.Report):
    def check(self, name, ok, detail=""):
        result = super().check(name, ok, detail)
        if name == "порядок как в проводнике":
            if mode == "3":
                assert common.Loop().wait_for(lambda: state["admissions"] > 0, 5)
            raise EndJourney()
        return result
player.Report = Report
try:
    try:
        state["code"] = player.main()
    except EndJourney:
        state["code"] = common.Report("bounded admission control").finish()
    state["names"] = [row["title"] for row in owners[0].playlist] if owners else []
    state["drained_at_return"] = all(owner.drained for owner in owners)
    state["removed"] = not common.SANDBOX.exists()
finally:
    # The historical body omits registration: the outer fixture still owns it.
    if owners:
        loop = common.Loop()
        for owner in owners:
            owner.begin_shutdown()
            assert loop.wait_for(lambda: owner.drained, 5)
    common.cleanup_sandbox()
report.write_text(json.dumps(state), encoding="utf-8")
'''


@pytest.mark.parametrize("mode", ["1", "2", "3", "shrunk"])
def test_player_body_requires_three_candidates_and_rechecks_actual_metadata(outer, mode):
    state, output = _body(outer, PLAYER_CHILD, mode)
    if mode in {"1", "2"}:
        assert state["code"] != 0, output
        assert state["apps"] == state["controllers"] == state["admissions"] == 0, state
    elif mode == "shrunk":
        assert len(state["names"]) == 2, state
        assert state["code"] != 0, output
        assert state["drained_at_return"], state
    else:
        assert len(state["names"]) == 3 and state["code"] == 0, output
        assert state["admissions"] > 0, "positive control did not reach native admission"
        assert state["drained_at_return"], state
    assert state["removed"], state


LEAKS_CHILD = r'''
import json, sys, threading
from pathlib import Path
from checks import common, leaks
from PySide6.QtCore import QTimer
from mediadl.watch import local_copy
from mediadl.ui.controllers import player_controller

report, mode = Path(sys.argv[1]), sys.argv[2]
leaks.require_components = lambda report: True
owners = []
state = {"premature_measure": False, "trim_exits": [], "heartbeat": 0}
release = threading.Event()
original_class = player_controller.PlayerController
original_copy = local_copy.LocalCopy
original_trim = local_copy.trim_cache
original_snapshot = leaks.snapshot

def track(owner):
    owners.append(owner)
    begin = owner.begin_shutdown
    def shutdown(*args, **kwargs):
        # The timer must execute in GUI while the worker remains physically held.
        def unblock():
            state["heartbeat"] += 1
            release.set()
        QTimer.singleShot(80, unblock)
        return begin(*args, **kwargs)
    owner.begin_shutdown = shutdown
    return owner
def control(*args, **kwargs):
    return track(original_class(*args, **kwargs))
def copy(*args, **kwargs):
    return track(original_copy(*args, **kwargs))
player_controller.PlayerController = control
local_copy.LocalCopy = copy

def trim(*args, **kwargs):
    if kwargs.get("keep") == 0:
        release.wait(3)
        state["trim_exits"].append({"root": common.SANDBOX.exists(), "released": release.is_set()})
    return original_trim(*args, **kwargs)
local_copy.trim_cache = trim
def snapshot():
    if any(getattr(owner, "_shutdown_started", False) for owner in owners):
        state["premature_measure"] |= not all(owner.drained for owner in owners)
    return original_snapshot()
leaks.snapshot = snapshot

folder = local_copy.new_copy_dir()
folder.mkdir(parents=True)
media = folder / "clip.mp4"
media.write_bytes(b"owned cached video")
local_copy.remember_copy(folder, media, "https://example.invalid/clip", "owned cached clip")
sample = common.SANDBOX / "sample.mp4"
sample.write_bytes(b"source boundary is not played")
sys.argv = ["checks.leaks", "--rounds", "1", "--clip", str(sample)]
leaks.cycle_temp_churn = lambda loop: None
leaks.cycle_local_cancel = lambda *args: True
def cycle(control, loop, clip, report):
    if mode == "early":
        report.check("controlled early refusal", False)
        return False
    return True
leaks.cycle_player_window = cycle
try:
    state["code"] = leaks.main()
    state["drained_at_return"] = all(owner.drained for owner in owners)
    state["removed"] = not common.SANDBOX.exists()
finally:
    # Recover deliberately unowned historical work before the isolated child exits.
    release.set()
    loop = common.Loop()
    for owner in owners:
        owner.begin_shutdown()
        assert loop.wait_for(lambda: owner.drained, 5)
    common.cleanup_sandbox()
report.write_text(json.dumps(state), encoding="utf-8")
'''


@pytest.mark.parametrize("mode", ["normal", "early"])
def test_leaks_body_waits_for_real_cache_cleanup_before_measure_and_early_exit(outer, mode):
    state, output = _body(outer, LEAKS_CHILD, mode)
    assert state["code"] == (0 if mode == "normal" else 1), output
    assert state["drained_at_return"] and state["removed"], state
    assert not state["premature_measure"], state
    assert state["trim_exits"] and state["heartbeat"] > 0, state
    assert all(item["root"] and item["released"] for item in state["trim_exits"]), state


THEME_CHILD = r'''
import json, sys
from pathlib import Path
from checks import common, theme
from PySide6.QtCore import QTimer
from PySide6.QtGui import QGuiApplication
from PySide6.QtQml import QQmlApplicationEngine
from mediadl.config.theme import BUILTIN_NAME
from mediadl.utils import paths

report, mode = Path(sys.argv[1]), sys.argv[2]
app = QGuiApplication([])
name = BUILTIN_NAME if mode == "builtin" else "owned-custom"
if mode in {"valid", "broken", "watch-broken"}:
    folder = paths.themes_dir() / name
    folder.mkdir(parents=True)
    (folder / "theme.json").write_text('{broken' if mode == "broken" else '{"title":"Owned valid theme"}', encoding="utf-8")
state = {"loaded": []}
load = QQmlApplicationEngine.load
def observe(engine, url):
    result = load(engine, url)
    state["loaded"].append(engine.rootContext().contextProperty("checkPack"))
    if mode == "watch-broken":
        controller = engine.singletonInstance("MdaTheme", "ThemeSource")
        def break_and_close():
            (folder / "theme.json").write_text('{broken', encoding="utf-8")
            # The real watch callback calls this same controller method.
            controller.reload()
            state["after_reload"] = controller.pack
            app.quit()
        QTimer.singleShot(0, break_and_close)
    return result
QQmlApplicationEngine.load = observe
if mode != "watch-broken":
    QTimer.singleShot(0, app.quit)
state["code"] = theme.window(name, True, common.Report("theme identity"))
state["removed"] = not common.SANDBOX.exists()
report.write_text(json.dumps(state), encoding="utf-8")
'''


@pytest.mark.parametrize("mode", ["builtin", "valid", "missing", "broken", "watch-broken"])
def test_theme_window_body_distinguishes_requested_pack_from_product_fallback(outer, mode):
    # showcase.qml imports its real components relative to this complete owned
    # source tree. The checks themselves still come from infra_source's archive.
    infrastructure._source_install(outer)
    state, output = _body(outer, THEME_CHILD, mode)
    if mode in {"builtin", "valid"}:
        assert state["code"] == 0, output
        assert len(state["loaded"]) == 1, state
        assert state["loaded"][0] == ("default" if mode == "builtin" else "owned-custom"), state
    elif mode == "watch-broken":
        assert state["loaded"] == ["owned-custom"] and state["after_reload"] == "default", state
        assert state["code"] != 0, output
    else:
        assert state["code"] != 0, output
        assert not state["loaded"], "fallback preview must refuse before presenting the wrong pack"
    assert state["removed"], output
