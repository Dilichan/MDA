"""Snapshots identify UTC, local offset and one process run inside log_tail."""

from __future__ import annotations

import os
import re
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

from mediadl.services import diagnostics

_HEADER = re.compile(
    r"^MDA-SNAPSHOT v1 utc=(\S+) session=([0-9a-f]{12}) tz=([+-]\d{2}:?\d{2})$"
)


def _destination():
    return diagnostics.Destination(
        server_id="server-a", url="wss://example.invalid/ws", fingerprint="a" * 64,
        consent=True, connected=False, debug_logs=True,
    )


def _snapshot(outbox):
    destination = _destination()
    identifier = outbox.enqueue(destination, diagnostics.DEBUG_SNAPSHOT_MARKER)
    return next(payload for _path, payload in outbox.pending(destination) if payload["id"] == identifier)


def _header(payload):
    lines = payload["log_tail"].splitlines()
    assert lines, "snapshot without log files lost its time and process identity"
    found = _HEADER.fullmatch(lines[0])
    assert found, "snapshot log_tail has no readable UTC/session/timezone header"
    return found


def test_snapshot_header_is_utc_and_stays_inside_the_existing_strict_payload_schema(tmp_path, monkeypatch):
    logs = tmp_path / "logs"
    logs.mkdir()
    (logs / "mda.log").write_text("обычная строка\npassword=private-value\n", encoding="utf-8")
    monkeypatch.setattr(diagnostics.paths, "logs_dir", lambda: logs)
    before = datetime.now(UTC)

    payload = _snapshot(diagnostics.DiagnosticOutbox(tmp_path / "outbox"))

    match = _header(payload)
    captured = datetime.fromisoformat(match[1].replace("Z", "+00:00"))
    assert captured.utcoffset() == timedelta(0)
    assert before - timedelta(seconds=1) <= captured <= datetime.now(UTC) + timedelta(seconds=1)
    assert set(payload) == {
        "id", "protocol", "app_version", "build", "platform", "error", "traceback", "log_tail", "actions",
    }
    assert "обычная строка" in payload["log_tail"]
    assert "private-value" not in payload["log_tail"]


def test_session_identity_is_stable_for_several_snapshots_without_log_files(tmp_path, monkeypatch):
    logs = tmp_path / "logs"
    logs.mkdir()
    monkeypatch.setattr(diagnostics.paths, "logs_dir", lambda: logs)
    outbox = diagnostics.DiagnosticOutbox(tmp_path / "outbox")

    first, second = _snapshot(outbox), _snapshot(outbox)

    assert first["id"] != second["id"]
    assert _header(first)[2] == _header(second)[2]


def test_another_process_gets_a_new_session_identity(tmp_path, monkeypatch):
    logs = tmp_path / "logs"
    logs.mkdir()
    monkeypatch.setattr(diagnostics.paths, "logs_dir", lambda: logs)
    current = _header(_snapshot(diagnostics.DiagnosticOutbox(tmp_path / "outbox")))[2]
    code = (
        "from pathlib import Path\n"
        "import sys\n"
        "from mediadl.services import diagnostics\n"
        "diagnostics.paths.logs_dir = lambda: Path(sys.argv[1])\n"
        "print(diagnostics._log_tail().splitlines()[0])\n"
    )
    environment = os.environ.copy()
    environment["PYTHONPATH"] = str(Path(__file__).resolve().parents[2] / "src")

    child = subprocess.run(
        [sys.executable, "-c", code, str(logs)], env=environment,
        capture_output=True, text=True, timeout=10, check=False,
    )

    assert child.returncode == 0, child.stderr
    match = _HEADER.fullmatch(child.stdout.strip())
    assert match and match[2] != current
