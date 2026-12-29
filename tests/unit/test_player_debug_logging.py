"""The running player process follows DEBUG changes and reports observed speed."""

from __future__ import annotations

import logging
from types import SimpleNamespace

import pytest
from PySide6.QtCore import QCoreApplication

from mediadl.watch import player_host
from mediadl.watch import player_ipc as ipc
from mediadl.watch.player_proxy import PlayerProcess
from tests.unit.player_fakes import detached_host


def test_log_level_command_reaches_live_player_and_survives_restart(monkeypatch):
    QCoreApplication.instance() or QCoreApplication([])
    process = PlayerProcess()
    sent = []
    monkeypatch.setattr(process, "_send", lambda kind, **fields: sent.append((kind, fields)))

    process.set_log_level("DEBUG")
    process.set_log_level("DEBUG")
    assert sent == [(ipc.LOG_LEVEL, {"level": "DEBUG"})]

    sent.clear()
    process._restore()
    assert (ipc.LOG_LEVEL, {"level": "DEBUG"}) in sent

    sent.clear()
    process.set_log_level("INFO")
    assert sent == [(ipc.LOG_LEVEL, {"level": "INFO"})]


@pytest.mark.usefixtures("player_host_owners")
def test_host_applies_debug_during_runtime_and_logs_measured_speed(monkeypatch, caplog):
    QCoreApplication.instance() or QCoreApplication([])
    host = detached_host("test-token", player_host.PlayerHost)
    host._player = SimpleNamespace(
        position=100.0, duration=200.0, paused=False, ready=True, finished=False,
        buffering=False, seeking=False, seekable=True, cache_duration=5.0,
        cache_speed=1_000.0, text_subtitles=0, loading=False,
        sample_mono_ms=12_345, effective_speed=1.07,
        shutdown=lambda: None,
    )
    sent = []
    monkeypatch.setattr(host, "_send", lambda kind, **fields: sent.append((kind, fields)))
    monkeypatch.setattr(host, "_hide_if_not_wanted", lambda: None)
    monkeypatch.setattr(host, "_refresh_aspect", lambda: None)
    monkeypatch.setattr(host, "_keep_window_in_place", lambda: None)
    root = logging.getLogger()
    former_level = root.level
    try:
        with caplog.at_level(logging.DEBUG):
            host._handle({"t": ipc.LOG_LEVEL, "level": "DEBUG", "n": 1})
            assert root.level == logging.DEBUG
            host._send_state()
            assert sent[-1][1]["effective_speed"] == 1.07
            assert any(
                record.levelno == logging.DEBUG and "1.07" in record.getMessage()
                for record in caplog.records
            ), "DEBUG journal must describe measured speed, not just command intent"

            host._handle({"t": ipc.LOG_LEVEL, "level": "INFO", "n": 2})
            assert root.level == logging.INFO
    finally:
        root.setLevel(former_level)
        host.shutdown()
