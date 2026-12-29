"""Inventory and audit resolved desktop/server/build Python dependencies.

The inventory follows installed dependency edges, not every package in a
developer's venv. A verified yt-dlp executable can additionally report its
embedded libraries without a URL or network extraction. Native OS libraries
are recorded separately and are not represented as audited PyPI packages.
"""

from __future__ import annotations

import argparse
import importlib.metadata as metadata
import json
import re
import subprocess
import sys
import tomllib
from collections import deque
from email.parser import BytesParser
from pathlib import Path

from packaging.markers import default_environment
from packaging.requirements import Requirement
from packaging.utils import canonicalize_name
from packaging.version import Version
from vendor_integrity import digest, is_ready

ROOT = Path(__file__).resolve().parents[1]


def installed_closure(requirements: list[str]) -> dict[str, str]:
    """Resolve installed versions and active markers, including requested extras."""
    environment = default_environment()
    pending = deque((Requirement(value), frozenset({""})) for value in requirements)
    visited: set[tuple[str, frozenset[str]]] = set()
    result: dict[str, str] = {}
    while pending:
        requirement, parent_extras = pending.popleft()
        if requirement.marker and not any(
            requirement.marker.evaluate({**environment, "extra": extra}) for extra in parent_extras
        ):
            continue
        name = canonicalize_name(requirement.name)
        extras = frozenset({"", *requirement.extras})
        distribution = metadata.distribution(name)
        if Version(distribution.version) not in requirement.specifier:
            raise ValueError(f"Installed {name} does not meet its declared requirement")
        result[name] = distribution.version
        if (name, extras) in visited:
            continue
        visited.add((name, extras))
        pending.extend((Requirement(value), extras) for value in distribution.requires or ())
    return dict(sorted(result.items()))


def embedded_ytdlp(path: Path, component: dict, vendor: Path) -> tuple[dict[str, str], dict]:
    """Probe only the exact verified executable; never process a URL or user config."""
    if not is_ready(component, vendor) or digest(path) != digest(vendor / component["files"][0]["target"]):
        raise ValueError("yt-dlp does not match the verified component cache")
    completed = subprocess.run(
        [str(path.resolve()), "--ignore-config", "--no-plugin-dirs", "--verbose", "--no-cache-dir"],
        capture_output=True, stdin=subprocess.DEVNULL, timeout=30, check=False,
    )
    # No URLs is a deliberate usage error, after the diagnostic header.
    if completed.returncode != 2:
        raise ValueError("Unexpected yt-dlp inventory result")
    output = completed.stderr.decode("utf-8", errors="replace")
    header = re.search(r"^\[debug\] Optional libraries: (.+)$", output, re.MULTILINE)
    version = re.search(r"^\[debug\] yt-dlp version \S+@([^ ]+)", output, re.MULTILINE)
    if header is None or version is None or Version(version[1]) != Version(component["version"]):
        raise ValueError("Missing or mismatched yt-dlp inventory header")
    packages = {"yt-dlp": version[1]}
    native = {}
    for value in header[1].split(", "):
        match = re.fullmatch(r"([A-Za-z0-9_]+)-([0-9][A-Za-z0-9.+_-]*)", value.strip())
        if match is None:
            raise ValueError("Unrecognised embedded library version")
        name, library_version = match.groups()
        if name == "sqlite3":
            native[name] = library_version
        else:
            name = "pycryptodomex" if name == "Cryptodome" else name
            Version(library_version)
            packages[canonicalize_name(name)] = library_version
    if component.get("distribution") == "MDA-security1":
        from PyInstaller.archive.readers import CArchiveReader

        # Optional-libraries debug output omits transitive packages such as
        # idna/charset-normalizer. Our bundle carries their actual METADATA;
        # inspect it only after the executable's pinned identity/SHA gate.
        reader = CArchiveReader(str(path))
        distributions = 0
        for entry in reader.toc:
            if not entry.endswith("METADATA"):
                continue
            data = BytesParser().parsebytes(reader.extract(entry))
            name, embedded_version = data.get("Name"), data.get("Version")
            if not name or not embedded_version:
                raise ValueError("Missing embedded distribution identity")
            name = canonicalize_name(name)
            Version(embedded_version)
            if name in packages and Version(packages[name]) != Version(embedded_version):
                raise ValueError("Conflicting embedded distribution versions")
            packages[name] = embedded_version
            distributions += 1
        if not distributions:
            raise ValueError("Missing embedded distribution metadata")
    openssl = re.search(r"\(OpenSSL ([^)]+)\)", output)
    if openssl:
        native["OpenSSL"] = openssl[1]
    return dict(sorted(packages.items())), {
        "version": version[1], "sha256": digest(path), "native_not_pypi_audited": native,
    }


def collect_inventory(
    root: Path, yt_dlp: Path | None = None, platform: str = "", *, vendor: Path | None = None,
) -> dict:
    project = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))
    server = [line.split("#", 1)[0].strip()
              for line in (root / "server/requirements.txt").read_text(encoding="utf-8").splitlines()]
    scopes = {
        "desktop": installed_closure(project["project"]["dependencies"]),
        "server": installed_closure([line for line in server if line]),
        "build": installed_closure([*project["build-system"]["requires"], "pyinstaller"]),
    }
    component_info = None
    if yt_dlp is not None:
        section = platform or ("components" if sys.platform == "win32" else "linux")
        manifest = json.loads((root / "packaging/components.json").read_text(encoding="utf-8"))
        component = next(item for item in manifest[section] if item["name"] == "yt-dlp")
        component_vendor = vendor or root / ("vendor" if section == "components" else "vendor-linux")
        scopes["yt-dlp"], component_info = embedded_ytdlp(yt_dlp, component, component_vendor)
    return {"schema": 1, "platform": sys.platform, "python": sys.version.split()[0],
            "scopes": scopes, "component": component_info,
            "coverage": "Resolved Python distributions; Qt/native OS advisories require separate review"}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--yt-dlp", type=Path)
    parser.add_argument("--vendor", type=Path, help="separate verified component cache (optional)")
    parser.add_argument("--fetch-yt-dlp", action="store_true",
                        help="fetch only the pinned component for this platform before probing")
    parser.add_argument("--audit", action="store_true")
    options = parser.parse_args(argv)
    options.output.mkdir(parents=True, exist_ok=True)
    try:
        if options.fetch_yt_dlp:
            # Reuse the existing bounded HTTPS/SHA/extraction implementation.
            sys.path.insert(0, str(ROOT))
            from linux.fetch_components import install, remember

            section = "components" if sys.platform == "win32" else "linux"
            manifest = json.loads((ROOT / "packaging/components.json").read_text(encoding="utf-8"))
            component = next(item for item in manifest[section] if item["name"] == "yt-dlp")
            vendor = options.vendor or ROOT / ("vendor" if section == "components" else "vendor-linux")
            vendor.mkdir(parents=True, exist_ok=True)
            if not is_ready(component, vendor):
                if not install(component, vendor):
                    raise ValueError("Cannot fetch verified yt-dlp")
                remember(component, vendor)
            options.yt_dlp = vendor / component["files"][0]["target"]
        inventory = collect_inventory(ROOT, options.yt_dlp, vendor=options.vendor)
        (options.output / "inventory.json").write_text(
            json.dumps(inventory, ensure_ascii=False, indent=2) + "\n", encoding="utf-8",
        )
        status = 0
        for scope, packages in inventory["scopes"].items():
            requirements = options.output / f"{scope}.txt"
            requirements.write_text("".join(f"{name}=={version}\n" for name, version in packages.items()), encoding="utf-8")
            if options.audit:
                result = subprocess.run(
                    [sys.executable, "-m", "pip_audit", "--requirement", str(requirements),
                     "--no-deps", "--disable-pip", "--format", "json", "--progress-spinner", "off",
                     "--timeout", "10", "--output", str(options.output / f"{scope}-audit.json")],
                    check=False, timeout=300,
                )
                if result.returncode:
                    status = max(status, result.returncode)
        return status
    except (OSError, ValueError, StopIteration, metadata.PackageNotFoundError, subprocess.SubprocessError) as error:
        print(f"Dependency inventory failed: {type(error).__name__}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
