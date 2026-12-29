"""Round 5 critic check for cancellation after the main-file commit point."""

from __future__ import annotations

import errno
import threading
from pathlib import Path

from mediadl.core.models import DownloadOptions, DownloadTask, MediaInfo
from mediadl.downloader.download_worker import DownloadWorker
from mediadl.downloader.exceptions import CancelledError
from mediadl.downloader.format_selector import Selection


def test_cancel_after_main_file_commit_does_not_leave_an_untracked_result(
    tmp_path,
    settings,
):
    """Once the main file is visible, a sidecar must not turn Done into Cancelled.

    ``run()`` deliberately treats publication of the main file as the point
    after which a late Cancel cannot undo the task: otherwise Resume downloads
    the already saved movie again.  The new cancellation checks in the shared
    sidecar publisher reopen the same bug.  A cancel in the small interval
    between main-file publication and subtitle publication raises
    ``CancelledError`` while leaving the main file in Downloads, unreported and
    ready to be duplicated by the next Retry.
    """
    output = tmp_path / "Downloads"
    work = tmp_path / "work"
    work.mkdir()
    downloaded = work / "media.mp4"
    downloaded.write_bytes(b"video")
    subtitle = work / "subtitle-manual.ru.srt"
    subtitle.write_text("subtitle", encoding="utf-8")

    worker = DownloadWorker(
        DownloadTask(
            url="https://example.invalid/video",
            options=DownloadOptions(output_directory=str(output)),
        ),
        settings,
        None,
        None,
        None,
    )
    worker._temp_dir = work
    worker._download = lambda *_args, **_kwargs: downloaded
    worker._download_requested_subtitles = lambda: None
    worker._collect_subtitles = lambda: [subtitle]
    worker._save_side_files = lambda *_args: []

    publish_main = worker._move_to_output

    def publish_then_cancel(source, info, extension, selection):
        final = publish_main(source, info, extension, selection)
        worker.cancel()
        return final

    worker._move_to_output = publish_then_cancel

    final, extras = worker._run_video(
        MediaInfo(title="Clip"),
        Selection(container="mp4"),
    )

    assert final.read_bytes() == b"video"
    assert len(extras) == 1 and extras[0].read_text(encoding="utf-8") == "subtitle"
    assert not subtitle.exists()


def test_cancel_interrupts_a_cross_drive_copy_instead_of_waiting_for_the_file(
    tmp_path,
    settings,
    monkeypatch,
):
    """Cancel must be prompt while a large result is copied to another drive.

    Checking the flag only after ``shutil.copy2`` protects the old destination,
    but it still leaves the Cancel button apparently dead until every byte has
    crossed the drives.  For a multi-gigabyte movie that can take minutes.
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
    copying = threading.Event()

    def cross_drive(path: Path, destination: Path):
        if path == source:
            raise OSError(errno.EXDEV, "different drive")
        return real_replace(path, destination)

    real_open = Path.open

    class SlowSource:
        def __init__(self, stream):
            self.stream = stream

        def __enter__(self):
            return self

        def __exit__(self, *args):
            self.stream.close()

        def read(self, size=-1):
            chunk = self.stream.read(size)
            copying.set()
            worker._cancel.wait(1)
            return chunk

    def slow_source(path: Path, mode="r", *args, **kwargs):
        stream = real_open(path, mode, *args, **kwargs)
        if path == source and mode == "rb":
            return SlowSource(stream)
        return stream

    monkeypatch.setattr(Path, "replace", cross_drive)
    monkeypatch.setattr(Path, "open", slow_source)
    done = threading.Event()
    result: dict[str, object] = {}

    def publish() -> None:
        try:
            worker._publish_file(source, target)
        except Exception as error:
            result["error"] = error
        finally:
            done.set()

    thread = threading.Thread(target=publish, daemon=True)
    thread.start()
    assert copying.wait(1), "the cross-drive path was not exercised"
    worker.cancel()
    stopped_promptly = done.wait(0.5)
    thread.join(timeout=3)

    assert stopped_promptly, "Cancel waited for the entire cross-drive copy"
    assert isinstance(result.get("error"), CancelledError), result
    assert target.read_bytes() == b"previous video"
    assert source.read_bytes() == b"new video"
