"""Отказ аппаратного кодировщика лечится повтором на процессоре — везде одинаково."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any

from mediadl.media.converter import Converter
from mediadl.media.ffmpeg_service import FFmpegResult
from mediadl.media.hardware_encoder import HardwareEncoderDetector


class FailingHardwareFFmpeg:
    available = True
    path = Path("ffmpeg.exe")

    def __init__(self) -> None:
        self.calls: list[list[str]] = []

    def run(self, args: list[str], **kwargs: Any) -> FFmpegResult:
        self.calls.append(list(args))
        output = kwargs["output_path"]
        if "h264_nvenc" in args:
            return FFmpegResult(False, None, stderr="nvenc refused", returncode=1)
        output.write_bytes(b"ok")
        return FFmpegResult(True, output)


class Detector:
    def resolve(self, hardware: str, codec: str) -> tuple[str, str]:
        return ("libx264", "") if hardware == "cpu" else ("h264_nvenc", "")

    quality_args = staticmethod(HardwareEncoderDetector.quality_args)
    is_software = staticmethod(HardwareEncoderDetector.is_software)


class Probe:
    available = True

    def __init__(self) -> None:
        self.calls = 0

    def probe(self, path: Path) -> Any:
        self.calls += 1
        return SimpleNamespace(duration=10.0, has_audio=True, video=None, audio=None)


def test_burning_subtitles_retries_on_the_cpu(tmp_path):
    """Ключевое требование: субтитры не пропадают из-за отказа NVENC.

    Масштабирование повторяло на процессоре, наложение субтитров — нет:
    тот же отказ превращался в «Субтитры не наложены».
    """
    source, subs = tmp_path / "clip.mp4", tmp_path / "clip.srt"
    source.write_bytes(b"v")
    subs.write_text("1\n", encoding="utf-8")
    ffmpeg, probe = FailingHardwareFFmpeg(), Probe()
    converter = Converter(ffmpeg, probe, Detector())  # type: ignore[arg-type]

    result = converter.burn_subtitles(source, subs, tmp_path / "out.mp4")

    assert result.success
    assert len(ffmpeg.calls) == 2
    assert "libx264" in ffmpeg.calls[1]
    assert probe.calls == 1, "повтор спросил FFprobe о том же файле второй раз"


def test_subtitle_filter_escapes_windows_and_filter_characters(tmp_path):
    source = tmp_path / "clip.mp4"
    subtitles = tmp_path / "O'Brien [полные], 1.srt"
    source.write_bytes(b"v")
    subtitles.write_text("1\n", encoding="utf-8")
    ffmpeg, probe = FailingHardwareFFmpeg(), Probe()
    converter = Converter(ffmpeg, probe, Detector())  # type: ignore[arg-type]

    assert converter.burn_subtitles(source, subtitles, tmp_path / "out.mp4").success

    filter_value = ffmpeg.calls[-1][ffmpeg.calls[-1].index("-vf") + 1]
    for escaped in (r"\'", r"\[", r"\]", r"\,"):
        assert escaped in filter_value


def test_webm_burn_uses_compatible_video_and_audio_codecs(tmp_path):
    source, subtitles = tmp_path / "clip.mp4", tmp_path / "clip.srt"
    source.write_bytes(b"v")
    subtitles.write_text("1\n", encoding="utf-8")
    ffmpeg = FailingHardwareFFmpeg()

    class AacProbe:
        def probe(self, _path):
            return SimpleNamespace(
                duration=10.0,
                has_audio=True,
                audio=SimpleNamespace(codec="aac"),
            )

    converter = Converter(ffmpeg, AacProbe(), Detector())  # type: ignore[arg-type]
    result = converter.burn_subtitles(source, subtitles, tmp_path / "out.webm")

    assert result.success
    args = ffmpeg.calls[-1]
    assert args[args.index("-c:v") + 1] == "libvpx-vp9"
    assert args[args.index("-c:a") + 1] == "libopus"


def test_software_encoder_is_decided_in_one_place():
    assert HardwareEncoderDetector.is_software("libx264")
    assert HardwareEncoderDetector.is_software("libx265")
    assert not HardwareEncoderDetector.is_software("h264_nvenc")
    source = (Path(__file__).resolve().parents[2] / "src" / "mediadl" / "media" / "converter.py")
    assert 'startswith("libx26")' not in source.read_text(encoding="utf-8")
