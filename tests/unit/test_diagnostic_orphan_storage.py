"""Crash leftovers must not escape the diagnostics storage quota."""

from __future__ import annotations

import os

import pytest

from mediadl.services import diagnostics


def test_client_recovers_old_report_parts_and_preserves_fresh_or_foreign_files(
    tmp_path, monkeypatch
):
    root = tmp_path / "pending"
    root.mkdir()
    orphan = root / ".report-2147483647-deadbeef.part"
    orphan.write_bytes(b"interrupted diagnostic packet\n" * 100)
    fresh = root / f".report-{os.getpid()}-fresh123.part"
    fresh.write_bytes(b"a concurrent writer may still own this")
    legacy = root / ".report-legacy12.part"
    legacy.write_bytes(b"legacy writer identity is unknown")
    foreign = root / "user-note.part"
    foreign.write_bytes(b"outside the diagnostics writer's naming contract")
    monkeypatch.setattr(diagnostics, "_log_tail", lambda: "")
    outbox = diagnostics.DiagnosticOutbox(root)
    destination = diagnostics.Destination(
        server_id="isolated", url="wss://example.invalid", fingerprint="test", consent=True
    )

    report_id = outbox.enqueue(destination, "after interrupted write")

    assert report_id and (root / f"{report_id}.json").is_file()
    assert not orphan.exists(), "old .report-*.part bytes escape the outbox quota"
    assert fresh.read_bytes() == b"a concurrent writer may still own this"
    assert legacy.read_bytes() == b"legacy writer identity is unknown"
    assert foreign.read_bytes() == b"outside the diagnostics writer's naming contract"


@pytest.mark.skipif(os.name == "nt", reason="symlink ownership is checked on Linux")
def test_client_never_follows_an_orphan_part_symlink(tmp_path, monkeypatch):
    root = tmp_path / "pending"
    root.mkdir()
    foreign = tmp_path / "private-file"
    foreign.write_bytes(b"owned by someone else")
    link = root / ".report-2147483647-linked12.part"
    link.symlink_to(foreign)
    monkeypatch.setattr(diagnostics, "_log_tail", lambda: "")

    outbox = diagnostics.DiagnosticOutbox(root)
    outbox.pending(diagnostics.Destination(server_id="isolated", url="wss://example.invalid", fingerprint="test"))

    assert link.is_symlink()
    assert foreign.read_bytes() == b"owned by someone else"
