"""Враждебные кадры протокола не должны выходить за ProtocolError."""

from __future__ import annotations

from pathlib import Path

import pytest
from app import main, protocol


@pytest.mark.parametrize("failure", [ValueError("bad number"), RecursionError("deep")])
def test_json_decoder_failures_are_normalized(monkeypatch, failure):
    monkeypatch.setattr(
        protocol.json,
        "loads",
        lambda _raw: (_ for _ in ()).throw(failure),
    )

    with pytest.raises(protocol.ProtocolError):
        protocol.decode('{"t":"ping"}')


def test_non_text_frame_is_normalized():
    with pytest.raises(protocol.ProtocolError):
        protocol.decode(object())


def test_numeric_overflow_is_bounded():
    class Overflowing:
        def __float__(self):
            raise OverflowError

    assert protocol.clean_position(Overflowing()) == 0.0


MAIN = Path(__file__).resolve().parents[1] / "app" / "main.py"


def test_every_client_message_has_a_handler():
    """Ключевое требование: список сообщений — договор, а не справка.

    CLIENT_MESSAGES читают люди как «что сервер принимает». Пока его никто
    не сверял с кодом, он молча отстал на два сообщения: DOWNLOAD_REPORT и
    CONTROL_RIGHT сервер обрабатывал, а список говорил, что нет.
    """
    assert set(main.HANDLERS) == protocol.CLIENT_MESSAGES


class TestTheHandshakeIsCheckedOnce:
    """Версию и «сначала поздоровайтесь» сервер проверяет в одном месте.

    Вторая проверка версии в handle_hello была недостижима: первый кадр
    разбирает websocket_handler, повторное HELLO отвергает dispatch.
    Недостижимая копия живёт вечно и расходится с живой при первой правке.
    """

    def test_the_version_is_compared_in_one_place(self):
        source = MAIN.read_text(encoding="utf-8")

        assert source.count("protocol.ERR_VERSION") == 1

    def test_the_greeting_refusal_is_one_string(self):
        source = MAIN.read_text(encoding="utf-8")

        assert source.count("сначала нужно поздороваться") == 1
        assert "GREET_FIRST" in source

    def test_the_first_frame_is_parsed_once(self):
        source = MAIN.read_text(encoding="utf-8")

        assert "connection.dispatch_decoded(first_data)" in source
        assert "connection.dispatch(first.data)" not in source
