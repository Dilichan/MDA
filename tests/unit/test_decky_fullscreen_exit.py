"""Run the Decky room-window poll against the shared fullscreen state."""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

from mediadl.watch import browser_player
from tests.unit.decky_frontend_test_sources import typescript_package

ROOT = Path(__file__).resolve().parents[2]
NODE = shutil.which("node")
TYPESCRIPT_ROOT = Path(os.environ.get("MDA_TYPESCRIPT_ROOT", ROOT))
TYPESCRIPT = typescript_package(TYPESCRIPT_ROOT)

_HARNESS = r"""
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const root = process.argv[1];
const ts = require(process.argv[2]);
const source = fs.readFileSync(path.join(root, 'linux/decky/src/roomWindow.tsx'), 'utf8');
const compiled = ts.transpileModule(source, { compilerOptions: {
  module: ts.ModuleKind.CommonJS, jsx: ts.JsxEmit.ReactJSX,
  target: ts.ScriptTarget.ES2020,
}}).outputText + '\nmodule.exports.__state = () => current;';
// Настоящий geometry: окно и панель берут из него раскладку и её пределы.
// Подменён только расчёт места окна — эта проверка не о нём.
const geometry = { exports: {} };
vm.runInNewContext(ts.transpileModule(
  fs.readFileSync(path.join(root, 'linux/decky/src/geometry.ts'), 'utf8'),
  { compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2020 } },
).outputText, { module: geometry, exports: geometry.exports });

const intervals = [], effects = [], slots = [];
let index = 0;
const react = {
  useState(initial) {
    const slot = index++;
    if (!(slot in slots)) slots[slot] = typeof initial === 'function' ? initial() : initial;
    return [slots[slot], value => {
      slots[slot] = typeof value === 'function' ? value(slots[slot]) : value;
    }];
  },
  useRef(value) {
    const slot = index++;
    if (!(slot in slots)) slots[slot] = { current: value };
    return slots[slot];
  },
  useEffect(effect) { effects.push(effect); },
};
const window = {
  Router: { WindowStore: { GamepadUIMainWindowInstance: {
    BrowserWindow: { innerWidth: 854, innerHeight: 534 },
    CreateBrowserView: () => ({ LoadURL() {}, SetBounds() {}, SetVisible() {}, Destroy() {} }),
  } } },
  setInterval(fn, ms) { intervals.push({ fn, ms }); return intervals.length; },
  clearInterval() {},
};
const module = { exports: {} };
const sandbox = {
  module, exports: module.exports, window, console,
  require(name) {
    if (name === '@decky/ui') return {
      findModuleChild: () => undefined, getGamepadNavigationTrees: () => [],
    };
    if (name === 'react') return react;
    if (name === 'react/jsx-runtime') return { jsx: () => null, jsxs: () => null };
    if (name === './geometry') return {
      ...geometry.exports, roomWindowBounds: (screen) => screen,
    };
    throw Error('unexpected module ' + name);
  },
};
vm.runInNewContext(compiled, sandbox);
const roomWindow = module.exports;
let room = { playerUrl: 'http://127.0.0.1/room/A', visible: true,
             fullscreenExitRevision: 0 };
roomWindow.setRoomWindow(room.playerUrl, true, false);
function deliverRoom() {
  index = 0; effects.length = 0;
  roomWindow.RoomWindowHost({ room });
  effects.forEach(effect => effect());
}
deliverRoom();
const flush = () => new Promise(resolve => setImmediate(resolve));

(async () => {
  await flush();
  roomWindow.setRoomFullScreen(true);
  assert.equal(roomWindow.__state().fullscreen, true);
  room = { ...room, fullscreenExitRevision: 1 };
  deliverRoom(); await flush();
  assert.equal(roomWindow.__state().fullscreen, false, 'confirmed exit did not reach host');
  roomWindow.setRoomFullScreen(true);
  deliverRoom(); await flush();
  assert.equal(roomWindow.__state().fullscreen, true, 'duplicate exit was replayed');

  room = { ...room, playerUrl: 'http://127.0.0.1/room/B' };
  deliverRoom(); await flush();
  assert.equal(roomWindow.__state().fullscreen, true,
    'old exit revision was replayed after BrowserView URL rotation');
  room = { ...room, fullscreenExitRevision: 2 };
  deliverRoom(); await flush();
  assert.equal(roomWindow.__state().fullscreen, false,
    'new exit request after URL rotation was lost');

  const panelSource = fs.readFileSync(path.join(root, 'linux/decky/src/index.tsx'), 'utf8');
  const panelCode = ts.transpileModule(panelSource, { compilerOptions: {
    module: ts.ModuleKind.CommonJS, jsx: ts.JsxEmit.ReactJSX,
    target: ts.ScriptTarget.ES2020,
  }}).outputText + '\nmodule.exports.__Content = Content;';
  const panelModule = { exports: {} };
  let panelHook = 0;
  const panelReact = {
    useState(initial) {
      return [typeof initial === 'function' ? initial() : initial, () => {}];
    },
    useEffect() {},
  };
  const jsx = (_type, props) => ({ props });
  vm.runInNewContext(panelCode, {
    module: panelModule, exports: panelModule.exports, console,
    require(name) {
      if (name === '@decky/ui') return {
        ButtonItem: 'ButtonItem', PanelSection: 'PanelSection',
        PanelSectionRow: 'PanelSectionRow', SliderField: 'SliderField',
        staticClasses: { Title: 'title' },
      };
      if (name === '@decky/api') return {
        callable: () => async () => ({}), definePlugin: fn => fn,
        routerHook: { addGlobalComponent() {}, removeGlobalComponent() {} },
      };
      if (name === 'react') return panelReact;
      if (name === 'react/jsx-runtime') return { jsx, jsxs: jsx, Fragment: 'Fragment' };
      if (name === 'react-icons/fa') return { FaUsers: 'FaUsers' };
      if (name === './roomWindow') return roomWindow;
      if (name === './geometry') return geometry.exports;
      if (name === './status') return {
        useStatus: () => ({room: {...room, inRoom: true}}),
        refreshStatus: async () => {}, setStatusPage() {}, stopStatus() {},
      };
      throw Error('unexpected panel module ' + name);
    },
  });
  const text = value => {
    if (typeof value === 'string') return value;
    if (Array.isArray(value)) return value.map(text).join(' ');
    if (value?.props) return text(value.props.children);
    return '';
  };
  function panelText() {
    slots.length = 0; index = 0; panelHook = 0;
    return text(panelModule.exports.__Content());
  }
  assert(panelText().includes('Видео на весь экран'),
    'QAM did not reflect the confirmed fullscreen exit');
  roomWindow.setRoomFullScreen(true);
  assert(panelText().includes('Окно поверх игры'),
    'QAM still showed exit after global fullscreen re-entry');
})().catch(error => { console.error(error); process.exitCode = 1; });
"""


@pytest.mark.skipif(NODE is None or not TYPESCRIPT.exists(),
                    reason="Node.js and TypeScript are needed to run Decky callbacks")
def test_global_room_host_applies_each_exit_once_across_url_rotation() -> None:
    assert NODE is not None
    result = subprocess.run(
        [NODE, "-e", _HARNESS, str(ROOT), str(TYPESCRIPT)],
        capture_output=True, text=True, timeout=10, check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr


_PAGE_HARNESS = r"""
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const source = fs.readFileSync(process.argv[1], 'utf8');
const handlers = {}, intervals = [], reports = [];
const video = {
  currentTime: 0, duration: 10, playbackRate: 1, paused: true,
  readyState: 4, seeking: false, ended: false, volume: 1,
  load() {}, pause() {}, play() { return Promise.resolve(); },
};
let gamepadB = false;
const context = vm.createContext({
  location: { pathname: '/room/token/' },
  document: {
    getElementById: () => video,
    addEventListener: (name, handler) => { handlers[name] = handler; },
  },
  navigator: { getGamepads: () => [{ mapping: 'standard',
    buttons: [{ pressed: false }, { pressed: gamepadB }] }] },
  fetch: async (_url, options) => {
    reports.push(JSON.parse(options.body));
    return { json: async () => ({ sourceRevision: 1, command: 1,
      source: '/media/token/1', volume: 1, speed: 1, paused: true,
      seekRevision: 0, position: 0 }) };
  },
  setInterval: (fn, ms) => { intervals.push({ fn, ms }); return 1; },
  Date, Math, Number, Boolean, String, Array, Promise,
});
vm.runInContext(source, context);
const tick = intervals.find(item => item.ms === 200)?.fn;
assert(tick, 'page report loop did not start');
const flush = () => new Promise(resolve => setImmediate(resolve));

(async () => {
  await flush();
  const session = reports.at(-1).exitSession;
  assert.equal(typeof session, 'string');
  assert.equal(reports.at(-1).exitRequest, 0);
  handlers.dblclick({});
  tick(); await flush();
  assert.equal(reports.at(-1).exitRequest, 1);
  for (const [key, wanted] of [['Escape', 2], ['Backspace', 3], ['BrowserBack', 4]]) {
    let prevented = false;
    handlers.keydown({ key, preventDefault() { prevented = true; } });
    tick(); await flush();
    assert(prevented, key + ' was not consumed');
    assert.equal(reports.at(-1).exitRequest, wanted);
  }
  gamepadB = true;
  tick(); await flush();
  assert.equal(reports.at(-1).exitRequest, 5);
  tick(); await flush();
  assert.equal(reports.at(-1).exitRequest, 5, 'held B repeated the request');
  gamepadB = false;
  tick(); await flush();
  gamepadB = true;
  tick(); await flush();
  assert.equal(reports.at(-1).exitRequest, 6);
  assert(reports.every(report => report.exitSession === session));
})().catch(error => { console.error(error); process.exitCode = 1; });
"""


@pytest.mark.skipif(NODE is None, reason="Node.js is needed to run BrowserPlayer page")
def test_browser_page_reports_double_click_escape_and_gamepad_b(tmp_path: Path) -> None:
    assert NODE is not None
    html = browser_player._PLAYER_HTML.decode("utf-8")
    script = html.split("<script>", 1)[1].split("</script>", 1)[0]
    page = tmp_path / "browser-player.js"
    page.write_text(script, encoding="utf-8")
    result = subprocess.run(
        [NODE, "-e", _PAGE_HARNESS, str(page)],
        capture_output=True, text=True, timeout=10, check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
