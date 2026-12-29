"""Compact server invitations carry a pinned server, never a room code."""

from __future__ import annotations

import base64
from urllib.parse import quote

import pytest

from mediadl.watch.servers import Server, invite, name_from_url, parse_invite

URL = "wss://203.0.113.7:8443/ws"
FINGERPRINT_BYTES = bytes(range(32))
FINGERPRINT = "sha256:" + FINGERPRINT_BYTES.hex()
PREFIX = "mda://join/v1/"


def _payload(link: str) -> bytes:
    assert link.startswith(PREFIX)
    token = link[len(PREFIX):]
    return base64.urlsafe_b64decode(token + "=" * (-len(token) % 4))


def _link(payload: bytes) -> str:
    return PREFIX + base64.urlsafe_b64encode(payload).rstrip(b"=").decode("ascii")


def test_v1_round_trip_preserves_address_pin_and_cyrillic_name() -> None:
    server = Server(url=URL, fingerprint=FINGERPRINT, name="Сервер у Ани")

    link = invite(server)
    read = parse_invite(link)

    assert link.startswith(PREFIX)
    assert "?" not in link
    assert read is not None
    assert (read.url, read.fingerprint, read.name) == (
        server.url, server.fingerprint, server.name,
    )
    assert FINGERPRINT_BYTES in _payload(link), "pin is stored as 32 binary bytes"


def test_v1_is_shorter_than_legacy_and_omits_url_derived_name() -> None:
    server = Server(url=URL, fingerprint=FINGERPRINT, name=name_from_url(URL))
    old_link = (
        "mda://join?server=" + quote(URL, safe="")
        + "&fp=" + FINGERPRINT
        + "&name=" + quote(server.name, safe="")
    )

    link = invite(server)
    without_name = invite(Server(url=URL, fingerprint=FINGERPRINT))
    read = parse_invite(link)

    assert link.startswith(PREFIX)
    assert len(link) < len(old_link)
    assert len(link) == len(without_name)
    assert read is not None and read.name == server.name


def test_v1_rejects_a_truncated_fingerprint_instead_of_losing_the_pin() -> None:
    payload = _payload(invite(Server(url=URL, fingerprint=FINGERPRINT)))
    pin_at = payload.find(FINGERPRINT_BYTES)
    assert pin_at >= 0

    read = parse_invite(_link(payload[:pin_at + 31]))

    assert read is None, "a damaged pin must never become an unpinned server"


def test_v1_rejects_a_single_changed_fingerprint_byte_with_intact_length() -> None:
    payload = bytearray(_payload(invite(Server(url=URL, fingerprint=FINGERPRINT))))
    pin_at = payload.find(FINGERPRINT_BYTES)
    assert pin_at >= 0
    payload[pin_at + 12] ^= 0x01

    assert parse_invite(_link(payload)) is None


@pytest.mark.parametrize("bad_token", ["!", "%", "ab=c", "a/b"])
def test_v1_rejects_malformed_base64url(bad_token: str) -> None:
    assert parse_invite(PREFIX + bad_token) is None


def test_v1_rejects_truncation_oversize_and_unknown_version() -> None:
    payload = _payload(invite(Server(url=URL, fingerprint=FINGERPRINT)))
    assert parse_invite(_link(payload[:2])) is None
    assert parse_invite(_link(payload[:-1])) is None
    assert parse_invite(_link(payload + b"x" * 4096)) is None
    assert parse_invite("mda://join/v2/" + _link(payload)[len(PREFIX):]) is None


def test_legacy_invitation_and_bare_websocket_address_still_parse() -> None:
    old_link = (
        "mda://join?server=" + quote(URL, safe="")
        + "&fp=" + FINGERPRINT
        + "&name=" + quote("У Ани", safe="")
    )

    legacy = parse_invite(old_link)
    direct = parse_invite("  " + URL + "  ")

    assert legacy is not None
    assert (legacy.url, legacy.fingerprint, legacy.name) == (URL, FINGERPRINT, "У Ани")
    assert direct is not None
    assert (direct.url, direct.fingerprint, direct.name) == (
        URL, "", name_from_url(URL),
    )


def test_v1_link_does_not_carry_room_code_or_local_server_id() -> None:
    first = Server(url=URL, fingerprint=FINGERPRINT, id="room-code-ABC-123")
    second = Server(url=URL, fingerprint=FINGERPRINT, id="room-code-XYZ-456")

    link = invite(first)

    assert link.startswith(PREFIX)
    assert "room" not in link
    assert b"room-code" not in _payload(link)
    assert link == invite(second)
