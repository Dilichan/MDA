"""Битрейты исходника важнее разрешения и фиксированных ступеней размера."""

from mediadl.watch.personal_video import plan_encode


def test_room_keeps_both_original_rates_when_they_fit():
    plan = plan_encode(60, 100_000_000, has_audio=True,
                       source_video_kbps=6000, source_audio_kbps=256,
                       source_width=1920, source_height=1080)
    assert plan.video_kbps == 6000
    assert plan.audio_kbps == 256
    assert plan.height == 1080


def test_small_room_reduces_video_but_keeps_sound_first():
    plan = plan_encode(600, 100_000_000, has_audio=True,
                       source_video_kbps=6000, source_audio_kbps=256,
                       source_width=1920, source_height=1080)
    assert plan.audio_kbps == 256
    assert 250 <= plan.video_kbps < 1200
    assert plan.height <= 540
    assert plan.target_bytes <= 95_000_000


def test_low_bitrate_source_is_not_inflated_or_needlessly_downscaled():
    plan = plan_encode(60, 100_000_000, has_audio=True,
                       source_video_kbps=1200, source_audio_kbps=96,
                       source_width=1920, source_height=1080)
    assert (plan.video_kbps, plan.audio_kbps, plan.height) == (1200, 96, 1080)


def test_1440_is_opt_in_and_still_respects_the_budget():
    options = {"has_audio": True, "source_video_kbps": 10000, "source_audio_kbps": 192,
               "source_width": 2560, "source_height": 1440}
    assert plan_encode(60, 100_000_000, **options).height == 1080
    assert plan_encode(60, 100_000_000, allow_1440p=True, **options).height == 1440
    assert plan_encode(600, 100_000_000, allow_1440p=True, **options).height < 1440


def test_unknown_mkv_rates_are_read_from_stream_tags(tmp_path):
    from mediadl.media.ffprobe_service import FFprobeService

    probe = FFprobeService()._parse(tmp_path / "film.mkv", {"streams": [
        {"codec_type": "video", "tags": {"BPS": "6000000"}},
        {"codec_type": "audio", "tags": {"BPS-eng": "256000"}},
    ]})
    assert probe.video.bitrate_kbps == 6000
    assert probe.audio.bitrate_kbps == 256


def test_room_quality_does_not_change_the_player(monkeypatch, settings):
    from mediadl.watch.local_copy import LocalCopy
    from tests.unit.test_watch_controller_lifecycle import make_controller

    controller = make_controller(monkeypatch, settings)
    player_copy = LocalCopy(settings)
    try:
        assert not settings.watch.allow_1440p
        assert controller._copy.height_of() == 1080
        settings.watch.allow_1440p = True
        assert controller._copy.height_of() == 1440
        assert controller._uploads.allow_1440p_of()
        assert player_copy.height_of() == 1080
    finally:
        controller.shutdown()
        player_copy.shutdown()


def test_1440_setting_survives_restart(tmp_path):
    from mediadl.config.settings import AppSettings

    path = tmp_path / "settings.json"
    settings = AppSettings()
    settings.watch.allow_1440p = True
    settings.save(path)
    assert AppSettings.load(path).watch.allow_1440p
