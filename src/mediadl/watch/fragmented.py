"""Ролик комнаты фрагментами на диск и локальный адрес для проигрывателя.

Проигрыватель никогда не видит разреженный файл-подложку: дыра в нём
читалась бы нулями, и mpv принял бы её за испорченное видео. Native-плееру
родитель отдаёт байты через частный broker, BrowserPlayer использует HTTP
на loopback. Оба читают только сброшенные на диск (fsync) фрагменты и ждут
недостающий фрагмент, подняв его в очереди первым. Фоновая загрузка всё
равно забирает каждый фрагмент, и в итоге получается обычная локальная копия.
"""

from __future__ import annotations

import functools
import heapq
import json
import logging
import math
import os
import re
import secrets
import select
import shutil
import socket
import sys
import threading
import time
import weakref
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from http import HTTPStatus
from pathlib import Path
from typing import Protocol

from mediadl.downloader.exceptions import DownloadError, ErrorCode, output_error
from mediadl.utils import sparse, state_file
from mediadl.utils.network import close_socket
from mediadl.watch import pinned_http, protocol
from mediadl.watch.loopback_http import BoundedHTTPServer, IdleLimitedHandler

log = logging.getLogger(__name__)

_MANIFEST = "фрагменты.json"
_DATA = "ролик.части"
_SCHEMA = 1
_WORKERS = 2
_MAX_FAILURES = 20
# Сколько чтений шлюз держит сразу. После перемотки mpv бросает прежнее
# соединение, а его поток ещё ждёт свой фрагмент; при частых перемотках на
# медленной сети восьми мест хватало ненадолго, и новое чтение получало 503.
# Ждущий поток — это только спящая нить, а посторонних отсекает токен.
_MAX_GATEWAY_READERS = 32
_MAX_MEDIA_BYTES = 16 * 1024**3
_FREE_SPACE_RESERVE = 64 * 1024**2
_RANGE = re.compile(r"bytes=(\d*)-(\d*)$")

# Часы замера скорости канала.
_clock = time.monotonic
_sources_lock = threading.Lock()
_playback_sources: weakref.WeakValueDictionary[str, ChunkStore] = weakref.WeakValueDictionary()


def playback_store(source: str) -> ChunkStore | None:
    """Resolve only a URL registered by our exact live fragment owner.

    The native player broker does not fetch URLs. BrowserPlayer continues
    using the existing HTTP gateway for the same store.
    """
    with _sources_lock:
        return _playback_sources.get(source)

# Порядок загрузки фрагментов: чем меньше число, тем раньше.
_DEMAND = -100    # проигрыватель уже ждёт этот фрагмент
_REQUIRED = -20   # окно нынешнего старта или перемотки
_ABANDONED = 0    # ждали до перемотки: чтение, скорее всего, брошено
_AHEAD = 50       # за окном до конца файла: сюда просмотр придёт дальше
_BEHIND = 100     # до окна: понадобится, только если отмотают назад

# Как часто снимок уходит, пока байты идут, а фрагмент ещё не кончился.
_PROGRESS_EVERY_SEC = 1.0


def _set_bits(bits: int) -> Iterator[int]:
    """Индексы единичных битов снизу вверх, без списка и сортировки.

    ``x & -x`` оставляет младший установленный бит. Это тот же приём,
    которым аппаратный popcount/вес Хэмминга обходит разреженные векторы:
    стоимость зависит от числа готовых фрагментов, а не от размера файла.
    """
    while bits:
        lowest = bits & -bits
        yield lowest.bit_length() - 1
        bits ^= lowest


def _fragment_ranges(bits: int, chunk_size: int, total: int) -> tuple[tuple[int, int], ...]:
    """Сжать битовую карту в интервалы байтов одним линейным проходом."""
    if not bits:
        return ()
    result: list[tuple[int, int]] = []
    iterator = _set_bits(bits)
    first = previous = next(iterator)
    for index in iterator:
        if index == previous + 1:
            previous = index
            continue
        result.append((first * chunk_size, min(total, (previous + 1) * chunk_size)))
        first = index
        previous = index
    result.append((first * chunk_size, min(total, (previous + 1) * chunk_size)))
    return tuple(result)


@dataclass(frozen=True)
class DownloadMap:
    """Неизменяемый снимок для интерфейса, в байтах.

    ``downloaded`` — байты на диске и уже пришедшие в незаконченные
    фрагменты; ``ranges`` — только сброшенное на диск.
    """

    total: int
    downloaded: int
    ranges: tuple[tuple[int, int], ...]
    target: tuple[int, int]
    speed: int
    complete: bool
    sequence: int = 0


def saved_fragments(folder: Path) -> bool:
    """Есть ли в каталоге докачки хоть один законченный фрагмент — по его карте.

    Каталог с пустой картой заводится ещё до первого байта; по одному его
    наличию «скачанное сохранено» обещалось и тогда, когда не было ничего.
    """
    try:
        raw = json.loads(state_file.read_text(folder / _MANIFEST))
    except (OSError, ValueError):
        return False
    return isinstance(raw, dict) and bool(raw.get("completed"))


class _StoppedError(Exception):
    pass


class _ByteSink(Protocol):
    def write(self, data: bytes, /) -> object: ...


class ChunkStore:
    """Один разреженный файл-подложка и атомарная карта готовых фрагментов."""

    def __init__(
        self,
        folder: Path,
        url: str,
        remote: pinned_http.RemoteFile,
        *,
        chunk_size: int = protocol.MEDIA_FRAGMENT_BYTES,
    ) -> None:
        self.folder = folder
        self.url = url
        self.remote = remote
        self.chunk_size = max(1, int(chunk_size))
        self.count = max(1, math.ceil(remote.size / self.chunk_size))
        self.manifest = folder / _MANIFEST
        self.data = folder / _DATA
        self._condition = threading.Condition(threading.RLock())
        # Запись на диск идёт под своим замком. Под общим она держала бы
        # карту фрагментов, пока диск сбрасывает данные: интерфейс, двигая
        # окно, ждал медленного диска секундами.
        self._disk = threading.Lock()
        # Один Python int — плотный битовый вектор. Множество из тысяч
        # отдельных объектов раньше копировалось, сортировалось и заново
        # суммировалось при каждом снимке прогресса. Проверка фрагмента
        # теперь один AND, полнота — сравнение масок, объём — bit_count().
        self._completed_bits = 0
        self._full_bits = (1 << self.count) - 1
        self._ranges_cache: tuple[tuple[int, int], ...] | None = ()
        self._reader_demand: Callable[[int], None] | None = None
        # Сколько чтений держат подложку открытой и идёт ли перенос в копию.
        # На Windows открытый файл не переименовать: перенос ждёт последнего
        # читателя, а новые чтения ждут переноса — по факту, а не по сроку.
        self._readers = 0
        self._publishing = False
        self._stopped = False
        self._failed: DownloadError | None = None
        self.folder.mkdir(parents=True, exist_ok=True)
        self._load()

    def _identity(self) -> dict[str, object]:
        return {
            "schema": _SCHEMA,
            "url": self.url,
            "etag": self.remote.etag,
            "total": self.remote.size,
            "chunk": self.chunk_size,
        }

    def _load(self) -> None:
        try:
            raw = json.loads(state_file.read_text(self.manifest))
            if not isinstance(raw, dict):
                raise ValueError("карта фрагментов не объект")
            identity = self._identity()
            if any(raw.get(key) != value for key, value in identity.items()):
                raise ValueError("карта от другого файла на сервере")
            completed = {int(value) for value in raw.get("completed", [])}
            if (
                not self.data.is_file()
                or any(index < 0 or index >= self.count for index in completed)
            ):
                raise ValueError("карта фрагментов негодна")
            # Отмеченный фрагмент обязан физически уместиться в файле. Байты
            # без отметки не в счёт, даже если падение оставило их в подложке.
            length = self.data.stat().st_size
            if any(self.end(index) > length for index in completed):
                raise ValueError("отмеченный фрагмент за концом файла")
            self._completed_bits = sum(1 << index for index in completed)
            self._ranges_cache = None
        except (OSError, ValueError, TypeError):
            self.manifest.unlink(missing_ok=True)
            self.data.unlink(missing_ok=True)
            self._completed_bits = 0
            self._ranges_cache = ()
            self._save([])

    def _save(self, completed: list[int]) -> None:
        """Сбросить карту на диск. Зовётся под ``self._disk`` или до потоков."""
        payload = {
            **self._identity(),
            "completed": completed,
            "touched": time.time(),
        }
        temporary = self.manifest.with_name(self.manifest.name + ".tmp")
        try:
            with temporary.open("w", encoding="utf-8") as output:
                json.dump(payload, output, ensure_ascii=False, separators=(",", ":"))
                output.flush()
                os.fsync(output.fileno())
            state_file.replace(temporary, self.manifest)
        finally:
            temporary.unlink(missing_ok=True)

    def start(self, index: int) -> int:
        return index * self.chunk_size

    def end(self, index: int) -> int:
        return min(self.remote.size, self.start(index) + self.chunk_size)

    def size_of(self, index: int) -> int:
        return self.end(index) - self.start(index)

    def index_of(self, offset: int) -> int:
        return min(self.count - 1, max(0, int(offset) // self.chunk_size))

    def set_reader_demand(self, callback: Callable[[int], None]) -> None:
        self._reader_demand = callback

    def completed(self, index: int) -> bool:
        if not 0 <= index < self.count:
            return False
        with self._condition:
            return bool(self._completed_bits & (1 << index))

    def completed_indices(self) -> set[int]:
        with self._condition:
            bits = self._completed_bits
        return set(_set_bits(bits))

    def completed_bits(self) -> int:
        """Неизменяемый снимок карты для пакетных проверок планировщика."""
        with self._condition:
            return self._completed_bits

    def _downloaded_for(self, bits: int) -> int:
        # Все фрагменты, кроме последнего, одинаковы. Вес Хэмминга сразу
        # даёт их число; у последнего вычитаем отсутствующий хвост.
        downloaded = bits.bit_count() * self.chunk_size
        last_bit = 1 << (self.count - 1)
        if bits & last_bit:
            downloaded -= self.chunk_size - self.size_of(self.count - 1)
        return downloaded

    def downloaded_bytes(self) -> int:
        with self._condition:
            return self._downloaded_for(self._completed_bits)

    def write(self, index: int, payload: bytes) -> None:
        expected = self.size_of(index)
        if len(payload) != expected:
            raise DownloadError(
                ErrorCode.NETWORK_ERROR,
                f"во фрагменте {index} {len(payload)} байт вместо {expected}",
            )
        with self._disk:
            with self._condition:
                if self._stopped:
                    raise _StoppedError
                bit = 1 << index
                if self._completed_bits & bit:
                    return
            try:
                fresh = not self.data.exists()
                with self.data.open("w+b" if fresh else "r+b") as output:
                    if fresh:
                        # Первым часто идёт хвост файла: без признака NTFS
                        # обнулила бы гигабайты до него, пока окно стоит.
                        sparse.mark_sparse(output)
                    output.seek(self.start(index))
                    output.write(payload)
                    output.flush()
                    os.fsync(output.fileno())
                # Отметка — только после сброса данных: карта не обещает
                # байтов, которых на диске ещё нет.
                with self._condition:
                    self._completed_bits |= bit
                    self._ranges_cache = None
                    completed = list(_set_bits(self._completed_bits))
                    self._condition.notify_all()
                self._save(completed)
            except OSError as exc:
                raise output_error(exc, self.url) from exc

    def fail(self, error: DownloadError) -> None:
        with self._condition:
            self._failed = error
            self._condition.notify_all()

    def stop(self) -> None:
        with self._condition:
            self._stopped = True
            self._condition.notify_all()

    def wake_readers(self) -> None:
        with self._condition:
            self._condition.notify_all()

    def wait_for(self, index: int, stopped: Callable[[], bool] | None = None) -> None:
        if stopped is not None and stopped():
            raise _StoppedError
        callback = self._reader_demand
        if callback is not None:
            callback(index)
        with self._condition:
            bit = 1 << index
            while not self._completed_bits & bit:
                if self._stopped or (stopped is not None and stopped()):
                    raise _StoppedError
                if self._failed is not None:
                    raise self._failed
                self._condition.wait(timeout=0.5)

    def read(
        self, start: int, length: int, output: _ByteSink, *,
        stopped: Callable[[], bool] | None = None,
        waiting: Callable[[bool], None] | None = None,
    ) -> None:
        finish = min(self.remote.size, start + max(0, length))
        offset = max(0, start)
        while offset < finish:
            if waiting is not None:
                waiting(True)
            try:
                block = self.read_available(offset, finish - offset, stopped)
            finally:
                if waiting is not None:
                    waiting(False)
            if stopped is not None and stopped():
                raise _StoppedError
            output.write(block)
            offset += len(block)

    def read_available(self, offset: int, count: int, stopped: Callable[[], bool] | None = None) -> bytes:
        """Wait for one durable chunk; only the fixed file size permits EOF."""
        if not 0 <= offset <= self.remote.size or count <= 0:
            raise ValueError("Invalid fragment byte range")
        if stopped is not None and stopped():
            raise _StoppedError
        if offset == self.remote.size:
            return b""
        index = self.index_of(offset)
        self.wait_for(index, stopped)
        length = min(count, self.end(index) - offset)
        block = self._read_ready(offset, length, stopped)
        if len(block) != length:
            raise DownloadError(ErrorCode.NETWORK_ERROR, "сохранённый фрагмент стал короче")
        return block

    def _read_ready(
        self, offset: int, count: int, stopped: Callable[[], bool] | None = None,
    ) -> bytes:
        """Прочитать уже сброшенные байты подложки — без замка карты.

        Под замком чтение с медленного диска держало карту, а её ждёт
        интерфейс, когда двигает окно. Готовые байты не меняются, замок им не
        нужен. Между проверкой и открытием файл может уехать в копию
        (`publish`) — тогда читаем уже оттуда.
        """
        while True:
            with self._condition:
                while self._publishing and not self._stopped:
                    if stopped is not None and stopped():
                        raise _StoppedError
                    self._condition.wait(timeout=0.5)
                if self._stopped or (stopped is not None and stopped()):
                    raise _StoppedError
                path = self.data
                self._readers += 1
            try:
                with path.open("rb") as source:
                    source.seek(offset)
                    return source.read(count)
            except FileNotFoundError:
                with self._condition:
                    if self.data == path:
                        raise
            finally:
                with self._condition:
                    self._readers -= 1
                    self._condition.notify_all()

    def ranges(self) -> tuple[tuple[int, int], ...]:
        with self._condition:
            cached = self._ranges_cache
            if cached is None:
                cached = _fragment_ranges(
                    self._completed_bits, self.chunk_size, self.remote.size
                )
                self._ranges_cache = cached
            return cached

    def completion_snapshot(self) -> tuple[int, int, tuple[tuple[int, int], ...], bool]:
        """Одним захватом получить маску, байты, интервалы и полноту."""
        with self._condition:
            bits = self._completed_bits
            cached = self._ranges_cache
            if cached is None:
                cached = _fragment_ranges(bits, self.chunk_size, self.remote.size)
                self._ranges_cache = cached
            return bits, self._downloaded_for(bits), cached, bits == self._full_bits

    def complete(self) -> bool:
        with self._condition:
            return self._completed_bits == self._full_bits

    def publish(self, target: Path) -> Path:
        with self._disk, self._condition:
            if self._completed_bits != self._full_bits:
                raise DownloadError(ErrorCode.NETWORK_ERROR, "ролик скачан не целиком")
            self._publishing = True
            try:
                # Свои чтения — факт: ждём, пока закроется последнее.
                while self._readers and not self._stopped:
                    self._condition.wait(timeout=0.5)
                if self._stopped:
                    raise _StoppedError
                target.parent.mkdir(parents=True, exist_ok=True)
                try:
                    # Повторы — только от чужого процесса (антивирус, индексатор
                    # Windows), который ненадолго открывает новый файл. Своих
                    # читателей здесь уже нет. Не отпустил за секунду — отказ с
                    # причиной, и просмотр идёт дальше из каталога докачки
                    # (`local_copy`). Ждём через замок, а не во сне под ним:
                    # карту в это время читает интерфейс.
                    for attempt in range(20):
                        try:
                            self.data.replace(target)
                            break
                        except PermissionError:
                            if attempt == 19:
                                raise
                            self._condition.wait(timeout=0.05)
                    self.data = target
                    self.manifest.unlink(missing_ok=True)
                except OSError as exc:
                    raise output_error(exc, self.url) from exc
                return target
            finally:
                self._publishing = False
                self._condition.notify_all()


class ChunkScheduler:
    """Загрузка фрагментов по приоритетам: то, что ждёт плеер, раньше фона."""

    def __init__(
        self,
        store: ChunkStore,
        fingerprint: str,
        stopped: Callable[[], bool],
        on_map: Callable[[DownloadMap], None] | None,
        on_playable: Callable[[bool], None] | None,
        on_stall: Callable[[float], None] | None = None,
    ) -> None:
        self.store = store
        self.fingerprint = fingerprint
        self._external_stopped = stopped
        self._on_map = on_map
        self._on_playable = on_playable
        self._on_stall = on_stall
        self._condition = threading.Condition()
        self._queue: list[tuple[int, int, int]] = []
        self._sequence = 0
        self._active: set[int] = set()
        # Фрагменты, которых прямо сейчас ждёт проигрыватель. Повтор после
        # обрыва возвращает такой фрагмент в голову очереди, а не в фон.
        self._demanded: set[int] = set()
        self._attempts: dict[int, int] = {}
        self._workers: list[threading.Thread] = []
        self._sessions: set[pinned_http.RangeSession] = set()
        self._started = False
        self._stopped = False
        self._failure: DownloadError | None = None
        self._target = (0, 0)
        # Плотная маска стартового окна. Проверка «всё окно готово» — один
        # AND и сравнение независимо от числа фрагментов в окне.
        self._required_bits = 0
        self._window_last = -1
        self._playable = False
        self._began = _clock()
        self._session_bytes = 0
        self._speed = 0
        # Сколько байт уже пришло во фрагменты, которые ещё качаются.
        self._in_flight: dict[int, int] = {}
        self._noticed_at = _clock()
        self._complete = threading.Event()
        self._notification_sequence = 0
        self._notify_lock = threading.RLock()
        self.store.set_reader_demand(self._demand)

    def start(self) -> None:
        with self._condition:
            if self._started or self._stopped or self._external_stopped():
                return
            self._started = True
        if self.store.complete():
            self._notify()
            self._complete.set()
            with self._condition:
                self._stopped = True
            return
        with self._condition:
            targeted = bool(self._required_bits)
        # Окно могли поставить раньше старта — оно новее, его не трогаем.
        # Без него начинаем с минимума у начала файла.
        if not targeted:
            self.set_target(0.0, 0.0, self.store.chunk_size * protocol.MIN_BUFFER_FRAGMENTS)
        with self._condition:
            if self._stopped or self._external_stopped():
                return
            for number in range(min(_WORKERS, self.store.count)):
                worker = threading.Thread(
                    target=self._run,
                    name=f"mda-room-fragment-{number}",
                    daemon=True,
                )
                worker.start()
                self._workers.append(worker)

    def schedule(self, index: int, priority: int) -> None:
        if index < 0 or index >= self.store.count or self.store.completed(index):
            return
        with self._condition:
            self._push(index, priority)
            self._condition.notify()

    def _push(self, index: int, priority: int) -> None:
        """Поставить фрагмент в очередь. Зовётся под ``self._condition``."""
        self._sequence += 1
        heapq.heappush(self._queue, (priority, self._sequence, index))

    def _demand(self, index: int) -> None:
        """Проигрыватель ждёт фрагмент: он идёт первым, из ждущих — свежий.

        После перемотки mpv бросает прежнее чтение, а его поток ещё ждёт свой
        фрагмент. Свежий запрос важнее: это то место, которое смотрит
        человек, — поэтому среди ждущих очередь обратная.
        """
        if index < 0 or index >= self.store.count or self.store.completed(index):
            return
        with self._condition:
            self._demanded.add(index)
            self._sequence += 1
            heapq.heappush(self._queue, (_DEMAND, -self._sequence, index))
            self._condition.notify()

    def _priority_of(self, index: int) -> int:
        """Место фрагмента в очереди сейчас. Зовётся под ``self._condition``."""
        if index in self._demanded:
            return _DEMAND
        if self._required_bits & (1 << index):
            return _REQUIRED
        return _AHEAD if index > self._window_last else _BEHIND

    def set_target(self, position: float, duration: float, wanted: int) -> None:
        start, end = protocol.buffer_window(
            position,
            duration,
            self.store.remote.size,
            wanted,
            fragment_bytes=self.store.chunk_size,
        )
        first = self.store.index_of(start)
        last = self.store.index_of(max(start, end - 1))
        window = range(first, last + 1)
        # Начало и конец файла нужны при любом окне: в начале лежит
        # заголовок, а Matroska и старые MP4 держат оглавление в конце.
        window_bits = ((1 << (last - first + 1)) - 1) << first
        required_bits = window_bits | 1 | (1 << (self.store.count - 1))
        done = self.store.completed_bits()
        with self._condition:
            self._target = (start, end)
            self._required_bits = required_bits
            self._window_last = last
            self._playable = False
            # Очередь строится заново от новой позиции. Фон за окном идёт
            # вперёд к концу и лишь потом возвращается к началу: формула
            # запаса считает, что докачка продолжается сразу за окном. Раньше
            # после перемотки на середину фон шёл с начала файла, а место
            # просмотра докачивалось по фрагменту на каждый запрос плеера.
            # Ожидание проигрывателя в новом окне переживает перестройку.
            # Ожидание вне окна — чтение прежней позиции, которое mpv после
            # перемотки бросил, а поток шлюза ещё ждёт: оно идёт после окна,
            # но раньше фона. Иначе каждая брошенная перемотка ставила
            # фрагмент прежнего места перед окном, которого ждёт комната.
            abandoned = {
                index for index in self._demanded
                if not required_bits & (1 << index)
            }
            self._demanded -= abandoned
            self._queue = [
                entry for entry in self._queue
                if entry[0] == _DEMAND and entry[2] not in abandoned
            ]
            heapq.heapify(self._queue)
            for index in sorted(abandoned):
                if not done & (1 << index):
                    self._push(index, _ABANDONED)
            for index in dict.fromkeys((0, self.store.count - 1, *window)):
                if not done & (1 << index):
                    self._push(index, _REQUIRED)
            for index in range(last + 1, self.store.count):
                if not done & (1 << index) and not required_bits & (1 << index):
                    self._push(index, _AHEAD)
            for index in range(first):
                if not done & (1 << index) and not required_bits & (1 << index):
                    self._push(index, _BEHIND)
            self._condition.notify_all()
        self._notify()

    def _next(self) -> int | None:
        with self._condition:
            while not self._stopped and not self._external_stopped():
                while self._queue:
                    _priority, _order, index = heapq.heappop(self._queue)
                    if self.store.completed(index) or index in self._active:
                        continue
                    self._active.add(index)
                    return index
                self._condition.wait(timeout=0.5)
            return None

    def _run(self) -> None:
        session = pinned_http.RangeSession()
        with self._condition:
            if self._stopped or self._external_stopped():
                session.close()
                return
            self._sessions.add(session)
        try:
            self._download(session)
        except Exception as exc:
            # A dead child must wake the owning fetch task. Otherwise its
            # wait_complete() and the single-worker pool never finish.
            log.exception("Поток загрузки фрагментов завершился с ошибкой")
            self._failure = DownloadError(
                ErrorCode.UNKNOWN,
                f"поток фрагментов завершился: {type(exc).__name__}",
            )
            self.store.fail(self._failure)
            self.stop()
        finally:
            session.close()
            with self._condition:
                self._sessions.discard(session)

    def _download(self, session: pinned_http.RangeSession) -> None:
        while True:
            index = self._next()
            if index is None:
                return
            with self._condition:
                self._in_flight[index] = 0
            try:
                payload = pinned_http.read_range(
                    self.store.url,
                    self.fingerprint,
                    self.store.start(index),
                    self.store.end(index) - 1,
                    expected_size=self.store.remote.size,
                    expected_etag=self.store.remote.etag,
                    stopped=lambda: self._stopped or self._external_stopped(),
                    on_bytes=functools.partial(self._count_bytes, index),
                    session=session,
                )
                self.store.write(index, payload)
                with self._condition:
                    self._attempts.pop(index, None)
                    self._demanded.discard(index)
                    self._in_flight.pop(index, None)
                self._notify()
                if self.store.complete():
                    self._complete.set()
                    with self._condition:
                        self._stopped = True
                        self._condition.notify_all()
                    return
            except (pinned_http.Stopped, _StoppedError):
                return
            except DownloadError as error:
                if self._stopped or self._external_stopped():
                    return
                attempt = self._attempts.get(index, 0) + 1
                self._attempts[index] = attempt
                if error.code != ErrorCode.NETWORK_ERROR or attempt >= _MAX_FAILURES:
                    self._failure = error
                    self.store.fail(error)
                    self._complete.set()
                    with self._condition:
                        self._stopped = True
                        self._condition.notify_all()
                    return
                if self._external_stopped():
                    return
                with self._condition:
                    self._active.discard(index)
                delay = min(30.0, 2.0**min(attempt - 1, 5))
                # Повтор идёт молча, а под полосой висела бы последняя
                # скорость до обрыва. Человеку — «связь прервалась».
                with self._notify_lock:
                    if self._on_stall is not None:
                        try:
                            self._on_stall(delay)
                        except Exception:
                            log.exception("Слушатель обрыва связи упал")
                # Отменённая загрузка не должна держать поток и loopback-сервер
                # всю паузу перед повтором.
                with self._condition:
                    self._condition.wait_for(
                        lambda: self._stopped or self._external_stopped(),
                        timeout=delay,
                    )
                    if self._stopped or self._external_stopped():
                        return
                    priority = self._priority_of(index)
                self.schedule(index, priority)
            finally:
                with self._condition:
                    self._active.discard(index)
                    self._in_flight.pop(index, None)

    def _count_bytes(self, index: int, amount: int) -> None:
        """Пришли байты — учесть их в скорости канала, не дожидаясь конца фрагмента.

        Считать одни законченные фрагменты нельзя: два потока качают
        параллельно, и к концу первого фрагмента второй почти готов, но не в
        счёт. Замер выходил вдвое ниже канала, окно по нему — почти весь
        ролик, и медленный участник ждал старта в полтора раза дольше.

        Раз в секунду пришедшее уходит и снимком. Иначе доля стояла до
        конца фрагмента: при двух потоках на 60 КБ/с — больше двух минут,
        и хозяин объявлял «загрузка стоит на месте» тому, кто всё это
        время качал.
        """
        with self._condition:
            self._session_bytes += amount
            now = _clock()
            elapsed = max(0.001, now - self._began)
            self._speed = int(self._session_bytes / elapsed)
            if index in self._in_flight:
                self._in_flight[index] += amount
            due = now - self._noticed_at >= _PROGRESS_EVERY_SEC
        if due:
            self._notify()

    def forget_listeners(self) -> None:
        """Больше никому не сообщать о фрагментах.

        Слушатели принадлежат задаче докачки, а шлюз продолжает отдавать
        плееру те же данные и после её конца. UI удаляет объект сигналов
        задачи, и следующее уведомление падало «Signal source has been
        deleted». Под тем же замком, что и рассылка: начатая доходит до
        живого объекта, новая уже никого не ищет.
        """
        with self._notify_lock:
            self._on_map = None
            self._on_playable = None
            self._on_stall = None

    def _notify(self) -> None:
        # Снять, пронумеровать и отдать — одной неделимой операцией. Два
        # потока заканчивают фрагменты одновременно, и номер, выданный после
        # несогласованного снятия, позволял старому снимку обогнать новый.
        with self._notify_lock:
            done, downloaded, ranges, complete = self.store.completion_snapshot()
            with self._condition:
                self._noticed_at = _clock()
                downloaded += sum(
                    received for index, received in self._in_flight.items()
                    if not done & (1 << index)
                )
                required_bits = self._required_bits
                playable = bool(required_bits) and done & required_bits == required_bits
                changed = playable != self._playable
                self._playable = playable
                target = self._target
                speed = self._speed
                self._notification_sequence += 1
                sequence = self._notification_sequence
            snapshot = DownloadMap(
                total=self.store.remote.size,
                downloaded=downloaded,
                ranges=ranges,
                target=target,
                speed=speed,
                complete=complete,
                sequence=sequence,
            )
            if self._on_map is not None:
                try:
                    self._on_map(snapshot)
                except Exception:
                    log.exception("Слушатель карты фрагментов упал")
            if changed and self._on_playable is not None:
                try:
                    self._on_playable(playable)
                except Exception:
                    log.exception("Слушатель готовности окна упал")

    def wait_complete(self) -> None:
        try:
            while not self._complete.wait(timeout=0.5):
                if self._external_stopped():
                    raise pinned_http.Stopped
            if self._failure is not None:
                raise self._failure
            if not self.store.complete():
                raise pinned_http.Stopped
        except BaseException:
            self.stop()
            raise
        finally:
            self.wait_stopped()

    def wait_stopped(self) -> None:
        """Wait in the owning fetch worker, never in the GUI stop request.

        Completion/cancellation wakes the owner before a writer may finish
        fsync and its manifest. The owner must keep its folder lease until
        every child has actually exited; timeout cannot grant it to a retry.
        """
        with self._condition:
            workers = tuple(self._workers)
        pending = sum(worker.is_alive() for worker in workers)
        began = _clock()
        if pending:
            log.debug("Жду физического завершения потоков фрагментов: %s", pending)
        for worker in workers:
            worker.join()
        if pending:
            log.debug("Потоки фрагментов завершены за %.3f с", _clock() - began)

    @property
    def drained(self) -> bool:
        with self._condition:
            return self._stopped and not any(worker.is_alive() for worker in self._workers)

    @property
    def playable(self) -> bool:
        with self._condition:
            return self._playable

    def stop(self) -> None:
        with self._condition:
            self._stopped = True
            sessions = list(self._sessions)
            self._condition.notify_all()
        for session in sessions:
            session.close()
        self.store.stop()
        self._complete.set()


class _ReadLease:
    def __init__(self, connection: socket.socket) -> None:
        self.connection = connection
        self.cancelled = threading.Event()
        self.waiting = False

    def input_ended(self) -> bool:
        try:
            readable, _, errors = select.select([self.connection], [], [self.connection], 0)
            return bool(errors) or (bool(readable) and not self.connection.recv(1, socket.MSG_PEEK))
        except (OSError, ValueError):
            return True


class _Gateway(BoundedHTTPServer):
    max_connections = _MAX_GATEWAY_READERS * 2
    allow_reuse_address = False

    def __init__(self, store: ChunkStore, token: str) -> None:
        self.store = store
        self.token = token
        self._reader_lock = threading.Lock()
        self._reader_leases: dict[_ReadLease, None] = {}
        super().__init__(("127.0.0.1", 0), _GatewayHandler)

    def acquire_reader(self, connection: socket.socket) -> _ReadLease | None:
        revoked = None
        with self._reader_lock:
            if len(self._reader_leases) >= _MAX_GATEWAY_READERS:
                # FIN может означать живой half-close. Сам по себе он не
                # отменяет запрос. Только при исчерпании квоты новый запрос
                # вытесняет старейший ожидающий с завершённым вводом: это
                # явная граница актуальности, а не ложный успешный EOF.
                for older in self._reader_leases:
                    if older.waiting and older.input_ended():
                        revoked = older
                        break
                if revoked is None:
                    return None
                self._reader_leases.pop(revoked)
                revoked.cancelled.set()
            lease = _ReadLease(connection)
            self._reader_leases[lease] = None
        if revoked is not None:
            close_socket(revoked.connection)
            self.store.wake_readers()
        return lease

    def release_reader(self, lease: _ReadLease) -> None:
        with self._reader_lock:
            self._reader_leases.pop(lease, None)

    def reader_waiting(self, lease: _ReadLease, waiting: bool) -> None:
        with self._reader_lock:
            lease.waiting = waiting

    def handle_error(self, _request: object, _client_address: object) -> None:
        error = sys.exc_info()[1]
        if self.stopping and isinstance(error, OSError):
            return
        if isinstance(error, ConnectionError):
            # Проигрыватель бросил соединение — при каждой перемотке это
            # обычное дело. Трасса в stderr на каждый такой случай — шум.
            log.debug("Шлюз ролика: соединение оборвал проигрыватель: %s", error)
            return
        log.exception("Шлюз ролика комнаты: сбой обработки запроса")


class _GatewayHandler(IdleLimitedHandler):
    protocol_version = "HTTP/1.1"
    server_version = "MDA"
    sys_version = ""

    @property
    def gateway(self) -> _Gateway:
        return self.server  # type: ignore[return-value]

    def log_message(self, _format: str, *_args: object) -> None:
        return

    def do_HEAD(self) -> None:
        if not self._valid_path():
            return
        self._headers(HTTPStatus.OK, 0, self.gateway.store.remote.size - 1, head=True)

    def do_GET(self) -> None:
        if not self._valid_path():
            return
        lease = self.gateway.acquire_reader(self.connection)
        if lease is None:
            self.send_error(HTTPStatus.SERVICE_UNAVAILABLE)
            return
        try:
            parsed = self._requested_range()
            if parsed is None:
                return
            start, end, partial = parsed
            self._headers(
                HTTPStatus.PARTIAL_CONTENT if partial else HTTPStatus.OK,
                start,
                end,
            )
            self.gateway.store.read(
                start, end - start + 1, self.wfile,
                stopped=lambda: lease.cancelled.is_set() or self.gateway.stopping,
                waiting=lambda value: self.gateway.reader_waiting(lease, value),
            )
        # ConnectionError целиком: Windows рвёт брошенное mpv соединение как
        # ConnectionAbortedError, которого среди BrokenPipe/Reset нет.
        except (OSError, _StoppedError, DownloadError):
            self.close_connection = True
        finally:
            self.gateway.release_reader(lease)

    def _valid_path(self) -> bool:
        if self.path.partition("?")[0] == f"/{self.gateway.token}/media":
            return True
        self.send_error(HTTPStatus.NOT_FOUND)
        return False

    def _requested_range(self) -> tuple[int, int, bool] | None:
        size = self.gateway.store.remote.size
        header = self.headers.get("Range")
        if not header:
            return 0, size - 1, False
        found = _RANGE.fullmatch(header.strip())
        if found is None or (not found.group(1) and not found.group(2)):
            self.send_error(HTTPStatus.REQUESTED_RANGE_NOT_SATISFIABLE)
            return None
        try:
            if found.group(1):
                start = int(found.group(1))
                end = int(found.group(2)) if found.group(2) else size - 1
            else:
                suffix = int(found.group(2))
                start = max(0, size - suffix)
                end = size - 1
        except ValueError:
            self.send_error(HTTPStatus.REQUESTED_RANGE_NOT_SATISFIABLE)
            return None
        if start < 0 or start >= size or end < start:
            self.send_response(HTTPStatus.REQUESTED_RANGE_NOT_SATISFIABLE)
            self.send_header("Content-Range", f"bytes */{size}")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return None
        return start, min(end, size - 1), True

    def _headers(self, status: HTTPStatus, start: int, end: int, *, head: bool = False) -> None:
        size = self.gateway.store.remote.size
        length = 0 if head else end - start + 1
        self.send_response(status)
        self.send_header("Content-Type", self.gateway.store.remote.content_type)
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(size if head else length))
        if status == HTTPStatus.PARTIAL_CONTENT:
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        self.send_header("Connection", "close")
        self.end_headers()


class FragmentedMedia:
    """Загрузчик и loopback-адрес одного ролика комнаты."""

    def __init__(
        self,
        url: str,
        folder: Path,
        fingerprint: str,
        *,
        stopped: Callable[[], bool],
        on_map: Callable[[DownloadMap], None] | None = None,
        on_playable: Callable[[bool], None] | None = None,
        on_stall: Callable[[float], None] | None = None,
    ) -> None:
        remote = pinned_http.probe_file(url, fingerprint, stopped=stopped)
        if remote.size > _MAX_MEDIA_BYTES:
            raise DownloadError(
                ErrorCode.NO_SPACE,
                "ролик комнаты больше предела локальной копии в 16 ГиБ",
            )
        self.store = ChunkStore(folder, url, remote)
        remaining = remote.size - self.store.downloaded_bytes()
        try:
            free = shutil.disk_usage(folder).free
        except OSError as exc:
            raise output_error(exc, url) from exc
        if remaining > max(0, free - _FREE_SPACE_RESERVE):
            raise DownloadError(
                ErrorCode.NO_SPACE,
                f"ролику комнаты нужно ещё {remaining} байт, свободно {free}",
            )
        self.scheduler = ChunkScheduler(
            self.store, fingerprint, stopped, on_map, on_playable, on_stall
        )
        self._token = secrets.token_urlsafe(24)
        self._gateway = _Gateway(self.store, self._token)
        self._gateway_thread = threading.Thread(
            target=self._gateway.serve_forever,
            name="mda-room-loopback",
            daemon=True,
        )
        self._lifecycle = threading.Lock()
        self._started = False
        self._closed = False
        self._close_thread: threading.Thread | None = None
        self._close_started = False
        with _sources_lock:
            _playback_sources[self.playback_url] = self.store

    @property
    def playback_url(self) -> str:
        port = self._gateway.server_address[1]
        return f"http://127.0.0.1:{port}/{self._token}/media"

    @property
    def playable(self) -> bool:
        return self.scheduler.playable

    @property
    def saved_bytes(self) -> int:
        """Байты законченных фрагментов на диске — то, что переживёт отказ."""
        return self.store.downloaded_bytes()

    def start(self) -> None:
        with self._lifecycle:
            if self._closed or self._started:
                return
            self._started = True
            self._gateway_thread.start()
            self.scheduler.start()

    def set_target(self, position: float, duration: float, wanted: int) -> None:
        self.scheduler.set_target(position, duration, wanted)

    def wait_complete(self) -> None:
        self.scheduler.wait_complete()

    def forget_listeners(self) -> None:
        self.scheduler.forget_listeners()

    def wait_stopped(self) -> None:
        """Join download writers from their owning worker after close()."""
        self.scheduler.wait_stopped()

    def publish(self, target: Path) -> Path:
        return self.store.publish(target)

    @property
    def drained(self) -> bool:
        with self._lifecycle:
            closed, closer, closing = self._closed, self._close_thread, self._close_started
        return (
            closed and closing and self.scheduler.drained
            and not self._gateway_thread.is_alive()
            and (closer is None or not closer.is_alive()) and self._gateway.drained
        )

    def begin_shutdown(self) -> None:
        with self._lifecycle:
            if self._closed:
                return
            self._closed = True
            started = self._started
        with _sources_lock:
            _playback_sources.pop(self.playback_url, None)
        # Загрузка и ждущие чтения останавливаются сразу.
        self.scheduler.stop()
        self._gateway.begin_shutdown()
        if not started:
            self._gateway.server_close()
            self._close_started = True
            return
        # Цикл шлюза замечает остановку раз в полсекунды, а зовут нас из
        # потока интерфейса при каждой смене ролика и выходе из комнаты:
        # окно вставало на полсекунды. Шлюз дожидается себя в фоне.
        self._close_thread = threading.Thread(
            target=self._close_gateway, name="mda-room-loopback-close", daemon=True
        )
        self._close_thread.start()
        self._close_started = True

    def close(self) -> None:
        self.begin_shutdown()

    def _close_gateway(self) -> None:
        self._gateway.shutdown()
        self._gateway.server_close()
        if self._gateway_thread.is_alive():
            self._gateway_thread.join(timeout=2.0)
