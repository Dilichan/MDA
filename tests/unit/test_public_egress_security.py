"""Room-owned URLs may reach public peers, never a viewer's local services.

HTTP targets are real runner-owned loopback servers. A controlled numeric
socket adapter represents a public server without contacting the Internet.
Only the external downloader boundary is replaced in FetchTask scenarios;
its actual argv selects direct HTTP or the real authenticated SOCKS gateway.
"""

from __future__ import annotations

import contextlib
import http.client
import importlib
import importlib.util
import json
import socket
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import unquote, urlsplit

import pytest

from mediadl.downloader import ytdlp_cli
from mediadl.watch import local_copy, protocol

PUBLIC_IP = "8.8.8.8"
PUBLIC_HOST = "cdn.public.example"
PRIVATE_HOST = "service.public.example"


@pytest.fixture
def copy_module(request, tmp_path, monkeypatch):
    revision = request.config.getoption("--egress-baseline-revision")
    if not revision:
        return local_copy
    old = subprocess.run(
        ["git", "show", f"{revision}:src/mediadl/watch/local_copy.py"],
        cwd=Path(__file__).resolve().parents[2], check=True, capture_output=True,
    ).stdout
    path = tmp_path / "baseline_local_copy.py"
    path.write_bytes(old)
    name = "mediadl.watch.egress_baseline_local_copy"
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, name, module)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def egress_module():
    return importlib.import_module("mediadl.watch.public_egress")


@pytest.fixture
def http_target():
    requests = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            requests.append(self.path)
            if self.path == "/redirect":
                self.send_response(302)
                self.send_header("Location", f"http://{PRIVATE_HOST}:{self.server.server_port}/private")
                self.send_header("Content-Length", "0")
                self.end_headers()
            else:
                body = b"runner-owned media bytes"
                self.send_response(200)
                self.send_header("Content-Type", "video/mp4")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        def log_message(self, _format, *_args):
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    server.timeout = 0.2
    worker = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    worker.start()
    try:
        yield SimpleNamespace(port=server.server_port, requests=requests)
    finally:
        server.shutdown()
        server.server_close()
        worker.join(1)
        assert not worker.is_alive(), "test HTTP server outlived its scenario"


@pytest.fixture
def controlled_network(monkeypatch, http_target):
    original_resolve = socket.getaddrinfo
    original_connect = socket.socket.connect
    original_connect_ex = socket.socket.connect_ex
    network = SimpleNamespace(
        answers={PUBLIC_HOST: [PUBLIC_IP], PRIVATE_HOST: ["127.0.0.1"]},
        resolutions=[], resolution_hints=[], public_dials=[],
    )

    def resolve(host, port, *args, **kwargs):
        if host in network.answers:
            network.resolutions.append(host)
            network.resolution_hints.append(args)
            return [
                row
                for address in network.answers[host]
                for row in original_resolve(
                    address, port, socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP,
                )
            ]
        return original_resolve(host, port, *args, **kwargs)

    def translated(address):
        if address[0] == PUBLIC_IP:
            network.public_dials.append(address)
            return ("127.0.0.1", http_target.port)
        return address

    def connect(sock, address):
        return original_connect(sock, translated(address))

    def connect_ex(sock, address):
        return original_connect_ex(sock, translated(address))

    monkeypatch.setattr(socket, "getaddrinfo", resolve)
    monkeypatch.setattr(socket.socket, "connect", connect)
    monkeypatch.setattr(socket.socket, "connect_ex", connect_ex)
    return network


def read_exact(sock, length):
    chunks = bytearray()
    while len(chunks) < length:
        piece = sock.recv(length - len(chunks))
        if not piece:
            raise OSError("gateway closed handshake")
        chunks.extend(piece)
    return bytes(chunks)


def socks_tunnel(proxy_url, host, port, *, password=None, timeout=2, submitted=None):
    proxy = urlsplit(proxy_url)
    sock = socket.create_connection((proxy.hostname, proxy.port), timeout=timeout)
    try:
        sock.sendall(b"\x05\x01\x02")
        if read_exact(sock, 2) != b"\x05\x02":
            raise OSError("gateway did not require credentials")
        username = unquote(proxy.username or "").encode()
        secret = (unquote(proxy.password or "") if password is None else password).encode()
        sock.sendall(b"\x01" + bytes([len(username)]) + username + bytes([len(secret)]) + secret)
        if read_exact(sock, 2) != b"\x01\x00":
            raise OSError("gateway refused authentication")
        hostname = host.encode("idna")
        sock.sendall(b"\x05\x01\x00\x03" + bytes([len(hostname)]) + hostname + port.to_bytes(2, "big"))
        if submitted is not None:
            submitted.set()
        reply = read_exact(sock, 4)
        if reply[1] != 0:
            raise OSError("gateway refused destination")
        size = {1: 4, 4: 16}.get(reply[3])
        if size is None:
            size = read_exact(sock, 1)[0]
        read_exact(sock, size + 2)
        return sock
    except BaseException:
        sock.close()
        raise


def fetch_http(url, proxy_url="", *, redirects=3):
    address = urlsplit(url)
    connection = http.client.HTTPConnection(address.hostname, address.port, timeout=2)
    try:
        if proxy_url:
            connection.sock = socks_tunnel(proxy_url, address.hostname, address.port or 80)
        connection.request("GET", address.path or "/")
        reply = connection.getresponse()
        body = reply.read()
        if reply.status in {301, 302, 303, 307, 308}:
            if not redirects:
                raise OSError("redirect limit")
            return fetch_http(reply.getheader("Location"), proxy_url, redirects=redirects - 1)
        return body
    finally:
        connection.close()


def drive_fetch(module, url, settings, tmp_path, monkeypatch):
    target = tmp_path / "copy"
    signals = module._FetchSignals()
    seen = SimpleNamespace(ready=[], failed=[], arguments=[], environments=[], finished=[])
    signals.ready.connect(lambda *args: seen.ready.append(args))
    signals.failed.connect(seen.failed.append)
    signals.finished.connect(lambda: seen.finished.append(True))

    def download(arguments, **kwargs):
        arguments = list(arguments)
        seen.arguments.append(arguments)
        seen.environments.append(kwargs.get("env"))
        proxies = [arguments[index + 1] for index, arg in enumerate(arguments[:-1]) if arg == "--proxy"]
        try:
            body = fetch_http(arguments[-1], proxies[-1] if proxies else "")
        except OSError:
            return ytdlp_cli.Finished(1, "", "destination refused")
        target.mkdir(parents=True, exist_ok=True)
        (target / "clip.mp4").write_bytes(body)
        return ytdlp_cli.Finished(0, "", "")

    monkeypatch.setattr(module.ytdlp_cli, "run_download", download)
    task = module._FetchTask(url, target, settings, None, signals, threading.Event())
    task.run()
    assert seen.finished == [True]
    return seen


def test_fetch_room_hostname_cannot_reach_viewer_loopback(
    qapp, copy_module, controlled_network, http_target, settings, tmp_path, monkeypatch,
):
    url = f"http://{PRIVATE_HOST}:{http_target.port}/private"
    assert protocol.clean_url(url), "scenario must pass the original string-only policy"
    result = drive_fetch(copy_module, url, settings, tmp_path, monkeypatch)
    assert http_target.requests == [], "host-controlled room URL contacted viewer's local service"
    assert not result.ready and result.failed


def test_fetch_redirect_rechecks_destination_before_contact(
    qapp, copy_module, controlled_network, http_target, settings, tmp_path, monkeypatch,
):
    url = f"http://{PUBLIC_HOST}:{http_target.port}/redirect"
    result = drive_fetch(copy_module, url, settings, tmp_path, monkeypatch)
    assert http_target.requests == ["/redirect"], "redirect bypassed room egress validation"
    assert not result.ready and result.failed


def test_fetch_mixed_dns_answer_cannot_pick_public_then_private_fallback(
    qapp, copy_module, controlled_network, http_target, settings, tmp_path, monkeypatch,
):
    controlled_network.answers[PUBLIC_HOST] = [PUBLIC_IP, "127.0.0.1"]
    result = drive_fetch(copy_module, f"http://{PUBLIC_HOST}:{http_target.port}/mixed",
                         settings, tmp_path, monkeypatch)
    assert controlled_network.public_dials == [], "mixed private/public answer was partly trusted"
    assert http_target.requests == []
    assert not result.ready and result.failed


def test_public_numeric_connect_does_not_resolve_the_hostname_again(
    egress_module, controlled_network, http_target,
):
    with egress_module.PublicEgress() as guard:
        body = fetch_http(f"http://{PUBLIC_HOST}:{http_target.port}/public", guard.proxy_url)
        assert body == b"runner-owned media bytes"
    assert controlled_network.resolutions == [PUBLIC_HOST]
    assert controlled_network.public_dials == [(PUBLIC_IP, http_target.port)]
    assert http_target.requests == ["/public"]


def test_ipv4_setting_reaches_resolver_and_rejects_ipv6_literal(
    egress_module, controlled_network, http_target,
):
    with egress_module.PublicEgress(ipv4_only=True) as guard:
        assert fetch_http(f"http://{PUBLIC_HOST}:{http_target.port}/ipv4", guard.proxy_url)
        with pytest.raises(OSError):
            socks_tunnel(guard.proxy_url, "2606:4700:4700::1111", http_target.port)
    assert controlled_network.resolution_hints[0][0] == socket.AF_INET


@pytest.mark.parametrize("address", [
    "127.0.0.1", "10.0.0.1", "169.254.169.254", "192.168.1.1", "0.0.0.0",
    "::1", "fe80::1", "fc00::1", "::ffff:127.0.0.1", "::ffff:8.8.8.8",
    "2002:7f00:1::1", "64:ff9b::7f00:1",
])
def test_gateway_rejects_local_and_transition_address_forms(egress_module, address):
    assert not egress_module.public_address(address)


def test_gateway_rejects_wrong_auth_and_closes_accepted_tunnels(
    egress_module, controlled_network, http_target,
):
    with egress_module.PublicEgress() as guard:
        address = urlsplit(guard.proxy_url)
        with pytest.raises(OSError):
            socks_tunnel(guard.proxy_url, PUBLIC_HOST, http_target.port, password="wrong-test-password")
        sock = socks_tunnel(guard.proxy_url, PUBLIC_HOST, http_target.port)
    try:
        assert sock.recv(1) == b"", "context left an accepted tunnel alive"
        with socket.socket() as probe:
            probe.settimeout(0.2)
            assert probe.connect_ex((address.hostname, address.port)) != 0
    finally:
        sock.close()


def test_gateway_caps_incomplete_handshakes_and_reaps_them_on_cancel(egress_module):
    cancelled = threading.Event()
    peers = []
    before = {worker.ident for worker in threading.enumerate()}
    with egress_module.PublicEgress(cancelled.is_set) as guard:
        address = urlsplit(guard.proxy_url)
        try:
            for _ in range(egress_module.MAX_CONNECTIONS * 2):
                peer = socket.create_connection((address.hostname, address.port), timeout=1)
                peer.settimeout(1)
                peers.append(peer)
                peer.sendall(b"\x05\x01\x02")
                # This forces accept+admission before the next attempted peer.
                with contextlib.suppress(ConnectionResetError, ConnectionAbortedError):
                    peer.recv(2)
            children = [worker for worker in threading.enumerate() if worker.ident not in before]
            assert len(children) <= egress_module.MAX_CONNECTIONS + 1
            began = time.monotonic()
            cancelled.set()
            for worker in children:
                worker.join(timeout=3)
            assert not any(worker.is_alive() for worker in children)
            assert time.monotonic() - began < 4
        finally:
            for peer in peers:
                peer.close()


@pytest.mark.parametrize("cancel_while_waiting", [True, False], ids=["cancel", "slot-released"])
def test_dns_waiters_keep_capacity_owned_until_lookup_really_finishes(
    egress_module, controlled_network, http_target, monkeypatch, cancel_while_waiting,
):
    resolve = socket.getaddrinfo
    release = threading.Event()
    condition = threading.Condition()
    workers = []
    clients = []
    outcomes = []
    cancelled = threading.Event()

    def held_resolve(host, port, *args, **kwargs):
        if host == PUBLIC_HOST:
            with condition:
                workers.append(threading.current_thread())
                condition.notify_all()
            assert release.wait(5), "test DNS gate was not released"
        return resolve(host, port, *args, **kwargs)

    monkeypatch.setattr(socket, "getaddrinfo", held_resolve)

    def request(proxy, submitted=None):
        try:
            peer = socks_tunnel(proxy, PUBLIC_HOST, http_target.port, timeout=5, submitted=submitted)
            peer.close()
            outcomes.append(True)
        except OSError:
            outcomes.append(False)

    try:
        with egress_module.PublicEgress(cancelled.is_set) as guard:
            proxy = guard.proxy_url
            for _ in range(2):
                worker = threading.Thread(target=request, args=(proxy,), daemon=True)
                clients.append(worker)
                worker.start()
            with condition:
                assert condition.wait_for(lambda: len(workers) == 2, timeout=2)
            submitted = threading.Event()
            third = threading.Thread(target=request, args=(proxy, submitted), daemon=True)
            clients.append(third)
            third.start()
            assert submitted.wait(2)
            assert len(workers) == 2, "bounded DNS pool started a third simultaneous lookup"
            if cancel_while_waiting:
                cancelled.set()
            else:
                release.set()
                with condition:
                    assert condition.wait_for(lambda: len(workers) == 3, timeout=2)
            for worker in clients:
                worker.join(2)
            assert not any(worker.is_alive() for worker in clients)
            assert len(outcomes) == 3
            if not cancel_while_waiting:
                assert all(outcomes), "third request was refused instead of waiting for DNS capacity"
            assert http_target.requests == []
    finally:
        release.set()
        for worker in workers:
            worker.join(2)
        for worker in clients:
            worker.join(2)
    assert not any(worker.is_alive() for worker in workers)
    monkeypatch.setattr(socket, "getaddrinfo", resolve)
    with egress_module.PublicEgress() as guard:
        assert fetch_http(f"http://{PUBLIC_HOST}:{http_target.port}/after-cancel", guard.proxy_url)


def test_guarded_cli_forces_egress_and_removes_inherited_proxy_bypass(
    qapp, copy_module, controlled_network, http_target, settings, tmp_path, monkeypatch,
):
    monkeypatch.setenv("NO_PROXY", "*")
    monkeypatch.setenv("ALL_PROXY", "socks5://127.0.0.1:1")
    result = drive_fetch(copy_module, f"http://{PUBLIC_HOST}:{http_target.port}/public",
                         settings, tmp_path, monkeypatch)
    assert result.ready and not result.failed
    assert len(result.arguments) == 1
    arguments = result.arguments[0]
    assert arguments[arguments.index("--proxy") + 1].startswith("socks5h://")
    assert "--ignore-config" in arguments and "--no-config-locations" in arguments
    assert "--no-plugin-dirs" in arguments
    assert "--geo-verification-proxy" in arguments
    assert result.environments[0] is not None
    proxy = arguments[arguments.index("--proxy") + 1]
    for name, value in result.environments[0].items():
        if name.upper() == "NO_PROXY":
            assert not value
        elif name.upper().endswith("_PROXY"):
            assert value == proxy, "inherited child transport can bypass room gateway"


def test_real_ytdlp_binary_accepts_guarded_options_and_cannot_bypass_for_loopback(
    qapp, egress_module, copy_module, controlled_network, http_target, settings, tmp_path,
    monkeypatch,
):
    try:
        binary = ytdlp_cli.binary()
    except Exception:
        pytest.skip("platform yt-dlp binary is not installed")
    assert binary.is_file()
    prepared = drive_fetch(copy_module, f"http://{PUBLIC_HOST}:{http_target.port}/public",
                           settings, tmp_path, monkeypatch)
    assert prepared.ready
    http_target.requests.clear()
    arguments = prepared.arguments[0][:-2]
    with egress_module.PublicEgress() as guard:
        for index, value in enumerate(arguments[:-1]):
            if value in {"--proxy", "--geo-verification-proxy"}:
                arguments[index + 1] = guard.proxy_url
        arguments += [
            "--force-generic-extractor", "--dump-single-json", "--skip-download",
            "--socket-timeout", "1", "--retries", "0", "--extractor-retries", "0",
            "--", f"http://127.0.0.1:{http_target.port}/private",
        ]
        result = ytdlp_cli.run(arguments, timeout=15)
    assert result.returncode != 0
    assert "no such option" not in result.stderr.lower()
    assert "unsupported proxy" not in result.stderr.lower()
    assert http_target.requests == [], "real yt-dlp bypassed the explicit room proxy"


@pytest.mark.parametrize("transport,allowed", [
    ("rtmpe", False), ("https", True), ("m3u8_native", True), ("http_dash_segments", True),
])
def test_real_ytdlp_format_boundary_accepts_http_and_blocks_external_protocols(
    qapp, copy_module, controlled_network, http_target, settings, tmp_path, monkeypatch,
    transport, allowed,
):
    try:
        binary = ytdlp_cli.binary()
    except Exception:
        pytest.skip("platform yt-dlp binary is not installed")
    assert binary.is_file()
    prepared = drive_fetch(copy_module, f"http://{PUBLIC_HOST}:{http_target.port}/public",
                           settings, tmp_path, monkeypatch)
    assert prepared.ready
    info = tmp_path / "untrusted-format.json"
    info.write_text(json.dumps({
        "id": "fixture", "title": "Untrusted format", "extractor": "generic",
        "extractor_key": "Generic", "webpage_url": "https://media.example.invalid/video",
        "formats": [{
            "format_id": "fixture-format",
            "url": f"{'rtmpe' if transport == 'rtmpe' else 'https'}://127.0.0.1/never-connect",
            "protocol": transport, "ext": "mp4", "width": 480, "height": 360,
            "vcodec": "h264", "acodec": "aac", "tbr": 250,
        }],
    }), encoding="utf-8")
    result = ytdlp_cli.run([
        *prepared.arguments[0][:-2], "--load-info-json", str(info),
        "--simulate", "--no-check-formats", "--print", "format_id",
    ], timeout=15)
    if allowed:
        assert result.returncode == 0, "supported HTTP format became unavailable"
        assert result.stdout.strip() == "fixture-format"
    else:
        assert result.returncode != 0, "unsupported format can invoke an unguarded external downloader"
        assert "requested format is not available" in result.stderr.lower()


def test_real_ffmpeg_rejects_network_input_with_room_fallback_whitelist(http_target, tmp_path):
    from mediadl.utils import paths, processes

    binary = paths.find_binary("ffmpeg")
    if binary is None:
        pytest.skip("platform FFmpeg binary is not installed")
    process = subprocess.Popen(
        [str(binary), "-nostdin", "-v", "error", "-protocol_whitelist", "file,pipe,crypto,data",
         "-i", f"http://127.0.0.1:{http_target.port}/private", "-f", "null", "-"],
        cwd=tmp_path, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        **processes.quiet_kwargs(),
    )
    try:
        _stdout, stderr = process.communicate(timeout=5)
    finally:
        if process.poll() is None:
            processes.stop_tree(process)
            with contextlib.suppress(subprocess.TimeoutExpired):
                process.communicate(timeout=2)
    assert process.returncode != 0
    assert b"whitelist" in stderr.lower()
    assert http_target.requests == []
