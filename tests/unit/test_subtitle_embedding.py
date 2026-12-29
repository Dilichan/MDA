"""Дорожки субтитров подписываются языком из имени своего файла.

Воркер отдавал конвертеру список языков в порядке выбора человека, а файлы
— в алфавитном: при выборе «ru, en» дорожка en получала подпись ru.
Запасной разбор в конвертере брал ``stem[-3:]`` и писал в контейнер «.ru».
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

from mediadl.media.converter import Converter


class RecordingFFmpeg:
    """Запоминает аргументы вместо запуска. Договор: run отвечает результатом."""

    path = Path("ffmpeg.exe")

    def __init__(self) -> None:
        self.calls: list[list[str]] = []

    def run(self, args, **_rest):
        self.calls.append(list(args))
        return SimpleNamespace(success=True, cancelled=False, stderr="")


class EmptyProbe:
    def probe(self, _path):
        return SimpleNamespace(subtitles=[])


def converter_with(ffmpeg: RecordingFFmpeg) -> Converter:
    return Converter(ffmpeg, ffprobe=EmptyProbe(), detector=object())  # type: ignore[arg-type]


def test_each_track_is_labelled_by_its_own_file(tmp_path):
    """Ключевое требование: подпись дорожки — язык её файла, а не соседнего."""
    source = tmp_path / "media.mkv"
    source.write_bytes(b"x")
    english = tmp_path / "media.en.srt"
    english.write_text("1\n", encoding="utf-8")
    russian = tmp_path / "media.ru.srt"
    russian.write_text("1\n", encoding="utf-8")
    ffmpeg = RecordingFFmpeg()

    result = converter_with(ffmpeg).embed_subtitles(source, [english, russian], tmp_path / "out.mkv")

    assert result.success
    args = ffmpeg.calls[-1]
    assert args[args.index("-metadata:s:s:0") + 1] == "language=en"
    assert args[args.index("-metadata:s:s:1") + 1] == "language=ru"


def test_a_file_without_a_tag_gets_no_language(tmp_path):
    """Лучше без подписи, чем с выдуманной: «.ru» плеер показывал как есть."""
    source = tmp_path / "media.mkv"
    source.write_bytes(b"x")
    plain = tmp_path / "media.srt"
    plain.write_text("1\n", encoding="utf-8")
    ffmpeg = RecordingFFmpeg()

    converter_with(ffmpeg).embed_subtitles(source, [plain], tmp_path / "out.mkv")

    assert "-metadata:s:s:0" not in ffmpeg.calls[-1]


class CancellingFFmpeg(RecordingFFmpeg):
    """FFmpeg, которого сняли по «Отмене»: договор — cancelled=True."""

    def run(self, args, **_rest):
        self.calls.append(list(args))
        return SimpleNamespace(success=False, cancelled=True, stderr="")


def test_a_cancelled_subtitle_conversion_is_reported_as_cancelled(tmp_path):
    """Ключевое требование: отмена — это отмена, а не «FFmpeg завершился с ошибкой».

    Перевод итога FFmpeg в итог операции был переписан в каждой операции
    отдельно, и эта копия отмену не различала.
    """
    from mediadl.media.ffmpeg_service import CANCELLED

    source = tmp_path / "media.vtt"
    source.write_text("WEBVTT\n", encoding="utf-8")

    result = converter_with(CancellingFFmpeg()).remux_plain(source, tmp_path / "out.srt")

    assert result.cancelled
    assert result.error == CANCELLED


def test_converters_share_one_detector():
    """Ключевое требование: детектор энкодеров один на путь к FFmpeg.

    Конвертер заводил свой на каждую задачу, и кеш списка кодировщиков
    жил ровно одну задачу: двести роликов — двести запусков `-encoders`.
    """
    first = Converter(RecordingFFmpeg(), ffprobe=object())  # type: ignore[arg-type]
    second = Converter(RecordingFFmpeg(), ffprobe=object())  # type: ignore[arg-type]

    assert first._detector is second._detector


def test_mp4_tracks_are_labelled_in_three_letters(tmp_path):
    """Ключевое требование: в mp4 язык дорожки пишется тремя буквами.

    Контейнер по умолчанию — mp4, и двухбуквенный код он молча
    выбрасывает: обе дорожки оставались безымянными, а в плеере человек
    видел «Track 1» и «Track 2».
    """
    source = tmp_path / "media.mp4"
    source.write_bytes(b"x")
    english = tmp_path / "media.en.srt"
    english.write_text("1\n", encoding="utf-8")
    russian = tmp_path / "media.ru.srt"
    russian.write_text("1\n", encoding="utf-8")
    ffmpeg = RecordingFFmpeg()

    result = converter_with(ffmpeg).embed_subtitles(
        source, [english, russian], tmp_path / "out.mp4"
    )

    assert result.success
    args = ffmpeg.calls[-1]
    assert args[args.index("-metadata:s:s:0") + 1] == "language=eng"
    assert args[args.index("-metadata:s:s:1") + 1] == "language=rus"


def test_existing_subtitles_keep_their_codec_and_metadata_slots(tmp_path):
    """Новые дорожки не должны перекодировать или переименовывать старые."""
    source = tmp_path / "media.mkv"
    source.write_bytes(b"x")
    russian = tmp_path / "media.ru.srt"
    russian.write_text("1\n", encoding="utf-8")
    ffmpeg = RecordingFFmpeg()

    class Probe:
        def probe(self, _path):
            return SimpleNamespace(subtitles=[object(), object()])

    converter = Converter(ffmpeg, Probe(), detector=object())  # type: ignore[arg-type]
    converter.embed_subtitles(source, [russian], tmp_path / "out.mkv")

    args = ffmpeg.calls[-1]
    assert "-c:s" not in args, "глобальный кодек затронул старые дорожки"
    assert args[args.index("-c:s:2") + 1] == "srt"
    assert args[args.index("-metadata:s:s:2") + 1] == "language=ru"


def test_webm_uses_webvtt_for_new_subtitles(tmp_path):
    source = tmp_path / "media.webm"
    source.write_bytes(b"x")
    subtitle = tmp_path / "media.en.srt"
    subtitle.write_text("1\n", encoding="utf-8")
    ffmpeg = RecordingFFmpeg()

    converter_with(ffmpeg).embed_subtitles(source, [subtitle], tmp_path / "out.webm")

    args = ffmpeg.calls[-1]
    assert args[args.index("-c:s:0") + 1] == "webvtt"
