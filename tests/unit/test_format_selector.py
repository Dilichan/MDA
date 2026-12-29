"""Тесты выбора форматов (раздел 43 ТЗ)."""

from __future__ import annotations

import pytest

from mediadl.core.models import DownloadMode
from mediadl.downloader.format_selector import (
    FormatSelector,
    check_container_compatibility,
    scale_preserving_aspect,
)
from mediadl.downloader.metadata_service import build_media_info_from_raw


def _info(raw_formats: list[dict], settings, **overrides):
    raw = {
        "id": "x",
        "title": "Тест",
        "duration": 60.0,
        "formats": raw_formats,
        "webpage_url": "https://example.com/v",
        **overrides,
    }
    return build_media_info_from_raw(raw, "https://example.com/v", settings)


class TestOrientation:
    def test_vertical_video(self, media_info):
        assert media_info.orientation == "vertical"
        assert media_info.orientation_text == "вертикальное"
        assert media_info.source_resolution == (1080, 1920)

    def test_horizontal_video(self, settings):
        info = _info(
            [{"format_id": "1", "ext": "mp4", "width": 1920, "height": 1080,
              "vcodec": "avc1", "acodec": "none", "tbr": 3000}],
            settings, width=1920, height=1080,
        )
        assert info.orientation == "horizontal"
        assert info.resolution_text == "1920 × 1080 · 1080p"

    def test_square_video(self, settings):
        info = _info(
            [{"format_id": "1", "ext": "mp4", "width": 1080, "height": 1080,
              "vcodec": "avc1", "acodec": "none", "tbr": 2000}],
            settings, width=1080, height=1080,
        )
        assert info.orientation == "square"
        assert info.resolution_text == "1080 × 1080"

    def test_resolution_shows_full_size_not_only_height(self, media_info):
        """Вертикальное видео показывается как 1080 × 1920, а не 1920p."""
        assert media_info.resolution_text == "1080 × 1920"


class TestVideoOptions:
    def test_original_first_and_marked(self, media_info):
        options = FormatSelector(media_info).video_options()
        assert options[0].key == "original"
        assert options[0].is_original
        assert "1080 × 1920" in options[0].label
        assert not options[0].requires_transcode

    def test_real_resolutions_listed(self, media_info):
        options = FormatSelector(media_info).video_options()
        labels = [o.label for o in options]
        assert any("720 × 1280" in label for label in labels)
        assert any("360 × 640" in label for label in labels)

    def test_no_invented_resolutions_without_transcode(self, media_info):
        """Без разрешения на преобразование показываются только реальные форматы."""
        options = FormatSelector(media_info).video_options(allow_transcode=False)
        assert all(not o.requires_transcode for o in options)

    def test_scaling_profiles_added_on_demand(self, media_info):
        options = FormatSelector(media_info).video_options(allow_transcode=True)
        scaled = [o for o in options if o.requires_transcode]
        assert scaled, "должны появиться профили уменьшения"
        # Профили сохраняют вертикальную ориентацию.
        assert all((o.height or 0) > (o.width or 0) for o in scaled)

    def test_original_merges_video_and_audio(self, media_info):
        original = FormatSelector(media_info).video_options()[0]
        assert original.requires_merge
        assert original.has_audio
        assert original.audio_format_id in {"140", "251"}

    def test_combined_format_needs_no_merge(self, settings):
        info = _info(
            [{"format_id": "18", "ext": "mp4", "width": 640, "height": 360,
              "vcodec": "avc1", "acodec": "mp4a.40.2", "tbr": 600}],
            settings,
        )
        original = FormatSelector(info).video_options()[0]
        assert not original.requires_merge
        assert original.has_audio

    def test_video_without_audio_source(self, settings):
        info = _info(
            [{"format_id": "1", "ext": "mp4", "width": 1280, "height": 720,
              "vcodec": "avc1", "acodec": "none", "tbr": 1500}],
            settings,
        )
        assert not info.has_audio_stream
        original = FormatSelector(info).video_options()[0]
        assert not original.has_audio


class TestAudioOptions:
    def test_original_audio_first(self, media_info):
        options = FormatSelector(media_info).audio_options()
        assert options[0].is_original
        assert options[0].audio_format_id == "251"  # 160 кбит/с — лучшая дорожка

    def test_all_audio_tracks_listed(self, media_info):
        options = FormatSelector(media_info).audio_options()
        ids = {o.audio_format_id for o in options}
        assert {"140", "251"} <= ids

    def test_audio_only_source(self, settings):
        info = _info(
            [{"format_id": "mp3", "ext": "mp3", "vcodec": "none",
              "acodec": "mp3", "abr": 320, "filesize": 5_000_000}],
            settings,
        )
        assert not info.video_formats
        options = FormatSelector(info).audio_options()
        assert len(options) >= 1


class TestSelection:
    def test_original_quality_keeps_max_resolution(self, media_info):
        selection = FormatSelector(media_info).select(
            DownloadMode.VIDEO_AUDIO, quality_key="original", container="mp4"
        )
        assert selection.video is not None
        assert (selection.video.width, selection.video.height) == (1080, 1920)
        assert not selection.needs_transcode
        assert selection.needs_merge

    def test_video_only_drops_audio(self, media_info):
        selection = FormatSelector(media_info).select(
            DownloadMode.VIDEO_ONLY, quality_key="original"
        )
        assert selection.audio is None
        assert not selection.needs_merge

    def test_audio_only_picks_best_track(self, media_info):
        selection = FormatSelector(media_info).select(DownloadMode.AUDIO_ONLY)
        assert selection.video is None
        assert selection.audio is not None
        assert selection.audio.audio_bitrate == 160

    def test_specific_resolution(self, media_info):
        selector = FormatSelector(media_info)
        option = next(o for o in selector.video_options() if o.height == 1280)
        selection = selector.select(DownloadMode.VIDEO_AUDIO, quality_key=option.key)
        assert selection.video is not None
        assert selection.video.height == 1280

    def test_closest_resolution_by_height(self, media_info):
        selection = FormatSelector(media_info).select(
            DownloadMode.VIDEO_AUDIO, quality_key="", target_height=1280
        )
        assert selection.video is not None
        assert selection.video.height == 1280

    def test_transcode_blocked_without_permission(self, media_info):
        selector = FormatSelector(media_info)
        scaled = next(
            o for o in selector.video_options(allow_transcode=True) if o.requires_transcode
        )
        selection = selector.select(
            DownloadMode.VIDEO_AUDIO, quality_key=scaled.key, allow_transcode=False
        )
        assert not selection.needs_transcode
        assert any("преобразование" in w.lower() for w in selection.warnings)

    def test_transcode_allowed_sets_target(self, media_info):
        selector = FormatSelector(media_info)
        scaled = next(
            o for o in selector.video_options(allow_transcode=True) if o.requires_transcode
        )
        selection = selector.select(
            DownloadMode.VIDEO_AUDIO, quality_key=scaled.key, allow_transcode=True
        )
        assert selection.needs_transcode
        assert selection.target_width == scaled.width
        assert selection.target_height == scaled.height

    def test_format_selector_string(self, media_info):
        selection = FormatSelector(media_info).select(DownloadMode.VIDEO_AUDIO)
        assert "+" in selection.format_selector

    def test_estimated_size_sums_tracks(self, media_info):
        selection = FormatSelector(media_info).select(DownloadMode.VIDEO_AUDIO)
        assert selection.estimated_size == 15_000_000 + 950_000


class TestContainerCompatibility:
    def test_mkv_accepts_everything(self, media_info):
        warnings, transcode = check_container_compatibility(
            "mkv", media_info.best_video_format, media_info.best_audio_format
        )
        assert warnings == []
        assert not transcode

    def test_mp4_rejects_opus(self, media_info):
        video = next(f for f in media_info.video_formats if f.video_codec.startswith("avc1"))
        opus = next(f for f in media_info.audio_formats if f.audio_codec == "opus")
        warnings, transcode = check_container_compatibility("mp4", video, opus)
        # Opus формально допустим в MP4, поэтому проверяем VP9 — он точно не пройдёт.
        vp9 = next(f for f in media_info.video_formats if f.video_codec == "vp9")
        warnings, transcode = check_container_compatibility("mp4", vp9, opus)
        assert transcode
        assert any("MP4" in w for w in warnings)

    def test_webm_rejects_h264(self, media_info):
        h264 = next(f for f in media_info.video_formats if f.video_codec.startswith("avc1"))
        warnings, transcode = check_container_compatibility("webm", h264, None)
        assert transcode
        assert any("WEBM" in w.upper() for w in warnings)


class TestScaling:
    @pytest.mark.parametrize(
        ("src", "box", "expected"),
        [
            ((1080, 1920), (720, 1280), (720, 1280)),
            ((1080, 1920), (540, 960), (540, 960)),
            ((1920, 1080), (1280, 720), (1280, 720)),
            ((1080, 1080), (720, 720), (720, 720)),
            # Нестандартное соотношение вписывается без обрезки и растяжения.
            ((1000, 1600), (720, 1280), (720, 1152)),
        ],
    )
    def test_aspect_preserved(self, src, box, expected):
        assert scale_preserving_aspect(*src, *box) == expected

    def test_dimensions_are_even(self):
        width, height = scale_preserving_aspect(1001, 1603, 540, 960)
        assert width % 2 == 0
        assert height % 2 == 0

    def test_never_exceeds_box(self):
        width, height = scale_preserving_aspect(1080, 1920, 720, 1280)
        assert width <= 720
        assert height <= 1280

    def test_ratio_kept(self):
        width, height = scale_preserving_aspect(1080, 1920, 540, 960)
        assert abs((width / height) - (1080 / 1920)) < 0.01


class TestLabelsSpeakTheAppLanguage:
    """Подписи качества считались отдельно от `utils/formatting`.

    В списке человек видел `12500 кбит/с` там, где всё остальное
    приложение сказало бы `12,5 Мбит/с`.
    """

    def test_a_big_video_bitrate_is_written_in_megabits(self, settings):
        info = _info(
            [{"format_id": "1", "ext": "mp4", "width": 3840, "height": 2160,
              "vcodec": "avc1", "acodec": "mp4a", "tbr": 12500}],
            settings, width=3840, height=2160,
        )

        details = " ".join(option.detail for option in FormatSelector(info).video_options())

        assert "12,5 Мбит/с" in details
        assert "12500 кбит/с" not in details

    def test_a_small_audio_bitrate_stays_in_kilobits(self, settings):
        info = _info(
            [{"format_id": "251", "ext": "webm", "vcodec": "none", "acodec": "opus",
              "abr": 160}],
            settings,
        )

        selector = FormatSelector(info)
        options = selector.audio_options()
        chosen = selector.select(DownloadMode.AUDIO_ONLY)

        assert any("160 кбит/с" in option.detail for option in options)
        assert chosen.audio is not None and chosen.audio.format_id == "251"


class TestWordsComeFromTheSelector:
    def test_an_allowed_transcode_is_announced_by_the_selection(self, media_info):
        """Ключевое требование: страница и задача читают одни слова о перекодировании."""
        selector = FormatSelector(media_info)
        scaled = next(o for o in selector.video_options(allow_transcode=True) if o.requires_transcode)

        selection = selector.select(
            DownloadMode.VIDEO_AUDIO, quality_key=scaled.key, allow_transcode=True
        )

        assert selection.needs_transcode
        assert any("уменьшен через FFmpeg" in warning for warning in selection.warnings)


class TestTheKeyTravelsWithTheTask:
    """Ключевое требование: воркер не решает формат второй раз."""

    def test_the_saved_key_wins(self):
        from mediadl.core.models import DownloadOptions
        from mediadl.downloader.format_selector import quality_key_of

        options = DownloadOptions(url="https://example.test/v", quality_key="scale:1280x720",
                                  original_quality=True)

        assert quality_key_of(options) == "scale:1280x720"

    def test_tasks_of_older_versions_get_their_key_back(self):
        """Сохранённые прежней версией задачи ключа не несут — он восстанавливается здесь."""
        from mediadl.core.models import DownloadOptions
        from mediadl.downloader.format_selector import quality_key_of

        base = {"url": "https://example.test/v", "original_quality": False}
        assert quality_key_of(DownloadOptions(**base, video_format_id="137")) == "src:137"
        assert quality_key_of(DownloadOptions(**base, video_format_id="137", allow_transcode=True,
                                              target_width=1280, target_height=720)) == "scale:1280x720"
        assert quality_key_of(DownloadOptions(url="https://example.test/v")) == "original"
        assert quality_key_of(DownloadOptions(**base, mode=DownloadMode.AUDIO_ONLY,
                                              audio_format_id="251")) == "src:251"

    def test_a_source_key_selects_that_very_format(self, media_info):
        selector = FormatSelector(media_info)
        wanted = next(o for o in selector.video_options() if o.key.startswith("src:"))

        selection = selector.select(DownloadMode.VIDEO_AUDIO, quality_key=wanted.key)

        assert selection.video is not None
        assert selection.video.format_id == wanted.video_format_id

    def test_the_worker_does_not_spell_keys(self):
        from pathlib import Path

        worker = (Path(__file__).resolve().parents[2] / "src" / "mediadl" / "downloader"
                  / "download_worker.py").read_text(encoding="utf-8")

        assert 'f"src:' not in worker
        assert 'f"scale:' not in worker
        assert "selection.needs_merge =" not in worker
        assert "quality_key_of(options)" in worker
