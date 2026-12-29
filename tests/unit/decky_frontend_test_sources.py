"""Select exact frontend sources; reverse checks unpack only in runner TEMP."""

from __future__ import annotations

import hashlib
import json
import os
import tarfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]


def typescript_package(root: Path | None = None) -> Path:
    """Find the same installed compiler through a portable pnpm package path.

    Windows junctions are not necessarily readable from Docker's Linux mount.
    A unique physical package is usable; multiple versions require an explicit
    tooling root instead of silently choosing a different compiler.
    """
    tooling = Path(os.environ.get("MDA_TYPESCRIPT_ROOT", ROOT)) if root is None else root
    modules = tooling / "linux/decky/node_modules"
    normal = modules / "typescript"

    def valid(package):
        try:
            manifest = json.loads((package / "package.json").read_text(encoding="utf-8"))
            version = manifest.get("version", "")
            if manifest.get("name") != "typescript" or len(version.split(".")) != 3:
                return False
            if not all(part.isdigit() for part in version.split(".")):
                return False
            entry = (package / manifest["main"]).resolve()
            return entry.is_relative_to(package.resolve()) and entry.is_file() and (package / "bin/tsc").is_file()
        except (OSError, ValueError, KeyError, TypeError):
            return False

    if valid(normal):
        return normal.resolve()
    candidates = [package for package in (modules / ".pnpm").glob("typescript@*/node_modules/typescript")
                  if valid(package)]
    if len(candidates) > 1:
        raise RuntimeError("Ambiguous installed TypeScript packages; select MDA_TYPESCRIPT_ROOT")
    if candidates:
        return candidates[0].resolve()
    if normal.is_dir():
        raise RuntimeError("Installed TypeScript package has no valid version/compiler entry")
    return normal


@pytest.fixture(scope="session")
def decky_frontend_sources(request, tmp_path_factory):
    revision = request.config.getoption("--decky-baseline-revision")
    if not revision:
        return ROOT / "linux/decky/src"
    baselines = {
        "b7c1b0b": ("gaming-corners-evidence", "b7c1b0bcb9f9509ef86d296daaca8cc27d8fc9a7"),
        "de6cd15": ("gaming-native-controls-evidence", "de6cd154c3c423b8c3faf719557768cd7376e36f"),
    }
    assert revision in baselines, "unknown immutable frontend baseline"
    directory, full_revision = baselines[revision]
    evidence = ROOT / "Windows/work" / directory
    archive = evidence / f"baseline-{revision}.tar"
    assert hashlib.sha256(archive.read_bytes()).hexdigest() == (
        evidence / f"baseline-{revision}.sha256"
    ).read_text().strip()
    target = tmp_path_factory.mktemp(f"decky-immutable-{revision}")
    with tarfile.open(archive) as snapshot:
        assert snapshot.pax_headers["comment"] == full_revision
        snapshot.extractall(target, filter="data")
    return target / "linux/decky/src"
