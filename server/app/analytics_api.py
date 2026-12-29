"""Versioned optional analytics, independent of room protocol 23.

No administrative data is available through a peer bearer. Every await before
admission rechecks the exact peer, transport, room instance and membership lease.
"""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import hashlib
import json
import math
import os
import re
import time
from collections import OrderedDict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from aiohttp import web

from app import protocol
from app.analytics import MAX_BATCH, MAX_BODY, MAX_INTERVAL_MS, AnalyticsBusyError, AnalyticsStore
from app.rooms import MAX_MOTION_WINDOWS, MOTION_LATE_WINDOW_MS, Peer, Room, RoomError

ANALYTICS_KEY = web.AppKey("analytics_v1", AnalyticsStore)
CONNECTIONS_KEY = web.AppKey("analytics_connections", dict)
CONSENTS_KEY = web.AppKey("analytics_consents", dict)
CONSENT_VERSIONS_KEY = web.AppKey("analytics_consent_versions", dict)
SAMPLER_KEY = web.AppKey("analytics_sampler", asyncio.Task)
OPERATION_CONTEXT: contextvars.ContextVar[dict[str, Any] | None] = contextvars.ContextVar("analytics_operation", default=None)
ID = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
NONCE = re.compile(r"^[0-9a-f]{32}$")
OPERATION_RECEIPTS = 128
OPERATION_DELIVERY = "lease_at_most_once"


@dataclass
class OperationReceipt:
    identity: str
    command_hash: str
    result: dict[str, Any]


@dataclass
class OperationStream:
    """One bounded, monotonic command stream for the connection's current lease."""

    scope: str = ""
    stream: str = ""
    highwater: int = 0
    receipts: OrderedDict[int, OperationReceipt] = field(default_factory=OrderedDict)

    def inspect(self, scope: str, stream: str, sequence: int,
                identity: str, command_hash: str) -> dict[str, Any] | None:
        highwater = self.highwater if self.scope == scope else 0
        if self.scope == scope and self.stream != stream:
            return {"id": identity, "outcome": "conflict", "reason": "stream_conflict"}
        if sequence <= highwater:
            receipt = self.receipts.get(sequence)
            if receipt is None:
                return {"id": identity, "outcome": "indeterminate", "reason": "receipt_expired"}
            if receipt.identity != identity or receipt.command_hash != command_hash:
                return {"id": identity, "outcome": "conflict", "reason": "sequence_conflict"}
            return dict(receipt.result)
        if sequence != highwater + 1:
            return {"id": identity, "outcome": "rejected", "reason": "sequence_gap"}
        return None

    def reserve(self, scope: str, stream: str, sequence: int,
                identity: str, command_hash: str) -> None:
        if self.scope != scope:
            self.scope, self.stream, self.highwater = scope, stream, 0
            self.receipts.clear()
        self.highwater = sequence
        self.receipts[sequence] = OperationReceipt(identity, command_hash,
            {"id": identity, "outcome": "indeterminate", "reason": "operation_in_progress"})
        while len(self.receipts) > OPERATION_RECEIPTS:
            self.receipts.popitem(last=False)

    def finish(self, sequence: int, result: dict[str, Any]) -> None:
        self.receipts[sequence].result = dict(result)


@web.middleware
async def observe_http(request: web.Request, handler: Any) -> web.StreamResponse:
    began = time.monotonic()
    status = 500
    try:
        response = await handler(request)
        status = response.status
        # Bytes here are actual materialized small response bodies. Media uses
        # its writer's completed writes and is never guessed from Content-Length.
        store = request.app.get(ANALYTICS_KEY)
        if store and isinstance(response, web.Response):
            raw = response.body
            if isinstance(raw, bytes):
                store.emit("http_response_body_bytes", len(raw), "diagnostics" if request.path == "/diagnostics" else "control")
        return response
    except web.HTTPException as error:
        status = error.status
        raise
    finally:
        store = request.app.get(ANALYTICS_KEY)
        if store:
            resource = request.match_info.route.resource
            route = resource.canonical if resource is not None else "unmatched"
            allowed = {"/ws", "/healthz", "/upload", "/upload-limit", "/diagnostics",
                "/analytics/v1", "/analytics/v1/consent", "/analytics/v1/intervals",
                "/analytics/v1/summary", "/analytics/v1/operation", main_media_route()}
            label = (route if route in allowed else "unmatched") + ":" + str(status // 100) + "xx"
            store.emit("http_latency_ms", (time.monotonic() - began) * 1000, label)
            if status >= 400:
                store.emit("http_failure", 1, label)


def main_media_route() -> str:
    from app.media_storage import MEDIA_ROUTE
    return MEDIA_ROUTE


async def response_prepared(request: web.Request, _response: web.StreamResponse) -> None:
    if request.path == "/ws" or request.path.startswith("/media/"):
        return
    writer = request._payload_writer
    previous = writer.on_body_write
    store = request.app[ANALYTICS_KEY]
    label = "diagnostics" if request.path == "/diagnostics" else "control"
    def written(size: int, output_size: int) -> None:
        if previous:
            previous(size, output_size)
        store.emit("http_response_bytes", size, label)
    writer.on_body_write = written
    if request.path == "/healthz" and _response.status == 200:
        with contextlib.suppress(AnalyticsBusyError):
            store._submit(store.ready).add_done_callback(store._consume)


@dataclass(frozen=True)
class Lease:
    token: str
    peer: Peer
    room: Room
    socket: web.WebSocketResponse
    membership: int
    started_ms: float = 0

    def valid(self, app: web.Application) -> bool:
        from app import main
        registry = app[main.REGISTRY_KEY]
        return (app[main.TOKENS_KEY].get(self.token) == self.peer.id
                and registry.peer(self.peer.id) is self.peer
                and app[main.SOCKETS_KEY].get(self.peer.id) is self.socket
                and not self.socket.closed
                and registry.room_of(self.peer) is self.room
                and registry.owns_room(self.room)
                and self.peer.membership_epoch == self.membership)

    def require(self, app: web.Application) -> None:
        if not self.valid(app):
            raise web.HTTPConflict(text='{"error":"stale_membership"}', content_type="application/json")


def capture(request: web.Request) -> Lease:
    from app import main
    token = main._bearer_token(request)
    peer_id = request.app[main.TOKENS_KEY].get(token)
    registry = request.app[main.REGISTRY_KEY]
    peer = registry.peer(peer_id or "")
    socket = request.app[main.SOCKETS_KEY].get(peer_id)
    if peer is None or socket is None or socket.closed:
        raise web.HTTPUnauthorized(text='{"error":"authentication_required"}', content_type="application/json")
    room = registry.room_of(peer)
    if room is None:
        raise web.HTTPConflict(text='{"error":"membership_required"}', content_type="application/json")
    context = request.app[CONNECTIONS_KEY].get(socket)
    started_ms = max(peer.analytics_joined_ms, getattr(context, "analytics_started_ms", 0))
    lease = Lease(token, peer, room, socket, peer.membership_epoch, started_ms)
    lease.require(request.app)
    return lease


async def body(request: web.Request, lease: Lease) -> dict[str, Any]:
    if request.content_length is not None and request.content_length > MAX_BODY:
        raise web.HTTPRequestEntityTooLarge(max_size=MAX_BODY, actual_size=request.content_length)
    async def read() -> bytes:
        result = bytearray()
        async for chunk in request.content.iter_chunked(4096):
            lease.require(request.app)
            result.extend(chunk)
            if len(result) > MAX_BODY:
                raise web.HTTPRequestEntityTooLarge(max_size=MAX_BODY, actual_size=len(result))
        return bytes(result)
    try:
        raw = await asyncio.wait_for(read(), timeout=5)
        lease.require(request.app)
        from app.main import _unique_json_object
        value = json.loads(raw, object_pairs_hook=_unique_json_object,
                           parse_constant=lambda _: (_ for _ in ()).throw(ValueError()))
    except (ValueError, UnicodeDecodeError, RecursionError) as error:
        raise web.HTTPBadRequest(text='{"error":"invalid_json"}', content_type="application/json") from error
    except asyncio.TimeoutError as error:
        raise web.HTTPRequestTimeout() from error
    if not isinstance(value, dict) or type(value.get("schema")) is not int or value["schema"] != 1:
        raise web.HTTPBadRequest(text='{"error":"unsupported_schema"}', content_type="application/json")
    return value


def operation_scope(lease: Lease, store: AnalyticsStore) -> str:
    return store.opaque("operation:" + lease.token + ":" + lease.room.analytics_id + ":" + membership_id(lease))


async def capability(request: web.Request) -> web.Response:
    result = {"schema": 1, "capability": "analytics/v1",
        "core_protocol": protocol.PROTOCOL_VERSION, "consent_required": True,
        "max_batch": MAX_BATCH, "max_interval_ms": MAX_INTERVAL_MS,
        "historical_playing_revisions": True, "late_window_ms": MOTION_LATE_WINDOW_MS,
        "max_revision_windows": MAX_MOTION_WINDOWS,
        "operations": [protocol.CONTROL, protocol.NEXT, protocol.BUFFER_OVERRIDE],
        "operation_schema": "sequenced/v1", "receipt_cache": OPERATION_RECEIPTS,
        "delivery": OPERATION_DELIVERY, "crash_outcome": "indeterminate"}
    if request.headers.get("Authorization"):
        lease = capture(request)
        result["operation_scope"] = operation_scope(lease, request.app[ANALYTICS_KEY])
    return web.json_response(result)


async def consent(request: web.Request) -> web.Response:
    lease = capture(request)
    data = await body(request, lease)
    enabled = data.get("enabled")
    pseudonym = data.get("pseudonym", "")
    generation = data.get("generation", 0)
    if (type(enabled) is not bool or not isinstance(pseudonym, str)
            or len(pseudonym) > 64 or any(not char.isprintable() for char in pseudonym)
            or type(generation) is not int or not 0 <= generation < 2**53):
        raise web.HTTPBadRequest()
    lease.require(request.app)
    store = request.app[ANALYTICS_KEY]
    scope = (lease.peer.id, lease.membership)
    versions = request.app[CONSENT_VERSIONS_KEY]
    if generation < versions.get(scope, -1):
        return web.json_response({"schema": 1, "enabled": scope in request.app[CONSENTS_KEY],
                                  "generation": versions[scope]})
    versions[scope] = generation
    if enabled:
        request.app[CONSENTS_KEY][scope] = store.opaque(pseudonym) if pseudonym else ""
    else:
        request.app[CONSENTS_KEY].pop(scope, None)
    # Consent changes are administrative evidence, not personal identifiers.
    store.emit("consent", 1, "enabled" if enabled else "disabled")
    return web.json_response({"schema": 1, "enabled": enabled, "generation": generation})


def clean_interval(value: Any, lease: Lease, now: float) -> dict[str, Any]:
    if not isinstance(value, dict) or not isinstance(value.get("id"), str) or not ID.fullmatch(value["id"]):
        raise ValueError("invalid_interval_id")
    numbers = ("start_ms", "end_ms", "uncertainty_ms", "media_start", "media_end",
               "sync_observed_ms", "sync_in_budget_ms", "rebuffer_ms")
    result = {key: value.get(key, 0) for key in numbers}
    if any(type(number) not in {float, int} or not math.isfinite(number) or number < 0
           or number >= 2**53 for number in result.values()):
        raise ValueError("invalid_interval_number")
    start, end, uncertainty = result["start_ms"], result["end_ms"], result["uncertainty_ms"]
    elapsed = end - start
    if (not 250 <= elapsed <= MAX_INTERVAL_MS or uncertainty > 250 or 2 * uncertainty >= elapsed
            or start < now - MOTION_LATE_WINDOW_MS or end > now + uncertainty):
        raise ValueError("invalid_clock_window")
    if (type(value.get("source_revision")) is not int
            or type(value.get("playback_revision")) is not int
            or lease.peer.handoff_away or lease.peer.disconnected_at is not None):
        raise ValueError("stale_revision")
    if start + uncertainty < max(lease.started_ms, lease.peer.analytics_joined_ms):
        raise ValueError("interval_before_membership")
    window = lease.room.motion_window(value["source_revision"], value["playback_revision"],
                                      start + uncertainty, end - uncertainty, now)
    # Media ranges must describe plausible motion. A seek jump cannot become
    # coverage, even if a compromised/malformed client labels it an interval.
    path = result["media_end"] - result["media_start"]
    if not 0 < path <= elapsed / 1000 * 4 + .25:
        raise ValueError("invalid_media_path")
    duration = value.get("duration_seconds")
    if duration is not None and (type(duration) not in {int, float}
            or not math.isfinite(duration) or not 0 < duration < 365 * 86400
            or result["media_end"] > duration + 2):
        raise ValueError("invalid_duration")
    if not 0 <= result["sync_in_budget_ms"] <= result["sync_observed_ms"] <= elapsed:
        raise ValueError("invalid_observation")
    if result["rebuffer_ms"] > elapsed or type(value.get("final", False)) is not bool:
        raise ValueError("invalid_outcome")
    if value.get("final") and duration is not None and result["media_end"] < duration - max(.5, duration * .01):
        raise ValueError("invalid_final")
    # Trim media coverage along with the clock endpoints so uncertain motion
    # does not qualify a completion or a joint final.
    trim = path * uncertainty / elapsed
    result["media_start"] += trim
    result["media_end"] -= trim
    for name in ("sync_observed_ms", "sync_in_budget_ms", "rebuffer_ms"):
        result[name] *= (elapsed - 2 * uncertainty) / elapsed
    result.update(id=value["id"], source_revision=value["source_revision"],
        playback_revision=value["playback_revision"], duration_seconds=duration,
        final=value.get("final", False), source_key=window.source_key, item_id=window.item)
    return result


async def intervals(request: web.Request) -> web.Response:
    lease = capture(request)
    data = await body(request, lease)
    consent_key = (lease.peer.id, lease.membership)
    if consent_key not in request.app[CONSENTS_KEY]:
        raise web.HTTPForbidden(text='{"error":"analytics_consent_required"}', content_type="application/json")
    consent_version = request.app[CONSENT_VERSIONS_KEY].get(consent_key, 0)
    values = data.get("intervals")
    if not isinstance(values, list) or not 1 <= len(values) <= MAX_BATCH:
        raise web.HTTPBadRequest()
    try:
        observed_ms = time.monotonic() * 1000
        cleaned = [clean_interval(value, lease, observed_ms) for value in values]
        store = request.app[ANALYTICS_KEY]
        for report in cleaned:
            report["source_id"] = store.opaque(report.pop("source_key"))
        lease.require(request.app)
        if (consent_key not in request.app[CONSENTS_KEY]
                or request.app[CONSENT_VERSIONS_KEY].get(consent_key, 0) != consent_version):
            raise web.HTTPForbidden(text='{"error":"analytics_consent_required"}', content_type="application/json")
        result = await store.call(store.record_intervals, lease.room.analytics_id,
            membership_id(lease), "", request.app[CONSENTS_KEY][consent_key], cleaned, observed_ms)
        lease.require(request.app)
        if (consent_key not in request.app[CONSENTS_KEY]
                or request.app[CONSENT_VERSIONS_KEY].get(consent_key, 0) != consent_version):
            raise web.HTTPForbidden(text='{"error":"analytics_consent_required"}', content_type="application/json")
    except AnalyticsBusyError as error:
        raise web.HTTPServiceUnavailable(text='{"error":"analytics_backpressure"}', content_type="application/json") from error
    except ValueError as error:
        # Only fixed classification strings, never payload data.
        raise web.HTTPBadRequest(text=json.dumps({"error": str(error)}), content_type="application/json") from error
    result["coverage"]["admission_gap_revisions"] = lease.room.motion_admission_gaps
    return web.json_response(result)


def membership_id(lease: Lease) -> str:
    return lease.peer.id + ":" + str(lease.membership)


def source_id(store: AnalyticsStore, room: Room) -> str:
    # A republished personal video has a new media id. External sources retain
    # their full identity; titles and user names never enter the ledger.
    return store.opaque(room.source.analytics_key)


async def summary(request: web.Request) -> web.Response:
    lease = capture(request)
    consent_key = (lease.peer.id, lease.membership)
    if consent_key not in request.app[CONSENTS_KEY]:
        raise web.HTTPForbidden()
    consent_version = request.app[CONSENT_VERSIONS_KEY].get(consent_key, 0)
    store = request.app[ANALYTICS_KEY]
    try:
        result = await store.call(store.room_summary, lease.room.analytics_id, membership_id(lease))
    except AnalyticsBusyError as error:
        raise web.HTTPServiceUnavailable() from error
    lease.require(request.app)
    if (consent_key not in request.app[CONSENTS_KEY]
            or request.app[CONSENT_VERSIONS_KEY].get(consent_key, 0) != consent_version):
        raise web.HTTPForbidden()
    result["coverage"]["admission_gap_revisions"] = lease.room.motion_admission_gaps
    return web.json_response(result)


async def operation(request: web.Request) -> web.Response:
    from app import main
    lease = capture(request)
    data = await body(request, lease)
    operation_id = data.get("id")
    command = data.get("command")
    if not isinstance(operation_id, str) or not ID.fullmatch(operation_id) or not isinstance(command, dict):
        raise web.HTTPBadRequest()
    kind = command.get("t")
    if not isinstance(kind, str) or kind not in {protocol.CONTROL, protocol.NEXT, protocol.BUFFER_OVERRIDE}:
        raise web.HTTPBadRequest()
    # Decode through the existing core decoder, preserving its size/type rules.
    try:
        command = protocol.decode(protocol.encode(command))
    except (ValueError, protocol.ProtocolError) as error:
        raise web.HTTPBadRequest() from error
    if type(data.get("source_revision")) is not int or not 0 <= data["source_revision"] < 2**53:
        raise web.HTTPBadRequest()
    context = request.app[CONNECTIONS_KEY].get(lease.socket)
    if context is None or context.peer is not lease.peer:
        raise web.HTTPUnauthorized()
    store = request.app[ANALYTICS_KEY]
    scope = operation_scope(lease, store)
    stream, sequence = data.get("stream"), data.get("sequence")
    state = context.operation_stream

    def response(result: dict[str, Any], status: int = 200) -> web.Response:
        next_sequence = state.highwater + 1 if state.scope == scope else 1
        if (result.get("audit") in {"queued", "unavailable"}
                and result["outcome"] in {"accepted", "no_change", "rejected"}
                and type(sequence) is int):
            next_sequence = sequence + 1
        return web.json_response({"schema": 1, **result, "sequence": sequence,
            "next_sequence": next_sequence, "delivery": OPERATION_DELIVERY}, status=status)

    if (not isinstance(stream, str) or not NONCE.fullmatch(stream)
            or type(sequence) is not int or not 1 <= sequence < 2**53):
        return response({"id": operation_id, "outcome": "rejected",
                         "reason": "client_upgrade_required"}, 426)
    if data.get("scope") != scope:
        return response({"id": operation_id, "outcome": "rejected",
                         "reason": "stale_operation_scope"}, 409)
    origin = data.get("origin") if data.get("origin") in {"button", "keyboard", "gamepad", "system"} else "button"
    command_hash = hashlib.sha256(json.dumps({"command": command,
        "source_revision": data["source_revision"], "origin": origin}, sort_keys=True,
        separators=(",", ":"), allow_nan=False).encode()).hexdigest()
    previous = state.inspect(scope, stream, sequence, operation_id, command_hash)
    if previous is not None:
        return response(previous, 409 if previous["outcome"] == "conflict"
                        or previous.get("reason") == "sequence_gap" else 200)
    # HTTP never queues behind another handler. The single WebSocket reader
    # may wait for this same lock, preserving one handler owner per connection.
    if context.command_lock.locked():
        return response({"id": operation_id, "outcome": "rejected", "reason": "command_busy"}, 429)
    async with context.command_lock:
        lease.require(request.app)
        # Reserve synchronously before the first await. Even cancellation or
        # an unavailable telemetry actor cannot make this sequence executable again.
        state.reserve(scope, stream, sequence, operation_id, command_hash)
        result: dict[str, Any] = {"id": operation_id, "outcome": "indeterminate",
                                  "reason": "handler_interrupted"}
        try:
            if data["source_revision"] != lease.room.source.revision:
                result = {"id": operation_id, "outcome": "rejected", "reason": "stale_revision"}
            elif not await context.admit_message():
                lease.require(request.app)
                result = {"id": operation_id, "outcome": "rejected", "reason": "rate_limit"}
            else:
                lease.require(request.app)
                before = (lease.room.playback.revision, lease.room.source.revision, frozenset(lease.room.buffer_skipped))
                began = time.monotonic()
                event_identity = hashlib.sha256((scope + ":" + stream + ":" + str(sequence)).encode()).hexdigest()
                operation_context = OPERATION_CONTEXT.set({"id": event_identity,
                    "origin": origin})
                try:
                    # This is the sole implementation of the core command.
                    await main.HANDLERS[kind](context, command)
                    changed = before != (lease.room.playback.revision, lease.room.source.revision, frozenset(lease.room.buffer_skipped))
                    result = {"id": operation_id, "outcome": "accepted" if changed else "no_change", "action": command.get("action", kind),
                        "origin": origin,
                        "latency_ms": round((time.monotonic() - began) * 1000),
                        "playback_revision": lease.room.playback.revision,
                        "changed": changed}
                except RoomError as error:
                    result = {"id": operation_id, "outcome": "rejected", "reason": error.code,
                              "action": command.get("action", kind)}
                finally:
                    OPERATION_CONTEXT.reset(operation_context)
        finally:
            # This is an audit attempt, never the admission or delivery owner.
            # The bounded actor can refuse it without holding user commands.
            result["audit"] = "queued"
            try:
                store._submit(store.audit_operation, scope + ":" + stream, str(sequence),
                    command_hash, dict(result)).add_done_callback(store._consume)
            except AnalyticsBusyError:
                result["audit"] = "unavailable"
            state.finish(sequence, result)
        lease.require(request.app)
        return response(result)


def room_event(app: web.Application, room: Room | None, peer: Peer | None,
               kind: str, payload: dict[str, Any] | None = None, event_id: str = "") -> None:
    store = app.get(ANALYTICS_KEY)
    if store is None:
        return
    member = peer.id + ":" + str(peer.membership_epoch) if peer else ""
    operation_value = OPERATION_CONTEXT.get()
    if operation_value and kind in {"control", "next", "continue"}:
        payload = {**(payload or {}), "origin": operation_value["origin"],
                   "operation_id": operation_value["id"]}
        event_id = (room.analytics_id if room else "") + ":" + member + ":" + operation_value["id"]
    store.enqueue_event(kind, room.analytics_id if room else "", member, payload or {}, event_id)


def remember_room(app: web.Application, room: Room, peer: Peer) -> None:
    store = app.get(ANALYTICS_KEY)
    if store:
        try:
            future = store._submit(store.remember_room, room.analytics_id,
                                    peer.id + ":" + str(peer.membership_epoch), room.private)
            future.add_done_callback(store._consume)
        except AnalyticsBusyError:
            pass


def queue_state(app: web.Application, room: Room, terminal: list | None = None) -> None:
    store = app.get(ANALYTICS_KEY)
    if store is None:
        return
    items = [{"id": item.id, "owner": item.owner_id + ":" + str(
        app_connection_membership(app, item.owner_id)), "promoted": False,
        "kind": item.kind, "pseudo": app[CONSENTS_KEY].get((item.owner_id, app_connection_membership(app, item.owner_id)), "")}
        for item in room.queue]
    if room.source_item is not None:
        item = room.source_item
        items.append({"id": item.id, "owner": item.owner_id + ":" + str(
            app_connection_membership(app, item.owner_id)), "promoted": True,
            "source": source_id(store, room), "kind": item.kind,
            "pseudo": app[CONSENTS_KEY].get((item.owner_id, app_connection_membership(app, item.owner_id)), "")})
    for item in terminal or []:
        items.append({"id": item.id, "owner": item.owner_id + ":" + str(
            app_connection_membership(app, item.owner_id)), "terminal": "cancelled", "kind": item.kind})
    with contextlib.suppress(AnalyticsBusyError):
        store._submit(store.remember_queue, room.analytics_id, items).add_done_callback(store._consume)


def app_connection_membership(app: web.Application, peer_id: str) -> int:
    from app import main
    peer = app[main.REGISTRY_KEY].peer(peer_id)
    return peer.membership_epoch if peer else 0


async def sampler(app: web.Application) -> None:
    from app import main
    store = app[ANALYTICS_KEY]
    previous = time.monotonic()
    cpu = time.process_time()
    dropped = errors = 0
    while True:
        await asyncio.sleep(5)
        samples: list[tuple[str, float, str]] = []
        memberships: list[tuple[str, str, str, float, bool]] = []
        def emit(name: str, value: float = 1, label: str = "",
                 target: list[tuple[str, float, str]] = samples) -> None:
            target.append((name, value, label))
        now = time.monotonic()
        elapsed = now - previous
        previous = now
        cpu_now = time.process_time()
        cpu_delta = max(0, cpu_now - cpu)
        emit("cpu_seconds", cpu_delta)
        cpu = cpu_now
        emit("loop_lag_ms", max(0, elapsed - 5) * 1000)
        emit("uptime_seconds", min(elapsed, 15))
        if elapsed > 15:
            emit("observation_gap_seconds", elapsed)
            with contextlib.suppress(AnalyticsBusyError):
                store._submit(store.observe, samples, memberships).add_done_callback(store._consume)
            continue
        registry = app[main.REGISTRY_KEY]
        consents = app[CONSENTS_KEY]
        for consent_scope in list(consents):
            member = registry.peer(consent_scope[0])
            if member is None or member.membership_epoch != consent_scope[1]:
                consents.pop(consent_scope, None)
        versions = app[CONSENT_VERSIONS_KEY]
        for consent_scope in list(versions):
            member = registry.peer(consent_scope[0])
            if member is None or member.membership_epoch != consent_scope[1]:
                versions.pop(consent_scope, None)
        rooms = registry.rooms()
        sockets = app[main.SOCKETS_KEY]
        # These numerators share exactly the same eligible wall intervals.
        # The legacy uptime caps a long gap at 15s while CPU spans that gap
        # and membership has no observation there; their ratio is not load.
        emit("eligible_cpu_seconds", cpu_delta)
        emit("eligible_sample_seconds", elapsed)
        emit("eligible_socket_seconds", len(sockets) * elapsed)
        emit("eligible_reserved_peer_seconds", max(0, registry.peer_count - len(sockets)) * elapsed)
        emit("room_seconds", len(rooms) * elapsed)
        emit("socket_seconds", len(sockets) * elapsed)
        emit("reserved_peer_seconds", max(0, registry.peer_count - len(sockets)) * elapsed)
        emit("rooms_concurrent", len(rooms))
        emit("sockets_concurrent", len(sockets))
        emit("tasks", len(asyncio.all_tasks()))
        emit("analytics_queue", store._pending)
        emit("analytics_queue_oldest_ms", store.oldest_age_ms)
        emit("analytics_dropped", max(0, store.dropped - dropped))
        emit("analytics_errors", max(0, store.errors - errors))
        dropped, errors = store.dropped, store.errors
        if os.name != "nt":
            try:
                import resource
                rss = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss * 1024  # type: ignore[attr-defined]
                emit("rss_peak_bytes", rss)
                pages = int(Path("/proc/self/statm").read_text().split()[1])
                emit("rss_bytes", pages * os.sysconf("SC_PAGE_SIZE"))  # type: ignore[attr-defined]
                memory = dict(line.split(":", 1) for line in Path("/proc/meminfo").read_text().splitlines() if ":" in line)
                emit("system_available_bytes", int(memory["MemAvailable"].split()[0]) * 1024)
                emit("fds", len(list(Path("/proc/self/fd").iterdir())))
            except OSError:
                pass
        for room in rooms:
            peers = registry.peers_of(room)
            emit("room_population_seconds", elapsed, str(len(peers)))
            waiting = room.awaited(peers)
            ready = [peer for peer in peers if peer.id not in waiting and peer.id in sockets
                     and peer.download_state in {protocol.DOWNLOAD_READY, protocol.DOWNLOAD_PLAYABLE}]
            if waiting and (room.playback.pending or room.playback.paused):
                emit("wait_person_seconds", len(ready) * elapsed)
            for peer in peers:
                if (peer.id, peer.membership_epoch) not in app[CONSENTS_KEY]:
                    continue
                role = "host" if room.is_host(peer.id) else "controller" if peer.can_control else "member"
                memberships.append((room.analytics_id, peer.id + ":" + str(peer.membership_epoch),
                                    role, elapsed, peer in ready and bool(waiting)))
        # Disk traversal stays with the existing storage owner, outside the loop.
        try:
            def disk_sample(room_count: int = max(1, len(rooms))) -> tuple:
                storage = app[main.STORAGE_KEY]
                snapshot = storage.usage_snapshot()
                return snapshot, storage.space(snapshot=snapshot, rooms=room_count)
            job = asyncio.create_task(asyncio.to_thread(disk_sample), name="analytics_disk_sample")
            try:
                snapshot, space = await asyncio.shield(job)
            except asyncio.CancelledError:
                await asyncio.shield(job)
                raise
            emit("media_written_bytes", snapshot.total)
            emit("reservation_outstanding_bytes", snapshot.outstanding)
            emit("disk_free_bytes", space.disk_free)
            emit("disk_total_bytes", space.disk_total)
            emit("room_share_bytes", space.room_share)
            emit("partial_files", sum(item.partial for item in snapshot.items))
            emit("ready_files", sum(not item.partial for item in snapshot.items))
            emit("retiring_files", sum(len(room.retiring) for room in rooms))
        except (OSError, ValueError):
            emit("operation_failure", 1, "disk_sample")
        with contextlib.suppress(AnalyticsBusyError):
            store._submit(store.observe, samples, memberships).add_done_callback(store._consume)


async def start(app: web.Application) -> None:
    from app import main
    app[SAMPLER_KEY] = asyncio.create_task(sampler(app), name="analytics_sampler")
    app[SAMPLER_KEY].add_done_callback(lambda done: main._background_done(app, done))


async def stop(app: web.Application) -> None:
    task = app.get(SAMPLER_KEY)
    if task is not None:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task
    await app[ANALYTICS_KEY].close()


def install(app: web.Application, root: Path) -> None:
    app[ANALYTICS_KEY] = AnalyticsStore(root)
    app[CONNECTIONS_KEY] = {}
    app[CONSENTS_KEY] = {}
    app[CONSENT_VERSIONS_KEY] = {}
    app.router.add_get("/analytics/v1", capability)
    app.router.add_post("/analytics/v1/consent", consent)
    app.router.add_post("/analytics/v1/intervals", intervals)
    app.router.add_get("/analytics/v1/summary", summary)
    app.router.add_post("/analytics/v1/operation", operation)
    app.on_response_prepare.append(response_prepared)
    app.on_startup.append(start)
    app.on_cleanup.append(stop)
