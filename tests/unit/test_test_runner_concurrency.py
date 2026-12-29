"""Two actual Windows runners share only their signed TEMP parent.

The first parent existence check in each PowerShell process reads the real
filesystem *before* a two-party barrier returns its result. Both runners thus
observe absence and execute their real creation code; the race is deterministic.
Creation, validation, markers, leases, pytest admission and cleanup are unchanged.
The tiny nested pytest probes wait for separate release files, allowing one
runner's real cleanup to be observed while its neighbour remains alive.

An optional immutable git revision selects the runner source for RED. Only its
repository-root assignment is changed, as in the existing runner module tests.
All processes, profiles, link targets and controls belong to the outer runner's
temporary directory. No installed application or user profile is involved.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

from mediadl.utils import processes
from tests.unit.test_test_runner_environment import ROOT_LINE, _ps_literal, _shell

ROOT = Path(__file__).resolve().parents[2]
RUNNER = ROOT / "scripts" / "test.ps1"
LIMIT = 90
pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="Windows PowerShell runner")

DRIVER = r"""
param([string]$Runner, [string]$PythonExecutable, [string]$Probe,
      [string]$Report, [string]$Barrier, [string]$Name)
$ErrorActionPreference = 'Stop'
$global:mdaBarrierRoot = $Barrier
$global:mdaBarrierName = $Name
$global:mdaBarrierSeen = $false
$global:mdaExpectedParent = [IO.Path]::GetFullPath((Join-Path ([IO.Path]::GetTempPath()) 'mda-t'))

# Intercept only observation, never creation or deletion. The result has already
# been computed against the real filesystem when either child reaches the gate.
function global:Test-Path {
    [CmdletBinding(DefaultParameterSetName = 'Path')]
    param(
        [Parameter(Position = 0, ParameterSetName = 'Path')] [string[]]$Path,
        [Parameter(Mandatory = $true, ParameterSetName = 'LiteralPath')] [string[]]$LiteralPath,
        [Microsoft.PowerShell.Commands.TestPathType]$PathType,
        [switch]$IsValid
    )
    $answer = Microsoft.PowerShell.Management\Test-Path @PSBoundParameters
    [string[]]$candidate = if ($PSCmdlet.ParameterSetName -eq 'LiteralPath') { $LiteralPath } else { $Path }
    if ($global:mdaBarrierRoot -and -not $global:mdaBarrierSeen -and
        $candidate.Count -eq 1 -and
        [IO.Path]::GetFullPath($candidate[0]) -ieq $global:mdaExpectedParent) {
        $global:mdaBarrierSeen = $true
        [ordered]@{ observed_exists = [bool]$answer; pid = $PID } |
            ConvertTo-Json | Set-Content -LiteralPath (Join-Path $global:mdaBarrierRoot "$global:mdaBarrierName.json") -Encoding utf8
        $watch = [Diagnostics.Stopwatch]::StartNew()
        while (-not ([IO.File]::Exists((Join-Path $global:mdaBarrierRoot 'A.json')) -and
                     [IO.File]::Exists((Join-Path $global:mdaBarrierRoot 'B.json')))) {
            if ($watch.Elapsed.TotalSeconds -gt 45) { throw 'Missing second absence observation' }
            Start-Sleep -Milliseconds 15
        }
    }
    return $answer
}

$code = $null
$failure = $null
try {
    & $Runner -OnlyPytest -PythonExecutable $PythonExecutable $Probe -q
    $code = $LASTEXITCODE
} catch {
    $failure = "$_"
}
[ordered]@{ code = $code; error = $failure; pid = $PID } |
    ConvertTo-Json | Set-Content -LiteralPath $Report -Encoding utf8
"""

PROBE = '''"""Bounded live pytest owned by one actual runner."""
import json
import os
import time
from pathlib import Path


def test_hold_own_run_until_released():
    root = Path(os.environ["TEMP"]).parent
    (root / "probe-owner.txt").write_text(os.environ["MDA_RUNNER_PROBE_NAME"], encoding="ascii")
    state = {"root": str(root), "pid": os.getpid(), "temp": os.environ["TEMP"],
             "home": os.environ["HOME"]}
    Path(os.environ["MDA_RUNNER_PROBE_STATE"]).write_text(json.dumps(state), encoding="utf-8")
    release = Path(os.environ["MDA_RUNNER_PROBE_RELEASE"])
    deadline = time.monotonic() + 60
    while not release.exists():
        assert time.monotonic() < deadline, "probe was never released"
        time.sleep(0.015)
    assert (root / "probe-owner.txt").read_text(encoding="ascii") == os.environ["MDA_RUNNER_PROBE_NAME"]
'''


@dataclass
class Child:
    name: str
    process: subprocess.Popen[str]
    release: Path
    state: Path
    report: Path
    output: str = ""


class RunnerLab:
    def __init__(self, base: Path, source: bytes):
        self.base = base
        self.children: list[Child] = []
        self.temp = base / "temp"
        self.temp.mkdir()
        self.parent = self.temp / "mda-t"
        self.barrier = base / "barrier"
        self.barrier.mkdir()
        self.driver = base / "driver.ps1"
        self.driver.write_text(DRIVER, encoding="utf-8-sig")
        text = source.decode("utf-8-sig")
        assert text.count(ROOT_LINE) == 1, "runner root assignment changed; update sandbox adapter"
        self.runner = base / "test.ps1"
        self.runner.write_text(
            text.replace(ROOT_LINE, f"$root = {_ps_literal(str(ROOT))}"), encoding="utf-8-sig",
        )
        self.probe = base / "test_runner_probe.py"
        self.probe.write_text(PROBE, encoding="utf-8")
        (base / "pytest.ini").write_text("[pytest]\n", encoding="ascii")
        (base / "source-sha256.txt").write_text(hashlib.sha256(source).hexdigest(), encoding="ascii")

    def start(self, name: str, *, synchronized: bool = False) -> Child:
        control = self.base / f"control-{name}"
        control.mkdir()
        environment = {
            key: value for key, value in os.environ.items()
            if key.upper() not in {
                "PYTEST_ADDOPTS", "PYTHONHOME", "PYTHONPATH", "PYTHONSTARTUP", "HOME",
                "TMPDIR", "RUFF_CACHE_DIR", "MYPY_CACHE_DIR", "MDA_TEST_RUNNER_REVISION",
            } and not key.upper().startswith(("COV_CORE_", "MDA_RUNNER_PROBE_"))
        }
        for key in ("HOME", "USERPROFILE", "APPDATA", "LOCALAPPDATA"):
            path = control / key.lower()
            path.mkdir()
            environment[key] = str(path)
        environment.update({
            "TEMP": str(self.temp), "TMP": str(self.temp), "PYTHONIOENCODING": "utf-8",
            "MDA_RUNNER_PROBE_NAME": name,
            "MDA_RUNNER_PROBE_STATE": str(control / "state.json"),
            "MDA_RUNNER_PROBE_RELEASE": str(control / "release"),
        })
        process = subprocess.Popen(
            [_shell(), "-NoProfile", "-NonInteractive", "-File", str(self.driver),
             "-Runner", str(self.runner), "-PythonExecutable", sys.executable,
             "-Probe", str(self.probe), "-Report", str(control / "result.json"),
             "-Barrier", str(self.barrier) if synchronized else "", "-Name", name],
            cwd=self.base, env=environment, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, encoding="utf-8", errors="replace", **processes.quiet_kwargs(),
        )
        child = Child(name, process, control / "release", control / "state.json", control / "result.json")
        self.children.append(child)
        return child

    def wait_ready(self, child: Child) -> dict[str, Any]:
        deadline = time.monotonic() + LIMIT
        while True:
            try:
                return json.loads(child.state.read_text(encoding="utf-8"))
            except (FileNotFoundError, json.JSONDecodeError):
                pass
            if child.process.poll() is not None:
                result = self.finish(child)
                pytest.fail(f"runner {child.name} did not admit its pytest probe: {result}\n{child.output}")
            assert time.monotonic() < deadline, f"runner {child.name} never admitted its probe"
            time.sleep(0.02)

    def finish(self, child: Child) -> dict[str, Any]:
        child.release.touch()
        stdout, stderr = child.process.communicate(timeout=LIMIT)
        child.output = f"PowerShell {child.process.returncode}\n{stdout}\n{stderr}"
        assert child.report.is_file(), child.output
        result = json.loads(child.report.read_text(encoding="utf-8-sig"))
        return result

    def close(self) -> None:
        # Register this owner before any child starts. Release first, then stop
        # only processes actually created here if an assertion/interruption won.
        for child in self.children:
            child.release.touch()
        for child in self.children:
            try:
                child.process.communicate(timeout=LIMIT)
            except subprocess.TimeoutExpired:
                processes.stop_tree(child.process)
                child.process.communicate(timeout=15)
            assert child.process.poll() is not None, f"owned runner survived: {child.process.pid}"


@pytest.fixture
def lab(tmp_path: Path):
    revision = os.environ.get("MDA_TEST_RUNNER_REVISION", "")
    if revision:
        assert re.fullmatch(r"[0-9a-f]{40}", revision), "RED source must be an immutable full git SHA"
        source = subprocess.check_output(
            ["git", "show", f"{revision}:scripts/test.ps1"], cwd=ROOT, **processes.quiet_kwargs(),
        )
    else:
        source = RUNNER.read_bytes()
    owner = RunnerLab(tmp_path, source)
    try:
        yield owner
    finally:
        owner.close()


def _successful(lab: RunnerLab, child: Child) -> None:
    result = lab.finish(child)
    assert result["error"] is None and result["code"] == 0, f"{result}\n{child.output}"


def test_two_absence_observers_start_and_one_cleanup_preserves_live_neighbour(lab):
    assert not lab.parent.exists()
    first, second = lab.start("A", synchronized=True), lab.start("B", synchronized=True)
    deadline = time.monotonic() + LIMIT
    while True:
        try:
            observations = [json.loads((lab.barrier / f"{name}.json").read_text(encoding="utf-8-sig"))
                            for name in ("A", "B")]
            break
        except (FileNotFoundError, json.JSONDecodeError):
            assert time.monotonic() < deadline, "two runner absence observations never arrived"
            time.sleep(0.02)
    assert [entry["observed_exists"] for entry in observations] == [False, False]
    assert observations[0]["pid"] != observations[1]["pid"]
    print(f"deterministic parent absence observations: {observations}", flush=True)
    state_a, state_b = lab.wait_ready(first), lab.wait_ready(second)
    root_a, root_b = Path(state_a["root"]), Path(state_b["root"])
    assert root_a != root_b and root_a.parent == root_b.parent == lab.parent
    for root, name in ((root_a, "A"), (root_b, "B")):
        assert re.fullmatch(r"r[0-9a-f]{16}", root.name)
        assert (root / "probe-owner.txt").read_text(encoding="ascii") == name
    _successful(lab, first)
    assert not root_a.exists(), "first runner left its own root"
    assert second.process.poll() is None, "neighbour no longer running"
    assert (root_b / "probe-owner.txt").read_text(encoding="ascii") == "B"
    assert (root_b / ".mda-test-owner.json").is_file() and (root_b / ".lease").is_file()
    _successful(lab, second)
    assert not root_b.exists(), "second runner left its own root"
    assert not lab.parent.exists(), "empty shared parent survived both successful runs"


def test_existing_directory_parent_keeps_unowned_content(lab):
    lab.parent.mkdir()
    sentinel = lab.parent / "unowned.txt"
    sentinel.write_bytes(b"not a test run")
    child = lab.start("existing")
    root = Path(lab.wait_ready(child)["root"])
    _successful(lab, child)
    assert not root.exists()
    assert sentinel.read_bytes() == b"not a test run"
    assert list(lab.parent.iterdir()) == [sentinel]


@pytest.mark.parametrize("kind", ["file", "junction"])
def test_invalid_parent_is_rejected_without_following_or_changing_it(lab, kind):
    target = lab.base / "foreign-target"
    target.mkdir()
    sentinel = target / "sentinel.txt"
    sentinel.write_bytes(b"target must not change")
    if kind == "file":
        lab.parent.write_bytes(b"ordinary file must not change")
    else:
        result = subprocess.run(
            [_shell(), "-NoProfile", "-NonInteractive", "-Command",
             f"$ErrorActionPreference='Stop'; New-Item -ItemType Junction -Path {_ps_literal(str(lab.parent))} -Value {_ps_literal(str(target))} | Out-Null"],
            capture_output=True, text=True, timeout=30, check=False, **processes.quiet_kwargs(),
        )
        assert result.returncode == 0, result.stdout + result.stderr
    try:
        child = lab.start("invalid")
        result = lab.finish(child)
        assert result["error"] is not None or result["code"] != 0, child.output
        assert not child.state.exists(), "invalid parent reached the Python interpreter"
        assert sentinel.read_bytes() == b"target must not change"
        assert list(target.iterdir()) == [sentinel], "runner created or deleted data through the parent"
        if kind == "file":
            assert lab.parent.read_bytes() == b"ordinary file must not change"
        else:
            assert lab.parent.is_junction(), "runner replaced the rejected junction"
    finally:
        if kind == "junction" and lab.parent.is_junction():
            # Literal junction removal only; never recurse into its target.
            lab.parent.rmdir()
