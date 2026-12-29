"""Скорость канала при фрагментарной загрузке считается по всем пришедшим байтам.

По этой скорости комната выбирает стартовое окно самого медленного участника,
и замер фиксируется на весь старт. Ошибка в нём не видна как поломка — она
видна как лишняя минута ожидания перед каждым роликом.
"""

from __future__ import annotations

import threading
from pathlib import Path

from mediadl.watch import fragmented, pinned_http


def test_speed_counts_bytes_still_in_flight(tmp_path: Path, monkeypatch):
    """Ключевое требование: скорость — весь канал, а не одни законченные фрагменты.

    Два потока качают параллельно. К концу первого фрагмента второй уже
    наполовину пришёл, но замер по законченным фрагментам его не видел и
    выходил вдвое ниже канала. На живом стенде: канал 107 КБ/с, замер 54,
    окно 12 МиБ из 14 вместо 8 — и старт на полминуты позже.
    """
    now = [0.0]
    monkeypatch.setattr(fragmented, "_clock", lambda: now[0])
    content = bytes(range(8))
    store = fragmented.ChunkStore(
        tmp_path / "partial",
        "https://one.test/media/a",
        pinned_http.RemoteFile(size=len(content), etag='"clip-v1"', content_type="video/mp4"),
        chunk_size=4,
    )
    halves = threading.Barrier(2)
    first_written = threading.Event()

    def take_range(_url, _fingerprint, start, end, *, on_bytes=None, **_rest):
        on_bytes(2)
        halves.wait(timeout=3)  # оба фрагмента пришли наполовину
        now[0] = 1.0            # и прошла ровно секунда
        if start != 0:
            first_written.wait(timeout=3)
        on_bytes(2)
        return content[start : end + 1]

    maps: list[fragmented.DownloadMap] = []

    def written(snapshot: fragmented.DownloadMap) -> bool:
        # На диске — по карте; `downloaded` считает и байты в пути.
        return (0, 4) in snapshot.ranges

    def seen(snapshot: fragmented.DownloadMap) -> None:
        maps.append(snapshot)
        if written(snapshot):
            first_written.set()

    monkeypatch.setattr(pinned_http, "read_range", take_range)
    scheduler = fragmented.ChunkScheduler(store, "", lambda: False, seen, None)

    scheduler.start()
    try:
        assert first_written.wait(timeout=5), "первый фрагмент так и не записан"
    finally:
        scheduler.stop()

    first = next(snapshot for snapshot in maps if written(snapshot))
    # За секунду пришло шесть байт: четыре дописанных и два в пути.
    assert first.speed == 6, f"замер {first.speed} байт/с вместо 6"
