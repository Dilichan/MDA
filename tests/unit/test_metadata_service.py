"""Тесты разбора ответа yt-dlp (раздел 8 ТЗ).

Защищают от ошибки, из-за которой ссылка на ролик внутри «Микса»
(``youtu.be/ID?list=RD…``) приводила к сообщению «Выбранное сочетание
качества и контейнера отсутствует у источника»: приложение принимало
заглушку элемента плейлиста за медиапоток и отдавало yt-dlp пустую
строку ``-f``.
"""

from __future__ import annotations

from mediadl.core.models import DownloadMode
from mediadl.downloader.format_selector import WHATEVER_YTDLP_PICKS, FormatSelector
from mediadl.downloader.metadata_service import build_media_info_from_raw

# Так выглядит плейлист в плоском режиме: у элементов есть `url` страницы,
# но нет ни форматов, ни кодеков, ни идентификатора формата.
FLAT_PLAYLIST = {
    "_type": "playlist",
    "id": "RDzOhH8cp93lE",
    "title": "Микс",
    "entries": [
        {
            "_type": "url",
            "id": "zOhH8cp93lE",
            "title": "t.A.T.u. - Нас не догонят",
            "url": "https://www.youtube.com/watch?v=zOhH8cp93lE",
            "duration": 210.0,
        },
        {
            "_type": "url",
            "id": "second",
            "title": "Другой ролик",
            "url": "https://www.youtube.com/watch?v=second",
        },
    ],
}


class TestSubtitleMetadata:
    def test_a_broken_variant_does_not_break_the_whole_link(self, settings):
        raw = {
            "id": "x", "title": "Ролик", "url": "https://example.com/x.mp4",
            "ext": "mp4", "subtitles": {
                "ru": {"ext": "vtt"},
                "en": [{"ext": "srt", "name": "English"}],
            },
        }

        info = build_media_info_from_raw(raw, "https://example.com/x", settings)

        assert [(track.language, track.extensions) for track in info.subtitles] == [
            ("en", ["srt"]), ("ru", []),
        ]

    def test_manual_and_automatic_tracks_stay_distinguishable(self, settings):
        raw = {
            "id": "x", "title": "Ролик", "url": "https://example.com/x.mp4",
            "ext": "mp4",
            "subtitles": {"ru": [{"ext": "srt", "name": "Русский"}]},
            "automatic_captions": {
                "ru": [{"ext": "vtt", "name": "Русский"}]
            },
        }

        info = build_media_info_from_raw(raw, "https://example.com/x", settings)

        assert [track.is_automatic for track in info.subtitles] == [False, True]
        assert [track.display_name for track in info.subtitles] == [
            "Русский", "Русский (авто)",
        ]


class TestFlatPlaylistEntry:
    def test_stub_does_not_become_format(self, settings):
        """Ключевое требование: заглушка плейлиста не считается форматом.

        Раньше из неё собирался формат с пустым `format_id`, приложение
        отдавало yt-dlp `-f ""`, и тот отвечал «Requested format is not
        available» — пользователь видел «Формат недоступен».
        """
        info = build_media_info_from_raw(FLAT_PLAYLIST, "https://youtu.be/x?list=RD", settings)

        assert info.is_playlist
        assert info.playlist_count == 2
        assert info.formats == []
        assert info.audio_formats == []

    def test_no_empty_format_id_reaches_ytdlp(self, settings):
        """Пустая строка `-f` до yt-dlp не доходит: ошибка понятна раньше."""
        info = build_media_info_from_raw(FLAT_PLAYLIST, "https://youtu.be/x?list=RD", settings)
        selection = FormatSelector(info).select(DownloadMode.VIDEO_AUDIO)

        assert selection.video is None
        assert selection.warnings == ["У источника нет видеодорожек"]

    def test_the_last_resort_is_what_ytdlp_picks_by_itself(self, settings):
        """Разобрать не вышло — просим ровно то, что yt-dlp выбрал бы сам.

        Прежнее `best` означало «готовый файл со звуком внутри». У сайтов,
        которые держат видео и звук порознь, такого файла нет вовсе, и
        запасной вариант отказывал там, где yt-dlp справляется без нас.
        """
        info = build_media_info_from_raw(FLAT_PLAYLIST, "https://youtu.be/x?list=RD", settings)
        selection = FormatSelector(info).select(DownloadMode.VIDEO_AUDIO)

        assert selection.format_selector == WHATEVER_YTDLP_PICKS
        assert selection.format_selector != "best"


class TestCombinedFormat:
    def test_single_stream_source_still_works(self, settings):
        """Сайты, отдающие один готовый файл без списка форматов, работают."""
        raw = {
            "id": "x",
            "title": "Одним файлом",
            "duration": 30.0,
            "url": "https://example.com/media.mp4",
            "ext": "mp4",
            "vcodec": "avc1.4d401f",
            "acodec": "mp4a.40.2",
            "width": 1280,
            "height": 720,
        }
        info = build_media_info_from_raw(raw, "https://example.com/v", settings)

        assert len(info.formats) == 1
        assert info.formats[0].has_video and info.formats[0].has_audio
        assert info.source_resolution == (1280, 720)

    def test_stream_without_codecs_but_with_extension(self, settings):
        """Расширения достаточно, чтобы считать ответ настоящим потоком."""
        raw = {
            "id": "x",
            "title": "Без кодеков",
            "url": "https://example.com/media.mp4",
            "ext": "mp4",
        }
        info = build_media_info_from_raw(raw, "https://example.com/v", settings)

        assert len(info.formats) == 1


# Так Coub отвечает на самом деле (`--dump-single-json`, август 2026).
# Кодек видео он не называет вовсе, а звук у него отдельным файлом —
# готового файла со звуком внутри у Coub нет ни одного.
COUB = {
    "id": "47ezzu",
    "_type": "video",
    "title": "Rim Kozi - The Wolf of Wall Street",
    "duration": 6.0,
    "formats": [
        {
            "format_id": "html5-audio-med", "ext": "mp3",
            "vcodec": "none", "acodec": "mp3",
            "protocol": "https", "filesize": 2678391,
            "url": "https://attachments-cdn-s.coub.com/a/1739981106_mp3-med.mp3",
        },
        {
            "format_id": "html5-audio-high", "ext": "mp3",
            "vcodec": "none", "acodec": "mp3",
            "protocol": "https", "filesize": 3651526,
            "url": "https://attachments-cdn-s.coub.com/a/1739981109_mp3-high.mp3",
        },
        {
            "format_id": "html5-video-med", "ext": "mp4",
            "vcodec": None, "acodec": "none",
            "protocol": "https", "filesize": 464626,
            "url": "https://attachments-cdn-s.coub.com/v/muted_med.mp4",
        },
        {
            "format_id": "html5-video-high", "ext": "mp4",
            "vcodec": None, "acodec": "none",
            "protocol": "https", "filesize": 1203598,
            "url": "https://attachments-cdn-s.coub.com/v/muted_big.mp4",
        },
    ],
}


class TestAnUnnamedCodecMeansUnknown:
    """Договор yt-dlp: дорожки нет только там, где написано `"none"`.

    Пустое поле — «кодек неизвестен». Приложение читало его как «дорожки
    нет» и на Coub теряло все четыре формата разом.
    """

    def test_a_video_without_a_named_codec_is_still_video(self, settings):
        """Ключевое требование: формат без имени кодека не выбрасывается."""
        info = build_media_info_from_raw(COUB, "https://coub.com/view/47ezzu", settings)

        assert [f.format_id for f in info.formats] == [
            "html5-video-high", "html5-video-med",
        ]
        assert [f.format_id for f in info.audio_formats] == [
            "html5-audio-high", "html5-audio-med",
        ]

    def test_the_pair_goes_to_ytdlp_the_way_it_would_choose_itself(self, settings):
        """Ровно то, что yt-dlp выбирает без нас: видео + звук.

        Раньше приложение не находило видеодорожек и просило `best` —
        готового файла со звуком у Coub нет, и загрузка отказывала.
        """
        info = build_media_info_from_raw(COUB, "https://coub.com/view/47ezzu", settings)
        selection = FormatSelector(info).select(DownloadMode.VIDEO_AUDIO)

        assert selection.format_selector == "html5-video-high+html5-audio-high"
        assert selection.needs_merge is True

    def test_a_track_that_says_none_is_absent(self, settings):
        """Обратная сторона: «none» по-прежнему значит «дорожки нет».

        Иначе звуковые файлы Coub попали бы в видео, и человеку предложили
        бы скачать mp3 как ролик.
        """
        info = build_media_info_from_raw(COUB, "https://coub.com/view/47ezzu", settings)

        assert all(not f.has_audio for f in info.formats)
        assert all(not f.has_video for f in info.audio_formats)

    def test_a_storyboard_is_still_dropped(self, settings):
        """Раскадровку yt-dlp помечает обоими «none» — она не дорожка."""
        raw = dict(COUB, formats=[
            *COUB["formats"],
            {"format_id": "sb0", "ext": "mhtml", "vcodec": "none", "acodec": "none",
             "url": "https://coub.com/sb.mhtml"},
        ])
        info = build_media_info_from_raw(raw, "https://coub.com/view/47ezzu", settings)

        assert "sb0" not in [f.format_id for f in info.formats + info.audio_formats]
