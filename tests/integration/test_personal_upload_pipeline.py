"""Real Qt uploads more than one full protocol piece to the real server.

This measures a local path. It does not measure the Internet, the user's
router/provider or the production VPS. Arbitrary test bytes need no encoder.
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
import logging
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from tests.unit.isolated_child import run_isolated_child

ROOT = Path(__file__).resolve().parents[2]
CHILD = "MDA_UPLOAD_PIPELINE_CHILD"


def test_actual_qt_upload_crosses_full_protocol_pieces(tmp_path, request, record_property, caplog):
    if not os.environ.get(CHILD):
        run_isolated_child(
            __file__, request.node.name, tmp_path, timeout=90,
            env=dict(os.environ, **{CHILD: "1"}), cwd=ROOT,
            pytest_args=("-c", str(ROOT / "pyproject.toml"), "-o", "junit_family=xunit1"),
        )
        # Preserve measured child facts in the caller's durable JUnit report.
        from xml.etree import ElementTree

        for prop in ElementTree.parse(tmp_path / "isolated-child.xml").findall(".//property"):
            record_property(prop.get("name", "child"), prop.get("value", ""))
        return

    from PySide6.QtCore import QCoreApplication

    from mediadl.utils import processes
    from mediadl.watch import personal_video, protocol

    server_python = ROOT / "server/.venv" / ("Scripts/python.exe" if sys.platform == "win32" else "bin/python")
    if not server_python.is_file():
        if sys.platform != "win32" and importlib.util.find_spec("aiohttp") is not None:
            # Canonical Linux Docker already installs the declared server
            # requirements. Keep the real server in its separate child process.
            server_python = Path(sys.executable)
        else:
            pytest.skip("the separate server Python environment is unavailable")
    app = QCoreApplication.instance() or QCoreApplication([])
    data = tmp_path / "pipeline"
    data.mkdir()
    payload = data / "fixture.mp4"
    block = bytes(range(256)) * 4096
    digest = hashlib.sha256()
    with payload.open("wb") as target:
        for _ in range(64):
            target.write(block)
            digest.update(block)
        target.write(b"protocol-tail-17B")
        digest.update(b"protocol-tail-17B")
    size = payload.stat().st_size
    assert size == 2 * protocol.UPLOAD_PIECE_BYTES + 17
    errors = []
    accepted = []
    publisher = personal_video.PersonalVideoPublisher(None, None)
    publisher._prepared, publisher._prepared_size = payload, size
    publisher.failed.connect(errors.append)
    publisher.retryable.connect(lambda: errors.append("unexpected retry"))
    publisher.mustWait.connect(lambda _reason: errors.append("unexpected wait"))
    publisher.sent.connect(lambda *_args: accepted.append(time.perf_counter()))
    server = subprocess.Popen(
        [str(server_python), str(Path(__file__).with_name("upload_pipeline_server.py")), str(data)],
        cwd=ROOT, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        **processes.quiet_kwargs(),
    )

    def wait_for(condition, timeout):
        deadline = time.monotonic() + timeout
        while not condition():
            app.processEvents()
            assert server.poll() is None, "the isolated local server exited early"
            assert time.monotonic() < deadline, "pipeline did not reach the required event"
            time.sleep(0.001)

    try:
        wait_for(lambda: (data / "ready.json").is_file(), 15)
        ready = json.loads((data / "ready.json").read_text(encoding="utf-8"))
        started, cpu_started = time.perf_counter(), time.process_time()
        with caplog.at_level(logging.INFO, logger="mediadl.watch.personal_video"):
            publisher.send(ready["url"], ready["token"], ready["item"])
            wait_for(lambda: bool(accepted or errors), 60)
        elapsed, cpu_seconds = accepted[0] - started if accepted else 0, time.process_time() - cpu_started
        assert not errors, errors
        assert len(accepted) == 1
        wait_for(lambda: publisher.drained, 10)
        (data / "stop").touch()
        stdout, stderr = server.communicate(timeout=15)
        assert server.returncode == 0, "the local upload server failed: " + stderr.decode("utf-8", errors="replace")
        assert not stdout
        metrics = json.loads((data / "metrics.json").read_text(encoding="utf-8"))
        assert metrics["size"] == size
        assert metrics["digest"] == digest.hexdigest()
        patches = [record.getMessage() for record in caplog.records
                   if record.getMessage().startswith("upload_patch_end")]
        assert len(patches) == 3
        assert all("status=200 error=0" in entry for entry in patches[:-1])
        assert "status=202 error=0" in patches[-1]
        assert len([line for line in metrics["metrics"] if line.startswith("upload_patch_receive")]) == 3
        metrics.update(client_elapsed_seconds=elapsed, client_cpu_seconds=cpu_seconds,
                       client_mbps=size * 8 / elapsed / 1_000_000, client_metrics=patches,
                       media_preparation="pre-existing arbitrary bytes; no FFmpeg or FFprobe")
        record_property("pipeline_metrics", json.dumps(metrics))
        record_property("source_paths", json.dumps({
            "client": personal_video.__file__, "server": str(ROOT / "server/app/main.py"),
        }))
    finally:
        publisher.begin_shutdown()
        deadline = time.monotonic() + 10
        while not publisher.drained and time.monotonic() < deadline:
            app.processEvents()
            time.sleep(0.001)
        drained = publisher.drained
        if server.poll() is None:
            processes.stop_tree(server)
            server.communicate()
        assert drained, "publisher retained a test input or worker"
        assert server.poll() is not None
