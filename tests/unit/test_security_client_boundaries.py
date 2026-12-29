"""Room privacy, the Qt transport policy and extracted Linux component hashes."""

from __future__ import annotations

import json
import logging
import os
import subprocess
import threading
import time
import zipfile
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest
from PySide6.QtCore import QUrl
from PySide6.QtNetwork import QNetworkRequest
from PySide6.QtQml import QQmlEngine

from tests.unit.isolated_child import run_isolated_child
from tests.unit.test_linux_fetch_components import FFMPEG_ARCHIVE, Network, ffmpeg_item
from tests.unit.test_security_boundaries import load_security_source


@pytest.fixture
def security_privacy(request, tmp_path, monkeypatch):
    modules = {}
    for name, relative in (
        ("logging", "utils/logging.py"), ("diagnostics", "services/diagnostics.py"),
        ("export", "services/diagnostic_export.py"), ("room", "watch/room_client.py"),
    ):
        modules[name] = load_security_source(
            request, tmp_path, monkeypatch, f"src/mediadl/{relative}",
            f"mediadl.security_test_{name}",
        )
    for name in ("diagnostics", "export"):
        monkeypatch.setattr(modules[name], "sanitize", modules["logging"].sanitize)
    return modules


def test_private_room_join_does_not_emit_bearer_code(security_privacy, qtbot, caplog):
    module = security_privacy["room"]
    client = module.RoomClient()
    try:
        client._membership.phase = module._MembershipPhase.ENTERING
        client._membership.request = module._RoomRequest(module.protocol.JOIN_ROOM, "ACD-34F")
        with caplog.at_level(logging.INFO):
            client._handle_room(module.protocol.message(
                module.protocol.ROOM, code="ACD-34F", host="a1b2c3d4", private=True,
                members=[], queue=[], queue_revision=1, source={},
            ))
        assert client.room_code == "ACD-34F", "positive control never entered its private room"
        assert "ACD-34F" not in "\n".join(record.getMessage() for record in caplog.records)
    finally:
        client.close()
        client.deleteLater()


def test_old_room_a_tail_is_cleaned_in_server_b_packet_post_text_and_zip(
    security_privacy, tmp_path, monkeypatch,
):
    modules = security_privacy
    diagnostics = modules["diagnostics"]
    logs = tmp_path / "logs"
    logs.mkdir()
    old = "В комнате ACD-34F, участников 2\nplayback marker\nhttps://server-a.example/watch/ws\n"
    (logs / "mda.log").write_text(old, encoding="utf-8")
    monkeypatch.setattr(diagnostics.paths, "logs_dir", lambda: logs)
    destination = diagnostics.Destination(
        server_id="B", url="wss://server-b.example/watch/ws", fingerprint="sha256:" + "b" * 64,
        token="test-token-b", consent=True, connected=True,
    )
    outbox = diagnostics.DiagnosticOutbox(tmp_path / "pending")
    assert outbox.enqueue(destination, "room_code=ACD-34F", "room: ACD-34F")
    pending = outbox.pending(destination)
    assert len(pending) == 1
    packet = pending[0][1]
    assert "ACD-34F" not in json.dumps(packet, ensure_ascii=False)
    assert "playback marker" in packet["log_tail"] and "server-a.example" in packet["log_tail"]
    posted = []
    sender = diagnostics.DiagnosticSender(outbox, post=lambda *args: posted.append(args[3]) or args[3]["id"])
    assert sender.flush(destination) == 1
    assert len(posted) == 1 and "ACD-34F" not in json.dumps(posted)
    text = tmp_path / "export.txt"
    transport = json.dumps({"id": packet["id"], "mtime": 1, "report": packet})
    modules["export"].write_export(text, old, transport, "", 5 * 1024 * 1024)
    assert "ACD-34F" not in text.read_text(encoding="utf-8")
    with zipfile.ZipFile(text.with_suffix(".zip")) as archive:
        for name in archive.namelist():
            assert "ACD-34F" not in archive.read(name).decode("utf-8")


def test_cut_off_legacy_log_prefix_cannot_expose_a_room_code(security_privacy, tmp_path, monkeypatch):
    diagnostics = security_privacy["diagnostics"]
    tail = "ACD-34F, участников 2\n"
    # The bounded seek lands exactly after the old identifying prefix.
    content = "В комнате " + tail + "x" * (40 * 1024 - len(tail.encode()))
    (tmp_path / "mda.log").write_bytes(content.encode("utf-8"))
    monkeypatch.setattr(diagnostics.paths, "logs_dir", lambda: tmp_path)
    assert "ACD-34F" not in diagnostics._log_tail()


@pytest.mark.parametrize("legacy_tail", [
    "В комнате ACD-34F, участников 2\nlegacy useful marker",
    *[
        f"MDA-SNAPSHOT v1\n[{name}]\nACD-34F, участников 2\nlegacy useful marker"
        for name in ("mda.log", "player.log", "launch.log", "crash.log")
    ],
    "MDA-SNAPSHOT v1\r\n[mda.log]\r\nACD-34F, участников 2\r\nlegacy useful marker",
    "MDA-SNAPSHOT v1\n[mda.log]\nACD-34F, участников 2\nlegacy useful marker\n"
    "[player.log]\nACD-34F, участников 2\nplayer useful marker\n"
    "[launch.log]\nACD-34F, участников 2\nlaunch useful marker\n"
    "[crash.log]\nACD-34F, участников 2",
])
def test_persisted_legacy_packet_is_cleaned_retried_stably_and_removed_by_original_path(security_privacy, tmp_path, legacy_tail, monkeypatch):
    diagnostics = security_privacy["diagnostics"]
    destination = diagnostics.Destination(
        server_id="B", url="wss://server-b.example/watch/ws", fingerprint="sha256:" + "b" * 64,
        token="fixture-token", consent=True, connected=True,
    )
    old_id = "a" * 32
    payload = {
        "id": old_id, "protocol": diagnostics.protocol.PROTOCOL_VERSION,
        "app_version": "1.32.1", "build": "136", "platform": "fixture",
        "error": "room_code=ACD-34F", "traceback": "room: ACD-34F",
        "log_tail": legacy_tail, "actions": [],
    }
    outbox = diagnostics.DiagnosticOutbox(tmp_path / "pending")
    outbox.root.mkdir(mode=0o700)
    old_path = outbox.root / f"{old_id}.json"
    raw = json.dumps({"server_id": destination.server_id, "url": destination.url,
                      "fingerprint": destination.fingerprint, "payload": payload}).encode()
    old_path.write_bytes(raw)  # A real old on-disk packet, bypassing the new enqueue path.
    path, cleaned = outbox.pending(destination)[0]
    assert path == old_path
    assert "ACD-34F" not in json.dumps(cleaned, ensure_ascii=False)
    assert "legacy useful marker" in cleaned["log_tail"]
    assert set(cleaned) == set(payload), "local privacy metadata leaked into the wire payload"
    assert cleaned["id"] != old_id and len(cleaned["id"]) == 32
    assert outbox.pending(destination)[0] == (old_path, cleaned)
    assert old_path.read_bytes() == raw, "reading the queue rewrote durable local data before ACK"
    accepted = {old_id: payload}
    posted = []

    def post(_url, _fingerprint, _token, packet, _cancelled):
        assert "ACD-34F" not in json.dumps(packet, ensure_ascii=False)
        assert packet["id"] not in accepted or accepted[packet["id"]] == packet
        accepted[packet["id"]] = dict(packet)
        posted.append(dict(packet))
        return old_id if len(posted) == 1 else packet["id"]

    sender = diagnostics.DiagnosticSender(outbox, post=post)
    assert sender.flush(destination) == 0
    assert old_path.exists(), "a late ACK for the old body removed the new body"
    assert sender.flush(destination) == 1
    assert posted == [cleaned, cleaned]
    assert set(accepted) == {old_id, cleaned["id"]}
    assert not old_path.exists() and outbox.pending(destination) == []
    ordinary_id = "b" * 32
    monkeypatch.setattr(diagnostics, "_log_tail", lambda: "MDA-SNAPSHOT v1\n[mda.log]\nfresh first useful event\nfresh second useful event")
    assert outbox.enqueue(destination, "ordinary clean event", report_id=ordinary_id) == ordinary_id
    ordinary = outbox.pending(destination)[0][1]
    assert ordinary["id"] == ordinary_id
    assert "fresh first useful event" in ordinary["log_tail"]
    assert "fresh second useful event" in ordinary["log_tail"]
    assert "privacy_version" not in ordinary


def test_room_redaction_bounds_long_padding_and_preserves_code_masks(request, tmp_path, security_privacy):
    if os.environ.get("MDA_ROOM_REDACTION_CHILD") != "1":
        env = dict(os.environ, MDA_ROOM_REDACTION_CHILD="1")
        revision = request.config.getoption("--security-baseline-revision")
        args = ["--security-baseline-revision", revision] if revision else []
        # Importing Qt and collecting pytest are outside the measured sanitize
        # budget below; allow the child to start on a loaded Docker host.
        run_isolated_child(__file__, request.node.name, tmp_path, timeout=30, env=env,
                           pytest_args=args, cwd=Path(__file__).resolve().parents[2])
        return
    sanitize = security_privacy["logging"].sanitize
    padded = "room" + " " * (60 * 1024) + "?"
    started = time.perf_counter()
    assert sanitize(padded) == padded
    assert time.perf_counter() - started < 0.12
    for value in ('{"room_code": "ACD-34F"}', "В комнате ACD-34F", "room = ACD34F"):
        cleaned = sanitize(value)
        assert "ACD-34F" not in cleaned and "ACD34F" not in cleaned


@pytest.fixture
def http_fixture():
    seen = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            seen.append((self.command, self.path))
            if self.path == "/redirect":
                self.send_response(302)
                self.send_header("Location", "/accepted")
            else:
                self.send_response(200)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def do_POST(self):
            self.rfile.read(int(self.headers.get("Content-Length", 0)))
            self.do_GET()

        do_PATCH = do_POST
        do_DELETE = do_GET
        do_HEAD = do_GET

        def log_message(self, *_args):
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    worker = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
    worker.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}", seen
    finally:
        server.shutdown()
        server.server_close()
        worker.join(2)
        assert not worker.is_alive()


def test_all_upload_verbs_and_redirects_disable_http2(request, tmp_path, monkeypatch, qtbot, http_fixture):
    module = load_security_source(
        request, tmp_path, monkeypatch, "src/mediadl/watch/personal_video.py",
        "mediadl.watch.security_personal_video",
    )
    publisher = module.PersonalVideoPublisher(None, None)
    replies = []
    base, seen = http_fixture
    try:
        for verb, path in ((b"GET", "/redirect"), (b"HEAD", "/status"), (b"POST", "/start"),
                           (b"PATCH", "/piece"), (b"DELETE", "/cancel")):
            req = QNetworkRequest(QUrl(base + path))
            reply = publisher._manager.sendCustomRequest(req, verb, b"" if verb == b"PATCH" else b"x")
            replies.append(reply)
            qtbot.waitUntil(reply.isFinished, timeout=3000)
            assert reply.request().attribute(QNetworkRequest.Attribute.Http2AllowedAttribute) is False
            assert reply.error() == reply.NetworkError.NoError
        assert ("GET", "/accepted") in seen
        assert {method for method, _path in seen} >= {"GET", "HEAD", "POST", "PATCH", "DELETE"}
    finally:
        for reply in replies:
            reply.abort()
            reply.deleteLater()
        publisher.begin_shutdown()
        qtbot.waitUntil(lambda: publisher.drained, timeout=3000)
        publisher.deleteLater()


def test_qml_network_factory_uses_the_same_http_policy(request, qtbot, http_fixture):
    revision = request.config.getoption("--security-baseline-revision")
    if revision:
        # Baseline QQmlEngine's real network manager has no mitigation factory.
        def configure(_engine):
            pass
    else:
        from mediadl.services.qt_network import configure_qml_engine
        configure = configure_qml_engine
    engine = QQmlEngine()
    reply = None
    try:
        configure(engine)
        reply = engine.networkAccessManager().get(QNetworkRequest(QUrl(http_fixture[0] + "/qml-image")))
        qtbot.waitUntil(reply.isFinished, timeout=3000)
        assert reply.request().attribute(QNetworkRequest.Attribute.Http2AllowedAttribute) is False
        assert reply.error() == reply.NetworkError.NoError
    finally:
        if reply is not None:
            reply.abort()
            reply.deleteLater()
        engine.deleteLater()


def test_linux_cache_rejects_mutation_with_unchanged_version(request, tmp_path, monkeypatch):
    fetch = load_security_source(
        request, tmp_path, monkeypatch, "linux/fetch_components.py", "security_linux_fetch",
    )
    vendor = tmp_path / "vendor"
    vendor.mkdir()
    item = ffmpeg_item()
    network = Network(monkeypatch, {item["url"]: FFMPEG_ARCHIVE})
    assert fetch.install(item, vendor)
    fetch.remember(item, vendor)
    assert fetch.is_ready(item, vendor), "fresh verified archive failed its cache control"
    asked = list(network.asked)
    assert fetch.is_ready(item, vendor) and network.asked == asked
    target = vendor / item["files"][0]["target"]
    original = target.read_bytes()
    target.write_bytes(bytes([original[0] ^ 1]) + original[1:])
    assert not fetch.is_ready(item, vendor), "same-size corrupted binary passed the version stamp"


def test_linux_packaging_refuses_corrupt_cached_binary_before_analysis(request, tmp_path, monkeypatch):
    repository = Path(__file__).resolve().parents[2]
    revision = request.config.getoption("--security-baseline-revision")
    relative = "linux/build/mda_linux.spec"
    source = subprocess.run(
        ["git", "show", f"{revision}:{relative}"], cwd=repository,
        capture_output=True, check=True, text=True, encoding="utf-8",
    ).stdout if revision else (repository / relative).read_text(encoding="utf-8")
    fetch = load_security_source(request, tmp_path, monkeypatch, "linux/fetch_components.py", "security_linux_build_fetch")
    root = tmp_path / "build"
    (root / "linux/build").mkdir(parents=True)
    (root / "linux/builds").mkdir()
    (root / "linux/builds/MDA.zip").write_bytes(b"fixture plugin")
    (root / "packaging").mkdir()
    (root / "packaging/mda.spec").write_text("datas=[]\nhiddenimports=[]\nexcludes=[]\n")
    (root / "scripts").mkdir()
    (root / "scripts/vendor_integrity.py").write_bytes((repository / "scripts/vendor_integrity.py").read_bytes())
    vendor = root / "vendor-linux"
    vendor.mkdir()
    item = ffmpeg_item()
    (root / "packaging/components.json").write_text(json.dumps({"linux": [item]}))
    Network(monkeypatch, {item["url"]: FFMPEG_ARCHIVE})
    assert fetch.install(item, vendor)
    fetch.remember(item, vendor)
    library = root / "libmpv.so.2"
    library.write_bytes(b"fixture library")
    monkeypatch.setenv("MDA_LIBMPV", str(library))
    # The packaging guard is a required artifact even before Analysis. This
    # fixture stops at Analysis, so it supplies its own file without running it.
    guard = root / "mda-media-probe"
    guard.write_bytes(b"fixture media guard")
    monkeypatch.setenv("MDA_MEDIA_PROBE", str(guard))

    class ReachedAnalysisError(Exception):
        pass

    def analysis(*_args, **_kwargs):
        raise ReachedAnalysisError

    def run_spec():
        scope = {"SPECPATH": str(root / "linux/build"), "Analysis": analysis, "__file__": str(root / relative)}
        exec(compile(source, str(repository / relative), "exec"), scope)

    with pytest.raises(ReachedAnalysisError):
        run_spec()
    target = vendor / item["files"][0]["target"]
    original = target.read_bytes()
    target.write_bytes(bytes([original[0] ^ 1]) + original[1:])
    with pytest.raises(SystemExit):
        run_spec()
