"""`scripts/test.ps1` возвращает процессу то окружение, которое в нём было.

Сценарий человека: `scripts/build.ps1` зовёт `test.ps1` в своём же процессе
PowerShell, а после проверок публикует выпуск — `publish_release.py` делает
`git commit` в том же процессе. Прогон на время подменяет `TEMP`, `HOME`,
`USERPROFILE` и соседей своим временным корнем, а в `finally` восстанавливал
их через `[Environment]::SetEnvironmentVariable(имя, $savedEnv[имя])`. Если
переменной до прогона не было (на Windows обычно нет `HOME` и `TMPDIR`),
PowerShell передавал `$null` пустой строкой: после прогона в процессе
оставался `HOME=""`, git искал `/.gitconfig` и падал с «Author identity
unknown» — выпуск 14.10.2026 остановился на публикации.

Проверка запускает **настоящий** текст `scripts/test.ps1` в дочернем
PowerShell и в том же процессе до и после прогона снимает переменные и
ответ `git var GIT_AUTHOR_IDENT`:

(a) переменных, которых не было, после прогона нет (`Test-Path Env:ИМЯ`
    ложно), а не пустая строка;
(b) бывшие переменные — `TEMP`, `TMP`, `USERPROFILE`, `APPDATA`,
    `LOCALAPPDATA` — получают прежние значения;
(c) git в том же процессе находит того же автора, что и до прогона;
(d) сам прогон по-прежнему изолирован: pytest внутри видит `HOME`,
    `USERPROFILE`, `TEMP` и соседей в своём временном корне
    `<TEMP>\\mda-t\\r<16 hex>`, и после прогона этого корня нет.

Окружение ребёнка собрано как у обычной Windows-сессии и не зависит от
машины: `HOME`, `TMPDIR`, `RUFF_CACHE_DIR`, `MYPY_CACHE_DIR` удалены;
`TEMP`, `TMP`, `USERPROFILE`, `APPDATA`, `LOCALAPPDATA` указывают в разные
свежие каталоги песочницы. Автор git лежит в `.gitconfig` этого
`USERPROFILE`; системный конфиг, `HOMEDRIVE`/`HOMEPATH` и переменные `GIT_*`
убраны, чтобы автор находился только через домашний каталог — как у
человека, у которого личность записана в `~/.gitconfig`. Профиль и `%TEMP%`
человека прогон не трогает.

Вложенный pytest гоняет не набор проекта, а один крошечный файл-зонд из
песочницы со своим `pytest.ini`: он только записывает, какое окружение видит,
поэтому не рекурсирует в эту проверку и не делит с внешним прогоном ни
каталоги, ни кэш. Файл передаётся `test.ps1` обычным аргументом
`-OnlyPytest <путь> -q`, как любой адресный файл.

Почему копия сценария. `test.ps1` ищет `.venv` рядом с собой
(`$root = Split-Path -Parent $PSScriptRoot`), а в worktree и на CI его нет.
Поэтому проверка кладёт в песочницу текущий текст `scripts/test.ps1`, в
котором заменена только строка `$root`: она указывает на корень этого
репозитория. Интерпретатор передаётся настоящим параметром
`-PythonExecutable`. Всё остальное, в том числе сохранение и восстановление
окружения, — байт в байт текущий сценарий. Если сценарий начнёт искать
корень иначе, проверка падает с просьбой обновить её, а не проверяет молча
что-то другое.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from mediadl.utils import processes

ROOT = Path(__file__).resolve().parents[2]
RUNNER = ROOT / "scripts" / "test.ps1"

pytestmark = pytest.mark.skipif(
    sys.platform != "win32", reason="scripts/test.ps1 — сценарий проверок Windows"
)

# Переменные, которые `test.ps1` подменяет на время прогона.
ABSENT = ("HOME", "TMPDIR", "RUFF_CACHE_DIR", "MYPY_CACHE_DIR")
PRESENT = ("TEMP", "TMP", "USERPROFILE", "APPDATA", "LOCALAPPDATA")
NAMES = PRESENT + ABSENT

# Что убрать из окружения ребёнка, чтобы автор git находился только через
# домашний каталог, а вложенный pytest не наследовал настройки внешнего.
DROPPED = (*ABSENT, "HOMEDRIVE", "HOMEPATH", "XDG_CONFIG_HOME", "EMAIL", "PYTEST_ADDOPTS")
DROPPED_PREFIXES = ("GIT_", "COV_CORE_")

AUTHOR = "MDA Env Probe <env-probe@example.invalid>"

# Предохранитель: решение принимается по коду возврата и отчёту ребёнка.
RUN_LIMIT_SECONDS = 300

ROOT_LINE = "$root = Split-Path -Parent $PSScriptRoot"

# Тот же процесс PowerShell, что у build.ps1: снимок, прогон, снимок.
DRIVER = r"""
param(
    [Parameter(Mandatory = $true)] [string]$Runner,
    [Parameter(Mandatory = $true)] [string]$Probe,
    [Parameter(Mandatory = $true)] [string]$Report,
    [Parameter(Mandatory = $true)] [string]$PythonExecutable,
    [string]$Git = ''
)
$names = @(__NAMES__)

function Get-EnvironmentSnapshot {
    $state = [ordered]@{}
    foreach ($name in $names) {
        $state[$name] = [ordered]@{
            listed = [bool](Test-Path -LiteralPath "Env:$name")
            value = [Environment]::GetEnvironmentVariable($name, 'Process')
        }
    }
    return $state
}

function Get-GitAuthor {
    if (-not $Git) { return $null }
    $output = @(& $Git var GIT_AUTHOR_IDENT 2>&1 | ForEach-Object { "$_" })
    return [ordered]@{ code = $LASTEXITCODE; output = ($output -join "`n") }
}

$before = Get-EnvironmentSnapshot
$gitBefore = Get-GitAuthor
$runnerCode = $null
$runnerError = $null
try {
    & $Runner -PythonExecutable $PythonExecutable -OnlyPytest $Probe -q
    $runnerCode = $LASTEXITCODE
} catch {
    $runnerError = "$_"
}
$after = Get-EnvironmentSnapshot
$gitAfter = Get-GitAuthor
[ordered]@{
    before = $before
    after = $after
    git_before = $gitBefore
    git_after = $gitAfter
    runner_code = $runnerCode
    runner_error = $runnerError
} | ConvertTo-Json -Depth 5 | Set-Content -LiteralPath $Report -Encoding utf8
"""

PROBE = '''"""Зонд: какое окружение видит pytest внутри прогона scripts/test.ps1."""

import json
import os
import tempfile
from pathlib import Path


def test_report_environment_of_the_run():
    values = {{name: os.environ.get(name) for name in {names!r}}}
    values["gettempdir"] = tempfile.gettempdir()
    Path({report!r}).write_text(json.dumps(values), encoding="utf-8")
'''


def _shell() -> str:
    # pwsh — как у разработчика и CI; Windows PowerShell — запасной.
    shell = shutil.which("pwsh") or shutil.which("powershell")
    if shell is None:
        pytest.skip("проверка сценария требует PowerShell")
    return shell


def _ps_literal(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def _runner_copy(target: Path) -> Path:
    """Текущий `scripts/test.ps1` с корнем репозитория и этим интерпретатором."""
    text = RUNNER.read_text(encoding="utf-8-sig")
    assert text.count(ROOT_LINE) == 1, (
        f"scripts/test.ps1 больше не содержит ровно одну строку {ROOT_LINE!r}: "
        "сценарий ищет корень иначе — обновите эту проверку"
    )
    text = text.replace(ROOT_LINE, f"$root = {_ps_literal(str(ROOT))}")
    # Как в рабочей копии: UTF-8 с BOM и те же переводы строк.
    with target.open("w", encoding="utf-8-sig", newline="") as handle:
        handle.write(text)
    return target


def _child_environment(base: Path) -> dict[str, str]:
    environment = {
        name: value
        for name, value in os.environ.items()
        if name.upper() not in DROPPED and not name.upper().startswith(DROPPED_PREFIXES)
    }
    for name in PRESENT:
        folder = base / f"env-{name.lower()}"
        folder.mkdir()
        environment[name] = str(folder)
    (Path(environment["USERPROFILE"]) / ".gitconfig").write_text(
        "[user]\n\tname = MDA Env Probe\n\temail = env-probe@example.invalid\n",
        encoding="ascii",
    )
    environment["GIT_CONFIG_NOSYSTEM"] = "1"
    # Рабочий каталог ребёнка — не репозиторий, и выше git не ищет.
    environment["GIT_CEILING_DIRECTORIES"] = str(base)
    return environment


@pytest.fixture(scope="module")
def session(tmp_path_factory: pytest.TempPathFactory) -> dict[str, Any]:
    """Один прогон `test.ps1` в дочернем PowerShell со снимками до и после."""
    shell = _shell()
    base = tmp_path_factory.mktemp("runner_env")
    runner = _runner_copy(base / "test.ps1")
    probe_dir = base / "probe"
    probe_dir.mkdir()
    (probe_dir / "pytest.ini").write_text("[pytest]\n", encoding="ascii")
    probe_report = base / "probe.json"
    probe = probe_dir / "test_env_probe.py"
    probe.write_text(PROBE.format(names=NAMES, report=str(probe_report)), encoding="utf-8")
    driver = base / "driver.ps1"
    driver.write_text(
        DRIVER.replace("__NAMES__", ", ".join(_ps_literal(name) for name in NAMES)),
        encoding="utf-8-sig",
    )
    report = base / "report.json"
    workdir = base / "cwd"
    workdir.mkdir()
    environment = _child_environment(base)
    git = shutil.which("git")

    command = [
        shell, "-NoProfile", "-NonInteractive", "-File", str(driver),
        "-Runner", str(runner), "-Probe", str(probe), "-Report", str(report),
        "-PythonExecutable", sys.executable,
    ]
    if git:
        command += ["-Git", git]
    process = subprocess.Popen(
        command, cwd=workdir, env=environment, stdout=subprocess.PIPE,
        stderr=subprocess.PIPE, text=True, encoding="utf-8", errors="replace",
        **processes.quiet_kwargs(),
    )
    try:
        stdout, stderr = process.communicate(timeout=RUN_LIMIT_SECONDS)
    except subprocess.TimeoutExpired:
        processes.stop_tree(process)
        stdout, stderr = process.communicate()
        pytest.fail(f"прогон не завершился за {RUN_LIMIT_SECONDS} с:\n{stdout}\n{stderr}")
    output = f"код {process.returncode}\n{stdout}\n{stderr}"
    assert report.is_file(), f"PowerShell не дошёл до отчёта:\n{output}"
    result = json.loads(report.read_text(encoding="utf-8-sig"))
    # Без успешного прогона снимок «после» ничего не доказывает.
    assert result["runner_error"] is None, f"{result['runner_error']}\n{output}"
    assert result["runner_code"] == 0, f"test.ps1 вернул {result['runner_code']}:\n{output}"
    probe_values = (
        json.loads(probe_report.read_text(encoding="utf-8")) if probe_report.is_file() else None
    )
    return {
        "report": result,
        "probe": probe_values,
        "environment": environment,
        "git": git,
        "output": output,
    }


def test_variables_absent_before_the_run_stay_absent_after_it(session):
    """Ключевое требование: `HOME` и соседи не остаются пустыми строками."""
    before, after = session["report"]["before"], session["report"]["after"]
    for name in ABSENT:
        assert before[name] == {"listed": False, "value": None}, (
            f"предусловие: {name} до прогона быть не должно, а было {before[name]}"
        )
    leftovers = {
        name: after[name]
        for name in ABSENT
        if after[name]["listed"] or after[name]["value"] is not None
    }
    assert not leftovers, (
        f"переменных не было до прогона, а после он оставил их в процессе: {leftovers}"
    )


def test_variables_present_before_the_run_get_their_values_back(session):
    """`TEMP`, `USERPROFILE` и соседи возвращаются к прежним непустым значениям."""
    before, after = session["report"]["before"], session["report"]["after"]
    for name in PRESENT:
        expected = session["environment"][name]
        assert before[name] == {"listed": True, "value": expected}, (
            f"предусловие: {name} до прогона = {expected!r}, а было {before[name]}"
        )
        assert after[name] == {"listed": True, "value": expected}, (
            f"{name}: до прогона {expected!r}, после — {after[name]}"
        )


def _author(answer: dict[str, Any]) -> str:
    """Автор без времени: `Имя <почта> 1792006124 +0300` → `Имя <почта>`."""
    return re.sub(r"\s+\d+\s+[+-]\d{4}$", "", answer["output"].strip())


def test_git_in_the_same_process_finds_the_same_author(session):
    """Ключевое требование: после проверок публикация может сделать `git commit`.

    Что видел человек: `build.ps1 -Publish` прошёл проверки и упал на
    коммите README выпуска с «Author identity unknown».
    """
    if session["git"] is None:
        pytest.skip("git не найден: проверяется только окружение")
    before, after = session["report"]["git_before"], session["report"]["git_after"]
    assert before["code"] == 0 and _author(before) == AUTHOR, (
        f"предусловие: до прогона git находит автора из USERPROFILE, а ответил {before}"
    )
    assert after["code"] == before["code"], (
        f"git после прогона ответил кодом {after['code']}: {after['output']}"
    )
    assert _author(after) == _author(before), (
        f"git после прогона видит другого автора: {after['output']!r}"
    )


def test_the_run_itself_sees_only_its_temporary_root(session):
    """Изоляция осталась: внутри прогона дом и временные каталоги — свои."""
    probe = session["probe"]
    assert probe is not None, f"зонд внутри прогона не отработал:\n{session['output']}"
    run_root = Path(probe["HOME"]).parent
    environment = session["environment"]
    assert re.fullmatch(r"r[0-9a-f]{16}", run_root.name), probe
    assert run_root.parent.name == "mda-t", probe
    assert run_root.parent.parent in {Path(environment["TEMP"]), Path(environment["TMP"])}, (
        f"корень прогона {run_root} лежит не во временном каталоге процесса"
    )
    expected = {
        "HOME": "h", "USERPROFILE": "h", "TEMP": "t", "TMP": "t", "TMPDIR": "t",
        "APPDATA": "a", "LOCALAPPDATA": "l", "RUFF_CACHE_DIR": "r", "MYPY_CACHE_DIR": "m",
    }
    seen = {name: Path(probe[name]) if probe[name] else None for name in expected}
    assert seen == {name: run_root / folder for name, folder in expected.items()}, probe
    assert Path(probe["gettempdir"]) == run_root / "t", probe
    assert not run_root.exists(), f"прогон не убрал свой временный корень {run_root}"
