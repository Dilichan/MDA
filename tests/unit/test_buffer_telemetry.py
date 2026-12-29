"""Native IPC and actual page JS report a continuous, dated media reserve."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from types import SimpleNamespace

import pytest
from PySide6.QtCore import QCoreApplication

from mediadl.watch import browser_player
from mediadl.watch import player_ipc as ipc
from mediadl.watch import player_proxy as proxy_module
from mediadl.watch.browser_player import BrowserPlayer
from mediadl.watch.player_host import PlayerHost
from mediadl.watch.player_proxy import PlayerProcess
from tests.unit.player_fakes import detached_host

NODE = shutil.which("node")


@pytest.fixture
def now(monkeypatch):
    QCoreApplication.instance() or QCoreApplication([])
    seconds = [100.0]
    timer = SimpleNamespace(
        monotonic=lambda: seconds[0],
        monotonic_ns=lambda: int(seconds[0] * 1_000_000_000),
    )
    monkeypatch.setattr(browser_player, "time", timer)
    monkeypatch.setattr(proxy_module, "time", timer)
    return seconds


def native_state(player, *, ahead=4.0, known=True, sample_ms=100_000, **extra):
    player._handle({
        "t": ipc.STATE, ipc.APPLIED_NUMBER: player._commands,
        "position": 40.0, "duration": 200.0, "ready": True,
        "paused": False, "seeking": False, "seekable": True,
        "sample_mono_ms": sample_ms, "cache_duration": ahead,
        "cache_known": known, **extra,
    })


def test_native_ipc_preserves_zero_vs_unknown_and_the_sample_time(now, monkeypatch):
    player = PlayerProcess()
    player._authorised = True
    monkeypatch.setattr(player, "_send", lambda *_args, **_fields: None)
    assert player.buffer_sample is None
    native_state(player)
    measured = player.buffer_sample
    assert measured is not None
    assert measured.ahead_seconds == pytest.approx(4.0)
    assert measured.measured_at == pytest.approx(100.0)
    now[0] = 100.4
    assert player.buffer_sample.measured_at == pytest.approx(100.0)
    native_state(player, ahead=0.0, sample_ms=100_400)
    assert player.buffer_sample.ahead_seconds == 0.0
    native_state(player, known=False, sample_ms=100_400)
    assert player.buffer_sample is None


@pytest.mark.parametrize("action", ["seek", "pause", "unload", "suspend", "behind", "invalid"])
def test_native_old_buffer_cannot_survive_new_command_or_invalid_report(now, monkeypatch, action):
    player = PlayerProcess()
    player._authorised = True
    monkeypatch.setattr(player, "_send", lambda *_args, **_fields: None)
    native_state(player)
    assert player.buffer_sample is not None
    if action == "seek":
        assert player.seek(50.0, exact=True)
    elif action == "pause":
        player.set_paused(True)
    elif action == "unload":
        player.unload()
    elif action == "suspend":
        player.system_suspend()
    elif action == "behind":
        player._commands += 1
        native_state(player, ahead=99.0, applied=player._commands - 1)
    else:
        native_state(player, ahead=float("nan"))
    assert player.buffer_sample is None


@pytest.mark.usefixtures("player_host_owners")
def test_player_host_forwards_cache_availability_in_the_existing_state(monkeypatch):
    QCoreApplication.instance() or QCoreApplication([])
    host = detached_host("test-token", PlayerHost)
    host._player = SimpleNamespace(
        position=100.0, duration=200.0, paused=False, ready=True, finished=False,
        buffering=False, seeking=False, seekable=True, cache_duration=0.0,
        cache_known=True, cache_speed=1_000.0, text_subtitles=0, loading=False,
        sample_mono_ms=100_000, effective_speed=1.0,
        buffer_sample=SimpleNamespace(ahead_seconds=0.0, measured_at=100.0),
        shutdown=lambda: None,
    )
    sent = []
    monkeypatch.setattr(host, "_send", lambda kind, **fields: sent.append({"t": kind, **fields}))
    for method in ("_hide_if_not_wanted", "_refresh_aspect", "_keep_window_in_place"):
        monkeypatch.setattr(host, method, lambda: None)
    host._send_state()
    assert len(sent) == 1
    assert sent[0]["cache_known"] is True
    assert sent[0]["cache_duration"] == 0.0
    assert sent[0]["sample_mono_ms"] == 100_000


def browser_report(player, *, ahead=2.5, probe=None, state=None, **extra):
    state = state or player.web_state()
    player.accept_report({
        "sourceRevision": state["sourceRevision"], "command": state["command"],
        "position": 5.0, "duration": 200.0, "paused": False, "ready": True,
        "bufferedAhead": ahead,
        "bufferedAfterMs": state.get("bufferProbeMs") if probe is None else probe,
        **extra,
    })


def test_browser_probe_bounds_measurement_age_without_assuming_js_clock(now):
    player = BrowserPlayer()
    state = player.web_state()
    assert isinstance(state["bufferProbeMs"], int)
    assert state["bufferProbeMs"] == 100_000
    now[0] += 0.4
    browser_report(player, state=state)
    measured = player.buffer_sample
    assert measured is not None
    assert measured.ahead_seconds == pytest.approx(2.5)
    assert measured.measured_at == pytest.approx(100.0)
    assert now[0] - measured.measured_at >= 0.4 - 1e-6


@pytest.mark.parametrize("ahead,probe", [
    (None, 100_000), (-0.1, 100_000), (float("nan"), 100_000),
    (float("inf"), 100_000), (2.0, 0), (2.0, 200_000),
])
def test_browser_invalid_or_unavailable_buffer_is_not_a_measured_zero(now, ahead, probe):
    player = BrowserPlayer()
    browser_report(player, ahead=ahead, probe=probe)
    assert player.buffer_sample is None


@pytest.mark.parametrize("action", ["seek", "pause", "unload", "suspend", "source"])
def test_browser_old_range_is_invalidated_by_lifecycle(now, action):
    player = BrowserPlayer()
    browser_report(player)
    assert player.buffer_sample is not None
    old = player.web_state()
    if action == "seek":
        assert player.seek(50.0, exact=True)
    elif action == "pause":
        player.set_paused(True)
    elif action == "unload":
        player.unload()
    elif action == "suspend":
        player.system_suspend()
    else:
        player.load("http://127.0.0.1:12345/another/media")
    assert player.buffer_sample is None
    browser_report(player, state=old, ahead=99.0)
    assert player.buffer_sample is None, "late previous-generation report restored an old stock"


_PAGE_HARNESS = r"""
const vm = require('vm');
const fs = require('fs');
const script = fs.readFileSync(process.argv[2], 'utf8');
const ranges = JSON.parse(process.argv[3]);
const mode = process.argv[4];
const reports = [], timers = [];
const video = {
  src: '', currentTime: 5, duration: 200, paused: false, readyState: 4,
  seeking: false, ended: false, playbackRate: 1, volume: 1,
  load(){}, pause(){this.paused = true}, play(){return Promise.resolve()},
};
if (mode !== 'missing') video.buffered = {
  length: ranges.length,
  start(i){ if(mode === 'throw')throw Error('TimeRanges changed'); return ranges[i][0] },
  end(i){ return ranges[i][1] },
};
const state = {
  sourceRevision: 1, seekRevision: 1, command: 1,
  source: 'http://127.0.0.1:12345/t/media', position: 5,
  paused: false, speed: 1, volume: 1, bufferProbeMs: 123456,
};
const context = vm.createContext({
  location: {pathname: '/room/test/'},
  document: {getElementById: () => video, addEventListener(){}},
  fetch: async (_url, options) => {
    reports.push(JSON.parse(options.body)); return {json: async () => state};
  },
  setInterval: (fn) => {timers.push(fn)}, console,
});
(async () => {
  vm.runInContext(script, context);
  await new Promise(setImmediate);
  for (let i = 0; i < 5; i++) {timers[0](); await new Promise(setImmediate)}
  process.stdout.write(JSON.stringify({reports, timers: timers.length, pitch: video.preservesPitch}));
})().catch(error => {console.error(error); process.exitCode = 1});
"""


@pytest.mark.skipif(NODE is None, reason="node executes the real BrowserView page script")
@pytest.mark.parametrize("ranges,mode,expected", [
    ([[0, 4], [5, 7], [8, 20]], "normal", 2.0),
    ([[0, 4], [8, 20]], "normal", 0.0),
    ([], "normal", 0.0),
    ([[0, 20]], "missing", None),
    ([[0, 20]], "throw", None),
])
def test_real_page_reports_only_the_continuous_range_without_an_extra_timer(
    tmp_path, ranges, mode, expected,
):
    found = re.search(r"<script>(.*?)</script>", browser_player._PLAYER_HTML.decode(), re.S)
    assert found
    page, harness = tmp_path / "page.js", tmp_path / "harness.js"
    page.write_text(found.group(1), encoding="utf-8")
    harness.write_text(_PAGE_HARNESS, encoding="utf-8")
    done = subprocess.run(
        [NODE, str(harness), str(page), json.dumps(ranges), mode],
        capture_output=True, text=True, timeout=5, check=False,
    )
    assert done.returncode == 0, done.stderr
    result = json.loads(done.stdout)
    assert result["timers"] == 1, "buffer telemetry added a new polling loop"
    assert result["pitch"] is True
    assert len(result["reports"]) >= 2
    report = result["reports"][-1]
    assert report["bufferedAhead"] == expected
    assert report["bufferedAfterMs"] == 123456
