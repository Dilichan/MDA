"""Локальная конвертация: модель, параметры и безопасная отмена."""

from __future__ import annotations

import os
import time
from pathlib import Path

from mediadl.core.conversion import ConversionStatus, ConversionTask
from mediadl.media.conversion_worker import ConversionWorker
from mediadl.media.converter import Converter, ConvertResult
from mediadl.media.ffmpeg_service import FFmpegResult
from mediadl.media.ffprobe_service import ProbeResult, StreamInfo
from mediadl.ui.controllers.converter_controller import BITRATES, FORMAT_OPTIONS


class _UnusedFfmpeg:
    path = None

    def run(self, *args, **kwargs):
        raise AssertionError("FFmpeg не должен запускаться")


class _ProbeWithoutAudio:
    def probe(self, path: Path) -> ProbeResult:
        return ProbeResult(path=path)


class _TrackDurations:
    def __init__(self, video: float, audio: float) -> None:
        self.video = video
        self.audio = audio

    def probe(self, path: Path) -> ProbeResult:
        duration = self.audio if path.name.startswith("audio") else self.video
        return ProbeResult(path=path, duration=duration)


class _RecordingFfmpeg:
    path = None

    def __init__(self) -> None:
        self.arguments: list[str] = []
        self.duration = 0.0

    def run(self, arguments, *, duration=0.0, output_path=None, **_kwargs):
        self.arguments = list(arguments)
        self.duration = duration
        if output_path is not None:
            output_path.touch()
        return FFmpegResult(True, output_path)


def test_conversion_task_defaults_to_idle():
    task = ConversionTask()
    assert task.status == ConversionStatus.IDLE
    assert task.id


def test_every_lossy_format_has_bitrate_choices():
    formats = {value for value, _label in FORMAT_OPTIONS}
    assert set(BITRATES) == {"mp3", "m4a", "aac", "ogg", "opus"}
    assert set(BITRATES) < formats
    assert {"wav", "flac"}.isdisjoint(BITRATES)


def test_extract_audio_rejects_unknown_format(tmp_path: Path):
    source = tmp_path / "source.bin"
    source.touch()
    converter = Converter(_UnusedFfmpeg())  # type: ignore[arg-type]
    result = converter.extract_audio(source, tmp_path / "out.xyz", audio_format="xyz")
    assert not result.success
    assert "не поддерживается" in result.error


def test_extract_audio_reports_missing_audio_stream(tmp_path: Path):
    source = tmp_path / "silent.mp4"
    source.touch()
    converter = Converter(  # type: ignore[arg-type]
        _UnusedFfmpeg(), _ProbeWithoutAudio()  # type: ignore[arg-type]
    )
    result = converter.extract_audio(source, tmp_path / "out.mp3")
    assert not result.success
    assert "нет аудиодорожки" in result.error


def _looped_inputs(arguments: list[str]) -> list[str]:
    """Пути входов, помеченных повтором: ``-stream_loop -1 -i <путь>``.

    Флаг относится к тому входу, что идёт за ним, поэтому проверять
    надо пару: одно лишь слово в списке не говорит, кто из двоих крутится.
    """
    return [
        arguments[position + 3]
        for position, item in enumerate(arguments)
        if item == "-stream_loop" and arguments[position + 2 : position + 3] == ["-i"]
    ]


def test_long_audio_loops_video_and_defines_the_result_duration(tmp_path: Path):
    """Короткая петля Coub повторяется без пережатия до конца музыки."""
    video = tmp_path / "video.mp4"
    audio = tmp_path / "audio.mp3"
    video.touch()
    audio.touch()
    ffmpeg = _RecordingFfmpeg()
    converter = Converter(  # type: ignore[arg-type]
        ffmpeg, _TrackDurations(video=10.0, audio=60.0)  # type: ignore[arg-type]
    )

    result = converter.merge_to_longest_track(video, audio, tmp_path / "result.mp4")

    assert result.success
    assert _looped_inputs(ffmpeg.arguments) == [str(video)]
    assert "-shortest" in ffmpeg.arguments
    assert ffmpeg.arguments[ffmpeg.arguments.index("-c") + 1] == "copy"
    assert ffmpeg.duration == 60.0


def test_long_video_loops_the_music_to_its_own_length(tmp_path: Path):
    """Ключевое требование: видео длиннее — музыка играет по кругу.

    Прежде ``-shortest`` обрезал ролик по короткой музыке, и от
    минутного видео оставалось десять секунд.
    """
    video = tmp_path / "video.mp4"
    audio = tmp_path / "audio.mp3"
    video.touch()
    audio.touch()
    ffmpeg = _RecordingFfmpeg()
    converter = Converter(  # type: ignore[arg-type]
        ffmpeg, _TrackDurations(video=60.0, audio=10.0)  # type: ignore[arg-type]
    )

    result = converter.merge_to_longest_track(video, audio, tmp_path / "result.mp4")

    assert result.success
    assert _looped_inputs(ffmpeg.arguments) == [str(audio)]
    assert "-shortest" in ffmpeg.arguments
    assert ffmpeg.arguments[ffmpeg.arguments.index("-c") + 1] == "copy"
    assert ffmpeg.duration == 60.0


def test_tracks_of_one_length_are_merged_without_a_loop(tmp_path: Path):
    """Равные дорожки склеиваются как есть: крутить нечего."""
    video = tmp_path / "video.mp4"
    audio = tmp_path / "audio.mp3"
    video.touch()
    audio.touch()
    ffmpeg = _RecordingFfmpeg()
    converter = Converter(  # type: ignore[arg-type]
        ffmpeg, _TrackDurations(video=30.0, audio=30.0)  # type: ignore[arg-type]
    )

    result = converter.merge_to_longest_track(video, audio, tmp_path / "result.mp4")

    assert result.success
    assert _looped_inputs(ffmpeg.arguments) == []
    assert ffmpeg.duration == 30.0


def test_unknown_durations_repeat_the_video_loop(tmp_path: Path):
    """Без длительностей крутится видео: у Coub петля короче музыки.

    Крутить оба входа нельзя никогда: бесконечному результату
    негде остановиться.
    """
    video = tmp_path / "video.mp4"
    audio = tmp_path / "audio.mp3"
    video.touch()
    audio.touch()
    ffmpeg = _RecordingFfmpeg()
    converter = Converter(  # type: ignore[arg-type]
        ffmpeg, _TrackDurations(video=0.0, audio=0.0)  # type: ignore[arg-type]
    )

    result = converter.merge_to_longest_track(video, audio, tmp_path / "result.mp4")

    assert result.success
    assert _looped_inputs(ffmpeg.arguments) == [str(video)]
    assert "-shortest" in ffmpeg.arguments


def test_webm_container_conversion_uses_vp9_opus_and_keeps_bitrates(tmp_path: Path):
    """H.264/MP3 после промежуточного MKV нельзя копировать в WebM."""
    source = tmp_path / "coub.mkv"
    source.write_bytes(b"media")
    ffmpeg = _RecordingFfmpeg()
    probe = ProbeResult(
        path=source,
        duration=60.0,
        streams=[
            StreamInfo(kind="video", codec="h264", bitrate=750_000),
            StreamInfo(kind="audio", codec="mp3", bitrate=128_000),
        ],
    )

    class FixedProbe:
        def probe(self, _path: Path) -> ProbeResult:
            return probe

    converter = Converter(ffmpeg, FixedProbe())  # type: ignore[arg-type]
    result = converter.fit_container(source, tmp_path / "coub.webm")

    assert result.success
    args = ffmpeg.arguments
    assert args[args.index("-c:v") + 1] == "libvpx-vp9"
    assert args[args.index("-b:v") + 1] == "750000"
    assert args[args.index("-c:a") + 1] == "libopus"
    assert args[args.index("-b:a") + 1] == "128000"


def test_cancelled_worker_removes_partial_file(tmp_path: Path, monkeypatch):
    source = tmp_path / "source.mp4"
    source.touch()
    output = tmp_path / "result.mp3"
    task = ConversionTask(
        source_path=str(source),
        output_path=str(output),
        output_format="mp3",
        status=ConversionStatus.RUNNING,
    )

    class _CancelledConverter:
        def __init__(self, *args, **kwargs) -> None:
            pass

        def extract_audio(self, _source: Path, partial: Path, **kwargs) -> ConvertResult:
            partial.write_bytes(b"partial")
            return ConvertResult(False, cancelled=True)

    monkeypatch.setattr(
        "mediadl.media.conversion_worker.Converter", _CancelledConverter
    )
    worker = ConversionWorker(task, None, None)
    cancelled: list[str] = []
    worker.signals.cancelled.connect(cancelled.append)
    worker.run()

    assert cancelled == [task.id]
    assert not output.exists()
    assert not list(tmp_path.glob("*.part.mp3"))


def test_stale_partial_from_a_killed_run_is_swept(tmp_path: Path, monkeypatch):
    """Часть от конвертации, снятой вместе с приложением, не живёт в папке вечно.

    Приложение заглядывает в каталог пользователя только по его просьбе,
    поэтому убрать хвост можно лишь при следующей конвертации туда же.
    """
    source = tmp_path / "source.mp4"
    source.touch()
    output = tmp_path / "result.mp3"
    # Часть прежней версии: название, номер задачи, «.part», расширение.
    stale = tmp_path / ".Старая.0123456789ab.part.mp3"
    stale.write_bytes(b"junk")
    # Час выдержки: свежую часть мог писать второй запущенный экземпляр.
    old = time.time() - 7200
    os.utime(stale, (old, old))
    task = ConversionTask(
        source_path=str(source),
        output_path=str(output),
        output_format="mp3",
        status=ConversionStatus.RUNNING,
    )

    class _OkConverter:
        def __init__(self, *args, **kwargs) -> None:
            pass

        def extract_audio(self, _source: Path, partial: Path, **kwargs) -> ConvertResult:
            partial.write_bytes(b"audio")
            return ConvertResult(True)

    monkeypatch.setattr("mediadl.media.conversion_worker.Converter", _OkConverter)

    worker = ConversionWorker(task, None, None)
    worker.run()

    assert not stale.exists()
    assert output.exists()


def test_a_full_disk_is_named_as_such(tmp_path: Path, monkeypatch):
    """Ключевое требование: конвертер на полном диске говорит «освободите место».

    «Во что превратить отказ FFmpeg» решалось в двух воркерах: загрузка
    узнавала «нет места», локальная конвертация — нет, и на заполненном
    диске советовала выключить аппаратное ускорение.
    """
    source = tmp_path / "source.mp4"
    source.touch()
    task = ConversionTask(
        source_path=str(source),
        output_path=str(tmp_path / "result.mp3"),
        output_format="mp3",
        status=ConversionStatus.RUNNING,
    )

    class _FullDisk:
        def __init__(self, *args, **kwargs) -> None:
            pass

        def extract_audio(self, _source: Path, _partial: Path, **kwargs) -> ConvertResult:
            return ConvertResult(False, error="av_interleaved_write_frame(): No space left on device")

    monkeypatch.setattr("mediadl.media.conversion_worker.Converter", _FullDisk)
    worker = ConversionWorker(task, None, None)
    failed: list[dict] = []
    worker.signals.failed.connect(lambda _id, payload: failed.append(payload))

    worker.run()

    assert failed and failed[-1]["code"] == "no_space"


def test_partial_fits_wherever_the_result_fits(tmp_path: Path, monkeypatch):
    """Ключевое требование: временный файл конвертации не длиннее результата.

    Часть называлась `.{название}.{задача}.part.mp3` — на два десятка знаков
    длиннее результата. У длинного названия в папке по умолчанию путь части
    выходил за предел Windows, и конвертация падала, хотя результат влез бы.
    """
    seen: list[Path] = []

    class Recording:
        def __init__(self, *args, **kwargs) -> None:
            pass

        def extract_audio(self, _source: Path, partial: Path, **kwargs) -> ConvertResult:
            seen.append(partial)
            partial.write_bytes(b"audio")
            return ConvertResult(True)

    monkeypatch.setattr("mediadl.media.conversion_worker.Converter", Recording)
    source = tmp_path / "source.mp4"
    source.touch()
    output = tmp_path / ("𝐀" * 40 + ".mp3")
    task = ConversionTask(source_path=str(source), output_path=str(output))

    ConversionWorker(task, None, None).run()

    def units(path: Path) -> int:
        return len(str(path).encode("utf-16-le")) // 2

    assert seen and units(seen[0]) <= units(output), f"часть длиннее результата: {seen[0].name}"
    assert output.read_bytes() == b"audio"


def test_output_name_fits_the_windows_path_limit(settings, tmp_path: Path):
    """Имя результата меряется папкой: длинное название укорачивается под предел пути."""
    from types import SimpleNamespace

    from PySide6.QtCore import QCoreApplication

    from mediadl.ui.controllers.converter_controller import ConverterController
    from mediadl.utils.filename import MAX_PATH_UTF16, NAME_GROWTH_UTF16

    QCoreApplication.instance() or QCoreApplication([])
    controller = ConverterController(settings, SimpleNamespace(ffprobe_path=None, ffmpeg_path=None))
    folder = tmp_path / "Музыка"
    controller.setOutputDirectory(str(folder))
    controller.setOutputStem("𝐀" * 100)

    path = controller.outputPath

    assert len(path.encode("utf-16-le")) // 2 <= MAX_PATH_UTF16 - NAME_GROWTH_UTF16 + len(".mp3")


def test_result_does_not_overwrite_a_file_that_appeared_meanwhile(tmp_path: Path, monkeypatch):
    """Ключевое требование: готовый звук не затирает файл, появившийся за время конвертации.

    Имя свободно на старте, но конвертация идёт минутами — за это время под
    тем же именем могла лечь загрузка. `replace` молча затирал её.
    """
    source = tmp_path / "source.mp4"
    source.touch()
    output = tmp_path / "Лекция.mp3"
    finished: list[str] = []

    class Occupying:
        def __init__(self, *args, **kwargs) -> None:
            pass

        def extract_audio(self, _source: Path, partial: Path, **kwargs) -> ConvertResult:
            partial.write_bytes(b"converted")
            output.write_bytes(b"someone else")   # имя заняли, пока шла конвертация
            return ConvertResult(True)

    monkeypatch.setattr("mediadl.media.conversion_worker.Converter", Occupying)
    task = ConversionTask(source_path=str(source), output_path=str(output))
    worker = ConversionWorker(task, None, None)
    worker.signals.finished.connect(lambda _id, path, _warning: finished.append(path))

    worker.run()

    assert output.read_bytes() == b"someone else", "конвертация затёрла чужой файл"
    assert finished and Path(finished[0]).read_bytes() == b"converted"
    assert Path(finished[0]).name == "Лекция (1).mp3"

