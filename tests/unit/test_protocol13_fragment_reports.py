"""Поля доклада о скачивании и барьера протокола 13 — как они идут по проводу."""

from __future__ import annotations

from PySide6.QtCore import QCoreApplication

from mediadl.watch import protocol
from mediadl.watch.room_client import RoomClient
from mediadl.watch.session import PlaybackAnchor


def make_client() -> RoomClient:
    QCoreApplication.instance() or QCoreApplication([])
    return RoomClient()


def test_download_report_carries_sanitized_bytes_speed_and_buffer_intent():
    client = make_client()
    client._loaded_revision = 7
    sent: list[dict] = []
    client._send = sent.append

    client.report_download(
        protocol.DOWNLOAD_PLAYABLE,
        0.25,
        downloaded=-1,
        total=12_345,
        speed=float("inf"),
        intent=9,
    )

    assert sent == [
        protocol.message(
            protocol.DOWNLOAD_REPORT,
            state=protocol.DOWNLOAD_PLAYABLE,
            share=0.25,
            revision=7,
            bytes=0,
            total=12_345,
            speed=0,
            intent=9,
        )
    ]


def test_buffer_override_names_the_barrier_it_releases():
    """Ключевое требование: «не ждать» относится к барьеру, на который смотрел хозяин."""
    client = make_client()
    sent: list[dict] = []
    client._send = sent.append

    client.buffer_override(11)

    assert sent == [protocol.message(protocol.BUFFER_OVERRIDE, intent=11, start=False,
                                    room="", source_revision=0, revision=0)]


def test_member_parser_preserves_all_server_download_metrics():
    member = RoomClient._clean_members(
        [
            {
                "id": "abc123",
                "name": "Боря",
                "download": protocol.DOWNLOAD_PLAYABLE,
                "downloadShare": 0.4,
                "downloadBytes": -5,
                "downloadTotal": 50,
                "downloadSpeed": 7,
                "bufferIntent": 11,
            }
        ]
    )[0]

    assert member["download"] == protocol.DOWNLOAD_PLAYABLE
    assert member["downloadBytes"] == 0
    assert member["downloadTotal"] == 50
    assert member["downloadSpeed"] == 7
    assert member["bufferIntent"] == 11


def test_playback_anchor_parses_pending_auto_resume_and_intent():
    anchor = PlaybackAnchor()

    anchor.update(
        {
            "position": 42.5,
            "paused": True,
            "at_ms": 1_700_000_000_000,
            "intent": 17,
            "pending": True,
            "auto_resume": True,
        }
    )

    assert anchor.position == 42.5
    assert anchor.intent == 17
    assert anchor.pending is True
    assert anchor.auto_resume is True
    assert anchor.known is True
