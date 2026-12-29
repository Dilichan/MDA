"""Фоновая подготовка личного видео: отмена, ресурсы и ошибки FFmpeg."""

from __future__ import annotations

import gc
import os
import shutil
import threading
import time
import weakref
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from PySide6.QtCore import QCoreApplication, QThreadPool

from mediadl.media.ffmpeg_service import FFmpegResult, FFmpegService
from mediadl.media.ffprobe_service import ProbeResult, StreamInfo
from mediadl.watch.personal_video import _PrepareWorker


@pytest.fixture(autouse=True)
def application():
    """Сигналы worker создаются и живут в Qt event thread."""
    instance = QCoreApplication.instance() or QCoreApplication([])
    yield instance


def probe_for(path: Path) -> ProbeResult:
    return ProbeResult(
        path=path,
        duration=10.0,
        size=path.stat().st_size,
        streams=[
            StreamInfo(
                kind="video",
                codec="h264",
                width=1920,
                height=1080,
                fps=30.0,
                bitrate=4_500_000,
                pixel_format="yuv420p",
            ),
            StreamInfo(kind="audio", codec="aac", channels=2),
        ],
    )


class ImmediateProbe:
    available = True

    def probe(self, path: Path, *, stop: threading.Event) -> ProbeResult | None:
        assert isinstance(stop, threading.Event)
        return None if stop.is_set() else probe_for(path)


class RecordingProbe:
    available = True

    def __init__(
        self,
        *,
        duration: float,
        width: int = 1920,
        height: int = 1080,
        fps: float | None = 30.0,
        codec: str = "h264",
        pixel_format: str = "yuv420p",
        audio_codec: str = "aac",
        audio_channels: int | None = 2,
        audio_count: int = 1,
        subtitle_codec: str = "",
        hdr: bool = False,
    ) -> None:
        self.duration = duration
        self.width = width
        self.height = height
        self.fps = fps
        self.codec = codec
        self.pixel_format = pixel_format
        self.audio_codec = audio_codec
        self.audio_channels = audio_channels
        # Сколько звуковых дорожек в файле: у серии их бывает четыре —
        # оригинал, два дубляжа и авторский перевод.
        self.audio_count = audio_count
        self.subtitle_codec = subtitle_codec
        self.hdr = hdr
        self.calls: list[Path] = []

    def probe(self, path: Path, *, stop: threading.Event) -> ProbeResult | None:
        assert isinstance(stop, threading.Event)
        if stop.is_set():
            return None
        self.calls.append(path)
        result = probe_for(path)
        return ProbeResult(
            path=result.path,
            duration=self.duration,
            size=result.size,
            streams=[
                StreamInfo(
                    kind="video",
                    codec=self.codec,
                    width=self.width,
                    height=self.height,
                    fps=self.fps,
                    bitrate=4_500_000,
                    pixel_format=self.pixel_format,
                    is_hdr=self.hdr,
                ),
                *(
                    StreamInfo(
                        kind="audio",
                        codec=self.audio_codec,
                        channels=self.audio_channels,
                    )
                    for _ in range(self.audio_count)
                ),
                *(
                    [StreamInfo(kind="subtitle", codec=self.subtitle_codec)]
                    if self.subtitle_codec
                    else []
                ),
            ],
        )


class BlockingProbe:
    available = True

    def __init__(self) -> None:
        self.entered = threading.Event()
        self.release = threading.Event()

    def probe(self, path: Path, *, stop: threading.Event) -> ProbeResult | None:
        assert isinstance(stop, threading.Event)
        self.entered.set()
        deadline = time.monotonic() + 2
        while not self.release.wait(.01):
            if stop.is_set():
                return None
            assert time.monotonic() < deadline, "тест не отпустил FFprobe"
        return probe_for(path)


class RecordingFFmpeg:
    available = True

    def __init__(self, *, success: bool = True) -> None:
        self.success = success
        self.cancel_requested = False
        self.calls: list[tuple[list[str], dict[str, Any]]] = []

    def request_cancel(self) -> None:
        self.cancel_requested = True

    def run(self, args: list[str], **kwargs: Any) -> FFmpegResult:
        self.calls.append((list(args), dict(kwargs)))
        output = kwargs["output_path"]
        if self.success:
            output.write_bytes(b"encoded")
            return FFmpegResult(True, output)
        return FFmpegResult(False, None, stderr="expected failure", returncode=1)


class CpuOnlyDetector:
    """Кодировщик — только процессор, как на машине без видеокарты."""

    def resolve(self, hardware: str, codec: str) -> tuple[str, str]:
        return ("libx264", "")

    @staticmethod
    def is_software(encoder: str) -> bool:
        return encoder.startswith("libx26")


@pytest.mark.parametrize("allowed", [False, True])
def test_1440_is_only_kept_when_allowed(tmp_path, allowed):
    source = tmp_path / "film.mp4"
    source.write_bytes(b"video")
    worker = worker_for(source)
    worker.allow_1440p = allowed
    worker.ffprobe = RecordingProbe(duration=10, width=2560, height=1440)
    encoder = RecordingFFmpeg()
    worker.ffmpeg = encoder
    failures = []
    worker.signals.failed.connect(failures.append)
    try:
        worker.run()
        assert not failures
        assert bool(encoder.calls) is not allowed
    finally:
        shutil.rmtree(worker.temp_dir, ignore_errors=True)


def test_video_encoding_can_copy_selected_aac_unchanged(tmp_path):
    source = tmp_path / "film.mkv"
    source.write_bytes(b"video")
    worker = worker_for(source)
    probe = probe_for(source)
    probe.video.codec = "hevc"
    probe.audio.bitrate = 256_000
    worker.ffprobe = ImmediateProbe()
    worker.ffprobe.probe = lambda _path, *, stop: None if stop.is_set() else probe
    encoder = RecordingFFmpeg()
    worker.ffmpeg = encoder
    try:
        worker.run()
        args = encoder.calls[0][0]
        assert args[args.index("-c:a") + 1] == "copy"
        assert "-b:a" not in args
        assert args[args.index("-c:v") + 1] == "libx264"
    finally:
        shutil.rmtree(worker.temp_dir, ignore_errors=True)


def worker_for(
    source: Path,
    *,
    ceiling: int = 20_000_000,
    subtitle_track: int | None = None,
    audio_track: int | None = None,
) -> _PrepareWorker:
    # Наличие бинарников проверяется по непустому пути; сами процессы в
    # unit-тесте подменяются объектами выше.
    worker = _PrepareWorker(
        source,
        ceiling,
        Path("ffmpeg.exe"),
        Path("ffprobe.exe"),
        subtitle_track,
        audio_track,
    )
    # Машина без аппаратного кодировщика: иначе тест зависел бы от видеокарты
    # той машины, где его запустили.
    worker.detector = CpuOnlyDetector()  # type: ignore[assignment]
    return worker


class TestCpuBudget:
    """Кодировщик сам выбирает потоки, а процесс принудительно не замедляется."""

    def test_transcode_does_not_lower_priority_or_limit_threads(self, tmp_path):
        source = tmp_path / "source.avi"
        source.write_bytes(b"video")
        worker = worker_for(source)
        encoder = RecordingFFmpeg()
        # HEVC копией не спасти — это честный путь кодирования. Совместимое
        # видео в чужом контейнере теперь лишь перекладывается без -threads.
        worker.ffprobe = RecordingProbe(duration=10.0, codec="hevc")  # type: ignore[assignment]
        worker.ffmpeg = encoder  # type: ignore[assignment]

        worker.run()

        assert len(encoder.calls) == 1
        args, options = encoder.calls[0]
        assert "-threads" not in args
        assert options["low_priority"] is False
        assert options["reset_cancel"] is False
        shutil.rmtree(worker.temp_dir, ignore_errors=True)


class TestDirectVideoBitrate:
    def test_high_bitrate_container_is_remuxed_without_reencoding(self, tmp_path):
        """Упитанный, но совместимый и влезающий файл кадром не платит.

        Раньше он перекодировался целиком; теперь видеодорожка копируется
        байт в байт, убирается только лишнее.
        """
        source = tmp_path / "short-high-bitrate.mp4"
        source.write_bytes(b"\0" * 1024 * 1024)
        worker = worker_for(source, ceiling=100 * 1024 * 1024)
        probe = RecordingProbe(duration=1.0)
        encoder = RecordingFFmpeg()
        worker.ffprobe = probe  # type: ignore[assignment]
        worker.ffmpeg = encoder  # type: ignore[assignment]

        worker.run()

        assert probe.calls == [source]
        assert len(encoder.calls) == 1
        args, _options = encoder.calls[0]
        assert args[args.index("-c:v") + 1] == "copy"
        assert args[args.index("-c:a") + 1] == "copy"
        assert "-vf" not in args
        shutil.rmtree(worker.temp_dir, ignore_errors=True)

    def test_wrong_audio_costs_a_remux_not_the_whole_video(self, tmp_path):
        """Ключевое требование: звук не повод перекодировать картинку.

        WEB-DL с шестиканальным E-AC-3 раньше перекодировался целиком —
        минуты работы процессора и заметно худшая картинка только из-за
        звуковой дорожки. Теперь видео копируется, а в стерео сводится
        только звук.
        """
        source = tmp_path / "webdl-eac3.mkv"
        source.write_bytes(b"video")
        worker = worker_for(source, ceiling=100 * 1024 * 1024)
        probe = RecordingProbe(duration=300.0, audio_codec="eac3", audio_channels=6)
        encoder = RecordingFFmpeg()
        worker.ffprobe = probe  # type: ignore[assignment]
        worker.ffmpeg = encoder  # type: ignore[assignment]

        worker.run()

        assert len(encoder.calls) == 1
        args, _options = encoder.calls[0]
        assert args[args.index("-c:v") + 1] == "copy"
        assert args[args.index("-c:a") + 1] == "aac"
        assert args[args.index("-ac") + 1] == "2"
        shutil.rmtree(worker.temp_dir, ignore_errors=True)

    def test_a_file_beyond_the_ceiling_is_still_encoded(self, tmp_path):
        """Не влезает — копированием не спасти, только пережатием."""
        source = tmp_path / "too-big.mp4"
        source.write_bytes(b"\0" * (2 * 1024 * 1024))
        worker = worker_for(source, ceiling=1024 * 1024)
        probe = RecordingProbe(duration=10.0)
        encoder = RecordingFFmpeg()
        worker.ffprobe = probe  # type: ignore[assignment]
        worker.ffmpeg = encoder  # type: ignore[assignment]

        worker.run()

        assert len(encoder.calls) == 1
        args, _options = encoder.calls[0]
        assert args[args.index("-c:v") + 1] == "libx264"
        shutil.rmtree(worker.temp_dir, ignore_errors=True)

    def test_compatible_video_is_probed_and_kept_without_reencoding(self, tmp_path):
        source = tmp_path / "long-efficient.mp4"
        source.write_bytes(b"video")
        worker = worker_for(source, ceiling=100 * 1024 * 1024)
        probe = RecordingProbe(duration=3600.0)
        encoder = RecordingFFmpeg()
        worker.ffprobe = probe  # type: ignore[assignment]
        worker.ffmpeg = encoder  # type: ignore[assignment]
        finished: list[tuple[str, bool]] = []
        worker.signals.finished.connect(
            lambda path, temporary: finished.append((path, temporary))
        )

        worker.run()

        assert probe.calls == [source]
        assert encoder.calls == []
        assert finished == [(str(source), False)]

    @pytest.mark.parametrize(
        ("width", "height", "fps"),
        [
            (3840, 2160, 30.0),
            (1920, 1080, 60.0),
        ],
        ids=["efficient-4k", "efficient-1080p60"],
    )
    def test_decoder_heavy_video_is_normalized_to_1080p30(
        self, tmp_path, width, height, fps
    ):
        source = tmp_path / f"heavy-{width}x{height}-{fps}.mp4"
        source.write_bytes(b"video")
        worker = worker_for(source, ceiling=100 * 1024 * 1024)
        probe = RecordingProbe(
            duration=300.0,
            width=width,
            height=height,
            fps=fps,
        )
        encoder = RecordingFFmpeg()
        worker.ffprobe = probe  # type: ignore[assignment]
        worker.ffmpeg = encoder  # type: ignore[assignment]

        worker.run()

        assert probe.calls == [source]
        assert len(encoder.calls) == 1
        args, _options = encoder.calls[0]
        assert args[args.index("-fpsmax") + 1] == "30"
        assert "scale=" in args[args.index("-vf") + 1]
        shutil.rmtree(worker.temp_dir, ignore_errors=True)

    def test_small_av1_video_is_normalized_to_h264(self, tmp_path):
        source = tmp_path / "small-av1.mp4"
        source.write_bytes(b"video")
        worker = worker_for(source, ceiling=100 * 1024 * 1024)
        probe = RecordingProbe(duration=300.0, codec="av1")
        encoder = RecordingFFmpeg()
        worker.ffprobe = probe  # type: ignore[assignment]
        worker.ffmpeg = encoder  # type: ignore[assignment]

        worker.run()

        assert probe.calls == [source]
        assert len(encoder.calls) == 1
        args, _options = encoder.calls[0]
        assert args[args.index("-c:v") + 1] == "libx264"
        shutil.rmtree(worker.temp_dir, ignore_errors=True)


class TestCancellation:
    def test_cancel_during_probe_never_starts_the_encoder(self, tmp_path):
        source = tmp_path / "source.avi"
        source.write_bytes(b"video")
        worker = worker_for(source)
        probe = BlockingProbe()
        encoder = RecordingFFmpeg()
        worker.ffprobe = probe  # type: ignore[assignment]
        worker.ffmpeg = encoder  # type: ignore[assignment]

        thread = threading.Thread(target=worker.run)
        thread.start()
        assert probe.entered.wait(2.0), "worker не вошёл в FFprobe"
        worker.cancel()
        probe.release.set()
        thread.join(2.0)

        assert not thread.is_alive()
        assert encoder.cancel_requested
        assert encoder.calls == []
        assert not worker.temp_dir.exists()

    def test_cancelled_worker_is_released_by_real_thread_pool(self, tmp_path):
        source = tmp_path / "source.avi"
        source.write_bytes(b"video")
        pool = QThreadPool()
        pool.setMaxThreadCount(1)
        worker = worker_for(source)
        probe = BlockingProbe()
        worker.ffprobe = probe  # type: ignore[assignment]
        worker.ffmpeg = RecordingFFmpeg()  # type: ignore[assignment]
        reference = weakref.ref(worker)

        pool.start(worker)
        assert probe.entered.wait(2.0), "worker не вошёл в FFprobe"
        worker.cancel()
        probe.release.set()
        assert pool.waitForDone(5000)
        QCoreApplication.processEvents()
        worker = None

        for _ in range(10):
            gc.collect()
            QCoreApplication.processEvents()
            if reference() is None:
                break
            time.sleep(0.01)

        assert reference() is None

    def test_cancel_flag_is_not_cleared_by_default_before_process_start(self):
        service = FFmpegService(Path("ffmpeg.exe"))
        service.request_cancel()

        result = service.run([])

        assert result.cancelled
        assert not result.success

    def test_nonblocking_cancel_does_not_wait_for_the_process(self):
        class Process:
            def __init__(self) -> None:
                self.terminated = False

            def poll(self):
                return None

            def terminate(self) -> None:
                self.terminated = True

            def wait(self, **_kwargs):
                raise AssertionError("request_cancel не должен ждать")

        service = FFmpegService(Path("ffmpeg.exe"))
        process = Process()
        service._process = process  # type: ignore[assignment]

        returned = service.request_cancel()

        assert returned is process
        assert process.terminated


def test_failed_encode_removes_the_partial_temp_file(tmp_path):
    source = tmp_path / "source.avi"
    source.write_bytes(b"video")
    worker = worker_for(source)
    worker.ffprobe = ImmediateProbe()  # type: ignore[assignment]
    worker.ffmpeg = RecordingFFmpeg(success=False)  # type: ignore[assignment]

    worker.run()

    assert not worker.temp_dir.exists()


def test_completed_worker_is_released_by_real_thread_pool(tmp_path):
    """Ключевое требование: настоящий пул отпускает задание подготовки, когда оно доработало.

    Каждый свой ролик, поставленный в комнату, — отдельное задание в
    `QThreadPool`. Задание, которое пул держит после конца работы, живёт до
    выхода из приложения вместе с сигналами и путями: утечка на каждом
    ролике.

    Работа задания здесь одна и та же на любой машине: FFprobe и FFmpeg
    подменены, как во всех проверках этого файла. С настоящим FFprobe из
    PATH путь зависел от машины: где FFprobe нет (Linux в контейнере,
    Windows без FFmpeg в PATH), задание кончалось отказом, а запись журнала
    «Ошибка запуска FFprobe: …» держала само исключение — с трассировкой, в
    которой кадр `run` и задание. Журнал pytest хранит записи до конца
    проверки, и она падала там, где пул задание давно отпустил.

    Ждать и собирать мусор в цикле не нужно: пул удаляет задание в своём
    потоке до того, как `waitForDone` вернёт управление.
    """
    source = tmp_path / "small-direct.mp4"
    source.write_bytes(b"video")
    pool = QThreadPool()
    pool.setMaxThreadCount(1)
    worker = worker_for(source)
    worker.ffprobe = ImmediateProbe()  # type: ignore[assignment]
    worker.ffmpeg = RecordingFFmpeg()  # type: ignore[assignment]
    finished: list[tuple[str, bool]] = []
    worker.signals.finished.connect(lambda path, temporary: finished.append((path, temporary)))
    reference = weakref.ref(worker)

    assert worker.autoDelete() is True
    pool.start(worker)
    assert pool.waitForDone(5000)
    QCoreApplication.processEvents()
    assert finished, "задание не доработало до конца — проверять освобождение не на чем"
    del worker
    gc.collect()

    assert reference() is None, "пул держит задание после конца работы"


class TestCarryingTheChosenTrack:
    """В комнату уезжает та дорожка, которую выбрал человек.

    Раньше стояло `-map 0:s:0?` — всегда первая. У тестового файла это
    «Надписи», то есть подписи вместо перевода: человек выбирал «да», а
    получал не то. Спрашивают теперь до подготовки, списком, и ответ —
    номер дорожки.

    Ответ при этом не стоит ни одного пережатого кадра: текстовая дорожка
    перекладывается в контейнер как есть.
    """

    def prepared(
        self,
        tmp_path: Path,
        *,
        subtitle_codec: str = "",
        subtitle_track: int | None = None,
        audio_track: int | None = None,
        audio_codec: str = "eac3",
        audio_channels: int = 6,
        audio_count: int = 1,
    ):
        """Файл, который сам по себе требует перекладки контейнера.

        Шестиканальный E-AC-3 сводится в стерео — видео при этом
        копируется байт в байт. Так проверяется именно цена субтитров, а
        не цена всего остального.
        """
        source = tmp_path / "серия.mkv"
        source.write_bytes(b"video")
        worker = worker_for(
            source,
            ceiling=100 * 1024 * 1024,
            subtitle_track=subtitle_track,
            audio_track=audio_track,
        )
        probe = RecordingProbe(
            duration=300.0,
            subtitle_codec=subtitle_codec,
            audio_codec=audio_codec,
            audio_channels=audio_channels,
            audio_count=audio_count,
        )
        encoder = RecordingFFmpeg()
        worker.ffprobe = probe  # type: ignore[assignment]
        worker.ffmpeg = encoder  # type: ignore[assignment]
        return worker, encoder

    def test_the_chosen_track_is_the_one_carried(self, tmp_path):
        """Ключевое требование: везём выбранную, а не первую попавшуюся."""
        worker, encoder = self.prepared(
            tmp_path, subtitle_codec="subrip", subtitle_track=3
        )

        worker.run()

        args, _options = encoder.calls[0]
        assert args[args.index("-c:v") + 1] == "copy", "видео пережали ради субтитров"
        assert "1:s:3?" in args
        assert args[args.index("-c:s") + 1] == "mov_text"
        shutil.rmtree(worker.temp_dir, ignore_errors=True)

    def test_no_track_means_no_subtitles_in_the_room(self, tmp_path):
        """«Без субтитров» — значит, их нет в том файле, что уедет."""
        worker, encoder = self.prepared(tmp_path, subtitle_codec="subrip")

        worker.run()

        args, _options = encoder.calls[0]
        assert not any(arg.startswith("0:s:") for arg in args)
        assert "-c:s" not in args
        shutil.rmtree(worker.temp_dir, ignore_errors=True)

    def test_a_kept_file_is_repacked_to_drop_the_track(self, tmp_path):
        """Ключевое требование: сказали «без» — значит, их нет и в готовом файле.

        Файл, который уехал бы как есть, приходится переложить: это
        секунды и ни одного пережатого кадра, зато в комнату уедет ровно
        то, о чём договорились.
        """
        worker, encoder = self.prepared(
            tmp_path, subtitle_codec="subrip",
            audio_codec="aac", audio_channels=2,
        )

        worker.run()

        assert len(encoder.calls) == 1, "файл ушёл вместе с субтитрами"
        args, _options = encoder.calls[0]
        assert args[args.index("-c:v") + 1] == "copy"
        assert not any(arg.startswith("0:s:") for arg in args)
        shutil.rmtree(worker.temp_dir, ignore_errors=True)

    def test_the_only_track_chosen_costs_nothing_at_all(self, tmp_path):
        """Выбрана единственная дорожка файла — трогать нечего."""
        worker, encoder = self.prepared(
            tmp_path, subtitle_codec="subrip", subtitle_track=0,
            audio_codec="aac", audio_channels=2,
        )

        worker.run()

        assert encoder.calls == [], "совместимый файл всё-таки переложили"

    def test_a_file_without_subtitles_is_left_alone(self, tmp_path):
        worker, encoder = self.prepared(tmp_path, audio_codec="aac", audio_channels=2)

        worker.run()

        assert encoder.calls == [], "файл без субтитров всё-таки переложили"

    def test_the_chosen_sound_is_the_one_carried(self, tmp_path):
        """Ключевое требование: везём выбранную озвучку, а не первую.

        В комнате у всех один файл, и дорожка в нём — выбор того, кто его
        принёс. Пока стояло `-map 0:a:0?`, человек выбирал дубляж, а
        комната смотрела с оригиналом.
        """
        worker, encoder = self.prepared(tmp_path, audio_track=2, audio_count=4)

        worker.run()

        args, _options = encoder.calls[0]
        assert "0:a:2?" in args
        assert args[args.index("-c:v") + 1] == "copy", "видео пережали ради звука"
        shutil.rmtree(worker.temp_dir, ignore_errors=True)

    def test_compatibility_uses_the_chosen_audio_not_the_first(self, tmp_path, monkeypatch):
        """Совместимый первый звук не разрешает копировать выбранный DTS 5.1."""
        worker, encoder = self.prepared(
            tmp_path, audio_track=1, audio_count=2, audio_codec="aac", audio_channels=2,
        )
        probe = worker.ffprobe.probe(worker.source, stop=worker.cancelled)
        probe.audio_streams[1].codec = "dts"
        probe.audio_streams[1].channels = 6
        monkeypatch.setattr(worker.ffprobe, "probe", lambda _path, *, stop: None if stop.is_set() else probe)
        worker.run()
        args, _options = encoder.calls[0]
        assert "0:a:1?" in args
        assert args[args.index("-c:a") + 1] == "aac"
        assert args[args.index("-ac") + 1] == "2"
        shutil.rmtree(worker.temp_dir, ignore_errors=True)

    def test_missing_chosen_audio_is_an_error_not_a_silent_video(self, tmp_path):
        """Если файл заменили после выбора дорожки, нельзя молча убрать звук."""
        worker, encoder = self.prepared(tmp_path, audio_track=2, audio_count=1)
        failures = []
        worker.signals.failed.connect(failures.append)
        worker.run()
        assert failures
        assert not encoder.calls

    def test_a_file_with_several_soundtracks_is_repacked(self, tmp_path):
        """Ключевое требование: в комнату уезжает одна дорожка.

        Файл, который прошёл бы как есть, приходится переложить: иначе
        все четыре дорожки уедут на сервер, и каждый mpv выберет свою —
        то есть комната будет слушать разное.
        """
        worker, encoder = self.prepared(
            tmp_path, audio_track=1, audio_count=3,
            audio_codec="aac", audio_channels=2,
        )

        worker.run()

        assert len(encoder.calls) == 1, "файл уехал со всеми дорожками"
        args, _options = encoder.calls[0]
        assert args[args.index("-c:v") + 1] == "copy"
        assert "0:a:1?" in args
        shutil.rmtree(worker.temp_dir, ignore_errors=True)

    def test_the_only_soundtrack_chosen_costs_nothing(self, tmp_path):
        worker, encoder = self.prepared(
            tmp_path, audio_track=0, audio_codec="aac", audio_channels=2
        )

        worker.run()

        assert encoder.calls == [], "совместимый файл всё-таки переложили"

    def test_a_clip_nobody_asked_about_keeps_the_old_way(self, tmp_path):
        """Не спрашивали — берём первую, как было до вопроса.

        У ролика, скачанного по ссылке, выбора не было вовсе, и требовать
        от него одной дорожки не за что.
        """
        worker, encoder = self.prepared(
            tmp_path, subtitle_codec="subrip", subtitle_track=0, audio_count=3
        )

        worker.run()

        args, _options = encoder.calls[0]
        assert "0:a:0?" in args
        shutil.rmtree(worker.temp_dir, ignore_errors=True)

class TestHdrIsBroughtDownProperly:
    """HDR нельзя просто записать восемью битами.

    Яркости в нём считаны по другой кривой: обрезка даёт выцветшую серую
    картинку. Проверено на настоящем фильме («Тайна Коко», HDR10):
    средняя насыщенность кадра 5,9 без цепочки против 10,9 с ней — цвета
    вдвое меньше. Цена нулевая: минута 4K занимает те же девятнадцать
    секунд, потому что упирается в декодирование.
    """

    def encoded(self, tmp_path: Path, *, hdr: bool):
        source = tmp_path / "фильм.mkv"
        source.write_bytes(b"x" * (4 * 1024 * 1024))
        worker = worker_for(source, ceiling=1024 * 1024 * 1024)
        probe = RecordingProbe(duration=600.0, codec="hevc", hdr=hdr)
        encoder = RecordingFFmpeg()
        worker.ffprobe = probe  # type: ignore[assignment]
        worker.ffmpeg = encoder  # type: ignore[assignment]
        worker.run()
        args, _options = encoder.calls[0]
        shutil.rmtree(worker.temp_dir, ignore_errors=True)
        return args[args.index("-vf") + 1]

    def test_hdr_is_tonemapped(self, tmp_path):
        """Ключевое требование: цвета не выцветают."""
        chain = self.encoded(tmp_path, hdr=True)

        assert "tonemap" in chain
        assert chain.endswith("format=yuv420p")

    def test_an_ordinary_video_pays_nothing(self, tmp_path):
        """Обычному ролику цепочка не нужна — и не достаётся."""
        chain = self.encoded(tmp_path, hdr=False)

        assert "tonemap" not in chain
        assert "zscale" not in chain


class TestRefusingBeforeEncoding:
    def test_a_clip_that_cannot_fit_is_refused_without_starting_ffmpeg(self, tmp_path):
        """Ключевое требование: отказ — до часа кодирования, и с числами.

        Раньше человек ждал бы полного пережатия, чтобы услышать «не
        помещается», либо получал «слишком длинное» без единой цифры.
        """
        source = tmp_path / "three-hours.mkv"
        source.write_bytes(b"video")
        worker = worker_for(source, ceiling=5_000_000)
        encoder = RecordingFFmpeg()
        # HEVC копией не спасти — это путь пережатия; совместимый файл,
        # который влезает как есть, до лестницы не доходит.
        worker.ffprobe = RecordingProbe(duration=3 * 3600.0, codec="hevc")  # type: ignore[assignment]
        worker.ffmpeg = encoder  # type: ignore[assignment]
        refusals: list[str] = []
        worker.signals.failed.connect(refusals.append)

        worker.run()

        assert encoder.calls == []
        assert len(refusals) == 1
        assert "480p" in refusals[0]
        assert "3:00:00" in refusals[0]
        assert not worker.temp_dir.exists()


@pytest.fixture
def native_preparation(request, monkeypatch, tmp_path):
    """Real selected-file probes; controlled encoding avoids a full film encode."""
    from mediadl.utils import paths, processes
    from mediadl.watch import personal_video
    from tests.unit.test_remote_media_boundaries import immutable_module

    binary, encoder = paths.find_binary("ffprobe"), paths.find_binary("ffmpeg")
    if binary is None or encoder is None:
        pytest.skip("real FFprobe/FFmpeg are unavailable")
    workers, children = [], []

    def cleanup():
        for worker in workers:
            worker.cancel()
        for child in children:
            if child.poll() is None:
                processes.stop_tree(child)
            child.wait(timeout=3)
            for stream in (child.stdout, child.stderr):
                if stream is not None:
                    stream.close()
            processes.release_owned(child)
        for worker in workers:
            shutil.rmtree(worker.temp_dir, ignore_errors=True)

    request.addfinalizer(cleanup)
    revision = request.config.getoption("--egress-baseline-revision", default="")
    if revision:
        monkeypatch.setenv("MDA_TEST_HOSTILE_MEDIA_REVISION", revision)
    module = immutable_module("mediadl.watch._native_preparation_baseline", "watch/personal_video.py",
                              personal_video, tmp_path, monkeypatch)
    monkeypatch.setattr(module.paths, "temp_root", lambda: tmp_path / "preparation-work")
    subtitles = tmp_path / "captions.srt"
    subtitles.write_text("1\n00:00:00,000 --> 00:00:01,000\nFixture subtitle\n", encoding="utf-8")
    source = tmp_path / "selected-with-subtitles.mkv"
    sample = Path(__file__).resolve().parents[1] / "media/mda_room_sample.mp4"
    result = processes.run_owned([
        str(encoder), "-v", "error", "-nostdin", "-y", "-t", "1", "-i", str(sample),
        "-f", "srt", "-i", str(subtitles), "-map", "0:v:0", "-map", "0:a:0", "-map", "1:s:0",
        "-t", "1", "-c:v", "copy", "-c:a", "copy", "-c:s", "srt", "-map_metadata", "-1", str(source),
    ], timeout=15, **processes.quiet_kwargs())
    assert result.returncode == 0 and source.is_file(), result.stderr
    selected, phases = [], []
    actual_selector = processes.media_probe_policy
    holder = {"cancel": None, "current": None}

    def select(executable):
        policy = actual_selector(executable)
        selected.append(executable)

        def launch(arguments, **options):
            stream = options["stdin"]
            assert stream.mode == "rb"
            assert os.fstat(stream.fileno()).st_size == holder["current"].source.stat().st_size
            assert str(holder["current"].source) not in arguments
            assert list(arguments[-len(policy.input_arguments):]) == list(policy.input_arguments)
            child = policy.popen_factory(arguments, **options)
            children.append(child)
            phase = "sample" if "-show_packets" in arguments else "probe"
            phases.append(phase)
            if holder["cancel"] == phase:
                holder["current"].cancel()
            return child

        return replace(policy, popen_factory=launch)

    monkeypatch.setattr(processes, "media_probe_policy", select)

    def construct(path=source, *, cancel=None):
        worker = module._PrepareWorker(path, 20_000_000, encoder, binary)
        workers.append(worker)
        worker.detector = CpuOnlyDetector()
        worker.ffmpeg = RecordingFFmpeg()
        holder.update(current=worker, cancel=cancel)
        finished, failed, terminated = [], [], []
        worker.signals.finished.connect(lambda *args: finished.append(args))
        worker.signals.failed.connect(failed.append)
        worker.signals.terminated.connect(lambda: terminated.append(True))
        return worker, finished, failed, terminated

    return construct, source, selected, phases, children


def _assert_preparation_probes_drained(children):
    from mediadl.utils import processes

    assert children
    for child in children:
        assert child.returncode is not None
        assert child.stdout.closed and child.stderr.closed
        assert child not in processes._OWNED


def test_real_room_preparation_probes_and_samples_through_native_policy(native_preparation):
    construct, source, selected, phases, children = native_preparation
    worker, finished, failed, terminated = construct()
    worker.run()
    assert not failed
    assert finished == [(str(worker.output), True)]
    assert terminated == [True]
    assert len(worker.ffmpeg.calls) == 1
    assert selected and len(selected) == 2, "room preparation must select OS policy for metadata and packets"
    assert phases == ["probe", "sample"]
    _assert_preparation_probes_drained(children)
    assert source.is_file()


@pytest.mark.parametrize("phase", ["probe", "sample"])
def test_real_room_preparation_native_cancel_releases_then_next_selection_works(
    native_preparation, phase, tmp_path,
):
    construct, source, selected, phases, children = native_preparation
    worker, finished, failed, terminated = construct(cancel=phase)
    worker.run()
    assert not failed and not finished
    assert terminated == [True]
    assert worker.cancelled.is_set() and worker.ffmpeg.cancel_requested
    assert worker.ffmpeg.calls == []
    assert phases == (["probe"] if phase == "probe" else ["probe", "sample"])
    _assert_preparation_probes_drained(children)
    assert not worker.temp_dir.exists()
    following = tmp_path / "next-selection.mkv"
    shutil.copyfile(source, following)
    source.unlink()  # cancellation released the actual brokered file immediately
    worker, finished, failed, terminated = construct(following)
    worker.run()
    assert not failed
    assert finished == [(str(worker.output), True)] and terminated == [True]
    assert phases[-2:] == ["probe", "sample"]
    assert len(worker.ffmpeg.calls) == 1 and len(selected) == len(children)
    _assert_preparation_probes_drained(children)
