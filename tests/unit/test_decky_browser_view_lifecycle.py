"""Run the real RoomWindowHost with React's actual passive effect scheduler.

Optional tooling follows the existing executable Decky checks. Set
MDA_REACT_TEST_ROOT to a node_modules directory containing React 19.1.1 and
react-test-renderer 19.1.1. For an isolated diagnostic run only,
MDA_REACT_TEST_INSTALL=1 installs pinned tooling into the pytest temporary root;
scripts/test.ps1 owns that root and its cleanup, including npm's cache.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

from tests.unit.decky_frontend_test_sources import (
    decky_frontend_sources,  # noqa: F401
    typescript_package,
)

ROOT = Path(__file__).resolve().parents[2]
TOOLS_ROOT = Path(os.environ.get("MDA_TYPESCRIPT_ROOT", ROOT))
TYPESCRIPT = typescript_package(TOOLS_ROOT)
SOURCE = Path(os.environ.get(
    "MDA_ROOM_WINDOW_SOURCE", ROOT / "linux/decky/src/roomWindow.tsx",
))
NODE = shutil.which("node")
FRONTEND = ROOT / "linux/decky/src"


@pytest.fixture(scope="module", autouse=True)
def exact_frontend(request):
    global SOURCE, FRONTEND
    previous = SOURCE
    FRONTEND = request.getfixturevalue("decky_frontend_sources")
    if FRONTEND != ROOT / "linux/decky/src":
        SOURCE = FRONTEND / "roomWindow.tsx"
    try:
        yield
    finally:
        SOURCE = previous


@pytest.fixture(scope="module")
def react_tooling(tmp_path_factory):
    if NODE is None or not TYPESCRIPT.is_dir():
        pytest.skip("Node.js and TypeScript are needed for the real React host")
    configured = os.environ.get("MDA_REACT_TEST_ROOT")
    modules = Path(configured) if configured else TOOLS_ROOT / "linux/decky/node_modules"
    if not (modules / "react-test-renderer/package.json").is_file():
        if os.environ.get("MDA_REACT_TEST_INSTALL") != "1":
            pytest.skip("react-test-renderer is optional; see this module's tooling instructions")
        npm = shutil.which("npm.cmd") or shutil.which("npm")
        assert npm is not None, "npm is needed for explicitly requested temporary test tooling"
        prefix = tmp_path_factory.mktemp("decky-react")
        environment = {**os.environ, "npm_config_cache": str(prefix / "npm-cache"),
                       "npm_config_update_notifier": "false"}
        installed = subprocess.run(
            [npm, "install", "--prefix", str(prefix), "--ignore-scripts", "--no-audit",
             "--no-fund", "--package-lock=false", "--save-exact", "react@19.1.1",
             "react-test-renderer@19.1.1", "react-is@19.1.1", "scheduler@0.26.0"],
            capture_output=True, text=True, timeout=120, check=False, env=environment,
        )
        assert installed.returncode == 0, installed.stdout + installed.stderr
        modules = prefix / "node_modules"
    for name in ("react", "react-test-renderer"):
        manifest = json.loads((modules / name / "package.json").read_text(encoding="utf-8"))
        assert manifest["version"] == "19.1.1", f"unverified {name} scheduler version"
    return modules


def run_lifecycle(react_tooling, mode, shape="direct"):
    result = subprocess.run(
        [NODE, str(Path(__file__).with_name("decky_browser_view_lifecycle.cjs")),
         str(TYPESCRIPT), str(react_tooling), str(FRONTEND),
         str(SOURCE), mode, shape],
        capture_output=True, text=True, encoding="utf-8", timeout=20, check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    report = json.loads(result.stdout)
    if directory := os.environ.get("MDA_DECKY_REPORT_DIRECTORY"):
        target = Path(directory)
        target.mkdir(parents=True, exist_ok=True)
        (target / f"{mode}-{shape}.json").write_text(
            json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8",
        )
    assert report["sourceSha256"] == hashlib.sha256(SOURCE.read_bytes()).hexdigest()
    for origin in report["origins"]:
        path = Path(origin["path"])
        assert path.parent == FRONTEND.resolve(), report
        assert origin["sha256"] == hashlib.sha256(path.read_bytes()).hexdigest(), report
    assert report["remainingTimers"] == 0, report
    assert all(view["destroyed"] == 1 for view in report["views"]), report
    return report


def test_renderer_flushes_passive_cleanup_before_setup_and_then_state_updates(react_tooling):
    report = run_lifecycle(react_tooling, "effect-order")
    assert report["effectOrder"] == [
        "render:B:0", "cleanup:first:A", "cleanup:second:A",
        "setup:first:B:0", "setup:second:B:0", "render:B:1",
    ]


@pytest.mark.parametrize("shape", ["direct", "wrapped"])
def test_same_source_and_visibility_reuse_one_loaded_browser_view(react_tooling, shape):
    report = run_lifecycle(react_tooling, "stable", shape)
    assert len(report["views"]) == 1, report
    assert report["views"][0]["loads"] == [report["urlA"]], report
    assert report["views"][0]["visible"][-3:] == [False, True, False], report


@pytest.mark.parametrize("shape", ["direct", "wrapped"])
def test_rotated_source_is_loaded_once_in_the_replacement_browser_view(react_tooling, shape):
    report = run_lifecycle(react_tooling, "rotate", shape)
    assert len(report["views"]) == 2, report
    old, replacement = report["views"]
    assert replacement["loads"] == [report["urlB"]], (
        "URL rotation created a blank replacement BrowserView; " + json.dumps(report)
    )
    assert old["loads"] == [report["urlA"]], (
        "the retired BrowserView consumed the replacement's source; " + json.dumps(report)
    )
    assert replacement["visible"][-2:] == [True, False], report


@pytest.mark.parametrize("shape", ["direct", "wrapped"])
def test_late_status_from_an_unmounted_host_cannot_revive_its_browser_view(react_tooling, shape):
    report = run_lifecycle(react_tooling, "late-status", shape)
    assert report["afterLateReply"] == report["beforeLateReply"], report
    assert len(report["views"]) == 2, report
    assert [view["loads"] for view in report["views"]] == [[report["urlA"]], [report["urlB"]]], report


@pytest.mark.parametrize("shape", ["direct", "wrapped"])
def test_real_qam_four_corners_storage_panels_and_fullscreen_share_one_native_owner(react_tooling, shape):
    report = run_lifecycle(react_tooling, "qam-layout", shape)
    qam = report["qam"]
    assert qam["cycle"] == [
        {"layout": {"position": "bottom-left", "size": 0.42}, "bounds": [20, 312, 359, 202]},
        {"layout": {"position": "top-left", "size": 0.42}, "bounds": [20, 20, 359, 202]},
        {"layout": {"position": "top-right", "size": 0.42}, "bounds": [475, 20, 359, 202]},
        {"layout": {"position": "bottom-right", "size": 0.42}, "bounds": [475, 312, 359, 202]},
    ], qam
    assert qam["resized"] == {"layout": {"position": "bottom-right", "size": 0.5},
                              "bounds": [407, 274, 427, 240]}, qam
    assert qam["bothQams"] == ["Окно: вверху слева"] * 2, qam
    assert qam["panelBounds"] == [120, 20, 427, 240], qam
    assert qam["fullscreenBounds"] == [100, 0, 604, 334], qam
    assert qam["keyboardFallbackBounds"] == [100, 0, 604, 294], qam
    assert qam["fullscreenControls"] == {"place": True, "size": True}, qam
    assert qam["exitBounds"] == [120, 20, 427, 240], qam
    assert qam["exitControls"] == {"place": False, "size": False}, qam
    assert qam["hiddenPanelBounds"] == [20, 20, 427, 240], qam
    assert qam["afterLateStatus"] == {"position": "top-left", "size": 0.5}, qam
    assert qam["reloaded"] == {"label": "Окно: вверху слева", "size": 50,
                               "bounds": [20, 20, 427, 240]}, qam
    assert qam["migrated"] == {"label": "Окно: внизу слева", "size": 55,
                               "bounds": [20, 250, 470, 264]}, qam
    assert qam["afterMigrationClick"] == {"position": "top-left", "size": 0.55}, qam
    assert qam["reloadWroteStorage"] is False, qam
    assert qam["storageKeys"] == ["mda.roomWindow.layout"], qam
    assert qam["rpcMethods"] == ["status"] * 5, qam
    assert len(report["views"]) == 3, report
    assert all(view["loads"] == [report["urlA"]] for view in report["views"]), report
    assert {Path(origin["path"]).name for origin in report["origins"]} == {
        "index.tsx", "roomWindow.tsx", "geometry.ts", "status.ts",
    }, report
