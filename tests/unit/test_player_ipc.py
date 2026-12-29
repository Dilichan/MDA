"""Тесты протокола общения с процессом проигрывателя.

Проигрыватель вынесен в отдельный процесс, чтобы чужие оверлеи роняли его,
а не приложение. Здесь проверяется разбор сообщений и пропуск: без пропуска
управлять чужим проигрывателем смогла бы любая программа на машине.
"""

from __future__ import annotations

import math
import random
from pathlib import Path

import pytest

from mediadl.watch import player_ipc as ipc
from mediadl.watch import protocol


class TestFraming:
    def test_round_trip(self):
        line = ipc.encode_line(ipc.SEEK, position=61.5)
        assert ipc.decode_line(line) == {"t": ipc.SEEK, "position": 61.5}

    def test_message_ends_with_newline(self):
        """Перевод строки — граница сообщения, без него они слипнутся."""
        assert ipc.encode_line(ipc.PAUSE, paused=True).endswith(b"\n")

    def test_cyrillic_survives(self):
        line = ipc.encode_line(ipc.FAILED, message="Не удалось открыть")
        assert ipc.decode_line(line)["message"] == "Не удалось открыть"

    @pytest.mark.parametrize(
        "raw",
        ["", "   ", "not json", "[]", '"строка"', "{}", '{"t": ""}'],
    )
    def test_rejects_malformed(self, raw: str):
        with pytest.raises(ipc.IpcError):
            ipc.decode_line(raw)

    def test_rejects_broken_utf8(self):
        with pytest.raises(ipc.IpcError):
            ipc.decode_line(b"\xff\xfe not utf-8")

    def test_rejects_oversized(self):
        with pytest.raises(ipc.IpcError):
            ipc.decode_line(b"x" * (ipc.MAX_LINE_BYTES + 1))

    @pytest.mark.parametrize(
        "raw",
        [
            '{"t":"state","position":' + "9" * 5000 + "}",
            '{"t":"state","nested":' + "[" * 3000 + "0" + "]" * 3000 + "}",
        ],
    )
    def test_pathological_json_is_a_protocol_error(self, raw: str):
        """Плохой локальный кадр не должен вырваться из обработчика Qt."""
        with pytest.raises(ipc.IpcError):
            ipc.decode_line(raw)


class TestSplitting:
    def test_splits_complete_lines(self):
        lines, tail = ipc.split_lines(b'{"t":"a"}\n{"t":"b"}\n')
        assert len(lines) == 2
        assert tail == b""

    def test_keeps_unfinished_tail(self):
        """Ключевое требование: половина сообщения не теряется.

        Сокет отдаёт данные кусками произвольного размера, и в одном
        чтении легко приходит полтора сообщения.
        """
        lines, tail = ipc.split_lines(b'{"t":"a"}\n{"t":"b"')
        assert len(lines) == 1
        assert tail == b'{"t":"b"'

    def test_nothing_complete_yet(self):
        lines, tail = ipc.split_lines(b'{"t":"a"')
        assert lines == []
        assert tail == b'{"t":"a"'

    def test_reassembly_across_reads(self):
        buffer = b""
        collected = []
        for chunk in (b'{"t":"st', b'ate","position":1}\n{"t":"ready"}', b"\n"):
            buffer += chunk
            lines, buffer = ipc.split_lines(buffer)
            collected.extend(lines)
        assert [ipc.decode_line(line)["t"] for line in collected] == ["state", "ready"]

    def test_hundred_messages_survive_random_packet_boundaries(self):
        generator = random.Random(20260812)
        wire = b"".join(ipc.encode_line(ipc.STATE, position=index) for index in range(100))
        chunks = []
        while wire:
            size = generator.randint(1, 37)
            chunks.append(wire[:size])
            wire = wire[size:]

        buffer = b""
        positions = []
        for chunk in chunks:
            buffer += chunk
            lines, buffer = ipc.split_lines(buffer)
            positions.extend(int(ipc.decode_line(line)["position"]) for line in lines)

        assert positions == list(range(100))
        assert buffer == b""


class TestAuthorisation:
    def test_correct_token_passes(self):
        token = ipc.new_token()
        message = ipc.decode_line(ipc.encode_line(ipc.HELLO, token=token))
        assert ipc.is_authorised(message, token)

    def test_wrong_token_refused(self):
        """Ключевое требование: чужой процесс не должен управлять плеером.

        Сокет слушает localhost, где живут и другие программы.
        """
        message = ipc.decode_line(ipc.encode_line(ipc.HELLO, token="подделка"))
        assert not ipc.is_authorised(message, ipc.new_token())

    def test_missing_token_refused(self):
        message = ipc.decode_line(ipc.encode_line(ipc.HELLO))
        assert not ipc.is_authorised(message, ipc.new_token())

    def test_other_message_is_not_a_greeting(self):
        message = ipc.decode_line(ipc.encode_line(ipc.SEEK, position=10))
        assert not ipc.is_authorised(message, ipc.new_token())

    def test_empty_expected_token_refuses_everything(self):
        message = ipc.decode_line(ipc.encode_line(ipc.HELLO, token=""))
        assert not ipc.is_authorised(message, "")

    def test_tokens_do_not_repeat(self):
        assert len({ipc.new_token() for _ in range(200)}) == 200


class TestNumbers:
    @pytest.mark.parametrize(
        "value", [math.nan, math.inf, -math.inf, "нет", None, {}, 10**400]
    )
    def test_broken_values_fall_back(self, value):
        assert ipc.clean_number(value, default=7.0) == 7.0

    def test_numbers_pass(self):
        assert ipc.clean_number("12.5") == pytest.approx(12.5)
        assert ipc.clean_number(3) == pytest.approx(3.0)


def test_command_and_reply_names_do_not_overlap():
    """Иначе ответ можно было бы принять за команду и наоборот."""
    assert not (ipc.COMMANDS & ipc.REPLIES)


# Всё, что обе стороны обязаны отвергнуть одинаково.
REFUSED = [
    pytest.param(bytes([0xFF, 0xFE, 0x80]), id="не UTF-8"),
    pytest.param(b"this is not json", id="не JSON"),
    pytest.param(b"[1, 2, 3]", id="не объект"),
    pytest.param(b'{"kind": 1}', id="без поля типа"),
    pytest.param(b'{"t": ""}', id="тип пустой"),
    pytest.param(b'{"t": 5}', id="тип не строка"),
    pytest.param(b"x" * (ipc.MAX_LINE_BYTES + 1), id="длиннее предела"),
    pytest.param(12345, id="вообще не строка"),
]


class TestOneParserForBothConversations:
    """Строку от соседа разбирает один код — общий с комнатой.

    У процесса проигрывателя был свой разбор, слово в слово повторявший
    `protocol.decode`: те же пять отказов, тот же предел, тот же JSON.
    По этим пяти строкам копия и опознаётся.
    """

    @pytest.mark.parametrize("raw", REFUSED)
    def test_both_sides_refuse_the_same_things(self, raw):
        with pytest.raises(protocol.ProtocolError) as room:
            protocol.parse_object(raw, ipc.MAX_LINE_BYTES)
        with pytest.raises(ipc.IpcError) as player:
            ipc.decode_line(raw)

        assert str(player.value) == str(room.value)

    def test_a_good_message_still_goes_through(self):
        assert ipc.decode_line(b'{"t": "state", "position": 1.5}')["t"] == "state"

    def test_the_module_does_not_parse_json_itself(self):
        source = Path(ipc.__file__).read_text(encoding="utf-8")

        assert "json.loads" not in source, "свой разбор JSON вернулся"
        assert "def clean_number" not in source, "своя чистка числа вернулась"


class TestReadingTheSocket:
    """Куски из сокета собираются в строки одинаково у обеих сторон.

    Кусок приходит какой угодно: половина сообщения или полтора. Правило
    было написано дважды — в процессе проигрывателя и в приложении — и
    успело разойтись: при переполнении одна сторона сбрасывала мусор,
    вторая оставляла его в буфере навсегда.
    """

    def test_half_a_message_waits_for_its_end(self):
        lines, tail, broken = ipc.take_lines(b"", b'{"t": "sta')

        assert (lines, tail, broken) == ([], b'{"t": "sta', False)

    def test_the_rest_arrives_and_the_message_is_whole(self):
        lines, tail, broken = ipc.take_lines(b'{"t": "sta', b'te"}\n{"t": "quit"}\n')

        assert lines == [b'{"t": "state"}', b'{"t": "quit"}']
        assert (tail, broken) == (b"", False)

    def test_a_line_without_an_end_is_a_broken_stream(self):
        lines, tail, broken = ipc.take_lines(b"", b"x" * (ipc.MAX_LINE_BYTES + 1))

        assert broken is True
        assert (lines, tail) == ([], b"")

    def test_the_buffer_is_dropped_when_the_stream_is_broken(self):
        """Мусор в буфере пережил бы обрыв и испортил бы следующую строку."""
        _lines, tail, _broken = ipc.take_lines(b"", b"y" * (ipc.MAX_LINE_BYTES + 5))

        assert tail == b""

    def test_neither_side_frames_messages_itself(self):
        for name in ("player_host.py", "player_proxy.py"):
            source = (Path(ipc.__file__).parent / name).read_text(encoding="utf-8")

            assert "split_lines" not in source, name
            assert "MAX_LINE_BYTES" not in source, name


class TestGeometryIsCleanedOnce:
    """Пределы окна одни на обе стороны провода."""

    def test_the_limits_are_applied(self):
        geometry = ipc.clean_geometry({"x": -10**9, "y": 10**9, "width": 10, "height": 99999})

        assert geometry == ipc.Geometry(
            -ipc.MAX_WINDOW_OFFSET, ipc.MAX_WINDOW_OFFSET,
            ipc.MIN_WINDOW_WIDTH, ipc.MAX_WINDOW_HEIGHT,
        )

    def test_missing_fields_get_the_defaults(self):
        assert ipc.clean_geometry({}) == ipc.Geometry(0, 0, 480, 270)
        assert ipc.clean_geometry({}, default_width=640, default_height=360).width == 640

    def test_fields_travel_under_the_same_names(self):
        geometry = ipc.clean_geometry({"x": 1, "y": 2, "width": 300, "height": 200})

        assert ipc.clean_geometry(geometry.fields()) == geometry


class TestTrackNumbersOnTheWire:
    def test_none_survives_the_round_trip(self):
        """Ключевое требование: «никакой дорожки» не превращается в «дорожку 0»."""
        assert ipc.track_from_wire(ipc.track_to_wire(None)) is None
        assert ipc.track_from_wire(ipc.track_to_wire(3)) == 3

    def test_junk_means_no_track(self):
        assert ipc.track_from_wire("мусор") is None
        assert ipc.track_from_wire(None) is None


class TestMessagesAreReadOnce:
    def test_a_malformed_frame_rejects_the_whole_batch(self):
        chunk = b'{"t":"state"}\nnot json\n{"t":"ready"}\n'

        messages, rest, broken = ipc.read_messages(b"", chunk, sender="проба")

        assert messages == []
        assert rest == b"" and broken

    def test_an_overflow_is_reported(self):
        messages, _rest, broken = ipc.read_messages(b"", b"x" * (ipc.MAX_LINE_BYTES + 1), sender="проба")

        assert broken and messages == []


class TestBothSidesUseTheContract:
    """Проверяется по исходникам: обе стороны IPC читают правила из player_ipc."""

    ROOT = Path(__file__).resolve().parents[2] / "src" / "mediadl" / "watch"

    @pytest.mark.parametrize("side", ["player_proxy.py", "player_host.py"])
    def test_no_side_keeps_its_own_copy(self, side):
        source = (self.ROOT / side).read_text(encoding="utf-8")

        assert "7680" not in source, "пределы геометрии переписаны заново"
        assert "ipc.clean_geometry(" in source
        assert "ipc.read_messages(" in source
        assert "_track_number" not in source and "_clean_devices" not in source
