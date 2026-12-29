"""Родитель видит настоящий исход дочернего pytest (`tests/unit/isolated_child.py`).

Сценарий: тесты с настоящим проигрывателем запускают себя дочерним pytest.
Без libmpv ребёнок пропускается, код возврата у пропуска 0, и родитель,
смотревший только на код, засчитывал пропуск как PASSED
(`test_interleaved_sleep_restart.py` на Windows без libmpv).

Здесь ребёнок — крошечный файл в песочнице со своим `pytest.ini`, без
проигрывателя и без плагинов, а исход у него гарантирован: успех, пропуск,
отказ, ошибка фикстуры, отказ процесса после отчёта, неверный адрес,
зависание. Родитель обязан повторить каждый исход, а зависшего ребёнка —
снять вместе с деревом.
"""

from __future__ import annotations

import os
from pathlib import Path

import psutil
import pytest

from tests.unit.isolated_child import run_isolated_child

CHILD = '''
import atexit
import os
import time
from pathlib import Path

import pytest


@pytest.fixture
def broken():
    raise RuntimeError("fixture broke in the child")


def test_passes():
    pass


def test_skips():
    pytest.skip("real libmpv is unavailable")


def test_fails():
    assert 1 == 2, "child assertion"


def test_fixture_errors(broken):
    pass


def test_crashes_after_its_report():
    # The report says "passed", the process then dies with a code of its own.
    atexit.register(os._exit, 3)


def test_hangs():
    Path(os.environ["MDA_CHILD_PID_FILE"]).write_text(str(os.getpid()), encoding="ascii")
    time.sleep(120)
'''

# Предохранитель обычного ребёнка; решение — по его отчёту.
CHILD_LIMIT_SECONDS = 120
# Граница для зависшего ребёнка: заведомо короче его сна.
HANG_LIMIT_SECONDS = 15


@pytest.fixture
def child(tmp_path: Path) -> dict:
    folder = tmp_path / "child"
    folder.mkdir()
    (folder / "pytest.ini").write_text("[pytest]\n", encoding="ascii")
    test_file = folder / "test_child_outcomes.py"
    test_file.write_text(CHILD, encoding="utf-8")
    env = {**os.environ, "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1",
           "MDA_CHILD_PID_FILE": str(tmp_path / "child.pid")}
    env.pop("PYTEST_ADDOPTS", None)
    return {"file": test_file, "dir": folder, "env": env, "pid_file": tmp_path / "child.pid",
            "reports": tmp_path}


def _run(child: dict, name: str, timeout: float = CHILD_LIMIT_SECONDS) -> None:
    run_isolated_child(child["file"], name, child["reports"], timeout=timeout,
                       env=child["env"], cwd=child["dir"])


def test_a_passing_child_passes(child):
    _run(child, "test_passes")


def test_a_skipped_child_is_a_skip_not_a_pass(child):
    """Ключевое требование: пропуск ребёнка — SKIPPED у родителя, с причиной."""
    with pytest.raises(pytest.skip.Exception, match="real libmpv is unavailable"):
        _run(child, "test_skips")


@pytest.mark.parametrize(("name", "expected"), [
    ("test_fails", "child assertion"),
    ("test_fixture_errors", "fixture broke in the child"),
    ("test_crashes_after_its_report", "code 3"),
    ("test_missing", "no report|0 cases"),
])
def test_a_broken_child_fails_the_parent(child, name, expected):
    with pytest.raises(pytest.fail.Exception, match=expected):
        _run(child, name)


def test_a_hung_child_fails_and_is_removed(child):
    with pytest.raises(pytest.fail.Exception, match="did not finish"):
        _run(child, "test_hangs", timeout=HANG_LIMIT_SECONDS)
    assert child["pid_file"].is_file(), "предусловие: ребёнок успел начать тест"
    pid = int(child["pid_file"].read_text(encoding="ascii"))
    try:
        alive = psutil.Process(pid).is_running()
    except psutil.NoSuchProcess:
        alive = False
    assert not alive, f"зависший ребёнок {pid} пережил родителя"
