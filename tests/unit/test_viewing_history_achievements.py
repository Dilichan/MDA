"""Catalog K1 awards require the entire accepted, durable product condition."""

from __future__ import annotations

import copy
import logging

import pytest

from tests.unit.test_viewing_history import START, _accept, _batch, _history, _row
from tests.unit.test_viewing_history import api as api
from tests.unit.test_viewing_history import archives as archives


def _earned(archive, identity):
    awards = {row["id"]: row for row in archive.snapshot()["achievements"]}
    assert identity in awards, f"catalog condition {identity} has no durable achievement definition"
    return awards[identity]["earned"]


def _continuation(api, index):
    return (_batch(api, index * 2, [_row(START + index * 500, 40)], content=index,
                   session=index * 2, visit=index * 2),
            _batch(api, index * 2 + 1, [_row(START + index * 500 + 100, 60, 40)], content=index,
                   session=index * 2 + 1, visit=index * 2 + 1, final=True))


def test_a08_a09_require_one_and_five_distinct_continued_completed_sources(api, archives):
    archive = archives()
    first, resumed = _continuation(api, 1)
    _accept(archive, first)
    assert not _earned(archive, "A08") and not _earned(archive, "A09")
    _accept(archive, resumed, resumed)
    assert _earned(archive, "A08") and not _earned(archive, "A09")
    for index in range(2, 5):
        _accept(archive, *_continuation(api, index))
    assert not _earned(archive, "A09")
    _accept(archive, *_continuation(api, 5))
    assert _earned(archive, "A09")
    assert _history(archive)["counters"]["resumed_completed"] == 5


def test_a10_requires_second_half_view_and_does_not_count_physical_reload(api, archives):
    archive = archives()
    first = _batch(api, 1, [_row(seconds=50)])
    physical = _batch(api, 2, [_row(START + 20, 30, 20)])
    _accept(archive, first, physical)
    assert not _earned(archive, "A10")
    short = _batch(api, 3, [_row(START + 100, 49)], session=2, visit=2)
    _accept(archive, short, short)
    assert not _earned(archive, "A10")
    second = _batch(api, 3, [_row(START + 100, 50)], session=2, visit=2, sequence=2)
    _accept(archive, second)
    assert _earned(archive, "A10")


def test_a11_requires_ten_distinct_meaningful_sources_not_tiny_reopens(api, archives):
    archive = archives()
    for index in range(1, 10):
        _accept(archive, _batch(api, index, [_row(START + index * 100, 60)], content=index,
                                session=index, visit=index))
    assert not _earned(archive, "A11")
    tiny = _batch(api, 10, [_row(START + 1000, 59)], content=10, session=10, visit=10)
    _accept(archive, tiny)
    assert not _earned(archive, "A11")
    enough = _batch(api, 10, [_row(START + 1000, 60)], content=10, session=10, visit=10, sequence=2)
    _accept(archive, enough)
    assert _earned(archive, "A11")


def test_a12_requires_three_active_explicit_collection_completions(api, archives):
    archive = archives()
    assert archive.record_history_action("collection", {"id": "c" * 32, "name": "Cinema",
                                         "members": [f"{index:064x}" for index in range(1, 5)]}, event_id="c" * 32)
    assert archive.record_history_action("remove_member", {"id": "c" * 32, "content": f"{3:064x}"}, event_id="d" * 32)
    for index in range(1, 4):
        _accept(archive, _batch(api, index, [_row(START + index * 200, 90)], content=index,
                                session=index, visit=index, final=True, collection="c" * 32))
    assert not _earned(archive, "A12"), "removed member counted as an active collection completion"
    _accept(archive, _batch(api, 4, [_row(START + 800, 90)], content=4, session=4, visit=4,
                            final=True, collection="c" * 32))
    assert _earned(archive, "A12")


@pytest.mark.parametrize(("identity", "channel", "threshold"), [("A13", "audio", 300), ("A14", "subtitles", 1800)])
def test_selected_tracks_awards_require_explicit_playing_seconds(api, archives, identity, channel, threshold):
    archive = archives()
    languages = {"audio": "eng", "subtitle": "rus"}
    _accept(archive, _batch(api, 1, [_row(seconds=threshold + 10, **languages)], duration=10000))
    assert not _earned(archive, identity), "default selected track was mistaken for an explicit user choice"
    selected = {"audio": "eng"} if channel == "audio" else {"subtitle": "rus"}
    short = _batch(api, 2, [_row(START + 5000, threshold - 1, explicit=True, **selected)],
                   session=2, visit=2, duration=10000)
    _accept(archive, short)
    assert not _earned(archive, identity)
    enough = _batch(api, 2, [_row(START + 5000, threshold, explicit=True, **selected)],
                    session=2, visit=2, sequence=2, duration=10000)
    _accept(archive, enough)
    assert _earned(archive, identity)


def test_a15_requires_explicit_month_recap_with_five_confirmed_sources(api, archives):
    archive = archives()
    for index in range(1, 6):
        _accept(archive, _batch(api, index, [_row(START + index * 100, 60)], content=index,
                                session=index, visit=index))
    for _ in range(3):
        archive.snapshot()
    assert not _earned(archive, "A15"), "reading a statistics snapshot implicitly opened a recap"
    assert archive.record_history_action("recap", {"month": "2026-05"}, event_id="c" * 32)
    assert archive.drain(5) and not _earned(archive, "A15")
    assert archive.record_history_action("recap", {"month": "2026-06"}, event_id="d" * 32)
    assert archive.drain(5) and _earned(archive, "A15")


def test_a16_requires_substantial_local_and_url_visits(api, archives):
    archive = archives()
    _accept(archive, _batch(api, 1, [_row(seconds=60)], kind="local"))
    tiny = _batch(api, 2, [_row(START + 100, 59)], kind="url", session=2, visit=2, content=2)
    _accept(archive, tiny)
    assert not _earned(archive, "A16")
    enough = _batch(api, 2, [_row(START + 100, 60)], kind="url", session=2, visit=2, content=2, sequence=2)
    _accept(archive, enough)
    assert _earned(archive, "A16")


def test_new_achievement_ledger_and_notice_survive_replay_rollup_and_reopen(api, archives):
    archive = archives(max_rows=2, rollup_rows=2)
    items = _continuation(api, 1)
    _accept(archive, *items)
    assert _earned(archive, "A08")
    expected = copy.deepcopy(next(row for row in archive.snapshot()["achievements"] if row["id"] == "A08"))
    for index in range(9):
        archive.handle(logging.LogRecord("history-awards-fixture", logging.INFO, "", 0, f"event {index}", (), None))
    assert archive.drain(5) and archive.snapshot()["rolled_events"] > 0
    archive.close()
    reopened = archives(archive.path)
    _accept(reopened, *items)
    actual = next(row for row in reopened.snapshot()["achievements"] if row["id"] == "A08")
    assert actual == expected
    notices = [row for row in reopened.pending_notifications() if row["id"] == "A08"]
    assert len(notices) == 1
