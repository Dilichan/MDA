"""Render real subtitle geometry on the checked-in room sample.

The video scene is never generated. Tiny SRT/ASS/SSA/VTT scripts are fixtures;
subtitle pixels are measured against the same decoded frame without subtitles.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from mediadl.media.converter import Converter, room_encode_arguments, room_remux_arguments
from mediadl.media.ffmpeg_service import FFmpegService
from mediadl.media.ffprobe_service import FFprobeService
from mediadl.utils import processes

pytestmark = pytest.mark.ffmpeg
SAMPLE = Path(__file__).resolve().parents[1] / "media/mda_room_sample.mp4"

ASS = """[Script Info]
ScriptType: v4.00+
PlayResX: 960
PlayResY: 720
WrapStyle: 2
ScaledBorderAndShadow: yes
[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Pin,DejaVu Sans,48,&H00FFFFFF,&H00FFFFFF,&H00000000,&H00000000,0,0,0,0,100,100,0,0,1,2,0,7,24,24,24,1
[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
Dialogue: 0,0:00:00.20,0:00:01.80,Pin,,0,0,0,,{\\pos(96,120)}FIRST LINE\\NSECOND LINE
"""
SSA = """[Script Info]
ScriptType: v4.00
PlayResX: 960
PlayResY: 720
[V4 Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, TertiaryColour, BackColour, Bold, Italic, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, AlphaLevel, Encoding
Style: Pin,DejaVu Sans,48,16777215,16777215,0,0,0,0,1,2,0,5,24,24,24,0,1
[Events]
Format: Marked, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
Dialogue: Marked=0,0:00:00.20,0:00:01.80,Pin,,0,0,0,,{\\pos(96,120)}FIRST LINE\\NSECOND LINE
"""
TEXT = {
    "srt": "1\n00:00:00,200 --> 00:00:01,800\nFIRST LINE\nSECOND LINE\n",
    "vtt": "WEBVTT\n\n00:00:00.200 --> 00:00:01.800\nFIRST LINE\nSECOND LINE\n",
    "ass": ASS,
    "ssa": SSA,
}


@pytest.fixture(scope="module")
def tools():
    ffmpeg, ffprobe = FFmpegService(), FFprobeService()
    if not ffmpeg.available or not ffprobe.available:
        pytest.skip("FFmpeg and FFprobe are required for real subtitle rendering")
    return ffmpeg, ffprobe


@pytest.fixture(scope="module")
def sample_clip(tools, tmp_path_factory):
    ffmpeg, _ffprobe = tools
    target = tmp_path_factory.mktemp("subtitle-scene") / "clip.mp4"
    result = ffmpeg.run([
        "-i", str(SAMPLE), "-t", "2", "-map", "0:v:0", "-map", "0:a:0?",
        "-c:v", "libx264", "-preset", "ultrafast", "-crf", "10",
        "-pix_fmt", "yuv420p", "-c:a", "aac", str(target),
    ], output_path=target)
    assert result.success, result.stderr
    return target


def render(ffmpeg, source, *, subtitle=None):
    args = [str(ffmpeg.path), "-nostdin", "-v", "error", "-threads", "1",
            "-filter_threads", "1", "-i", str(source)]
    if subtitle is not None:
        escaped = subtitle.as_posix().replace(":", r"\:").replace("'", r"'\\\''")
        args += ["-vf", f"subtitles=filename='{escaped}'"]
    args += ["-ss", "1", "-frames:v", "1", "-an", "-sn", "-f", "rawvideo",
             "-pix_fmt", "rgb24", "pipe:1"]
    done = subprocess.run(args, capture_output=True, timeout=25, **processes.quiet_kwargs())
    assert done.returncode == 0, done.stderr.decode("utf-8", errors="replace")[-3000:]
    return done.stdout


def geometry(frame, base, width, height):
    assert len(frame) == len(base) == width * height * 3
    x_min, y_min, x_max, y_max, count = width, height, -1, -1, 0
    rows = set()
    for pixel in range(width * height):
        start = pixel * 3
        if max(abs(frame[start + channel] - base[start + channel]) for channel in range(3)) < 25:
            continue
        x, y = pixel % width, pixel // width
        x_min, y_min, x_max, y_max = min(x_min, x), min(y_min, y), max(x_max, x), max(y_max, y)
        rows.add(y)
        count += 1
    assert count > 20, "subtitle render produced no measurable glyph pixels"
    bands = sum(y - 1 not in rows for y in rows)
    return {"bbox": [x_min / width, y_min / height, (x_max + 1) / width, (y_max + 1) / height],
            "pixels": count, "line_bands": bands, "size": [width, height]}


def soft_geometry(ffmpeg, ffprobe, source, subtitle):
    probe = ffprobe.probe(source)
    assert probe and probe.video
    return geometry(render(ffmpeg, source, subtitle=subtitle), render(ffmpeg, source),
                    probe.video.width, probe.video.height)


@pytest.mark.parametrize("extension", ["srt", "ass", "ssa", "vtt"])
def test_subtitle_geometry_survives_mkv_embedding_and_burn_and_reports_mp4_boundary(
    tools, sample_clip, tmp_path, extension, record_property,
):
    ffmpeg, ffprobe = tools
    subtitle = tmp_path / ("fixture." + extension)
    subtitle.write_text(TEXT[extension], encoding="utf-8")
    converter = Converter(ffmpeg, ffprobe)
    reference = soft_geometry(ffmpeg, ffprobe, sample_clip, subtitle)
    assert reference["line_bands"] >= 2
    embedded = tmp_path / "embedded.mkv"
    outcome = converter.embed_subtitles(sample_clip, [subtitle], embedded)
    assert outcome.success, outcome.error
    embedded_geometry = soft_geometry(ffmpeg, ffprobe, embedded, embedded)
    burned = tmp_path / "burned.mp4"
    outcome = converter.burn_subtitles(sample_clip, subtitle, burned, hardware="cpu", quality=0)
    assert outcome.success, outcome.error
    base_probe = ffprobe.probe(sample_clip)
    assert base_probe and base_probe.video
    burned_geometry = geometry(render(ffmpeg, burned), render(ffmpeg, sample_clip),
                               base_probe.video.width, base_probe.video.height)

    # A native subtitle carrier for the actual room argument builders. ASS/SSA
    # extradata remains native here; no prior SRT conversion hides layout loss.
    carrier = tmp_path / "native.mkv"
    result = ffmpeg.run([
        "-i", str(sample_clip), "-i", str(subtitle), "-map", "0", "-map", "1:0",
        "-c", "copy", str(carrier),
    ], output_path=carrier)
    assert result.success, result.stderr
    room = {}
    for encode in (False, True):
        output = tmp_path / ("encoded.mp4" if encode else "remuxed.mp4")
        if encode:
            args = room_encode_arguments(
                carrier, output, audio_map="0:a:0?", subtitle_map="0:s:0?",
                width=320, height=240, video_kbps=400, audio_kbps=96,
                hdr=False, encoder="libx264",
            )
        else:
            args = room_remux_arguments(
                carrier, output, audio_map="0:a:0?", subtitle_map="0:s:0?", copy_audio=True,
            )
        result = ffmpeg.run(args, output_path=output)
        assert result.success, result.stderr
        row = soft_geometry(ffmpeg, ffprobe, output, output)
        row["max_bbox_delta"] = max(abs(a - b) for a, b in zip(row["bbox"], reference["bbox"], strict=True))
        room["encode" if encode else "remux"] = row

    evidence = {"format": extension, "reference": reference, "embedded_mkv": embedded_geometry,
                "burned": burned_geometry, "room_mp4": room}
    record_property("subtitle_geometry", json.dumps(evidence))
    assert max(abs(a - b) for a, b in zip(burned_geometry["bbox"], reference["bbox"], strict=True)) < .025, evidence
    # MKV natively supports ASS/SSA positioning, script resolution and styles.
    # Silent conversion to SRT is a product regression, not an MP4 limitation.
    assert max(abs(a - b) for a, b in zip(embedded_geometry["bbox"], reference["bbox"], strict=True)) < .025, evidence
    assert embedded_geometry["line_bands"] == reference["line_bands"], evidence
