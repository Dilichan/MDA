"""Slow local storage, consent changes and delivery share one real Qt loop.

No real logs or network destinations are used. Blocking operations are held
with events; every scenario releases and joins its own workers before undoing
patches. Bounds are generous enough for CI but shorter than the held operation.
"""

from __future__ import annotations

import importlib
import importlib.util
import logging
import subprocess
import sys
import threading
import time
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest
from PySide6.QtCore import QCoreApplication, QTimer


@pytest.fixture
def diagnostic_modules(request, tmp_path, monkeypatch):
    revision = request.config.getoption("--diagnostics-baseline-revision")
    loaded = {}
    for key, name in (
        ("diagnostics", "mediadl.services.diagnostics"),
        ("watch", "mediadl.ui.controllers.watch_controller"),
        ("application", "mediadl.app.application"),
    ):
        if not revision:
            loaded[key] = importlib.import_module(name)
            continue
        source = subprocess.run(
            ["git", "show", f"{revision}:src/{name.replace('.', '/')}.py"],
            cwd=Path(__file__).resolve().parents[2], capture_output=True, check=True,
        ).stdout
        path = tmp_path / f"baseline_{key}.py"
        path.write_bytes(source)
        spec = importlib.util.spec_from_file_location(name, path)
        assert spec is not None and spec.loader is not None
        module = importlib.util.module_from_spec(spec)
        monkeypatch.setitem(sys.modules, name, module)
        parent, attribute = name.rsplit(".", 1)
        monkeypatch.setattr(importlib.import_module(parent), attribute, module, raising=False)
        spec.loader.exec_module(module)
        loaded[key] = module
    return SimpleNamespace(**loaded)


def wait_until(predicate, timeout=3):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        QCoreApplication.processEvents()
        if predicate():
            return
        time.sleep(0.005)
    assert predicate(), "diagnostic scenario did not reach its bounded completion event"


def destination(module, server="A", *, debug=True, online=False):
    return module.Destination(
        server_id=server, url=f"wss://{server.lower()}.example/ws",
        fingerprint=f"pin-{server}", token="dummy-token", consent=True,
        connected=online, debug_logs=debug,
    )


@pytest.fixture
def scenario(diagnostic_modules, tmp_path, monkeypatch):
    module = diagnostic_modules.diagnostics
    app = QCoreApplication.instance() or QCoreApplication([])
    owned = SimpleNamespace(
        module=module, app=app, binding=[None], reporters=[], releases=[], saved=[],
        delivered=[], ticks=[], tail_threads=[],
    )
    timer = QTimer()
    timer.setInterval(5)
    timer.timeout.connect(lambda: owned.ticks.append(time.monotonic()))
    timer.start()
    logs = tmp_path / "logs"
    logs.mkdir()
    monkeypatch.setattr(module.paths, "logs_dir", lambda: logs)

    def make(*, post=None):
        box = module.DiagnosticOutbox(tmp_path / f"pending-{len(owned.reporters)}")
        sender = module.DiagnosticSender(box, post=post or (lambda *_args: "wrong-ack"))
        reporter = module.DiagnosticReporter(lambda: owned.binding[0], box, sender)
        save_callback = getattr(reporter, "set_save_callback", None)
        if save_callback is not None:
            save_callback(lambda identifier, saved: owned.saved.append((identifier, saved)))
        reporter.set_delivery_callback(owned.delivered.append)
        owned.reporters.append(reporter)
        return reporter, box

    owned.make = make
    yield owned
    for release in owned.releases:
        release.set()
    for reporter in owned.reporters:
        reporter.close()
        worker = getattr(reporter, "_snapshot_worker", None)
        if worker is not None:
            worker.join(3)
            assert not worker.is_alive(), "owned collector survived scenario cleanup"
        wait_until(lambda reporter=reporter: not reporter._busy)
    timer.stop()
    timer.deleteLater()
    QCoreApplication.processEvents()


def hold_tail(scenario, monkeypatch):
    entered, release = threading.Event(), threading.Event()
    scenario.releases.append(release)

    def tail():
        scenario.tail_threads.append(threading.get_ident())
        entered.set()
        assert release.wait(3), "test forgot to release its held log read"
        return "runner-owned diagnostic context"

    monkeypatch.setattr(scenario.module, "_log_tail", tail)
    return entered, release


def test_qt_heartbeat_and_latest_burst_do_not_wait_for_tail(scenario, monkeypatch):
    module = scenario.module
    entered, release = hold_tail(scenario, monkeypatch)
    # Baseline must return eventually too, so RED cannot strand the GUI.
    rescue = threading.Timer(0.6, release.set)
    rescue.start()
    reporter, box = scenario.make()
    target = destination(module)
    scenario.binding[0] = target
    try:
        started = time.monotonic()
        reporter.update(target)
        elapsed = time.monotonic() - started
        assert elapsed < 0.25, f"GUI update waited {elapsed:.3f}s for a log read"
        assert entered.wait(1)
        ticks = len(scenario.ticks)
        wait_until(lambda: len(scenario.ticks) >= ticks + 3)
        assert threading.get_ident() not in scenario.tail_threads
        identifiers = [reporter.snapshot_now() for _ in range(200)]
        assert all(identifiers) and len(set(identifiers)) == 1
        assert not scenario.saved, "reserved identifier was acknowledged before persistence"
        release.set()
        wait_until(lambda: len(scenario.saved) == 2)
        pending = box.pending(target)
        assert len(pending) == 2, "burst was not bounded to running + latest pending"
        assert len(scenario.tail_threads) == 2 and len(set(scenario.tail_threads)) == 1
        assert pending[-1][1]["id"] == identifiers[-1]
        assert all(saved for _identifier, saved in scenario.saved)
        assert scenario.delivered == []
    finally:
        release.set()
        rescue.cancel()
        rescue.join()


def test_info_errors_coalesce_latest_context_and_debug_keeps_one_marker(scenario, monkeypatch):
    module = scenario.module
    entered, release = hold_tail(scenario, monkeypatch)
    rescue = threading.Timer(0.6, release.set)
    rescue.start()
    reporter, box = scenario.make()
    target = destination(module, debug=False)
    scenario.binding[0] = target
    reporter.update(target)
    try:
        started = time.monotonic()
        first = reporter.capture("first", "trace-first")
        assert time.monotonic() - started < 0.25, "logging handler did synchronous disk work"
        assert entered.wait(1)
        latest = [reporter.capture(f"error-{i}", f"trace-{i}") for i in range(100)]
        assert len(set(latest)) == 1 and latest[0] != first
        release.set()
        wait_until(lambda: len(scenario.saved) == 2)
        packets = [payload for _path, payload in box.pending(target)]
        assert [(p["error"], p["traceback"]) for p in packets] == [
            ("first", "trace-first"), ("error-99", "trace-99"),
        ]
        debug = replace(target, debug_logs=True)
        scenario.binding[0] = debug
        reporter.update(debug)
        wait_until(lambda: len(scenario.saved) == 3)
        logging.getLogger("test.debug.resilience").error("unexpected error")
        wait_until(lambda: len(scenario.saved) == 4)
        logging.getLogger("test.debug.resilience").error("another error")
        wait_until(lambda: getattr(reporter, "_snapshot_worker", None) is None)
        assert len(scenario.saved) == 4
        assert all(p["error"] == module.DEBUG_SNAPSHOT_MARKER
                   for _path, p in box.pending(debug)[2:])
    finally:
        release.set()
        rescue.cancel()
        rescue.join()


@pytest.mark.parametrize("boundary", ["fsync", "replace"])
def test_revoke_and_destination_switch_cancel_inflight_publication(
    scenario, monkeypatch, boundary,
):
    module = scenario.module
    entered, release = threading.Event(), threading.Event()
    scenario.releases.append(release)
    thread_ids = []
    if boundary == "fsync":
        original = module.os.fsync

        def held(fd):
            thread_ids.append(threading.get_ident())
            entered.set()
            assert release.wait(3)
            return original(fd)

        monkeypatch.setattr(module.os, "fsync", held)
    else:
        original = Path.replace

        def held(path, target):
            answer = original(path, target)
            if path.suffix == ".part":
                thread_ids.append(threading.get_ident())
                entered.set()
                assert release.wait(3)
            return answer

        monkeypatch.setattr(Path, "replace", held)
    rescue = threading.Timer(0.6, release.set)
    rescue.start()
    reporter, box = scenario.make()
    a, b = destination(module), destination(module, "B")
    scenario.binding[0] = a
    try:
        started = time.monotonic()
        reporter.update(a)
        assert time.monotonic() - started < 0.25, "GUI waited for atomic publication"
        assert entered.wait(1)
        assert not scenario.saved, "saved callback preceded fsync/atomic publication"
        started = time.monotonic()
        reporter.revoke("A")
        scenario.binding[0] = b
        reporter.update(b)
        new_id = reporter.snapshot_now()
        reporter.pulse()
        assert time.monotonic() - started < 0.25, "revocation waited for outbox I/O"
        release.set()
        wait_until(lambda: (new_id, True) in scenario.saved)
        assert not box.pending(a)
        assert any(payload["id"] == new_id for _path, payload in box.pending(b))
        assert scenario.saved[0][1] is False
        assert scenario.delivered == []
        assert threading.get_ident() not in thread_ids
        assert not list(box.root.glob("*.part"))
    finally:
        release.set()
        rescue.cancel()
        rescue.join()


def test_failed_purge_does_not_spin_or_allow_rapid_reconsent(scenario, monkeypatch):
    module = scenario.module
    reporter, box = scenario.make()
    target = destination(module)
    scenario.binding[0] = target
    reporter.update(target)
    wait_until(lambda: len(scenario.saved) == 1)
    old_id = scenario.saved[0][0]
    calls = []
    original = box.discard

    def fail_once(server):
        calls.append(threading.get_ident())
        if len(calls) == 1:
            raise OSError("held storage unavailable")
        return original(server)

    monkeypatch.setattr(box, "discard", fail_once)
    reporter.revoke("A")
    wait_until(lambda: len(calls) == 1 and getattr(reporter, "_snapshot_worker", None) is None)
    reporter.update(target)
    assert reporter.snapshot_now() == "", "reconsent bypassed unfinished erasure"
    ticks = len(scenario.ticks)
    wait_until(lambda: len(scenario.ticks) >= ticks + 4)
    assert len(calls) == 1, "failed purge retried without a new pulse"
    reporter.pulse()
    wait_until(lambda: len(scenario.saved) == 2)
    assert len(calls) == 2 and threading.get_ident() not in calls
    packets = box.pending(target)
    assert len(packets) == 1 and packets[0][1]["id"] != old_id


def test_slow_post_does_not_block_collection_and_quit_keeps_saved_packets(scenario):
    module = scenario.module
    entered, release = threading.Event(), threading.Event()
    scenario.releases.append(release)

    def post(_url, _pin, _token, payload, _stopped=None):
        entered.set()
        assert release.wait(3)
        return payload["id"]

    reporter, box = scenario.make(post=post)
    target = destination(module, online=True)
    scenario.binding[0] = target
    reporter.update(target)
    assert entered.wait(1)
    second = reporter.snapshot_now()
    wait_until(lambda: (second, True) in scenario.saved)
    assert len(box.pending(target)) == 2
    assert scenario.delivered == []
    started = time.monotonic()
    reporter.close()
    assert time.monotonic() - started < 1.25
    reopened = module.DiagnosticOutbox(box.root)
    assert [p["id"] for _path, p in reopened.pending(target)] == [
        identifier for identifier, saved in scenario.saved if saved
    ]
    release.set()
    wait_until(lambda: not reporter._busy)
    assert not scenario.delivered, "late network ACK updated a closed GUI"


def test_quit_is_bounded_with_stalled_native_storage_and_never_publishes_late(
    scenario, monkeypatch,
):
    module = scenario.module
    entered, release = hold_tail(scenario, monkeypatch)
    rescue = threading.Timer(0.6, release.set)
    rescue.start()
    reporter, box = scenario.make()
    target = destination(module)
    scenario.binding[0] = target
    try:
        started = time.monotonic()
        reporter.update(target)
        assert time.monotonic() - started < 0.25
        assert entered.wait(1)
        rescue.cancel()
        started = time.monotonic()
        reporter.close()
        assert time.monotonic() - started < 1.25
        assert not scenario.saved
        release.set()
        wait_until(lambda: getattr(reporter, "_snapshot_worker", None) is None)
        assert not box.pending(target)
        assert not scenario.saved and not scenario.delivered
    finally:
        release.set()
        rescue.cancel()
        rescue.join()


def test_manual_status_waits_for_real_persistence_then_ack(
    scenario, diagnostic_modules, settings, monkeypatch,
):
    from mediadl.config.settings import ServerEntry
    from tests.unit import test_watch_controller_lifecycle as lifecycle

    monkeypatch.setattr(lifecycle, "WatchController", diagnostic_modules.watch.WatchController)
    monkeypatch.setattr(type(settings), "save", lambda _self, _path=None: None)
    settings.watch.servers = [ServerEntry(
        id="A", url="wss://a.example/ws", fingerprint="pin-A", diagnostics_consent=True,
    )]
    settings.watch.diagnostics_server = "A"
    settings.advanced.log_level = "DEBUG"
    controller = lifecycle.make_controller(monkeypatch, settings)
    reporter, _box = scenario.make()
    target = destination(scenario.module)
    scenario.binding[0] = target
    reporter.update(target)
    wait_until(lambda: len(scenario.saved) == 1)
    saved_signal = getattr(controller, "diagnosticReportSaved", None)
    save_callback = getattr(reporter, "set_save_callback", None)
    if saved_signal is not None and save_callback is not None:
        save_callback(saved_signal.emit)
    reporter.set_delivery_callback(controller.diagnosticReportDelivered.emit)
    entered, release = hold_tail(scenario, monkeypatch)
    rescue = threading.Timer(0.6, release.set)
    rescue.start()
    try:
        identifier = reporter.snapshot_now()
        controller.diagnostic_submission(identifier)
        assert "Собираю" in controller.diagnosticSendStatus
        assert entered.wait(1)
        controller.diagnosticReportDelivered.emit("unrelated-report")
        assert "Собираю" in controller.diagnosticSendStatus
        release.set()
        wait_until(lambda: "Сохранено" in controller.diagnosticSendStatus)
        controller.diagnosticReportDelivered.emit(identifier)
        assert controller.diagnosticSendStatus == "Отчёт отправлен"
    finally:
        release.set()
        rescue.cancel()
        rescue.join()
        controller.shutdown()


def test_updater_download_and_pause_queue_share_the_idle_gate(
    diagnostic_modules, settings, monkeypatch,
):
    from tests.unit.test_diagnostics_watch_integration import (
        test_application_wires_destination_changes_and_revocation_without_threads,
    )

    test_application_wires_destination_changes_and_revocation_without_threads(
        monkeypatch, settings, diagnostic_modules.application,
    )


@pytest.mark.parametrize("operation", ["snapshot", "send", "purge"])
def test_failed_worker_start_recovers_on_the_next_explicit_trigger(
    scenario, monkeypatch, operation,
):
    module = scenario.module
    attempts, posted = [], []
    real_thread = threading.Thread
    worker_name = "mda-diagnostics" if operation == "send" else "mda-diagnostic-snapshot"

    class FallibleThread(real_thread):
        def start(self):
            if self.name == worker_name:
                attempts.append(self.name)
                if len(attempts) == 1:
                    raise RuntimeError("runner-owned native thread allocation refusal")
            return super().start()

    monkeypatch.setattr(module, "threading", SimpleNamespace(
        Lock=threading.Lock, RLock=threading.RLock, Event=threading.Event,
        current_thread=threading.current_thread, Thread=FallibleThread,
    ))
    target = destination(module, debug=operation == "snapshot", online=True)
    scenario.binding[0] = target
    reporter, box = scenario.make(post=lambda _url, _pin, _token, payload, _stopped=None:
                                  posted.append(payload["id"]) or payload["id"])
    if operation == "send":
        identifier = box.enqueue(target, "existing report")
        reporter.update(target)
        assert not reporter._busy
        assert box.pending(target)[0][1]["id"] == identifier
        reporter.pulse()
        wait_until(lambda: posted == [identifier] and not reporter._busy)
    elif operation == "snapshot":
        reporter.set_send_allowed(lambda: False)
        reporter.update(target)
        assert not scenario.saved and not box.pending(target)
        reporter.pulse()
        wait_until(lambda: len(scenario.saved) == 1)
        assert scenario.saved[0][1] is True
    else:
        reporter.set_send_allowed(lambda: False)
        reporter.update(target)
        identifier = box.enqueue(target, "accepted before consent removal")
        reporter.revoke("A")
        assert box.pending(target)[0][1]["id"] == identifier
        assert not scenario.saved
        reporter.pulse()
        wait_until(lambda: getattr(reporter, "_snapshot_worker", None) is None)
        assert box.pending(target) == []
        assert posted == []
    assert len(attempts) == 2


def test_manual_storage_failure_is_not_reported_as_saved_or_delivered(
    scenario, diagnostic_modules, settings, monkeypatch,
):
    from tests.unit import test_watch_controller_lifecycle as lifecycle

    monkeypatch.setattr(lifecycle, "WatchController", diagnostic_modules.watch.WatchController)
    controller = lifecycle.make_controller(monkeypatch, settings)
    reporter, box = scenario.make()
    target = destination(scenario.module)
    scenario.binding[0] = target
    reporter.update(target)
    wait_until(lambda: len(scenario.saved) == 1)
    old_id = scenario.saved[0][0]
    callbacks = []

    def failed_fsync(_fd):
        raise OSError("runner-owned disk failure")

    def saved(identifier, success):
        callbacks.append((identifier, success))
        controller.diagnosticReportSaved.emit(identifier, success)

    monkeypatch.setattr(scenario.module.os, "fsync", failed_fsync)
    reporter.set_save_callback(saved)
    try:
        identifier = reporter.snapshot_now()
        controller.diagnostic_submission(identifier)
        wait_until(lambda: "Не удалось" in controller.diagnosticSendStatus)
        assert callbacks == [(identifier, False)]
        assert [p["id"] for _path, p in box.pending(target)] == [old_id]
        assert not list(box.root.glob("*.part"))
        assert not scenario.delivered
    finally:
        controller.shutdown()


def test_replaced_pending_manual_id_receives_terminal_failure(
    scenario, diagnostic_modules, settings, monkeypatch,
):
    from tests.unit import test_watch_controller_lifecycle as lifecycle

    monkeypatch.setattr(lifecycle, "WatchController", diagnostic_modules.watch.WatchController)
    controller = lifecycle.make_controller(monkeypatch, settings)
    entered, release = hold_tail(scenario, monkeypatch)
    reporter, box = scenario.make()
    target = destination(scenario.module)
    scenario.binding[0] = target
    callbacks = []

    def saved(identifier, success):
        callbacks.append((identifier, success))
        controller.diagnosticReportSaved.emit(identifier, success)

    reporter.set_save_callback(saved)
    try:
        reporter.update(target)
        assert entered.wait(1)
        manual_id = reporter.snapshot_now()
        controller.diagnostic_submission(manual_id)
        assert "Собираю" in controller.diagnosticSendStatus
        info_target = replace(target, debug_logs=False)
        scenario.binding[0] = info_target
        reporter.update(info_target)
        info_id = reporter.capture("latest INFO failure")
        assert info_id and info_id != manual_id
        release.set()
        wait_until(lambda: (info_id, True) in callbacks)
        wait_until(lambda: (manual_id, False) in callbacks)
        assert "Не удалось" in controller.diagnosticSendStatus
        assert [p["id"] for _path, p in box.pending(info_target)] == [info_id]
    finally:
        release.set()
        controller.shutdown()


def test_revoked_inflight_post_does_not_report_delivery_to_old_destination(scenario):
    module = scenario.module
    entered, release = threading.Event(), threading.Event()
    scenario.releases.append(release)

    def post(_url, _pin, _token, payload, _stopped=None):
        entered.set()
        assert release.wait(3)
        return payload["id"]

    reporter, box = scenario.make(post=post)
    a, b = destination(module, online=True), destination(module, "B")
    scenario.binding[0] = a
    reporter.update(a)
    assert entered.wait(1)
    reporter.revoke("A")
    scenario.binding[0] = b
    reporter.update(b)
    wait_until(lambda: len(scenario.saved) == 2)
    release.set()
    wait_until(lambda: not reporter._busy)
    assert scenario.delivered == [], "revoked generation emitted a late delivered signal"
    assert not box.pending(a)
    assert len(box.pending(b)) == 1
