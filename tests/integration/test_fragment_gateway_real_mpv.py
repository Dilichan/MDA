"""Настоящий libmpv ждёт недостающий фрагмент, а не объявляет ложный EOF."""

from __future__ import annotations

import ctypes
import ctypes.util
import secrets
import shutil
import subprocess
import sys
import threading
import time

import pytest
from PySide6.QtCore import QCoreApplication

from mediadl.watch import player
from mediadl.watch.fragmented import ChunkStore, _Gateway
from mediadl.watch.pinned_http import RemoteFile


@pytest.mark.integration
@pytest.mark.ffmpeg
def test_room_gateway_stall_is_buffering_until_fragment_arrives(tmp_path, monkeypatch):
    """MpvPlayer→libmpv→HTTP→ChunkStore: пауза сети, докачка, настоящий конец.

    Обычный сетевой timeout ускорен до 0.2 с; комнатный load обязан отключить
    его сам. Никакие флаги готовности/позиции mpv тест не подделывает.
    """
    ffmpeg = shutil.which("ffmpeg")
    library = ctypes.util.find_library("mpv") if sys.platform.startswith("linux") else None
    if not ffmpeg or not library:
        pytest.skip("Нужны Linux libmpv и ffmpeg")
    movie = tmp_path / "fragment-stall.mp4"
    subprocess.run(
        [ffmpeg, "-hide_banner", "-loglevel", "error", "-f", "lavfi", "-i",
         "testsrc2=size=320x180:rate=24", "-t", "12", "-c:v", "libx264",
         "-preset", "ultrafast", "-b:v", "800k", "-movflags", "+faststart", str(movie)],
        check=True, capture_output=True, timeout=30,
    )
    data = movie.read_bytes()
    store = ChunkStore(
        tmp_path / "chunks", "https://example.invalid/video",
        RemoteFile(len(data), "fixture-etag", "video/mp4"), chunk_size=64 * 1024,
    )
    initial = 4
    for index in range(initial):
        store.write(index, data[store.start(index):store.end(index)])
    waiting = threading.Event()
    store.set_reader_demand(lambda index: waiting.set() if index >= initial else None)
    token = secrets.token_urlsafe(24)
    gateway = _Gateway(store, token)
    thread = threading.Thread(target=gateway.serve_forever, daemon=True)
    thread.start()
    monkeypatch.setattr(player, "_load_library", lambda: ctypes.CDLL(library))
    app = QCoreApplication.instance() or QCoreApplication([])
    playback = player.MpvPlayer(**{
        "vo": "null", "ao": "null", "hwdec": "no",
        "network-timeout": "0.2", "stream-lavf-o": "reconnect_delay_max=0",
        "cache-pause-wait": "0.2",
    })
    try:
        playback.load(f"http://127.0.0.1:{gateway.server_port}/{token}/media")
        playback.set_paused(False)
        deadline = time.monotonic() + 10
        while not waiting.is_set() and time.monotonic() < deadline:
            app.processEvents()
            time.sleep(.01)
        assert waiting.is_set(), "mpv не запросил недостающий фрагмент"
        deadline = time.monotonic() + 5
        saw_buffering = False
        while time.monotonic() < deadline:
            app.processEvents()
            saw_buffering |= playback.buffering
            assert not playback.finished, f"Ложный EOF {playback.position}/{playback.duration}"
            time.sleep(.02)
        assert saw_buffering, "Недостающий фрагмент не отражён как буферизация"
        for index in range(initial, store.count):
            store.write(index, data[store.start(index):store.end(index)])
        deadline = time.monotonic() + 18
        while not playback.finished and time.monotonic() < deadline:
            app.processEvents()
            time.sleep(.02)
        assert playback.finished, "После докачки просмотр не продолжился до конца"
        assert playback.position >= 11.5, "EOF должен означать конец 12-секундного ролика"
    finally:
        store.stop()
        playback.shutdown()
        gateway.shutdown()
        gateway.server_close()
        thread.join(timeout=2)
