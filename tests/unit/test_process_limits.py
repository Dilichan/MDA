"""Typed Windows budgets must never silently become unsupported limits."""
from __future__ import annotations

import sys
from dataclasses import FrozenInstanceError
from pathlib import Path

import pytest

from mediadl.utils import processes


@pytest.mark.parametrize("memory,cpu", [
    (0, 1), (1, 0), (-1, 1), (1, -1), (True, 1), (1, True),
    (1.5, 1), (1, "1"), (1 << 63, 1), (1, ((1 << 63) - 1) // 10_000_000 + 1),
])
def test_invalid_budgets_fail_at_typed_boundary(memory, cpu):
    with pytest.raises(ValueError):
        processes.ProcessLimits(memory_bytes=memory, cpu_seconds=cpu)


def test_budget_is_frozen_after_validation():
    budget = processes.ProcessLimits(memory_bytes=512 * 1024 * 1024, cpu_seconds=60)
    with pytest.raises(FrozenInstanceError):
        budget.memory_bytes = 1


@pytest.mark.skipif(sys.platform == "win32", reason="explicit unsupported-platform boundary")
def test_explicit_windows_budget_fails_before_nonwindows_spawn():
    attempts = []
    def forbidden(*_args, **_kwargs):
        attempts.append(True)
        raise AssertionError("unsupported limits reached process creation")
    with pytest.raises(OSError):
        processes.popen_owned([sys.executable, "-c", "pass"], popen_factory=forbidden,
            resource_limits=processes.ProcessLimits(memory_bytes=1024, cpu_seconds=1))
    assert not attempts


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="actual native Linux policy")
def test_linux_keeps_existing_helper_budgets_instead_of_windows_job_limits():
    policy = processes.media_probe_policy(Path(sys.executable).resolve())
    assert policy.resource_limits is None
    assert policy.input_arguments == ("-threads", "1", "/proc/self/fd/0")
