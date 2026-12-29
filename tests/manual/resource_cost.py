"""Measure 100 real samples of this runner and its own held child.

Explicitly invoke through scripts/test.ps1 -OnlyPytest ... or the Deck
runner. Deck dependencies, child files and profile stay below its owned root.
An optional adjacent _resource_processes_under_test.py is a transferred source
snapshot; otherwise the current repository source is measured.
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import signal
import statistics
import subprocess
import sys
import time
from pathlib import Path

import pytest

_CHILD = """
import os
import sys
import threading
from pathlib import Path
root = Path(sys.argv[1])
held_memory = bytearray(8 * 1024 * 1024)
files = [(root / ('held-' + str(number))).open('wb') for number in range(4)]
stop = threading.Event()
threads = [threading.Thread(target=stop.wait, daemon=True) for _ in range(4)]
for thread in threads:
    thread.start()
print('READY:' + str(os.getpid()), flush=True)
try:
    for line in sys.stdin:
        if line.strip() == 'STOP':
            break
finally:
    stop.set()
    for thread in threads:
        thread.join(timeout=1)
    for file in files:
        file.close()
"""


def _run_root(tmp_path):
    if os.environ.get("MDA_TEST_RUN_ROOT"):
        root = Path(os.environ["MDA_TEST_RUN_ROOT"]).resolve(strict=True)
        assert (root / ".owner").is_file()
    elif sys.platform == "win32":
        root = Path(os.environ["TMP"]).resolve(strict=True).parent
        if not (root / ".mda-test-owner.json").is_file():
            pytest.skip("requires the isolated Windows test runner")
    else:
        pytest.skip("requires the isolated Deck test runner")
    assert tmp_path.resolve(strict=True).is_relative_to(root)
    return root


def _load_sampler(tmp_path):
    if importlib.util.find_spec("psutil") is None:
        dependency_root = tmp_path / "dependencies"
        dependency_root.mkdir(mode=0o700)
        install = subprocess.run(
            [sys.executable, "-m", "pip", "install", "--quiet", "--disable-pip-version-check",
             "--only-binary=:all:", "--target", str(dependency_root), "psutil==7.2.2"],
            capture_output=True, timeout=60, check=False,
        )
        assert install.returncode == 0, "temporary psutil dependency could not be installed"
        sys.path.insert(0, str(dependency_root))
    staged_source = Path(__file__).with_name("_resource_processes_under_test.py")
    source = staged_source if staged_source.is_file() else (
        Path(__file__).resolve().parents[2] / "src" / "mediadl" / "utils" / "processes.py"
    )
    spec = importlib.util.spec_from_file_location("mda_resource_cost_processes", source)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module, hashlib.sha256(source.read_bytes()).hexdigest()


def _own_counts(psutil):
    own = psutil.Process(os.getpid())
    with own.oneshot():
        descriptors = own.num_handles() if sys.platform == "win32" else own.num_fds()
        return own.memory_info().rss, own.num_threads(), descriptors


def test_real_sampler_cost_and_process_cleanup(tmp_path, capsys):
    _run_root(tmp_path)
    module, source_hash = _load_sampler(tmp_path)
    child_root = tmp_path / "child"
    child_root.mkdir(mode=0o700)
    old_term = signal.getsignal(signal.SIGTERM)

    def interrupted(_number, _frame):
        raise RuntimeError("resource cost check interrupted")

    signal.signal(signal.SIGTERM, interrupted)
    child = None
    try:
        child = subprocess.Popen(
            [sys.executable, "-u", "-c", _CHILD, str(child_root)],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True,
        )
        ready = child.stdout.readline().strip()
        assert ready.startswith("READY:")
        workload_pid = int(ready.split(":", 1)[1])
        sampler = module.ProcessSampler()
        before = _own_counts(module.psutil)
        durations = []
        first = None
        last = None
        cpu_began = time.process_time()
        for _number in range(100):
            began = time.perf_counter()
            sample = sampler.sample()
            durations.append((time.perf_counter() - began) * 1000)
            first = first or sample
            last = sample
        cpu_seconds = time.process_time() - cpu_began
        after = _own_counts(module.psutil)
        rows = {row["pid"]: row for row in first["processes"]}
        # Windows venv Python may keep a small redirector between pytest and
        # the actual worker. Both PIDs belong to this one controlled launch.
        assert set(rows) == {os.getpid(), child.pid, workload_pid}
        assert all(row["status"] == "ok" and row["cpu_percent"] is None for row in rows.values())
        assert rows[workload_pid]["rss_bytes"] >= 8 * 1024 * 1024
        assert rows[workload_pid]["threads"] >= 5
        assert all(row["cpu_percent"] is not None for row in last["processes"])
        assert after[1] == before[1], "sampling leaked a thread"
        assert after[2] == before[2], "sampling leaked a descriptor/handle"
        ordered = sorted(durations)
        summary = json.dumps({
            "platform": sys.platform, "python": sys.version.split()[0],
            "psutil": module.psutil.__version__, "source_sha256": source_hash,
            "samples": len(durations), "processes": len(rows),
            "wall_ms_p50": round(statistics.median(durations), 4),
            "wall_ms_p95": round(ordered[94], 4), "wall_ms_max": round(max(durations), 4),
            "cpu_ms_total": round(cpu_seconds * 1000, 4),
            "cpu_ms_per_sample": round(cpu_seconds * 10, 4),
            "estimated_one_core_percent_at_30s": round(cpu_seconds / 100 / 30 * 100, 6),
            "own_rss_before": before[0], "own_rss_after": after[0],
            "own_threads_before": before[1], "own_threads_after": after[1],
            "own_descriptors_before": before[2], "own_descriptors_after": after[2],
        }, sort_keys=True)
        with capsys.disabled():
            print("RESOURCE_COST " + summary)
    finally:
        if child is not None:
            if child.poll() is None:
                try:
                    child.communicate("STOP\n", timeout=2)
                except subprocess.TimeoutExpired:
                    child.kill()
                    child.communicate(timeout=2)
            assert child.poll() is not None
            with capsys.disabled():
                print("resource_cost_child_reaped=True")
        signal.signal(signal.SIGTERM, old_term)
