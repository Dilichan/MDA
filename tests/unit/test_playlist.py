"""Плейлист для просмотра в одиночку: порядок, папки, переходы."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from mediadl.watch.playlist import (
    ORDER_DATE,
    ORDER_NAME,
    ORDER_SIZE,
    VIDEO_SUFFIXES,
    Playlist,
    audio_tracks,
    file_dialog_filter,
    natural_key,
    scan_folder,
    subtitle_tracks,
)


@pytest.fixture
def season(tmp_path: Path) -> Path:
    """Папка сезона: серии вперемешку и посторонние файлы рядом."""
    folder = tmp_path / "Сезон 1"
    folder.mkdir()
    for name, size in (
        ("Серия 10.mkv", 300),
        ("Серия 2.mkv", 200),
        ("Серия 1.mkv", 100),
    ):
        (folder / name).write_bytes(b"x" * size)
    (folder / "обложка.jpg").write_bytes(b"nope")
    (folder / "заметки.txt").write_text("nope", encoding="utf-8")
    (folder / "черновики").mkdir()
    (folder / "черновики" / "Серия 0.mkv").write_bytes(b"x")
    return folder


class TestNaturalOrder:
    def test_tenth_episode_goes_after_the_second(self):
        """Ключевое требование: сезон играется по порядку, а не по алфавиту."""
        names = ["Серия 10.mkv", "Серия 2.mkv", "Серия 1.mkv"]
        assert sorted(names, key=natural_key) == [
            "Серия 1.mkv", "Серия 2.mkv", "Серия 10.mkv",
        ]

    def test_case_does_not_split_the_order(self):
        assert sorted(["b.mkv", "A.mkv"], key=natural_key) == ["A.mkv", "b.mkv"]


class TestFolders:
    def test_folder_is_read_in_name_order_by_default(self, season):
        assert [path.name for path in scan_folder(season)] == [
            "Серия 1.mkv", "Серия 2.mkv", "Серия 10.mkv",
        ]

    def test_foreign_files_are_left_alone(self, season):
        names = {path.name for path in scan_folder(season)}
        assert "обложка.jpg" not in names
        assert "заметки.txt" not in names

    def test_nested_folders_are_not_pulled_in(self, season):
        """Иначе вместе с сезоном приедут черновики, лежащие рядом."""
        assert all(path.parent == season for path in scan_folder(season))

    def test_order_by_size(self, season):
        assert [path.name for path in scan_folder(season, ORDER_SIZE)] == [
            "Серия 1.mkv", "Серия 2.mkv", "Серия 10.mkv",
        ]

    def test_order_by_date(self, season):
        os.utime(season / "Серия 10.mkv", (1, 1))
        assert scan_folder(season, ORDER_DATE)[0].name == "Серия 10.mkv"

    def test_missing_folder_gives_nothing(self, tmp_path):
        assert scan_folder(tmp_path / "нет такой") == []


class TestFilling:
    def test_folder_lands_in_the_playlist(self, season):
        playlist = Playlist()

        added = playlist.add_folder(season)

        assert [item.title for item in added] == ["Серия 1", "Серия 2", "Серия 10"]
        assert len(playlist) == 3

    def test_links_and_files_live_together(self, season):
        playlist = Playlist()
        playlist.add_link("https://youtu.be/abc", "Ролик")
        playlist.add_folder(season)

        assert [item.kind for item in playlist.items] == ["link", "file", "file", "file"]

    def test_unsupported_file_is_refused(self, tmp_path):
        note = tmp_path / "заметки.txt"
        note.write_text("нет", encoding="utf-8")

        assert Playlist().add_file(note) is None

    def test_missing_file_is_refused(self, tmp_path):
        assert Playlist().add_file(tmp_path / "нет.mkv") is None

    def test_dialog_filter_matches_the_supported_list(self):
        """Иначе файл можно выбрать, но нельзя проиграть."""
        text = file_dialog_filter()
        assert all(f"*{suffix}" in text for suffix in VIDEO_SUFFIXES)


class TestPlayingThrough:
    def filled(self, season) -> Playlist:
        playlist = Playlist()
        playlist.add_folder(season)
        return playlist

    def test_starts_from_the_first(self, season):
        playlist = self.filled(season)
        assert playlist.start().title == "Серия 1"

    def test_advances_to_the_end_and_stops(self, season):
        playlist = self.filled(season)
        playlist.start()

        assert playlist.advance().title == "Серия 2"
        assert playlist.advance().title == "Серия 10"
        assert playlist.advance() is None
        assert playlist.current is None

    def test_can_step_back(self, season):
        playlist = self.filled(season)
        playlist.start()
        playlist.advance()

        assert playlist.retreat().title == "Серия 1"

    def test_removing_the_playing_item_hands_over_to_the_next(self, season):
        """Иначе после удаления играющего плейлист терял место."""
        playlist = self.filled(season)
        playlist.start()

        playlist.remove(playlist.current_id)

        assert playlist.current is not None
        assert playlist.current.title == "Серия 2"

    def test_removing_the_last_one_ends_the_playlist(self, season):
        playlist = self.filled(season)
        playlist.start(playlist.items[-1].id)

        playlist.remove(playlist.current_id)

        assert playlist.current is None

    def test_moving_changes_the_order(self, season):
        playlist = self.filled(season)
        last = playlist.items[-1]

        playlist.move(last.id, 0)

        assert playlist.items[0] is last

    def test_resorting_keeps_links_in_front(self, season):
        """У ссылки нет ни размера, ни даты — сортировать её не по чему."""
        playlist = Playlist()
        playlist.add_link("https://youtu.be/abc", "Ролик")
        playlist.add_folder(season)

        playlist.reorder(ORDER_NAME)

        assert playlist.items[0].kind == "link"
        assert [item.title for item in playlist.items[1:]] == [
            "Серия 1", "Серия 2", "Серия 10",
        ]

    def test_payload_marks_the_playing_one(self, season):
        playlist = self.filled(season)
        playlist.start()

        marks = [row["current"] for row in playlist.payload()]

        assert marks == [True, False, False]


class Stream:
    """Дорожка так, как её отдаёт FFprobe."""

    def __init__(
        self, codec: str, language: str = "", title: str = "", channels: int = 0
    ) -> None:
        self.codec = codec
        self.language = language
        self.title = title
        self.channels = channels


class Probe:
    """То же, что отдаёт ``ProbeResult``: два списка, каждый по порядку."""

    def __init__(self, *subtitles: Stream, audio: tuple[Stream, ...] = ()) -> None:
        self.subtitles = list(subtitles)
        self.audio_streams = list(audio)


class TestSubtitleTracks:
    """Дорожки нужны списком, а не числом.

    Приложение считало их штуками и умело одно: показывать или нет. Какую
    из пяти показать, решал mpv — и человек с русским переводом внутри
    файла смотрел японские подписи.
    """

    def test_tracks_keep_their_order(self):
        """Порядок — это и есть номер, по которому дорожку просят.

        Так её понимают обе программы: mpv берёт `sid = номер + 1`,
        FFmpeg — `-map 0:s:<номер>`.
        """
        probe = Probe(
            Stream("ass", "rus", "Надписи (AniSlovo)"),
            Stream("ass", "rus", "Полные (AniSlovo)"),
            Stream("subrip", "jpn", "SDH Japanese"),
        )

        assert [track.ordinal for track in subtitle_tracks(probe)] == [0, 1, 2]

    def test_a_picture_track_keeps_its_place_in_the_count(self):
        """Ключевое требование: номер считается по всем дорожкам файла.

        Картиночную мы не покажем, но FFmpeg и mpv её считают. Пропусти мы
        её в счёте — и человек, выбравший русские, получил бы английские.
        """
        probe = Probe(
            Stream("hdmv_pgs_subtitle", "eng"),
            Stream("ass", "rus", "Полные"),
        )

        tracks = subtitle_tracks(probe)

        assert [track.ordinal for track in tracks] == [1]
        assert [track.title for track in tracks] == ["Полные"]

    def test_a_picture_only_file_offers_nothing(self):
        """Вжечь PGS в кадр можно только пережав всё видео."""
        probe = Probe(Stream("hdmv_pgs_subtitle", "eng"), Stream("dvd_subtitle", "rus"))

        assert subtitle_tracks(probe) == []

    def test_the_label_shows_the_name_and_the_language(self):
        """Две русские дорожки различаются только названием."""
        probe = Probe(
            Stream("ass", "rus", "Надписи (AniSlovo)"),
            Stream("ass", "rus", "Полные (AniSlovo)"),
        )

        assert [track.label for track in subtitle_tracks(probe)] == [
            "Надписи (AniSlovo) · RUS",
            "Полные (AniSlovo) · RUS",
        ]

    def test_a_nameless_track_is_still_named(self):
        """Пустая строка в списке — это строка, которую нельзя выбрать."""
        probe = Probe(Stream("subrip", "eng"), Stream("subrip"))

        assert [track.label for track in subtitle_tracks(probe)] == ["ENG", "Дорожка 2"]

    def test_a_file_without_subtitles(self):
        assert subtitle_tracks(Probe()) == []


class TestAudioTracks:
    """Звуковых дорожек у файла тоже несколько, и выбирает их человек.

    У одной серии бывает четыре: оригинал, два дубляжа и авторский
    перевод. Пока приложение брало первую, человек с русской озвучкой
    внутри файла слушал японскую.
    """

    def test_tracks_keep_their_order(self):
        """Порядок — это и есть номер, по которому дорожку просят.

        Так её понимают обе программы: mpv берёт `aid = номер + 1`,
        FFmpeg — `-map 0:a:<номер>`.
        """
        probe = Probe(audio=(
            Stream("aac", "jpn", "Оригинал", 2),
            Stream("ac3", "rus", "Дубляж", 6),
            Stream("aac", "eng", "", 2),
        ))

        assert [track.ordinal for track in audio_tracks(probe)] == [0, 1, 2]

    def test_the_label_shows_the_name_language_and_channels(self):
        """Ключевое требование: две дорожки одной озвучки различимы.

        У одного и того же дубляжа бывает 5.1 для колонок и стерео для
        наушников. Без каналов в подписи это две одинаковые строки.
        """
        probe = Probe(audio=(
            Stream("ac3", "rus", "Дубляж", 6),
            Stream("aac", "rus", "Дубляж", 2),
        ))

        assert [track.label for track in audio_tracks(probe)] == [
            "Дубляж · RUS · 5.1",
            "Дубляж · RUS · стерео",
        ]

    def test_a_nameless_track_is_still_named(self):
        probe = Probe(audio=(Stream("aac", "eng", "", 0), Stream("aac")))

        assert [track.label for track in audio_tracks(probe)] == ["ENG", "Дорожка 2"]

    def test_an_unusual_layout_is_still_shown(self):
        probe = Probe(audio=(Stream("dts", "rus", "", 7),))

        assert audio_tracks(probe)[0].label == "RUS · 7 кан."

    def test_a_file_without_audio(self):
        assert audio_tracks(Probe()) == []


class TestFfprobeGivesTheName:
    """Название дорожки приходит из контейнера, а не выдумывается.

    Без него список неразличим: у одного файла бывает пять дорожек и три
    языка, и человек выбирает между «Надписи» и «Полные».
    """

    def test_the_title_reaches_the_stream(self):
        from mediadl.media.ffprobe_service import FFprobeService

        parsed = FFprobeService(None)._parse(
            Path("ролик.mkv"),
            {
                "format": {"duration": "10.0"},
                "streams": [
                    {"index": 0, "codec_type": "video", "codec_name": "h264"},
                    {
                        "index": 4,
                        "codec_type": "subtitle",
                        "codec_name": "ass",
                        "tags": {"language": "rus", "title": "Полные (AniSlovo)"},
                    },
                ],
            },
        )

        assert [(s.language, s.title) for s in parsed.subtitles] == [
            ("rus", "Полные (AniSlovo)")
        ]

    def test_every_audio_stream_reaches_the_list(self):
        """Ключевое требование: дорожек столько, сколько их в файле.

        ``ProbeResult.audio`` отдаёт первую — по ней решают, чем пережать
        звук. Выбор человека решается по всем, и одна на месте всех была
        бы молчаливой подменой.
        """
        from mediadl.media.ffprobe_service import FFprobeService

        parsed = FFprobeService(None)._parse(
            Path("ролик.mkv"),
            {
                "format": {},
                "streams": [
                    {"index": 0, "codec_type": "video", "codec_name": "h264"},
                    {"index": 1, "codec_type": "audio", "codec_name": "ac3",
                     "channels": 6, "tags": {"language": "rus", "title": "Дубляж"}},
                    {"index": 2, "codec_type": "audio", "codec_name": "aac",
                     "channels": 2, "tags": {"language": "jpn"}},
                ],
            },
        )

        assert [(s.language, s.channels) for s in parsed.audio_streams] == [
            ("rus", 6), ("jpn", 2),
        ]
        assert parsed.audio is parsed.audio_streams[0]

    def test_a_track_without_a_title_is_not_a_crash(self):
        from mediadl.media.ffprobe_service import FFprobeService

        parsed = FFprobeService(None)._parse(
            Path("ролик.mkv"),
            {"format": {}, "streams": [{"index": 2, "codec_type": "subtitle",
                                        "codec_name": "subrip"}]},
        )

        assert parsed.subtitles[0].title == ""
