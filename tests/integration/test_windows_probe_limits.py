"""Committed-memory and user-CPU limits of the existing Windows Job owner."""
from __future__ import annotations

import ctypes
import importlib.util
import inspect
import json
import subprocess
import sys
import time
from ctypes import wintypes

import pytest

from mediadl.utils import processes
from tests.integration.test_windows_media_sandbox import media as media
from tests.integration.test_windows_media_sandbox import pilot as pilot
from tests.integration.test_windows_media_sandbox import (
    test_actual_probe_cancellation_reaps_old_process_before_next_selection as verify_cancellation,
)

pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="native Windows Job budgets")
BASELINE = None
MIB = 1024 * 1024


class Basic(ctypes.Structure):
    _fields_ = [("process_time", ctypes.c_longlong), ("job_time", ctypes.c_longlong),
        ("flags", wintypes.DWORD), ("working_min", ctypes.c_size_t), ("working_max", ctypes.c_size_t),
        ("processes", wintypes.DWORD), ("affinity", ctypes.c_size_t),
        ("priority", wintypes.DWORD), ("scheduling", wintypes.DWORD)]


class Counters(ctypes.Structure):
    _fields_ = [(name, ctypes.c_ulonglong) for name in (
        "read_operations", "write_operations", "other_operations", "read_bytes", "write_bytes", "other_bytes")]


class Extended(ctypes.Structure):
    _fields_ = [("basic", Basic), ("io", Counters), ("process_memory", ctypes.c_size_t),
        ("job_memory", ctypes.c_size_t), ("peak_process", ctypes.c_size_t), ("peak_job", ctypes.c_size_t)]


class Accounting(ctypes.Structure):
    _fields_ = [(name, ctypes.c_longlong) for name in ("user", "kernel", "period_user", "period_kernel")] + [
        (name, wintypes.DWORD) for name in ("faults", "total_processes", "active_processes", "terminated_processes")]


class JobOracle:
    def __init__(self):
        self.kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        self.kernel.QueryInformationJobObject.argtypes = [wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID,
                                                        wintypes.DWORD, wintypes.LPVOID]
        self.kernel.QueryInformationJobObject.restype = wintypes.BOOL
        self.kernel.GetHandleInformation.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
        self.kernel.GetHandleInformation.restype = wintypes.BOOL
        self.kernel.GetProcessTimes.argtypes = [wintypes.HANDLE, *([ctypes.POINTER(wintypes.FILETIME)] * 4)]
        self.kernel.GetProcessTimes.restype = wintypes.BOOL

    def user_seconds(self, child):
        created, exited, kernel, user = (wintypes.FILETIME() for _ in range(4))
        assert self.kernel.GetProcessTimes(int(child._handle), ctypes.byref(created), ctypes.byref(exited),
                                          ctypes.byref(kernel), ctypes.byref(user))
        return ((user.dwHighDateTime << 32) | user.dwLowDateTime) / 10_000_000

    def query(self, api, child, *, accounting=False):
        job = api._OWNED[child]._job
        value = Accounting() if accounting else Extended()
        assert self.kernel.QueryInformationJobObject(job._handle, 1 if accounting else 9,
            ctypes.byref(value), ctypes.sizeof(value), None), ctypes.WinError(ctypes.get_last_error())
        return value


@pytest.fixture(scope="module")
def api():
    if BASELINE is None:
        return processes
    spec = importlib.util.spec_from_file_location("mediadl.utils._job_limits_baseline", BASELINE)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def owned(request, api):
    children = []
    def cleanup():
        for child in reversed(children):
            api.stop_tree(child)
            child.wait(timeout=5)
            api.release_owned(child)
            for stream in (child.stdin, child.stdout, child.stderr):
                if stream is not None:
                    stream.close()
            child._handle.Close()
            assert child not in api._OWNED
    request.addfinalizer(cleanup)

    def spawn(arguments, *, limits=None, **options):
        # Immutable old API is exercised in its supported shape. Failure must
        # be the real unlimited behavior, not a missing new type/keyword.
        if "resource_limits" in inspect.signature(api.popen_owned).parameters:
            options["resource_limits"] = limits
        if options.get("popen_factory") is not None and "atomic_job" in inspect.signature(api.popen_owned).parameters:
            options["atomic_job"] = True
        child = api.popen_owned(arguments, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                **api.quiet_kwargs(), **options)
        children.append(child)
        return child
    spawn.children = children
    return spawn


def limits(api, memory=64 * MIB, cpu=60):
    kind = getattr(api, "ProcessLimits", None)
    return kind(memory_bytes=memory, cpu_seconds=cpu) if kind else None


ALLOCATE = '''import ctypes,json
k=ctypes.WinDLL('kernel32',use_last_error=True)
k.VirtualAlloc.argtypes=[ctypes.c_void_p,ctypes.c_size_t,ctypes.c_ulong,ctypes.c_ulong]
k.VirtualAlloc.restype=ctypes.c_void_p
k.VirtualFree.argtypes=[ctypes.c_void_p,ctypes.c_size_t,ctypes.c_ulong]
k.VirtualFree.restype=ctypes.c_int
p=k.VirtualAlloc(None,96*1024*1024,0x3000,4)
error=ctypes.get_last_error() if not p else 0
if p: assert k.VirtualFree(p,0,0x8000)
print(json.dumps({'allocated':bool(p),'error':error}))
'''


def capture(api, child, timeout=10):
    output, error = api.capture_bounded(child, stdout_limit=65536, stderr_limit=65536, timeout=timeout)
    return output, error


def test_real_committed_virtual_alloc_is_denied_with_healthy_ordinary_control(api, owned):
    oracle = JobOracle()
    control = owned([sys.executable, "-c", ALLOCATE])
    ordinary = oracle.query(api, control)
    output, error = capture(api, control)
    assert control.returncode == 0 and json.loads(output)["allocated"] is True, error
    assert ordinary.basic.flags == 0x2000 and ordinary.job_memory == ordinary.basic.job_time == 0
    restricted = owned([sys.executable, "-c", ALLOCATE], limits=limits(api))
    output, error = capture(api, restricted)
    assert restricted.returncode == 0, error
    result = json.loads(output)
    assert result["allocated"] is False, "committed allocation bypassed the job memory budget"
    assert result["error"] in {8, 1455}, result
    actual = oracle.query(api, restricted)
    assert actual.basic.flags == 0x2202 and actual.job_memory == 64 * MIB
    assert actual.process_memory == 0 and actual.basic.process_time == 600_000_000
    assert actual.basic.job_time == 0
    assert actual.basic.working_min == actual.basic.working_max == 0


def test_real_job_user_cpu_budget_does_not_count_sleep_as_wall_time(api, owned, tmp_path):
    marker = tmp_path / "exact-busy-pid"
    code = ("import os,pathlib,time; time.sleep(1.3); print('SLEPT',os.getpid(),flush=True); "
            f"pathlib.Path({str(marker)!r}).write_text(str(os.getpid()))\nwhile True: pass\n")
    started = time.monotonic()
    # A venv python.exe can redirect to another process. Query the exact busy
    # process; aggregate Job CPU is not a per-process measurement.
    child = owned([sys._base_executable, "-u", "-c", code], limits=limits(api, memory=128 * MIB, cpu=1))
    oracle, samples, identified = JobOracle(), [], False
    configured = oracle.query(api, child)
    # Observe native process exit, independently of pipe EOF: a different
    # inherited writer can hold a captured pipe after this process has died.
    deadline = started + 30
    while child.poll() is None and time.monotonic() < deadline:
        if not identified and marker.exists():
            assert int(marker.read_text()) == child.pid
            assert child.stdout.readline(64).decode().split() == ["SLEPT", str(child.pid)]
            identified = True
        samples.append({"wall": round(time.monotonic() - started, 3),
                        "process_user": oracle.user_seconds(child)})
        time.sleep(.2)
    print("WINDOWS_PROBE_CPU_SAMPLES=" + json.dumps(samples))
    assert child.poll() is not None, "no native quota exit before the fixed 30s diagnostic safety deadline"
    if not identified:
        assert marker.exists() and int(marker.read_text()) == child.pid
        assert child.stdout.readline(64).decode().split() == ["SLEPT", str(child.pid)]
    assert child.returncode & 0xFFFFFFFF == 0xC0000044, "expected native STATUS_QUOTA_EXCEEDED"
    assert configured.basic.flags == 0x2202
    assert configured.basic.process_time == 10_000_000 and configured.basic.job_time == 0
    accounting = oracle.query(api, child, accounting=True)
    user_seconds = oracle.user_seconds(child)
    print("WINDOWS_PROBE_CPU=" + json.dumps({"process_user_seconds": user_seconds,
        "job_user_seconds": accounting.user / 10_000_000,
        "wall_seconds": time.monotonic() - started, "returncode": child.returncode,
        "policy": "per-process user CPU; exact native process handle"}))
    wall_seconds = time.monotonic() - started
    # The SDK promises periodic checks, not an instantaneous CPU threshold.
    # The deadline bounds this oracle, not a stricter product CPU guarantee.
    assert .8 <= user_seconds <= wall_seconds, user_seconds
    assert wall_seconds >= 2.0


def test_default_probe_policy_job_has_total_commit_and_user_cpu_limits(api, owned, pilot, media):
    binary = pilot.directory / "ffprobe.exe"
    policy = api.media_probe_policy(binary)
    with media.open("rb") as selected:
        child = owned([str(binary), "-v", "error", "-show_entries", "format=duration", "-of", "json",
            *policy.input_arguments], limits=getattr(policy, "resource_limits", None),
            popen_factory=policy.popen_factory, stdin=selected)
    actual = JobOracle().query(api, child)
    output, error = capture(api, child)
    assert child.returncode == 0 and float(json.loads(output)["format"]["duration"]) > 0, error
    assert actual.basic.flags == 0x2202 and actual.job_memory == 512 * MIB
    assert actual.basic.process_time == 60 * 10_000_000 and actual.basic.job_time == 0
    assert actual.process_memory == 0


def test_actual_service_probe_sample_cancel_and_next_launch_keep_limits(pilot, media, tmp_path, monkeypatch, owned):
    from mediadl.media.ffprobe_service import FFprobeService

    original, observed = processes.popen_owned, []
    def record(*args, **options):
        child = original(*args, **options)
        owned.children.append(child)
        query = JobOracle().query(processes, child)
        observed.append((query.basic.flags, query.job_memory, query.basic.process_time, query.basic.job_time))
        return child
    with monkeypatch.context() as boundary:
        boundary.setattr(processes, "popen_owned", record)
        service = FFprobeService(pilot.directory / "ffprobe.exe", flat_media=True)
        assert service.probe(media, timeout=15).duration > 0
        assert service.sample_bitrates(media, seconds=2, timeout=15)
    assert observed == [(0x2202, 512 * MIB, 600_000_000, 0)] * 2
    # Service has already consumed/closed its pipes; teardown only waits/reaps.
    verify_cancellation(pilot, media, tmp_path, monkeypatch)


def test_job_limit_setup_failure_closes_job_before_any_child_instruction(api, owned, tmp_path, monkeypatch):
    oracle = JobOracle()
    real_loader, handles, spawned = ctypes.WinDLL, [], []
    real = real_loader("kernel32", use_last_error=True)
    def refused(handle, *_args):
        handles.append(handle)
        ctypes.set_last_error(50)
        return 0
    class Kernel:
        SetInformationJobObject = staticmethod(refused)
        def __getattr__(self, name):
            return getattr(real, name)
    proxy = Kernel()
    def load(name, *args, **kwargs):
        return proxy if name == "kernel32" else real_loader(name, *args, **kwargs)
    marker = tmp_path / "first-instruction"
    def factory(*args, **kwargs):
        spawned.append(True)
        child = subprocess.Popen(*args, **kwargs)
        owned.children.append(child)
        return child
    with monkeypatch.context() as boundary:
        boundary.setattr(ctypes, "WinDLL", load)
        with pytest.raises(OSError):
            owned([sys.executable, "-c", f"open({str(marker)!r},'w').write('ran')"],
                  limits=limits(api), popen_factory=factory)
    assert not spawned and not marker.exists()
    assert len(handles) == 1
    flags = wintypes.DWORD()
    assert not oracle.kernel.GetHandleInformation(handles[0], ctypes.byref(flags))
    assert ctypes.get_last_error() == 6
