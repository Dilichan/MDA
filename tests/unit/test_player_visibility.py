"""Окно проигрывателя появляется только после явной команды пользователя."""

from __future__ import annotations

from typing import Any

from PySide6.QtCore import QCoreApplication

from mediadl.watch import player_ipc as ipc
from mediadl.watch.player_proxy import PlayerProcess
from mediadl.watch.session import PlayerPort


def _process_with_spy(monkeypatch) -> tuple[PlayerProcess, list[tuple[str, dict[str, Any]]]]:
    app = QCoreApplication.instance() or QCoreApplication([])
    assert app is not None

    process = PlayerProcess()
    sent: list[tuple[str, dict[str, Any]]] = []
    monkeypatch.setattr(
        process,
        "_send",
        lambda kind, **fields: sent.append((kind, fields)),
    )
    return process, sent


def test_new_player_is_restored_hidden(monkeypatch):
    """Создание комнаты или процесса mpv само по себе не показывает окно."""
    process, sent = _process_with_spy(monkeypatch)

    process._restore()

    assert (ipc.VISIBLE, {"visible": False}) in sent


def test_explicit_visibility_survives_player_restart(monkeypatch):
    """После падения дочернего процесса возвращается выбор пользователя."""
    process, sent = _process_with_spy(monkeypatch)

    process.set_visible(True)
    sent.clear()
    process._restore()

    assert (ipc.VISIBLE, {"visible": True}) in sent


def test_ipc_ready_signal_is_not_video_readiness(monkeypatch):
    """Qt-сигнал `ready` нельзя принимать за открытый и готовый видеопоток.

    Сеанс комнаты спрашивает у процесса `ready_to_play` — булев факт об
    открытом файле. Сигнал `ready` — про другое: пропуск принят, окно есть.
    Прослойки между сеансом и процессом нет, поэтому имя в протоколе сеанса
    обязано быть именно этим.
    """
    process, _sent = _process_with_spy(monkeypatch)

    assert "ready_to_play" in PlayerPort.__dict__
    assert "ready" not in PlayerPort.__dict__
    assert not process.ready_to_play

    process._authorised = True
    process._handle({"t": ipc.STATE, "ready": True, "seekable": True, "position": 0.0})

    assert process.ready_to_play
