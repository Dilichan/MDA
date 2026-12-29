"""Фрагментарный просмотр комнаты (протокол 13) — проверки на излом.

Проверки нарочно бьют по сохранённому состоянию и по границам диапазонов.
Подменяется только сеть: файловая система и планировщик настоящие, вместе
с двумя потоками загрузки.
"""

from __future__ import annotations

import http.client
import json
import threading
import time
from pathlib import Path

import pytest
import shiboken6
from PySide6.QtCore import QCoreApplication, QEvent

from mediadl.downloader.exceptions import DownloadError, ErrorCode
from mediadl.watch import fragmented, pinned_http, protocol
from mediadl.watch.local_copy import _FetchSignals


def remote(size: int, *, etag: str = '"clip-v1"') -> pinned_http.RemoteFile:
    return pinned_http.RemoteFile(size=size, etag=etag, content_type="video/mp4")


class TestProtocol13BufferMath:
    def test_target_uses_minimum_sustainable_reserve_and_chunk_rounding(self):
        chunk = 100

        assert protocol.buffer_target_bytes(
            1_000, 100.0, 100, position_seconds=0.0, fragment_bytes=chunk
        ) == 200
        assert protocol.buffer_target_bytes(
            1_000, 100.0, 1, position_seconds=0.0, fragment_bytes=chunk
        ) == 1_000
        assert (
            protocol.buffer_target_bytes(
                1_000_000_000,
                1_000.0,
                100_000,
                position_seconds=0.0,
                fragment_bytes=1_000_000,
            )
            == 925_000_000
        )

    def test_target_counts_only_what_is_left_after_the_position(self):
        """Ключевое требование: после перемотки на середину окно — под оставшуюся половину."""
        assert (
            protocol.buffer_target_bytes(
                1_000_000_000,
                1_000.0,
                100_000,
                position_seconds=500.0,
                fragment_bytes=1_000_000,
            )
            == 463_000_000
        )

    @pytest.mark.parametrize("duration,speed", [(0, 100), (100, 0), (-1, -1)])
    def test_unknown_rate_falls_back_to_two_fragments(self, duration, speed):
        assert protocol.buffer_target_bytes(
            1_000, duration, speed, position_seconds=0.0, fragment_bytes=100
        ) == 200

    def test_target_never_exceeds_a_short_file(self):
        assert protocol.buffer_target_bytes(7, 10.0, 1, position_seconds=0.0, fragment_bytes=4) == 7

    def test_window_is_aligned_clamped_and_never_empty_for_a_real_file(self):
        assert protocol.buffer_window(51.0, 100.0, 1_000, 200, fragment_bytes=100) == (500, 700)
        assert protocol.buffer_window(100.0, 100.0, 1_000, 200, fragment_bytes=100) == (900, 1_000)
        assert protocol.buffer_window(-10.0, 100.0, 1_000, 0, fragment_bytes=100) == (0, 100)
        assert protocol.buffer_window(10.0, 0.0, 0, 100, fragment_bytes=100) == (0, 0)


class TestChunkStoreRecovery:
    def test_bit_map_counts_short_tail_and_merges_only_adjacent_ranges(
        self, tmp_path: Path
    ):
        store = fragmented.ChunkStore(
            tmp_path / "partial",
            "https://one.test/media/a",
            remote(10),
            chunk_size=4,
        )

        store.write(0, b"abcd")
        store.write(2, b"ij")

        assert not store.completed(-1)
        assert not store.completed(3)
        bits, downloaded, ranges, complete = store.completion_snapshot()
        assert bits.bit_count() == 2
        assert downloaded == 6
        assert ranges == ((0, 4), (8, 10))
        assert store.ranges() is ranges, "неизменившаяся карта использует тот же кэш"
        assert not complete

        store.write(1, b"efgh")

        assert store.completion_snapshot() == (0b111, 10, ((0, 10),), True)

    def test_wrong_identity_discards_untrusted_sparse_bytes(self, tmp_path: Path):
        folder = tmp_path / "partial"
        first = fragmented.ChunkStore(folder, "https://one.test/media/a", remote(12), chunk_size=4)
        first.write(2, b"ijkl")
        assert first.completed_indices() == {2}

        resumed = fragmented.ChunkStore(
            folder,
            "https://one.test/media/a",
            remote(12, etag='"clip-v2"'),
            chunk_size=4,
        )

        assert resumed.completed_indices() == set()
        assert resumed.downloaded_bytes() == 0
        assert json.loads(resumed.manifest.read_text(encoding="utf-8"))["completed"] == []

    def test_non_object_manifest_is_recovered_instead_of_crashing(self, tmp_path: Path):
        folder = tmp_path / "partial"
        folder.mkdir()
        (folder / "фрагменты.json").write_text("[]", encoding="utf-8")
        (folder / "ролик.части").write_bytes(b"untrusted old bytes")

        store = fragmented.ChunkStore(
            folder,
            "https://one.test/media/a",
            remote(12),
            chunk_size=4,
        )

        assert store.completed_indices() == set()
        assert store.downloaded_bytes() == 0
        assert json.loads(store.manifest.read_text(encoding="utf-8"))["completed"] == []

    def test_manifest_never_claims_a_chunk_past_the_physical_file(self, tmp_path: Path):
        folder = tmp_path / "partial"
        folder.mkdir()
        (folder / "ролик.части").write_bytes(b"four")
        (folder / "фрагменты.json").write_text(
            json.dumps(
                {
                    "schema": 1,
                    "url": "https://one.test/media/a",
                    "etag": '"clip-v1"',
                    "total": 12,
                    "chunk": 4,
                    "completed": [2],
                }
            ),
            encoding="utf-8",
        )

        store = fragmented.ChunkStore(
            folder,
            "https://one.test/media/a",
            remote(12),
            chunk_size=4,
        )

        assert store.completed_indices() == set()
        assert not store.data.exists()


class TestChunkScheduler:
    def test_snapshot_sequence_tracks_state_capture_order(self, tmp_path: Path, monkeypatch):
        """Снимок с большим номером не несёт меньшего числа байт.

        Первый снимающий застревает после чтения ``downloaded``, а второй тем
        временем видит новый готовый фрагмент. Номер снимка полезен
        интерфейсу, только если выдаётся под той же границей, под которой
        снимается само состояние.
        """
        store = fragmented.ChunkStore(
            tmp_path / "partial",
            "https://one.test/media/a",
            remote(8),
            chunk_size=4,
        )
        older_inside_complete = threading.Event()
        release_older = threading.Event()
        original_snapshot = store.completion_snapshot

        def controlled_snapshot():
            snapshot = original_snapshot()
            if threading.current_thread().name == "older-notifier":
                older_inside_complete.set()
                assert release_older.wait(2)
            return snapshot

        monkeypatch.setattr(store, "completion_snapshot", controlled_snapshot)
        maps: list[fragmented.DownloadMap] = []
        scheduler = fragmented.ChunkScheduler(store, "", lambda: False, maps.append, None)
        older = threading.Thread(target=scheduler._notify, name="older-notifier")

        older.start()
        assert older_inside_complete.wait(2)
        store.write(0, b"abcd")
        newer = threading.Thread(target=scheduler._notify, name="newer-notifier")
        newer.start()
        release_older.set()
        older.join(timeout=2)
        newer.join(timeout=2)

        assert not older.is_alive() and not newer.is_alive()
        assert [item.sequence for item in maps] == [1, 2]
        assert [item.downloaded for item in maps] == [0, 4]
        scheduler.stop()

    def test_reader_demand_and_seek_window_outrank_background(self, tmp_path: Path):
        store = fragmented.ChunkStore(
            tmp_path / "partial",
            "https://one.test/media/a",
            remote(20),
            chunk_size=4,
        )
        scheduler = fragmented.ChunkScheduler(store, "", lambda: False, None, None)
        for index in range(store.count):
            scheduler.schedule(index, 100)

        scheduler.set_target(50.0, 100.0, 4)
        scheduler.schedule(3, -100)

        assert scheduler._next() == 3
        selected = {scheduler._next(), scheduler._next(), scheduler._next()}
        assert selected == {0, 2, 4}
        scheduler.stop()

    def test_background_after_a_seek_runs_forward_from_the_window(self, tmp_path: Path):
        """Ключевое требование: после перемотки фон идёт от места просмотра к концу.

        Формула запаса считает, что докачка продолжается сразу за окном. Фон
        с начала файла оставлял место просмотра без запаса: каждый следующий
        фрагмент приезжал лишь по запросу проигрывателя, и видео шло рывками.
        """
        store = fragmented.ChunkStore(
            tmp_path / "partial",
            "https://one.test/media/a",
            remote(40),
            chunk_size=4,
        )
        scheduler = fragmented.ChunkScheduler(store, "", lambda: False, None, None)
        for index in range(store.count):
            scheduler.schedule(index, 100)

        scheduler.set_target(50.0, 100.0, 4)

        order = [scheduler._next() for _ in range(store.count)]
        assert set(order[:3]) == {0, 5, 9}, "начало, окно и конец идут первыми"
        assert order[3:] == [6, 7, 8, 1, 2, 3, 4]
        scheduler.stop()

    def test_the_newest_player_request_goes_first(self, tmp_path: Path):
        """Свежий запрос проигрывателя важнее брошенного перемоткой.

        После перемотки прежнее чтение mpv ещё ждёт свой фрагмент. Очередь по
        порядку прихода сначала докачивала то, что уже никто не смотрит.
        """
        store = fragmented.ChunkStore(
            tmp_path / "partial",
            "https://one.test/media/a",
            remote(40),
            chunk_size=4,
        )
        scheduler = fragmented.ChunkScheduler(store, "", lambda: False, None, None)
        scheduler.set_target(0.0, 0.0, 8)
        demand = store._reader_demand
        assert demand is not None

        demand(4)  # прежнее чтение, брошенное перемоткой
        demand(7)  # то место, которое смотрят сейчас

        assert scheduler._next() == 7
        assert scheduler._next() == 4
        scheduler.stop()

    def test_a_failed_fragment_the_player_waits_for_stays_first(
        self, tmp_path: Path, monkeypatch
    ):
        """Обрыв на фрагменте, которого ждёт плеер, не отправляет его в фон.

        Повтор ставил такой фрагмент в самый конец очереди: плеер стоял, пока
        фон не докачает до него весь файл.
        """
        content = bytes(range(40))
        store = fragmented.ChunkStore(
            tmp_path / "partial",
            "https://one.test/media/a",
            remote(len(content)),
            chunk_size=4,
        )
        requested: list[int] = []
        second = threading.Event()
        failed_once = threading.Event()

        def take_range(_url, _fingerprint, start, end, **_kwargs):
            requested.append(start // 4)
            if len(requested) >= 2:
                second.set()
            if start == 28 and not failed_once.is_set():
                failed_once.set()
                raise DownloadError(ErrorCode.NETWORK_ERROR, "обрыв")
            return content[start : end + 1]

        monkeypatch.setattr(pinned_http, "read_range", take_range)
        monkeypatch.setattr(fragmented, "_WORKERS", 1)
        scheduler = fragmented.ChunkScheduler(store, "", lambda: False, None, None)
        scheduler.set_target(0.0, 0.0, 8)
        demand = store._reader_demand
        assert demand is not None
        demand(7)

        scheduler.start()
        assert second.wait(5)
        scheduler.stop()

        assert requested[:2] == [7, 7], "повтор ждущего фрагмента ушёл в фон"

    def test_a_replaced_file_fails_at_once_instead_of_twenty_retries(
        self, tmp_path: Path, monkeypatch
    ):
        """Другой файл под адресом ролика — конец загрузки, а не обрыв."""
        store = fragmented.ChunkStore(
            tmp_path / "partial",
            "https://one.test/media/a",
            remote(8),
            chunk_size=4,
        )
        calls: list[int] = []

        def replaced(_url, _fingerprint, start, _end, **_kwargs):
            calls.append(start)
            raise DownloadError(ErrorCode.ROOM_CLIP_GONE, "другой файл")

        monkeypatch.setattr(pinned_http, "read_range", replaced)
        scheduler = fragmented.ChunkScheduler(store, "", lambda: False, None, None)

        began = time.monotonic()
        scheduler.start()
        with pytest.raises(DownloadError) as caught:
            scheduler.wait_complete()

        assert caught.value.code is ErrorCode.ROOM_CLIP_GONE
        assert time.monotonic() - began < 2.0, "загрузка ждала повторов"
        assert len(calls) <= 2, "сменившийся файл переспрашивали"

    def test_resumed_complete_store_uses_no_network_and_can_publish(
        self, tmp_path: Path, monkeypatch
    ):
        folder = tmp_path / "partial"
        first = fragmented.ChunkStore(
            folder,
            "https://one.test/media/a",
            remote(10),
            chunk_size=4,
        )
        first.write(0, b"abcd")
        first.write(1, b"efgh")
        first.write(2, b"ij")
        resumed = fragmented.ChunkStore(
            folder,
            "https://one.test/media/a",
            remote(10),
            chunk_size=4,
        )
        calls: list[tuple[int, int]] = []

        def unexpected_range(*_args, **kwargs):
            calls.append((kwargs["start"], kwargs["end"]))
            raise AssertionError("a fully durable store must not be downloaded again")

        monkeypatch.setattr(pinned_http, "read_range", unexpected_range)
        maps: list[fragmented.DownloadMap] = []
        scheduler = fragmented.ChunkScheduler(resumed, "", lambda: False, maps.append, None)

        scheduler.start()
        scheduler.wait_complete()
        published = resumed.publish(tmp_path / "copies" / "video.mp4")

        assert calls == []
        assert maps[-1].complete is True
        assert published.read_bytes() == b"abcdefghij"
        assert not resumed.manifest.exists()

    def test_full_completion_coalesces_ranges_and_publishes_exact_bytes(
        self, tmp_path: Path, monkeypatch
    ):
        content = bytes(range(19))
        store = fragmented.ChunkStore(
            tmp_path / "partial",
            "https://one.test/media/a",
            remote(len(content)),
            chunk_size=4,
        )
        requested: list[tuple[int, int]] = []
        request_lock = threading.Lock()

        def take_range(_url, _fingerprint, start, end, **_kwargs):
            with request_lock:
                requested.append((start, end))
            return content[start : end + 1]

        monkeypatch.setattr(pinned_http, "read_range", take_range)
        maps: list[fragmented.DownloadMap] = []
        playable: list[bool] = []
        scheduler = fragmented.ChunkScheduler(
            store,
            "",
            lambda: False,
            maps.append,
            playable.append,
        )

        scheduler.start()
        scheduler.wait_complete()
        published = store.publish(tmp_path / "copies" / "video.mp4")

        assert sorted(requested) == [(0, 3), (4, 7), (8, 11), (12, 15), (16, 18)]
        assert maps[-1] == fragmented.DownloadMap(
            total=19,
            downloaded=19,
            ranges=((0, 19),),
            target=(0, 8),
            speed=maps[-1].speed,
            complete=True,
            sequence=maps[-1].sequence,
        )
        assert True in playable
        assert published.read_bytes() == content


class TestFragmentedMediaLifecycle:
    def test_scheduler_stops_using_deleted_worker_signals_but_keeps_window_ready(
        self, tmp_path: Path, caplog,
    ):
        """The player can keep its media after the fetch worker and QObject end."""
        app = QCoreApplication.instance() or QCoreApplication([])
        store = fragmented.ChunkStore(
            tmp_path / "partial", "https://one.test/media/a", remote(8), chunk_size=4,
        )
        store.write(0, b"abcd")
        store.write(1, b"efgh")
        signals = _FetchSignals()
        maps = []
        ready = []
        signals.download_map.connect(maps.append)
        signals.stalled.connect(ready.append)
        scheduler = fragmented.ChunkScheduler(
            store, "", lambda: False, signals.download_map.emit,
            lambda value: signals.stalled.emit(float(value)),
            signals.stalled.emit,
        )

        scheduler.set_target(0.0, 1.0, 4)
        assert maps and ready == [1.0]
        before = len(maps)
        scheduler.forget_listeners()
        signals.deleteLater()
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        app.processEvents()
        assert not shiboken6.isValid(signals)

        # Seeking still updates the map used by the loopback gateway, while
        # neither the deleted Qt object nor its old callbacks are touched.
        scheduler.set_target(0.5, 1.0, 4)
        assert scheduler.playable
        assert len(maps) == before and ready == [1.0]
        assert "Слушатель" not in caplog.text

    def test_close_before_start_unblocks_wait_complete(self, tmp_path: Path, monkeypatch):
        monkeypatch.setattr(pinned_http, "probe_file", lambda *_args, **_kwargs: remote(8))
        media = fragmented.FragmentedMedia(
            "https://one.test/media/a",
            tmp_path / "partial",
            "",
            stopped=lambda: False,
        )

        began = time.monotonic()
        media.close()

        with pytest.raises(pinned_http.Stopped):
            media.wait_complete()
        assert time.monotonic() - began < 1.0


class TestLoopbackGatewayRanges:
    @staticmethod
    def request(port: int, method: str, path: str, range_header: str = ""):
        connection = http.client.HTTPConnection("127.0.0.1", port, timeout=2)
        headers = {"Range": range_header} if range_header else {}
        connection.request(method, path, headers=headers)
        answer = connection.getresponse()
        result = answer.status, dict(answer.getheaders()), answer.read()
        connection.close()
        return result

    def test_gateway_serves_only_valid_clamped_single_ranges(self, tmp_path: Path):
        content = b"abcdefghijkl"
        store = fragmented.ChunkStore(
            tmp_path / "partial",
            "https://one.test/media/a",
            remote(len(content)),
            chunk_size=4,
        )
        for index in range(store.count):
            store.write(index, content[store.start(index) : store.end(index)])
        gateway = fragmented._Gateway(store, "secret")
        worker = threading.Thread(target=gateway.serve_forever, daemon=True)
        worker.start()
        port = gateway.server_address[1]
        try:
            status, headers, body = self.request(port, "GET", "/secret/media", "bytes=4-7")
            assert (status, headers["Content-Range"], body) == (206, "bytes 4-7/12", b"efgh")

            status, headers, body = self.request(port, "GET", "/secret/media", "bytes=-3")
            assert (status, headers["Content-Range"], body) == (206, "bytes 9-11/12", b"jkl")

            status, headers, body = self.request(port, "GET", "/secret/media", "bytes=8-999")
            assert (status, headers["Content-Range"], body) == (206, "bytes 8-11/12", b"ijkl")

            status, headers, body = self.request(port, "GET", "/secret/media", "bytes=12-")
            assert status == 416
            assert headers["Content-Range"] == "bytes */12"
            assert body == b""

            status, _headers, _body = self.request(
                port, "GET", "/secret/media", "bytes=0-1,4-5"
            )
            assert status == 416

            status, _headers, _body = self.request(port, "GET", "/wrong", "bytes=0-0")
            assert status == 404
        finally:
            gateway.shutdown()
            gateway.server_close()
            worker.join(timeout=2)


    def test_readers_left_by_seeks_do_not_lock_out_the_player(self, tmp_path: Path):
        """Брошенные перемоткой чтения не отнимают у проигрывателя шлюз.

        Каждая перемотка mpv оставляет прежнее соединение ждать свой фрагмент.
        Восьми мест хватало ненадолго: девятое чтение получало 503, и
        проигрыватель останавливался с ошибкой.
        """
        store = fragmented.ChunkStore(
            tmp_path / "partial",
            "https://one.test/media/a",
            remote(8),
            chunk_size=4,
        )
        gateway = fragmented._Gateway(store, "secret")
        worker = threading.Thread(target=gateway.serve_forever, daemon=True)
        worker.start()
        port = gateway.server_address[1]
        statuses: list[int] = []
        lock = threading.Lock()

        def read() -> None:
            status, _headers, _body = self.request(port, "GET", "/secret/media", "bytes=0-3")
            with lock:
                statuses.append(status)

        readers = [threading.Thread(target=read) for _ in range(9)]
        try:
            for reader in readers:
                reader.start()
            time.sleep(0.3)
            with lock:
                assert statuses == [], "кому-то отказали, пока фрагмента нет"
            store.write(0, b"abcd")
            for reader in readers:
                reader.join(timeout=3)
            assert statuses == [206] * 9
        finally:
            store.stop()
            gateway.shutdown()
            gateway.server_close()
            worker.join(timeout=2)


class _Answer:
    def __init__(self, status: int, body: bytes, **headers: str) -> None:
        self.status = status
        self._body = body
        self._closed = False
        self._headers = {name.lower().replace("_", "-"): value for name, value in headers.items()}

    def getheader(self, name: str):
        return self._headers.get(name.lower())

    def read(self, amount: int = -1) -> bytes:
        if self._closed:
            return b""
        if amount < 0:
            amount = len(self._body)
        block, self._body = self._body[:amount], self._body[amount:]
        if not self._body:
            self._closed = True
        return block

    def isclosed(self) -> bool:
        return self._closed

    def close(self) -> None:
        self._closed = True


class _Connection:
    def __init__(self, answer: _Answer) -> None:
        self.answer = answer
        self.requests: list[tuple[str, str, dict[str, str]]] = []
        self.closed = False

    def request(self, method: str, path: str, headers: dict[str, str]) -> None:
        self.requests.append((method, path, headers))

    def getresponse(self) -> _Answer:
        return self.answer

    def close(self) -> None:
        self.closed = True


class TestPinnedRemoteRanges:
    @pytest.mark.parametrize(
        "content_range,body",
        [
            ("bytes 3-5/8", b"cde"),
            ("bytes 2-4/9", b"cde"),
            ("bytes 2-5/8", b"cde"),
            ("bytes 2-4/8", b"cd"),
            ("bytes 2-4/8", b"cdef"),
        ],
    )
    def test_mismatched_or_non_exact_range_is_rejected(
        self, monkeypatch, content_range: str, body: bytes
    ):
        connection = _Connection(
            _Answer(206, body, Content_Range=content_range, ETag='"clip-v1"')
        )
        monkeypatch.setattr(pinned_http, "_connect", lambda *_args, **_kwargs: connection)

        with pytest.raises(DownloadError):
            pinned_http.read_range(
                "https://one.test/media/a",
                "",
                2,
                4,
                expected_size=8,
                expected_etag='"clip-v1"',
            )

        assert connection.closed

    def test_exact_range_uses_identity_encoding_and_if_match(self, monkeypatch):
        connection = _Connection(
            _Answer(206, b"cde", Content_Range="bytes 2-4/8", ETag='"clip-v1"')
        )
        monkeypatch.setattr(pinned_http, "_connect", lambda *_args, **_kwargs: connection)

        result = pinned_http.read_range(
            "https://one.test/media/a?token=x",
            "",
            2,
            4,
            expected_size=8,
            expected_etag='"clip-v1"',
        )

        assert result == b"cde"
        assert connection.requests == [
            (
                "GET",
                "/media/a?token=x",
                {
                    "Range": "bytes=2-4",
                    "Accept-Encoding": "identity",
                    "If-Match": '"clip-v1"',
                },
            )
        ]
        assert connection.closed

    def test_probe_requires_an_etag_before_ranges_can_be_combined(self, monkeypatch):
        connection = _Connection(
            _Answer(206, b"a", Content_Range="bytes 0-0/8", Content_Type="video/mp4")
        )
        monkeypatch.setattr(pinned_http, "_connect", lambda *_args, **_kwargs: connection)

        with pytest.raises(DownloadError):
            pinned_http.probe_file("https://one.test/media/a", "")

    def test_each_range_must_repeat_the_probed_etag(self, monkeypatch):
        connection = _Connection(_Answer(206, b"cde", Content_Range="bytes 2-4/8"))
        monkeypatch.setattr(pinned_http, "_connect", lambda *_args, **_kwargs: connection)

        with pytest.raises(DownloadError):
            pinned_http.read_range(
                "https://one.test/media/a",
                "",
                2,
                4,
                expected_size=8,
                expected_etag='"clip-v1"',
            )

    @pytest.mark.parametrize(
        "status,content_range,etag,code",
        [
            (412, "", '"clip-v1"', ErrorCode.ROOM_CLIP_GONE),
            (206, "bytes 2-4/8", '"clip-v2"', ErrorCode.ROOM_CLIP_GONE),
            (206, "bytes 2-4/9", '"clip-v1"', ErrorCode.ROOM_CLIP_GONE),
            (206, "bytes 3-5/8", '"clip-v1"', ErrorCode.NETWORK_ERROR),
        ],
    )
    def test_a_replaced_file_is_not_mistaken_for_a_dropped_connection(
        self, monkeypatch, status: int, content_range: str, etag: str, code: ErrorCode
    ):
        """Смена файла — «ролика на сервере уже нет», сбой смещения — обрыв.

        Обрыв повторяется, смена файла нет: раньше она тоже считалась
        обрывом, и фрагмент переспрашивали почти десять минут.
        """
        connection = _Connection(
            _Answer(status, b"cde", Content_Range=content_range, ETag=etag)
        )
        monkeypatch.setattr(pinned_http, "_connect", lambda *_args, **_kwargs: connection)

        with pytest.raises(DownloadError) as caught:
            pinned_http.read_range(
                "https://one.test/media/a",
                "",
                2,
                4,
                expected_size=8,
                expected_etag='"clip-v1"',
            )

        assert caught.value.code is code
