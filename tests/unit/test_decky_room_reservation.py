"""Exercise the Decky room controls without building the plugin bundle."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

INDEX = Path(__file__).resolve().parents[2] / "linux/decky/src/index.tsx"
NODE = shutil.which("node")

_HARNESS = r"""
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const source = fs.readFileSync(process.argv[1], 'utf8');

const reserved = source.match(/const roomReserved\s*=\s*([^;]+);/);
assert(reserved, 'Decky does not derive the reserved room state');
const create = source.match(
  /\{([^{}]+?)&&\s*<>\s*\n\s*<PanelSectionRow><ButtonItem layout="below" onClick=/
);
assert(create, 'room creation controls have no shared visibility condition');
const controls = source.slice(create.index, source.indexOf('</>}', create.index));
for (const action of ['room.create', 'room.join', 'room.join_public']) {
  assert(controls.includes(`act("${action}"`), `${action} escaped the shared guard`);
}
const cancel = source.match(
  /\{([^{}]+?)&&\s*\n\s*<PanelSectionRow><ButtonItem layout="below" onClick=\{\(\) => act\("room.leave"\)\}>(?:<span\b[^>]*>)?Отменить ожидание комнаты/
);
assert(cancel, 'waiting room has no cancel control');

function visible(room, predicate) {
  return vm.runInNewContext(
    `const roomReserved = ${reserved[1]}; Boolean(${predicate})`, {room}
  );
}
for (const room of [
  {inRoom: true, reserved: true, code: 'ABC-123'},
  {inRoom: false, reserved: true, code: 'ABC-123'},
  {inRoom: false, reserved: true, code: ''},
  {inRoom: false, code: 'ABC-123'}, // Older local API snapshot.
]) {
  assert.equal(visible(room, create[1]), false, 'reserved room permits replacement');
}
assert.equal(visible({inRoom: false, reserved: true, code: 'ABC-123'}, cancel[1]), true);
const available = {inRoom: false, reserved: false, code: ''};
// RoomClient emits the same cleared snapshot after a refusal or explicit leave.
assert.equal(visible(available, create[1]), true, 'room controls did not recover');
assert.equal(visible(available, cancel[1]), false, 'stale waiting control remains');
"""


@pytest.mark.skipif(NODE is None, reason="Node.js нужен для исполнения Decky conditions")
def test_decky_room_controls_follow_reservation_and_recover_after_refusal() -> None:
    completed = subprocess.run(
        [NODE, "-e", _HARNESS, str(INDEX)],
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    assert completed.returncode == 0, completed.stdout + completed.stderr
