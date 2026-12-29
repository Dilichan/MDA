"""Parent-owned readonly bytes for the private native player media broker.

Resolution and sidecar discovery run in a worker. A child supplies only an
opaque broker id; it never chooses a path or asks the parent to fetch a URL.
"""

from __future__ import annotations

import hashlib
import os
import re
import stat
import threading
from collections.abc import Callable
from pathlib import Path

from mediadl.config.defaults import SUBTITLE_SUFFIXES
from mediadl.utils import state_file
from mediadl.watch.fragmented import ChunkStore, playback_store


class FileSource:
    def __init__(self, path: Path) -> None:
        self._stream = state_file.open_read(path)
        try:
            info = os.fstat(self._stream.fileno())
            if not stat.S_ISREG(info.st_mode) or not 0 <= info.st_size <= (1 << 63) - 1:
                raise OSError("Player source must be a regular file")
        except BaseException:
            self._stream.close()
            raise
        self.size = info.st_size
        self._lock = threading.Lock()

    def read(self, offset: int, length: int, stopped: Callable[[], bool]) -> bytes:
        with self._lock:
            if stopped():
                raise InterruptedError("Player source cancelled")
            self._stream.seek(offset)
            expected = min(length, self.size - offset)
            block = self._stream.read(expected)
            if len(block) != expected:
                raise OSError("Player source became shorter")
            return block

    def wake(self) -> None:
        pass  # Regular file reads are not condition waits.

    def close(self) -> None:
        self._stream.close()  # Broker closes only after its readers have drained.


class FragmentSource:
    def __init__(self, store: ChunkStore) -> None:
        self._store = store
        self.size = store.remote.size

    def read(self, offset: int, length: int, stopped: Callable[[], bool]) -> bytes:
        return self._store.read_available(offset, length, stopped)

    def wake(self) -> None:
        self._store.wake_readers()

    def close(self) -> None:
        self.wake()  # The existing download/gateway owner still owns the store.


def open_source(source: str) -> FileSource | FragmentSource:
    store = playback_store(source)
    if store is not None:
        return FragmentSource(store)
    path = Path(source)
    if not path.is_absolute():
        raise OSError("Player source is not an approved local file or room store")
    return FileSource(path)


def open_sidecars(source: str, stopped: Callable[[], bool]) -> list[tuple[FileSource, str]]:
    """Bounded mpv-exact sibling discovery; never scan from a child's name."""
    path = Path(source)
    if not path.is_absolute():
        return []
    prefix = path.stem.casefold() + "."
    found: list[tuple[FileSource, str]] = []
    try:
        with os.scandir(path.parent) as entries:
            for index, entry in enumerate(entries):
                if stopped():
                    raise InterruptedError("Player subtitle discovery cancelled")
                if index >= 4096 or len(found) >= 16:
                    break
                name = entry.name.casefold()
                if not name.startswith(prefix) or Path(name).suffix not in SUBTITLE_SUFFIXES:
                    continue
                tail = "sub." + name[len(prefix):]
                if not re.fullmatch(r"[a-z0-9._-]{1,64}", tail):
                    # The wire name identifies a format, not a filesystem
                    # path. Keep a selected Unicode/long label's bytes while
                    # retaining the same short ASCII-only protocol boundary.
                    tail = ("sub." + hashlib.sha256(name.encode("utf-8", "surrogatepass")).hexdigest()[:16]
                            + Path(name).suffix)
                if not entry.is_file(follow_symlinks=False):
                    continue
                selected = FileSource(Path(entry.path))
                if selected.size > 16 * 1024 * 1024 or sum(item.size for item, _ in found) + selected.size > 64 * 1024 * 1024:
                    selected.close()
                    continue
                found.append((selected, tail))
        return sorted(found, key=lambda item: item[1])
    except BaseException:
        for selected, _tail in found:
            selected.close()
        raise
