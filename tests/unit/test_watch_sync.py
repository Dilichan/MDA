"""Тесты синхронизации совместного просмотра.

Здесь проверяется то, от чего зависит ощущение «смотрим вместе»: оценка
смещения часов и выбор между незаметной подгонкой скорости и заметным рывком.
"""

from __future__ import annotations

import math

import pytest

from mediadl.watch import protocol
from mediadl.watch.sync import (
    CATCH_UP_SECONDS,
    HOLD_THRESHOLD,
    MAX_SPEED_ADJUST,
    SEEK_THRESHOLD,
    ServerClock,
    decide,
    expected_position,
    lag_summary,
)


class TestServerClock:
    def test_symmetric_delay_gives_exact_offset(self):
        """Часы отстают ровно на 5000 мс при симметричной задержке в 100 мс."""
        clock = ServerClock()
        clock.observe(sent_at_ms=1_000, server_ms=6_050, received_at_ms=1_100)

        assert clock.ready
        assert clock.offset_ms == pytest.approx(5_000.0)
        assert clock.round_trip_ms == pytest.approx(100.0)

    def test_identical_clocks_give_zero_offset(self):
        clock = ServerClock()
        clock.observe(sent_at_ms=10_000, server_ms=10_050, received_at_ms=10_100)
        assert clock.offset_ms == pytest.approx(0.0)

    def test_fastest_sample_wins(self):
        """Ключевое требование: берём самый быстрый обмен, а не последний.

        Задержка искажает оценку только в одну сторону, поэтому лучший замер
        точнее и среднего, и медианы.
        """
        clock = ServerClock()
        # Медленный обмен: 2000 мс туда-обратно, оценка смещения испорчена.
        clock.observe(sent_at_ms=0, server_ms=3_000, received_at_ms=2_000)
        # Быстрый обмен: истинное смещение ровно 1000 мс.
        clock.observe(sent_at_ms=10_000, server_ms=11_020, received_at_ms=10_040)

        assert clock.offset_ms == pytest.approx(1_000.0)
        assert clock.round_trip_ms == pytest.approx(40.0)

    def test_keeps_only_recent_samples(self):
        clock = ServerClock()
        for index in range(50):
            clock.observe(sent_at_ms=index * 100, server_ms=index * 100, received_at_ms=index * 100)
        assert len(clock.samples) <= 9

    def test_conversion_is_reversible(self):
        clock = ServerClock()
        clock.observe(sent_at_ms=1_000, server_ms=6_050, received_at_ms=1_100)
        assert clock.to_local(clock.to_server(42_000)) == pytest.approx(42_000)

    def test_no_samples_means_no_shift(self):
        """Без замеров время не искажается — лучше честный ноль, чем догадка."""
        clock = ServerClock()
        assert not clock.ready
        assert clock.offset_ms == 0.0
        assert clock.to_server(5_000) == 5_000


class TestExpectedPosition:
    def test_playback_advances_with_time(self):
        assert expected_position(100.0, 10_000, 13_000, paused=False) == pytest.approx(103.0)

    def test_pause_freezes_position(self):
        """На паузе время идёт, а фильм — нет."""
        assert expected_position(100.0, 10_000, 99_000, paused=True) == pytest.approx(100.0)

    def test_speed_is_taken_into_account(self):
        assert expected_position(
            100.0, 10_000, 12_000, paused=False, speed=2.0
        ) == pytest.approx(104.0)

    def test_never_negative(self):
        assert expected_position(-5.0, 10_000, 10_000, paused=True) == 0.0

    def test_clock_running_backwards_does_not_rewind(self):
        """Отрицательный интервал не должен отматывать назад."""
        assert expected_position(50.0, 20_000, 10_000, paused=False) == pytest.approx(50.0)


class TestDecide:
    def test_small_drift_is_left_alone(self):
        """Ключевое требование: ради 30 мс плеер не трогаем.

        Любое вмешательство заметнее, чем расхождение, которое оно правит.
        """
        decision = decide(local_position=100.0, target_position=100.03)
        assert decision.action == "hold"
        assert decision.speed == 1.0

    def test_moderate_lag_is_fixed_by_speed(self):
        decision = decide(local_position=100.0, target_position=100.5)
        assert decision.action == "nudge"
        assert decision.speed > 1.0
        assert decision.seek_to is None

    def test_being_ahead_slows_down(self):
        decision = decide(local_position=100.5, target_position=100.0)
        assert decision.action == "nudge"
        assert decision.speed < 1.0

    def test_large_drift_is_a_seek(self):
        decision = decide(local_position=10.0, target_position=600.0)
        assert decision.action == "seek"
        assert decision.seek_to == pytest.approx(600.0)

    def test_speed_never_leaves_audible_range(self):
        """Скорость не выходит за 4%: дальше слышно, как меняется голос."""
        for target in (100.1, 100.9, 101.9):
            decision = decide(local_position=100.0, target_position=target)
            assert 1.0 - MAX_SPEED_ADJUST <= decision.speed <= 1.0 + MAX_SPEED_ADJUST

    def test_seek_target_never_negative(self):
        decision = decide(local_position=50.0, target_position=-10.0)
        assert decision.action == "seek"
        assert decision.seek_to == 0.0

    @pytest.mark.parametrize("drift", [HOLD_THRESHOLD * 1.01, 0.5, SEEK_THRESHOLD * 0.99])
    def test_nudge_band(self, drift: float):
        decision = decide(local_position=100.0, target_position=100.0 + drift)
        assert decision.action == "nudge"

    def test_catch_up_rate_is_proportional(self):
        """Небольшое отставание выбирается примерно за отведённое время."""
        drift = 0.2
        decision = decide(local_position=100.0, target_position=100.0 + drift)
        assert decision.speed == pytest.approx(1.0 + drift / CATCH_UP_SECONDS)

    def test_description_is_readable(self):
        assert "перемотка" in decide(0.0, 100.0).description
        assert "скорость" in decide(100.0, 100.5).description
        assert "норме" in decide(100.0, 100.0).description


class TestLagSummary:
    def test_empty_room_gives_empty_string(self):
        assert lag_summary({}, 100.0) == ""

    def test_shows_who_lags(self):
        summary = lag_summary({"Аня": 100.0, "Боря": 97.5}, target=100.0)
        assert "Аня: в ногу" in summary
        assert "Боря: +2.5 с" in summary


class TestRoomCodes:
    def test_generated_code_is_valid(self):
        for _ in range(100):
            code = protocol.new_room_code()
            assert protocol.normalize_room_code(code) == code

    def test_generated_codes_avoid_confusable_characters(self):
        """Код диктуют голосом: ноль и «O», единица и «I» недопустимы."""
        for _ in range(100):
            code = protocol.new_room_code().replace("-", "")
            assert not set(code) & set("O0I1S5BZ28")

    @pytest.mark.parametrize(
        "typed",
        ["acd-34f", "ACD34F", " acd 34f ", "ACD_34F", "AcD-34F"],
    )
    def test_forgives_how_the_user_typed_it(self, typed: str):
        assert protocol.normalize_room_code(typed) == "ACD-34F"

    @pytest.mark.parametrize("bad", ["", "ABC", "ABCDEFGH", "ABO-34F", "ABC-3!F", "12345678"])
    def test_rejects_bad_codes(self, bad: str):
        assert protocol.normalize_room_code(bad) == ""


class TestProtocolFraming:
    def test_round_trip(self):
        payload = protocol.message(protocol.CONTROL, action=protocol.PLAY, position=12.5)
        assert protocol.decode(protocol.encode(payload)) == payload

    def test_cyrillic_survives(self):
        payload = protocol.message(protocol.SOURCE, title="Нас не догонят")
        assert protocol.decode(protocol.encode(payload))["title"] == "Нас не догонят"

    @pytest.mark.parametrize("raw", ["не json", "[]", '"строка"', "123", "{}", '{"t": ""}'])
    def test_rejects_malformed(self, raw: str):
        with pytest.raises(protocol.ProtocolError):
            protocol.decode(raw)

    def test_rejects_oversized_message(self):
        with pytest.raises(protocol.ProtocolError):
            protocol.decode("x" * (protocol.MAX_MESSAGE_BYTES + 1))

    @pytest.mark.parametrize("failure", [ValueError("bad number"), RecursionError("deep")])
    def test_json_decoder_failures_are_normalized(self, monkeypatch, failure):
        monkeypatch.setattr(protocol.json, "loads", lambda _raw: (_ for _ in ()).throw(failure))

        with pytest.raises(protocol.ProtocolError):
            protocol.decode('{"t":"ping"}')

    def test_every_error_code_has_text(self):
        """Ключевое требование: код без объяснения до пользователя не доходит."""
        codes = [
            value
            for name, value in vars(protocol).items()
            if name.startswith("ERR_") and isinstance(value, str)
        ]
        assert codes
        for code in codes:
            assert protocol.ERROR_MESSAGES.get(code), f"нет текста для {code}"


class TestFieldCleaning:
    @pytest.mark.parametrize(
        "url",
        ["file:///C:/secret.txt", "javascript:alert(1)", "ftp://host/x", "", "не ссылка"],
    )
    def test_only_http_urls_pass(self, url: str):
        """Тот же запрет, что и в остальном приложении: чужой участник не
        должен уметь открыть локальный файл на вашем компьютере."""
        assert protocol.clean_url(url) == ""

    def test_https_url_passes(self):
        assert protocol.clean_url("https://youtu.be/abc") == "https://youtu.be/abc"

    def test_url_with_whitespace_rejected(self):
        assert protocol.clean_url("https://host/a b") == ""

    @pytest.mark.parametrize(
        "url",
        [
            "http://localhost/admin",
            "http://127.0.0.1:8080/private",
            "http://10.0.0.5/video.mp4",
            "http://192.168.1.10/video.mp4",
            "http://[::1]/private",
            "http://nas.local/video.mp4",
            "https://user:password@example.com/video.mp4",
        ],
    )
    def test_room_url_cannot_reach_private_services(self, url: str):
        """Другой участник не должен использовать плеер как SSRF-клиент."""
        assert protocol.clean_url(url) == ""

    def test_public_direct_media_url_is_allowed(self):
        url = "https://cdn.example.com/video.mp4?token=abc"
        assert protocol.clean_url(url) == url

    def test_too_long_url_rejected(self):
        assert protocol.clean_url("https://host/" + "a" * protocol.MAX_URL_LENGTH) == ""

    def test_name_loses_control_characters(self):
        assert protocol.clean_text("Аня\nБоря\t", protocol.MAX_NAME_LENGTH) == "АняБоря"

    def test_name_is_trimmed_to_limit(self):
        assert len(protocol.clean_text("я" * 500, protocol.MAX_NAME_LENGTH)) == protocol.MAX_NAME_LENGTH

    @pytest.mark.parametrize("value", [math.nan, math.inf, -math.inf, -5, "нет", None])
    def test_broken_position_becomes_zero(self, value):
        assert protocol.clean_position(value) == 0.0

    def test_position_accepts_numbers(self):
        assert protocol.clean_position("12.5") == pytest.approx(12.5)

    def test_extreme_position_is_bounded(self):
        assert protocol.clean_position(1e308) == protocol.MAX_POSITION_SECONDS

    def test_position_object_overflow_is_safe(self):
        class Overflowing:
            def __float__(self):
                raise OverflowError

        assert protocol.clean_position(Overflowing()) == 0.0

    @pytest.mark.parametrize("value", [math.nan, math.inf, -math.inf, "нет", None])
    def test_broken_timestamp_is_safe(self, value):
        assert protocol.clean_timestamp(value) == 0

    @pytest.mark.parametrize(
        "value",
        ["../secret", "a/b", "..", "id.mp4", "-", "", " ", "z" * 4, None, 42],
    )
    def test_identifier_rejects_anything_but_hex(self, value):
        """Ключевое требование: идентификатор попадает в имя файла на диске."""
        assert protocol.clean_id(value) == ""

    def test_identifier_survives_case_and_spaces(self):
        assert protocol.clean_id(" AB12cd ") == "ab12cd"

    def test_identifier_is_length_limited(self):
        assert protocol.clean_id("a" * (protocol.MAX_ID_LENGTH + 1)) == ""

    @pytest.mark.parametrize("value", [-1, "нет", None, math.nan])
    def test_broken_revision_becomes_zero(self, value):
        assert protocol.clean_revision(value) == 0

    def test_revision_reads_numbers(self):
        assert protocol.clean_revision("7") == 7

    def test_owner_cannot_declare_item_ready(self):
        """Готовность ставит сервер: иначе элемент играл бы без файла."""
        assert protocol.ITEM_READY not in protocol.OWNER_REPORTED_STATES
        assert protocol.OWNER_REPORTED_STATES < protocol.ITEM_STATES
