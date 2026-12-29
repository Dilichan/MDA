"""Сбои локального шлюза ролика комнаты: обрыв — не ошибка, поломка — в журнал."""

from __future__ import annotations

import logging
from pathlib import Path

import pytest

from mediadl.watch import fragmented, pinned_http


@pytest.fixture
def gateway(tmp_path: Path):
    store = fragmented.ChunkStore(
        tmp_path / "partial",
        "https://one.test/media/a",
        pinned_http.RemoteFile(size=8, etag='"clip-v1"', content_type="video/mp4"),
        chunk_size=4,
    )
    server = fragmented._Gateway(store, "secret")
    yield server
    server.server_close()


def test_a_connection_dropped_by_the_player_prints_no_traceback(gateway, capsys):
    """Ключевое требование: перемотка не печатает трассу ошибки.

    При каждой перемотке mpv бросает прежнее соединение, и Windows рвёт его
    как ConnectionAbortedError. Шлюз его не ловил: на живом стенде каждая
    перемотка оставляла в stderr «Exception occurred during processing of
    request» с полной трассой.
    """
    try:
        raise ConnectionAbortedError(10053, "соединение разорвано")
    except ConnectionAbortedError:
        gateway.handle_error(None, ("127.0.0.1", 50000))

    printed = capsys.readouterr().err
    assert "Traceback" not in printed
    assert "Exception occurred" not in printed


def test_a_real_failure_of_the_gateway_still_reaches_the_log(gateway, caplog):
    """Настоящий сбой — не обрыв: он обязан попасть в журнал, а не исчезнуть."""
    caplog.set_level(logging.ERROR, logger=fragmented.__name__)
    try:
        raise RuntimeError("шлюз сломался")
    except RuntimeError:
        gateway.handle_error(None, ("127.0.0.1", 50000))

    assert any(record.levelno >= logging.ERROR for record in caplog.records)
