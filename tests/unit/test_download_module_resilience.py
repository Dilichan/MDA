"""Independent module scenarios for publication, cancellation and audio contracts.

Only network/process boundaries are controlled. The workers, Qt queue, files and
where available FFmpeg/FFprobe are real; every held operation has owned cleanup.
"""

from __future__ import annotations

import contextlib
import errno
import importlib.util
import json
import subprocess
import sys
import threading
import time
import traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from itertools import pairwise
from pathlib import Path
from types import SimpleNamespace

import psutil
import pytest
from PySide6.QtCore import QTimer

from mediadl.core.conversion import ConversionTask
from mediadl.core.models import DownloadMode, DownloadOptions, DownloadTask, MediaFormat, MediaInfo
from mediadl.downloader import download_worker, ytdlp_cli
from mediadl.downloader.format_selector import Selection
from mediadl.media import conversion_worker, ffmpeg_service
from mediadl.media.converter import ConvertResult
from mediadl.utils import paths, processes
from tests.unit.native_tool_interception import redirect_native_tool


@pytest.fixture(autouse=True)
def immutable_download_sources(request, tmp_path, monkeypatch):
    """Reverse checks never checkout, stash or overwrite the developer's tree."""
    revision = request.config.getoption("--download-baseline-revision")
    if not revision:
        return
    root = Path(__file__).resolve().parents[2]

    def load(relative, name):
        source = subprocess.run(
            ["git", "-c", f"safe.directory={root}", "show", f"{revision}:src/mediadl/{relative}"],
            cwd=root, check=True, capture_output=True,
        ).stdout
        file = tmp_path / "baseline" / relative
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_bytes(source)
        spec = importlib.util.spec_from_file_location(name, file)
        assert spec and spec.loader
        module = importlib.util.module_from_spec(spec)
        monkeypatch.setitem(sys.modules, name, module)
        spec.loader.exec_module(module)
        return module

    baseline_processes = load("utils/processes.py", "mediadl.utils.download_baseline_processes")
    baseline_ffmpeg = load("media/ffmpeg_service.py", "mediadl.media.download_baseline_ffmpeg")
    baseline_ffmpeg.processes = baseline_processes
    baseline_converter = load("media/converter.py", "mediadl.media.download_baseline_converter")
    baseline_conversion = load("media/conversion_worker.py", "mediadl.media.download_baseline_conversion")
    baseline_conversion.FFmpegService = baseline_ffmpeg.FFmpegService
    baseline_conversion.Converter = baseline_converter.Converter
    baseline_ytdlp = load("downloader/ytdlp_cli.py", "mediadl.downloader.download_baseline_ytdlp")
    baseline_ytdlp.processes = baseline_processes
    baseline_download = load("downloader/download_worker.py", "mediadl.downloader.download_baseline_worker")
    baseline_download.FFmpegService = baseline_ffmpeg.FFmpegService
    baseline_download.Converter = baseline_converter.Converter
    baseline_download.ytdlp_cli = baseline_ytdlp
    baseline_manager = load("queue/manager.py", "mediadl.queue.download_baseline_manager")
    baseline_manager.DownloadWorker = baseline_download.DownloadWorker
    monkeypatch.setitem(sys.modules, "mediadl.queue.manager", baseline_manager)
    monkeypatch.setitem(globals(), "download_worker", baseline_download)
    monkeypatch.setitem(globals(), "conversion_worker", baseline_conversion)
    monkeypatch.setitem(globals(), "ffmpeg_service", baseline_ffmpeg)
    monkeypatch.setitem(globals(), "ytdlp_cli", baseline_ytdlp)
    monkeypatch.setitem(globals(), "processes", baseline_processes)


def worker_at(folder, settings, **options):
    task = DownloadTask(
        url="https://example.invalid/video",
        options=DownloadOptions(output_directory=str(folder), **options),
    )
    return download_worker.DownloadWorker(task, settings, None, None, None)


def start_thread(target):
    errors = []

    def run():
        try:
            target()
        except BaseException as exc:
            errors.append(exc)

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    return thread, errors


def assert_thread_stopped(thread, errors, timeout=3):
    thread.join(timeout)
    assert not thread.is_alive(), "owned worker did not terminate"
    assert not errors, errors


@pytest.mark.parametrize("cross_volume", [False, True])
def test_download_and_conversion_share_publication_ownership(
    cross_volume, tmp_path, settings, monkeypatch,
):
    """Hold a reserved download name while a converter publishes the same name."""
    folder = tmp_path / "out"
    folder.mkdir()
    source = tmp_path / "download.mp3"
    source.write_bytes(b"download payload")
    converter_source = tmp_path / "input.mp4"
    converter_source.write_bytes(b"input")
    worker = worker_at(folder, settings, conflict_policy="rename")
    entered, release = threading.Event(), threading.Event()
    original_publish = worker._publish_file
    saved = []
    real_replace = Path.replace
    copied = []

    def other_volume(path, target):
        if cross_volume and path == source:
            copied.append(True)
            raise OSError(errno.EXDEV, "test source and destination are on different volumes")
        return real_replace(path, target)

    monkeypatch.setattr(Path, "replace", other_volume)

    def held_publish(*args, **kwargs):
        entered.set()
        assert release.wait(4), "test publication barrier was not released"
        return original_publish(*args, **kwargs)

    monkeypatch.setattr(worker, "_publish_file", held_publish)
    converter = conversion_worker.ConversionWorker(
        ConversionTask(source_path=str(converter_source), output_path=str(folder / "clip.mp3")),
        None, None,
    )

    def extract(_self, _source, target, **_kwargs):
        target.write_bytes(b"conversion payload")
        return ConvertResult(True, target)

    monkeypatch.setattr(conversion_worker.Converter, "extract_audio", extract)
    converter.signals.finished.connect(lambda _id, path, _warning: saved.append(path))
    thread, errors = start_thread(lambda: worker._place_file(source, "clip", "mp3"))
    try:
        assert entered.wait(2)
        converter.run()
    finally:
        release.set()
        assert_thread_stopped(thread, errors)
    contents = [path.read_bytes() for path in folder.iterdir() if not path.name.startswith(".")]
    assert sorted(contents) == sorted([b"download payload", b"conversion payload"]), (
        "one successful worker overwrote the other", contents, saved
    )
    assert not list(folder.glob(".*part*"))
    if cross_volume:
        assert copied, "the cross-volume publication route was not exercised"


def test_conversion_does_not_replace_late_foreign_file(tmp_path, monkeypatch):
    """The final filename can be occupied after the existence check by any writer."""
    output = tmp_path / "clip.mp3"
    source = tmp_path / "source"
    source.write_bytes(b"input")
    worker = conversion_worker.ConversionWorker(
        ConversionTask(source_path=str(source), output_path=str(output)), None, None,
    )

    def extract(_self, _source, target, **_kwargs):
        target.write_bytes(b"conversion")
        return ConvertResult(True, target)

    original_exists = Path.exists
    injected = []

    def concurrent_exists(path):
        exists = original_exists(path)
        if path == output and not exists and not injected:
            injected.append(True)
            output.write_bytes(b"foreign complete file")
        return exists

    monkeypatch.setattr(conversion_worker.Converter, "extract_audio", extract)
    monkeypatch.setattr(Path, "exists", concurrent_exists)
    worker.run()
    assert injected, "the competing writer never reached the filename decision"
    assert output.read_bytes() == b"foreign complete file"
    assert any(path.read_bytes() == b"conversion" for path in tmp_path.glob("*.mp3"))


def test_sidecar_completion_reports_the_actual_path_after_late_collision(
    tmp_path, settings, monkeypatch,
):
    folder = tmp_path / "out"
    folder.mkdir()
    worker = worker_at(folder, settings, conflict_policy="rename")
    video = folder / "clip.mp4"
    video.write_bytes(b"video")
    caption = tmp_path / "subtitle-manual.en.srt"
    caption.write_bytes(b"new subtitle")
    expected = folder / "clip.en.srt"
    exists = Path.exists
    injected = []

    def concurrent_exists(path):
        result = exists(path)
        if path == expected and not result and not injected:
            injected.append(True)
            expected.write_bytes(b"foreign subtitle")
        return result

    monkeypatch.setattr(Path, "exists", concurrent_exists)
    extras = worker._move_extras([caption], video)
    assert injected
    assert expected.read_bytes() == b"foreign subtitle"
    assert len(extras) == 1
    assert extras[0] != expected
    assert extras[0].read_bytes() == b"new subtitle", "completion pointed at the foreign sidecar"


@pytest.mark.parametrize("kind", ["download", "conversion"])
def test_gui_cancel_never_waits_for_ffmpeg_reaping(kind, tmp_path, settings, qtbot):
    """A slow process wait must not run inside the Qt button/timer callback."""
    if kind == "download":
        worker = worker_at(tmp_path, settings)
    else:
        worker = conversion_worker.ConversionWorker(ConversionTask(), None, None)

    class SlowExit:
        returncode = None

        def poll(self):
            return self.returncode

        def terminate(self):
            pass

        def wait(self, timeout=None):
            time.sleep(0.3)
            self.returncode = -15
            return self.returncode

    child = SlowExit()
    worker._ffmpeg._process = child
    heartbeat = []
    finished = []
    timer = QTimer()
    timer.setInterval(10)
    timer.timeout.connect(lambda: heartbeat.append(time.monotonic()))
    timer.start()

    def cancel():
        began = time.monotonic()
        worker.cancel()
        finished.append(time.monotonic() - began)

    try:
        qtbot.waitUntil(lambda: len(heartbeat) >= 2, timeout=1000)
        QTimer.singleShot(0, cancel)
        qtbot.waitUntil(lambda: bool(finished), timeout=1500)
        qtbot.wait(30)
        assert finished[0] < 0.1, f"cancel blocked Qt for {finished[0]:.3f}s"
        assert max(b - a for a, b in pairwise(heartbeat)) < 0.2
    finally:
        timer.stop()
        worker._ffmpeg._process = None


@pytest.mark.skipif(sys.platform == "win32", reason="Windows terminate cannot be ignored")
@pytest.mark.parametrize("progress_line", [False, True])
def test_request_cancel_reaps_term_ignoring_real_ffmpeg_child(
    progress_line, tmp_path, monkeypatch,
):
    """Both blocked stdout and a just-delivered line must end after request_cancel."""
    ready = tmp_path / "ready"
    handler = "(lambda *_: print('out_time_ms=1',flush=True))" if progress_line else "signal.SIG_IGN"
    script = (
        f"import signal,time,pathlib; signal.signal(signal.SIGTERM, {handler}); "
        f"pathlib.Path({str(ready)!r}).write_text('ready'); "
        "time.sleep(30)"
    )
    spawned = []

    redirect_native_tool(monkeypatch, ffmpeg_service.processes,
        lambda command: [sys.executable, "-u", "-c", script] if "-hide_banner" in command else None,
        lambda _command, child: spawned.append(child))
    monkeypatch.setattr(ffmpeg_service, "_KILL_GRACE", 0.15)
    service = ffmpeg_service.FFmpegService(Path(sys.executable))
    results = []
    before_threads = set(threading.enumerate())
    thread, errors = start_thread(lambda: results.append(service.run([])))
    try:
        deadline = time.monotonic() + 2
        while not ready.exists() and time.monotonic() < deadline:
            time.sleep(0.01)
        assert ready.exists()
        began = time.monotonic()
        service.request_cancel()
        assert time.monotonic() - began < 0.1
        thread.join(2)
        assert not thread.is_alive(), "request_cancel left stdout/wait or worker stuck"
        assert spawned[0].poll() is not None
        assert results and results[0].cancelled
        assert service._process is None
        assert not [helper for helper in threading.enumerate()
                    if helper not in before_threads and helper.name in {"ffmpeg-stderr", "ffmpeg-watchdog"}], (
            "FFmpeg helper threads survived the worker result"
        )
    finally:
        for child in spawned:
            if child.poll() is None:
                child.kill()
            child.wait(timeout=3)
            if child.stdout:
                child.stdout.close()
            if child.stderr:
                child.stderr.close()
        assert_thread_stopped(thread, errors)


def test_progress_callback_failure_reaps_real_process_and_releases_all_helpers(monkeypatch):
    spawned = []
    before_threads = set(threading.enumerate())

    def translate(command):
        if "-hide_banner" in command:
            return [sys.executable, "-u", "-c", "import time;print('out_time_ms=1',flush=True);time.sleep(30)"]
        return None

    def invalidated_callback(*_args):
        raise RuntimeError("test consumer was invalidated")

    redirect_native_tool(monkeypatch, ffmpeg_service.processes, translate,
                         lambda _command, child: spawned.append(child))
    monkeypatch.setattr(ffmpeg_service, "_KILL_GRACE", 0.15)
    service = ffmpeg_service.FFmpegService(Path(sys.executable))
    try:
        with pytest.raises(RuntimeError, match="consumer was invalidated"):
            service.run([], on_progress=invalidated_callback)
        assert spawned and spawned[0].poll() is not None, "callback failure left the real child running"
        assert service._process is None
        assert spawned[0].stdout.closed and spawned[0].stderr.closed
        assert not [helper for helper in threading.enumerate()
                    if helper not in before_threads and helper.name in {"ffmpeg-stderr", "ffmpeg-watchdog"}]
    finally:
        for child in spawned:
            if child.poll() is None:
                child.kill()
            child.wait(timeout=3)
            if child.stdout:
                child.stdout.close()
            if child.stderr:
                child.stderr.close()
            release = getattr(ffmpeg_service.processes, "release_owned", None)
            if release is not None:
                release(child)
        # A broken old service left no owner to signal its watchdog. Reap
        # the child above, then wait for that watchdog's next bounded poll.
        for helper in set(threading.enumerate()) - before_threads:
            if helper.name in {"ffmpeg-stderr", "ffmpeg-watchdog"}:
                helper.join(2)


@pytest.fixture
def thumbnail_server():
    started = threading.Event()
    release = threading.Event()
    mode = ["blocked"]

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            pass

        def do_GET(self):
            if mode[0] == "headers":
                started.set()
                release.wait(5)
            self.send_response(200)
            self.send_header("Content-Type", "image/jpeg")
            if mode[0] != "oversized_unknown":
                self.send_header("Content-Length", str(
                    (13 if mode[0] == "oversized" else 1) * 1024 * 1024
                ))
            self.end_headers()
            self.wfile.flush()
            started.set()
            try:
                if mode[0] in {"oversized", "oversized_unknown"}:
                    for _ in range(13):
                        self.wfile.write(b"x" * 1024 * 1024)
                        self.wfile.flush()
                elif mode[0] == "drip":
                    while not release.wait(0.02):
                        self.wfile.write(b"x" * 1024)
                        self.wfile.flush()
                else:
                    release.wait(5)
            except (BrokenPipeError, ConnectionResetError):
                pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.daemon_threads = True
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield SimpleNamespace(
            url=f"http://127.0.0.1:{server.server_port}/cover.jpg",
            started=started, release=release, mode=mode,
        )
    finally:
        release.set()
        server.shutdown()
        server.server_close()
        thread.join(2)


@pytest.mark.parametrize("action", ["cancel", "suspend"])
@pytest.mark.parametrize("phase", ["blocked", "headers"])
def test_thumbnail_transport_is_cancelled_with_worker(
    action, phase, thumbnail_server, tmp_path, settings,
):
    thumbnail_server.mode[0] = phase
    worker = worker_at(tmp_path / "out", settings)
    worker._temp_dir = tmp_path / "task"
    worker._temp_dir.mkdir()
    results = []
    thread, errors = start_thread(
        lambda: results.append(worker._download_thumbnail(MediaInfo(thumbnail_url=thumbnail_server.url)))
    )
    try:
        reached_server = thumbnail_server.started.wait(2)
        frame = sys._current_frames().get(thread.ident)
        startup_stack = "".join(traceback.format_stack(frame)) if frame is not None else ""
        assert reached_server, f"thumbnail did not reach owned HTTP server\n{startup_stack}"
        began = time.monotonic()
        getattr(worker, action)()
        assert time.monotonic() - began < 0.1
        thread.join(2)
        frame = sys._current_frames().get(thread.ident)
        stack = "".join(traceback.format_stack(frame)) if frame is not None else ""
        assert not thread.is_alive(), f"cancel retained a thumbnail HTTP read and worker slot\n{stack}"
        assert not list(worker._temp_dir.glob("cover*"))
    finally:
        worker.cancel()
        thumbnail_server.release.set()
        thread.join(3)
        assert not thread.is_alive()
        assert all(isinstance(exc, download_worker.CancelledError) for exc in errors), errors


@pytest.mark.parametrize("declares_length", [True, False])
def test_thumbnail_rejects_body_larger_than_limit(
    declares_length, thumbnail_server, tmp_path, settings,
):
    thumbnail_server.mode[0] = "oversized" if declares_length else "oversized_unknown"
    worker = worker_at(tmp_path / "out", settings)
    worker._temp_dir = tmp_path / "task"
    worker._temp_dir.mkdir()
    result = worker._download_thumbnail(MediaInfo(thumbnail_url=thumbnail_server.url))
    assert result is None, "a truncated 12 MiB response is not a complete thumbnail"
    assert not list(worker._temp_dir.glob("cover*"))


def test_thumbnail_total_deadline_bounds_a_continuously_dripping_body(
    thumbnail_server, tmp_path, settings, monkeypatch,
):
    thumbnail_server.mode[0] = "drip"
    monkeypatch.setattr(download_worker, "THUMBNAIL_TOTAL_TIMEOUT_SECONDS", 0.2, raising=False)
    worker = worker_at(tmp_path / "out", settings)
    worker._temp_dir = tmp_path / "task"
    worker._temp_dir.mkdir()
    results = []
    thread, errors = start_thread(lambda: results.append(worker._download_thumbnail(
        MediaInfo(thumbnail_url=thumbnail_server.url),
    )))
    try:
        assert thumbnail_server.started.wait(2)
        thread.join(1.2)
        assert not thread.is_alive(), "individual read timeouts do not bound a dripping response"
        assert results == [None]
        assert not list(worker._temp_dir.glob("cover*"))
    finally:
        thumbnail_server.release.set()
        thread.join(3)
        assert not thread.is_alive()
        assert not errors, errors


def test_cancel_after_main_publication_finishes_with_result_not_a_retryable_task(
    thumbnail_server, tmp_path, settings, monkeypatch, qtbot,
):
    worker = worker_at(tmp_path / "out", settings, write_thumbnail=True)
    source = tmp_path / "downloaded.mp4"
    source.write_bytes(b"complete media")
    info = MediaInfo(title="clip", thumbnail_url=thumbnail_server.url)
    selection = Selection(video=MediaFormat(format_id="video", extension="mp4", has_video=True))
    completed, cancelled, failed = [], [], []
    worker.signals.finished.connect(lambda *args: completed.append(args))
    worker.signals.cancelled.connect(lambda *args: cancelled.append(args))
    worker.signals.failed.connect(lambda *args: failed.append(args))
    monkeypatch.setattr(worker, "_ensure_info", lambda: info)
    monkeypatch.setattr(worker, "_build_selection", lambda _info: selection)
    monkeypatch.setattr(worker, "_verify_free_space", lambda *_args: None)
    monkeypatch.setattr(worker, "_settle_conflict", lambda *_args: None)

    def publish_then_thumbnail(_info, _selection):
        final = worker._place_file(source, "clip", "mp4")
        return final, worker._save_side_files(info, final)

    monkeypatch.setattr(worker, "_run_video", publish_then_thumbnail)
    thread, errors = start_thread(worker.run)
    try:
        assert thumbnail_server.started.wait(2)
        assert (tmp_path / "out" / "clip.mp4").read_bytes() == b"complete media"
        worker.cancel()
        qtbot.waitUntil(lambda: not thread.is_alive(), timeout=2000)
        qtbot.wait(20)
        assert completed and not cancelled and not failed, (completed, cancelled, failed)
        assert worker.result == (str(tmp_path / "out" / "clip.mp4"), [])
    finally:
        thumbnail_server.release.set()
        assert_thread_stopped(thread, errors)


@pytest.mark.parametrize("failure", ["cancel", "io_error"])
def test_separate_tracks_have_one_completion_boundary(
    failure, tmp_path, settings, monkeypatch,
):
    folder = tmp_path / "out"
    folder.mkdir()
    foreign = folder / "foreign.mp4"
    foreign.write_bytes(b"foreign data")
    worker = worker_at(folder, settings, mode=DownloadMode.SEPARATE_TRACKS)
    worker._temp_dir = tmp_path / "task"
    worker._temp_dir.mkdir()
    video = worker._temp_dir / "video.mp4"
    audio = worker._temp_dir / "audio.m4a"
    video.write_bytes(b"video data")
    audio.write_bytes(b"audio data")
    selection = Selection(
        video=MediaFormat(format_id="v", extension="mp4", has_video=True),
        audio=MediaFormat(format_id="a", extension="m4a", has_audio=True),
    )
    monkeypatch.setattr(worker, "_download_single", lambda _fmt, label: video if label == "video" else audio)
    monkeypatch.setattr(worker, "_download_requested_subtitles", lambda: None)
    prepare_name = "_prepare_file" if hasattr(worker, "_prepare_file") else "_publish_file"
    original_publish = getattr(worker, prepare_name)
    interruptions = []

    def interrupt_audio(source, target, **kwargs):
        if source == audio:
            interruptions.append(failure)
            if failure == "cancel":
                worker._cancel.set()
            else:
                raise OSError("test destination disconnected")
        return original_publish(source, target, **kwargs)

    monkeypatch.setattr(worker, prepare_name, interrupt_audio)
    result = None
    failed = False
    try:
        result = worker._run_separate_tracks(MediaInfo(title="clip"), selection)
    except (download_worker.CancelledError, download_worker.DownloadError, OSError):
        failed = True
    assert interruptions == [failure], "second-track failure/cancellation was never exercised"
    assert foreign.read_bytes() == b"foreign data"
    actual = [p for p in folder.iterdir() if p != foreign and not p.name.startswith(".")]
    if failed:
        assert actual == [], "failed/cancelled bundle left a published video without result/history"
    else:
        assert result is not None
        main, extras = result
        assert main.read_bytes() == b"video data"
        assert any(p.read_bytes() == b"audio data" for p in extras)
    assert not list(folder.glob(".*part*"))


@pytest.mark.parametrize("policy", ["rename", "overwrite"])
@pytest.mark.parametrize("foreign_before_rollback", [False, True])
def test_second_track_commit_failure_rolls_back_owned_files_and_preserves_existing(
    policy, foreign_before_rollback, tmp_path, settings, monkeypatch,
):
    from mediadl.utils import publication

    folder = tmp_path / "out"
    folder.mkdir()
    video_target = folder / "clip [video].mp4"
    audio_target = folder / "clip [audio].m4a"
    if policy == "overwrite":
        video_target.write_bytes(b"previous video")
        audio_target.write_bytes(b"previous audio")
    worker = worker_at(folder, settings, mode=DownloadMode.SEPARATE_TRACKS, conflict_policy=policy)
    worker._temp_dir = tmp_path / "task"
    worker._temp_dir.mkdir()
    video = worker._temp_dir / "video.mp4"
    audio = worker._temp_dir / "audio.m4a"
    video.write_bytes(b"new video")
    audio.write_bytes(b"new audio")
    selection = Selection(
        video=MediaFormat(format_id="v", extension="mp4", has_video=True),
        audio=MediaFormat(format_id="a", extension="m4a", has_audio=True),
    )
    monkeypatch.setattr(worker, "_download_single", lambda _fmt, label: video if label == "video" else audio)
    monkeypatch.setattr(worker, "_download_requested_subtitles", lambda: None)
    faults = []
    committed_video = []
    real_replace = Path.replace

    def instrument(native):
        def execute(source, target):
            destination = Path(target)
            if destination == audio_target and not faults:
                faults.append(True)
                assert committed_video, "second commit ran before the first committed real file"
                if foreign_before_rollback:
                    outside = tmp_path / "foreign.file"
                    outside.write_bytes(b"foreign replacement")
                    real_replace(outside, committed_video[0])
                raise OSError(errno.ENOSPC, "test second atomic commit ran out of space")
            result = native(source, target)
            if destination == video_target and destination not in committed_video:
                committed_video.append(destination)
            return result
        return execute

    monkeypatch.setattr(Path, "replace", instrument(Path.replace))
    monkeypatch.setattr(Path, "rename", instrument(Path.rename))
    monkeypatch.setattr(publication, "_rename_without_replace", instrument(publication._rename_without_replace))
    with pytest.raises((download_worker.DownloadError, OSError)):
        worker._run_separate_tracks(MediaInfo(title="clip"), selection)
    assert faults == [True], "the second native publication failure was not exercised"
    contents = [path.read_bytes() for path in folder.iterdir()
                if path.is_file() and not path.name.startswith(".")]
    assert b"new video" not in contents and b"new audio" not in contents
    if foreign_before_rollback:
        assert video_target.read_bytes() == b"foreign replacement", "rollback removed/replaced a foreign inode"
    elif policy == "rename":
        assert not video_target.exists()
    if policy == "overwrite":
        assert b"previous video" in contents, "failed bundle lost the overwritten user's video"
        assert audio_target.read_bytes() == b"previous audio"
    assert not [path for path in folder.iterdir() if path.name.startswith(".")]


@pytest.mark.parametrize("terminal,keep_partial", [
    ("cancelled", False), ("cancelled", True), ("finished", False),
])
def test_retry_cannot_enter_same_task_directory_before_cleanup(
    terminal, keep_partial, tmp_path, settings, database, monkeypatch, qtbot,
):
    from mediadl.queue.manager import QueueManager

    settings.download.keep_partial_on_cancel = keep_partial
    manager = QueueManager(settings, None, SimpleNamespace(ffmpeg_path=None, ffprobe_path=None))
    folder = Path(settings.general.download_directory)
    folder.mkdir(parents=True, exist_ok=True)
    reached_work, finish_work, cleanup_entered, release_cleanup = (threading.Event() for _ in range(4))
    real_cleanup = download_worker.cleanup_task
    work_count = []
    retry_started_during_cleanup = []
    selection = Selection(video=MediaFormat(format_id="v", extension="mp4", has_video=True))
    info = MediaInfo(title="clip", formats=[selection.video])

    def run_video(worker, _info, _selection):
        work_count.append(worker)
        if len(work_count) > 1:
            retry_started_during_cleanup.append(not release_cleanup.is_set())
            worker._check_cancel()
            ready = worker._temp_dir / "retry.mp3"
            ready.write_bytes(b"retried download")
            return worker._place_file(ready, "clip", "mp3"), []
        (worker._temp_dir / "piece.part").write_bytes(b"resumable fragment")
        reached_work.set()
        assert finish_work.wait(4)
        if terminal == "cancelled":
            raise download_worker.CancelledError()
        path = folder / "clip.mp3"
        path.write_bytes(b"video")
        return path, []

    def held_cleanup(task_id, **kwargs):
        if not cleanup_entered.is_set():
            cleanup_entered.set()
            assert release_cleanup.wait(4)
        return real_cleanup(task_id, **kwargs)

    monkeypatch.setattr(download_worker.DownloadWorker, "_ensure_info", lambda _self: info)
    monkeypatch.setattr(download_worker.DownloadWorker, "_build_selection", lambda _self, _info: selection)
    monkeypatch.setattr(download_worker.DownloadWorker, "_verify_free_space", lambda *_args: None)
    monkeypatch.setattr(download_worker.DownloadWorker, "_settle_conflict", lambda *_args: None)
    monkeypatch.setattr(download_worker.DownloadWorker, "_run_video", run_video)
    monkeypatch.setattr(download_worker, "cleanup_task", held_cleanup)

    def extract(_self, _source, target, **_kwargs):
        target.write_bytes(b"concurrent conversion")
        return ConvertResult(True, target)

    monkeypatch.setattr(conversion_worker.Converter, "extract_audio", extract)
    task_id, error = manager.add("https://example.invalid/clip", media_info=info)
    try:
        assert not error
        qtbot.waitUntil(reached_work.is_set, timeout=2000)
        if terminal == "cancelled":
            manager.cancel(task_id)
        finish_work.set()
        qtbot.waitUntil(cleanup_entered.is_set, timeout=2500)
        qtbot.wait(50)
        if terminal == "finished":
            assert work_count[0].result == (str(folder / "clip.mp3"), []), (
                "shutdown cannot recover a committed result while cleanup is still running"
            )
        # The user starts local conversion before the cancelled download has
        # relinquished its temporary directory, then retries that same task.
        converter_source = tmp_path / "converter.input"
        converter_source.write_bytes(b"source")
        converter = conversion_worker.ConversionWorker(ConversionTask(
            source_path=str(converter_source), output_path=str(folder / "clip.mp3"),
        ), None, None)
        converter.run()
        accepted = manager.retry(task_id)
        qtbot.wait(50)
        assert not accepted, "Retry accepted while old worker still owns temp/<task_id>"
        assert not retry_started_during_cleanup
        release_cleanup.set()
        qtbot.waitUntil(lambda: manager.task(task_id).status.is_final, timeout=2500)
        if keep_partial:
            assert (work_count[0]._temp_dir / "piece.part").read_bytes() == b"resumable fragment"
        assert manager.retry(task_id), "Retry must become available after cleanup is complete"
        qtbot.waitUntil(lambda: manager.task(task_id).status.is_final, timeout=2500)
        assert all(not early for early in retry_started_during_cleanup)
        payloads = [file.read_bytes() for file in folder.glob("*.mp3")]
        assert b"concurrent conversion" in payloads, "retry overwrote the completed conversion"
        assert b"retried download" in payloads
    finally:
        release_cleanup.set()
        finish_work.set()
        for worker in list(manager._workers.values()):
            worker.cancel()
        manager.shutdown()
        assert manager._pool.waitForDone(4000)
        qtbot.waitUntil(lambda: manager.drained, timeout=4000)


def binaries_or_skip():
    ffmpeg, ffprobe = paths.find_binary("ffmpeg"), paths.find_binary("ffprobe")
    if ffmpeg is None or ffprobe is None:
        pytest.skip("real FFmpeg/FFprobe are not installed on this platform")
    return ffmpeg, ffprobe


@pytest.mark.parametrize("target_format", ["original", "m4a", "mp4"])
def test_audio_only_combined_input_really_removes_video(
    target_format, tmp_path, settings, monkeypatch,
):
    ffmpeg, ffprobe = binaries_or_skip()
    source = tmp_path / "combined.mp4"
    sample = Path(__file__).resolve().parents[1] / "media" / "mda_room_sample.mp4"
    subprocess.run(
        [str(ffmpeg), "-v", "error", "-i", str(sample), "-t", "0.4", "-c", "copy", str(source)],
        capture_output=True, check=True, timeout=15, **processes.quiet_kwargs(),
    )
    worker = worker_at(tmp_path / "out", settings, mode=DownloadMode.AUDIO_ONLY, audio_format=target_format)
    worker._temp_dir = tmp_path / "task"
    worker._temp_dir.mkdir()
    worker._ffmpeg = ffmpeg_service.FFmpegService(ffmpeg)
    from mediadl.media.ffprobe_service import FFprobeService
    worker._ffprobe = FFprobeService(ffprobe)
    worker._converter = download_worker.Converter(worker._ffmpeg, worker._ffprobe)
    fmt = MediaFormat(format_id="combined", extension="mp4", has_video=True, has_audio=True)
    monkeypatch.setattr(worker, "_download", lambda *_args, **_kwargs: source)
    output, _extras = worker._run_audio_only(MediaInfo(title="clip", formats=[fmt]), Selection(audio=fmt))
    probed = worker._ffprobe.probe(output)
    assert probed is not None and probed.has_audio
    assert not probed.has_video, "Audio only published the combined MP4 including its video stream"


@pytest.mark.parametrize("target_format", ["original", "m4a"])
def test_same_format_audio_normalization_is_applied(target_format, tmp_path, settings, monkeypatch):
    ffmpeg, ffprobe = binaries_or_skip()
    source = tmp_path / "quiet.m4a"
    subprocess.run(
        [str(ffmpeg), "-v", "error", "-f", "lavfi", "-i", "sine=frequency=440:duration=1",
         "-af", "volume=0.01", "-c:a", "aac", str(source)],
        capture_output=True, check=True, timeout=15, **processes.quiet_kwargs(),
    )
    worker = worker_at(tmp_path / "out", settings, mode=DownloadMode.AUDIO_ONLY,
                       audio_format=target_format, normalize_audio=True)
    worker._temp_dir = tmp_path / "task"
    worker._temp_dir.mkdir()
    from mediadl.media.ffprobe_service import FFprobeService
    worker._ffmpeg = ffmpeg_service.FFmpegService(ffmpeg)
    worker._ffprobe = FFprobeService(ffprobe)
    worker._converter = download_worker.Converter(worker._ffmpeg, worker._ffprobe)
    fmt = MediaFormat(format_id="audio", extension="m4a", has_audio=True)
    monkeypatch.setattr(worker, "_download", lambda *_args, **_kwargs: source)
    output, _ = worker._run_audio_only(MediaInfo(title="clip", formats=[fmt]), Selection(audio=fmt))
    measured = subprocess.run(
        [str(ffmpeg), "-hide_banner", "-i", str(output), "-af", "loudnorm=print_format=json",
         "-f", "null", "-"], capture_output=True, text=True, timeout=15,
        **processes.quiet_kwargs(),
    )
    # FFmpeg prints explanatory lines before its final loudnorm JSON object.
    payload, _ = json.JSONDecoder().raw_decode(measured.stderr[measured.stderr.rfind("{"):])
    assert -18 <= float(payload["input_i"]) <= -14, payload


@pytest.mark.parametrize("tool", ["ytdlp", "ffmpeg"])
def test_tool_cancel_cleans_descendant_after_leader_has_exited(tool, tmp_path, monkeypatch):
    """Real orphan retains inherited stdout; cancellation owns it beyond parent exit."""
    marker = tmp_path / "descendant.pid"
    child_script = "import time; time.sleep(30)"
    leader_script = (
        "import subprocess,sys,pathlib; "
        f"p=subprocess.Popen([sys.executable,'-u','-c',{child_script!r}]); "
        f"pathlib.Path({str(marker)!r}).write_text(str(p.pid)+'\\n')"
    )
    leaders = []

    def translate(command):
        if "--newline" in command or "-hide_banner" in command:
            return [sys.executable, "-u", "-c", leader_script]
        return None

    monkeypatch.setattr(ytdlp_cli, "binary", lambda: Path(sys.executable))
    redirect_native_tool(monkeypatch, processes, translate, lambda _command, child: leaders.append(child))
    cancel = threading.Event()
    results = []
    service = ffmpeg_service.FFmpegService(Path(sys.executable))
    watch_gate = threading.Event()
    original_watch = service._watch_stall

    def watch_after_leader_exit(*args):
        assert watch_gate.wait(4), "owned watchdog barrier was not released"
        original_watch(*args)

    if tool == "ffmpeg":
        monkeypatch.setattr(service, "_watch_stall", watch_after_leader_exit)

    def execute():
        if tool == "ytdlp":
            return ytdlp_cli.run_download([], cancelled=cancel.is_set, first_progress_timeout=0)
        return service.run([])

    request_cancel = cancel.set if tool == "ytdlp" else service.request_cancel
    thread, errors = start_thread(lambda: results.append(execute()))
    descendant = None
    try:
        deadline = time.monotonic() + 3
        child_pid = None
        while time.monotonic() < deadline:
            try:
                value = marker.read_text()
            except FileNotFoundError:
                value = ""
            # exists() can precede the producer's write. Require its complete
            # record so a partial PID never authorizes touching another process.
            if value.endswith("\n") and value[:-1].isdecimal():
                child_pid = int(value)
                break
            time.sleep(0.01)
        assert child_pid is not None, "owned descendant never published a complete PID"
        descendant = psutil.Process(child_pid)
        leaders[0].wait(timeout=2)
        request_cancel()
        watch_gate.set()
        thread.join(2)
        assert not thread.is_alive(), f"orphan still owns stdout and {tool} worker after cancel"
        try:
            finished = not descendant.is_running() or descendant.status() == psutil.STATUS_ZOMBIE
        except psutil.NoSuchProcess:
            # It exited between is_running() and status(): it is gone, which
            # is the expected result. Other psutil refusals still fail.
            finished = True
        assert finished, f"descendant {descendant.pid} survived the {tool} cancel"
    finally:
        request_cancel()
        watch_gate.set()
        if descendant is not None:
            with contextlib.suppress(psutil.Error):
                descendant.kill()
            with contextlib.suppress(psutil.Error):
                descendant.wait(timeout=3)
        for leader in leaders:
            if leader.poll() is None:
                leader.kill()
            leader.wait(timeout=3)
        assert_thread_stopped(thread, errors)


def test_exited_process_identity_never_authorizes_killing_a_reused_pid():
    """A stale Popen PID must not grant ownership over an unrelated live process."""
    spawn = getattr(processes, "popen_owned", subprocess.Popen)
    exited = spawn([sys.executable, "-c", "pass"], **processes.quiet_kwargs())
    exited.wait(timeout=3)
    original_pid = exited.pid
    unrelated = subprocess.Popen(
        [sys.executable, "-c", "import time;time.sleep(30)"], **processes.quiet_kwargs(),
    )
    try:
        # PID reuse cannot be requested from the OS. Substitute the stale
        # object's numeric PID while preserving its completed native identity.
        exited.pid = unrelated.pid
        processes.stop_tree(exited)
        assert unrelated.poll() is None, "stale numeric PID killed an unrelated process"
    finally:
        exited.pid = original_pid
        release = getattr(processes, "release_owned", None)
        if release is not None:
            release(exited)
        if unrelated.poll() is None:
            unrelated.kill()
        unrelated.wait(timeout=3)
