"""Bounded room motion evidence from existing physical player samples.

The owner supplies admission and an exact physical LOAD binding. In particular,
``RoomClient.set_loaded_revision`` alone is not evidence of that binding. Clock
values describe ``sample.sampled_at_ms``, never the later callback time. This
module has no clocks, timers, player polling, networking, or persistence.

Only adjacent fresh samples create motion. Three constant-size spans coalesce
that evidence; periodic sends retain at least one second of real motion for an
EOF report. A submitted receipt is never amended or retried here. The optional
HTTP transport owns its immutable bytes and retry policy.
"""

from __future__ import annotations

import math
import uuid
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from mediadl.watch.analytics import PlaybackSample

MAX_SAMPLE_AGE_MS = 1_000
MAX_SAMPLE_GAP_MS = 2_000
MAX_UNCERTAINTY_MS = 250
MIN_INTERVAL_MS = 250
REPORT_MS = 5_000
RETAIN_MS = 1_000
MAX_INTERVAL_MS = 15_000
_MAX_NUMBER = 2**53
_MAX_DURATION = 365 * 86400
_REASONS = (
    "boundary", "source", "revision", "pause", "seek", "stop", "sleep",
    "transport", "membership", "scope_changed", "consent", "level", "disabled",
    "invalid_context", "invalid_sample", "unbound_source", "stale_sample",
    "sample_gap", "clock_mapping", "no_motion", "implausible_motion",
    "eof_without_motion", "eof_position", "too_short", "enqueue_rejected", "submit_error",
)
_DISCARD_BOUNDARIES = frozenset((
    "sleep", "transport", "membership", "scope_changed", "consent", "level", "disabled",
))


@dataclass(frozen=True, slots=True)
class RoomMotionContext:
    """Immutable room/lease and clock evidence for one physical sample.

    ``admitted`` requires the owner's INFO/DEBUG level, opt-in, confirmed server
    consent, analytics capability, live membership, and live transport checks.
    Scope/connection identities are opaque local guards and never enter the DTO.
    ``loaded_revision`` is nonzero only after the owner matches the exact LOAD's
    physical source, backend and generation to ``source_revision``.
    """

    scope_id: str
    connection_id: str
    membership_generation: int
    transport_generation: int
    source_revision: int
    playback_revision: int
    loaded_revision: int
    playing: bool
    paused: bool
    pending: bool
    server_sample_ms: float
    uncertainty_ms: float
    admitted: bool = False


@dataclass(frozen=True, slots=True)
class RoomMotionInterval:
    """One immutable receipt; only whitelisted analytics/v1 fields are emitted."""

    id: str
    source_revision: int
    playback_revision: int
    start_ms: float
    end_ms: float
    uncertainty_ms: float
    media_start: float
    media_end: float
    duration_seconds: float | None
    final: bool = False

    def payload(self) -> dict[str, Any]:
        value: dict[str, Any] = {
            "id": self.id, "source_revision": self.source_revision,
            "playback_revision": self.playback_revision, "start_ms": self.start_ms,
            "end_ms": self.end_ms, "uncertainty_ms": self.uncertainty_ms,
            "media_start": self.media_start, "media_end": self.media_end, "final": self.final,
        }
        if self.duration_seconds is not None:
            value["duration_seconds"] = self.duration_seconds
        return value


@dataclass(frozen=True, slots=True)
class RoomMotionStats:
    submitted_intervals: int
    submitted_seconds: float
    unknown_samples: int
    unknown_seconds: float
    dropped_intervals: int
    dropped_seconds: float
    unknown_by_reason: tuple[tuple[str, int], ...]
    dropped_by_reason: tuple[tuple[str, int], ...]


@dataclass(frozen=True, slots=True)
class _Span:
    start: float
    end: float
    media_start: float
    media_end: float
    offset_low: float
    offset_high: float
    source_revision: int
    playback_revision: int
    duration: float | None

    @property
    def elapsed(self) -> float:
        return self.end - self.start

    @property
    def uncertainty(self) -> float:
        return (self.offset_high - self.offset_low) / 2

    def join(self, other: _Span) -> _Span:
        # Callers append adjacent evidence only. No media/time gap is bridged.
        return replace(self, end=other.end, media_end=other.media_end,
                       offset_low=min(self.offset_low, other.offset_low),
                       offset_high=max(self.offset_high, other.offset_high),
                       duration=other.duration)


def _number(value: Any) -> bool:
    return type(value) in {int, float} and math.isfinite(value) and 0 <= value < _MAX_NUMBER


def _uint(value: Any) -> bool:
    return type(value) is int and 0 <= value < _MAX_NUMBER


def _duration(value: float) -> float | None:
    return value if 0 < value < _MAX_DURATION else None


class RoomMotionProducer:
    """Single-owner observer; all methods run on the owner's existing sample path.

    ``submit`` has the RoomAnalytics.interval contract. False or an exception
    drops that receipt once and calls ``gap(reason, seconds)``; there is no local
    outbox. ``gap`` receives fixed reasons only. ``flush`` drains all evidence,
    for a boundary/shutdown; automatic coalescing retains an EOF tail instead.
    """

    def __init__(self, submit: Callable[[dict[str, Any]], bool], *,
                 gap: Callable[[str, float], None] | None = None) -> None:
        self._submit = submit
        self._gap = gap
        self._scope: tuple[str, str, int, int] | None = None
        self._identity: tuple[str, int, str, int, int, int] | None = None
        self._terminal: tuple[tuple[str, str, int, int], tuple[str, int, str, int, int, int]] | None = None
        self._previous: tuple[PlaybackSample, RoomMotionContext] | None = None
        self._ready: _Span | None = None
        self._held: _Span | None = None
        self._current: _Span | None = None
        self._last_report: RoomMotionInterval | None = None
        self._submitted_intervals = 0
        self._submitted_seconds = 0.0
        self._unknown_samples = 0
        self._unknown_seconds = 0.0
        self._dropped_intervals = 0
        self._dropped_seconds = 0.0
        self._unknown_reasons = dict.fromkeys(_REASONS, 0)
        self._dropped_reasons = dict.fromkeys(_REASONS, 0)

    @property
    def stats(self) -> RoomMotionStats:
        return RoomMotionStats(
            self._submitted_intervals, self._submitted_seconds, self._unknown_samples,
            self._unknown_seconds, self._dropped_intervals, self._dropped_seconds,
            tuple((key, count) for key, count in self._unknown_reasons.items() if count),
            tuple((key, count) for key, count in self._dropped_reasons.items() if count),
        )

    @property
    def last_report(self) -> RoomMotionInterval | None:
        return self._last_report

    @property
    def pending_seconds(self) -> float:
        span = self._pending()
        return span.elapsed / 1000 if span is not None else 0.0

    def _notify_gap(self, reason: str, seconds: float) -> None:
        if self._gap is not None:
            # Optional accounting cannot interrupt playback or replay a receipt.
            with suppress(Exception):
                self._gap(reason, seconds)

    def _unknown(self, reason: str, seconds: float = 0.0) -> None:
        self._unknown_samples += 1
        self._unknown_seconds += seconds
        self._unknown_reasons[reason] += 1
        self._notify_gap(reason, seconds)

    def _drop(self, span: _Span, reason: str) -> None:
        seconds = span.elapsed / 1000
        self._dropped_intervals += 1
        self._dropped_seconds += seconds
        self._dropped_reasons[reason] += 1
        self._notify_gap(reason, seconds)

    def _pending(self) -> _Span | None:
        result = None
        for span in (self._ready, self._held, self._current):
            if span is not None:
                result = span if result is None else result.join(span)
        return result

    def boundary(self, reason: str = "boundary", *, discard: bool = False) -> bool:
        """End adjacency; scope/consent/sleep boundaries always discard old evidence."""
        reason = reason if reason in self._dropped_reasons else "boundary"
        self._previous = None
        self._identity = None
        if discard or reason in _DISCARD_BOUNDARIES:
            span = self._pending()
            self._ready = self._held = self._current = None
            if span is not None:
                self._drop(span, reason)
            return True
        return self.flush()

    def flush(self) -> bool:
        """Submit actual pending motion once, without extrapolating its endpoint."""
        return self._flush(final=False)

    def _flush(self, *, final: bool, duration: float | None = None) -> bool:
        span = self._pending()
        self._ready = self._held = self._current = None
        if span is None:
            return True
        if duration is not None:
            span = replace(span, duration=duration)
        return self._emit(span, final=final)

    def _emit(self, span: _Span, *, final: bool = False) -> bool:
        uncertainty = span.uncertainty
        if span.elapsed < MIN_INTERVAL_MS or 2 * uncertainty >= span.elapsed:
            self._drop(span, "too_short")
            return False
        if uncertainty > MAX_UNCERTAINTY_MS or span.elapsed > MAX_INTERVAL_MS:
            self._drop(span, "clock_mapping")
            return False
        offset = (span.offset_low + span.offset_high) / 2
        if (span.start + offset < 0 or span.end + offset >= _MAX_NUMBER
                or span.media_end - span.media_start > span.elapsed / 1000 * 4 + .25):
            self._drop(span, "clock_mapping")
            return False
        trimmed_end = span.media_end - (span.media_end - span.media_start) * uncertainty / span.elapsed
        confirmed_final = bool(final and span.duration is not None
                               and trimmed_end >= span.duration - max(.5, span.duration * .01))
        if final and not confirmed_final:
            self._unknown("eof_position")
        report = RoomMotionInterval(
            uuid.uuid4().hex, span.source_revision, span.playback_revision,
            span.start + offset, span.end + offset, uncertainty,
            span.media_start, span.media_end, span.duration, confirmed_final,
        )
        self._last_report = report
        # Payload is detached; neither this object nor any future report mutates it.
        try:
            accepted = self._submit(report.payload())
        except Exception:
            self._drop(span, "submit_error")
            return False
        if not accepted:
            self._drop(span, "enqueue_rejected")
            return False
        self._submitted_intervals += 1
        self._submitted_seconds += span.elapsed / 1000
        return True

    @staticmethod
    def _valid_context(context: RoomMotionContext) -> bool:
        return (
            all(isinstance(value, str) and 0 < len(value) <= 192
                for value in (context.scope_id, context.connection_id))
            and all(_uint(value) for value in (
                context.membership_generation, context.transport_generation,
                context.source_revision, context.playback_revision, context.loaded_revision))
            and all(type(value) is bool for value in (
                context.admitted, context.playing, context.paused, context.pending))
            and _number(context.server_sample_ms) and _number(context.uncertainty_ms)
            and context.uncertainty_ms <= MAX_UNCERTAINTY_MS
        )

    @staticmethod
    def _valid_sample(sample: PlaybackSample) -> bool:
        return (
            isinstance(sample.source, str) and 0 < len(sample.source) <= 65536
            and isinstance(sample.backend, str) and 0 < len(sample.backend) <= 64
            and _uint(sample.generation) and _uint(sample.sampled_at_ms)
            and sample.sampled_at_ms > 0 and _number(sample.position) and _number(sample.duration)
            and (sample.duration == 0 or sample.position <= sample.duration + 2)
            and _number(sample.speed) and .25 <= sample.speed <= 4
            and all(type(value) is bool for value in (
                sample.ready, sample.paused, sample.buffering, sample.seeking,
                sample.ended, sample.pending))
        )

    @staticmethod
    def _playing(sample: PlaybackSample, context: RoomMotionContext, *, eof: bool = False) -> bool:
        return (context.playing and not context.paused and not context.pending
                and sample.ready and (not sample.paused or eof) and not sample.buffering
                and not sample.seeking and not sample.pending and (not sample.ended or eof))

    @staticmethod
    def _edge(before: PlaybackSample, first: RoomMotionContext,
              after: PlaybackSample, last: RoomMotionContext) -> _Span:
        low = min(first.server_sample_ms - before.sampled_at_ms - first.uncertainty_ms,
                  last.server_sample_ms - after.sampled_at_ms - last.uncertainty_ms)
        high = max(first.server_sample_ms - before.sampled_at_ms + first.uncertainty_ms,
                   last.server_sample_ms - after.sampled_at_ms + last.uncertainty_ms)
        return _Span(before.sampled_at_ms, after.sampled_at_ms, before.position, after.position,
                     low, high, first.source_revision, first.playback_revision,
                     _duration(after.duration))

    def _append(self, edge: _Span) -> None:
        pending = self._pending()
        if pending is not None:
            joined = pending.join(edge)
            if (joined.uncertainty > MAX_UNCERTAINTY_MS or joined.elapsed > MAX_INTERVAL_MS
                    or joined.media_end - joined.media_start > joined.elapsed / 1000 * 4 + .25):
                self.flush()
        self._current = edge if self._current is None else self._current.join(edge)
        if self._current.elapsed >= RETAIN_MS:
            if self._held is not None:
                self._ready = self._held if self._ready is None else self._ready.join(self._held)
            self._held, self._current = self._current, None
        if self._ready is not None and self._ready.elapsed >= REPORT_MS:
            ready, self._ready = self._ready, None
            self._emit(ready)

    def observe(self, sample: PlaybackSample, context: RoomMotionContext, *, now_ms: float) -> None:
        """Consume one existing sample; ``now_ms`` is the owner's monotonic receipt time."""
        if not self._valid_context(context):
            self.boundary("invalid_context", discard=True)
            self._scope = None
            self._unknown("invalid_context")
            return
        scope = (context.scope_id, context.connection_id,
                 context.membership_generation, context.transport_generation)
        if self._scope is not None and scope != self._scope:
            self.boundary("scope_changed", discard=True)
        self._scope = scope
        if not context.admitted:
            self.boundary("disabled", discard=True)
            return
        if not self._valid_sample(sample) or not _number(now_ms):
            self.boundary("invalid_sample")
            self._unknown("invalid_sample")
            return
        if context.loaded_revision == 0 or context.loaded_revision != context.source_revision:
            self.boundary("unbound_source")
            self._unknown("unbound_source")
            return
        identity = (sample.source, sample.generation, sample.backend, context.source_revision,
                    context.playback_revision, context.loaded_revision)
        if sample.ended and self._terminal == (scope, identity):
            return
        if not sample.ended:
            self._terminal = None
        if self._identity != identity:
            self.boundary("revision")
            self._identity = identity
        if not 0 <= now_ms - sample.sampled_at_ms <= MAX_SAMPLE_AGE_MS:
            self.boundary("stale_sample")
            self._unknown("stale_sample")
            return
        previous = self._previous
        playing = self._playing(sample, context, eof=sample.ended)
        if previous is not None and sample.sampled_at_ms <= previous[0].sampled_at_ms:
            # A repeated physical sample cannot add seconds, but can stop motion
            # or confirm EOF against an unsent real tail at the same endpoint.
            if sample.ended and playing and sample.sampled_at_ms == previous[0].sampled_at_ms:
                self._finish(sample)
            elif not playing:
                self.boundary("pause" if sample.paused or context.paused else "boundary")
            return
        if not playing:
            self.boundary("seek" if sample.seeking else "pause")
            return
        if previous is not None:
            before, first = previous
            elapsed = sample.sampled_at_ms - before.sampled_at_ms
            distance = sample.position - before.position
            maximum = min(
                elapsed / 1000 * max(before.speed, sample.speed) + max(.05, elapsed / 1000 * .15),
                elapsed / 1000 * 4 + .25,
            )
            reason = ""
            if elapsed > MAX_SAMPLE_GAP_MS:
                reason = "sample_gap"
            elif distance <= 0:
                # A stationary EOF may still confirm the real retained tail.
                reason = "" if sample.ended and distance == 0 else "no_motion"
            elif distance > maximum:
                reason = "implausible_motion"
            else:
                edge = self._edge(before, first, sample, context)
                if edge.uncertainty > MAX_UNCERTAINTY_MS:
                    reason = "clock_mapping"
                else:
                    self._append(edge)
            if reason:
                self.flush()
                self._unknown(reason, min(elapsed / 1000, 86400.0))
        self._previous = (sample, context)
        if sample.ended:
            self._finish(sample)

    def _finish(self, sample: PlaybackSample) -> None:
        span = self._pending()
        duration = _duration(sample.duration)
        endpoint = span is not None and span.media_end == sample.position
        final = bool(endpoint and duration is not None
                     and sample.position >= duration - max(.5, duration * .01))
        if not endpoint:
            self._unknown("eof_without_motion")
        elif not final:
            self._unknown("eof_position")
        self._flush(final=final, duration=duration)
        if self._scope is not None and self._identity is not None:
            self._terminal = self._scope, self._identity
        self._previous = None
        self._identity = None
