"""Repeated early Linux crashes must keep the latest stack without unbounded logs."""

from __future__ import annotations

import faulthandler
import logging
import os
import sys
import tracemalloc

import pytest

from mediadl.services import crash_reports

MAX_EXPECTED_FAULT_BYTES = 256 * 1024
LOGGER = "mediadl.services.crash_reports"


@pytest.fixture
def early_linux_launch(tmp_path, monkeypatch):
    was_enabled = faulthandler.is_enabled()
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(crash_reports.paths, "logs_dir", lambda: tmp_path)
    monkeypatch.setattr(crash_reports, "_fault_file", None)
    monkeypatch.setattr(crash_reports, "_awaiting_report", False)
    yield tmp_path
    opened = crash_reports._fault_file
    faulthandler.disable()
    if opened is not None:
        opened.close()
    if was_enabled:
        faulthandler.enable(sys.__stderr__ or sys.stderr, all_threads=True)


def _record(number: int) -> str:
    return (
        f"Fatal Python error: crash-{number}\n"
        "Current thread (most recent call first):\n"
        f"  File \"/opt/mda/latest_{number}.py\", line {number} in run\n"
    )


def _messages(caplog):
    return [record.getMessage() for record in caplog.records if record.name == LOGGER]


def test_early_launch_bounds_existing_large_log_before_opening_and_keeps_latest_stack(
    early_linux_launch, caplog
):
    path = early_linux_launch / crash_reports.FAULT_LOG
    with path.open("wb") as stream:
        stream.write(_record(1).encode())
        stream.write(b"old stack filler\n" * 70_000)
        stream.write(_record(2).encode())
        stream.write(b"middle stack filler\n" * 20_000)
        stream.write(_record(3).encode())
    assert path.stat().st_size > MAX_EXPECTED_FAULT_BYTES * 4
    caplog.set_level(logging.WARNING, logger=LOGGER)

    assert crash_reports.start_fault_log()
    assert path.stat().st_size <= MAX_EXPECTED_FAULT_BYTES
    assert "latest_3.py" in path.read_text(encoding="utf-8")
    assert crash_reports.keep_fault_log(early_linux_launch)

    journal = "\n".join(_messages(caplog))
    assert "latest_3.py" in journal
    assert "latest_1.py" not in journal
    assert path.read_bytes() == b""


def test_repeated_early_crashes_are_bounded_at_each_next_launch(early_linux_launch, caplog):
    path = early_linux_launch / crash_reports.FAULT_LOG
    caplog.set_level(logging.WARNING, logger=LOGGER)

    for number in range(1, 6):
        assert crash_reports.start_fault_log()
        assert path.stat().st_size <= MAX_EXPECTED_FAULT_BYTES
        opened = crash_reports._fault_file
        assert opened is not None
        opened.write("crash stack filler\n" * 40_000)
        opened.write(_record(number))
        opened.flush()
        faulthandler.disable()
        opened.close()
        crash_reports._fault_file = None
        crash_reports._awaiting_report = False

    assert crash_reports.start_fault_log()
    assert path.stat().st_size <= MAX_EXPECTED_FAULT_BYTES
    assert crash_reports.keep_fault_log(early_linux_launch)
    journal = "\n".join(_messages(caplog))
    assert "latest_5.py" in journal
    assert "latest_1.py" not in journal
    assert path.read_bytes() == b""


def test_invalid_utf8_before_latest_crash_does_not_expand_the_file(early_linux_launch):
    path = early_linux_launch / crash_reports.FAULT_LOG
    path.write_bytes(b"\xff" * 500_000 + _record(8).encode())

    assert crash_reports.start_fault_log()

    assert path.stat().st_size <= MAX_EXPECTED_FAULT_BYTES
    assert path.read_bytes().endswith(_record(8).encode())


def test_carry_over_reads_bounded_memory_from_large_crash_file(
    early_linux_launch, caplog
):
    path = early_linux_launch / crash_reports.FAULT_LOG
    with path.open("wb") as stream:
        block = b"old crash stack filler\n" * 10_000
        for _ in range(45):
            stream.write(block)
        stream.write(_record(99).encode())
    assert path.stat().st_size > 8_000_000
    caplog.set_level(logging.WARNING, logger=LOGGER)

    was_tracing = tracemalloc.is_tracing()
    if not was_tracing:
        tracemalloc.start()
    before = tracemalloc.get_traced_memory()[0]
    tracemalloc.reset_peak()
    try:
        crash_reports._carry_over(path)
        peak = tracemalloc.get_traced_memory()[1] - before
    finally:
        if not was_tracing:
            tracemalloc.stop()

    assert peak < 4_000_000, f"carry-over allocated {peak} bytes for an 8 MB log"
    assert "latest_99.py" in "\n".join(_messages(caplog))


def test_carry_over_names_the_last_of_several_early_crashes(early_linux_launch, caplog):
    path = early_linux_launch / crash_reports.FAULT_LOG
    path.write_text(_record(1) + _record(2) + _record(3), encoding="utf-8")
    caplog.set_level(logging.WARNING, logger=LOGGER)

    crash_reports._carry_over(path)

    messages = _messages(caplog)
    journal = "\n".join(messages)
    assert "latest_3.py" in journal
    assert "latest_1.py" not in journal
    assert "latest_2.py" not in journal
    assert any("2" in message and "паден" in message.lower() for message in messages), messages


@pytest.mark.skipif(os.name == "nt", reason="open-file replacement semantics are Linux-specific")
def test_rotating_oversized_log_does_not_truncate_another_open_descriptor(
    early_linux_launch
):
    path = early_linux_launch / crash_reports.FAULT_LOG
    path.write_bytes(b"old crash stack filler\n" * 30_000 + _record(7).encode())
    with path.open("a", encoding="utf-8") as other_writer:
        assert crash_reports.start_fault_log()
        other_writer.write("neighbor still owns old inode\n")
        other_writer.flush()
        assert path.stat().st_size <= MAX_EXPECTED_FAULT_BYTES
        assert "neighbor still owns old inode" not in path.read_text(encoding="utf-8")
        assert "latest_7.py" in path.read_text(encoding="utf-8")


def test_normal_early_start_then_keep_is_quiet_and_idempotent(early_linux_launch, caplog):
    path = early_linux_launch / crash_reports.FAULT_LOG
    caplog.set_level(logging.WARNING, logger=LOGGER)

    assert crash_reports.start_fault_log()
    assert not crash_reports.start_fault_log()
    assert crash_reports.keep_fault_log(early_linux_launch)
    assert not crash_reports.keep_fault_log(early_linux_launch)

    assert path.read_bytes() == b""
    assert not _messages(caplog)
