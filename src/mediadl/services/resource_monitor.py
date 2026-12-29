"""Один спящий сборщик ресурсов DEBUG, без Qt и сетевых запросов в worker."""

from __future__ import annotations

import copy
import json
import logging
import threading
from typing import Any

from mediadl.utils.processes import ProcessSampler

log = logging.getLogger(__name__)
RESOURCE_INTERVAL_SECONDS = 30.0


class ResourceMonitor:
    def __init__(self, *, sampler: ProcessSampler | None = None,
                 interval_seconds: float = RESOURCE_INTERVAL_SECONDS) -> None:
        self._sampler = sampler or ProcessSampler()
        self._interval = max(0.01, interval_seconds)
        self._lock = threading.Lock()
        self._wake = threading.Event()
        self._enabled = False
        self._closed = False
        self._generation = 0
        self._latest: dict[str, Any] | None = None
        self._thread: threading.Thread | None = None

    def set_enabled(self, enabled: bool) -> None:
        with self._lock:
            if self._closed or self._enabled == enabled:
                return
            self._enabled = enabled
            self._generation += 1
            self._latest = None
            self._wake.set()
            if enabled and self._thread is None:
                self._thread = threading.Thread(
                    target=self._run, name="mda-resource-monitor", daemon=True,
                )
                self._thread.start()

    def snapshot(self) -> dict[str, Any] | None:
        with self._lock:
            return copy.deepcopy(self._latest)

    @property
    def drained(self) -> bool:
        with self._lock:
            return self._closed and (self._thread is None or not self._thread.is_alive())

    def begin_shutdown(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            self._enabled = False
            self._latest = None
            self._generation += 1
            self._wake.set()
            if self._thread is None:
                self._sampler.reset()

    def close(self) -> None:
        self.begin_shutdown()
        with self._lock:
            worker = self._thread
        if worker is not None and worker is not threading.current_thread():
            worker.join(timeout=0.2)

    def seal_shutdown(self) -> None:
        self.begin_shutdown()

    def _run(self) -> None:
        generation = -1
        while True:
            self._wake.clear()
            with self._lock:
                closed, enabled, requested = self._closed, self._enabled, self._generation
            if closed:
                self._sampler.reset()
                return
            if not enabled:
                self._wake.wait()
                continue
            try:
                if generation != requested:
                    self._sampler.reset()
                    generation = requested
                sample = self._sampler.sample()
                text = json.dumps(sample, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
                with self._lock:
                    if self._enabled and not self._closed and self._generation == requested:
                        self._latest = sample
                        log.debug("resource_sample %s", text)
            except Exception as exc:
                # Диагностика не меняет работу просмотрщика и не создаёт
                # рекурсивные ERROR-отчёты при собственном отказе.
                log.debug("Ресурсы не измерены: %s", type(exc).__name__)
            self._wake.wait(self._interval)
