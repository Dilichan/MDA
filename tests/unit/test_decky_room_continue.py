"""Render the real QAM panel and invoke the continuation callback."""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

from tests.unit.decky_frontend_test_sources import typescript_package

ROOT = Path(__file__).resolve().parents[2]
NODE = shutil.which("node")
COMPILER = typescript_package(Path(os.environ.get("MDA_TYPESCRIPT_ROOT", ROOT)))

HARNESS = r"""
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const ts = require(process.argv[2]);
const source = fs.readFileSync(path.join(process.argv[1], 'linux/decky/src/index.tsx'), 'utf8');
const code = ts.transpileModule(source, {compilerOptions: {
  module: ts.ModuleKind.CommonJS, jsx: ts.JsxEmit.ReactJSX, target: ts.ScriptTarget.ES2020,
}}).outputText + '\nmodule.exports.__Content = Content;';
const module = {exports: {}};
const commands = [], states = [];
let room = {inRoom: true, connected: true, isHost: false, canControl: false,
            canStartAnyway: true, code: 'ACD-EFG', members: []};
let refused = false;
const callAction = async (action, params) => {
  commands.push([action, params]);
  if (refused) throw Error('continue_unavailable');
  return true;
};
const jsx = (type, props) => ({type, props});
vm.runInNewContext(code, {
  module, exports: module.exports, console,
  require(name) {
    if (name === 'react') return {
      useState: value => [typeof value === 'function' ? value() : value, value => states.push(value)],
      useEffect() {},
    };
    if (name === 'react/jsx-runtime') return {jsx, jsxs: jsx, Fragment: 'Fragment'};
    if (name === '@decky/ui') return {
      ButtonItem: 'ButtonItem', PanelSection: 'PanelSection', PanelSectionRow: 'PanelSectionRow',
      SliderField: 'SliderField', ToggleField: 'ToggleField', TextField: 'TextField',
      staticClasses: {Title: 'title'},
    };
    if (name === '@decky/api') return {
      callable: method => async (action, params) => {
        if (method === 'call') {
          commands.push([action, params]);
          if (refused) throw Error('continue_unavailable');
          return true;
        }
        return {};
      },
      definePlugin: fn => fn,
      routerHook: {addGlobalComponent() {}, removeGlobalComponent() {}},
    };
    if (name === 'react-icons/fa') return {FaUsers: 'FaUsers'};
    if (name === './status') return {
      useStatus: () => ({room}), refreshStatus: async () => {}, setStatusPage() {}, stopStatus() {},
      callAction, setRoomVolume() {},
    };
    if (name === './geometry') return {
      MIN_PICTURE_SHARE: .1, MAX_PICTURE_SHARE: .9, POSITION_LABELS: {}, nextPosition: x => x,
    };
    if (name === './roomWindow') return {
      RoomWindowHost() {}, getRoomFullScreen: () => false,
      closeRoomWindow() {}, useRoomWindowState: () => ({fullscreen: false, layout: {size: .3, position: 'top-left'}}),
      getRoomLayout: () => ({size: .3, position: 'top-left'}),
      setRoomFullScreen() {}, setRoomLayout() {}, setRoomWindow() {}, roomWindowError: () => '',
    };
    throw Error('Unexpected module: ' + name);
  },
});
function nodes(tree, found = []) {
  if (Array.isArray(tree)) tree.forEach(x => nodes(x, found));
  else if (tree && tree.props) { found.push(tree); nodes(tree.props.children, found); }
  return found;
}
const text = tree => typeof tree === 'string' ? tree : Array.isArray(tree)
  ? tree.map(text).join(' ') : tree?.props ? text(tree.props.children) : '';
const buttons = () => nodes(module.exports.__Content()).filter(x => x.type === 'ButtonItem');
const continuation = () => buttons().filter(x => /без ожидания|не дожидаясь/i.test(text(x)));
(async () => {
  assert.equal(continuation().length, 1, 'ready guest has no explicit continuation in QAM');
  const button = continuation()[0];
  assert(!button.props.disabled);
  await button.props.onClick();
  assert.equal(commands.length, 1);
  assert.equal(commands[0][0], 'room.start_anyway');
  assert(!commands.some(x => x[0] === 'room.toggle'), 'QAM sent a second non-atomic PLAY');
  room = {...room, canStartAnyway: false};
  assert(continuation().length === 0 || continuation().every(x => x.props.disabled),
    'QAM offers continuation after server revoked the permission');
  room = {...room, canStartAnyway: true}; refused = true;
  await continuation()[0].props.onClick();
  assert(states.some(value => typeof value === 'string' && value.length > 0),
    'the refused command was silently reported as success');
})().catch(error => {console.error(error); process.exitCode = 1;});
"""


@pytest.mark.skipif(NODE is None or not COMPILER.exists(),
                    reason="Node and installed TypeScript required")
def test_qam_offers_authorized_continuation_and_surfaces_refusal():
    result = subprocess.run([NODE, "-e", HARNESS, str(ROOT), str(COMPILER)],
                            capture_output=True, text=True, timeout=15, check=False)
    assert result.returncode == 0, result.stdout + result.stderr
