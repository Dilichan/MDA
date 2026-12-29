"""Hostile server snapshots/receipts are rejected before state or publication."""

from __future__ import annotations

import json
from copy import deepcopy

import pytest

from tests.qt_http_reply import BufferedReply
from tests.unit.test_client_protocol_resilience import joined as joined
from tests.unit.test_client_protocol_resilience import observed, room, source
from tests.unit.test_remote_media_boundaries import hostile_revision as hostile_revision
from tests.unit.test_remote_media_boundaries import immutable_module

BAD_URLS = [
    "file:///runner-only/clip.mp4", r"\\runner-only\share\clip.mp4",
    r"C:\runner-only\clip.mp4", "ftp://runner-only.invalid/clip.mp4",
    "edl://runner-only", "javascript:runner-only", "data:text/plain,runner-only",
    "https://dummy:not-a-secret@example.invalid/clip.mp4",
    "https://example.invalid/line\nbreak.mp4",
    "\nhttps://example.invalid/clip.mp4",
    "https://example.invalid/clip.mp4\r\n",
    "https://example.invalid/clip.mp4\x00",
    "https://example.invalid/clip.mp4\x85",
    "\thttps://example.invalid/clip.mp4",
    "https://example.invalid/clip.mp4\u2028",
    "https://example.invalid/clip.mp4\u2029",
    "http://example.invalid:99999/clip.mp4", "https://[broken/clip.mp4",
    {"url": "https://example.invalid/clip.mp4"}, ["https://example.invalid/clip.mp4"],
    {}, [], 1, True, "https://example.invalid/" + "я" * 2050,
]
SAFE_PADDING = [" ", "\xa0", "\u202f", "\u3000"]
CANONICAL_URL = "https://example.invalid/clip.mp4"
BAD_SNAPSHOT_URLS = BAD_URLS + [f"{padding}{CANONICAL_URL}{padding}" for padding in SAFE_PADDING]


@pytest.fixture
def protocol_api(tmp_path, monkeypatch):
    from mediadl.watch import protocol

    return immutable_module("mediadl.watch._hostile_source_protocol", "watch/protocol.py",
                            protocol, tmp_path, monkeypatch)


@pytest.mark.parametrize("url", BAD_SNAPSHOT_URLS)
@pytest.mark.parametrize("kind", ["source", "room"])
def test_hostile_snapshot_cannot_emit_source_or_partially_mutate_room(
    protocol_api, joined, url, kind,
):
    client, _player, session = joined
    frame = room(99) if kind == "room" else source(99)
    if kind == "room":
        frame["source"]["url"] = url
    else:
        frame["url"] = url
    with pytest.raises(protocol_api.ProtocolError):
        protocol_api.validate_snapshot(frame)
    before = deepcopy(observed(client, session))
    received = []
    client.sourceReceived.connect(received.append)
    client._on_message(json.dumps(frame, ensure_ascii=False))
    assert not received and observed(client, session) == before
    client._on_message(json.dumps(source(2)))
    assert session.source_url.endswith("/2.mp4"), "rejected revision poisoned the valid next source"


@pytest.mark.parametrize("url", [
    "http://192.168.1.20:8443/media/clip.mp4",
    "http://127.0.0.1:8443/media/clip.mp4", "https://[fd00::20]:8443/media/clip.mp4",
    "https://media.example.invalid/clip.mp4?part=1&name=two",
])
def test_basic_url_validation_preserves_configured_lan_servers(protocol_api, url):
    basic = getattr(protocol_api, "clean_http_url", protocol_api.clean_url)
    assert basic(url) == url
    frame = source(2)
    frame["url"] = url
    protocol_api.validate_snapshot(frame)


@pytest.mark.parametrize("padding", SAFE_PADDING)
def test_safe_edge_separators_are_canonicalized_for_explicit_user_input(protocol_api, padding):
    raw = f"{padding}{CANONICAL_URL}{padding}"
    assert protocol_api.clean_http_url(raw) == CANONICAL_URL
    assert protocol_api.clean_url(raw) == CANONICAL_URL


@pytest.fixture
def receipt(tmp_path, monkeypatch, qtbot):
    from mediadl.watch import personal_video

    module = immutable_module("mediadl.watch._hostile_receipt_publisher", "watch/personal_video.py",
                              personal_video, tmp_path, monkeypatch)
    prepared = tmp_path / "prepared.mp4"
    prepared.write_bytes(b"runner owned prepared media")
    publisher = module.PersonalVideoPublisher(None, None)
    publisher._prepared = prepared
    publisher._prepared_size = publisher._upload_size = prepared.stat().st_size
    errors, sent = [], []
    publisher.failed.connect(errors.append)
    publisher.sent.connect(lambda *args: sent.append(args))
    yield publisher, prepared, errors, sent
    publisher.begin_shutdown()
    qtbot.waitUntil(lambda: publisher.drained, timeout=5000)


@pytest.mark.parametrize("url", BAD_URLS)
def test_final_http_receipt_cannot_publish_a_file_url_or_structured_json(receipt, url):
    publisher, prepared, errors, sent = receipt
    response = BufferedReply(payload=json.dumps({"url": url, "size": publisher._upload_size,
                                                 "offset": publisher._upload_size}).encode())
    publisher._track_reply(response, publisher._piece_finished, uploading=True)
    response.finished.emit()
    assert len(errors) == 1 and not sent
    assert publisher._accepted is None and prepared.is_file()


@pytest.mark.parametrize("padding", SAFE_PADDING)
def test_final_http_receipt_publishes_the_canonical_url_instead_of_raw_padding(receipt, padding):
    publisher, _prepared, errors, sent = receipt
    response = BufferedReply(payload=json.dumps({
        "url": f"{padding}{CANONICAL_URL}{padding}", "title": "Canonical",
        "size": publisher._upload_size, "offset": publisher._upload_size,
    }).encode())
    publisher._track_reply(response, publisher._piece_finished, uploading=True)
    response.finished.emit()
    assert not errors and sent == [(CANONICAL_URL, "Canonical")]


@pytest.mark.parametrize("ending", ["accepted", "cancelled"])
def test_late_invalid_receipt_cannot_override_an_accepted_or_cancelled_publication(receipt, ending):
    publisher, _prepared, errors, sent = receipt
    if ending == "accepted":
        publisher._accepted_upload({"url": "https://media.example.invalid/clip.mp4"})
        assert len(sent) == 1
    else:
        publisher.cancel()
    publisher._accepted_upload({"url": "file:///runner-only/forbidden.mp4"})
    assert not errors and len(sent) == (1 if ending == "accepted" else 0)


def test_client_and_server_protocol_copies_remain_identical():
    from pathlib import Path

    root = Path(__file__).resolve().parents[2]
    assert (root / "src/mediadl/watch/protocol.py").read_bytes() == (root / "server/app/protocol.py").read_bytes()
