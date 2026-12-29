"""Native component contracts and volume ownership in the real rendered plugin.

Actual React owns hooks/effects and actual TypeScript owns commands and status.
The Steam/Decky component boundary is represented by identifiable native props;
these tests make no claim that a physical controller or Steam keyboard was used.
Pinned optional React tooling follows the existing MDA_REACT_TEST_INSTALL=1
opt-in; a normal test run does not install npm dependencies automatically.
"""

from __future__ import annotations

import hashlib
import json
import subprocess
from pathlib import Path

import pytest

from tests.unit.decky_frontend_test_sources import decky_frontend_sources  # noqa: F401
from tests.unit.test_decky_browser_view_lifecycle import (
    NODE,
    TYPESCRIPT,
    react_tooling,  # noqa: F401
)

ROOT = Path(__file__).resolve().parents[2]
CASES = ("native-fields", "native-sliders", "native-latest", "native-fault-scope")


@pytest.fixture(scope="module")
def native_react(request):
    return request.getfixturevalue("react_tooling")


@pytest.mark.parametrize("case", CASES)
def test_native_qam_controls_keep_commands_and_current_room_owner(case, request, native_react):
    source = request.getfixturevalue("decky_frontend_sources")
    harness = Path(__file__).with_name("decky_browser_view_lifecycle.cjs")
    command = [NODE, str(harness), str(TYPESCRIPT), str(native_react), str(source),
               str(source / "roomWindow.tsx"), case, "direct"]
    print("NATIVE_INPUT", json.dumps({"case": case, "source": str(source.resolve()),
          "cwd": str(ROOT), "harness_sha256": hashlib.sha256(harness.read_bytes()).hexdigest(),
          "test_sha256": hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
          "compiler": {"path": str(TYPESCRIPT),
                       "version": json.loads((TYPESCRIPT / "package.json").read_text())["version"],
                       "entry_sha256": hashlib.sha256((TYPESCRIPT / "lib/typescript.js").read_bytes()).hexdigest()},
          "source_sha256": {path.name: hashlib.sha256(path.read_bytes()).hexdigest()
                            for path in source.iterdir() if path.suffix in {".ts", ".tsx"}}}), flush=True)
    done = subprocess.run(command, cwd=ROOT, capture_output=True, text=True,
                          encoding="utf-8", errors="replace", timeout=25, check=False)
    assert done.returncode == 0, done.stdout + done.stderr[-9000:]
    report = json.loads(done.stdout)
    for origin in report["origins"]:
        path = Path(origin["path"])
        assert path.parent == source.resolve(), report
        assert origin["sha256"] == hashlib.sha256(path.read_bytes()).hexdigest()
    assert report["reactVersion"] == "19.1.1"
    assert report["remainingTimers"] == 0
    assert all(view["destroyed"] == 1 for view in report["views"])
    print("NATIVE_REPORT", json.dumps(report), flush=True)
