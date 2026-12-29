"""Client diagnostics: live room identity, bounded input, and isolated durable storage."""

from __future__ import annotations

import json
import logging
import os
import re
import time
from pathlib import Path

import pytest

aiohttp = pytest.importorskip("aiohttp")

from aiohttp.test_utils import TestClient, TestServer  # noqa: E402
from app import main as server_main  # noqa: E402
from app import protocol  # noqa: E402


def _report(report_id: str = "report-1") -> dict:
    return {
        "id": report_id,
        "protocol": protocol.PROTOCOL_VERSION,
        "app_version": "1.25.0",
        "build": "42",
        "platform": "linux",
        "error": "player stopped",
        "traceback": "Traceback: harmless test marker",
        "log_tail": "private-test-journal-marker",
        "actions": ["opened room", "pressed play"],
    }


async def _expect(socket, kind: str) -> dict:
    while True:
        message = await socket.receive(timeout=5)
        assert message.type == aiohttp.WSMsgType.TEXT, message.type
        payload = protocol.decode(message.data)
        if payload["t"] == kind:
            return payload


async def _member(client: TestClient, name: str, *, room: bool = True, source: str = ""):
    socket = await client.ws_connect("/ws", headers={"X-Real-IP": source} if source else {})
    await socket.send_str(protocol.encode(protocol.message(
        protocol.HELLO, version=protocol.PROTOCOL_VERSION, name=name,
    )))
    welcome = await _expect(socket, protocol.WELCOME)
    if room:
        await socket.send_str(protocol.encode(protocol.message(
            protocol.CREATE_ROOM, private=False,
        )))
        await _expect(socket, protocol.ROOM)
    return socket, {"Authorization": f"Bearer {welcome['upload_token']}"}


@pytest.fixture
async def diagnostic_client(tmp_path):
    root = tmp_path / "diagnostics"
    app = server_main.create_app(
        upload_root=tmp_path / "uploads", diagnostics_root=root,
        public_base="https://test.invalid/watch",
    )
    async with TestClient(TestServer(app)) as client:
        yield client, root


async def test_live_room_member_gets_201_and_exactly_one_separate_report(diagnostic_client, caplog):
    client, root = diagnostic_client
    socket, headers = await _member(client, "reporter")
    payload = _report()
    try:
        with caplog.at_level(logging.INFO):
            response = await client.post("/diagnostics", json=payload, headers=headers)
        assert response.status == 201
        assert await response.json() == {"id": payload["id"]}
        saved = list(root.glob("*.json"))
        assert len(saved) == 1 and re.fullmatch(r"[0-9a-f]{16}-[0-9a-f]{32}\.json", saved[0].name)
        assert json.loads(saved[0].read_text(encoding="utf-8")) == payload
        assert "private-test-journal-marker" not in "\n".join(
            record.getMessage() for record in caplog.records
        )
        if os.name != "nt":
            assert root.stat().st_mode & 0o077 == 0
    finally:
        await socket.close()


async def test_live_token_without_join_can_write_but_missing_forged_expired_cannot(
    diagnostic_client,
):
    client, root = diagnostic_client
    socket, headers = await _member(client, "not-in-room", room=False)
    try:
        for wrong in ({}, {"Authorization": "Bearer forged"}):
            response = await client.post("/diagnostics", json=_report(), headers=wrong)
            assert response.status == 401
        response = await client.post("/diagnostics", json=_report(), headers=headers)
        assert response.status == 201
        assert await response.json() == {"id": "report-1"}
        assert len(list(root.glob("*.json"))) == 1
    finally:
        await socket.close()
    response = await client.post("/diagnostics", json=_report(), headers=headers)
    assert response.status == 401
    assert len(list(root.glob("*.json"))) == 1


@pytest.mark.parametrize("change", [
    lambda data: data.update(extra="unexpected"),
    lambda data: data.pop("traceback"),
    lambda data: data.update(protocol=True),
    lambda data: data.update(protocol=14),
    lambda data: data.update(id="../escape"),
    lambda data: data.update(actions=[{"secret": "nested"}]),
    lambda data: data.update(actions=["click"] * 31),
    lambda data: data.update(log_tail="x" * (160 * 1024 + 1)),
])
async def test_strict_schema_rejects_bad_report_without_file(diagnostic_client, change):
    client, root = diagnostic_client
    socket, headers = await _member(client, "reporter")
    try:
        payload = _report()
        change(payload)
        response = await client.post("/diagnostics", json=payload, headers=headers)
        assert response.status == 400
        assert not list(root.glob("*.json"))
        assert not list(root.glob("*.part"))
    finally:
        await socket.close()


async def test_invalid_json_and_content_type_do_not_write(diagnostic_client):
    client, root = diagnostic_client
    socket, headers = await _member(client, "reporter")
    try:
        response = await client.post("/diagnostics", data=b"{bad",
                                     headers={**headers, "Content-Type": "application/json"})
        assert response.status == 400
        response = await client.post("/diagnostics", data=b"hello",
                                     headers={**headers, "Content-Type": "text/plain"})
        assert response.status == 415
        assert set(root.iterdir()) == {root / ".sender-quota-v1"}
    finally:
        await socket.close()


async def test_duplicate_json_key_cannot_make_saved_report_ambiguous(diagnostic_client):
    client, root = diagnostic_client
    socket, headers = await _member(client, "reporter")
    raw = json.dumps(_report()).replace(
        '"id": "report-1"', '"id": "other-id", "id": "report-1"', 1,
    ).encode()
    try:
        response = await client.post(
            "/diagnostics", data=raw,
            headers={**headers, "Content-Type": "application/json"},
        )
        assert response.status == 400
        assert not list(root.glob("*.json"))
    finally:
        await socket.close()


@pytest.mark.parametrize("chunked", [False, True])
async def test_body_over_256_kib_is_rejected_even_when_chunked(diagnostic_client, chunked):
    client, root = diagnostic_client
    socket, headers = await _member(client, "reporter")
    raw = json.dumps(_report(), separators=(",", ":")).encode() + b" " * (256 * 1024)

    async def chunks():
        for offset in range(0, len(raw), 32768):
            yield raw[offset:offset + 32768]

    try:
        response = await client.post(
            "/diagnostics", data=chunks() if chunked else raw,
            headers={**headers, "Content-Type": "application/json"},
        )
        assert response.status == 413
        assert not list(root.glob("*.json"))
        assert not list(root.glob("*.part"))
    finally:
        await socket.close()


async def test_per_peer_and_global_rate_reject_without_extra_file(diagnostic_client, monkeypatch):
    client, root = diagnostic_client
    first, first_headers = await _member(client, "first", source="203.0.113.10")
    second, second_headers = await _member(client, "second", source="203.0.113.11")
    try:
        monkeypatch.setattr(server_main, "MAX_DIAGNOSTICS_PER_PEER", 2)
        monkeypatch.setattr(server_main, "MAX_DIAGNOSTICS_GLOBAL", 3)
        for index in range(2):
            response = await client.post("/diagnostics", json=_report(f"first-{index}"),
                                         headers=first_headers)
            assert response.status == 201
        response = await client.post("/diagnostics", json=_report("first-extra"),
                                     headers=first_headers)
        assert response.status == 429
        response = await client.post("/diagnostics", json=_report("second-one"),
                                     headers=second_headers)
        assert response.status == 201
        response = await client.post("/diagnostics", json=_report("second-extra"),
                                     headers=second_headers)
        assert response.status == 429
        assert len(list(root.glob("*.json"))) == 3
    finally:
        await first.close()
        await second.close()


async def test_roomless_live_token_accepts_full_debug_backlog_with_headroom(
    diagnostic_client,
):
    client, root = diagnostic_client
    socket, headers = await _member(client, "debug-reporting", room=False)
    try:
        for index in range(90):
            report_id = f"debug-{index:02d}"
            response = await client.post(
                "/diagnostics", json=_report(report_id), headers=headers,
            )
            assert response.status == 201, (index, await response.text())
            assert await response.json() == {"id": report_id}

        response = await client.post(
            "/diagnostics", json=_report("debug-90"), headers=headers,
        )
        assert response.status == 429
        assert len(list(root.glob("*.json"))) == 90
        assert not (root / "debug-90.json").exists()
    finally:
        await socket.close()


async def test_full_storage_keeps_accepting_latest_reports_with_exact_ack(
    diagnostic_client, monkeypatch,
):
    from app import diagnostics

    client, root = diagnostic_client
    # A source owns one quarter of storage: eight global slots leave its two.
    monkeypatch.setattr(diagnostics, "MAX_STORED_REPORTS", 8)
    socket, headers = await _member(client, "rolling-debug", room=False)
    try:
        for report_id in ("early", "middle", "latest"):
            response = await client.post(
                "/diagnostics", json=_report(report_id), headers=headers,
            )
            assert response.status == 201, (report_id, await response.text())
            assert await response.json() == {"id": report_id}
            if report_id == "middle":
                old = time.time() - 60
                early = next(path for path in root.glob("*.json") if json.loads(path.read_bytes())["id"] == "early")
                os.utime(early, (old, old))
        assert sorted(json.loads(path.read_bytes())["id"] for path in root.glob("*.json")) == [
            "latest", "middle",
        ]
        assert not list(root.glob("*.part"))
    finally:
        await socket.close()


def test_storage_limits_retention_duplicate_and_atomic_failure(tmp_path, monkeypatch):
    from app import diagnostics

    assert diagnostics.MAX_REPORT_BYTES == 256 * 1024
    assert diagnostics.MAX_STORED_BYTES == 32 * 1024 * 1024
    assert diagnostics.MAX_STORED_REPORTS == 500
    storage = diagnostics.DiagnosticStorage(tmp_path / "reports")
    storage.prepare()
    storage.store(b"old", "old")
    expired = storage.root / "old.json"
    old_time = time.time() - diagnostics.RETENTION_SECONDS - 10
    os.utime(expired, (old_time, old_time))
    storage.store(b"one", "one")
    assert not expired.exists(), "expired diagnostics were retained"
    storage.store(b"one", "one")
    with pytest.raises(diagnostics.DiagnosticStorageError):
        storage.store(b"different", "one")
    assert (storage.root / "one.json").read_bytes() == b"one"

    monkeypatch.setattr(diagnostics, "MAX_STORED_REPORTS", 1)
    storage.store(b"two", "two")
    assert not (storage.root / "one.json").exists()
    assert (storage.root / "two.json").read_bytes() == b"two"
    monkeypatch.setattr(diagnostics, "MAX_STORED_REPORTS", 500)
    monkeypatch.setattr(diagnostics, "MAX_STORED_BYTES", 3)
    with pytest.raises(diagnostics.DiagnosticStorageError):
        storage.store(b"four", "four")
    assert (storage.root / "two.json").read_bytes() == b"two"
    assert not (storage.root / "four.json").exists()

    monkeypatch.setattr(diagnostics, "MAX_STORED_BYTES", 32 * 1024 * 1024)
    monkeypatch.setattr(diagnostics, "MAX_STORED_REPORTS", 1)

    def broken_fsync(_fd):
        raise OSError("simulated disk failure")

    monkeypatch.setattr(diagnostics.os, "fsync", broken_fsync)
    with pytest.raises(OSError):
        storage.store(b"partial", "partial")
    assert not (storage.root / "partial.json").exists()
    assert (storage.root / "two.json").read_bytes() == b"two"
    assert not list(storage.root.glob("*.part"))


def test_rolling_diagnostics_evict_oldest_until_both_quotas_fit(tmp_path, monkeypatch):
    from app import diagnostics

    monkeypatch.setattr(diagnostics, "MAX_STORED_REPORTS", 2)
    monkeypatch.setattr(diagnostics, "MAX_STORED_BYTES", 8)
    storage = diagnostics.DiagnosticStorage(tmp_path / "reports")
    storage.prepare()
    storage.store(b"aaaa", "a")
    storage.store(b"bbbb", "b")
    old = time.time() - 60
    os.utime(storage.root / "a.json", (old, old))
    storage.store(b"ccccc", "c")

    assert sorted(path.name for path in storage.root.glob("*.json")) == ["c.json"]
    assert (storage.root / "c.json").read_bytes() == b"ccccc"
    storage.store(b"ccccc", "c")
    assert sorted(path.name for path in storage.root.glob("*.json")) == ["c.json"]


def test_deployment_routes_and_writable_directory_are_consistent():
    deploy = Path(__file__).resolve().parents[1] / "deploy"
    nginx = (deploy / "nginx-watchsync.conf").read_text(encoding="utf-8")
    unit = (deploy / "watchsync.service").read_text(encoding="utf-8")
    install = (deploy / "install.sh").read_text(encoding="utf-8")
    runtime = (deploy / "runtime.py").read_text(encoding="utf-8")
    compose = (deploy / "compose.yaml").read_text(encoding="utf-8")
    assert "location = /watch/diagnostics" in nginx
    assert "proxy_pass http://127.0.0.1:8123/diagnostics;" in nginx
    assert "client_max_body_size 256k;" in nginx
    assert "UMask=0077" in unit
    assert 'WATCHSYNC_DIAGNOSTICS_DIR=str(DATA / "diagnostics")' in runtime
    assert 'write_env(CONFIG / "server.env", old)' in runtime
    assert "- path: /etc/watchsync/server.env\n        format: raw" in compose
    assert "- /var/lib/watchsync/diagnostics:/var/lib/watchsync/diagnostics\n" in compose
    assert "user: ${MDA_UID:?}:${MDA_GID:?}" in compose and "read_only: true" in compose
    assert any(line.startswith("mkdir -p ") and '"$DATA_DIR/diagnostics"' in line for line in install.splitlines())
    assert any(line.startswith("chmod 0700 ") and '"$DATA_DIR/diagnostics"' in line for line in install.splitlines())
    assert 'chown -R watchsync:watchsync "$DATA_DIR" "$TLS_DIR/tls"' in install
    assert 'find "$DATA_DIR" -type f -exec chmod 0600 {} +' in install
