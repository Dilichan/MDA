"""A new room clip must not race retirement of the previously watched copy."""

from __future__ import annotations

import threading
from types import SimpleNamespace

from mediadl.watch import fragmented, pinned_http
from tests.unit.test_round4_cowatch import pump_until, remote
from tests.unit.test_round7_cowatch import GB, sparse_file
from tests.unit.test_security_boundaries import load_security_source


def test_next_clip_reclaims_watched_copy_before_admission_while_old_cleanup_waits(
    request, tmp_path, monkeypatch, settings, qapp,
):
    source = load_security_source(
        request, tmp_path, monkeypatch, "src/mediadl/watch/local_copy.py",
        "mediadl.watch.cache_admission_under_test",
    )
    monkeypatch.setattr(source, "copies_root", lambda: tmp_path / "copies")
    monkeypatch.setattr(source, "partials_root", lambda: tmp_path / "partials")
    capacity = 7 * GB

    def disk_usage(_folder):
        used = sum(item.stat().st_size for item in tmp_path.rglob("*") if item.is_file())
        return SimpleNamespace(total=capacity, used=used, free=max(0, capacity - used))

    monkeypatch.setattr(fragmented, "shutil", SimpleNamespace(disk_usage=disk_usage))
    monkeypatch.setattr(pinned_http, "probe_file", lambda *_args, **_kwargs: remote(3 * GB))
    stop_ranges = threading.Event()

    def held_range(*_args, **_kwargs):
        assert stop_ranges.wait(20), "fixture range was not retired"
        raise pinned_http.Stopped

    monkeypatch.setattr(pinned_http, "read_range", held_range)
    cleanup_entered, release_cleanup = threading.Event(), threading.Event()
    clean_pending = source.LocalCopy._clean_pending

    def held_cleanup(owner):
        cleanup_entered.set()
        assert release_cleanup.wait(20), "fixture cleanup was not released"
        clean_pending(owner)

    monkeypatch.setattr(source.LocalCopy, "_clean_pending", held_cleanup)
    film_url = "https://example.com/media/ACDEFG/0005eeee/film.mp4"
    episode_url = "https://example.com/media/ACDEFG/0006ffff/episode.mp4"
    folder = source.new_copy_dir()
    film = sparse_file(folder / "film.mp4", 5 * GB)
    source.remember_copy(folder, film, film_url, "Watched film")
    previous_owner = source._FolderLease(folder)
    owner = source.LocalCopy(settings)
    failures, attached = [], []
    owner.failed.connect(failures.append)
    try:
        owner.fetch(film_url, pin="")
        assert pump_until(lambda: bool(owner.path) and cleanup_entered.is_set(), 5)
        assert owner.path == str(film)
        previous_owner.close()
        owner.fetch(episode_url, pin="")
        assert pump_until(lambda: bool(failures) or owner._stream is not None, 10)
        attached.append(owner._stream is not None)
        assert not release_cleanup.is_set(), "old cleanup completed before admission was tested"
    finally:
        previous_owner.close()
        release_cleanup.set()
        stop_ranges.set()
        owner.cancel()
        owner.release()
        owner.begin_shutdown()
        assert pump_until(lambda: owner.drained, 5)
    assert not failures and attached == [True], failures
