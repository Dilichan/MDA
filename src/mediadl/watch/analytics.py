"""Playback evidence from existing player reports, with no timers or I/O.

The controller owns this observer. The archive owns persistence; player
children never create a second observer. All submitted values are cumulative
per run so a retried or reordered batch cannot increment a total twice.
"""

from __future__ import annotations

import hashlib
import logging
import math
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from mediadl.core.coverage import merge_intervals
from mediadl.core.viewing_history import ViewingContext, append_motion, append_segment
from mediadl.services.statistics import feature_event
from mediadl.utils.url_parser import normalize_url

log = logging.getLogger(__name__)
MAX_GAP_SECONDS = 2.0
FLUSH_SECONDS = 15.0
MAX_INTERVALS = 512


@dataclass(frozen=True, slots=True)
class PlaybackSample:
    source: str
    generation: int
    position: float
    duration: float
    sampled_at_ms: int
    ready: bool
    paused: bool
    buffering: bool = False
    seeking: bool = False
    ended: bool = False
    speed: float = 1.0
    pending: bool = False
    backend: str = "native"
    audio_language: str = ""
    subtitle_language: str = ""
    audio_explicit: bool = False
    subtitle_explicit: bool = False


def content_identity(kind: str, value: str) -> str:
    """Separate namespaces; preserve arbitrary URL query/auth identity.

    Files use the disk owner's validated persistent ID, never GUI stat/hash.
    A URL identifies the original source, not an inferred byte-for-byte copy.
    """
    if kind not in {"local", "url"} or not isinstance(value, str) or not value:
        return ""
    normalized = normalize_url(value) if kind == "url" else value
    return hashlib.sha256(f"MDA content v1\0{kind}\0{normalized}".encode()).hexdigest()


def _submit(payload: dict[str, Any]) -> bool:
    from mediadl.services.statistics import get_archive

    archive = get_archive()
    return archive.record_playback(payload) if archive is not None else False


class PlaybackObserver:
    def __init__(self, submit: Callable[[dict[str, Any]], bool] = _submit,
                 *, level: Callable[[], int] | None = None,
                 now: Callable[[], float] = time.monotonic,
                 wall: Callable[[], float] = time.time) -> None:
        self._submit = submit
        self._level = level or (lambda: logging.getLogger().getEffectiveLevel())
        self._now = now
        self._wall = wall
        self._previous_wall: float | None = None
        self._identity: tuple[str, int, str] | None = None
        self._previous: PlaybackSample | None = None
        self._previous_context: dict[str, Any] = {}
        self._previous_level = self._level()
        self._last_flush = self._now()
        self._dirty = False
        self._data: dict[str, Any] = {}
        self._sleep_identity: tuple[str, int, str] | None = None
        self._resume_pending: tuple[tuple[str, int, str], float, str] | None = None

    def _begin(self, sample: PlaybackSample, content_id: str, history: ViewingContext | None) -> None:
        self._identity = (sample.source, sample.generation, sample.backend)
        self._data = {
            "id": uuid.uuid4().hex, "sequence": 0, "schema": 2,
            "content_id": content_id, "final": False,
            "source": hashlib.sha256(sample.source.encode("utf-8")).hexdigest(),
            "backend": sample.backend, "duration": 0.0, "intervals": [],
            "coverage_limited": False,
            **dict.fromkeys(("watched", "media", "room", "shared", "shared_observed",
                             "paused", "buffered", "buffer_events", "started", "completed",
                             "sync_observed", "sync_good", "drift_work", "correction_work",
                             "correction_time", "unknown", "failures", "debug_watched"), 0.0),
        }
        if history is not None:
            self._data.update(schema=3, history=history.payload())

    def boundary(self, reason: str = "boundary") -> None:
        """Do not extrapolate the last observation to sleep/quit/restart."""
        if reason in {"failed", "crashed"} and self._data and self._level() <= logging.INFO:
            self._data["failures"] += 1
            self._dirty = True
        self.flush()
        self._previous = None
        self._previous_wall = None
        self._previous_context = {}
        if reason == "sleep":
            self._sleep_identity = self._identity if self._data.get("started") else None
            self._resume_pending = None
        elif reason in {"source", "stop", "level"}:
            self._sleep_identity = None
            self._resume_pending = None
        if reason == "stop":
            # A replacement backend can restart its load generation at 1.
            # Keep any unsubmitted cumulative data until the next flush,
            # but never append the replacement's samples to that old run.
            self._identity = None

    def resumed(self) -> None:
        if self._sleep_identity is not None:
            self._resume_pending = (self._sleep_identity, self._now(), uuid.uuid4().hex)
        self._sleep_identity = None
        self._previous = None

    def flush(self) -> bool:
        if not self._dirty or not self._data:
            return True
        self._data["sequence"] += 1
        payload = {**self._data, "day": datetime.now(UTC).strftime("%Y-%m-%d"),
                   "intervals": [row[:] for row in self._data["intervals"]]}
        if "history" in self._data:
            payload["history"] = {**self._data["history"],
                                  "motion": [row[:] for row in self._data["history"]["motion"]],
                                  "segments": [row[:] for row in self._data["history"]["segments"]]}
        if not self._submit(payload):
            return False
        # The text journal aids diagnostics; aggregates consume typed data,
        # never this translated/formatted message. No source URL or title.
        log.info("playback_summary id=%s seq=%s watched=%.3f room=%.3f shared=%.3f completed=%s",
                 payload["id"], payload["sequence"], payload["watched"],
                 payload["room"], payload["shared"], bool(payload["completed"]))
        self._last_flush = self._now()
        self._dirty = False
        return True

    def observe(self, sample: PlaybackSample, *, room: bool = False,
                shared: bool | None = None, drift: float | None = None,
                uncertainty: float | None = None, content_id: str = "",
                history: ViewingContext | None = None) -> None:
        now, level = self._now(), self._level()
        if (not isinstance(content_id, str) or (content_id and (
                len(content_id) != 64 or any(c not in "0123456789abcdef" for c in content_id)))):
            content_id = ""
        if not sample.source or not all(math.isfinite(v) and v >= 0 for v in
                                       (sample.position, sample.duration, sample.sampled_at_ms)):
            self.boundary()
            return
        identity = sample.source, sample.generation, sample.backend
        prior_history = self._data.get("history", {})
        history_changed = ((history.visit if history else "") != prior_history.get("visit", ""))
        if identity != self._identity or content_id != self._data.get("content_id", "") or history_changed:
            self.boundary("source")
            # Failed submission must not silently replace the only pending
            # cumulative run. Retry on the next report without blocking GUI.
            if self._dirty:
                return
            self._begin(sample, content_id, history)
        if level != self._previous_level:
            self.boundary("level")
            self._previous_level = level
        if level > logging.INFO:
            self._previous = None
            return
        if not 0 < sample.sampled_at_ms <= now * 1000 or now * 1000 - sample.sampled_at_ms > 1000:
            self.boundary("stale")
            return
        previous = self._previous
        sampled_wall = self._wall() - max(0, now - sample.sampled_at_ms / 1000)
        if previous is not None and sample.sampled_at_ms <= previous.sampled_at_ms:
            # Replayed reports/commands cannot count time twice. A pause or
            # invalidation with the same timestamp still closes the interval.
            if sample.paused or sample.buffering or sample.seeking or not sample.ready:
                self.boundary()
            return
        self._data["duration"] = max(self._data["duration"], sample.duration)
        if previous is not None:
            dt = (sample.sampled_at_ms - previous.sampled_at_ms) / 1000
            if 0 < dt <= MAX_GAP_SECONDS:
                if self._previous_wall is not None and abs(sampled_wall - self._previous_wall - dt) <= 0.25:
                    sampled_wall = self._previous_wall + dt
                before = self._playing(previous)
                after = self._playing(sample)
                distance = sample.position - previous.position
                maximum = dt * max(previous.speed, sample.speed) + max(0.05, dt * 0.15)
                if before and after and 0 < distance <= maximum:
                    if self._resume_pending is not None:
                        identity, resumed_at, event_id = self._resume_pending
                        if identity == self._identity:
                            feature_event("sleep_recovery", max(0.0, now - resumed_at), event_id=event_id)
                        self._resume_pending = None
                    self._data["watched"] += dt
                    self._data["media"] += distance
                    self._data["started"] = 1.0
                    if "history" in self._data:
                        append_motion(self._data["history"], previous.sampled_at_ms / 1000,
                                      sample.sampled_at_ms / 1000, previous.position, sample.position)
                        append_segment(
                            self._data["history"], end=sampled_wall, elapsed=dt,
                            start_position=previous.position, end_position=sample.position,
                            previous_wall=self._previous_wall,
                            room=room and bool(self._previous_context.get("room")),
                            audio=sample.audio_language if previous.audio_language == sample.audio_language else "",
                            subtitle=sample.subtitle_language if previous.subtitle_language == sample.subtitle_language else "",
                            explicit_audio=sample.audio_explicit and previous.audio_explicit,
                            explicit_subtitle=sample.subtitle_explicit and previous.subtitle_explicit,
                        )
                    self._data["room"] += dt if room and self._previous_context.get("room") else 0
                    if shared is not None and self._previous_context.get("shared") is not None:
                        self._data["shared_observed"] += dt
                        self._data["shared"] += dt if shared and self._previous_context["shared"] else 0
                    intervals = merge_intervals(self._data["intervals"], previous.position, sample.position)
                    if len(intervals) <= MAX_INTERVALS:
                        self._data["intervals"] = intervals
                    else:
                        self._data["coverage_limited"] = True
                    if level <= logging.DEBUG:
                        self._sync(dt, sample.speed, drift, uncertainty)
                    self._dirty = True
                elif sample.ready and previous.ready and not sample.ended and not previous.ended:
                    if sample.paused and previous.paused and not sample.buffering and not previous.buffering:
                        self._data["paused"] += dt
                        self._dirty = True
                    if level <= logging.DEBUG and sample.buffering and previous.buffering:
                        self._data["buffered"] += dt
                        self._dirty = True
            else:
                self._data["unknown"] += min(dt, 86400)
                self._dirty = True
            if (level <= logging.DEBUG and sample.buffering and not previous.buffering
                    and self._data["started"]):
                self._data["buffer_events"] += 1
                self._dirty = True
        covered = sum(end - start for start, end in self._data["intervals"])
        if (sample.ended and sample.ready and self._data["started"] and sample.duration > 0
                and not self._data["final"]
                and sample.position >= sample.duration - max(2.0, sample.duration * 0.02)):
            self._data["final"] = True
            self._dirty = True
        if (sample.ended and sample.duration > 0 and not self._data["coverage_limited"]
                and not self._data["completed"]
                and covered >= 0.9 * sample.duration
                and sample.position >= sample.duration - max(2.0, sample.duration * 0.02)):
            self._data["completed"] = 1.0
            self._dirty = True
        self._previous = sample
        self._previous_wall = sampled_wall
        self._previous_context = {"room": room, "shared": shared}
        if sample.ended or now - self._last_flush >= FLUSH_SECONDS:
            self.flush()

    @staticmethod
    def _playing(sample: PlaybackSample) -> bool:
        return (sample.ready and not sample.paused and not sample.buffering and not sample.seeking
                and not sample.pending and not sample.ended and math.isfinite(sample.speed)
                and 0.25 <= sample.speed <= 4)

    def _sync(self, dt: float, speed: float, drift: float | None, uncertainty: float | None) -> None:
        self._data["debug_watched"] += dt
        self._data["correction_work"] += abs(speed - 1) * dt
        self._data["correction_time"] += dt if abs(speed - 1) > 0.001 else 0
        if (drift is not None and uncertainty is not None and math.isfinite(drift)
                and math.isfinite(uncertainty) and 0 <= uncertainty <= 0.15):
            self._data["sync_observed"] += dt
            self._data["drift_work"] += abs(drift) * dt
            self._data["sync_good"] += dt if abs(drift) <= 0.2 else 0
