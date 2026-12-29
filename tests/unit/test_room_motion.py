"""Independent contract of the pure room-motion producer, before owner wiring.

MDA_TEST_ROOM_MOTION_REVISION selects immutable sources for absence/regression
evidence. Every sample uses the real PlaybackSample; no player is launched.
"""

from __future__ import annotations

import importlib
import importlib.util
import os
import re
import subprocess
import sys
from dataclasses import FrozenInstanceError, replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from mediadl.watch.analytics import PlaybackSample

ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture
def motion_api(tmp_path, monkeypatch):
    revision = os.environ.get("MDA_TEST_ROOM_MOTION_REVISION", "")
    if not revision:
        module = importlib.import_module("mediadl.watch.room_motion")
        assert Path(module.__file__).resolve() == ROOT / "src/mediadl/watch/room_motion.py"
        return module
    assert re.fullmatch(r"[0-9a-f]{7,40}", revision)
    result = subprocess.run(
        ["git", "show", f"{revision}:src/mediadl/watch/room_motion.py"],
        cwd=ROOT, capture_output=True, check=False,
    )
    assert result.returncode == 0, "baseline has no physical room motion producer"
    target = tmp_path / "room_motion_baseline.py"
    target.write_bytes(result.stdout)
    name = "mediadl.watch._room_motion_baseline"
    spec = importlib.util.spec_from_file_location(name, target)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, name, module)
    spec.loader.exec_module(module)
    return module


class Evidence:
    def __init__(self, api, submit=None):
        self.api = api
        self.sent = []
        self.gaps = []
        self.owner = api.RoomMotionProducer(submit or self.accept,
            gap=lambda reason, seconds: self.gaps.append((reason, seconds)))
        self.context = api.RoomMotionContext(
            scope_id="local-room-instance", connection_id="local-connection",
            membership_generation=3, transport_generation=4,
            source_revision=7, playback_revision=8, loaded_revision=7,
            playing=True, paused=False, pending=False,
            server_sample_ms=1_000_000, uncertainty_ms=0, admitted=True,
        )
        self.time = 10_000

    def accept(self, value):
        self.sent.append(value)
        return True

    def observe(self, position, *, at=None, context=None, age=0, offset=990_000,
                uncertainty=0, **fields):
        if at is None:
            at = self.time + 1000
        self.time = at
        values = {"source": "opaque-physical-file", "generation": 2,
            "position": float(position), "duration": 100, "sampled_at_ms": at,
            "ready": True, "paused": False}
        values.update(fields)
        sample = PlaybackSample(**values)
        chosen = replace(context or self.context,
            server_sample_ms=at + offset, uncertainty_ms=uncertainty)
        self.owner.observe(sample, chosen, now_ms=at + age)
        return sample, chosen


@pytest.mark.parametrize("refresh_timestamp", [False, True])
def test_repeated_eof_emits_no_callbacks_or_unknown_storm(motion_api, refresh_timestamp):
    evidence = Evidence(motion_api)
    for second in range(96, 101):
        evidence.observe(second)
    last, context = evidence.observe(100, at=evidence.time, ended=True, paused=True)
    assert len(evidence.sent) == 1 and evidence.sent[0]["final"] is True
    before = evidence.owner.stats
    gap_count = len(evidence.gaps)
    for repeat in range(1, 101):
        at = last.sampled_at_ms + repeat * 200 if refresh_timestamp else last.sampled_at_ms
        evidence.owner.observe(replace(last, sampled_at_ms=at),
            replace(context, server_sample_ms=at + 990_000), now_ms=at)
    assert len(evidence.sent) == 1
    assert len(evidence.gaps) == gap_count, "stationary EOF repeatedly wrote observation gaps"
    assert evidence.owner.stats == before


def elapsed(values):
    return sum(value["end_ms"] - value["start_ms"] for value in values) / 1000


def test_adjacent_fresh_samples_use_sample_clock_and_whitelisted_detached_dto(motion_api):
    evidence = Evidence(motion_api)
    evidence.observe(4, at=10_000, age=1000, offset=543_000, uncertainty=20)
    evidence.observe(6, at=12_000, age=1000, offset=543_000, uncertainty=20)
    assert evidence.owner.pending_seconds == 2
    assert evidence.owner.flush()
    report = evidence.sent[0]
    assert report["start_ms"] == 553_000 and report["end_ms"] == 555_000
    assert report["uncertainty_ms"] == 20
    assert (report["media_start"], report["media_end"]) == (4, 6)
    assert set(report) == {"id", "source_revision", "playback_revision", "start_ms", "end_ms",
                          "uncertainty_ms", "media_start", "media_end", "duration_seconds", "final"}
    assert report["source_revision"] == 7 and report["playback_revision"] == 8
    assert re.fullmatch(r"[0-9a-f]{32}", report["id"])
    frozen = evidence.owner.last_report
    with pytest.raises(FrozenInstanceError):
        frozen.end_ms = 9
    report["media_end"] = -999
    assert frozen.media_end == 6
    evidence.observe(7, at=13_000, offset=543_000, uncertainty=20)
    evidence.owner.flush()
    assert evidence.sent[-1]["id"] != frozen.id


@pytest.mark.parametrize("age,gap,reason", [(1001, 1000, "stale_sample"),
    (-1, 1000, "stale_sample"), (0, 2001, "sample_gap")])
def test_stale_future_and_missing_samples_never_fill_unknown_time(motion_api, age, gap, reason):
    evidence = Evidence(motion_api)
    evidence.observe(0, at=10_000)
    evidence.observe(gap / 1000, at=10_000 + gap, age=age)
    evidence.owner.flush()
    assert evidence.sent == []
    assert dict(evidence.owner.stats.unknown_by_reason)[reason] == 1
    assert evidence.gaps[0][0] == reason


@pytest.mark.parametrize("fields", [{"paused": True}, {"buffering": True},
    {"seeking": True}, {"ready": False}, {"pending": True}])
def test_pause_seek_buffer_and_unready_samples_do_not_create_or_bridge_motion(motion_api, fields):
    evidence = Evidence(motion_api)
    evidence.observe(0)
    evidence.observe(1)
    evidence.observe(50, **fields)
    evidence.observe(51)
    evidence.observe(52)
    evidence.owner.flush()
    assert [(value["media_start"], value["media_end"]) for value in evidence.sent] == [(0, 1), (51, 52)]
    assert elapsed(evidence.sent) == 2


@pytest.mark.parametrize("fields", [{"paused": True}, {"pending": True}, {"playing": False}])
def test_room_intent_must_also_allow_playing(motion_api, fields):
    evidence = Evidence(motion_api)
    context = replace(evidence.context, **fields)
    evidence.observe(0, context=context)
    evidence.observe(1, context=context)
    evidence.owner.flush()
    assert evidence.sent == []


@pytest.mark.parametrize("position,reason", [(0, "no_motion"), (-1, "invalid_sample"),
    (100, "implausible_motion")])
def test_stationary_negative_and_seek_distance_are_unknown(motion_api, position, reason):
    evidence = Evidence(motion_api)
    evidence.observe(0)
    evidence.observe(position)
    evidence.owner.flush()
    assert evidence.sent == []
    assert dict(evidence.owner.stats.unknown_by_reason)[reason] == 1


def test_backward_motion_never_becomes_coverage(motion_api):
    evidence = Evidence(motion_api)
    evidence.observe(10)
    evidence.observe(9)
    evidence.observe(10)
    evidence.owner.flush()
    assert [(v["media_start"], v["media_end"]) for v in evidence.sent] == [(9, 10)]
    assert dict(evidence.owner.stats.unknown_by_reason) == {"no_motion": 1}


@pytest.mark.parametrize("change", ["source", "generation", "backend", "source_revision",
                                   "playback_revision"])
def test_exact_physical_identity_and_room_revisions_split_adjacency(motion_api, change):
    evidence = Evidence(motion_api)
    evidence.observe(0)
    evidence.observe(1)
    fields = {}
    context = evidence.context
    if change in {"source", "generation", "backend"}:
        fields[change] = {"source": "next-physical-file", "generation": 3, "backend": "other"}[change]
    elif change == "source_revision":
        context = replace(context, source_revision=9, loaded_revision=9)
    else:
        context = replace(context, playback_revision=10)
    evidence.observe(20, context=context, **fields)
    evidence.observe(21, context=context, **fields)
    evidence.owner.flush()
    assert [(v["media_start"], v["media_end"]) for v in evidence.sent] == [(0, 1), (20, 21)]
    assert elapsed(evidence.sent) == 2


@pytest.mark.parametrize("loaded", [0, 6, 8])
def test_loaded_revision_requires_owner_confirmed_exact_binding(motion_api, loaded):
    evidence = Evidence(motion_api)
    context = replace(evidence.context, loaded_revision=loaded)
    evidence.observe(0, context=context)
    evidence.observe(1, context=context)
    evidence.owner.flush()
    assert evidence.sent == []
    assert dict(evidence.owner.stats.unknown_by_reason) == {"unbound_source": 2}


@pytest.mark.parametrize("field,value", [("scope_id", "new-room-instance"),
    ("connection_id", "new-socket"), ("membership_generation", 5), ("transport_generation", 6)])
def test_scope_transport_and_membership_changes_discard_old_unsent_motion(motion_api, field, value):
    evidence = Evidence(motion_api)
    evidence.observe(0)
    evidence.observe(1)
    context = replace(evidence.context, **{field: value})
    evidence.observe(20, context=context)
    evidence.observe(21, context=context)
    evidence.owner.flush()
    assert [(v["media_start"], v["media_end"]) for v in evidence.sent] == [(20, 21)]
    assert evidence.gaps == [("scope_changed", 1)]


@pytest.mark.parametrize("reason", ["sleep", "transport", "membership", "scope_changed",
                                   "consent", "level", "disabled"])
def test_explicit_discard_boundaries_end_adjacency_and_record_one_gap(motion_api, reason):
    evidence = Evidence(motion_api)
    evidence.observe(0)
    evidence.observe(1)
    assert evidence.owner.boundary(reason)
    assert evidence.owner.boundary(reason)
    evidence.observe(20)
    evidence.observe(21)
    evidence.owner.flush()
    assert [(v["media_start"], v["media_end"]) for v in evidence.sent] == [(20, 21)]
    assert evidence.gaps == [(reason, 1)]


def test_admission_revoke_discards_and_does_not_recover_disabled_seconds(motion_api):
    evidence = Evidence(motion_api)
    evidence.observe(0)
    evidence.observe(1)
    evidence.observe(2, context=replace(evidence.context, admitted=False))
    evidence.observe(3, context=replace(evidence.context, admitted=False))
    evidence.observe(4)
    evidence.observe(5)
    evidence.owner.flush()
    assert [(v["media_start"], v["media_end"]) for v in evidence.sent] == [(4, 5)]
    assert evidence.gaps == [("disabled", 1)]


@pytest.mark.parametrize("cadence", [200, 1000, 1900, 2000])
def test_periodic_reports_are_bounded_and_keep_real_eof_tail_for_sparse_fresh_samples(motion_api, cadence):
    evidence = Evidence(motion_api)
    duration = 41 * cadence / 1000
    for number in range(42):
        evidence.observe(number * cadence / 1000, at=10_000 + number * cadence,
                         duration=duration)
        if evidence.sent:
            assert evidence.owner.pending_seconds >= 1
    evidence.observe(duration, at=evidence.time, duration=duration, ended=True, paused=True)
    assert len(evidence.sent) >= 2
    assert evidence.sent[-1]["final"] is True
    assert elapsed(evidence.sent) == pytest.approx(duration)
    for first, second in zip(evidence.sent, evidence.sent[1:], strict=False):
        assert first["end_ms"] == second["start_ms"]
        assert first["media_end"] == second["media_start"]
        assert first["id"] != second["id"]
    assert all(250 <= v["end_ms"] - v["start_ms"] <= 15_000 for v in evidence.sent)


@pytest.mark.parametrize("failure,reason", [(False, "enqueue_rejected"),
                                            (RuntimeError("private-message"), "submit_error")])
def test_failed_submit_drops_receipt_once_and_never_retries(motion_api, failure, reason):
    attempts = []

    def submit(value):
        attempts.append(value)
        if isinstance(failure, Exception):
            raise failure
        return failure

    evidence = Evidence(motion_api, submit)
    evidence.observe(0)
    evidence.observe(1)
    assert not evidence.owner.flush()
    assert evidence.owner.flush()
    assert evidence.owner.boundary()
    assert len(attempts) == 1
    assert evidence.gaps == [(reason, 1)]
    assert evidence.owner.stats.dropped_intervals == 1
    assert evidence.owner.stats.submitted_intervals == 0
    assert dict(evidence.owner.stats.dropped_by_reason) == {reason: 1}


def test_gap_callback_exception_cannot_escape_or_replay_receipt(motion_api):
    evidence = Evidence(motion_api, lambda _value: False)

    def gap(_reason, _seconds):
        raise RuntimeError("private-diagnostic")

    evidence.owner = motion_api.RoomMotionProducer(lambda _value: False, gap=gap)
    evidence.observe(0)
    evidence.observe(1)
    assert evidence.owner.flush() is False
    assert evidence.owner.flush() is True
    assert evidence.owner.stats.dropped_intervals == 1


@pytest.mark.parametrize("uncertainty,accepted", [(0, True), (250, True), (250.001, False)])
def test_clock_uncertainty_boundaries(motion_api, uncertainty, accepted):
    evidence = Evidence(motion_api)
    evidence.observe(0, uncertainty=uncertainty)
    evidence.observe(1, uncertainty=uncertainty)
    evidence.owner.flush()
    assert bool(evidence.sent) is accepted


def test_offset_jitter_envelope_is_reported_and_large_jump_is_not_joined(motion_api):
    evidence = Evidence(motion_api)
    evidence.observe(0, offset=990_000, uncertainty=25)
    evidence.observe(1, offset=990_100, uncertainty=50)
    evidence.observe(2, offset=989_900, uncertainty=10)
    evidence.owner.flush()
    first = evidence.sent[0]
    assert first["uncertainty_ms"] == 130
    assert first["start_ms"] == 1_001_020 and first["end_ms"] == 1_003_020
    evidence.observe(3, offset=991_000, uncertainty=10)
    evidence.owner.flush()
    assert len(evidence.sent) == 1
    assert dict(evidence.owner.stats.unknown_by_reason) == {"clock_mapping": 1}


@pytest.fixture
def server_contract(monkeypatch):
    """Actual server admission and room windows; only their clock is controlled."""
    monkeypatch.syspath_prepend(str(ROOT / "server"))
    rooms = importlib.import_module("app.rooms")
    admission = importlib.import_module("app.analytics_api")
    assert Path(rooms.__file__).resolve() == ROOT / "server/app/rooms.py"
    assert Path(admission.__file__).resolve() == ROOT / "server/app/analytics_api.py"
    clock = SimpleNamespace(ms=1_000_000.0)
    monkeypatch.setattr(rooms, "time", SimpleNamespace(
        monotonic=lambda: clock.ms / 1000,
        monotonic_ns=lambda: int(clock.ms * 1_000_000)))
    room = rooms.Room(code="private-room", host_id="local-peer")
    room.set_source("external", "https://media.invalid/private?token=excluded", "")
    room.playback.schedule_start(int(clock.ms), 0)
    peer = rooms.Peer(id="local-peer")
    peer.analytics_joined_ms = clock.ms
    lease = admission.Lease("not-sent", peer, room, SimpleNamespace(closed=False), 1, clock.ms)
    return SimpleNamespace(rooms=rooms, admission=admission, clock=clock, room=room, lease=lease)


@pytest.mark.parametrize("cadence,uncertainty", [(200, 0), (2000, 250)])
def test_actual_server_admits_generated_payload_and_conservatively_trims_final(
        motion_api, server_contract, cadence, uncertainty):
    server = server_contract
    evidence = Evidence(motion_api)
    evidence.context = replace(evidence.context, source_revision=server.room.source.revision,
        playback_revision=server.room.playback.revision, loaded_revision=server.room.source.revision)
    duration = 20
    for number, at in enumerate(range(10_000, 30_001, cadence)):
        server.clock.ms = at + 990_000
        evidence.observe(number * cadence / 1000, at=at, uncertainty=uncertainty, duration=duration)
    evidence.observe(duration, at=evidence.time, uncertainty=uncertainty,
                     duration=duration, ended=True, paused=True)
    final = evidence.sent[-1]
    cleaned = [server.admission.clean_interval(value, server.lease, server.clock.ms)
               for value in evidence.sent]
    assert all(value["source_key"] == server.room.source.analytics_key for value in cleaned)
    trim = (final["media_end"] - final["media_start"]) * uncertainty / (final["end_ms"] - final["start_ms"])
    assert cleaned[-1]["media_end"] == pytest.approx(final["media_end"] - trim)
    assert cleaned[-1]["final"] is True
    assert cleaned[-1]["media_end"] >= duration - .5
    server.room.playback.freeze(int(server.clock.ms))
    assert server.admission.clean_interval(final, server.lease, server.clock.ms)["final"] is True


def test_uncertain_eof_is_not_claimed_when_server_trim_would_remove_completion(motion_api, server_contract):
    server = server_contract
    evidence = Evidence(motion_api)
    evidence.context = replace(evidence.context, source_revision=server.room.source.revision,
        playback_revision=server.room.playback.revision, loaded_revision=server.room.source.revision)
    evidence.observe(96, at=10_000, uncertainty=250, duration=100, speed=4)
    evidence.observe(100, at=11_000, uncertainty=250, duration=100, speed=4,
                     ended=True, paused=True)
    assert evidence.sent[-1]["final"] is True
    # At duration=100 the server threshold is99. Four seconds of4x motion
    # trimmed by250ms ends at99 exactly and may still confirm completion.
    evidence = Evidence(motion_api)
    evidence.context = replace(evidence.context, source_revision=server.room.source.revision,
        playback_revision=server.room.playback.revision, loaded_revision=server.room.source.revision)
    evidence.observe(16, at=10_000, uncertainty=250, duration=20, speed=4)
    evidence.observe(20, at=11_000, uncertainty=250, duration=20, speed=4,
                     ended=True, paused=True)
    server.clock.ms = 1_001_000
    value = evidence.sent[-1]
    assert value["final"] is False
    assert server.admission.clean_interval(value, server.lease, server.clock.ms)["media_end"] == 19
    assert ("eof_position", 0) in evidence.gaps


def test_actual_server_retains_generated_old_source_after_new_load_without_crossing_sources(
        motion_api, server_contract):
    server = server_contract
    evidence = Evidence(motion_api)
    evidence.context = replace(evidence.context, source_revision=server.room.source.revision,
        playback_revision=server.room.playback.revision, loaded_revision=server.room.source.revision)
    old_source = server.room.source.analytics_key
    evidence.observe(0, at=10_000)
    evidence.observe(1, at=11_000)
    server.clock.ms = 1_001_000
    server.room.playback.freeze(int(server.clock.ms))
    server.room.set_source("external", "https://media.invalid/next", "")
    server.room.playback.schedule_start(int(server.clock.ms), 0)
    evidence.context = replace(evidence.context, source_revision=server.room.source.revision,
        playback_revision=server.room.playback.revision, loaded_revision=server.room.source.revision)
    evidence.observe(20, at=12_000, source="next-physical-file", generation=3)
    evidence.observe(21, at=13_000, source="next-physical-file", generation=3)
    evidence.owner.flush()
    server.clock.ms = 1_003_000
    cleaned = [server.admission.clean_interval(value, server.lease, server.clock.ms)
               for value in evidence.sent]
    assert [(v["media_start"], v["media_end"]) for v in cleaned] == [(0, 1), (20, 21)]
    assert [v["source_key"] for v in cleaned] == [old_source, server.room.source.analytics_key]
    assert old_source != server.room.source.analytics_key


def test_duplicate_and_out_of_order_samples_cannot_add_seconds(motion_api):
    evidence = Evidence(motion_api)
    first, context = evidence.observe(0)
    second, second_context = evidence.observe(1)
    for _ in range(30):
        evidence.owner.observe(second, second_context, now_ms=second.sampled_at_ms)
        evidence.owner.observe(first, context, now_ms=first.sampled_at_ms)
    evidence.owner.flush()
    assert elapsed(evidence.sent) == 1
    assert evidence.gaps == []


@pytest.mark.parametrize("change", [{"position": float("nan")}, {"duration": float("inf")},
    {"speed": .249}, {"speed": 4.001}, {"generation": True}, {"sampled_at_ms": 0},
    {"ready": 1}, {"source": ""}, {"backend": ""}, {"position": 103, "duration": 100}])
def test_malformed_physical_samples_cannot_create_motion(motion_api, change):
    evidence = Evidence(motion_api)
    first, context = evidence.observe(0)
    bad = replace(first, sampled_at_ms=first.sampled_at_ms + 1000,
                  position=1, **{key: value for key, value in change.items()
                                if key not in {"position", "sampled_at_ms"}})
    bad = replace(bad, **{key: value for key, value in change.items()
                         if key in {"position", "sampled_at_ms"}})
    evidence.owner.observe(bad, replace(context, server_sample_ms=context.server_sample_ms + 1000),
                           now_ms=first.sampled_at_ms + 1000)
    evidence.owner.flush()
    assert evidence.sent == []
    assert dict(evidence.owner.stats.unknown_by_reason) == {"invalid_sample": 1}


@pytest.mark.parametrize("change", [{"scope_id": ""}, {"connection_id": "x" * 193},
    {"membership_generation": -1}, {"transport_generation": True}, {"source_revision": 1.0},
    {"server_sample_ms": float("nan")}, {"uncertainty_ms": -1}, {"admitted": 1}])
def test_malformed_context_is_explicit_unknown_and_discards_pending_motion(motion_api, change):
    evidence = Evidence(motion_api)
    evidence.observe(0)
    sample, context = evidence.observe(1)
    evidence.owner.observe(sample, replace(context, **change), now_ms=sample.sampled_at_ms)
    evidence.owner.flush()
    assert evidence.sent == []
    assert evidence.gaps == [("invalid_context", 1), ("invalid_context", 0)]
    assert evidence.owner.stats.dropped_intervals == 1
    assert evidence.owner.stats.unknown_samples == 1


@pytest.mark.parametrize("elapsed_ms,uncertainty,accepted", [(249, 0, False), (250, 0, True),
    (250, 124, True), (250, 125, False)])
def test_minimum_receipt_and_nonempty_conservative_interior(motion_api, elapsed_ms, uncertainty, accepted):
    evidence = Evidence(motion_api)
    evidence.observe(0, at=10_000, uncertainty=uncertainty)
    evidence.observe(elapsed_ms / 1000, at=10_000 + elapsed_ms, uncertainty=uncertainty)
    assert evidence.owner.flush() is accepted
    assert bool(evidence.sent) is accepted
    if not accepted:
        assert dict(evidence.owner.stats.dropped_by_reason) == {"too_short": 1}


def test_eof_without_motion_is_unknown_once_and_later_real_playback_rearms(motion_api):
    evidence = Evidence(motion_api)
    evidence.observe(100, ended=True, paused=True)
    for _ in range(30):
        evidence.observe(100, ended=True, paused=True)
    assert evidence.sent == []
    assert evidence.gaps == [("eof_without_motion", 0)]
    evidence.observe(98)
    evidence.observe(99)
    evidence.observe(100, ended=True, paused=True)
    assert len(evidence.sent) == 1 and evidence.sent[-1]["final"] is True
    assert evidence.sent[-1]["media_start"] == 98


@pytest.mark.parametrize("change", ["scope", "source", "generation", "playback"])
def test_terminal_latch_cannot_suppress_distinct_owner_or_load(motion_api, change):
    evidence = Evidence(motion_api)
    evidence.observe(100, ended=True, paused=True)
    fields = {"ended": True, "paused": True}
    context = evidence.context
    if change == "scope":
        context = replace(context, scope_id="different-room-instance")
    elif change == "playback":
        context = replace(context, playback_revision=9)
    else:
        fields[change] = {"source": "next-file", "generation": 3}[change]
    evidence.observe(100, context=context, **fields)
    evidence.observe(100, context=context, **fields)
    assert evidence.gaps == [("eof_without_motion", 0), ("eof_without_motion", 0)]


def test_stdlib_only_import_has_no_runtime_owner_dependencies():
    import ast

    parsed = ast.parse((ROOT / "src/mediadl/watch/room_motion.py").read_text(encoding="utf-8"))
    imports = {node.module.split(".")[0] for node in ast.walk(parsed)
               if isinstance(node, ast.ImportFrom) and node.module}
    imports |= {name.name.split(".")[0] for node in ast.walk(parsed)
                if isinstance(node, ast.Import) for name in node.names}
    assert imports <= sys.stdlib_module_names | {"mediadl"}
    runtime_imports = [node for node in parsed.body if isinstance(node, (ast.Import, ast.ImportFrom))]
    assert all(not isinstance(node, ast.ImportFrom) or not (node.module or "").startswith("mediadl")
               for node in runtime_imports)
