"""Команда FFmpeg для комнаты собирается в media/converter — с кодировщиком по настройке."""

from __future__ import annotations

from pathlib import Path
from typing import Any, ClassVar

from mediadl.media.converter import room_encode_arguments, room_remux_arguments
from mediadl.media.hardware_encoder import HardwareEncoderDetector

SOURCE = Path(__file__).resolve().parents[2] / "src" / "mediadl"


class TestArguments:
    def test_software_encoding_targets_the_bitrate_without_limiting_threads(self):
        args = room_encode_arguments(
            Path("in.mkv"), Path("out.mp4"), audio_map="0:a:0?", subtitle_map="0:s:1?",
            width=1280, height=720, video_kbps=1500, audio_kbps=128, hdr=False,
            encoder="libx264",
        )

        assert args[args.index("-c:v") + 1] == "libx264"
        assert "-threads" not in args
        assert args[args.index("-b:v") + 1] == "1500k"
        assert args[args.index("-maxrate") + 1] == "1875k"
        assert args[args.index("-bufsize") + 1] == "3000k"
        assert "mov_text" in args and "+faststart" in args and "yuv420p" in args

    def test_hardware_encoding_keeps_the_same_bitrate_contract(self):
        """Ключевое требование: NVENC получает тот же средний, пик и буфер, что и процессор."""
        nvenc = HardwareEncoderDetector.bitrate_args("h264_nvenc", 1000)
        cpu = HardwareEncoderDetector.bitrate_args("libx264", 1000)

        for flag in ("-b:v", "-maxrate", "-bufsize"):
            assert nvenc[nvenc.index(flag) + 1] == cpu[cpu.index(flag) + 1]
        assert "-rc" in nvenc and "veryfast" not in nvenc
        args = room_encode_arguments(
            Path("in.mkv"), Path("out.mp4"), audio_map="0:a:0?", subtitle_map=None,
            width=854, height=480, video_kbps=800, audio_kbps=96, hdr=True,
            encoder="h264_nvenc",
        )
        assert "-threads" not in args
        assert "tonemap" in args[args.index("-vf") + 1]

    def test_remux_copies_video_and_fixes_the_sound_only_when_needed(self):
        kept = room_remux_arguments(Path("a"), Path("b"), audio_map="0:a:0?", subtitle_map=None, copy_audio=True)
        fixed = room_remux_arguments(Path("a"), Path("b"), audio_map="0:a:0?", subtitle_map="0:s:0?", copy_audio=False)

        assert kept[kept.index("-c:v") + 1] == "copy" and kept[kept.index("-c:a") + 1] == "copy"
        assert fixed[fixed.index("-c:a") + 1] == "aac" and "mov_text" in fixed


def test_the_preparation_does_not_write_ffmpeg_arguments_itself():
    """Ключевое требование: в watch/ нет своих аргументов FFmpeg (таблица слоёв)."""
    preparation = (SOURCE / "watch" / "personal_video.py").read_text(encoding="utf-8")

    for literal in ('"-movflags"', '"libx264"', '"-pix_fmt"', '"-maxrate"', "TONEMAP ="):
        assert literal not in preparation, literal
    assert "room_encode_arguments(" in preparation
    assert "room_remux_arguments(" in preparation


class TestTheWorkerFallsBackToTheCpu:
    def test_a_hardware_refusal_is_retried_on_the_cpu(self, tmp_path):
        """Ключевое требование: отказ NVENC на этом файле не срывает подготовку."""
        from PySide6.QtCore import QCoreApplication

        from mediadl.media.ffmpeg_service import FFmpegResult
        from tests.unit.test_personal_video_worker import RecordingProbe, worker_for

        QCoreApplication.instance() or QCoreApplication([])
        source = tmp_path / "movie.mkv"
        source.write_bytes(b"video")
        worker = worker_for(source, ceiling=50_000_000)
        worker.hardware = "nvenc"
        worker.ffprobe = RecordingProbe(duration=60.0, codec="hevc")  # type: ignore[assignment]

        class Detector:
            def resolve(self, hardware: str, codec: str) -> tuple[str, str]:
                return ("libx264", "") if hardware == "cpu" else ("h264_nvenc", "")

            is_software = staticmethod(HardwareEncoderDetector.is_software)

        class FFmpeg:
            available = True
            calls: ClassVar[list[list[str]]] = []

            def request_cancel(self) -> None:
                pass

            def run(self, args: list[str], **kwargs: Any) -> FFmpegResult:
                self.calls.append(list(args))
                if "h264_nvenc" in args:
                    return FFmpegResult(False, None, stderr="nvenc refused", returncode=1)
                kwargs["output_path"].write_bytes(b"encoded")
                return FFmpegResult(True, kwargs["output_path"])

        worker.detector = Detector()  # type: ignore[assignment]
        worker.ffmpeg = FFmpeg()  # type: ignore[assignment]
        outcomes: list[tuple[str, bool]] = []
        worker.signals.finished.connect(lambda path, temporary: outcomes.append((path, temporary)))

        worker.run()

        assert [call[call.index("-c:v") + 1] for call in FFmpeg.calls] == ["h264_nvenc", "libx264"]
        assert outcomes and outcomes[0][1] is True
