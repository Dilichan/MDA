"""Веб-плеер службы SteamOS: loopback, Range и защита от старых докладов."""

from __future__ import annotations

import json
import urllib.error
import urllib.request
from pathlib import Path

import pytest

from mediadl.watch.browser_player import BrowserPlayer


def make_player() -> BrowserPlayer:
    player = BrowserPlayer()
    assert player.start()
    return player


def test_geometry_contract_accepts_auto_size_for_browser_view(qapp):
    """Shared controller may pass PlayerProcess geometry options to Decky."""
    del qapp
    player = BrowserPlayer()
    before = player.web_state()

    player.set_geometry(100, 80, 960, 540, auto_size=True)
    player.set_geometry(0, 0, 1920, 1080, auto_size=False)
    player.set_click_through(False)
    player.set_opacity(0.5)

    assert player.web_state() == before


def test_fullscreen_exit_report_is_acknowledged_once_per_current_page(
    tmp_path: Path, qapp,
) -> None:
    del qapp
    media = tmp_path / "room.mp4"
    media.write_bytes(b"video")
    player = make_player()
    try:
        player.load(str(media))
        first = player.web_state()

        def report(state, session: str, request: int) -> None:
            player.accept_report({
                "sourceRevision": state["sourceRevision"],
                "command": state["command"],
                "exitSession": session,
                "exitRequest": request,
                "position": 1.0, "duration": 20.0, "paused": True, "ready": True,
            })

        baseline = player.fullscreen_exit_revision
        report(first, "page-one", 1)
        assert player.fullscreen_exit_revision == baseline + 1
        report(first, "page-one", 1)
        assert player.fullscreen_exit_revision == baseline + 1

        player.set_paused(False)
        report(first, "page-one", 2)  # An old command cannot request an exit.
        assert player.fullscreen_exit_revision == baseline + 1
        current = player.web_state()
        report(current, "page-one", 2)
        assert player.fullscreen_exit_revision == baseline + 2

        player.system_resume()  # New BrowserView URL, old reports stay stale.
        report(current, "page-one", 3)
        assert player.fullscreen_exit_revision == baseline + 2
        report(player.web_state(), "page-two", 1)
        assert player.fullscreen_exit_revision == baseline + 3
        fresh = player.web_state()
        report(fresh, "page-three", 0)  # BrowserView reloaded at the same URL.
        report(fresh, "page-two", 1)  # Late duplicate from the previous page.
        assert player.fullscreen_exit_revision == baseline + 3
        report(fresh, "page-three", 1)
        assert player.fullscreen_exit_revision == baseline + 4
    finally:
        player.stop()


def test_resume_rotates_browser_page_and_rejects_stale_decky_view(qapp):
    del qapp
    player = make_player()
    try:
        old_page = player.page_url
        old_revision = player.web_state()["sourceRevision"]
        player.system_suspend()
        assert not player.ready_to_play
        player.system_resume()

        assert player.page_url != old_page
        assert player.web_state()["sourceRevision"] > old_revision
        assert not player.ready_to_play
        with pytest.raises(urllib.error.HTTPError) as rejected:
            urllib.request.urlopen(old_page, timeout=2)
        assert rejected.value.code in {403, 404}
        assert urllib.request.urlopen(player.page_url, timeout=2).status == 200
    finally:
        player.stop()


def test_page_and_media_are_only_reached_through_random_url(tmp_path: Path, qapp):
    del qapp
    media = tmp_path / "room.mp4"
    media.write_bytes(b"0123456789")
    player = make_player()
    try:
        page = urllib.request.urlopen(player.page_url, timeout=2).read()
        assert b"<video" in page
        assert page.count(b"setInterval") == 1
        assert b"/state/" not in page

        player.load(str(media))
        state = json.load(urllib.request.urlopen(player.web_state()["source"].replace("/media/", "/state/").rsplit("/", 1)[0], timeout=2))
        # Состояние доступно с тем же секретом; URL медиа берём из него.
        request = urllib.request.Request(state["source"], headers={"Range": "bytes=2-5"})
        response = urllib.request.urlopen(request, timeout=2)
        assert response.status == 206
        assert response.read() == b"2345"
        assert response.headers["Content-Range"] == "bytes 2-5/10"

        invalid = urllib.request.Request(state["source"], headers={"Range": "bytes=10-"})
        try:
            urllib.request.urlopen(invalid, timeout=2)
        except urllib.error.HTTPError as error:
            assert error.code == 416
            assert error.headers["Content-Length"] == "0"
            assert error.read() == b""
        else:
            raise AssertionError("EOF Range должен вернуть 416")
    finally:
        player.stop()


def test_report_and_command_share_one_keep_alive_exchange(tmp_path: Path, qapp, qtbot):
    del qapp
    media = tmp_path / "room.mp4"
    media.write_bytes(b"video")
    player = make_player()
    try:
        player.load(str(media))
        state = player.web_state()
        revision = state["sourceRevision"]
        request = urllib.request.Request(
            player.page_url.replace("/room/", "/report/").rstrip("/"),
            data=json.dumps({
                "sourceRevision": revision,
                "command": state["command"],
                "position": 3.5,
                "duration": 20.0,
                "paused": True,
                "ready": True,
            }).encode(),
            headers={"Content-Type": "application/json"},
            method="POST",
        )

        response = urllib.request.urlopen(request, timeout=2)
        command = json.load(response)
        # HTTP admits the report on its worker; the real QObject applies it
        # when Qt delivery resumes after the blocking client exchange.
        qtbot.waitUntil(lambda: player.ready_to_play, timeout=2000)

        assert response.version == 11
        assert command["sourceRevision"] == revision
        assert player.position == 3.5
        assert player.ready_to_play
    finally:
        player.stop()


def test_report_from_previous_source_is_ignored(tmp_path: Path, qapp):
    del qapp
    first = tmp_path / "first.mp4"
    second = tmp_path / "second.mp4"
    first.write_bytes(b"one")
    second.write_bytes(b"two")
    player = make_player()
    try:
        player.load(str(first))
        old = player.web_state()["sourceRevision"]
        old_command = player.web_state()["command"]
        player.load(str(second))

        player.accept_report({
            "sourceRevision": old, "command": old_command,
            "position": 99, "duration": 100,
            "paused": False, "ready": True,
        })

        assert player.position == 0
        assert not player.ready_to_play
    finally:
        player.stop()


def test_stale_report_cannot_overwrite_new_room_command(tmp_path: Path, qapp):
    del qapp
    media = tmp_path / "room.mp4"
    media.write_bytes(b"video")
    player = make_player()
    try:
        player.load(str(media))
        old = player.web_state()
        player.accept_report({
            "sourceRevision": old["sourceRevision"],
            "command": old["command"],
            "position": 3.0,
            "duration": 30.0,
            "paused": True,
            "ready": True,
        })
        assert player.seek(12.0)
        player.set_paused(False)

        request = urllib.request.Request(
            player.page_url.replace("/room/", "/report/").rstrip("/"),
            data=json.dumps({
                "sourceRevision": old["sourceRevision"],
                "command": old["command"],
                "position": 3.5,
                "duration": 30.0,
                "paused": True,
                "ready": True,
            }).encode(),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        response = json.load(urllib.request.urlopen(request, timeout=2))

        assert response["command"] > old["command"]
        assert response["position"] == 12.0
        assert response["paused"] is False
        assert player.position == 12.0
        assert player.paused is False
    finally:
        player.stop()


def test_empty_media_response_has_zero_length(tmp_path: Path, qapp):
    del qapp
    media = tmp_path / "empty.mp4"
    media.write_bytes(b"")
    player = make_player()
    try:
        player.load(str(media))
        response = urllib.request.urlopen(player.web_state()["source"], timeout=2)
        assert response.status == 200
        assert response.headers["Content-Length"] == "0"
        assert response.read() == b""
    finally:
        player.stop()
