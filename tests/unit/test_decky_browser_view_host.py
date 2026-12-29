"""Exercise Steam's BrowserView lookup through the actual Decky room host."""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

from tests.unit.decky_frontend_test_sources import typescript_package

ROOT = Path(__file__).resolve().parents[2]
NODE = shutil.which("node")
TYPESCRIPT_ROOT = Path(os.environ.get("MDA_TYPESCRIPT_ROOT", ROOT))
TYPESCRIPT = typescript_package(TYPESCRIPT_ROOT)
SOURCE = Path(os.environ.get(
    "MDA_ROOM_WINDOW_SOURCE", ROOT / "linux" / "decky" / "src" / "roomWindow.tsx",
))
# Модуль geometry рядом с проверяемым roomWindow; у старой копии без него —
# текущий модуль проекта.
GEOMETRY = SOURCE.with_name("geometry.ts")
if not GEOMETRY.exists():
    GEOMETRY = ROOT / "linux" / "decky" / "src" / "geometry.ts"

_HARNESS = r"""
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const ts = require(process.argv[4]);
const source = fs.readFileSync(process.argv[2], 'utf8');
const compiled = ts.transpileModule(source, { compilerOptions: {
  module: ts.ModuleKind.CommonJS, jsx: ts.JsxEmit.ReactJSX,
  target: ts.ScriptTarget.ES2020,
}}).outputText;
// Настоящий geometry: roomWindow при загрузке берёт из него раскладку по
// умолчанию и проверку сохранённой. Подменён только расчёт места окна, чтобы
// SetBounds показывал размер главного окна Steam без полей и раскладки.
const geometry = { exports: {} };
vm.runInNewContext(ts.transpileModule(fs.readFileSync(process.argv[3], 'utf8'), {
  compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2020 },
}).outputText, { module: geometry, exports: geometry.exports });

function exercise(label, storePath, available) {
  const calls = { create: 0, load: [], bounds: [], visible: [] };
  const view = {
    LoadURL(url) { calls.load.push(url); },
    SetBounds(...bounds) { calls.bounds.push(bounds); },
    SetVisible(value) { calls.visible.push(value); },
    Destroy() {},
  };
  const main = {
    BrowserWindow: { innerWidth: 1280, innerHeight: 800 },
    ...(available ? { CreateBrowserView() { calls.create++; return view; } } : {}),
  };
  const window = { setInterval() { return 1; }, clearInterval() {} };
  if (storePath === 'router') window.Router = { WindowStore: {
    GamepadUIMainWindowInstance: main,
  } };
  if (storePath === 'steam-router') window.SteamUIStore = { Router: { WindowStore: {
    GamepadUIMainWindowInstance: main,
  } } };
  if (storePath === 'steam-window-store') window.SteamUIStore = { m_WindowStore: {
    GamepadUIMainWindowInstance: main,
  } };
  const slots = [], effects = [];
  let index = 0;
  const react = {
    useState(initial) {
      const slot = index++;
      if (!(slot in slots)) slots[slot] = typeof initial === 'function' ? initial() : initial;
      return [slots[slot], value => {
        slots[slot] = typeof value === 'function' ? value(slots[slot]) : value;
      }];
    },
    useRef(initial) {
      const slot = index++;
      if (!(slot in slots)) slots[slot] = { current: initial };
      return slots[slot];
    },
    useEffect(callback) { effects.push(callback); },
  };
  const module = { exports: {} };
  vm.runInNewContext(compiled, {
    module, exports: module.exports, window, console,
    require(name) {
      if (name === '@decky/ui') return {
        findModuleChild: () => undefined, getGamepadNavigationTrees: () => [],
      };
      if (name === 'react') return react;
      if (name === 'react/jsx-runtime') return { jsx: () => null, jsxs: () => null };
      if (name === './geometry') return {
        ...geometry.exports, roomWindowBounds: screen => screen,
      };
      throw Error('unexpected module ' + name);
    },
  });
  const roomWindow = module.exports;
  const url = 'http://127.0.0.1/room/test';
  const error = roomWindow.setRoomWindow(url, true, false);
  if (!available) {
    assert.match(error, /BrowserView/, label);
    assert.equal(calls.create, 0, label);
    return;
  }
  assert.equal(error, '', label + ' rejected available BrowserView');
  for (let render = 0; render < 2; render++) {
    index = 0;
    effects.length = 0;
    roomWindow.RoomWindowHost({ room: { playerUrl: url, visible: true } });
    for (const effect of effects) effect();
  }
  assert.equal(calls.create, 1, label + ' did not create one BrowserView');
  assert.deepEqual(calls.load, [url], label + ' did not load the current page');
  assert.deepEqual(calls.bounds.at(-1), [0, 0, 1280, 800],
    label + ' used a fallback size instead of Steam main window');
  assert.equal(calls.visible.at(-1), true, label + ' did not show BrowserView');
}

exercise('Deck SteamUIStore.m_WindowStore', 'steam-window-store', true);
exercise('legacy Router.WindowStore', 'router', true);
exercise('legacy SteamUIStore.Router.WindowStore', 'steam-router', true);
exercise('no main window', 'none', false);
exercise('main window without BrowserView', 'steam-window-store', false);
"""


@pytest.mark.skipif(NODE is None or not TYPESCRIPT.exists(),
                    reason="Node.js and TypeScript are needed to run Decky callbacks")
def test_room_host_uses_available_steam_browser_view() -> None:
    assert NODE is not None
    result = subprocess.run(
        [NODE, "-e", _HARNESS, str(ROOT), str(SOURCE), str(GEOMETRY), str(TYPESCRIPT)],
        capture_output=True, text=True, timeout=10, check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
