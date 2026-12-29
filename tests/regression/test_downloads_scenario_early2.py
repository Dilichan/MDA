"""Round 2 critic checks for download-output guarantees."""

from __future__ import annotations

from pathlib import Path

import pytest

from mediadl.core.models import DownloadMode, DownloadOptions, DownloadTask, MediaInfo
from mediadl.downloader.download_worker import DownloadWorker
from mediadl.downloader.exceptions import DownloadError
from mediadl.downloader.format_selector import Selection


def test_video_without_audio_is_not_published_when_audio_cannot_be_inspected(
    tmp_path, settings
):
    """A failed FFprobe must not turn ``Video only`` into video with audio.

    ``download_worker.py`` strips sound only when FFprobe positively reports an
    audio stream.  FFprobe deliberately returns ``None`` for a timeout, a
    missing executable, invalid output, or an unreadable container.  The worker
    currently treats all of those as "there is no audio" and publishes the
    unverified original while the queue says Done.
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
    downloaded.write_bytes(b"unverified video which can still contain audio")

    worker._download = lambda *_args, **_kwargs: downloaded
    worker._download_requested_subtitles = lambda: None
    worker._ffprobe = type(
        "UnreadableProbe",
        (),
        {"probe": lambda _self, _path, **_kwargs: None},
    )()
    worker._collect_subtitles = lambda: []
    worker._save_side_files = lambda *_args: []
    worker._move_to_output = lambda source, *_args: Path(source)

    with pytest.raises(DownloadError, match=r"провер|аудио|звук|дорожк"):
        worker._run_video(MediaInfo(title="Clip"), Selection(container="mp4"))
