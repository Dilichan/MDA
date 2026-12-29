"""Сколько места ролик забирает у комнаты и каким разрешением платит.

Комната держит два файла и очередь. Раньше расчёт целился в потолок
всегда: любой ролик от получаса забирал 760 МБ из 800, комната
оставалась с одним фильмом, а очередь ждала, пока его досмотрят.

Теперь сначала сохраняются исходные битрейты, а при нехватке бюджета
подбирается подходящий размер кадра. Здесь проверяется оценка без
сведений об исходнике; реальные битрейты — в test_room_bitrate_priority.
"""

from __future__ import annotations

import pytest

from mediadl.watch.personal_video import (
    MIN_VIDEO_BITRATE_KBPS,
    QUALITY_LADDER,
    TARGET_FILL,
    RoomTooSmallError,
    choose_quality,
    fits_within,
    plan_encode,
    room_needed,
)

CEILING = 800 * 1024 * 1024
MIB = 1024 * 1024


def minutes(count: float) -> float:
    return count * 60


class TestTheUsualClips:
    @pytest.mark.parametrize(("length", "height"), [
        (10, 1080), (20, 1080), (30, 720), (45, 540), (60, 540), (180, 480),
    ])
    def test_resolution_steps_down_with_length(self, length, height):
        _width, chosen, _size = choose_quality(minutes(length), CEILING)

        assert chosen == height

    def test_half_hour_prefers_video_bitrate_over_full_hd(self):
        """При неизвестном исходнике не душим 1080p ради числа пикселей."""
        width, height, size = choose_quality(minutes(30), CEILING)

        assert (width, height) == (1280, 720)
        assert size <= CEILING * TARGET_FILL

    def test_nothing_is_reserved_for_the_next_clip(self):
        """Ключевое требование: запас на соседа не вычитается дважды.

        Он появился, когда сервер делил потолок пополам под два файла
        разом. Деление убрано — ролику достаётся вся доля, а место
        следующему освобождает очередь: он грузится в остаток, если влез,
        и ждёт досмотра, если нет. Качество важнее мгновенного перехода.
        """
        _width, _height, size = choose_quality(minutes(105), CEILING)

        assert size > CEILING * 0.55, "ролик снова жмётся в половину потолка"
        assert size <= CEILING * TARGET_FILL, "потолок занят под завязку"


class TestLongMovies:
    @pytest.mark.parametrize("length", [90, 120, 180, 240])
    def test_long_ones_fit_under_the_ceiling(self, length):
        """Трёхчасовой фильм обязан помещаться, пусть и в 480p."""
        _width, height, size = choose_quality(minutes(length), CEILING)

        assert size <= CEILING * TARGET_FILL
        assert height <= 540

    def test_a_long_one_may_take_the_whole_ceiling(self):
        """Ключевое требование: длинный фильм не жмут ради соседа.

        Место следующему освобождает очередь, а не разрешение этого:
        сосед грузится в остаток, если влез, и ждёт досмотра, если нет.
        Даже на нижней ступени остаток бюджета не отбрасывается:
        он достаётся видео, а не искусственному пределу этой ступени.
        """
        _width, height, size = choose_quality(minutes(90), CEILING)

        assert height == 480
        assert size > CEILING * 0.8


class TestTheLadderItself:
    def test_bitrates_fall_with_resolution(self):
        rates = [kbps for _w, _h, kbps in QUALITY_LADDER]

        assert rates == sorted(rates, reverse=True)

    def test_sizes_never_exceed_the_ceiling(self):
        for length in (1, 5, 10, 30, 60, 120, 240, 600):
            _width, _height, size = choose_quality(minutes(length), CEILING)
            assert size <= CEILING, f"{length} мин не помещается"

    def test_a_tiny_ceiling_still_returns_something(self):
        """Сервер с маленьким потолком не должен получать деление на ноль."""
        _width, height, size = choose_quality(minutes(60), 8 * MIB)

        assert height == QUALITY_LADDER[-1][1]
        assert 0 < size <= 8 * MIB

    def test_zero_duration_does_not_divide_by_zero(self):
        assert choose_quality(0, CEILING)[2] > 0


class TestRefusingWhatCannotFit:
    """Ниже 480p не опускаемся; не влезло — честный отказ с числами.

    Сценарий редкий: длинный фильм в маленькую комнату. Раньше он был
    описан одной фразой «слишком длинное», без единого числа, — человеку
    было не понять, что менять: ролик, комнату или ничего не поможет.
    """

    def test_three_hours_into_a_small_room_is_refused_with_numbers(self):
        with pytest.raises(RoomTooSmallError) as refusal:
            plan_encode(minutes(180), 100 * MIB, has_audio=True)

        words = str(refusal.value)
        assert f"{QUALITY_LADDER[-1][1]}p" in words
        assert "3:00:00" in words
        assert "короче" in words

    def test_what_fits_at_480p_is_planned_not_refused(self):
        plan = plan_encode(minutes(180), CEILING, has_audio=True)

        assert plan.height == QUALITY_LADDER[-1][1]
        assert plan.video_kbps >= MIN_VIDEO_BITRATE_KBPS

    @pytest.mark.parametrize("ceiling", [8 * MIB, 100 * MIB, CEILING, 16 * 1024 * MIB])
    def test_nothing_below_480p_is_ever_planned(self, ceiling):
        """Ключевое требование: либо ступень лестницы, либо отказ — не 360p."""
        for length in (1, 10, 60, 180, 600, 1440):
            try:
                plan = plan_encode(minutes(length), ceiling, has_audio=True)
            except RoomTooSmallError:
                continue
            assert plan.height >= QUALITY_LADDER[-1][1]

    def test_the_room_named_in_the_refusal_would_take_it(self):
        """Число в отказе честное: в такую комнату ролик влезает."""
        duration = minutes(180)
        with pytest.raises(RoomTooSmallError):
            plan_encode(duration, 100 * MIB, has_audio=True)

        needed = room_needed(duration, has_audio=True)

        assert needed > 100 * MIB
        assert plan_encode(duration, needed, has_audio=True).height == QUALITY_LADDER[-1][1]

    def test_the_length_named_in_the_refusal_would_fit(self):
        """Второе число честное: ролик такой длины в эту комнату влезает."""
        ceiling = 100 * MIB
        fits = fits_within(ceiling, has_audio=True)

        assert 0 < fits < minutes(180)
        assert plan_encode(fits, ceiling, has_audio=True).video_kbps >= MIN_VIDEO_BITRATE_KBPS

    def test_a_silent_clip_needs_less_room(self):
        assert room_needed(minutes(60), has_audio=False) < room_needed(minutes(60), has_audio=True)
