"""A live copy owner releases a retired real gateway after physical close."""

from __future__ import annotations

import gc
import os
import threading
import weakref

from PySide6.QtCore import QCoreApplication, QEvent, QTimer

URL = "https://example.invalid/media/ABCDEF/abcdef/room.mp4"
PAYLOAD = b"owned retired gateway bytes"
CHILD_FLAG = "MDA_LOCAL_COPY_RETIREMENT_CHILD"


def test_live_idle_owner_releases_a_retired_stream_after_its_native_close(
    request, tmp_path, monkeypatch, settings, qtbot,
):
    if os.environ.get(CHILD_FLAG) != "1":
        from tests.unit.isolated_child import run_isolated_child

        run_isolated_child(
            __file__, request.node.name, tmp_path, timeout=25,
            env={**os.environ, CHILD_FLAG: "1"},
        )
        return

    from mediadl.watch import fragmented, local_copy, pinned_http

    monkeypatch.setattr(local_copy, "copies_root", lambda: tmp_path / "copies")
    monkeypatch.setattr(local_copy, "partials_root", lambda: tmp_path / "partials")
    remote = pinned_http.RemoteFile(
        size=len(PAYLOAD), etag='"retirement"', content_type="video/mp4",
    )
    monkeypatch.setattr(pinned_http, "probe_file", lambda *_args, **_kwargs: remote)
    monkeypatch.setattr(
        pinned_http, "read_range",
        lambda _url, _pin, start, finish, **_kwargs: PAYLOAD[start:finish + 1],
    )
    close_entered, close_release, close_returned = (
        threading.Event(), threading.Event(), threading.Event(),
    )
    native_close = fragmented.FragmentedMedia._close_gateway

    def held_close(media):
        close_entered.set()
        assert close_release.wait(8), "native close gate was not explicitly released"
        native_close(media)
        close_returned.set()

    monkeypatch.setattr(fragmented.FragmentedMedia, "_close_gateway", held_close)
    owner = local_copy.LocalCopy(settings)
    collected = threading.Event()
    beats = []
    pulse = QTimer()
    pulse.setInterval(2)
    pulse.timeout.connect(lambda: beats.append(threading.get_ident()))
    gui = threading.get_ident()
    try:
        owner.fetch(URL, pin="")
        qtbot.waitUntil(
            lambda: bool(owner.path) and owner.active_workers == 0
            and not owner._live_signals and owner._pool.waitForDone(0),
            timeout=4000,
        )
        assert owner._stream is not None
        stream_ref = weakref.ref(owner._stream)
        weakref.finalize(owner._stream, collected.set)
        assert owner._stream.store.data.read_bytes() == PAYLOAD
        owner.release()
        qtbot.waitUntil(close_entered.is_set, timeout=2000)
        assert owner._stream is None and not owner._shutdown_started
        assert stream_ref() is not None and not stream_ref().drained
        pulse.start()
        qtbot.waitUntil(lambda: len(beats) >= 3, timeout=1000)
        assert all(thread == gui for thread in beats)
        assert not close_returned.is_set() and not collected.is_set()
        close_release.set()

        def physically_closed():
            media = stream_ref()
            return close_returned.is_set() and (media is None or media.drained)

        qtbot.waitUntil(physically_closed, timeout=3000)
        assert owner.active_workers == 0 and owner._pool.waitForDone(0)
        assert not owner._live_signals and not owner._shutdown_started

        def released_without_another_owner_command():
            QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
            gc.collect()
            return collected.is_set()

        # Polling owner.drained would prune its private retirement set and
        # hide a live idle owner's missing physical-completion notification.
        qtbot.waitUntil(released_without_another_owner_command, timeout=2000)
        assert stream_ref() is None, "live idle LocalCopy retained a physically closed gateway"
    finally:
        close_release.set()
        pulse.stop()
        owner.shutdown()
        qtbot.waitUntil(lambda: owner.drained, timeout=4000)
