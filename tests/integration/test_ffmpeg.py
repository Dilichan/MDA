"""Интеграционные тесты FFmpeg (раздел 43 ТЗ).

Тесты пропускаются, если FFmpeg не установлен. Тестовый материал
генерируется самим FFmpeg — сеть не требуется.
"""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest

from mediadl.media.converter import (
    Converter,
    MediaTags,
    room_encode_arguments,
    room_remux_arguments,
)
from mediadl.media.ffmpeg_service import FFmpegService
from mediadl.media.ffprobe_service import FFprobeService
from mediadl.media.hardware_encoder import HardwareEncoderDetector

pytestmark = pytest.mark.ffmpeg


@pytest.mark.parametrize("encode", [False, True], ids=["remux", "encode"])
def test_sparse_subtitles_do_not_truncate_real_audio(ffmpeg, ffprobe, tmp_path, encode):
    """Регрессия старого VFW/MKV: ASS заканчивался на 30с и обрывал AAC.

    Обычный синтетический MKV этой ошибки FFmpeg не воспроизводит. Исходник
    для локальной проверки задаётся через MDA_REGRESSION_AUDIO_SOURCE;
    пользовательский фильм в репозиторий не копируется.
    """
    source_name = os.environ.get("MDA_REGRESSION_AUDIO_SOURCE")
    if not source_name:
        pytest.skip("нужен исходный VFW/MKV: MDA_REGRESSION_AUDIO_SOURCE")
    source = Path(source_name)
    assert source.is_file(), "указанный регрессионный исходник отсутствует"
    output = tmp_path / "room-audio.mp4"
    if encode:
        arguments = room_encode_arguments(
            source, output, audio_map="0:a:0?", subtitle_map="0:s:0?",
            width=320, height=240, video_kbps=500, audio_kbps=128,
            hdr=False, encoder="libx264",
        )
    else:
        arguments = room_remux_arguments(
            source, output, audio_map="0:a:0?", subtitle_map="0:s:0?", copy_audio=False,
        )
    result = ffmpeg.run([*arguments[:-1], "-t", "120", arguments[-1]], output_path=output)
    assert result.success, result.stderr
    done = subprocess.run(
        [str(ffprobe.path), "-v", "error", "-show_streams", "-of", "json", str(output)],
        capture_output=True, text=True, encoding="utf-8", check=True,
    )
    streams = json.loads(done.stdout)["streams"]
    audio = next(stream for stream in streams if stream["codec_type"] == "audio")
    assert float(audio["duration"]) >= 119, "звук оборвался раньше видео"
    assert any(stream["codec_type"] == "subtitle" for stream in streams)


@pytest.fixture(scope="module")
def ffmpeg() -> FFmpegService:
    service = FFmpegService()
    if not service.available:
        pytest.skip("FFmpeg не установлен")
    return service


@pytest.fixture(scope="module")
def ffprobe() -> FFprobeService:
    service = FFprobeService()
    if not service.available:
        pytest.skip("FFprobe не установлен")
    return service


def test_room_video_encoding_preserves_audio_packets(ffmpeg, ffprobe, tmp_path):
    """После настоящего кодирования видео выбранный AAC остался байт в байт."""
    from PySide6.QtCore import QCoreApplication

    from mediadl.watch.personal_video import _PrepareWorker

    QCoreApplication.instance() or QCoreApplication([])
    source = tmp_path / "source.mp4"
    result = ffmpeg.run([
        "-f", "lavfi", "-i", "testsrc2=size=320x180:rate=60:duration=2",
        "-f", "lavfi", "-i", "sine=frequency=440:duration=2",
        "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
        "-c:a", "aac", "-b:a", "192k", str(source),
    ], output_path=source)
    assert result.success, result.stderr
    worker = _PrepareWorker(source, 20_000_000, ffmpeg.path, ffprobe.path, hardware="cpu")
    worker.temp_dir = tmp_path / "prepared"
    worker.output = worker.temp_dir / "result.mp4"
    failures = []
    worker.signals.failed.connect(failures.append)
    worker.run()
    assert not failures
    assert worker.output.exists()
    prepared = ffprobe.probe(worker.output)
    assert prepared.video.fps <= 30
    hashes = []
    for path in (source, worker.output):
        done = subprocess.run([
            str(ffmpeg.path), "-v", "error", "-i", str(path), "-map", "0:a:0",
            "-c:a", "copy", "-f", "hash", "-hash", "sha256", "-",
        ], capture_output=True, text=True, check=True)
        hashes.append(done.stdout.strip())
    assert hashes[0].startswith("SHA256=")
    assert hashes[0] == hashes[1]


def test_webm_without_stream_rates_never_becomes_one_kilobit(
    ffmpeg, ffprobe, tmp_path
):
    """VP9+Opus без bit_rate/BPS измеряется, а не получает выдуманный звук."""
    from PySide6.QtCore import QCoreApplication

    from mediadl.watch.personal_video import _PrepareWorker

    QCoreApplication.instance() or QCoreApplication([])
    source = tmp_path / "compact.webm"
    made = ffmpeg.run([
        "-f", "lavfi", "-i", "testsrc2=size=320x180:rate=15:duration=4",
        "-f", "lavfi", "-i", "sine=frequency=440:duration=4",
        "-c:v", "libvpx-vp9", "-deadline", "realtime", "-cpu-used", "8",
        "-b:v", "90k", "-c:a", "libopus", "-b:a", "32k", "-shortest",
        str(source),
    ], output_path=source)
    if not made.success:
        pytest.skip(f"Сборочный FFmpeg не умеет VP9/Opus: {made.stderr[:200]}")

    original = ffprobe.probe(source)
    assert original is not None and original.video is not None and original.audio is not None
    assert original.video.bitrate_kbps is None
    assert original.audio.bitrate_kbps is None
    measured = ffprobe.sample_bitrates(source)
    assert measured[original.video.index] >= 10_000
    assert measured[original.audio.index] >= 10_000

    worker = _PrepareWorker(
        source, 10_000_000, ffmpeg.path, ffprobe.path, hardware="cpu",
    )
    worker.temp_dir = tmp_path / "prepared-webm"
    worker.output = worker.temp_dir / "result.mp4"
    failures: list[str] = []
    worker.signals.failed.connect(failures.append)
    worker.run()

    assert failures == []
    prepared = ffprobe.probe(worker.output)
    assert prepared is not None and prepared.video is not None
    assert (prepared.video.bitrate_kbps or 0) >= 10, (
        "неизвестный битрейт снова превратился в предел 1 кбит/с"
    )


def test_coub_video_is_repeated_to_the_end_of_its_music(ffmpeg, ffprobe, tmp_path):
    """Настоящий FFmpeg делает из петли 1с и музыки 3с ролик длиной 3с."""
    video = tmp_path / "video.mp4"
    audio = tmp_path / "audio.mp3"
    output = tmp_path / "coub.mp4"
    made_video = ffmpeg.run([
        "-f", "lavfi", "-i", "testsrc2=size=160x90:rate=10:duration=1",
        "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
        str(video),
    ], output_path=video)
    made_audio = ffmpeg.run([
        "-f", "lavfi", "-i", "sine=frequency=440:duration=3",
        "-c:a", "libmp3lame", "-b:a", "128k", str(audio),
    ], output_path=audio)
    assert made_video.success, made_video.stderr
    assert made_audio.success, made_audio.stderr

    merged = Converter(ffmpeg, ffprobe).merge_to_longest_track(video, audio, output)

    assert merged.success, merged.error
    result = ffprobe.probe(output)
    assert result is not None and result.has_video and result.has_audio
    assert result.duration == pytest.approx(3.0, abs=0.15)


def test_coub_music_is_repeated_to_the_end_of_a_long_video(ffmpeg, ffprobe, tmp_path):
    """Настоящий FFmpeg делает из видео 3с и музыки 1с ролик длиной 3с."""
    video = tmp_path / "video.mp4"
    audio = tmp_path / "audio.mp3"
    output = tmp_path / "coub.mp4"
    assert ffmpeg.run([
        "-f", "lavfi", "-i", "testsrc2=size=160x90:rate=10:duration=3",
        "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
        str(video),
    ], output_path=video).success
    assert ffmpeg.run([
        "-f", "lavfi", "-i", "sine=frequency=440:duration=1",
        "-c:a", "libmp3lame", "-b:a", "128k", str(audio),
    ], output_path=audio).success

    merged = Converter(ffmpeg, ffprobe).merge_to_longest_track(video, audio, output)

    assert merged.success, merged.error
    result = ffprobe.probe(output)
    assert result is not None and result.has_video and result.has_audio
    assert result.duration == pytest.approx(3.0, abs=0.15)
    # Длительность контейнера берётся по самой длинной дорожке,
    # поэтому три секунды одни ещё не доказывают, что музыка играла всё
    # время: спрашиваем длину самой звуковой дорожки.
    measured = subprocess.run([
        str(ffprobe.path), "-v", "error", "-select_streams", "a:0",
        "-show_entries", "stream=duration", "-of", "csv=p=0", str(output),
    ], capture_output=True, text=True, check=True)
    assert float(measured.stdout.strip()) >= 2.9, (
        "музыка оборвалась раньше картинки: " + measured.stdout.strip()
    )


def test_coub_h264_mp3_is_converted_from_mkv_to_webm(ffmpeg, ffprobe, tmp_path):
    """Выбранный WebM получает допустимые VP9/Opus, а не отказ muxer."""
    video = tmp_path / "video.mp4"
    audio = tmp_path / "audio.mp3"
    intermediate = tmp_path / "coub.mkv"
    output = tmp_path / "coub.webm"
    assert ffmpeg.run([
        "-f", "lavfi", "-i", "testsrc2=size=160x90:rate=10:duration=1",
        "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
        str(video),
    ], output_path=video).success
    assert ffmpeg.run([
        "-f", "lavfi", "-i", "sine=frequency=440:duration=2",
        "-c:a", "libmp3lame", "-b:a", "96k", str(audio),
    ], output_path=audio).success
    converter = Converter(ffmpeg, ffprobe)

    merged = converter.merge_to_longest_track(video, audio, intermediate)
    converted = converter.fit_container(intermediate, output)

    assert merged.success, merged.error
    assert converted.success, converted.error
    result = ffprobe.probe(output)
    assert result is not None and result.video is not None and result.audio is not None
    assert result.video.codec == "vp9"
    assert result.audio.codec == "opus"
    assert result.duration == pytest.approx(2.0, abs=0.2)


@pytest.fixture
def video_file(ffmpeg: FFmpegService, tmp_path: Path) -> Path:
    """Вертикальный тестовый ролик 1080×1920, H.264, без звука."""
    target = tmp_path / "video.mp4"
    result = ffmpeg.run(
        [
            "-f", "lavfi", "-i", "testsrc2=size=1080x1920:rate=30:duration=2",
            "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
            str(target),
        ],
        output_path=target,
    )
    if not result.success:
        pytest.skip(f"Не удалось создать тестовое видео: {result.stderr[:200]}")
    return target


@pytest.fixture
def audio_file(ffmpeg: FFmpegService, tmp_path: Path) -> Path:
    """Тестовая звуковая дорожка AAC."""
    target = tmp_path / "audio.m4a"
    result = ffmpeg.run(
        [
            "-f", "lavfi", "-i", "sine=frequency=440:duration=2",
            "-c:a", "aac", "-b:a", "128k",
            str(target),
        ],
        output_path=target,
    )
    if not result.success:
        pytest.skip("Не удалось создать тестовое аудио")
    return target


@pytest.fixture
def cover_file(ffmpeg: FFmpegService, tmp_path: Path) -> Path:
    """Картинка обложки — такая же, как приходит от видеосервиса."""
    target = tmp_path / "cover.jpg"
    result = ffmpeg.run(
        ["-f", "lavfi", "-i", "color=c=red:s=320x320", "-frames:v", "1", str(target)],
        output_path=target,
    )
    if not result.success:
        pytest.skip("Не удалось создать тестовую обложку")
    return target


class TestFFprobe:
    def test_probe_video(self, ffprobe: FFprobeService, video_file: Path):
        probe = ffprobe.probe(video_file)
        assert probe is not None
        assert probe.has_video
        assert not probe.has_audio
        assert probe.video is not None
        assert (probe.video.width, probe.video.height) == (1080, 1920)
        assert probe.orientation == "vertical"
        assert probe.duration == pytest.approx(2.0, abs=0.3)

    def test_probe_audio(self, ffprobe: FFprobeService, audio_file: Path):
        probe = ffprobe.probe(audio_file)
        assert probe is not None
        assert probe.has_audio
        assert probe.audio is not None
        assert probe.audio.codec == "aac"

    def test_probe_missing_file(self, ffprobe: FFprobeService, tmp_path: Path):
        assert ffprobe.probe(tmp_path / "нет.mp4") is None


class TestConverter:
    def test_scale_preserves_aspect(self, ffmpeg, ffprobe, video_file, tmp_path):
        output = tmp_path / "scaled.mp4"
        result = Converter(ffmpeg, ffprobe).scale_video(
            video_file, output, 540, 960, hardware="cpu"
        )

        assert result.success, result.error
        probe = ffprobe.probe(output)
        assert probe is not None and probe.video is not None
        assert (probe.video.width, probe.video.height) == (540, 960)

    def test_upscale_blocked_by_default(self, ffmpeg, ffprobe, video_file, tmp_path):
        result = Converter(ffmpeg, ffprobe).scale_video(
            video_file, tmp_path / "up.mp4", 2160, 3840, hardware="cpu"
        )
        assert not result.success
        assert "меньше запрошенного" in result.error

    def test_extract_audio_to_mp3(self, ffmpeg, ffprobe, tmp_path):
        source = tmp_path / "av.mp4"
        ffmpeg.run(
            [
                "-f", "lavfi", "-i", "testsrc2=size=320x240:rate=15:duration=2",
                "-f", "lavfi", "-i", "sine=frequency=440:duration=2",
                "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
                "-c:a", "aac", "-shortest", str(source),
            ],
            output_path=source,
        )

        output = tmp_path / "audio.mp3"
        result = Converter(ffmpeg, ffprobe).extract_audio(
            source, output, audio_format="mp3", bitrate="192"
        )

        assert result.success, result.error
        probe = ffprobe.probe(output)
        assert probe is not None
        assert probe.has_audio
        assert not probe.has_video

    @pytest.mark.parametrize(
        ("audio_format", "expected_codec"),
        [
            ("mp3", "mp3"),
            ("wav", "pcm_s16le"),
            ("flac", "flac"),
            ("m4a", "aac"),
            ("aac", "aac"),
            ("ogg", "vorbis"),
            ("opus", "opus"),
        ],
    )
    def test_supported_local_audio_formats(
        self, ffmpeg, ffprobe, audio_file, tmp_path, audio_format, expected_codec
    ):
        output = tmp_path / f"converted.{audio_format}"
        result = Converter(ffmpeg, ffprobe).extract_audio(
            audio_file, output, audio_format=audio_format, bitrate="128"
        )

        assert result.success, result.error
        probe = ffprobe.probe(output)
        assert probe is not None and probe.audio is not None
        assert probe.audio.codec == expected_codec
        assert not probe.has_video

    def test_extract_audio_rejects_video_without_audio(
        self, ffmpeg, ffprobe, video_file, tmp_path
    ):
        result = Converter(ffmpeg, ffprobe).extract_audio(
            video_file, tmp_path / "silent.mp3", audio_format="mp3"
        )
        assert not result.success
        assert "нет аудиодорожки" in result.error

    def test_bitrate_upgrade_warns(self, ffmpeg, ffprobe, audio_file, tmp_path):
        """Битрейт выше исходного не улучшает качество — приложение предупреждает."""
        result = Converter(ffmpeg, ffprobe).extract_audio(
            audio_file, tmp_path / "loud.mp3", audio_format="mp3", bitrate="320"
        )
        assert result.success
        assert "не улучшит качество" in result.warning

    def test_strip_audio(self, ffmpeg, ffprobe, video_file, audio_file, tmp_path):
        merged = tmp_path / "merged.mp4"
        # Склейку в приложении делает yt-dlp; здесь хватает самого FFmpeg.
        ffmpeg.run(
            ["-i", str(video_file), "-i", str(audio_file), "-c", "copy", str(merged)],
            output_path=merged,
        )

        output = tmp_path / "silent.mp4"
        result = Converter(ffmpeg, ffprobe).strip_audio(merged, output)

        assert result.success, result.error
        probe = ffprobe.probe(output)
        assert probe is not None
        assert probe.has_video and not probe.has_audio

    def test_embed_metadata(self, ffmpeg, ffprobe, audio_file, tmp_path):
        output = tmp_path / "tagged.m4a"
        tags = MediaTags(title="Тестовый трек", artist="Исполнитель", album="Альбом", date="2026")
        result = Converter(ffmpeg, ffprobe).embed_metadata(audio_file, output, tags)

        assert result.success, result.error
        probe = ffprobe.probe(output)
        assert probe is not None
        assert probe.tags.get("title") == "Тестовый трек"

    def test_embed_metadata_with_cover(self, ffmpeg, ffprobe, audio_file, cover_file, tmp_path):
        """Ключевое требование: обложка встаёт в звуковой файл вместе с тегами.

        Номер обложки считается среди видеопотоков **выхода**, а у
        звукового файла своего видеопотока нет. Жёсткая единица не
        совпадала ни с чем, `attached_pic` не ставился, мультиплексор MP4
        отвергал mjpeg целиком — и человек с двумя включёнными
        переключателями получал файл без обложки и без тегов. Заглушке это
        не видно: она принимает любые аргументы.
        """
        output = tmp_path / "с обложкой.m4a"
        tags = MediaTags(title="Тестовый трек", artist="Исполнитель")
        result = Converter(ffmpeg, ffprobe).embed_metadata(
            audio_file, output, tags, cover_path=cover_file
        )

        assert result.success, result.error
        probe = ffprobe.probe(output)
        assert probe is not None
        assert probe.tags.get("title") == "Тестовый трек"
        assert probe.has_audio

        # Спрашиваем FFprobe напрямую: наш разбор обложки намеренно не
        # показывает — внутри контейнера это не видеодорожка.
        said = subprocess.run(
            [str(ffprobe.path), "-v", "error", "-show_entries",
             "stream=codec_name:stream_disposition=attached_pic", "-of", "json", str(output)],
            capture_output=True, text=True,
        ).stdout
        streams = json.loads(said or "{}").get("streams", [])
        assert any(
            item.get("disposition", {}).get("attached_pic") for item in streams
        ), f"обложка не попала в файл или не помечена обложкой: {streams}"

    def test_a_container_that_refuses_the_cover_keeps_the_tags(
        self, ffmpeg, ffprobe, cover_file, tmp_path
    ):
        """Ключевое требование: WebM обложку не принимает — теги остаются.

        Повтор без обложки есть у извлечения звука, а у записи тегов не
        было: теги терялись вместе с картинкой, которую контейнер всё
        равно не взял бы.
        """
        source = tmp_path / "звук.webm"
        made = ffmpeg.run(
            ["-f", "lavfi", "-i", "sine=frequency=440:duration=2", "-c:a", "libopus",
             str(source)],
            output_path=source,
        )
        if not made.success:
            pytest.skip("Не удалось создать opus-источник")

        output = tmp_path / "с тегами.webm"
        result = Converter(ffmpeg, ffprobe).embed_metadata(
            source, output, MediaTags(title="Тестовый трек"), cover_path=cover_file
        )

        assert result.success, result.error
        probe = ffprobe.probe(output)
        assert probe is not None
        assert probe.tags.get("title") == "Тестовый трек"


    def test_embedded_subtitles_keep_their_language_in_mp4(
        self, ffmpeg, ffprobe, video_file, tmp_path
    ):
        """Ключевое требование: дорожки подписаны языком в обоих контейнерах.

        MP4 пишет язык тремя буквами и двухбуквенный код молча
        выбрасывает. Контейнер по умолчанию — mp4, и человек, включивший
        «встроить субтитры», получал файл, где обе дорожки безымянные:
        плеер показывал «Track 1» и «Track 2», отличить русские от
        английских было нечем. В MKV подписи были правильные — оттого и
        не замечали. Заглушке это не видно: она принимает любые аргументы.
        """
        subtitles = []
        for name, line in (("ролик.en.srt", "Hello"), ("ролик.ru.srt", "Привет")):
            path = tmp_path / name
            path.write_text(
                f"1\n00:00:00,000 --> 00:00:01,000\n{line}\n\n", encoding="utf-8"
            )
            subtitles.append(path)

        converter = Converter(ffmpeg, ffprobe)
        for target, expected in (("subbed.mp4", ["eng", "rus"]), ("subbed.mkv", ["en", "ru"])):
            output = tmp_path / target
            result = converter.embed_subtitles(video_file, subtitles, output)

            assert result.success, result.error
            probe = ffprobe.probe(output)
            assert probe is not None
            said = [track.language for track in probe.subtitles]
            assert said == expected, f"{target}: языки дорожек {said}"

    def test_burn_subtitles_accepts_filter_characters_in_the_path(
        self, ffmpeg, ffprobe, video_file, tmp_path
    ):
        subtitle = tmp_path / "O'Brien [полные], 1.srt"
        subtitle.write_text(
            "1\n00:00:00,000 --> 00:00:01,000\nТекст\n\n", encoding="utf-8"
        )
        output = tmp_path / "burned.mp4"

        result = Converter(ffmpeg, ffprobe).burn_subtitles(
            video_file, subtitle, output, hardware="cpu"
        )

        assert result.success, result.error
        assert output.is_file() and output.stat().st_size > 0

    def test_webm_can_receive_burned_subtitles_and_aac_audio(
        self, ffmpeg, ffprobe, tmp_path
    ):
        source = tmp_path / "source.mp4"
        made = ffmpeg.run([
            "-f", "lavfi", "-i", "testsrc2=size=160x90:rate=10:duration=1",
            "-f", "lavfi", "-i", "sine=frequency=440:duration=1",
            "-c:v", "libx264", "-preset", "ultrafast", "-c:a", "aac",
            "-shortest", str(source),
        ], output_path=source)
        assert made.success, made.stderr
        subtitle = tmp_path / "source.ru.srt"
        subtitle.write_text(
            "1\n00:00:00,000 --> 00:00:00,800\nТекст\n\n", encoding="utf-8"
        )
        output = tmp_path / "burned.webm"

        result = Converter(ffmpeg, ffprobe).burn_subtitles(
            source, subtitle, output, hardware="cpu"
        )

        assert result.success, result.error
        probe = ffprobe.probe(output)
        assert probe is not None and probe.video is not None and probe.audio is not None
        assert probe.video.codec == "vp9"
        assert probe.audio.codec == "opus"

    def test_webm_can_receive_an_embedded_text_track(self, ffmpeg, ffprobe, tmp_path):
        source = tmp_path / "source.webm"
        made = ffmpeg.run([
            "-f", "lavfi", "-i", "testsrc2=size=160x90:rate=10:duration=1",
            "-c:v", "libvpx-vp9", "-deadline", "realtime", str(source),
        ], output_path=source)
        assert made.success, made.stderr
        subtitle = tmp_path / "source.ru.srt"
        subtitle.write_text(
            "1\n00:00:00,000 --> 00:00:00,800\nТекст\n\n", encoding="utf-8"
        )
        output = tmp_path / "subbed.webm"

        result = Converter(ffmpeg, ffprobe).embed_subtitles(source, [subtitle], output)

        assert result.success, result.error
        probe = ffprobe.probe(output)
        assert probe is not None and len(probe.subtitles) == 1
        assert probe.subtitles[0].codec == "webvtt"


class TestCancellation:
    def test_cancel_stops_process(self, ffmpeg, tmp_path):
        import threading

        service = FFmpegService(ffmpeg.path)
        output = tmp_path / "long.mp4"

        timer = threading.Timer(1.0, service.cancel)
        timer.start()
        try:
            result = service.run(
                [
                    "-f", "lavfi", "-i", "testsrc2=size=1920x1080:rate=30:duration=120",
                    "-c:v", "libx264", "-preset", "veryslow", str(output),
                ],
                duration=120,
                output_path=output,
            )
        finally:
            timer.cancel()

        assert not result.success
        assert result.cancelled or service.cancelled


class TestHardwareDetection:
    def test_detect_returns_cpu_at_least(self, ffmpeg):
        detector = HardwareEncoderDetector(ffmpeg.path)
        encoders = detector.detect()

        assert encoders
        cpu = next(e for e in encoders if e.kind == "cpu")
        assert cpu.available

    def test_resolve_falls_back_to_cpu(self, ffmpeg):
        detector = HardwareEncoderDetector(ffmpeg.path)
        encoder, _ = detector.resolve("cpu", "h264")
        assert encoder == "libx264"

    def test_auto_returns_working_encoder(self, ffmpeg):
        detector = HardwareEncoderDetector(ffmpeg.path)
        encoder, warning = detector.resolve("auto", "h264")
        assert encoder
        assert warning == ""

    def test_version_readable(self, ffmpeg):
        assert ffmpeg.version()


class TestTheRoomKeepsChapters:
    """Главы фильма доезжают до участников комнаты.

    Лента перемотки берёт главы только из файла, а участники смотрят не
    исходник, а его перекладку или пережатие для комнаты. FFmpeg переносит
    главы сам, пока ему не сказали обратного: `-map_chapters -1` или
    `-map_metadata -1` в аргументах комнаты молча стёрли бы их у всех, и
    заглушка этого бы не заметила — она принимает любые аргументы.
    """

    CHAPTERS = ((0.0, "Вступление"), (1.0, "Погоня"), (2.0, ""))

    @pytest.fixture
    def film(self, ffmpeg: FFmpegService, tmp_path: Path) -> Path:
        """Три секунды с тремя главами; последняя без имени."""
        meta = tmp_path / "главы.txt"
        lines = [";FFMETADATA1"]
        for start, title in self.CHAPTERS:
            lines += ["[CHAPTER]", "TIMEBASE=1/1000",
                      f"START={int(start * 1000)}", f"END={int(start * 1000) + 1000}"]
            if title:
                lines.append(f"title={title}")
        meta.write_text("\n".join(lines) + "\n", encoding="utf-8")
        target = tmp_path / "фильм.mkv"
        result = ffmpeg.run(
            [
                "-f", "lavfi", "-i", "testsrc2=size=320x180:rate=25:duration=3",
                "-f", "lavfi", "-i", "sine=frequency=440:duration=3",
                "-i", str(meta),
                "-map", "0:v", "-map", "1:a", "-map_chapters", "2",
                "-c:v", "libx264", "-preset", "ultrafast", "-c:a", "aac",
                str(target),
            ],
            output_path=target,
        )
        if not result.success:
            pytest.skip(f"Не удалось создать фильм с главами: {result.stderr[:200]}")
        return target

    @staticmethod
    def chapters_of(ffprobe: FFprobeService, path: Path) -> list[tuple[float, str]]:
        done = subprocess.run(
            [str(ffprobe.path), "-v", "error", "-show_chapters", "-of", "json", str(path)],
            capture_output=True, text=True, encoding="utf-8", check=True,
        )
        return [
            (round(float(chapter["start_time"]), 2), chapter.get("tags", {}).get("title", ""))
            for chapter in json.loads(done.stdout)["chapters"]
        ]

    @pytest.mark.parametrize("encode", [False, True], ids=["перекладка", "пережатие"])
    def test_chapters_survive_the_room(self, ffmpeg, ffprobe, film, tmp_path, encode):
        """Ключевое требование: у ролика комнаты те же главы, что у фильма."""
        assert self.chapters_of(ffprobe, film) == list(self.CHAPTERS), "фильм собран без глав"
        output = tmp_path / "комната.mp4"
        if encode:
            arguments = room_encode_arguments(
                film, output, audio_map="0:a:0", subtitle_map=None, width=320,
                height=180, video_kbps=500, audio_kbps=96, hdr=False,
                encoder="libx264",
            )
        else:
            arguments = room_remux_arguments(
                film, output, audio_map="0:a:0", subtitle_map=None, copy_audio=True
            )

        result = ffmpeg.run(arguments, output_path=output)

        assert result.success, result.error
        assert self.chapters_of(ffprobe, output) == list(self.CHAPTERS)
