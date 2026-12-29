"""Render real application pages and the statistics tab in a fresh Qt process."""

from __future__ import annotations

import io
import json
import os
import shutil
import subprocess
import sys
import tarfile
from pathlib import Path

import pytest

from mediadl.utils import processes


def _run_pages(request, tmp_path, *arguments):
    root = Path(__file__).resolve().parents[2]
    environment = dict(os.environ, QT_QPA_PLATFORM="offscreen", PYTHONIOENCODING="utf-8",
                       PYTHONUNBUFFERED="1")
    revision = (request.config.getoption("--achievement-baseline-revision")
                or request.config.getoption("--statistics-ui-baseline-revision"))
    # Use the same runner-owned filesystem for both source variants. Repeated
    # Qt/Python lookups through Docker's Windows bind mount consumed the page
    # deadline, while the baseline already ran from local temporary storage.
    runtime = tmp_path / "application"
    runtime.mkdir()
    if revision:
        # Only product src changes. The current checks exercise the old code
        # and QML, and extraction stays below the canonical runner's root.
        packed = subprocess.run(
            ["git", "archive", revision, "src"], cwd=root, check=True, capture_output=True,
        ).stdout
        with tarfile.open(fileobj=io.BytesIO(packed)) as archive:
            archive.extractall(runtime, filter="data")
    else:
        shutil.copytree(root / "src", runtime / "src",
                        ignore=shutil.ignore_patterns("__pycache__", "*.pyc", "*.pyo"))
    environment["PYTHONPATH"] = os.pathsep.join((str(runtime / "src"), str(root / "src")))
    child = subprocess.Popen(
        [sys.executable, "-m", "checks.pages", "--width", "900", *arguments], cwd=root,
        env=environment,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        text=True, encoding="utf-8", errors="replace", **processes.quiet_kwargs(),
    )
    try:
        stdout, stderr = child.communicate(timeout=60)
    except subprocess.TimeoutExpired as error:
        processes.stop_tree(child)
        stdout, stderr = child.communicate()
        phases = [line for line in stdout.splitlines() if line.startswith("==")]
        phase = phases[-1][:200] if phases else "no phase marker received"
        stdout_tail = stdout.encode("utf-8", "replace")[-8192:].decode("utf-8", "replace")
        stderr_tail = stderr.encode("utf-8", "replace")[-8192:].decode("utf-8", "replace")
        raise AssertionError(
            f"checks.pages exceeded its 60s deadline; last phase: {phase}\n"
            f"stdout tail (8 KiB):\n{stdout_tail}\nstderr tail (8 KiB):\n{stderr_tail}"
        ) from error
    except BaseException:
        processes.stop_tree(child)
        child.communicate()
        raise
    assert child.returncode == 0, stdout + stderr
    return stdout


def test_page_timeout_keeps_the_phase_and_bounded_logs_after_owned_cleanup(monkeypatch, tmp_path):
    stopped = []

    class HeldChild:
        calls = 0

        def communicate(self, timeout=None):
            self.calls += 1
            if self.calls == 1:
                assert timeout == 60
                raise subprocess.TimeoutExpired("controlled checks.pages child", timeout)
            assert stopped == [self]
            return ("old stdout " + "я" * 12000 + "\n== Statistics checkpoint ==\nlast stdout",
                    "old stderr " + "ж" * 12000 + "\nlast stderr")

    child = HeldChild()
    monkeypatch.setattr(subprocess, "Popen", lambda *_args, **_kwargs: child)
    monkeypatch.setattr(processes, "stop_tree", stopped.append)
    from types import SimpleNamespace

    request = SimpleNamespace(config=SimpleNamespace(getoption=lambda _name: ""))
    with pytest.raises(AssertionError, match="60s deadline") as failure:
        _run_pages(request, tmp_path)
    message = str(failure.value)
    assert "last phase: == Statistics checkpoint ==" in message
    assert "last stdout" in message and "last stderr" in message
    assert "old stdout" not in message and "old stderr" not in message
    assert len(message.encode("utf-8")) < 17_000
    assert stopped == [child] and child.calls == 2


def test_actual_main_startup_modal_priority(request, tmp_path):
    stdout = _run_pages(request, tmp_path, "--startup-modals")
    assert "заметка выпуска открывается раньше ожидающей награды" in stdout
    assert "после заметки выпуска открывается сохранённая новая награда" in stdout


def test_actual_application_pages_include_statistics(record_property, request, tmp_path):
    stdout = _run_pages(request, tmp_path)
    assert "Статистика и достижения" in stdout
    assert "статистика прочитана настоящим контроллером" in stdout
    assert "новое достижение использует отдельный модальный AppDialog" in stdout
    assert "другой AppDialog удерживает новое достижение в очереди" in stdout
    metrics_line = next(line for line in stdout.splitlines() if line.startswith("STATISTICS_METRICS="))
    metrics = json.loads(metrics_line.split("=", 1)[1])
    assert [sample["state"] for sample in metrics] == ["visible-statistics", "minimized", "hidden"]
    assert all(sample["dashboard_reads"] == {"history": 0, "archive": 0} for sample in metrics[1:])
    record_property("statistics_resources", json.dumps(metrics))
