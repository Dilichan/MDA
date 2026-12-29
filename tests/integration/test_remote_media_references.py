"""Real FFprobe/libmpv must not follow a hostile file's secondary references."""

from __future__ import annotations

import ctypes
import ctypes.util
import inspect
import shutil
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from types import SimpleNamespace

import pytest

from tests.unit.test_remote_media_boundaries import hostile_revision as hostile_revision
from tests.unit.test_remote_media_boundaries import immutable_module

SAMPLE = Path(__file__).resolve().parents[1] / "media/mda_room_sample.mp4"


@pytest.fixture
def trap():
    paths = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            paths.append(self.path)
            payload = b"runner-only media trap; no user data"
            self.send_response(200)
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, *_args):
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": .02}, daemon=True)
    thread.start()
    try:
        yield SimpleNamespace(url=f"http://127.0.0.1:{server.server_port}/runner-only.mp4", paths=paths)
    finally:
        server.shutdown()
        server.server_close()
        thread.join(2)
        assert not thread.is_alive()


def manifest(tmp_path, trap, kind):
    # A .mp4 extension is deliberately false: type must be checked from bytes.
    file = tmp_path / "downloaded.mp4"
    if kind == "concat":
        shutil.copyfile(SAMPLE, tmp_path / "safe-child.mp4")
        body = "ffconcat version 1.0\nfile 'safe-child.mp4'\n"
    elif kind == "hls":
        body = "#EXTM3U\n#EXT-X-VERSION:3\n#EXT-X-TARGETDURATION:2\n#EXTINF:2,\n" + trap.url + "\n#EXT-X-ENDLIST\n"
    else:
        body = "#EXTM3U\n" + trap.url + "\n"
    file.write_text(body, encoding="utf-8")
    return file


@pytest.mark.parametrize("kind", ["hls", "m3u", "concat"])
def test_flat_file_probe_rejects_playlist_disguised_as_mp4_without_a_request(
    kind, tmp_path, monkeypatch, trap,
):
    from mediadl.media import ffprobe_service

    module = immutable_module("mediadl.media._hostile_baseline_probe", "media/ffprobe_service.py",
                              ffprobe_service, tmp_path, monkeypatch)
    options = {"flat_media": True} if "flat_media" in inspect.signature(module.FFprobeService).parameters else {}
    service = module.FFprobeService(**options)
    if not service.available:
        pytest.skip("real FFprobe is unavailable")
    benign = service.probe(SAMPLE, timeout=10)
    assert benign and benign.has_video and benign.has_audio, "input guard disabled legitimate flat media"
    result = service.probe(manifest(tmp_path, trap, kind), timeout=5)
    assert result is None
    assert trap.paths == [], "probe followed a room-controlled secondary URL"


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="real libmpv is exercised in Linux Docker")
@pytest.mark.parametrize("kind", ["hls", "m3u"])
def test_real_mpv_refuses_secondary_http_reference_from_disguised_media(
    kind, tmp_path, monkeypatch, trap,
):
    from mediadl.watch import player

    library = ctypes.util.find_library("mpv")
    if not library:
        pytest.skip("real libmpv is unavailable")
    module = immutable_module("mediadl.watch._hostile_baseline_player", "watch/player.py",
                              player, tmp_path, monkeypatch)
    monkeypatch.setattr(module, "_load_library", lambda: ctypes.CDLL(library))
    handle = module.MpvHandle(vo="null", ao="null", hwdec="no", pause="yes")

    def wait_event(event):
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            if event in handle.events():
                return
            time.sleep(.005)
        pytest.fail(f"real libmpv did not deliver event {event}")

    try:
        assert handle.command("loadfile", str(SAMPLE), "replace")
        wait_event(module.MPV_EVENT_FILE_LOADED)
        assert handle.number("duration") > 200
        assert handle.command("stop")
        wait_event(7)  # stable libmpv ABI: MPV_EVENT_END_FILE
        handle.events()
        assert handle.command("loadfile", str(manifest(tmp_path, trap, kind)), "replace")
        wait_event(7)
        assert trap.paths == [], "libmpv followed a room-controlled secondary URL"
    finally:
        handle.close()
