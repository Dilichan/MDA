"""Round 1 critic checks for the Windows download pipeline."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from mediadl.core.models import DownloadMode, DownloadOptions, DownloadTask, MediaInfo
from mediadl.downloader.download_worker import DownloadWorker
from mediadl.downloader.exceptions import DownloadError
from mediadl.downloader.format_selector import Selection


def test_video_without_audio_is_not_reported_complete_when_audio_removal_fails(
    tmp_path, settings
):
    """Key requirement: ``Video without audio`` must never publish audio.

    If FFmpeg rejects the downloaded stream, ``download_worker.py:540-558``
    emits a warning but then saves the original file and completes the task.
    The user sees ``Done`` and receives exactly the track they deselected.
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
    downloaded.write_bytes(b"video and an audio track")

    worker._download = lambda *_args, **_kwargs: downloaded
    worker._download_requested_subtitles = lambda: None
    worker._ffprobe = SimpleNamespace(
        probe=lambda _path, **_kwargs: SimpleNamespace(has_audio=True)
    )
    worker._converter = SimpleNamespace(
        strip_audio=lambda *_args, **_kwargs: SimpleNamespace(
            success=False, cancelled=False, error="invalid stream"
        )
    )
    worker._collect_subtitles = lambda: []
    worker._save_side_files = lambda *_args: []
    worker._move_to_output = lambda source, *_args: Path(source)

    with pytest.raises(DownloadError, match=r"audio|звук|дорожк"):
        worker._run_video(MediaInfo(title="Clip"), Selection(container="mp4"))
