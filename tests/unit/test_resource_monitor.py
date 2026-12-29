"""DEBUG collection remains asynchronous, bounded, and stops with its owner."""

from __future__ import annotations

import importlib
import importlib.util
import itertools
import json
import logging
import threading
import time

import pytest
from PySide6.QtCore import QTimer


class GateSampler:
    def __init__(self, *, held=False):
        self.release = threading.Event()
        if not held:
            self.release.set()
        self.entered = threading.Event()
        self.completed = threading.Event()
        self.lock = threading.Lock()
        self.calls = []
        self.active = 0
        self.max_active = 0
        self.reset_count = 0
        self.first = True

    def reset(self):
        with self.lock:
            assert self.active == 0, "reset raced with an in-flight sample"
            self.reset_count += 1
            self.first = True

    def sample(self, now=None):
        del now
        with self.lock:
            self.calls.append((threading.get_ident(), time.monotonic()))
            number = len(self.calls)
            self.active += 1
            self.max_active = max(self.max_active, self.active)
            cpu = None if self.first else 25.0
            self.first = False
        self.entered.set()
        try:
            assert self.release.wait(3), "test sampler was never released"
            return {
                "sampled_at": "2026-10-15T12:00:00+00:00",
                "elapsed_seconds": None if number == 1 else 30.0,
                "gap_reset": False,
                "processes": [{"pid": 1234, "cpu_percent": cpu, "rss_bytes": number}],
                "truncated": False,
            }
        finally:
            with self.lock:
                self.active -= 1
            self.completed.set()


@pytest.fixture
def monitor_api():
    name = "mediadl.services.resource_monitor"
    assert importlib.util.find_spec(name) is not None, "DEBUG has no background resource monitor"
    return importlib.import_module(name).ResourceMonitor


def _wait_sample(qtbot, monitor):
    qtbot.waitUntil(lambda: monitor.snapshot() is not None, timeout=1500)
    return monitor.snapshot()


def test_info_never_samples_and_debug_collects_without_a_server_or_room(monitor_api, qtbot):
    sampler = GateSampler()
    monitor = monitor_api(sampler=sampler, interval_seconds=30.0)
    try:
        assert monitor.snapshot() is None
        monitor.set_enabled(False)
        assert not sampler.calls
        monitor.set_enabled(True)
        sample = _wait_sample(qtbot, monitor)
        assert sample["processes"][0]["cpu_percent"] is None
        assert sampler.calls[0][0] != threading.get_ident()
    finally:
        monitor.close()
    assert monitor.snapshot() is None


def test_slow_sampling_does_not_block_qt_or_start_overlapping_workers(monitor_api, qtbot):
    sampler = GateSampler(held=True)
    monitor = monitor_api(sampler=sampler, interval_seconds=0.02)
    ticks = []
    heartbeat = QTimer()
    heartbeat.setInterval(5)
    heartbeat.timeout.connect(lambda: ticks.append(time.monotonic()))
    heartbeat.start()
    try:
        began = time.monotonic()
        monitor.set_enabled(True)
        assert time.monotonic() - began < 0.25, "DEBUG activation blocked in sampler.sample"
        qtbot.waitUntil(sampler.entered.is_set, timeout=1000)
        for _ in range(20):
            monitor.set_enabled(True)
            assert monitor.snapshot() is None
        qtbot.waitUntil(lambda: len(ticks) >= 4, timeout=1000)
        assert len(sampler.calls) == 1
        assert sampler.max_active == 1
        sampler.release.set()
        assert _wait_sample(qtbot, monitor)["processes"][0]["rss_bytes"] >= 1
    finally:
        sampler.release.set()
        heartbeat.stop()
        monitor.close()
    assert sampler.active == 0


def test_sampling_frequency_is_bounded_and_uses_one_worker(monitor_api, qtbot):
    sampler = GateSampler()
    monitor = monitor_api(sampler=sampler, interval_seconds=0.10)
    try:
        monitor.set_enabled(True)
        qtbot.waitUntil(lambda: len(sampler.calls) >= 3, timeout=1500)
        calls = sampler.calls.copy()
        assert len({thread_id for thread_id, _moment in calls}) == 1
        assert all(second[1] - first[1] >= 0.08 for first, second in itertools.pairwise(calls))
        assert sampler.max_active == 1
    finally:
        monitor.close()


def test_snapshot_returns_a_copy_and_never_triggers_an_extra_collection(monitor_api, qtbot):
    sampler = GateSampler()
    monitor = monitor_api(sampler=sampler, interval_seconds=30.0)
    try:
        monitor.set_enabled(True)
        first = _wait_sample(qtbot, monitor)
        first["processes"][0]["rss_bytes"] = -100
        first["truncated"] = True
        for _ in range(1000):
            copied = monitor.snapshot()
            assert copied["processes"][0]["rss_bytes"] == 1
            assert copied["truncated"] is False
        assert len(sampler.calls) == 1
    finally:
        monitor.close()


def test_info_discards_inflight_result_and_reenable_starts_with_fresh_baseline(monitor_api, qtbot):
    sampler = GateSampler(held=True)
    monitor = monitor_api(sampler=sampler, interval_seconds=30.0)
    try:
        monitor.set_enabled(True)
        qtbot.waitUntil(sampler.entered.is_set, timeout=1000)
        began = time.monotonic()
        monitor.set_enabled(False)
        assert time.monotonic() - began < 0.25, "INFO waited for a blocked process query"
        assert monitor.snapshot() is None
        sampler.release.set()
        qtbot.waitUntil(sampler.completed.is_set, timeout=1000)
        assert monitor.snapshot() is None, "an old DEBUG sample was published after INFO"
        monitor.set_enabled(True)
        fresh = _wait_sample(qtbot, monitor)
        assert fresh["processes"][0]["cpu_percent"] is None
        assert sampler.reset_count >= 2
        assert sampler.max_active == 1
    finally:
        sampler.release.set()
        monitor.close()


def test_close_clears_snapshot_and_cannot_be_reactivated_by_a_late_settings_signal(monitor_api, qtbot):
    sampler = GateSampler()
    monitor = monitor_api(sampler=sampler, interval_seconds=30.0)
    monitor.set_enabled(True)
    _wait_sample(qtbot, monitor)
    resets_before_close = sampler.reset_count

    monitor.close()
    closed_calls = len(sampler.calls)
    monitor.set_enabled(True)

    assert monitor.snapshot() is None
    assert len(sampler.calls) == closed_calls
    assert sampler.active == 0
    assert sampler.reset_count > resets_before_close, "close kept the previous process CPU baselines"


def test_debug_info_debug_during_one_blocked_sample_never_publishes_the_old_generation(monitor_api, qtbot):
    sampler = GateSampler(held=True)
    monitor = monitor_api(sampler=sampler, interval_seconds=30.0)
    try:
        monitor.set_enabled(True)
        qtbot.waitUntil(sampler.entered.is_set, timeout=1000)
        monitor.set_enabled(False)
        monitor.set_enabled(True)
        assert monitor.snapshot() is None
        sampler.release.set()
        fresh = _wait_sample(qtbot, monitor)
        assert fresh["processes"][0]["rss_bytes"] >= 2, "an old-generation sample became current"
        assert fresh["processes"][0]["cpu_percent"] is None
        assert sampler.max_active == 1
    finally:
        sampler.release.set()
        monitor.close()


def test_close_during_sampling_discards_late_result_and_resets_on_the_worker(monitor_api, qtbot):
    sampler = GateSampler(held=True)
    monitor = monitor_api(sampler=sampler, interval_seconds=30.0)
    try:
        monitor.set_enabled(True)
        qtbot.waitUntil(sampler.entered.is_set, timeout=1000)
        resets_before_close = sampler.reset_count
        worker_id = sampler.calls[0][0]
        began = time.monotonic()

        monitor.close()

        assert time.monotonic() - began < 1.0, "close waited for a blocked process query"
        assert monitor.snapshot() is None
        sampler.release.set()
        qtbot.waitUntil(lambda: sampler.active == 0 and sampler.reset_count > resets_before_close,
                        timeout=1500)
        qtbot.waitUntil(lambda: not any(thread.ident == worker_id for thread in threading.enumerate()),
                        timeout=1500)
        assert monitor.snapshot() is None
        assert len(sampler.calls) == 1
    finally:
        sampler.release.set()
        monitor.close()


def test_debug_record_is_structured_and_info_does_not_emit_resource_records(monitor_api, qtbot, caplog):
    sampler = GateSampler()
    monitor = monitor_api(sampler=sampler, interval_seconds=30.0)
    try:
        with caplog.at_level(logging.DEBUG, logger="mediadl.services.resource_monitor"):
            monitor.set_enabled(True)
            _wait_sample(qtbot, monitor)
            records = [record for record in caplog.records if "sampled_at" in record.getMessage()]
            assert len(records) == 1
            assert records[0].levelno == logging.DEBUG
            text = records[0].getMessage()
            parsed = json.loads(text[text.index("{"):])
            assert parsed["processes"][0]["rss_bytes"] == 1
            monitor.set_enabled(False)
            assert monitor.snapshot() is None
            assert len([record for record in caplog.records if "sampled_at" in record.getMessage()]) == 1
    finally:
        monitor.close()
