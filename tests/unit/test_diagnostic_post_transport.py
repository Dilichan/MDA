"""Actual pinned TLS POST cancellation, total budget and owner/priority rules.

The same existing Reporter/Sender entry points run on immutable eaeaf03 and
the fix. No new stopped/timeout keyword is passed to the baseline API.
All socket peers, timers and native threads belong to one runner profile.
"""

from __future__ import annotations

import contextlib
import http.server
import json
import logging
import socket
import ssl
import threading
import time
from dataclasses import replace
from types import SimpleNamespace

import pytest
from PySide6.QtCore import QTimer

from mediadl.downloader.exceptions import DownloadError, ErrorCode
from mediadl.services import diagnostics
from mediadl.watch import pinned_http
from tests.unit.test_pinned_http import certificate  # noqa: F401

BUDGET = 0.45
DRAIN_MS = 1200
TOKEN = "private-post-token-never-log"
BODY_SECRET = "private-server-response-never-log"
QUERY_SECRET = "private-query-never-log"


class _Peer:
    def __init__(self, certificate_files, *, mode="success", status=201):
        certificate_file, key_file, self.fingerprint = certificate_files
        self.mode, self.status = mode, status
        self.release = threading.Event()
        self.held = threading.Event()
        self.client_gone = threading.Event()
        self.finished = threading.Event()
        self.requests, self.lines, self.sockets, self.workers = [], [], [], []
        peer = self

        class Handler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def setup(self):
                super().setup()
                peer.sockets.append(self.connection)
                peer.workers.append(threading.current_thread())
                self.connection.settimeout(3)

            def handle_one_request(self):
                self.raw_requestline = self.rfile.readline(65537)
                if not self.raw_requestline:
                    peer.client_gone.set()
                    self.close_connection = True
                    return
                peer.lines.append(self.raw_requestline)
                if not self.parse_request():
                    return
                self.respond()

            def _wait(self):
                self.connection.settimeout(0.04)
                while not peer.release.is_set():
                    try:
                        if not self.connection.recv(1):
                            peer.client_gone.set()
                            return False
                    except TimeoutError:
                        continue
                    except OSError:
                        peer.client_gone.set()
                        return False
                return True

            def _trickle(self, data):
                for index, value in enumerate(data):
                    if peer.release.is_set():
                        self.wfile.write(data[index:])
                        self.wfile.flush()
                        return
                    self.wfile.write(bytes([value]))
                    self.wfile.flush()
                    peer.held.set()
                    peer.release.wait(0.04)

            def respond(self):
                self.close_connection = True
                try:
                    raw = self.rfile.read(int(self.headers.get("Content-Length", "0")))
                    payload = json.loads(raw) if raw else {}
                    peer.requests.append({
                        "method": self.command, "path": self.path,
                        "authorization": self.headers.get("Authorization"),
                        "content_type": self.headers.get("Content-Type"),
                        "payload": payload,
                    })
                    body = json.dumps({"id": payload.get("id"), "detail": BODY_SECRET}).encode()
                    location = f"Location: {peer.url}/redirect-capture?{QUERY_SECRET}\r\n" if peer.mode == "redirect" else ""
                    status = 302 if peer.mode == "redirect" else peer.status
                    headers = (f"HTTP/1.1 {status} Reply\r\nContent-Length: {len(body)}\r\n"
                               f"Connection: close\r\n{location}\r\n").encode()
                    if peer.mode == "hold_headers":
                        peer.held.set()
                        if not self._wait():
                            return
                    if peer.mode == "slow_headers":
                        self._trickle(headers)
                    else:
                        self.wfile.write(headers)
                        self.wfile.flush()
                    if peer.mode in {"hold_ack", "refusal_body"}:
                        self.wfile.write(body[:1])
                        self.wfile.flush()
                        peer.held.set()
                        if not self._wait():
                            return
                        self.wfile.write(body[1:])
                    elif peer.mode == "slow_ack":
                        self._trickle(body)
                    else:
                        self.wfile.write(body)
                    self.wfile.flush()
                except (OSError, ValueError):
                    peer.client_gone.set()

            def finish(self):
                try:
                    super().finish()
                finally:
                    peer.finished.set()

            def log_message(self, *_args):
                pass

        class Server(http.server.ThreadingHTTPServer):
            def get_request(self):
                try:
                    return super().get_request()
                except OSError:
                    # TLS1.3 may observe pin rejection during accept's
                    # handshake, before an HTTP handler can be created.
                    peer.client_gone.set()
                    peer.finished.set()
                    raise

        self.server = Server(("127.0.0.1", 0), Handler)
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(certificate_file, key_file)
        self.server.socket = context.wrap_socket(self.server.socket, server_side=True)
        self.url = f"https://127.0.0.1:{self.server.server_address[1]}"
        self.address = self.url.replace("https://", "wss://") + f"/watch/ws?secret={QUERY_SECRET}"
        self.thread = threading.Thread(target=lambda: self.server.serve_forever(poll_interval=0.02),
                                       name="diagnostic-test-tls")
        self.thread.start()

    def unblock(self):
        self.release.set()
        for connection in self.sockets:
            with contextlib.suppress(OSError):
                connection.shutdown(socket.SHUT_RDWR)
            connection.close()

    def close(self):
        self.unblock()
        self.server.shutdown()
        self.thread.join(2)
        assert not self.thread.is_alive(), "owned TLS accept loop survived cleanup"
        for worker in self.workers:
            worker.join(2)
            assert not worker.is_alive(), "owned TLS response survived cleanup"
        self.server.server_close()


@pytest.fixture
def scene(certificate, tmp_path, monkeypatch, qtbot):  # noqa: F811
    peers, reporters, direct_threads, releases = [], [], [], []
    ticks, delivered = [], []
    timer = QTimer()
    timer.setInterval(5)
    timer.timeout.connect(lambda: ticks.append(time.monotonic()))
    timer.start()
    logs = tmp_path / "logs"
    logs.mkdir()
    monkeypatch.setattr(diagnostics.paths, "logs_dir", lambda: logs)
    monkeypatch.setattr(diagnostics, "_log_tail", lambda: "runner-owned context")

    def peer(**kwargs):
        item = _Peer(certificate, **kwargs)
        peers.append(item)
        return item

    def reporter(target, *, count=1):
        destination = diagnostics.Destination(
            "server-a", target.address, target.fingerprint, TOKEN,
            consent=True, connected=True,
        )
        box = diagnostics.DiagnosticOutbox(tmp_path / f"outbox-{len(reporters)}")
        sender = diagnostics.DiagnosticSender(box, post=pinned_http.post_diagnostics)
        binding = [destination]
        owner = diagnostics.DiagnosticReporter(lambda: binding[0], box, sender)
        owner.set_delivery_callback(delivered.append)
        reporters.append(owner)
        ids = [box.enqueue(destination, f"owned error {number}") for number in range(count)]
        assert all(ids)
        return owner, box, sender, binding, destination, ids

    def direct(action):
        done, answer = threading.Event(), []

        def work():
            try:
                answer.append(action())
            except BaseException as error:
                answer.append(error)
            finally:
                done.set()

        worker = threading.Thread(target=work, name="diagnostic-test-direct")
        direct_threads.append(worker)
        worker.start()
        return done, answer

    def beat():
        before = len(ticks)
        qtbot.waitUntil(lambda: len(ticks) >= before + 4, timeout=600)

    def sending_done(owner):
        with owner._lock:
            workers = tuple(owner._threads)
        return not owner._busy and all(not t.is_alive() for t in workers if t.name == "mda-diagnostics")

    yield SimpleNamespace(peer=peer, reporter=reporter, direct=direct, ticks=ticks,
                          delivered=delivered, beat=beat, done=sending_done,
                          releases=releases, qtbot=qtbot)
    for release in releases:
        release.set()
    for owner in reporters:
        owner.begin_shutdown()
    for item in peers:
        item.unblock()
    for owner in reporters:
        owner.close()
        for worker in tuple(owner._threads):
            worker.join(3)
            assert not worker.is_alive(), "diagnostic owner survived cleanup"
    for worker in direct_threads:
        worker.join(3)
        assert not worker.is_alive(), "direct POST survived cleanup"
    for item in peers:
        item.close()
    timer.stop()
    timer.deleteLater()


def _pending(box, destination):
    return [payload["id"] for _path, payload in box.pending(destination)]


def _settled(scene, owner, reason):
    try:
        scene.qtbot.waitUntil(lambda: scene.done(owner), timeout=DRAIN_MS)
    except Exception as error:
        raise AssertionError(reason) from error


@pytest.mark.parametrize("phase", ["hold_headers", "hold_ack"])
@pytest.mark.parametrize("action", ["quit", "revoke", "rebind"])
def test_owner_change_interrupts_real_tls_before_ack_without_losing_unconfirmed_id(
    scene, monkeypatch, phase, action,
):
    peer = scene.peer(mode=phase)
    owner, box, sender, binding, destination, ids = scene.reporter(peer)
    path = box.root / f"{ids[0]}.json"
    original = path.read_bytes()
    purge_entered, purge_release = threading.Event(), threading.Event()
    scene.releases.append(purge_release)
    discard = box.discard

    def held_discard(server_id):
        purge_entered.set()
        assert purge_release.wait(4), "explicit purge was not released"
        discard(server_id)

    if action == "revoke":
        monkeypatch.setattr(box, "discard", held_discard)
    owner.update(destination)
    scene.qtbot.waitUntil(peer.held.is_set, timeout=1500)
    assert peer.requests[0]["payload"]["id"] == ids[0]
    began = time.monotonic()
    if action == "quit":
        owner.begin_shutdown()
    elif action == "revoke":
        owner.revoke(destination.server_id)
    else:
        binding[0] = replace(destination, server_id="server-b")
        owner.update(binding[0])
    assert time.monotonic() - began < 0.25, "owner change blocked the GUI"
    scene.beat()
    _settled(scene, owner, f"{action} left the real TLS {phase} transport physically active")
    scene.qtbot.waitUntil(peer.client_gone.is_set, timeout=DRAIN_MS)
    assert path.read_bytes() == original and _pending(box, destination) == ids
    assert scene.delivered == []
    assert sender._retry_until == 0.0, "revoked owner accrued a network retry penalty"
    if action == "quit":
        assert owner.drained
    if action == "revoke":
        assert purge_entered.is_set()
        purge_release.set()
        scene.qtbot.waitUntil(lambda: not path.exists(), timeout=1500)


@pytest.mark.parametrize("phase", ["slow_headers", "slow_ack"])
def test_one_total_post_budget_expires_despite_continuous_tls_progress(scene, monkeypatch, phase):
    # The old connection default captured TIMEOUT_SEC at definition. Give
    # both implementations the same existing 0.45s policy budget, while
    # retaining real TLS, pin checking, HTTP parsing and actual socket I/O.
    native_connect = pinned_http._connect
    monkeypatch.setattr(pinned_http, "TIMEOUT_SEC", BUDGET)
    monkeypatch.setattr(pinned_http, "_connect",
                        lambda url, pin: native_connect(url, pin, timeout=BUDGET))
    peer = scene.peer(mode=phase)
    owner, box, _sender, _binding, destination, ids = scene.reporter(peer)
    owner.update(destination)
    scene.qtbot.waitUntil(peer.held.is_set, timeout=1500)
    scene.beat()
    _settled(scene, owner, "POST exceeded its total budget while peer kept progressing below the I/O timeout")
    scene.qtbot.waitUntil(peer.client_gone.is_set, timeout=DRAIN_MS)
    assert _pending(box, destination) == ids and scene.delivered == []


@pytest.mark.parametrize("status", [401, 507, 429])
def test_http_refusal_status_does_not_wait_for_the_servers_held_body(scene, status):
    peer = scene.peer(mode="refusal_body", status=status)
    done, answer = scene.direct(lambda: pinned_http.post_diagnostics(
        peer.address, peer.fingerprint, TOKEN, {"id": "refused-report"},
    ))
    scene.qtbot.waitUntil(peer.held.is_set, timeout=1500)
    scene.beat()
    assert done.wait(0.2), "POST waited for an untrusted error body after HTTP refusal headers"
    assert len(answer) == 1 and isinstance(answer[0], pinned_http.DiagnosticHTTPError)
    assert answer[0].status == status
    assert TOKEN not in str(answer[0]) and BODY_SECRET not in str(answer[0])


@pytest.mark.parametrize("phase", ["hold_headers", "hold_ack"])
def test_priority_change_accepts_current_ack_and_defers_only_the_next_packet(scene, phase):
    peer = scene.peer(mode=phase)
    owner, box, _sender, _binding, destination, ids = scene.reporter(peer, count=2)
    busy = [False]
    owner.set_send_allowed(lambda: not busy[0])
    owner.update(destination)
    scene.qtbot.waitUntil(peer.held.is_set, timeout=1500)
    busy[0] = True
    scene.beat()
    assert not peer.client_gone.is_set(), "traffic priority cancelled an admitted POST"
    peer.release.set()
    _settled(scene, owner, "a correct current ACK was not accepted after priority changed")
    assert scene.delivered == ids[:1] and _pending(box, destination) == ids[1:]
    assert [r["payload"]["id"] for r in peer.requests] == ids[:1]


@pytest.mark.parametrize("status,delay", [(401, 900), (507, 1800), (429, 300)])
def test_real_http_status_defers_retry_and_preserves_packet_identity(scene, monkeypatch, caplog, status, delay):
    clock = [10000.0]
    monkeypatch.setattr(diagnostics, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    caplog.set_level(logging.WARNING)
    peer = scene.peer(status=status)
    _owner, box, sender, _binding, destination, ids = scene.reporter(peer)
    assert sender.flush(destination, on_delivered=scene.delivered.append) == 0
    assert sender._retry_reason == f"HTTP {status}"
    assert _pending(box, destination) == ids
    clock[0] += delay - 0.01
    assert sender.flush(destination) == 0 and len(peer.requests) == 1
    peer.status = 201
    clock[0] += 0.01
    assert sender.flush(destination, on_delivered=scene.delivered.append) == 1
    assert [r["payload"]["id"] for r in peer.requests] == ids * 2
    assert _pending(box, destination) == [] and scene.delivered == ids
    assert all(secret not in caplog.text for secret in (TOKEN, BODY_SECRET, QUERY_SECRET))


def test_fresh_token_after_401_retries_same_id_before_auth_backoff(scene):
    peer = scene.peer(status=401)
    _owner, box, sender, _binding, destination, ids = scene.reporter(peer)
    assert sender.flush(destination) == 0
    peer.status = 201
    renewed = replace(destination, token="renewed-private-token")
    assert sender.flush(renewed, on_delivered=scene.delivered.append) == 1
    assert _pending(box, destination) == [] and scene.delivered == ids
    assert [r["payload"]["id"] for r in peer.requests] == ids * 2
    assert peer.requests[-1]["authorization"] == "Bearer renewed-private-token"


def test_pinned_delivery_uses_post_and_strips_query_without_using_proxy(scene, monkeypatch):
    for name in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy"):
        monkeypatch.setenv(name, "http://127.0.0.1:9")
    for name in ("NO_PROXY", "no_proxy"):
        monkeypatch.setenv(name, "")
    peer = scene.peer()
    owner, box, _sender, _binding, destination, ids = scene.reporter(peer)
    owner.update(destination)
    _settled(scene, owner, "normal pinned TLS delivery did not finish")
    assert scene.delivered == ids and _pending(box, destination) == []
    assert len(peer.requests) == 1
    request = peer.requests[0]
    assert (request["method"], request["path"], request["content_type"]) == (
        "POST", "/watch/diagnostics", "application/json",
    )
    assert request["authorization"] == f"Bearer {TOKEN}"
    assert request["payload"]["id"] == ids[0]


def test_wrong_pin_closes_tls_before_any_http_or_authorization_bytes(scene):
    peer = scene.peer()
    with pytest.raises(DownloadError) as caught:
        pinned_http.post_diagnostics(peer.address, "sha256:" + "ab" * 32, TOKEN, {"id": "pin-report"})
    assert caught.value.code is ErrorCode.SERVER_CERTIFICATE
    scene.qtbot.waitUntil(peer.finished.is_set, timeout=1500)
    assert peer.lines == [] and peer.requests == []


def test_redirect_is_a_status_refusal_without_a_second_request_or_secrets(scene, caplog):
    caplog.set_level(logging.WARNING)
    peer = scene.peer(mode="redirect")
    with pytest.raises(pinned_http.DiagnosticHTTPError) as caught:
        pinned_http.post_diagnostics(peer.address, peer.fingerprint, TOKEN, {"id": "redirect-report"})
    assert caught.value.status == 302 and len(peer.requests) == 1
    assert all(secret not in caplog.text + str(caught.value) for secret in (TOKEN, BODY_SECRET, QUERY_SECRET))
