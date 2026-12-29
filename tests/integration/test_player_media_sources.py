"""Selected parent files, subtitle siblings and exact live fragment ownership."""
from __future__ import annotations

import os
import threading
from contextlib import ExitStack

import pytest

from mediadl.watch import fragmented, player_sources
from mediadl.watch.pinned_http import RemoteFile


def test_selected_file_remains_exact_across_publish_rename_and_replacement(tmp_path):
    with ExitStack() as stack:
        path, published = tmp_path / "clip.mp4", tmp_path / "published.mp4"
        original = b"the selected file bytes"
        path.write_bytes(original)
        source = player_sources.FileSource(path)
        stack.callback(source.close)
        path.rename(published)  # Windows must permit publish while playing.
        path.write_bytes(b"a different file at the old name")
        assert source.size == len(original)
        assert source.read(0, len(original), lambda: False) == original
        assert path.read_bytes() != original and published.read_bytes() == original
        with pytest.raises(InterruptedError):
            source.read(0, 4, lambda: True)


def test_file_truncated_after_tail_read_is_an_error_instead_of_successful_short_data(tmp_path):
    with ExitStack() as stack:
        path = tmp_path / "changing-video.bin"
        original = bytes(range(256)) * 4
        path.write_bytes(original)
        source = player_sources.FileSource(path)
        stack.callback(source.close)
        assert source.read(len(original) - 32, 32, lambda: False) == original[-32:]
        # The pinned regular file stays the same object, but another writer
        # reduces its content after the decoder already read the old tail.
        with path.open("r+b") as writer:
            writer.truncate(200)
        assert source.size == len(original)
        with pytest.raises(OSError):
            source.read(0, 500, lambda: False)


@pytest.mark.parametrize("source", [
    "https://example.invalid/remote.mp4", "http://127.0.0.1:19001/foreign/media",
    "file:///ungranted/video.mp4", "av://lavfi:testsrc2", "mda://" + "a" * 32,
    "relative-video.mp4",
])
def test_unregistered_url_or_relative_source_is_not_fetched_or_opened(source):
    with pytest.raises(OSError):
        player_sources.open_source(source)


def test_sidecar_selection_preserves_language_and_excludes_unrelated_or_oversized_files(tmp_path):
    movie = tmp_path / "clip.mp4"
    movie.write_bytes(b"selected video")
    for name in ("clip.srt", "clip.ru.srt", "clip.en.ass", "other.srt", "clip-other.srt", "clip.ru.txt"):
        (tmp_path / name).write_bytes(name.encode())
    with (tmp_path / "clip.huge.srt").open("wb") as large:
        large.truncate(16 * 1024 * 1024 + 1)
    selected = []
    try:
        selected = player_sources.open_sidecars(str(movie), lambda: False)
        assert [tail for _source, tail in selected] == ["sub.en.ass", "sub.ru.srt", "sub.srt"]
        assert [source.read(0, source.size, lambda: False) for source, _tail in selected] == [
            b"clip.en.ass", b"clip.ru.srt", b"clip.srt",
        ]
    finally:
        for source, _tail in selected:
            source.close()


def test_sidecar_budget_and_cancellation_close_every_parent_pin(tmp_path, monkeypatch):
    movie = tmp_path / "clip.mp4"
    movie.write_bytes(b"selected video")
    for index in range(24):
        (tmp_path / f"clip.lang{index:02d}.srt").write_bytes(b"owned subtitle")
    real = player_sources.FileSource
    opened, closed = [], []

    class Source(real):
        def __init__(self, path):
            super().__init__(path)
            opened.append(self)

        def close(self):
            super().close()
            closed.append(self)

    monkeypatch.setattr(player_sources, "FileSource", Source)
    selected = player_sources.open_sidecars(str(movie), lambda: False)
    assert len(selected) == len(opened) == 16
    for source, _tail in selected:
        source.close()
    assert len(closed) == len(opened)
    opened.clear()
    closed.clear()
    with pytest.raises(InterruptedError):
        player_sources.open_sidecars(str(movie), lambda: len(opened) >= 2)
    assert len(opened) == len(closed) == 2


def test_fragment_url_resolution_belongs_only_to_its_live_exact_owner(tmp_path, monkeypatch):
    monkeypatch.setattr(fragmented.pinned_http, "probe_file", lambda *_args, **_kwargs:
                        RemoteFile(32, "owned-etag", "video/mp4"))
    owner = None
    try:
        owner = fragmented.FragmentedMedia(
            "https://example.invalid/owned", tmp_path / "chunks", "owned-fingerprint",
            stopped=lambda: False,
        )
        url = owner.playback_url
        source = player_sources.open_source(url)
        try:
            assert isinstance(source, player_sources.FragmentSource) and source.size == 32
            owner.store.write(0, b"s" * 32)
            assert source.read(0, 32, lambda: False) == b"s" * 32
            # Similar-looking loopback URLs are never fetched by the broker.
            with pytest.raises(OSError):
                player_sources.open_source(url + "?foreign=true")
        finally:
            source.close()
        owner.begin_shutdown()
        assert fragmented.playback_store(url) is None
        with pytest.raises(OSError):
            player_sources.open_source(url)
    finally:
        if owner is not None:
            owner.begin_shutdown()
            assert owner.drained


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="POSIX special-file refusal")
def test_special_file_is_rejected_without_waiting_for_a_fifo_writer(tmp_path):
    path = tmp_path / "not-a-regular-file"
    os.mkfifo(path)
    finished, outcome = threading.Event(), []

    def check():
        try:
            source = player_sources.FileSource(path)
        except OSError:
            outcome.append("refused")
        else:
            source.close()
            outcome.append("opened")
        finally:
            finished.set()

    worker = threading.Thread(target=check)
    worker.start()
    try:
        assert finished.wait(.5), "opening a FIFO blocked source preparation"
    finally:
        # Safety only: wake an incorrectly blocking open, without leaving a
        # worker alive after the assertion. O_NONBLOCK avoids another wait.
        if worker.is_alive():
            descriptor = os.open(path, os.O_WRONLY | os.O_NONBLOCK)
            os.close(descriptor)
        worker.join(2)
        assert not worker.is_alive()
    assert outcome == ["refused"]
