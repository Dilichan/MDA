"""Interrupted report writes do not accumulate outside the server quota."""

from __future__ import annotations

import os

import pytest
from app.diagnostics import DiagnosticStorage


@pytest.mark.skipif(os.name == "nt", reason="production server PID ownership is checked on Linux")
def test_server_start_and_next_write_recover_only_stale_own_report_parts(tmp_path):
    root = tmp_path / "reports"
    root.mkdir()
    orphan = root / ".report-2147483647-deadbeef.part"
    orphan.write_bytes(b"interrupted report\n" * 100)
    fresh = root / f".report-{os.getpid()}-fresh123.part"
    fresh.write_bytes(b"concurrent report writer")
    legacy = root / ".report-legacy12.part"
    legacy.write_bytes(b"unknown legacy writer")
    foreign = root / "user-note.part"
    foreign.write_bytes(b"not owned by DiagnosticStorage")
    storage = DiagnosticStorage(root)

    storage.prepare()
    storage.store(b'{"id":"after-restart"}', "after-restart")

    assert (root / "after-restart.json").read_bytes() == b'{"id":"after-restart"}'
    assert not orphan.exists(), "old .report-*.part bytes escape the server storage quota"
    assert fresh.read_bytes() == b"concurrent report writer"
    assert legacy.read_bytes() == b"unknown legacy writer"
    assert foreign.read_bytes() == b"not owned by DiagnosticStorage"


@pytest.mark.skipif(os.name != "nt", reason="Windows os.kill(pid, 0) must not probe a server PID")
def test_windows_server_development_never_probes_or_removes_an_unknown_process(tmp_path, monkeypatch):
    root = tmp_path / "reports"
    root.mkdir()
    orphan = root / ".report-2147483647-deadbeef.part"
    orphan.write_bytes(b"Windows cannot prove this process is gone")

    def forbidden_kill(*_args):
        raise AssertionError("Windows os.kill(pid, 0) can terminate a process")

    monkeypatch.setattr(os, "kill", forbidden_kill)
    storage = DiagnosticStorage(root)
    storage.prepare()
    storage.store(b'{"id":"safe"}', "safe")

    assert orphan.read_bytes() == b"Windows cannot prove this process is gone"
    assert (root / "safe.json").is_file()


@pytest.mark.skipif(os.name == "nt", reason="symlink ownership is checked on Linux")
def test_server_preserves_orphan_symlink_and_its_foreign_target(tmp_path):
    root = tmp_path / "reports"
    root.mkdir()
    foreign = tmp_path / "private-file"
    foreign.write_bytes(b"not a diagnostic report")
    link = root / ".report-2147483647-linked12.part"
    link.symlink_to(foreign)
    storage = DiagnosticStorage(root)

    storage.prepare()
    storage.store(b'{"id":"safe"}', "safe")

    assert link.is_symlink()
    assert foreign.read_bytes() == b"not a diagnostic report"
