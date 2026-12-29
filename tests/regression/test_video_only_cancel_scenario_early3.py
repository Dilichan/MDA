"""Round 3 critic checks for cancellation at the VIDEO_ONLY publish boundary."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from mediadl.core.models import DownloadMode, DownloadOptions, DownloadTask, MediaInfo
from mediadl.downloader.download_worker import DownloadWorker
from mediadl.downloader.exceptions import CancelledError
from mediadl.downloader.format_selector import Selection


def test_cancel_after_audio_removal_does_not_publish_the_file(tmp_path, settings):
    """A cancellation before Saving must win over a just-finished FFmpeg run.

    ``FFmpegService`` may finish successfully just as the user presses Cancel.
    Its result then has ``cancelled=False``, while the worker cancellation flag
    is already set.  VIDEO_ONLY checks only the former and moves the file to the
    user's Downloads folder, so the queue says Cancelled but a supposedly
    cancelled result is nevertheless published.
    """
    task = DownloadTask(
        url="https://example.invalid/video",
        options=DownloadOptions(
            mode=DownloadMode.VIDEO_ONLY,
            container="mp4",
            output_directory=str(tmp_path / "Downloads"),
        ),
    )
    worker = DownloadWorker(task, settings, None, None, None)
    worker._temp_dir = tmp_path / "work"
    worker._temp_dir.mkdir()
    downloaded = worker._temp_dir / "media.mp4"
    downloaded.write_bytes(b"video with audio")
    published: list[Path] = []

    worker._download = lambda *_args, **_kwargs: downloaded
    worker._download_requested_subtitles = lambda: None
    worker._ffprobe = SimpleNamespace(
        probe=lambda _path, **_kwargs: SimpleNamespace(has_audio=True)
    )

    def strip_audio(_source, output, **_kwargs):
        output.write_bytes(b"video only")
        # Simulate the real race: FFmpeg has exited zero, then Cancel arrives
        # before the worker advances to Saving.
        worker.cancel()
        return SimpleNamespace(success=True, cancelled=False, error="")

    worker._converter = SimpleNamespace(strip_audio=strip_audio)
    worker._collect_subtitles = lambda: []
    worker._save_side_files = lambda *_args: []

    def publish(source, *_args):
        published.append(Path(source))
        return Path(source)

    worker._move_to_output = publish

    with pytest.raises(CancelledError):
        worker._run_video(MediaInfo(title="Clip"), Selection(container="mp4"))

    assert published == []
