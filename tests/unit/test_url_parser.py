"""Тесты разбора ссылок (раздел 43 ТЗ)."""

from __future__ import annotations

import pytest

from mediadl.utils import url_parser
from mediadl.utils.url_parser import (
    detect_platform,
    extract_first_url,
    extract_urls,
    is_single_video_url,
    is_supported_scheme,
    looks_like_playlist,
    normalize_url,
    parse,
)


class TestExtractUrls:
    def test_clean_url(self):
        assert extract_urls("https://youtube.com/watch?v=abc") == [
            "https://youtube.com/watch?v=abc"
        ]

    def test_url_inside_text(self):
        text = "Смотри, какое видео:\nhttps://www.instagram.com/reel/xxxx/"
        assert extract_urls(text) == ["https://www.instagram.com/reel/xxxx/"]

    def test_url_with_trailing_comma(self):
        text = "Вот ссылка на Shorts — https://youtube.com/shorts/xxxx, посмотри."
        assert extract_urls(text) == ["https://youtube.com/shorts/xxxx"]

    def test_url_in_parentheses(self):
        assert extract_urls("Видео здесь: (https://pin.it/xxxxx)") == ["https://pin.it/xxxxx"]

    def test_url_with_trailing_dot(self):
        assert extract_urls("Ссылка https://vimeo.com/12345.") == ["https://vimeo.com/12345"]

    def test_url_near_emoji(self):
        urls = extract_urls("🔥 https://tiktok.com/@user/video/123 🔥")
        assert urls == ["https://tiktok.com/@user/video/123"]

    def test_multiple_urls_keep_order(self):
        """Порядок сохраняется, завершающий слеш не обрезается — он часть адреса."""
        text = (
            "https://youtube.com/watch?v=one\n"
            "какой-то текст\n"
            "https://vimeo.com/two\n"
            "https://rutube.ru/video/three/"
        )
        assert extract_urls(text) == [
            "https://youtube.com/watch?v=one",
            "https://vimeo.com/two",
            "https://rutube.ru/video/three/",
        ]

    def test_duplicates_removed(self):
        text = "https://youtube.com/watch?v=abc и снова https://youtube.com/watch?v=abc"
        assert extract_urls(text) == ["https://youtube.com/watch?v=abc"]

    def test_equivalent_urls_deduplicated(self):
        """youtu.be/ID и youtube.com/watch?v=ID — одна и та же запись."""
        text = "https://youtu.be/abc123 и https://www.youtube.com/watch?v=abc123"
        assert len(extract_urls(text)) == 1

    def test_short_url_without_scheme(self):
        assert extract_urls("смотри youtu.be/abc123 тут") == ["https://youtu.be/abc123"]

    def test_www_without_scheme(self):
        assert extract_urls("www.youtube.com/watch?v=x") == ["https://www.youtube.com/watch?v=x"]

    def test_text_without_urls(self):
        assert extract_urls("просто текст без ссылок") == []

    def test_empty_text(self):
        assert extract_urls("") == []

    def test_dangerous_schemes_ignored(self):
        assert extract_urls("file:///C:/secret.txt") == []
        assert extract_urls("javascript:alert(1)") == []

    def test_multiline_message(self):
        text = """Привет!
        Держи подборку:
        1. https://vk.com/video-123_456
        2. https://ok.ru/video/789
        Пока!"""
        assert len(extract_urls(text)) == 2

    def test_extract_first(self):
        assert extract_first_url("текст https://a.com/1 и https://b.com/2") == "https://a.com/1"
        assert extract_first_url("без ссылок") is None


class TestNormalizeUrl:
    def test_youtu_be_equals_watch(self):
        assert normalize_url("https://youtu.be/abc123") == normalize_url(
            "https://www.youtube.com/watch?v=abc123"
        )

    def test_shorts_equals_watch(self):
        assert normalize_url("https://youtube.com/shorts/abc123") == normalize_url(
            "https://www.youtube.com/watch?v=abc123"
        )

    def test_tracking_params_removed(self):
        assert normalize_url("https://youtu.be/abc?si=xyz&utm_source=tg") == normalize_url(
            "https://youtu.be/abc"
        )

    def test_timestamp_ignored(self):
        assert normalize_url("https://youtube.com/watch?v=abc&t=42") == normalize_url(
            "https://youtube.com/watch?v=abc"
        )

    def test_playlist_of_video_ignored(self):
        """Ключевое требование: ролик, открытый внутри плейлиста, — тот же файл.

        Раньше `list` оставался в ключе, и одна и та же запись попадала
        в очередь дважды: из «Микса» и по прямой ссылке.
        """
        assert normalize_url("https://youtube.com/watch?v=abc&list=RDabc") == normalize_url(
            "https://youtube.com/watch?v=abc"
        )

    def test_playlist_url_keeps_list(self):
        """У самого плейлиста нет `v` — там `list` и есть идентификатор."""
        assert "list=PL1" in normalize_url("https://youtube.com/playlist?list=PL1")

    def test_trailing_slash_ignored(self):
        assert normalize_url("https://vimeo.com/123/") == normalize_url("https://vimeo.com/123")

    def test_case_and_www(self):
        assert normalize_url("HTTPS://WWW.Vimeo.com/123") == normalize_url("https://vimeo.com/123")

    def test_different_videos_differ(self):
        assert normalize_url("https://youtu.be/aaa") != normalize_url("https://youtu.be/bbb")


class TestDetectPlatform:
    @pytest.mark.parametrize(
        ("url", "expected"),
        [
            ("https://youtube.com/watch?v=x", "YouTube"),
            ("https://youtu.be/x", "YouTube"),
            ("https://m.youtube.com/watch?v=x", "YouTube"),
            ("https://www.instagram.com/reel/x/", "Instagram"),
            ("https://vt.tiktok.com/x/", "TikTok"),
            ("https://pin.it/x", "Pinterest"),
            ("https://ru.pinterest.com/pin/123/", "Pinterest"),
            ("https://vk.com/video-1_2", "VK Видео"),
            ("https://rutube.ru/video/x/", "Rutube"),
            ("https://dzen.ru/video/watch/x", "Дзен"),
            ("https://ok.ru/video/1", "Одноклассники"),
            ("https://x.com/u/status/1", "X/Twitter"),
            ("https://fb.watch/x/", "Facebook"),
            ("https://vimeo.com/1", "Vimeo"),
            ("https://www.reddit.com/r/a/comments/b/", "Reddit"),
            ("https://twitch.tv/videos/1", "Twitch"),
            ("https://soundcloud.com/a/b", "SoundCloud"),
            ("https://b23.tv/x", "Bilibili"),
            ("https://example-unknown-site.org/video", "Неизвестный источник"),
        ],
    )
    def test_platforms(self, url: str, expected: str):
        assert detect_platform(url) == expected


class TestParse:
    def test_parse_result(self):
        result = parse("https://www.youtube.com/shorts/abc?si=1")
        assert result.platform == "YouTube"
        assert result.domain == "youtube.com"
        assert result.normalized == "https://youtube.com/watch?v=abc"
        assert result.is_known_platform

    def test_unknown_platform_still_parsed(self):
        result = parse("https://some-video-host.net/watch/1")
        assert not result.is_known_platform
        assert result.domain == "some-video-host.net"


class TestHelpers:
    def test_supported_schemes(self):
        assert is_supported_scheme("https://a.com")
        assert is_supported_scheme("http://a.com")
        assert is_supported_scheme("a.com")
        assert not is_supported_scheme("file:///C:/x")
        assert not is_supported_scheme("javascript:void(0)")

    def test_playlist_heuristic(self):
        assert looks_like_playlist("https://youtube.com/playlist?list=PL1")
        assert looks_like_playlist("https://youtube.com/watch?v=a&list=PL1")
        assert not looks_like_playlist("https://youtube.com/watch?v=a")


class TestSingleVideoUrl:
    """Ссылка на ролик внутри «Микса» должна разбираться как ролик.

    Ключевое требование: `youtu.be/ID?list=RD…` — это один ролик. Пока он
    считался плейлистом, yt-dlp отдавал плоский список без форматов, и
    скачивание падало с «Requested format is not available».
    """

    @pytest.mark.parametrize(
        "url",
        [
            "https://youtu.be/zOhH8cp93lE?list=RDzOhH8cp93lE",
            "https://youtu.be/zOhH8cp93lE",
            "https://www.youtube.com/watch?v=abc&list=PL1",
            "https://www.youtube.com/watch?v=abc",
            "https://youtube.com/shorts/abc",
            "https://youtube.com/embed/abc",
            "https://youtube.com/live/abc",
            "https://music.youtube.com/watch?v=abc&list=RDAMVM",
        ],
    )
    def test_single_video(self, url: str):
        assert is_single_video_url(url)

    @pytest.mark.parametrize(
        "url",
        [
            "https://www.youtube.com/playlist?list=PL1",
            "https://www.youtube.com/@channel",
            "https://www.youtube.com/watch",
            "https://www.youtube.com/watch?list=PL1",
            "https://youtube.com/shorts/",
            "https://vimeo.com/123",
            "https://soundcloud.com/a/sets/b",
        ],
    )
    def test_not_single_video(self, url: str):
        assert not is_single_video_url(url)

    def test_broken_url_does_not_raise(self):
        assert not is_single_video_url("https://[")


class TestLiveLinksAreTheSameVideo:
    def test_a_live_link_normalizes_like_watch(self):
        """Ключевое требование: /live/ID и watch?v=ID — один ролик и для дедупликации.

        Список одиночных путей знал про /live/, список приведения — нет:
        трансляция и её запись попадали в очередь как два разных ролика.
        """
        from mediadl.utils.url_parser import normalize_url

        assert normalize_url("https://www.youtube.com/live/abc123?si=x") == normalize_url(
            "https://youtube.com/watch?v=abc123"
        )

    def test_every_single_video_path_is_normalized(self):
        from mediadl.utils.url_parser import (
            YOUTUBE_VIDEO_PATH_PREFIXES,
            is_single_video_url,
            normalize_url,
        )

        for prefix in YOUTUBE_VIDEO_PATH_PREFIXES:
            link = f"https://youtube.com{prefix}abc123"
            assert is_single_video_url(link), prefix
            assert normalize_url(link).endswith("/watch?v=abc123"), prefix


def test_the_single_video_check_reads_the_one_list(monkeypatch):
    """Ключевое требование: список одиночных путей YouTube — один.

    Он и заведён затем, что копии расходятся: пока их было две, `/live/`
    считался одиночным, но не приводился к `watch?v=ID`, и одна и та же
    запись попадала в очередь дважды. Вторая копия успела вернуться
    литералом в саму проверку.
    """
    monkeypatch.setattr(url_parser, "YOUTUBE_VIDEO_PATH_PREFIXES", ("/clip/",))

    assert url_parser.is_single_video_url("https://www.youtube.com/clip/abc")
    assert not url_parser.is_single_video_url("https://www.youtube.com/shorts/abc")
