"""Один тест в отдельном процессе pytest — с настоящим исходом ребёнка.

Тест, которому нужен свой процесс (свежий `QGuiApplication`, настоящий
проигрыватель, другие исходники), запускает себя дочерним pytest. Код
возврата ребёнка говорит только «не упал»: пропуск в ребёнке тоже даёт 0, и
родитель засчитывал такой пропуск как PASSED. Поэтому исход читается из
junit-xml ребёнка:

* отказ или ошибка ребёнка — отказ родителя с выводом ребёнка;
* пропуск ребёнка — пропуск родителя с той же причиной;
* не ровно один случай или нет отчёта — отказ: проверено не то.

Ожидание ограничено: по истечении дерево ребёнка снимается и родитель
падает с выводом. Прерывание родителя тоже снимает ребёнка.
"""

from __future__ import annotations

import os
import subprocess
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path
from xml.etree import ElementTree

import pytest

from mediadl.utils import processes

REPORT_NAME = "isolated-child.xml"


def run_isolated_child(
    test_file: str | Path,
    node_name: str,
    report_dir: Path,
    *,
    timeout: float,
    env: Mapping[str, str] | None = None,
    pytest_args: Sequence[str] = (),
    cwd: Path | None = None,
) -> None:
    """Прогнать ``test_file::node_name`` дочерним pytest и повторить его исход.

    ``env`` — всё окружение ребёнка (по умолчанию копия текущего); флаг
    «я ребёнок» ставит вызывающий. ``pytest_args`` идут перед адресом теста.
    Возвращается только при успехе ребёнка; пропуск ребёнка — ``pytest.skip``.
    """
    report = report_dir / REPORT_NAME
    report.unlink(missing_ok=True)
    child_env = dict(os.environ if env is None else env)
    child_env.setdefault("PYTHONIOENCODING", "utf-8")
    command = [
        sys.executable, "-m", "pytest", "-p", "no:cacheprovider", "-q", "--tb=short",
        *pytest_args, "--junitxml", str(report), f"{test_file}::{node_name}",
    ]
    # Ребёнок без своего консольного окна, даже если родитель без консоли.
    window = {"creationflags": subprocess.CREATE_NO_WINDOW} if sys.platform == "win32" else {}
    process = subprocess.Popen(
        command, cwd=cwd, env=child_env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        text=True, encoding="utf-8", errors="replace", **window,
    )
    try:
        stdout, stderr = process.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        processes.stop_tree(process)
        stdout, stderr = process.communicate()
        pytest.fail(
            f"isolated child did not finish in {timeout:g} s:\n{stdout}{stderr}", pytrace=False,
        )
    except BaseException:
        processes.stop_tree(process)
        process.communicate()
        raise
    output = stdout + stderr
    if not report.is_file():
        pytest.fail(
            f"isolated child wrote no report (code {process.returncode}):\n{output}",
            pytrace=False,
        )
    cases = ElementTree.parse(report).getroot().findall(".//testcase")
    if len(cases) != 1:
        pytest.fail(
            f"isolated child ran {len(cases)} cases instead of one:\n{output}", pytrace=False,
        )
    for outcome in ("failure", "error"):
        found = cases[0].find(outcome)
        if found is not None:
            pytest.fail(
                f"isolated child {outcome}: {found.get('message', '')}\n{output}", pytrace=False,
            )
    if process.returncode != 0:
        pytest.fail(
            f"isolated child exited with code {process.returncode}:\n{output}", pytrace=False,
        )
    skipped = cases[0].find("skipped")
    if skipped is not None:
        pytest.skip("isolated child skipped: " + skipped.get("message", ""))
