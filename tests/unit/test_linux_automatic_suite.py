"""The standard Linux runner must execute all existing automatic test suites.

Execute the real PowerShell runner with an inert Docker peer. No image or
container is created; the peer records the actual requested command and exposes
an exited owned container so the runner must still clean it after success/failure.
The CI checks inspect its public shell commands and prerequisite ordering.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from mediadl.utils import processes

ROOT = Path(__file__).resolve().parents[2]
SUITES = {"tests/unit", "tests/regression", "tests/integration"}
DRIVER = r'''
param([string]$Runner, [string]$Record, [int]$RunCode, [string]$Selected, [switch]$Rebuild)
$ErrorActionPreference = 'Stop'
$global:dockerCalls = [Collections.Generic.List[object]]::new()
$global:ownedName = ''
$global:removed = $false
function global:docker {
    $words = @($args | ForEach-Object { [string]$_ })
    $global:dockerCalls.Add($words)
    $global:LASTEXITCODE = 0
    switch ($words[0]) {
        'images' { 'inert-image-id'; return }
        'build' { return }
        'ps' {
            if ($global:ownedName -and -not $global:removed -and
                ($words -contains "name=^/$($global:ownedName)$")) { 'abcdef123456' }
            return
        }
        'run' {
            $index = [Array]::IndexOf($words, '--name')
            if ($index -lt 0) { throw 'runner omitted owned container name' }
            $global:ownedName = $words[$index + 1]
            $global:LASTEXITCODE = $RunCode
            return
        }
        'inspect' { 'exited'; return }
        'rm' { $global:removed = $true; return }
        default { throw "unexpected Docker request: $words" }
    }
}
if ($Rebuild) { & $Runner -Rebuild }
elseif ($Selected) { & $Runner $Selected '-q' }
else { & $Runner }
$code = $LASTEXITCODE
[ordered]@{ code=$code; calls=@($global:dockerCalls); removed=$global:removed } |
    ConvertTo-Json -Depth 6 | Set-Content -LiteralPath $Record -Encoding utf8
exit 0
'''


@pytest.fixture(scope="module")
def automatic_suite_sources(request):
    revision = request.config.getoption("--infrastructure-baseline-revision")

    def read(name: str) -> str:
        if not revision:
            return (ROOT / name).read_text(encoding="utf-8-sig")
        return subprocess.run(
            ["git", "show", f"{revision}:{name}"], cwd=ROOT, check=True,
            capture_output=True, text=True, encoding="utf-8",
        ).stdout.lstrip("\ufeff")

    return read


def _invoke_runner(tmp_path, sources, *, code=0, selected="", rebuild=False):
    if sys.platform != "win32":
        pytest.skip("PowerShell runner uses the real Windows owner identity")
    shell = shutil.which("pwsh") or shutil.which("powershell.exe")
    if not shell:
        pytest.skip("PowerShell is required")
    runner = tmp_path / "scripts" / "test_linux.ps1"
    runner.parent.mkdir()
    runner.write_text(sources("scripts/test_linux.ps1"), encoding="utf-8-sig")
    driver = tmp_path / "driver.ps1"
    driver.write_text(DRIVER, encoding="utf-8-sig")
    record = tmp_path / "calls.json"
    command = [
        shell, "-NoProfile", "-NonInteractive", "-File", str(driver),
        "-Runner", str(runner), "-Record", str(record), "-RunCode", str(code),
        "-Selected", selected,
    ]
    if rebuild:
        command.append("-Rebuild")
    child = subprocess.Popen(
        command,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8",
        errors="replace", creationflags=subprocess.CREATE_NO_WINDOW,
        env={**os.environ, "PYTHONUTF8": "1"},
    )
    try:
        stdout, stderr = child.communicate(timeout=30)
    except BaseException:
        processes.stop_tree(child)
        child.communicate()
        raise
    assert child.returncode == 0, stdout + stderr
    result = json.loads(record.read_text(encoding="utf-8-sig"))
    runs = [call for call in result["calls"] if call[0] == "run"]
    assert len(runs) == 1, result
    return result, runs[0]


def test_linux_default_runs_every_automatic_suite_once(tmp_path, automatic_suite_sources):
    result, command = _invoke_runner(tmp_path, automatic_suite_sources)
    assert result["code"] == 0
    for suite in SUITES:
        assert command.count(suite) == 1, f"default runner omitted/duplicated {suite}: {command}"
    assert result["removed"], "successful run did not remove its exited container"
    assert "--rm" in command and "--init" in command
    assert "/tmp:rw,exec,nosuid,nodev,mode=1777" in command
    assert any(word.endswith(":/mda:ro") for word in command)


@pytest.mark.parametrize("rebuild", [False, True], ids=["cached", "fresh"])
def test_linux_image_tracks_dockerfile_with_optional_fresh_build(
    tmp_path, automatic_suite_sources, rebuild,
):
    result, _ = _invoke_runner(tmp_path, automatic_suite_sources, rebuild=rebuild)
    builds = [call for call in result["calls"] if call[0] == "build"]
    assert len(builds) == 1, "existing image bypassed the current Dockerfile"
    assert ("--no-cache" in builds[0]) == rebuild
    assert builds[0][-1] == str(tmp_path)
    assert result["code"] == 0 and result["removed"]


@pytest.mark.parametrize("code", [0, 7])
def test_linux_explicit_selection_preserves_result_and_cleanup(
    tmp_path, automatic_suite_sources, code,
):
    selected = "tests/integration/test_room_client_reconnect.py"
    result, command = _invoke_runner(
        tmp_path, automatic_suite_sources, code=code, selected=selected,
    )
    assert result["code"] == code, "cleanup masked the real Docker result"
    assert command[-2:] == [selected, "-q"]
    assert not SUITES.intersection(command), "focused run was silently expanded"
    assert result["removed"], "runner left its own exited container"


def _job_steps(workflow: str, job: str) -> str:
    found = re.search(rf"(?m)^  {job}:\s*$", workflow)
    assert found, f"missing CI job {job}"
    tail = workflow[found.end():]
    return re.split(r"(?m)^  [a-zA-Z_][a-zA-Z_0-9-]*:\s*$", tail, maxsplit=1)[0]


def test_linux_ci_collects_every_automatic_suite(automatic_suite_sources):
    linux = _job_steps(automatic_suite_sources(".github/workflows/checks.yml"), "linux")
    runs = re.findall(r"(?m)^\s+(?:run:\s*)?([^#\n]*\bpytest\b[^\n]*)", linux)
    assert runs, "Linux CI has no pytest command"
    all_words = " ".join(runs).split()
    for suite in SUITES:
        assert all_words.count(suite) == 1, f"Linux CI omitted/duplicated {suite}: {runs}"
    install = re.search(
        r"(?m)^\s*sudo apt-get install\s+([^\n]+)", linux.replace("\\\n", " "),
    )
    assert install, "Linux CI does not provide the native media/X11 dependencies"
    native = {
        "ffmpeg", "libmpv2", "libxtst6", "libxcb-icccm4", "libxcb-image0",
        "libxcb-keysyms1", "libxcb-render-util0", "libxcb-xinerama0", "libxcb-xkb1",
        "libsm6", "libice6",
    }
    assert native <= set(install.group(1).split()), "real media/X11 cases lack native libraries"


@pytest.mark.parametrize("job", ["checks", "linux"])
def test_ci_installs_local_server_dependencies_before_client_collection(
    automatic_suite_sources, job,
):
    steps = _job_steps(automatic_suite_sources(".github/workflows/checks.yml"), job)
    collected = re.search(r"(?m)^\s+(?:run:\s*)?[^#\n]*\bpytest\b", steps)
    assert collected, f"{job} has no client pytest step"
    prior = steps[:collected.start()]
    assert re.search(r"pip\s+install\s+[^\n]*-r\s+server/requirements-dev\.txt", prior), (
        "membership integration imports the real local aiohttp server before client collection"
    )
