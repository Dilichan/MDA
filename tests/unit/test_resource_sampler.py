"""Resource samples cover only our live process tree with valid CPU deltas."""

from __future__ import annotations

import contextlib
import sys
from collections import namedtuple
from types import SimpleNamespace

import pytest

from mediadl.utils import processes

_ROOT_PID = 41001
_CHILD_PID = 41002
_FOREIGN_PID = 41999
_CpuTimes = namedtuple("CpuTimes", "user system children_user children_system")


class ProcessError(Exception):
    def __init__(self, pid=None, name=None, msg=None):
        super().__init__(msg or "process unavailable")
        self.pid = pid
        self.name = name
        self.msg = msg


class FakeProcess:
    def __init__(self, system, pid, *, created=1000.0, name="MDA"):
        self.system = system
        self.pid = pid
        self.created = created
        self.process_name = name
        self.user = 1.0
        self.kernel = 0.5
        self.children_user = 500.0
        self.children_system = 600.0
        self.rss = 123_000
        self.thread_count = 3
        self.descriptors = 7
        self.child_ids = []
        self.denied = set()
        self.gone = False
        self.in_oneshot = False
        self.metric_calls = []
        self.on_metric = {}

    @contextlib.contextmanager
    def oneshot(self):
        assert not self.in_oneshot
        self.in_oneshot = True
        try:
            yield
        finally:
            self.in_oneshot = False

    def _metric(self, name, value):
        assert self.in_oneshot, f"{name} bypassed psutil.oneshot"
        self.metric_calls.append(name)
        if self.gone:
            raise self.system.NoSuchProcess(self.pid)
        if name in self.denied:
            raise self.system.AccessDenied(self.pid)
        if name in self.on_metric:
            self.on_metric.pop(name)()
        return value

    def create_time(self):
        if self.gone:
            raise self.system.NoSuchProcess(self.pid)
        return self.created

    def is_running(self):
        return not self.gone

    def status(self):
        return self._metric("status", "running")

    def name(self):
        return self._metric("name", self.process_name)

    def children(self, recursive=False):
        assert recursive, "the sampler omitted grandchildren"
        return [FakeProcessView(self.system.table[pid]) for pid in self.child_ids]

    def cpu_times(self):
        return self._metric("cpu", _CpuTimes(
            self.user, self.kernel, self.children_user, self.children_system,
        ))

    def memory_info(self):
        return self._metric("rss", SimpleNamespace(rss=self.rss, vms=self.rss * 3))

    def num_threads(self):
        return self._metric("threads", self.thread_count)

    def __getattr__(self, name):
        supported = "num_handles" if sys.platform == "win32" else "num_fds"
        if name == supported:
            return lambda: self._metric(supported, self.descriptors)
        raise AttributeError(name)

    def cmdline(self):
        raise AssertionError("resource collection read private command arguments")

    def environ(self):
        raise AssertionError("resource collection read private process environment")

    def open_files(self):
        raise AssertionError("resource collection enumerated private file paths")


class FakeProcessView:
    """A psutil Process caches its initial identity, while the OS may reuse PID."""

    def __init__(self, state):
        self.state = state
        self.pid = state.pid
        self.cached_creation = state.created

    def create_time(self):
        return self.cached_creation

    def is_running(self):
        return not self.state.gone and self.state.created == self.cached_creation

    def __getattr__(self, name):
        return getattr(self.state, name)


class FakePsutil:
    Error = ProcessError
    NoSuchProcess = type("NoSuchProcess", (ProcessError,), {})
    AccessDenied = type("AccessDenied", (ProcessError,), {})
    ZombieProcess = type("ZombieProcess", (ProcessError,), {})
    WINDOWS = sys.platform == "win32"
    LINUX = sys.platform.startswith("linux")
    STATUS_ZOMBIE = "zombie"

    def __init__(self):
        self.table = {}
        self.requested = []
        self.root = self.add(_ROOT_PID)
        self.child = self.add(_CHILD_PID, name="ffmpeg")
        self.foreign = self.add(_FOREIGN_PID, name="ffmpeg")
        self.root.child_ids = [_CHILD_PID]

    def add(self, pid, **fields):
        process = FakeProcess(self, pid, **fields)
        self.table[pid] = process
        return process

    def Process(self, pid=None):
        self.requested.append(pid)
        assert pid != _FOREIGN_PID, "the sampler queried an unrelated same-name process"
        if pid not in self.table:
            raise self.NoSuchProcess(pid)
        return FakeProcessView(self.table[pid])

    def process_iter(self, *_args, **_kwargs):
        raise AssertionError("the sampler enumerated foreign processes")


@pytest.fixture
def sampler_tree(monkeypatch):
    assert hasattr(processes, "ProcessSampler"), "DEBUG has no bounded process resource sampler"
    system = FakePsutil()
    monkeypatch.setattr(processes, "psutil", system)
    monkeypatch.setattr(processes, "io_bytes", lambda pid: 10_000 + pid)
    return processes.ProcessSampler(root_pid=_ROOT_PID), system


def _by_pid(sample):
    return {entry["pid"]: entry for entry in sample["processes"]}


def test_sample_has_our_tree_only_and_does_not_collect_process_secrets(sampler_tree):
    sampler, system = sampler_tree
    sample = sampler.sample(now=100.0)
    rows = _by_pid(sample)

    assert set(rows) == {_ROOT_PID, _CHILD_PID}
    assert not system.foreign.metric_calls
    assert sample["elapsed_seconds"] is None and sample["gap_reset"] is False
    assert sample["truncated"] is False
    assert sample["sampled_at"].endswith(("Z", "+00:00"))
    for pid, row in rows.items():
        assert row["create_time"] == system.table[pid].created
        assert row["cpu_percent"] is None
        assert row["rss_bytes"] == 123_000
        assert row["threads"] == 3
        assert row["io_bytes"] == 10_000 + pid
        assert row["status"] == "ok"
        if sys.platform == "win32":
            assert row["handles"] == 7 and row["fds"] is None
        else:
            assert row["fds"] == 7 and row["handles"] is None


def test_cpu_uses_only_each_process_user_and_system_and_can_exceed_one_core(sampler_tree):
    sampler, system = sampler_tree
    sampler.sample(now=100.0)
    system.root.user += 40
    system.root.kernel += 5
    system.root.children_user += 50_000
    system.root.children_system += 60_000
    system.child.user += 2
    system.child.kernel += 1

    sample = sampler.sample(now=130.0)

    assert sample["elapsed_seconds"] == 30.0 and not sample["gap_reset"]
    assert _by_pid(sample)[_ROOT_PID]["cpu_percent"] == pytest.approx(150.0)
    assert _by_pid(sample)[_CHILD_PID]["cpu_percent"] == pytest.approx(10.0)


@pytest.mark.parametrize("now", [100.0, 99.0, 221.0])
def test_sleep_or_nonpositive_elapsed_resets_cpu_instead_of_reporting_wrong_rate(sampler_tree, now):
    sampler, system = sampler_tree
    sampler.sample(now=100.0)
    system.root.user += 30

    reset_sample = sampler.sample(now=now)

    assert reset_sample["gap_reset"] is True
    assert all(row["cpu_percent"] is None for row in reset_sample["processes"])
    system.root.user += 3
    following = sampler.sample(now=now + 30)
    assert not following["gap_reset"]
    assert _by_pid(following)[_ROOT_PID]["cpu_percent"] == pytest.approx(10.0)


def test_reused_pid_does_not_inherit_previous_process_cpu(sampler_tree):
    sampler, system = sampler_tree
    sampler.sample(now=100.0)
    system.child.created += 1
    system.child.user = 100_000
    system.child.kernel = 50_000

    rows = _by_pid(sampler.sample(now=130.0))

    assert rows[_CHILD_PID]["cpu_percent"] is None
    assert rows[_ROOT_PID]["cpu_percent"] == 0.0
    system.child.user += 3
    assert _by_pid(sampler.sample(now=160.0))[_CHILD_PID]["cpu_percent"] == pytest.approx(10.0)


def test_process_missing_from_one_generation_loses_its_old_baseline(sampler_tree):
    sampler, system = sampler_tree
    sampler.sample(now=100.0)
    system.root.child_ids.clear()
    assert _CHILD_PID not in _by_pid(sampler.sample(now=130.0))
    system.root.child_ids = [_CHILD_PID]
    system.child.user += 60

    assert _by_pid(sampler.sample(now=160.0))[_CHILD_PID]["cpu_percent"] is None


def test_reset_makes_next_sample_a_fresh_first_point(sampler_tree):
    sampler, system = sampler_tree
    sampler.sample(now=100.0)
    system.root.user += 50
    sampler.reset()

    fresh = sampler.sample(now=130.0)

    assert fresh["elapsed_seconds"] is None and fresh["gap_reset"] is False
    assert all(row["cpu_percent"] is None for row in fresh["processes"])


def test_access_denied_metric_is_unavailable_and_other_processes_still_sample(sampler_tree):
    sampler, system = sampler_tree
    system.child.denied.add("rss")

    rows = _by_pid(sampler.sample(now=100.0))

    assert rows[_ROOT_PID]["status"] == "ok"
    assert rows[_CHILD_PID]["status"] == "unavailable"
    assert rows[_CHILD_PID]["rss_bytes"] is None
    assert "AccessDenied" not in str(rows)


def test_child_disappearing_during_sample_does_not_cancel_live_root_metrics(sampler_tree):
    sampler, system = sampler_tree
    system.child.gone = True

    rows = _by_pid(sampler.sample(now=100.0))

    assert rows[_ROOT_PID]["status"] == "ok"
    assert _CHILD_PID not in rows or rows[_CHILD_PID]["status"] == "unavailable"


def test_burst_of_descendants_has_a_hard_sixty_four_process_metric_budget(sampler_tree):
    sampler, system = sampler_tree
    system.root.child_ids = [system.add(42_000 + number, name="ffmpeg").pid for number in range(100)]

    sample = sampler.sample(now=100.0)

    assert len(sample["processes"]) == 64
    assert _ROOT_PID in _by_pid(sample)
    assert sample["truncated"] is True
    queried = [process for process in system.table.values() if process.metric_calls]
    assert len(queried) <= 64, "the result was truncated after collecting all process metrics"


def test_child_tree_query_failure_is_explicit_and_keeps_our_process(sampler_tree, monkeypatch):
    sampler, system = sampler_tree

    def unavailable_tree(*_args, **_kwargs):
        raise system.AccessDenied(_ROOT_PID)

    monkeypatch.setattr(system.root, "children", unavailable_tree)
    sample = sampler.sample(now=100.0)

    assert _by_pid(sample)[_ROOT_PID]["rss_bytes"] == 123_000
    assert sample["truncated"] is True, "incomplete descendants were reported as a complete sample"


def test_process_name_is_bounded_without_reading_arguments(sampler_tree):
    sampler, system = sampler_tree
    system.child.process_name = "ffmpeg-" + "я" * 500

    row = _by_pid(sampler.sample(now=100.0))[_CHILD_PID]

    assert row["name"].startswith("ffmpeg-")
    assert len(row["name"]) <= 64


def test_pid_reused_after_enumeration_is_rejected_before_reading_metrics(sampler_tree, monkeypatch):
    sampler, system = sampler_tree
    original_children = system.root.children

    def replaced_after_enumeration(*args, **kwargs):
        views = original_children(*args, **kwargs)
        system.child.created += 1
        return views

    monkeypatch.setattr(system.root, "children", replaced_after_enumeration)
    row = _by_pid(sampler.sample(now=100.0))[_CHILD_PID]

    assert row["status"] == "unavailable"
    assert not system.child.metric_calls, "the sampler read metrics from an already reused PID"


@pytest.mark.parametrize("phase", ["rss", "io"])
def test_pid_reused_during_metrics_is_discarded_instead_of_becoming_a_cpu_baseline(
    sampler_tree, monkeypatch, phase,
):
    sampler, system = sampler_tree
    sampler.sample(now=100.0)

    def reuse_pid():
        system.child.created += 1
        system.child.user = 900_000
        system.child.rss = 987_654_321

    if phase == "rss":
        system.child.on_metric["rss"] = reuse_pid
    else:
        original_io = processes.io_bytes

        def io_reuses_pid(pid):
            if pid == _CHILD_PID:
                reuse_pid()
            return original_io(pid)

        monkeypatch.setattr(processes, "io_bytes", io_reuses_pid)

    rows = _by_pid(sampler.sample(now=130.0))
    row = rows[_CHILD_PID]
    assert rows[_ROOT_PID]["status"] == "ok"
    assert row["status"] == "unavailable"
    assert row["name"] == ""
    for field in ("cpu_percent", "rss_bytes", "threads", "fds", "handles", "io_bytes", "create_time"):
        assert row[field] is None, f"reused PID leaked {field} into the resource snapshot"
    system.child.on_metric.clear()
    monkeypatch.setattr(processes, "io_bytes", lambda pid: 10_000 + pid)
    assert _by_pid(sampler.sample(now=160.0))[_CHILD_PID]["cpu_percent"] is None
