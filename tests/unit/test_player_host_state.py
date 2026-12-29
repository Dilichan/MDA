"""Как часто процесс плеера докладывает состояние — одна таблица."""

from __future__ import annotations

from mediadl.watch import player_host as host


def test_the_table_of_intervals():
    """Ключевое требование: пауза на неоткрытом файле — простой, а не «пауза»."""
    assert host.state_interval(ready=False, loading=False, paused=True) == host.IDLE_STATE_INTERVAL_MS
    assert host.state_interval(ready=False, loading=True, paused=False) == host.STATE_INTERVAL_MS
    assert host.state_interval(ready=True, loading=False, paused=True) == host.PAUSED_STATE_INTERVAL_MS
    assert host.state_interval(ready=True, loading=False, paused=False) == host.STATE_INTERVAL_MS


def test_the_handler_does_not_decide_the_interval_itself():
    """Три ветки обработчика команд задавали интервал по своим укороченным правилам."""
    from pathlib import Path

    source = (Path(host.__file__)).read_text(encoding="utf-8")
    handler = source[source.index("        if kind == ipc.LOAD:"):source.index("    def _send_state")]

    assert "setInterval(" not in handler
    assert "start(STATE_INTERVAL_MS)" not in handler and "start(IDLE_STATE_INTERVAL_MS)" not in handler
