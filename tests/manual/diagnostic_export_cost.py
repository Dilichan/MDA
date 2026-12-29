"""Read-only legacy export check, explicitly invoked through test.ps1.

Set MDA_LEGACY_REPORT_INPUT to a supplied legacy TXT. Output artifacts stay
inside the existing platform runner's owned temporary root.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import time
import zipfile
from pathlib import Path

import pytest

from mediadl.services.diagnostic_export import write_export


def _sha256(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def test_supplied_legacy_export(tmp_path: Path) -> None:
    source_name = os.environ.get("MDA_LEGACY_REPORT_INPUT")
    if not source_name:
        pytest.skip("explicit legacy input is required")
    run_root = Path(os.environ["TMP"]).resolve(strict=True).parent
    assert (run_root / ".mda-test-owner.json").is_file()
    assert tmp_path.resolve(strict=True).is_relative_to(run_root)
    source = Path(source_name).resolve(strict=True)
    assert not source.is_relative_to(run_root)
    original_hash = _sha256(source)
    original_stat = source.stat()
    original = source.read_text(encoding="utf-8-sig")
    journal, separator, transport = original.partition("=== Пользовательские отчёты ===")
    assert separator, "not a legacy server export"
    expected_ids = set(re.findall(r"^@@ MDA REPORT ([A-Za-z0-9_-]{1,64}) @@$", transport, re.M))
    assert expected_ids, "no report markers"
    destination = tmp_path / "converted.txt"
    started = time.perf_counter()
    try:
        assert write_export(destination, journal, transport, "", 40 * 1024 * 1024) == destination
        duration = time.perf_counter() - started
        text = destination.read_text(encoding="utf-8")
        with zipfile.ZipFile(destination.with_suffix(".zip")) as archive:
            assert archive.testzip() is None
            index = json.loads(archive.read("report-index.json"))["reports"]
            assert {item["id"] for item in index} == expected_ids
            assert len(index) == len(expected_ids)
            assert all(item["parse_error"] is None for item in index)
            assert {name.removeprefix("reports/").removesuffix(".json")
                    for name in archive.namelist() if name.startswith("reports/")} == expected_ids
            overview = archive.read("overview.txt").decode("utf-8")
            assert text.startswith(overview)
            assert f"Отчётов: {len(expected_ids)}; повреждённых: 0" in overview
            assert "Уникальных строк ERROR/CRITICAL/FATAL:" in overview
            assert "Оглавление отчётов (по времени получения):" in overview
            assert all(f"- {identifier} | " in overview for identifier in expected_ids)
            assert "=== Журнал сервера ===\n" in text
            assert text.count("@@ MDA REPORT ") == len(expected_ids)
            assert not list(tmp_path.glob(".mda-server-export-*"))
        print("LEGACY_EXPORT_RESULT " + json.dumps({
            "input_bytes": original_stat.st_size,
            "input_sha256": original_hash,
            "reports": len(index),
            "parse_errors": sum(item["parse_error"] is not None for item in index),
            "txt_bytes": destination.stat().st_size,
            "zip_bytes": destination.with_suffix(".zip").stat().st_size,
            "overview_lines": len(overview.splitlines()),
            "export_seconds": round(duration, 4),
        }, sort_keys=True))
    finally:
        assert _sha256(source) == original_hash
        assert source.stat().st_mtime_ns == original_stat.st_mtime_ns
