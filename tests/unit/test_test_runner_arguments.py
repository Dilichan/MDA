"""`scripts/test.ps1` отдаёт свободные аргументы pytest и запускает только `.exe`.

Сценарий человека: документированный вызов
`.\\scripts\\test.ps1 -OnlyPytest tests/unit/x.py -q`. У `param()` без
`PositionalBinding = $false` первый свободный аргумент занимал позицию
`-PythonExecutable`: файл теста становился «интерпретатором», `&` отдавал
его ассоциации Windows, и вместо прогона открылся VS Code (19.10.2026).

Проверка гоняет **настоящий** текст `scripts/test.ps1` в дочернем
PowerShell. Ассоциация не запускается ни на какой версии сценария: всё, что
сценарий может принять за интерпретатор, — безобидная заглушка.

* Заглушка интерпретатора — копия `python.exe` в свежем venv песочницы с
  `sitecustomize`, который записывает, как её позвали, и сразу выходит с
  кодом 0. Ничего, кроме записи, она не выполняет.
* Корень проекта у копии сценария — песочница, поэтому `.venv` по
  умолчанию — тоже заглушка («default»).
* «Файл теста», который отдаётся позиционно, — путь к другой такой
  заглушке («positional»). Если сценарий примет его за интерпретатор, он
  запишет об этом, а не откроет окно.
* Не-`.exe` — `interpreter.cmd`: при запуске он лишь отмечается в журнале.
  Сам `cmd` работает в той же консоли и окна не создаёт.

Сценарии:

(a) документированный вызов: позиционный файл уходит pytest, работает
    интерпретатор по умолчанию, позиционная заглушка не запускается;
(b) два позиционных файла уходят pytest оба и по порядку;
(c) явный `-PythonExecutable` работает, файлы уходят pytest;
(d) `-PythonExecutable` не на `.exe` — код 1 без запуска;
(e) несуществующий `-PythonExecutable` — код 1 без запуска.

Аргумент pytest `-p` сценарию передать нельзя: PowerShell считает его
неоднозначным сокращением `-PythonExecutable`/`-PytestArgs`. Сам сценарий
передаёт `-p no:cacheprovider` от себя, это ожидаемо и здесь не проверяется.

Копия сценария отличается от рабочей только строкой `$root`, как в
`test_test_runner_environment.py`.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from mediadl.utils import processes
from tests.unit.test_test_runner_environment import ROOT_LINE, _ps_literal, _shell

ROOT = Path(__file__).resolve().parents[2]
RUNNER = ROOT / "scripts" / "test.ps1"

pytestmark = pytest.mark.skipif(
    sys.platform != "win32", reason="scripts/test.ps1 — сценарий проверок Windows"
)

# Предохранитель: решение принимается по отчёту драйвера.
RUN_LIMIT_SECONDS = 240

STUB_SITE = '''"""Заглушка интерпретатора: записать, как её позвали, и выйти."""
import json
import os
import sys

log = os.environ.get("MDA_RUNNER_STUB_LOG")
if log:
    with open(log, "a", encoding="utf-8") as handle:
        handle.write(json.dumps({"prefix": sys.prefix, "argv": sys.orig_argv[1:]}) + "\\n")
os._exit(0)
'''

CMD_STUB = '@echo off\r\n>>"%MDA_RUNNER_STUB_LOG%" echo cmd-stub-ran %*\r\nexit /b 0\r\n'

# Каждый вызов — так, как его набрал бы человек; журнал заглушек свой.
DRIVER = r"""
param(
    [Parameter(Mandatory = $true)] [string]$Runner,
    [Parameter(Mandatory = $true)] [string]$Positional,
    [Parameter(Mandatory = $true)] [string]$Explicit,
    [Parameter(Mandatory = $true)] [string]$NotExe,
    [Parameter(Mandatory = $true)] [string]$Missing,
    [Parameter(Mandatory = $true)] [string]$TestFile,
    [Parameter(Mandatory = $true)] [string]$Logs,
    [Parameter(Mandatory = $true)] [string]$Report
)
$results = [ordered]@{}
function Invoke-Case([string]$Name, [scriptblock]$Call) {
    $env:MDA_RUNNER_STUB_LOG = Join-Path $Logs "$Name.jsonl"
    $global:LASTEXITCODE = $null
    $caseError = $null
    try { & $Call } catch { $caseError = "$_" }
    $results[$Name] = [ordered]@{ code = $global:LASTEXITCODE; error = $caseError }
}
Invoke-Case 'documented' { & $Runner -OnlyPytest $Positional -q }
Invoke-Case 'two_files' { & $Runner -OnlyPytest $Positional $TestFile -q }
Invoke-Case 'explicit' { & $Runner -OnlyPytest -PythonExecutable $Explicit $TestFile -q }
Invoke-Case 'not_exe' { & $Runner -OnlyPytest -PythonExecutable $NotExe $TestFile -q }
Invoke-Case 'missing' { & $Runner -OnlyPytest -PythonExecutable $Missing $TestFile -q }
$results | ConvertTo-Json -Depth 4 | Set-Content -LiteralPath $Report -Encoding utf8
"""

# Что не должно доехать до заглушек и драйвера из внешнего прогона.
DROPPED = ("PYTHONPATH", "PYTHONHOME", "PYTHONSTARTUP", "PYTEST_ADDOPTS",
           "MDA_RUNNER_STUB_LOG")


def _runner_copy(target: Path, root: Path) -> Path:
    """Текущий `scripts/test.ps1`, у которого корень проекта — песочница."""
    text = RUNNER.read_text(encoding="utf-8-sig")
    assert text.count(ROOT_LINE) == 1, (
        f"scripts/test.ps1 больше не содержит ровно одну строку {ROOT_LINE!r}: "
        "сценарий ищет корень иначе — обновите эту проверку"
    )
    text = text.replace(ROOT_LINE, f"$root = {_ps_literal(str(root))}")
    with target.open("w", encoding="utf-8-sig", newline="") as handle:
        handle.write(text)
    return target


def _stub_interpreters(base: Path, prefixes: dict[str, Path]) -> dict[str, Path]:
    """Venv-заглушка в каждом каталоге; возвращает их `python.exe` по именам."""
    template = base / "template"
    created = subprocess.run(
        [sys.executable, "-m", "venv", "--without-pip", str(template)],
        capture_output=True, text=True, timeout=120, check=False,
        **processes.quiet_kwargs(),
    )
    assert created.returncode == 0, created.stdout + created.stderr
    stubs: dict[str, Path] = {}
    for name, prefix in prefixes.items():
        shutil.copytree(template, prefix)
        site = prefix / "Lib" / "site-packages"
        site.mkdir(parents=True, exist_ok=True)
        (site / "sitecustomize.py").write_text(STUB_SITE, encoding="utf-8")
        stubs[name] = prefix / "Scripts" / "python.exe"
        assert stubs[name].is_file(), f"venv без Scripts/python.exe: {prefix}"
    return stubs


def _calls(log: Path) -> list[Any]:
    if not log.is_file():
        return []
    calls: list[Any] = []
    for line in log.read_text(encoding="utf-8", errors="replace").splitlines():
        line = line.strip()
        if line:
            calls.append(json.loads(line) if line.startswith("{") else line)
    return calls


@pytest.fixture(scope="module")
def session(tmp_path_factory: pytest.TempPathFactory) -> dict[str, Any]:
    """Все вызовы в одном дочернем PowerShell; журналы заглушек по вызовам."""
    shell = _shell()
    base = tmp_path_factory.mktemp("runner_args")
    project = base / "project"
    project.mkdir()
    # Корень копии сценария — песочница: её `.venv` тоже заглушка.
    stubs = _stub_interpreters(base, {
        "default": project / ".venv", "positional": base / "positional",
        "explicit": base / "explicit",
    })
    default = stubs["default"]
    runner = _runner_copy(base / "test.ps1", project)

    # Самопроверка заглушки: она пишет вызов и не выполняет ничего другого.
    probe_log = base / "probe.jsonl"
    environment = {
        name: value for name, value in os.environ.items() if name.upper() not in DROPPED
    }
    probe = subprocess.run(
        [str(default), "-c", "raise SystemExit(7)"],
        env={**environment, "MDA_RUNNER_STUB_LOG": str(probe_log)},
        capture_output=True, text=True, timeout=60, check=False,
        **processes.quiet_kwargs(),
    )
    probe_calls = _calls(probe_log)
    assert probe.returncode == 0 and len(probe_calls) == 1, (
        f"заглушка не годится: код {probe.returncode}, вызовы {probe_calls}\n"
        f"{probe.stdout}\n{probe.stderr}"
    )
    assert probe_calls[0]["argv"] == ["-c", "raise SystemExit(7)"], probe_calls

    not_exe = base / "interpreter.cmd"
    not_exe.write_bytes(CMD_STUB.encode("ascii"))
    missing = base / "absent" / "python.exe"
    test_file = base / "tests" / "unit" / "test_named.py"
    logs = base / "logs"
    logs.mkdir()
    temp = base / "temp"
    temp.mkdir()
    for name in ("TEMP", "TMP"):
        environment[name] = str(temp)
    driver = base / "driver.ps1"
    driver.write_text(DRIVER, encoding="utf-8-sig")
    report = base / "report.json"
    command = [
        shell, "-NoProfile", "-NonInteractive", "-File", str(driver),
        "-Runner", str(runner), "-Positional", str(stubs["positional"]),
        "-Explicit", str(stubs["explicit"]), "-NotExe", str(not_exe),
        "-Missing", str(missing), "-TestFile", str(test_file),
        "-Logs", str(logs), "-Report", str(report),
    ]
    process = subprocess.Popen(
        command, cwd=base, env=environment, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        text=True, encoding="utf-8", errors="replace", **processes.quiet_kwargs(),
    )
    try:
        stdout, stderr = process.communicate(timeout=RUN_LIMIT_SECONDS)
    except subprocess.TimeoutExpired:
        processes.stop_tree(process)
        stdout, stderr = process.communicate()
        pytest.fail(f"драйвер не завершился за {RUN_LIMIT_SECONDS} с:\n{stdout}\n{stderr}")
    output = f"код {process.returncode}\n{stdout}\n{stderr}"
    assert report.is_file(), f"PowerShell не дошёл до отчёта:\n{output}"
    results = json.loads(report.read_text(encoding="utf-8-sig"))
    calls = {name: _calls(logs / f"{name}.jsonl") for name in results}
    return {
        "results": results, "calls": calls, "output": output, "temp": temp,
        "default": default, "positional": stubs["positional"],
        "explicit": stubs["explicit"], "test_file": test_file,
    }


def _who(call: Any, session: dict[str, Any]) -> str:
    """Какая заглушка записала вызов: по её `sys.prefix`."""
    if not isinstance(call, dict):
        return "cmd"
    prefix = Path(call["prefix"]).resolve()
    for name in ("default", "positional", "explicit"):
        if prefix == session[name].parents[1].resolve():
            return name
    return f"неизвестная заглушка {prefix}"


def _single_pytest_call(session: dict[str, Any], case: str, interpreter: str) -> list[str]:
    result = session["results"][case]
    calls = session["calls"][case]
    assert result["error"] is None, f"{result['error']}\n{session['output']}"
    who = [_who(call, session) for call in calls]
    assert who == [interpreter], (
        f"{case}: запущены {who or 'никто'}, а ждали ровно один вызов {interpreter}; "
        f"вызовы {calls}\n{session['output']}"
    )
    argv = calls[0]["argv"]
    assert argv[:4] == ["-m", "pytest", "-p", "no:cacheprovider"] and argv[4] == "--basetemp", (
        f"{case}: интерпретатор позван не как pytest сценария: {argv}"
    )
    assert result["code"] == 0, f"{case}: test.ps1 вернул {result['code']}\n{session['output']}"
    return argv[6:]


def test_documented_call_gives_the_positional_file_to_pytest(session):
    """Ключевое требование: `-OnlyPytest файл -q` гоняет файл, а не запускает его."""
    rest = _single_pytest_call(session, "documented", "default")
    assert rest == [str(session["positional"]), "-q"], rest


def test_several_positional_files_go_to_pytest_in_order(session):
    rest = _single_pytest_call(session, "two_files", "default")
    assert rest == [str(session["positional"]), str(session["test_file"]), "-q"], rest


def test_explicit_interpreter_still_runs_pytest(session):
    rest = _single_pytest_call(session, "explicit", "explicit")
    assert rest == [str(session["test_file"]), "-q"], rest


@pytest.mark.parametrize("case", ["not_exe", "missing"])
def test_wrong_interpreter_is_refused_without_a_launch(session, case):
    """Не `.exe` или нет файла — честный отказ, ассоциации ничего не уходит."""
    result = session["results"][case]
    assert result["error"] is None, f"{result['error']}\n{session['output']}"
    assert session["calls"][case] == [], (
        f"{case}: сценарий запустил {session['calls'][case]}\n{session['output']}"
    )
    assert result["code"] == 1, f"{case}: код {result['code']}\n{session['output']}"


def test_runs_leave_no_run_root(session):
    """Отказы и прогоны убрали за собой временные корни сценария."""
    parent = session["temp"] / "mda-t"
    left = sorted(path.name for path in parent.iterdir()) if parent.exists() else []
    assert left == [], f"остались временные корни test.ps1: {left}"
