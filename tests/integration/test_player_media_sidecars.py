"""Parent selection keeps matching subtitle bytes behind safe opaque URLs.

This is the desired parent-selection compatibility contract, not a claim
about behavior measured in a previous native mpv version. No decoder runs.
"""

from __future__ import annotations

import json
import os
import re

import pytest

from mediadl.watch import player_sources
from tests.integration.test_player_media_channel import MediaCase


@pytest.mark.parametrize("label", ("русские", "commentary-" * 9 + "english"))
def test_matching_parent_sidecar_is_not_lost_due_to_opaque_url_tail(label, tmp_path, request):
    # The main stem itself is Unicode, and the suffix label may independently
    # be Unicode or exceed the wire protocol's ASCII-tail budget.
    movie = tmp_path / "Серия 01.mkv"
    movie.write_bytes(b"selected movie is never decoded by this test")
    desired = {}
    for language in ("ru", label):
        data = ("1\n00:00:01,000 --> 00:00:02,000\nSubtitle " + language + "\n").encode("utf-8")
        path = movie.with_name(movie.stem + "." + language + ".srt")
        path.write_bytes(data)
        desired[language] = data
    unrelated = b"1\n00:00:01,000 --> 00:00:02,000\nUNRELATED\n"
    (tmp_path / "other.srt").write_bytes(unrelated)
    (tmp_path / (movie.stem + "-other.srt")).write_bytes(unrelated)

    # Canonical cleanup is registered before allocating channels or opening
    # sidecars. Only an accepted register transfers a pin to the broker.
    case = MediaCase(request)
    remaining = []

    def close_unregistered():
        for source, _tail in remaining:
            source.close()
        remaining.clear()

    request.addfinalizer(close_unregistered)
    broker, _peer = case.broker()
    remaining.extend(player_sources.open_sidecars(str(movie), lambda: False))
    received, descriptions, tails = [], [], []
    try:
        for source, tail in list(remaining):
            data = source.read(0, source.size, lambda: False)
            description = broker.register("parent-selected-subtitles", source, tail)
            remaining.remove((source, tail))
            received.append(data)
            descriptions.append(description)
            tails.append(tail)
            assert set(description) == {"url", "size"}
            assert description["size"] == len(data)
            assert re.fullmatch(r"mda://[0-9a-f]{32}/[a-z0-9._-]{1,64}", description["url"])
            assert tail.isascii() and len(tail) <= 64 and tail.endswith(".srt")
            assert str(tmp_path) not in description["url"] and movie.stem not in description["url"]
            assert label not in description["url"]
        assert unrelated not in received
        assert desired["ru"] in received and "sub.ru.srt" in tails
        assert desired[label] in received, (
            "parent dropped a matching subtitle solely because its label is unsuitable for a URL tail",
            label, tails,
        )
        assert sorted(received) == sorted(desired.values())
    finally:
        print("SIDECAR_LABEL_RECEIPT " + json.dumps({
            "label": label, "selected_tails": tails, "descriptions": descriptions,
            "selected_count": len(received), "expected_count": len(desired),
            "native_decoder_used": False,
        }), flush=True)
        close_unregistered()


@pytest.mark.skipif(os.name == "nt", reason="POSIX filenames can contain non-UTF8 bytes")
def test_non_utf8_sidecar_filename_keeps_parent_bytes_and_ascii_wire_tail(tmp_path, request):
    movie = tmp_path / "clip.mkv"
    movie.write_bytes(b"video is not decoded")
    data = b"1\n00:00:01,000 --> 00:00:02,000\nowned non-UTF8 filename\n"
    name = os.fsencode(tmp_path) + b"/clip.\xff.srt"
    descriptor = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(descriptor, "wb") as stream:
        stream.write(data)

    case = MediaCase(request)
    pending = []

    def close_unregistered():
        for source, _tail in pending:
            source.close()
        pending.clear()

    request.addfinalizer(close_unregistered)
    broker, _peer = case.broker()
    try:
        pending.extend(player_sources.open_sidecars(str(movie), lambda: False))
        assert len(pending) == 1
        source, tail = pending[0]
        assert source.read(0, source.size, lambda: False) == data
        description = broker.register("parent-byte-filename", source, tail)
        pending.clear()
        assert set(description) == {"url", "size"}
        assert description["size"] == len(data)
        assert re.fullmatch(r"mda://[0-9a-f]{32}/[a-z0-9._-]{1,64}\.srt", description["url"])
        assert tail.isascii() and len(tail) <= 64 and tail.endswith(".srt")
    finally:
        close_unregistered()
