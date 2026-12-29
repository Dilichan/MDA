"""Round 4 critic check for cancellation during result publication."""

from __future__ import annotations

import errno
import threading
from pathlib import Path

import pytest

from mediadl.core.models import DownloadMode, DownloadOptions, DownloadTask, MediaInfo
from mediadl.downloader.download_worker import DownloadWorker
from mediadl.downloader.exceptions import CancelledError
from mediadl.downloader.format_selector import Selection


class _BlockingProbe:
    def __init__(self) -> None:
        self.entered = threading.Event()
        self.cleanup = threading.Event()
        self.stop: threading.Event | None = None

    def probe(self, _path: Path, *, stop: threading.Event | None = None):
        self.stop = stop
        self.entered.set()
        (stop or self.cleanup).wait(2)
        return None


def test_cancel_stops_video_only_ffprobe_immediately(tmp_path, settings):
    """Video-only probing must observe the worker's cancellation event.

    FFprobe has a 60-second deadline and already accepts a stop event, but the
    VIDEO_ONLY path does not pass it.  Consequently Cancel appears ignored
    while a damaged or locked media file is being inspected, then the task can
    surface an FFprobe error instead of becoming Cancelled.
    """
    worker = DownloadWorker(
        DownloadTask(
            url="https://example.invalid/video",
            options=DownloadOptions(
                mode=DownloadMode.VIDEO_ONLY,
                container="mp4",
                output_directory=str(tmp_path / "Downloads"),
            ),
        ),
        settings,
        None,
        None,
        None,
    )
    worker._temp_dir = tmp_path / "work"
    worker._temp_dir.mkdir()
    downloaded = worker._temp_dir / "media.mp4"
    downloaded.write_bytes(b"video")
    worker._download = lambda *_args, **_kwargs: downloaded
    worker._download_requested_subtitles = lambda: None
    probe = _BlockingProbe()
    worker._ffprobe = probe

    done = threading.Event()
    result: dict[str, object] = {}

    def run() -> None:
        try:
            worker._run_video(MediaInfo(title="Clip"), Selection(container="mp4"))
        except Exception as error:
            result["error"] = error
        finally:
            done.set()

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    assert probe.entered.wait(1), "the VIDEO_ONLY worker never reached FFprobe"
    worker.cancel()
    stopped_promptly = done.wait(0.5)
    if not stopped_promptly:
        probe.cleanup.set()
    thread.join(timeout=2)

    assert stopped_promptly, "Cancel did not stop the VIDEO_ONLY FFprobe call"
    assert probe.stop is worker._cancel
    assert isinstance(result.get("error"), CancelledError), result


def test_cancel_during_cross_drive_copy_does_not_replace_destination(
    tmp_path,
    settings,
    monkeypatch,
):
    """Cancel remains meaningful while the UI says ``Saving``.

    On another drive publication first copies the complete video to a hidden
    sibling and only then atomically replaces the visible destination.  That
    copy can take minutes.  If Cancel is pressed during it, the current code
    still performs the final replace and the queue later calls the task Done.
    """
    worker = DownloadWorker(
        DownloadTask(
            url="https://example.invalid/video",
            options=DownloadOptions(output_directory=str(tmp_path)),
        ),
        settings,
        None,
        None,
        None,
    )
    source = tmp_path / "work" / "new.mp4"
    source.parent.mkdir()
    source.write_bytes(b"new video")
    target = tmp_path / "video.mp4"
    target.write_bytes(b"previous video")
    real_replace = Path.replace
    real_copy = worker._copy_for_publish

    def replace(path: Path, destination: Path):
        if path == source:
            raise OSError(errno.EXDEV, "different drive")
        return real_replace(path, destination)

    def copy_then_cancel(src, destination, *, cancellable):
        copied = real_copy(src, destination, cancellable=cancellable)
        worker.cancel()
        return copied

    monkeypatch.setattr(Path, "replace", replace)
    monkeypatch.setattr(worker, "_copy_for_publish", copy_then_cancel)

    with pytest.raises(CancelledError):
        worker._publish_file(source, target)

    assert target.read_bytes() == b"previous video"
    assert source.read_bytes() == b"new video"
    assert not list(tmp_path.glob(".*.mda-part"))
