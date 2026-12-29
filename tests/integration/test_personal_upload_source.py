"""Room SOURCE and delayed HTTP ACK share the actual publication/cache owner."""

from __future__ import annotations

import importlib
import importlib.util
import os
import subprocess
import sys
from pathlib import Path

import pytest

from tests.unit.isolated_child import run_isolated_child
from tests.unit.test_personal_publication_ownership import Lab
from tests.unit.test_personal_upload_finalization import complete

ROOT = Path(__file__).resolve().parents[2]
CHILD = "MDA_UPLOAD_SOURCE_CHILD"


def load_revision(revision, tmp_path, monkeypatch):
    if not revision:
        return
    for name, relative in (
        ("mediadl.watch.room_client", "watch/room_client.py"),
        ("mediadl.watch.personal_video", "watch/personal_video.py"),
        ("mediadl.watch.upload_queue", "watch/upload_queue.py"),
        ("mediadl.ui.controllers.watch_controller", "ui/controllers/watch_controller.py"),
    ):
        raw = subprocess.run(
            ["git", "show", f"{revision}:src/mediadl/{relative}"], cwd=ROOT,
            capture_output=True, check=True,
        ).stdout
        target = tmp_path / (name.rsplit(".", 1)[-1] + ".py")
        target.write_bytes(raw)
        spec = importlib.util.spec_from_file_location(name, target)
        assert spec and spec.loader
        module = importlib.util.module_from_spec(spec)
        monkeypatch.setitem(sys.modules, name, module)
        spec.loader.exec_module(module)
        package, attribute = name.rsplit(".", 1)
        monkeypatch.setattr(importlib.import_module(package), attribute, module, raising=False)


@pytest.mark.parametrize("ordering", ["source-first", "timeout-then-source", "partial-resume-source"])
def test_source_before_final_http_ack_reuses_own_prepared_copy(
    ordering, request, tmp_path, monkeypatch, settings,
):
    if os.environ.get(CHILD) != ordering:
        run_isolated_child(
            __file__, request.node.name, tmp_path, timeout=35,
            env={**os.environ, CHILD: ordering}, cwd=ROOT,
            pytest_args=("-c", str(ROOT / "pyproject.toml")),
        )
        return
    from PySide6.QtGui import QGuiApplication
    from PySide6.QtNetwork import QNetworkReply

    gui = QGuiApplication.instance() or QGuiApplication(["upload-source-ownership-test"])
    load_revision(os.environ.get("MDA_TEST_UPLOAD_REVISION", ""), tmp_path, monkeypatch)
    from mediadl.watch import local_copy

    lab = Lab(tmp_path, monkeypatch, settings)
    assert lab.app is gui
    try:
        publisher, source, original = lab.seed("a1")
        publisher._upload_url = "https://personal.example.invalid/upload?item=a1"
        publisher._token = "owned-test-token"
        opened, network = [], []
        monkeypatch.setattr(lab.watch, "_play_local", opened.append)

        def forbidden_network(_task, *_args):
            network.append(True)
            _task._signals.failed.emit("controlled remote access forbidden in cache test")
            return False

        monkeypatch.setattr(local_copy._FetchTask, "_take_from_room", forbidden_network)
        monkeypatch.setattr(local_copy._FetchTask, "_attempt", forbidden_network)
        publisher._send_piece(0)
        reply = lab.requests[-1][-1]
        reply.uploadProgress.emit(publisher._upload_size, publisher._upload_size)
        if ordering != "source-first":
            complete(reply, None, error=QNetworkReply.NetworkError.TimeoutError)
            assert lab.queue.stage == "Проверка целостности"
        if ordering == "partial-resume-source":
            lab.wait(lambda: len(lab.requests) >= 2)
            complete(lab.requests[-1][-1], payload={"offset": 5, "size": publisher._upload_size})
            reply = lab.requests[-1][-1]
            reply.uploadProgress.emit(3, publisher._upload_size - 5)
            assert lab.queue.stage == "Загрузка на сервер"
            reply.uploadProgress.emit(publisher._upload_size - 5, publisher._upload_size - 5)
            assert lab.queue.stage == "Проверка целостности"
        entered, release, _destinations = lab.move_gate(monkeypatch, source)
        lab.room._source_owner_id = lab.room.peer_id
        lab.room._source_item_id = "a1"
        lab.watch._on_open_requested(lab.url("a1"), "a1")
        lab.wait(entered.is_set, "authenticated SOURCE did not adopt the exact active prepared file")
        assert source.is_file()
        assert lab.queue.busy
        assert not network and not opened and not lab.published
        # QUEUE can remove the promoted item while local publication is still
        # physically copying. It must not cancel or delete the input.
        lab.room._queue = []
        lab.room.queueChanged.emit([])
        lab.turns()
        assert source.is_file() and not network and not opened
        release.set()
        lab.wait(lab.epilogue_entered.is_set)
        assert not opened and not network
        lab.epilogue_release.set()
        lab.wait(lambda: bool(opened), "cache ACK never resumed the deferred SOURCE")
        lab.settle()
        assert len(opened) == len(lab.published) == 1
        assert Path(opened[0]).read_bytes() == b"a1 prepared accepted bytes"
        assert original.read_bytes() == b"a1 person's original bytes"
        assert not network
        assert lab.sent_sources == [True]
        assert lab.watch._deferred_upload_source is None
        if ordering == "source-first":
            # A response from the earlier HTTP generation cannot repeat local
            # publication after the authenticated room ACK completed it.
            from shiboken6 import isValid
            if isValid(reply):
                complete(reply, payload={"url": lab.url("a1"), "title": "a1"})
            lab.turns()
            assert len(lab.published) == len(opened) == 1
    finally:
        lab.cleanup()
    assert not lab.violations


def test_room_wire_receipt_has_exact_item_identity_and_clears_on_empty_source(qtbot):
    from mediadl.watch import protocol
    from mediadl.watch.room_client import RoomClient
    from tests.unit.room_client_state import joined_room, transport_ready

    room = RoomClient()
    transport_ready(room)
    joined_room(room)
    try:
        room._on_message(protocol.encode(protocol.message(
            protocol.SOURCE, kind=protocol.ITEM_PERSONAL, url="https://personal.example.invalid/a",
            title="A", revision=1, owner="owner", item_id="a1",
        )))
        assert room.source_item_id == "a1"
        room._on_message(protocol.encode(protocol.message(
            protocol.SOURCE, kind="", url="", title="", revision=2, owner="", item_id="a1",
        )))
        assert room.source_item_id == ""
    finally:
        room.close()


@pytest.mark.parametrize("source_url", ["matching-upload", "different-source"])
def test_legacy_server_source_waits_for_http_ack_without_inventing_commit(
    source_url, request, tmp_path, monkeypatch, settings,
):
    mode = "legacy-" + source_url
    if os.environ.get(CHILD) != mode:
        run_isolated_child(
            __file__, request.node.name, tmp_path, timeout=35,
            env={**os.environ, CHILD: mode}, cwd=ROOT,
            pytest_args=("-c", str(ROOT / "pyproject.toml")),
        )
        return
    from PySide6.QtGui import QGuiApplication
    from PySide6.QtNetwork import QNetworkReply

    gui = QGuiApplication.instance() or QGuiApplication(["legacy-upload-source-test"])
    load_revision(os.environ.get("MDA_TEST_UPLOAD_REVISION", ""), tmp_path, monkeypatch)
    from mediadl.watch import local_copy, protocol

    lab = Lab(tmp_path, monkeypatch, settings)
    assert lab.app is gui
    try:
        publisher, source, _original = lab.seed("a1")
        publisher._upload_url = "https://personal.example.invalid/upload?item=a1"
        publisher._token = "owned-test-token"
        opened, network = [], []
        monkeypatch.setattr(lab.watch, "_play_local", opened.append)

        def forbid_remote(task, *_args):
            network.append(task._url)
            task._signals.failed.emit("controlled remote access recorded")
            return False

        monkeypatch.setattr(local_copy._FetchTask, "_take_from_room", forbid_remote)
        monkeypatch.setattr(local_copy._FetchTask, "_attempt", forbid_remote)
        publisher._send_piece(0)
        reply = lab.requests[-1][-1]
        reply.uploadProgress.emit(publisher._upload_size, publisher._upload_size)
        complete(reply, None, error=QNetworkReply.NetworkError.TimeoutError)
        entered, release, _destinations = lab.move_gate(monkeypatch, source)
        lab.room._queue = []
        lab.room.queueChanged.emit([])
        lab.room._source_owner_id = lab.room.peer_id
        lab.room._source_item_id = ""
        requested = lab.url("a1" if source_url == "matching-upload" else "b2")
        lab.watch._on_open_requested(requested, "Legacy source")
        lab.turns()
        assert publisher._accepted is None, "legacy SOURCE without identity invented a commit ACK"
        assert not entered.is_set() and source.is_file()
        assert not opened and not network
        lab.wait(lambda: len(lab.requests) >= 2)
        complete(lab.requests[-1][-1], 409, {"code": protocol.UPLOAD_BUSY,
                                            "error": "Final hash still running"})
        assert lab.queue.stage == "Проверка целостности"
        lab.wait(lambda: len(lab.requests) >= 3)
        complete(lab.requests[-1][-1], payload={"url": lab.url("a1"), "title": "a1",
                                               "size": publisher._upload_size})
        lab.wait(entered.is_set)
        assert not opened and not network
        release.set()
        lab.wait(lab.epilogue_entered.is_set)
        lab.epilogue_release.set()
        lab.settle()
        if source_url == "matching-upload":
            lab.wait(lambda: bool(opened))
            assert len(opened) == 1 and not network
            assert Path(opened[0]).read_bytes() == b"a1 prepared accepted bytes"
        else:
            lab.wait(lambda: bool(network))
            assert network == [requested] and not opened
        assert len(lab.published) == 1
        assert lab.watch._deferred_upload_source is None
    finally:
        lab.cleanup()
    assert not lab.violations
