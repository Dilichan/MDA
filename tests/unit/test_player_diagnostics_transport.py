"""Diagnostic transport contracts independent of Qt player/window behavior."""
from __future__ import annotations

import errno
import json
import logging
import os
from types import SimpleNamespace

import pytest

from mediadl.utils import processes
from mediadl.watch import player_diagnostics as diagnostics


@pytest.fixture
def transport(request, monkeypatch):
    descriptors, handlers, streams = [], [], []

    def cleanup():
        for handler in handlers:
            handler.close()
        for stream in streams:
            stream.close()
        for descriptor in descriptors:
            os.close(descriptor)

    request.addfinalizer(cleanup)
    read_fd, write_fd = os.pipe()
    descriptors.append(write_fd)
    stream = os.fdopen(read_fd, "rb", buffering=0)
    streams.append(stream)
    monkeypatch.setattr(processes, "stderr_pipe_descriptor", lambda: os.dup(write_fd))
    handler = diagnostics.PlayerLogHandler()
    handlers.append(handler)
    return SimpleNamespace(handler=handler, stream=stream, write_fd=write_fd,
                           descriptors=descriptors)


def record(text):
    return logging.LogRecord("mediadl.watch.player", logging.WARNING, __file__, 1, text, (), None)


def frames(data):
    assert not data or data.endswith(b"\n"), "transport left a partial frame"
    assert all(line.startswith(diagnostics.PREFIX) for line in data.splitlines())
    return [json.loads(line[len(diagnostics.PREFIX):]) for line in data.splitlines()]


def test_short_write_eagain_and_zero_preserve_the_exact_ordered_suffix(transport, monkeypatch):
    captured = bytearray()
    steps = iter((3, "block", 0, 2, "block", 1))

    def write(descriptor, data):
        assert descriptor == transport.handler._descriptor
        step = next(steps, len(data))
        if step == "block":
            raise BlockingIOError(errno.EAGAIN, "controlled full pipe")
        size = min(step, len(data))
        captured.extend(data[:size])
        return size

    monkeypatch.setattr(diagnostics, "os", SimpleNamespace(**{**vars(os), "write": write}))
    expected = ["first кириллица", "second", "third"]
    for text in expected:
        transport.handler.emit(record(text))
    for _ in range(16):
        transport.handler.flush()
    decoded = frames(bytes(captured))
    assert [value["text"] for value in decoded] == expected
    assert all(value["level"] == logging.WARNING for value in decoded)
    assert transport.handler._pending == b""


def test_pressure_drops_records_without_growing_or_corrupting_the_next_frame(transport, monkeypatch):
    captured = bytearray()
    blocked = True

    def write(_descriptor, data):
        if blocked:
            raise BlockingIOError(errno.EAGAIN, "controlled pipe pressure")
        captured.extend(data)
        return len(data)

    monkeypatch.setattr(diagnostics, "os", SimpleNamespace(**{**vars(os), "write": write}))
    for number in range(1000):
        transport.handler.emit(record(f"owned pressure {number}:" + "x" * 2000))
        assert len(transport.handler._pending) <= diagnostics.MAX_PENDING_BYTES
    assert transport.handler._dropped > 0
    blocked = False
    transport.handler.flush()
    transport.handler.flush()
    transport.handler.emit(record("owned after pressure"))
    decoded = frames(bytes(captured))
    assert len(decoded) < 1000
    assert decoded[-1]["text"] == "owned after pressure"
    assert sum("Пропущено записей плеера" in value["text"] for value in decoded) == 1
    assert transport.handler._pending == b"" and transport.handler._dropped == 0


def test_real_pipe_pressure_is_nonblocking_and_bounded_then_resumes(transport):
    # No parent read until the kernel pipe is full: this exercises actual
    # SetNamedPipeHandleState/O_NONBLOCK, not just an EAGAIN fake.
    for number in range(256):
        transport.handler.emit(record(f"real-pressure-{number}:" + "x" * 2000))
    assert transport.handler._dropped > 0
    assert len(transport.handler._pending) <= diagnostics.MAX_PENDING_BYTES
    reader = processes.PipeReader(transport.stream)
    wire = bytearray()
    for _ in range(256):
        chunk = reader.read(4096)
        if chunk:
            wire.extend(chunk)
        transport.handler.flush()
        if not transport.handler._pending and not transport.handler._dropped:
            break
    transport.handler.emit(record("real-pressure-recovered"))
    for _ in range(64):
        chunk = reader.read(4096)
        if chunk is None:
            break
        assert chunk
        wire.extend(chunk)
    assert frames(bytes(wire))[-1]["text"] == "real-pressure-recovered"
    assert not transport.handler._pending


def test_emit_oserror_never_recurses_to_stderr_and_close_releases_its_dup(transport, monkeypatch):
    descriptor = transport.handler._descriptor
    failures = []

    def write(_descriptor, _data):
        failures.append(True)
        raise BrokenPipeError(errno.EPIPE, "owned parent has closed")

    monkeypatch.setattr(diagnostics, "os", SimpleNamespace(**{**vars(os), "write": write}))
    monkeypatch.setattr(transport.handler, "handleError", lambda _record: pytest.fail("recursive stderr error"))
    transport.handler.emit(record("owned failed write"))
    transport.handler.close()
    assert len(failures) <= 3
    with pytest.raises(OSError):
        os.fstat(descriptor)
    assert os.fstat(transport.write_fd), "closing a duplicate closed its borrowed original"


@pytest.mark.parametrize("limit", [0, -1, 65537])
def test_pipe_reader_refuses_unbounded_reads_before_touching_the_pipe(transport, limit):
    reader = processes.PipeReader(transport.stream)
    with pytest.raises(ValueError):
        reader.read(limit)


def test_pipe_reader_distinguishes_idle_bounded_data_and_eof(transport):
    reader = processes.PipeReader(transport.stream)
    assert reader.read(4) is None
    os.write(transport.write_fd, b"abcdef")
    assert reader.read(4) == b"abcd"
    assert reader.read(4) == b"ef"
    assert reader.read(4) is None
    transport.handler.close()
    transport.descriptors.remove(transport.write_fd)
    os.close(transport.write_fd)
    assert reader.read(4) == b""


def test_pipe_reader_does_not_report_a_native_read_failure_as_eof(transport, monkeypatch):
    reader = processes.PipeReader(transport.stream)
    os.write(transport.write_fd, b"owned")

    def fail(_descriptor, _limit):
        raise OSError(5, "owned read refusal")

    monkeypatch.setattr(processes, "os", SimpleNamespace(**{**vars(os), "read": fail}))
    with pytest.raises(OSError, match="owned read refusal"):
        reader.read(4)


def test_parent_collector_contains_read_failure_and_closes_without_unbounded_retry(transport, monkeypatch, caplog):
    calls = []

    def fail(_reader, _limit):
        calls.append(True)
        raise OSError(5, "owned native peek/read refusal")

    monkeypatch.setattr(processes.PipeReader, "read", fail)
    collector = diagnostics.PlayerLogReader(transport.stream, 8123)
    with caplog.at_level(logging.DEBUG, logger=diagnostics.log.name):
        collector.drain()
        collector.close()
        collector.close()
    assert len(calls) == 2
    assert transport.stream.closed
    assert len(caplog.records) == 2
    assert all(record.name == "mediadl.watch.player_child" and record.player_pid == 8123
               for record in caplog.records)


def test_parent_receipt_does_not_adopt_child_logger_timestamps_or_arbitrary_fields(transport, caplog):
    valid = {"level": logging.ERROR, "source": "root", "text": "owned valid receipt"}
    forged = {**valid, "text": "owned forged receipt", "created": 0, "stage": "room",
              "player_pid": 1, "name": "mediadl.services.resource_monitor"}
    wire = b"".join(diagnostics.PREFIX + json.dumps(value).encode() + b"\n"
                    for value in (valid, forged))
    os.write(transport.write_fd, wire)
    collector = diagnostics.PlayerLogReader(transport.stream, 8124)
    with caplog.at_level(logging.DEBUG, logger=diagnostics.log.name):
        collector.drain()
        collector.close()
    assert len(caplog.records) == 2
    first, second = caplog.records
    assert first.levelno == logging.ERROR and first.getMessage().startswith("[root]")
    assert second.levelno == logging.WARNING and second.getMessage().startswith("[native]")
    assert all(record.name == "mediadl.watch.player_child" and record.player_pid == 8124
               and record.stage == "player" and record.created > 0 for record in caplog.records)


def test_handler_setup_failure_closes_dup_without_touching_borrowed_pipe(transport, monkeypatch):
    created = []

    def duplicate():
        result = os.dup(transport.write_fd)
        created.append(result)
        return result

    def fail(_descriptor, _blocking):
        raise OSError(50, "owned nonblocking setup failure")

    monkeypatch.setattr(processes, "stderr_pipe_descriptor", duplicate)
    monkeypatch.setattr(diagnostics, "os", SimpleNamespace(**{**vars(os), "set_blocking": fail}))
    with pytest.raises(OSError, match="owned nonblocking setup failure"):
        diagnostics.PlayerLogHandler()
    with pytest.raises(OSError):
        os.fstat(created[0])
    assert os.fstat(transport.write_fd)
