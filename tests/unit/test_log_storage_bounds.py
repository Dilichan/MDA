"""Logs retain recent useful records within byte and file count limits."""

from __future__ import annotations

import logging
import random
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from mediadl.config.settings import AdvancedSettings
from mediadl.services import diagnostics
from mediadl.utils import logging as app_logging
from tests.unit.player_log_capture import captured_child_log

APP_LIMIT = 5 * 1024 * 1024
PLAYER_LIMIT = 1024 * 1024


@pytest.fixture
def log_directory(tmp_path, monkeypatch):
    directory = tmp_path / "logs"
    directory.mkdir()
    monkeypatch.setattr(app_logging.paths, "logs_dir", lambda: directory)
    root = logging.getLogger()
    saved_handlers, saved_level = list(root.handlers), root.level
    saved_hook = sys.excepthook
    noisy = {
        name: logging.getLogger(name).level
        for name in ("urllib3", "requests", "PIL", "asyncio", "paramiko")
    }
    # Do not let the production setup close pytest's capture handlers.
    for handler in saved_handlers:
        root.removeHandler(handler)
    try:
        yield directory
    finally:
        for handler in list(root.handlers):
            root.removeHandler(handler)
            handler.close()
        for handler in saved_handlers:
            root.addHandler(handler)
        root.setLevel(saved_level)
        sys.excepthook = saved_hook
        for name, level in noisy.items():
            logging.getLogger(name).setLevel(level)


def _files(directory, name):
    return sorted(directory.glob(name + "*"))


def _assert_bounded(directory, name, ceiling, backups):
    files = _files(directory, name)
    sizes = {path.name: path.stat().st_size for path in files}
    assert len(files) <= backups + 1, sizes
    assert all(size <= ceiling for size in sizes.values()), sizes
    assert sum(sizes.values()) <= ceiling * (backups + 1), sizes
    return "\n".join(path.read_text(encoding="utf-8") for path in files)


@pytest.mark.parametrize("kind", ["message", "traceback"])
@pytest.mark.parametrize("target", ["app", "player"])
def test_huge_utf8_record_cannot_bypass_file_or_total_limit(log_directory, target, kind, monkeypatch):
    ceiling, backups, name = (4096 if target == "app" else PLAYER_LIMIT), 2, "mda.log"

    def emit(logger):
        message = "Ж" * (ceiling + 200) + " password=must-stay-secret"
        if kind == "message":
            logger.error("external tool failed: %s", message)
        else:
            try:
                raise RuntimeError(message)
            except RuntimeError:
                logger.exception("external tool failed")
        logger.info("latest-recovery-marker")

    if target == "app":
        app_logging.setup_logging("DEBUG", ceiling, backups, to_console=False)
        emit(logging.getLogger())
    else:
        with captured_child_log(log_directory, monkeypatch, ceiling=ceiling, backups=backups) as child:
            emit(child.logger)
            child.drain()

    content = _assert_bounded(log_directory, name, ceiling, backups)

    assert "latest-recovery-marker" in content
    assert "must-stay-secret" not in content
    assert "external tool failed" in content


def test_rotation_counts_encoded_bytes_for_a_record_smaller_in_characters(log_directory):
    app_logging.setup_logging("DEBUG", 4096, 2, to_console=False)
    logging.getLogger().info("Ж" * 2500)
    logging.getLogger().info("latest-recovery-marker")

    content = _assert_bounded(log_directory, "mda.log", 4096, 2)

    assert "latest-recovery-marker" in content


@pytest.mark.parametrize("max_bytes,backups", [(0, 2), (-1, 2), (4096, 0), (4096, -1)])
def test_legacy_invalid_rotation_settings_cannot_disable_disk_limit(
    log_directory, max_bytes, backups
):
    settings = AdvancedSettings(log_max_bytes=max_bytes, log_backup_count=backups)
    app_logging.setup_logging(
        "DEBUG", settings.log_max_bytes, settings.log_backup_count, to_console=False
    )
    root = logging.getLogger()
    record_count = APP_LIMIT // 1000 + 10 if max_bytes <= 0 else 15
    for number in range(record_count):
        root.info("normal-record-%s %s", number, "x" * 1000)
    root.info("latest-recovery-marker")

    # Invalid zero/negative input must fall back to a finite policy. A valid
    # small byte limit must still be respected when backup count is invalid.
    ceiling = max_bytes if max_bytes > 0 else APP_LIMIT
    content = _assert_bounded(log_directory, "mda.log", ceiling, 5)

    assert "latest-recovery-marker" in content


def test_write_once_bounds_repeated_secondary_launches_without_a_main_writer(log_directory):
    path = log_directory / "mda.log"
    path.write_bytes(b"old record\n" * (APP_LIMIT // 11))
    logger = logging.getLogger("test.secondary_launch")
    old_level, old_propagate = logger.level, logger.propagate
    logger.setLevel(logging.INFO)
    logger.propagate = False
    try:
        for number in range(4):
            app_logging.write_once(logger, logging.INFO, "secondary-%s %s", number, "Ж" * 1024)
        app_logging.write_once(logger, logging.INFO, "latest-secondary-marker")
    finally:
        logger.setLevel(old_level)
        logger.propagate = old_propagate

    content = _assert_bounded(log_directory, "mda.log", APP_LIMIT, 5)
    if _files(log_directory, "launch.log"):
        content += _assert_bounded(log_directory, "launch.log", 64 * 1024, 1)

    assert "latest-secondary-marker" in content
    assert not logger.handlers, "one-shot logging retained an open file handler"


def test_repeated_normal_debug_records_roll_and_keep_recent_state(log_directory):
    app_logging.setup_logging("DEBUG", 4096, 2, to_console=False)
    root = logging.getLogger()
    for number in range(100):
        root.debug("sample-%s %s", number, "cpu=2.5 rss=123456 " * 12)
    root.info("latest-recovery-marker")

    content = _assert_bounded(log_directory, "mda.log", 4096, 2)

    assert "latest-recovery-marker" in content
    assert "sample-99 " in content
    assert "sample-0 " not in content


def test_secondary_launch_does_not_rotate_a_file_held_by_the_main_process(log_directory):
    path = log_directory / "mda.log"
    path.write_bytes(b"previous state\n" * (APP_LIMIT // 15))
    app_logging.setup_logging("DEBUG", to_console=False)
    before = path.stat().st_ino
    logger = logging.getLogger("test.secondary_live_owner")
    old_level, old_propagate = logger.level, logger.propagate
    logger.setLevel(logging.INFO)
    logger.propagate = False
    try:
        app_logging.write_once(logger, logging.INFO, "secondary-launch-marker %s", "Ж" * 4096)
    finally:
        logger.setLevel(old_level)
        logger.propagate = old_propagate

    assert path.stat().st_ino == before, "secondary launch rotated the main writer's inode"
    logging.getLogger().info("main-process-after-secondary-marker")
    content = _assert_bounded(log_directory, "mda.log", APP_LIMIT, 5)
    if _files(log_directory, "launch.log"):
        content += _assert_bounded(log_directory, "launch.log", 64 * 1024, 1)
    assert "secondary-launch-marker" in content
    assert "main-process-after-secondary-marker" in content


def test_write_once_near_the_file_boundary_counts_real_multiline_bytes(log_directory):
    app_logging.setup_logging("INFO", to_console=False)
    root = logging.getLogger()
    handler = root.handlers[0]
    logger = logging.getLogger("test.secondary_byte_boundary")
    message = "first-line\nsecond-line\nlast-secondary-marker"
    record = logger.makeRecord(logger.name, logging.INFO, "", 0, message, (), None)
    app_logging.ContextFilter().filter(record)
    needed = len((handler.format(record) + "\n").encode("utf-8"))
    for item in list(root.handlers):
        root.removeHandler(item)
        item.close()
    path = log_directory / "mda.log"
    path.write_bytes(b"x" * (APP_LIMIT - needed))

    app_logging.write_once(logger, logging.INFO, message)

    content = _assert_bounded(log_directory, "mda.log", APP_LIMIT, 5)
    if _files(log_directory, "launch.log"):
        content += _assert_bounded(log_directory, "launch.log", 64 * 1024, 1)
    assert "last-secondary-marker" in content


def test_large_record_keeps_its_head_tail_and_secret_mask_with_a_record_budget(log_directory):
    app_logging.setup_logging("DEBUG", to_console=False)
    logging.getLogger().error(
        "head-of-failed-operation %s password=private-middle-value %s tail-of-failed-operation",
        "Ж" * 50_000, "Ж" * 50_000,
    )

    content = (log_directory / "mda.log").read_text(encoding="utf-8")

    assert len(content.encode("utf-8")) <= 64 * 1024
    assert "head-of-failed-operation" in content
    assert "tail-of-failed-operation" in content
    assert "private-middle-value" not in content
    assert "усеч" in content.lower(), "a large record was silently cut"


@pytest.mark.parametrize("target", ["main", "launch"])
def test_simultaneous_secondary_processes_cannot_race_past_the_file_limit(log_directory, target):
    """Two real processes can both observe the same last free bytes."""
    (log_directory / "mda.log").write_bytes(b"x" * (APP_LIMIT - 2048 if target == "main" else APP_LIMIT))
    if target == "launch":
        (log_directory / "launch.log").write_bytes(b"x" * (64 * 1024 - 2048))
    source = Path(__file__).resolve().parents[2] / "src"
    worker = r'''
import logging
import pathlib
import sys
import time
sys.path.insert(0, sys.argv[1])
from mediadl.utils import logging as app_logging
root = pathlib.Path(sys.argv[2])
number = sys.argv[3]
app_logging.paths.logs_dir = lambda: root
original_stat = pathlib.Path.stat
def slow_stat(path, *args, **kwargs):
    result = original_stat(path, *args, **kwargs)
    if path == root / "mda.log":
        # Delay returning an actual size snapshot, as a filesystem can.
        # A correct lock held across check+append still serializes writers.
        time.sleep(0.1)
    return result
pathlib.Path.stat = slow_stat
bounded_handler = getattr(app_logging, "BoundedRotatingFileHandler", None)
if bounded_handler is not None:
    original_rollover = bounded_handler.shouldRollover
    def slow_rollover(handler, record):
        result = original_rollover(handler, record)
        if pathlib.Path(handler.baseFilename) == root / "launch.log":
            time.sleep(0.1)
        return result
    bounded_handler.shouldRollover = slow_rollover
(root / ("ready-" + number)).write_bytes(b"ready")
deadline = time.monotonic() + 5
while not (root / "go").exists():
    if time.monotonic() > deadline:
        raise RuntimeError("secondary writer was never released")
    time.sleep(0.01)
logger = logging.getLogger("test.concurrent.secondary")
logger.setLevel(logging.INFO)
app_logging.write_once(logger, logging.INFO, "secondary-process-%s %s", number, "x" * 1500)
'''
    children = []
    try:
        for number in range(2):
            children.append(subprocess.Popen(
                [sys.executable, "-c", worker, str(source), str(log_directory), str(number)],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            ))
        deadline = time.monotonic() + 5
        while not all((log_directory / f"ready-{number}").exists() for number in range(2)):
            assert all(child.poll() is None for child in children), "a writer exited before the barrier"
            assert time.monotonic() < deadline, "secondary writers did not become ready"
            time.sleep(0.01)
        (log_directory / "go").write_bytes(b"go")
        for child in children:
            _stdout, stderr = child.communicate(timeout=5)
            assert child.returncode == 0, stderr.decode(errors="replace")
    finally:
        for child in children:
            if child.poll() is None:
                child.kill()
            child.communicate(timeout=5)

    content = _assert_bounded(log_directory, "mda.log", APP_LIMIT, 5)
    if _files(log_directory, "launch.log"):
        content += _assert_bounded(log_directory, "launch.log", 64 * 1024, 1)
    assert "secondary-process-0" in content and "secondary-process-1" in content


def test_debug_report_reserves_space_for_secondary_launch_diagnostics(log_directory):
    for name in ("mda.log", "player.log", "crash.log"):
        (log_directory / name).write_bytes((name.encode() + b" debug padding\n") * 10_000)
    (log_directory / "launch.log").write_text("latest-secondary-failure-marker\n", encoding="utf-8")
    outbox = diagnostics.DiagnosticOutbox(log_directory.parent / "pending")
    destination = diagnostics.Destination(
        server_id="isolated", url="wss://example.invalid", fingerprint="test", consent=True,
    )

    report_id = outbox.enqueue(destination, "manual-debug-marker")

    payloads = {path.stem: payload for path, payload in outbox.pending(destination)}
    assert "latest-secondary-failure-marker" in payloads[report_id]["log_tail"]
    assert "[mda.log]" in payloads[report_id]["log_tail"]
    assert (outbox.root / f"{report_id}.json").stat().st_size <= diagnostics.MAX_PACKET_BYTES


def test_oversized_rotation_configuration_is_clamped_to_a_finite_policy(log_directory):
    app_logging.setup_logging("DEBUG", 10**15, 10**9, to_console=False)
    handlers = [handler for handler in logging.getLogger().handlers if hasattr(handler, "maxBytes")]

    assert len(handlers) == 1
    assert 0 < handlers[0].maxBytes <= 20 * 1024 * 1024
    assert 0 < handlers[0].backupCount <= 10


def test_debug_rollover_and_error_snapshots_share_one_bounded_environment(
    log_directory, monkeypatch
):
    """Exercise real capture, log-tail reads and queue eviction concurrently."""
    app_logging.setup_logging("DEBUG", 4096, 2, to_console=False)
    monkeypatch.setattr(diagnostics, "MAX_PENDING_REPORTS", 6)
    monkeypatch.setattr(diagnostics, "MAX_PENDING_BYTES", 32 * 1024)
    destination = diagnostics.Destination(
        server_id="one-isolated-server", url="wss://example.invalid",
        fingerprint="test", consent=True, connected=False,
    )
    outbox = diagnostics.DiagnosticOutbox(log_directory.parent / "pending")
    reporter = diagnostics.DiagnosticReporter(lambda: destination, outbox)
    reporter.update(destination)
    start = threading.Barrier(3)
    errors = []
    checkpoints = []

    def action_stream(seed, snapshots):
        try:
            order = list(range(40))
            random.Random(seed).shuffle(order)
            start.wait(timeout=5)
            for number in order:
                if snapshots:
                    outbox.enqueue(destination, f"manual-snapshot-{seed}-{number}")
                else:
                    logging.getLogger().error("tool-error-%s %s", number, "Ж" * 3000)
                checkpoints.append((seed, number))
        except BaseException as error:
            errors.append(error)

    threads = [
        threading.Thread(target=action_stream, args=(20261015, False), daemon=True),
        threading.Thread(target=action_stream, args=(20261016, True), daemon=True),
    ]
    try:
        for thread in threads:
            thread.start()
        start.wait(timeout=5)
        for thread in threads:
            thread.join(timeout=10)
        assert not any(thread.is_alive() for thread in threads), checkpoints
        assert not errors, errors
        assert len(checkpoints) == 80
        latest_id = outbox.enqueue(destination, "latest-shared-recovery-marker")
        logging.getLogger().info("latest-log-recovery-marker")

        content = _assert_bounded(log_directory, "mda.log", 4096, 2)
        packets = list(outbox.root.glob("*.json"))
        assert len(packets) <= 6
        assert sum(path.stat().st_size for path in packets) <= 32 * 1024
        assert (outbox.root / f"{latest_id}.json").is_file()
        assert "latest-log-recovery-marker" in content
        assert not list(outbox.root.glob(".report-*.part"))
    finally:
        reporter.close()
