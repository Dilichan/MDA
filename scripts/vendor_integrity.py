"""Identity and extracted hashes for pinned desktop components.

Used by Windows/Linux fetchers and specs; no application imports or network.
The stamp proves which verified archive supplied the files, not publisher
authenticity beyond the SHA-256 already pinned in components.json.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import tempfile
from pathlib import Path

STAMP = "integrity.json"


def digest(path: Path) -> str:
    hasher = hashlib.sha256()
    with path.open("rb") as stream:
        while chunk := stream.read(1024 * 1024):
            hasher.update(chunk)
    return hasher.hexdigest()


def identity(component: dict) -> dict:
    return {
        "name": component["name"], "version": component["version"],
        "url": component["url"], "sha256": component["sha256"].lower(),
        "archive": component["archive"],
        "files": [{"name": entry["name"], "target": entry["target"]}
                  for entry in component["files"]],
    }


def files(component: dict, vendor: Path) -> dict[str, str]:
    root = vendor.resolve()
    result: dict[str, str] = {}
    for entry in component["files"]:
        path = (root / entry["target"]).resolve()
        if path == root or not path.is_relative_to(root) or not path.is_file():
            raise ValueError("Component target is not a vendor file")
        result[entry["target"]] = digest(path)
    if not result:
        raise ValueError("Empty component")
    return result


def read_stamp(vendor: Path) -> dict:
    try:
        value = json.loads((vendor / STAMP).read_text(encoding="utf-8"))
        return value if isinstance(value, dict) else {}
    except (OSError, ValueError):
        return {}


def is_ready(component: dict, vendor: Path) -> bool:
    try:
        record = read_stamp(vendor).get(component["name"], {})
        return (
            isinstance(record, dict) and record.get("identity") == identity(component)
            and record.get("files") == files(component, vendor)
        )
    except (OSError, ValueError, KeyError, TypeError):
        return False


def remember(component: dict, vendor: Path, archive: Path) -> None:
    if digest(archive) != component["sha256"].lower():
        raise ValueError("Archive does not match pinned SHA-256")
    # Hash after extraction; an interrupted/mixed extraction never gets a
    # matching identity merely because all expected filenames exist.
    record = {"identity": identity(component), "files": files(component, vendor)}
    stamp = read_stamp(vendor)
    stamp[component["name"]] = record
    vendor.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(dir=vendor, prefix=".integrity-", suffix=".tmp")
    temporary = Path(name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as stream:
            json.dump(stamp, stream, ensure_ascii=False, indent=2)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        temporary.replace(vendor / STAMP)
    finally:
        temporary.unlink(missing_ok=True)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--manifest", type=Path, required=True)
    parser.add_argument("--vendor", type=Path, required=True)
    parser.add_argument("--component", default="")
    parser.add_argument("--archive", type=Path)
    options = parser.parse_args(argv)
    try:
        manifest = json.loads(options.manifest.read_text(encoding="utf-8"))
        components = [component for component in manifest["components"]
                      if not options.component or component["name"] == options.component]
        if not components:
            return 1
        if options.archive is not None:
            if len(components) != 1:
                raise ValueError("One component is required for recording")
            remember(components[0], options.vendor, options.archive)
        return 0 if all(is_ready(component, options.vendor) for component in components) else 1
    except (OSError, ValueError, KeyError, TypeError):
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
