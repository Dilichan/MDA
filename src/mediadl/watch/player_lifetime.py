"""Copy ownership shared by the native and browser playback backends."""

from __future__ import annotations

from collections.abc import Callable
from typing import Protocol


class SourceLease(Protocol):
    def close(self) -> None: ...


class SourceLeases:
    """Keep requested media until a replacement opens or the backend drains."""

    def __init__(self) -> None:
        self.acquire: Callable[[str], SourceLease | None] | None = None
        self._held: dict[str, SourceLease] = {}

    def hold(self, source: str) -> None:
        if source and source not in self._held and self.acquire is not None:
            lease = self.acquire(source)
            if lease is not None:
                self._held[source] = lease

    def confirmed(self, source: str) -> None:
        # A command ACK alone does not close the previous media. Call only
        # after the replacement is actually ready, or after physical drain.
        for previous in tuple(self._held):
            if previous != source:
                self._held.pop(previous).close()

    def clear(self) -> None:
        self.confirmed("")
