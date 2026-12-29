"""Actual private media transport with independently invoked libmpv callbacks.

No decoder or window is created inside pytest. Both Windows overlapped pipes
and Linux socketpairs use the production channel; callback fields are read
using the separately declared upstream C ABI from tests.unit.mpv_stream_abi.
Cleanup is registered before the first channel, worker or source allocation.
"""
from __future__ import annotations

import ctypes
import ctypes.util
import hashlib
import json
import os
import shutil
import struct
import sys
import threading
import time
from contextlib import ExitStack
from pathlib import Path

import psutil
import pytest

from tests.unit.mpv_stream_abi import Library

HEADER = struct.Struct("<BIIQI")
OPEN, READ, CANCEL, CLOSE, DATA, ERROR = range(1, 7)
LIMIT = 1024 * 1024


def eventually(predicate, timeout=3.0):
    deadline = time.monotonic() + timeout
    while not predicate():
        assert time.monotonic() < deadline, "owned media operation did not acknowledge completion"
        time.sleep(.005)


class Source:
    def __init__(self, data=b"owned media bytes", *, size=None, ready=True):
        self.data, self.size = data, len(data) if size is None else size
        self.available = ready
        self.condition = threading.Condition()
        self.entered = threading.Event()
        self.exited = threading.Event()
        self.close_count = 0
        self.active = 0
        self.short = self.broken = False

    def read(self, offset, length, stopped):
        with self.condition:
            self.active += 1
            self.entered.set()
            try:
                while not self.available and not stopped():
                    self.condition.wait()
                if stopped() or self.broken:
                    raise OSError("owned source unavailable")
                if self.short:
                    return b""
                return bytes(self.data[(offset + i) % len(self.data)] for i in range(length))
            finally:
                self.active -= 1
                self.exited.set()

    def release(self):
        with self.condition:
            self.available = True
            self.condition.notify_all()

    def wake(self):
        with self.condition:
            self.condition.notify_all()

    def close(self):
        assert not self.active, "source closed while a byte read still owned it"
        self.close_count += 1
        assert self.close_count == 1, "byte source closed twice"


class MediaCase:
    def __init__(self, request):
        self.stack = ExitStack()
        self.brokers, self.clients, self.channels, self.readers = [], [], [], []
        self.failures = []
        request.addfinalizer(self.close)

    def pair(self):
        from mediadl.watch import player_channel

        pair = player_channel.create_pair()
        # Stack cleanup is in place before allocation. Transfer exact ends
        # immediately: Windows child is a CRT fd, Duplex owns a native handle.
        parent = player_channel.Duplex(pair.parent)
        self.channels.append(parent)
        try:
            if sys.platform == "win32":
                import _winapi
                import msvcrt

                raw = _winapi.DuplicateHandle(
                    _winapi.GetCurrentProcess(), msvcrt.get_osfhandle(pair.child),
                    _winapi.GetCurrentProcess(), 0, False, 2,
                )
                child = player_channel.Duplex(raw)
                os.close(pair.child)
            else:
                child = player_channel.Duplex(pair.child)
            self.channels.append(child)
            return parent, child
        except BaseException:
            parent.close()
            raise

    def broker(self):
        from mediadl.watch.player_media import MediaBroker

        parent, peer = self.pair()
        owner = MediaBroker(parent, on_failure=lambda: self.failures.append("protocol failure"))
        self.brokers.append(owner)
        return owner, peer

    def connected(self, source, *, label="source", library=None, tail=""):
        from mediadl.watch.player_media import MediaClient

        broker, peer = self.broker()
        description = broker.register(label, source, tail)
        client = MediaClient(peer)
        self.clients.append(client)
        client.configure([description])
        library = library or Library()
        client.install(library, 0x123456789)
        return broker, client, library, description

    def read(self, info, count):
        outcome, done = {}, threading.Event()
        buffer = ctypes.create_string_buffer(count)

        def work():
            try:
                outcome["count"] = info.read(info.cookie, buffer, count)
                outcome["bytes"] = buffer.raw[:max(0, outcome["count"])]
            finally:
                done.set()

        thread = threading.Thread(target=work, name="test-owned-media-read")
        self.readers.append(thread)
        thread.start()
        return outcome, done

    def close(self):
        for client in self.clients:
            client.close()
        for broker in self.brokers:
            broker.close()
        for channel in self.channels:
            channel.close()
        for reader in self.readers:
            reader.join(3)
            assert not reader.is_alive(), "libmpv callback survived channel cleanup"
        for owner in [*self.clients, *self.brokers, *self.channels]:
            eventually(lambda owner=owner: owner.drained)
        self.stack.close()


@pytest.fixture
def media_case(request):
    return MediaCase(request)


def test_real_pair_and_64bit_abi_seek_short_end_and_exact_eof(media_case):
    source = Source(b"\x00\x80\xffMDA", size=(1 << 40) + 17)
    _broker, client, library, description = media_case.connected(source)
    code, info = library.open(description["url"])
    assert code == 0 and info.cookie and info.read and info.close and info.cancel
    assert info.size(info.cookie) == source.size
    for offset, count in ((0, 31), ((1 << 33) + 5, 29), (source.size - 2, 8)):
        assert info.seek(info.cookie, offset) == offset
        outcome, done = media_case.read(info, count)
        assert done.wait(2), "private media callback did not return"
        size = min(count, source.size - offset)
        assert outcome == {"count": size, "bytes": bytes(source.data[(offset + i) % len(source.data)] for i in range(size))}
    assert info.read(info.cookie, ctypes.create_string_buffer(1), 1) == 0
    assert client.source_reached_eof(description["url"])
    assert info.seek(info.cookie, -1) < 0
    assert info.seek(info.cookie, source.size + 1) < 0
    info.close(info.cookie)


@pytest.mark.parametrize("action", ["cancel", "client-close", "broker-close", "peer-close"])
def test_missing_bytes_are_not_eof_and_every_close_wakes_read(media_case, action):
    source = Source(ready=False)
    broker, client, library, description = media_case.connected(source)
    code, info = library.open(description["url"])
    assert code == 0
    outcome, done = media_case.read(info, 6)
    assert source.entered.wait(2)
    assert not done.is_set() and not client.source_reached_eof(description["url"])
    begin = time.monotonic()
    if action == "cancel":
        info.cancel(info.cookie)
    elif action == "client-close":
        client.close()
    elif action == "broker-close":
        broker.close()
    else:
        media_case.channels[0].close()
    assert time.monotonic() - begin < .5, "cancellation blocked its caller"
    assert done.wait(1), "blocked native callback was not interrupted"
    assert outcome["count"] == -1
    assert not client.source_reached_eof(description["url"])
    info.close(info.cookie)


def test_arriving_missing_bytes_continue_same_stream_without_false_eof(media_case):
    source = Source(b"retained fragment bytes", ready=False)
    _broker, client, library, description = media_case.connected(source)
    code, info = library.open(description["url"])
    assert code == 0
    outcome, done = media_case.read(info, source.size)
    assert source.entered.wait(2) and not done.is_set()
    source.release()
    assert done.wait(2)
    assert outcome == {"count": source.size, "bytes": source.data}
    assert client.source_reached_eof(description["url"]), "the final delivered byte must count when size_fn prevents an extra read"
    assert info.read(info.cookie, ctypes.create_string_buffer(1), 1) == 0
    assert client.source_reached_eof(description["url"])
    info.close(info.cookie)


def test_parent_revocation_interrupts_admitted_read_and_retires_source(media_case):
    source = Source(ready=False)
    broker, client, library, description = media_case.connected(source)
    code, info = library.open(description["url"])
    assert code == 0
    outcome, done = media_case.read(info, 6)
    assert source.entered.wait(2)
    broker.revoke("source")
    eventually(lambda: broker.source_drained("source"))
    assert source.close_count == 1 and source.exited.is_set()
    assert done.wait(1), "parent revoked bytes but left the native callback waiting forever"
    assert outcome["count"] == -1
    assert not client.source_reached_eof(description["url"])
    info.close(info.cookie)


@pytest.mark.parametrize("end", ["complete", "failure", "cancel"])
def test_actual_fragment_store_short_reads_wait_then_resume_or_fail(media_case, tmp_path, end):
    from mediadl.downloader.exceptions import DownloadError, ErrorCode
    from mediadl.watch.fragmented import ChunkStore
    from mediadl.watch.pinned_http import RemoteFile
    from mediadl.watch.player_sources import FragmentSource

    data = bytes(range(256)) * 601
    chunk_size = 64 * 1024
    store = ChunkStore(tmp_path / "own-fragments", "https://example.invalid/owned-video",
                       RemoteFile(len(data), "fixture-etag", "video/mp4"), chunk_size=chunk_size)
    media_case.stack.callback(store.stop)
    store.write(0, data[:chunk_size])
    _broker, client, library, description = media_case.connected(FragmentSource(store))
    code, info = library.open(description["url"])
    assert code == 0
    outcome, done = media_case.read(info, chunk_size + 73)
    assert done.wait(2), "an available chunk was needlessly held for the next missing chunk"
    assert outcome == {"count": chunk_size, "bytes": data[:chunk_size]}
    demanded = threading.Event()
    store.set_reader_demand(lambda index: demanded.set() if index == 1 else None)
    outcome, done = media_case.read(info, len(data))
    assert demanded.wait(2) and not done.is_set()
    assert not client.source_reached_eof(description["url"])
    if end == "complete":
        for index in range(1, store.count):
            store.write(index, data[store.start(index):store.end(index)])
        assert done.wait(2)
        assert outcome == {"count": chunk_size, "bytes": data[chunk_size:2 * chunk_size]}
        remaining, finished = media_case.read(info, len(data))
        assert finished.wait(2)
        assert remaining == {"count": len(data) - 2 * chunk_size, "bytes": data[2 * chunk_size:]}
        assert info.read(info.cookie, ctypes.create_string_buffer(1), 1) == 0
        assert client.source_reached_eof(description["url"])
    else:
        if end == "failure":
            store.fail(DownloadError(ErrorCode.NETWORK_ERROR, "owned transport failure"))
        else:
            info.cancel(info.cookie)
        assert done.wait(1) and outcome["count"] == -1
        assert not client.source_reached_eof(description["url"])
    info.close(info.cookie)


@pytest.mark.parametrize("short", [False, True])
def test_failed_or_incomplete_source_returns_error_instead_of_eof(media_case, short):
    source = Source()
    source.short, source.broken = short, not short
    _broker, client, library, description = media_case.connected(source)
    code, info = library.open(description["url"])
    assert code == 0
    outcome, done = media_case.read(info, 6)
    assert done.wait(2) and outcome["count"] == -1
    assert client.source_failed(description["url"])
    assert not client.source_reached_eof(description["url"])
    info.close(info.cookie)


@pytest.mark.parametrize("fault", ["unknown-id", "no-open", "oversize", "offset", "unknown-op", "partial",
                                  "zero-read", "oversized-open", "too-many-streams"])
def test_hostile_child_is_rejected_without_serving_unauthorised_bytes(media_case, fault):
    broker, peer = media_case.broker()
    source = Source()
    description = broker.register("source", source)
    identifier = description["url"].split("://", 1)[1].encode("ascii")
    if fault == "unknown-id":
        peer.write_all(HEADER.pack(OPEN, 1, 0, 0, 32) + b"f" * 32)
    elif fault == "oversized-open":
        peer.write_all(HEADER.pack(OPEN, 1, 0, 0, 0xFFFFFFFF))
    elif fault == "too-many-streams":
        for stream in range(1, 10):
            peer.write_all(HEADER.pack(OPEN, stream, 0, 0, 32) + identifier)
    elif fault == "no-open":
        peer.write_all(HEADER.pack(READ, 1, 1, 0, 1))
    elif fault == "partial":
        peer.write_all(HEADER.pack(OPEN, 1, 0, 0, 32)[:7])
        peer.close()
    else:
        peer.write_all(HEADER.pack(OPEN, 1, 0, 0, 32) + identifier)
        kind = 99 if fault == "unknown-op" else READ
        offset = source.size + 1 if fault == "offset" else 0
        length = LIMIT + 1 if fault == "oversize" else 0 if fault == "zero-read" else 1
        peer.write_all(HEADER.pack(kind, 1, 1, offset, length))
    eventually(lambda: broker.failed)
    eventually(lambda: broker.drained)
    assert media_case.failures == ["protocol failure"]
    assert not source.entered.is_set() and source.close_count == 1


def test_second_read_cannot_expand_a_blocked_stream_queue(media_case):
    broker, peer = media_case.broker()
    source = Source(ready=False)
    description = broker.register("source", source)
    identifier = description["url"].split("://", 1)[1].encode("ascii")
    peer.write_all(HEADER.pack(OPEN, 1, 0, 0, 32) + identifier)
    peer.write_all(HEADER.pack(READ, 1, 1, 0, 1))
    assert source.entered.wait(2)
    peer.write_all(HEADER.pack(READ, 1, 2, 0, 1))
    eventually(lambda: broker.failed)
    eventually(lambda: broker.drained)
    assert source.close_count == 1 and source.exited.is_set()


@pytest.mark.parametrize("symbol,api,result", [(False, 0x20005, 0), (True, 0x10069, 0), (True, 0x20005, -4)])
def test_required_callback_api_or_registration_refusal_has_no_fallback(media_case, symbol, api, result):
    from mediadl.watch.player_media import MediaClient, MediaError

    parent, peer = media_case.pair()
    client = MediaClient(peer)
    media_case.clients.append(client)
    library = Library(api=api, symbol=symbol, registration_result=result)
    with pytest.raises(MediaError):
        client.install(library, 0x123456789)
    assert not any(name == "mpv_command" for name, _args in library.events)
    parent.close()


def test_close_preserves_registered_callback_objects_until_native_destroy_returns(media_case):
    source = Source()
    _broker, client, library, description = media_case.connected(source)
    code, info = library.open(description["url"])
    assert code == 0
    client.close()
    import gc
    gc.collect()
    # The native library still owns these addresses after IO is closed.
    library.on_destroy = lambda: (info.cancel(info.cookie), info.close(info.cookie))
    library.mpv_terminate_destroy(0x123456789)
    assert info.read(info.cookie, ctypes.create_string_buffer(1), 1) == -1


def test_catalogue_and_native_stream_limits_remain_bounded_and_stale_ids_are_revoked(media_case):
    source = Source()
    broker, client, library, description = media_case.connected(source)
    descriptions = [description]
    for index in range(63):
        descriptions.append(broker.register("source", Source(bytes([index]))))
    rejected = Source()
    with pytest.raises(OSError):
        broker.register("overflow", rejected)
    assert rejected.close_count == 0, "failed registration stole caller ownership"
    rejected.close()
    client.configure(descriptions)
    opened = []
    for _ in range(8):
        code, info = library.open(description["url"])
        assert code == 0
        opened.append(info)
    assert library.open(description["url"])[0] < 0
    client.configure([descriptions[-1]])
    assert library.open(description["url"])[0] < 0
    # Existing streams keep their already-authorised bytes until mpv closes
    # them; replacing the open catalogue cannot replace a live stream's id.
    outcome, done = media_case.read(opened[0], source.size)
    assert done.wait(2) and outcome["bytes"] == source.data
    for info in opened:
        info.cancel(info.cookie)
        info.close(info.cookie)
    assert not broker.failed


def test_real_file_throughput_is_measured_over_the_same_private_callback_path(media_case, tmp_path):
    from mediadl.watch.player_sources import FileSource

    data = bytes(range(256)) * (32 * 1024)
    path = tmp_path / "throughput.bin"
    path.write_bytes(data)
    begin = time.perf_counter()
    baseline = hashlib.sha256(path.read_bytes()).hexdigest()
    baseline_seconds = time.perf_counter() - begin
    _broker, _client, library, description = media_case.connected(FileSource(path))
    code, info = library.open(description["url"])
    assert code == 0
    buffer = ctypes.create_string_buffer(LIMIT)
    digest = hashlib.sha256()
    begin = time.perf_counter()
    total = 0
    while total < len(data):
        count = info.read(info.cookie, buffer, LIMIT)
        assert count > 0
        digest.update(buffer.raw[:count])
        total += count
    elapsed = time.perf_counter() - begin
    assert digest.hexdigest() == baseline and total == len(data)
    print("MEDIA_THROUGHPUT " + json.dumps({
        "bytes": total, "broker_seconds": elapsed,
        "broker_megabits_per_second": total * 8 / elapsed / 1e6,
        "direct_file_seconds": baseline_seconds,
    }))
    info.close(info.cookie)


def test_fifty_media_owner_cycles_keep_native_handles_or_fds_flat(media_case):
    import gc

    process = psutil.Process()
    count_handles = process.num_handles if sys.platform == "win32" else process.num_fds
    samples = []
    for index in range(50):
        source = Source()
        broker, client, library, description = media_case.connected(source, label=f"cycle{index}")
        code, info = library.open(description["url"])
        assert code == 0
        outcome, done = media_case.read(info, source.size)
        assert done.wait(2) and outcome["bytes"] == source.data
        info.close(info.cookie)
        client.close()
        broker.close()
        eventually(lambda client=client, broker=broker: client.drained and broker.drained)
        assert source.close_count == 1
        library.mpv_terminate_destroy(0x123456789)
        # As in the existing player-cycle leak scenario, retire the test's
        # own strong records after the product's ACK. Keeping fifty closed
        # Python owners also keeps their Event/Condition objects on Windows;
        # those are fixture references, not live pipes or product retention.
        media_case.clients.remove(client)
        media_case.brokers.remove(broker)
        media_case.channels[:] = [channel for channel in media_case.channels if not channel.drained]
        for reader in media_case.readers:
            reader.join(2)
            assert not reader.is_alive()
        media_case.readers.clear()
        del client, broker, library, info, source, outcome, done
        gc.collect()
        if index >= 2:
            samples.append(count_handles())
    assert max(samples) - min(samples) <= 4, samples
    print("MEDIA_HANDLE_CYCLES " + json.dumps(samples))


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="actual decoder is isolated in Linux child; Windows uses hidden checks")
@pytest.mark.parametrize("mode", ["file", "fragment-resume", "fragment-failure", "fragment-cancel"])
def test_real_libmpv_private_callback_decode_in_isolated_child(
    media_case, tmp_path, monkeypatch, request, mode,
):
    from tests.unit.isolated_child import run_isolated_child

    if os.environ.get("MDA_MEDIA_NATIVE_CASE") != mode:
        run_isolated_child(
            Path(__file__), request.node.name, tmp_path, timeout=45,
            env={**os.environ, "MDA_MEDIA_NATIVE_CASE": mode},
        )
        return
    from PySide6.QtCore import QCoreApplication

    from mediadl.downloader.exceptions import DownloadError, ErrorCode
    from mediadl.watch import player
    from mediadl.watch.fragmented import ChunkStore
    from mediadl.watch.pinned_http import RemoteFile
    from mediadl.watch.player_media import MediaClient
    from mediadl.watch.player_sources import FileSource, FragmentSource, open_sidecars

    library = ctypes.util.find_library("mpv")
    if not library:
        pytest.skip("native Linux libmpv unavailable")
    monkeypatch.setattr(player, "_load_library", lambda: ctypes.CDLL(library))
    app = QCoreApplication.instance() or QCoreApplication([])
    sample = Path(__file__).resolve().parents[1] / "media/mda_room_sample.mp4"
    movie = tmp_path / "clip.mp4"
    shutil.copyfile(sample, movie)
    store, demanded = None, threading.Event()
    if mode == "file":
        source = FileSource(movie)
        (tmp_path / "clip.ru.srt").write_text(
            "1\n00:00:00,000 --> 00:03:40,000\nowned broker subtitle\n", encoding="utf-8",
        )
    else:
        data = movie.read_bytes()
        store = ChunkStore(tmp_path / "native-chunks", "https://example.invalid/native",
                           RemoteFile(len(data), "fixture-etag", "video/mp4"), chunk_size=64 * 1024)
        media_case.stack.callback(store.stop)
        for index in range(4):
            store.write(index, data[store.start(index):store.end(index)])
        store.set_reader_demand(lambda index: demanded.set() if index >= 4 else None)
        source = FragmentSource(store)
    broker, peer = media_case.broker()
    description = broker.register("native", source)
    subtitles = [broker.register("native", selected, tail)
                 for selected, tail in open_sidecars(str(movie), lambda: False)]
    client = MediaClient(peer)
    media_case.clients.append(client)
    client.configure([description, *subtitles])
    playback = player.MpvPlayer(media_client=client, **{
        "vo": "null", "ao": "null", "hwdec": "no", "cache-pause-wait": "0.2",
    })
    failures = []
    playback.failed.connect(failures.append)
    media_case.stack.callback(playback.shutdown)

    def pump(predicate, timeout=10):
        deadline = time.monotonic() + timeout
        while not predicate():
            assert time.monotonic() < deadline, f"native callback scenario stalled: {mode}, failures={failures}"
            app.processEvents()
            time.sleep(.005)

    try:
        playback.load(description["url"], subtitles=[item["url"] for item in subtitles])
        playback.set_paused(False)
        if store is not None:
            pump(demanded.is_set)
            assert not playback.finished and not client.source_reached_eof(description["url"])
            if mode == "fragment-failure":
                store.fail(DownloadError(ErrorCode.NETWORK_ERROR, "owned native failure"))
                pump(lambda: client.source_failed(description["url"]))
                for _ in range(20):
                    app.processEvents()
                    assert not playback.finished
                    time.sleep(.005)
                return
            if mode == "fragment-cancel":
                begin = time.monotonic()
                playback.shutdown()
                assert time.monotonic() - begin < 1, "native destroy did not cancel blocked media callbacks"
                return
            for index in range(4, store.count):
                store.write(index, data[store.start(index):store.end(index)])
        pump(lambda: playback.ready and playback.seekable)
        assert not failures and playback.duration > 210
        for target in (153.405, 43.830, 197.235):
            assert playback.seek(target, exact=True)
            pump(lambda target=target: abs(playback.position - target) < 1 and not playback.seeking)
        if mode == "file":
            pump(lambda: playback.text_subtitles > 0)
            playback.set_subtitle_track(0)
            assert playback.seek(1, exact=True)
            pump(lambda: "owned broker subtitle" in playback._mpv.text("sub-text"))
        assert playback.seek(playback.duration - .5, exact=True)
        playback.set_paused(False)
        pump(lambda: playback.finished)
        assert not client.source_failed(description["url"])
        assert client.source_reached_eof(description["url"])
    finally:
        playback.shutdown()
        client.close()
        broker.close()
        eventually(lambda: client.drained and broker.drained)

