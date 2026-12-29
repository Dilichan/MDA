"""Собрать устанавливаемый Decky-архив из готового dist/index.js."""

from __future__ import annotations

import argparse
import json
import shutil
import tempfile
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--version", required=True)
    arguments = parser.parse_args()
    if not (ROOT / "dist" / "index.js").is_file():
        raise SystemExit("Сначала соберите frontend Decky: dist/index.js отсутствует")
    arguments.output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory() as temporary:
        plugin = Path(temporary) / "MDA"
        (plugin / "dist").mkdir(parents=True)
        for name in ("plugin.json", "main.py", "README.md", "LICENSE"):
            shutil.copy2(ROOT / name, plugin / name)
        shutil.copy2(
            ROOT.parents[1] / "src" / "mediadl" / "utils" / "bounded_logging.py",
            plugin / "bounded_logging.py",
        )
        shutil.copy2(ROOT / "dist" / "index.js", plugin / "dist" / "index.js")
        package = json.loads((ROOT / "package.json").read_text(encoding="utf-8"))
        package["version"] = arguments.version
        (plugin / "package.json").write_text(
            json.dumps(package, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
        with zipfile.ZipFile(arguments.output, "w", zipfile.ZIP_DEFLATED) as archive:
            for path in sorted(plugin.rglob("*")):
                if path.is_file():
                    archive.write(path, path.relative_to(Path(temporary)))
    print(arguments.output)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
