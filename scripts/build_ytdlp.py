"""Build the pinned MDA yt-dlp component with the upstream PyInstaller wrapper.

Run with the project's native x64 CPython 3.12 environment on Windows or Linux.
All source/wheels are hash pinned in packaging/ytdlp-build.json. The build uses a temporary venv;
the calling environment and vendor cache are never modified. Only complete
artifacts, inventories, logs and provenance are copied to --output.
"""

from __future__ import annotations

import argparse
import concurrent.futures
import json
import os
import platform
import shutil
import struct
import subprocess
import sys
import tarfile
import tempfile
import venv
from datetime import UTC, datetime
from pathlib import Path
from threading import Event

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "src"), str(ROOT / "scripts")]

from vendor_integrity import digest  # noqa: E402

from mediadl.services import component_update  # noqa: E402
from mediadl.utils import processes  # noqa: E402

RUNTIME = (
    "Brotli", "certifi", "requests", "urllib3", "charset-normalizer", "idna",
    "mutagen", "pycryptodomex", "websockets", "yt-dlp-ejs",
)
EXCLUDED = ("curl_cffi", "brotlicffi")
LINUX_KEYRING = ("SecretStorage", "jeepney", "cryptography", "cffi", "pycparser")


def run(command: list[str], cwd: Path, environment: dict, log: Path, *, timeout: int = 900) -> None:
    with log.open("ab") as stream:
        stream.write(("\n$ " + " ".join(command) + "\n").encode("utf-8"))
        stream.flush()
        completed = processes.run_owned(command, cwd=cwd, env=environment, timeout=timeout)
        stream.write(completed.stdout)
        stream.write(completed.stderr)
        completed.check_returncode()


def build(lock_path: Path, output: Path) -> dict:
    lock = json.loads(lock_path.read_text(encoding="utf-8"))
    system = "windows" if sys.platform == "win32" else "linux" if sys.platform == "linux" else ""
    if (not system or platform.machine().lower() not in {"amd64", "x86_64"}
            or struct.calcsize("P") != 8 or f"{sys.version_info.major}.{sys.version_info.minor}" != lock["python_minor"]):
        raise ValueError("Build requires native x64 CPython " + lock["python_minor"] + " on Windows/Linux")
    selected = lock["platforms"][system]
    runtime = RUNTIME + (LINUX_KEYRING if system == "linux" else ())
    excluded = EXCLUDED + (() if system == "linux" else ("cffi", "_cffi_backend", "secretstorage", "cryptography"))
    output.mkdir(parents=True, exist_ok=True)
    final_log = output / f"{system}-build.log"
    # All mutable source, dependencies, PyInstaller work and runtime cache are
    # children of this one owned temporary directory; context cleanup also runs
    # on ordinary errors and KeyboardInterrupt.
    with tempfile.TemporaryDirectory(prefix="mda-ytdlp-build-") as temporary:
        work = Path(temporary)
        log = work / "build.log"
        try:
            archive = work / "source.tar.gz"
            source_input = lock["source"]
            if not component_update.download_verified(
                source_input["url"], archive, sha256=source_input["sha256"],
                size=source_input["size"], limit=source_input["size"], minimum_size=1,
            ):
                raise ValueError("Locked source download failed verification")
            source_parent = work / "source"
            source_parent.mkdir()
            with tarfile.open(archive, "r:gz") as source_archive:
                source_archive.extractall(source_parent, filter="data")
            source = source_parent / ("yt-dlp-" + lock["source"]["commit"])
            if not (source / "bundle/pyinstaller.py").is_file():
                raise ValueError("Locked source lacks the upstream build wrapper")
            wheels = work / "wheels"
            wheels.mkdir()
            stopped = Event()
            with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
                try:
                    jobs = [pool.submit(component_update.download_verified, item["url"], wheels / item["filename"],
                                        sha256=item["sha256"], size=item["size"], limit=item["size"],
                                        minimum_size=1, cancelled=stopped.is_set)
                            for item in selected["wheels"]]
                    for job in jobs:
                        if not job.result():
                            raise ValueError("Locked wheel download failed verification")
                except BaseException:
                    stopped.set()
                    raise
            requirements = work / "requirements.txt"
            requirements.write_text("".join(
                f"{item['name']}=={item['version']} --hash=sha256:{item['sha256']}\n"
                for item in selected["wheels"]
            ), encoding="utf-8")
            environment_root = work / "venv"
            venv.EnvBuilder(with_pip=False).create(environment_root)
            scripts = environment_root / ("Scripts" if system == "windows" else "bin")
            python = str(scripts / ("python.exe" if system == "windows" else "python"))
            environment = {key: value for key, value in os.environ.items()
                           if key not in {"PYTHONPATH", "PYTHONHOME", "VIRTUAL_ENV"}}
            environment.update({
                "PATH": str(scripts) + os.pathsep + os.defpath,
                "PYTHONNOUSERSITE": "1", "PYTHONDONTWRITEBYTECODE": "1",
                "PYINSTALLER_CONFIG_DIR": str(work / "pyinstaller-cache"),
                "PIP_CONFIG_FILE": os.devnull, "PIP_NO_INDEX": "1",
                "PIP_DISABLE_PIP_VERSION_CHECK": "1", "PIP_NO_CACHE_DIR": "1",
            })
            run([python, "-m", "ensurepip", "--upgrade", "--default-pip"], source, environment, log)
            run([python, "-m", "pip", "install", "--no-index", "--no-deps", "--require-hashes",
                 "--only-binary=:all:", "--find-links", str(wheels), "-r", str(requirements)],
                source, environment, log)
            run([python, "-m", "pip", "check"], source, environment, log)
            run([python, "devscripts/set-variant.py", lock["variant"], "--update-message", lock["update_hint"]],
                source, environment, log)
            run([python, "devscripts/make_lazy_extractors.py"], source, environment, log)
            command = [python, "-m", "bundle.pyinstaller", "--clean",
                       *["--exclude-module=" + name for name in excluded]]
            if system == "linux":
                command.extend("--hidden-import=" + name.lower() for name in LINUX_KEYRING)
            for name in runtime:
                command.extend(["--copy-metadata", name])
            run(command, source, environment, log)
            artifact = source / "dist" / selected["asset"]
            if not artifact.is_file():
                raise ValueError("Upstream wrapper did not produce the expected standalone artifact")
            inventory_file = work / "inventory.json"
            # This code runs only in the newly built isolated environment. It
            # reads the archive without importing or executing embedded modules.
            inspect_code = r'''
import hashlib, json, sys
from email.parser import BytesParser
from pathlib import Path
from PyInstaller.archive.readers import CArchiveReader
p = Path(sys.argv[1]); r = CArchiveReader(str(p)); pyz = r.open_embedded_archive('PYZ.pyz')
for forbidden in json.loads(sys.argv[3]):
    if any(n == forbidden or n.startswith(forbidden + '.') for n in pyz.toc):
        raise ValueError('Forbidden embedded Python dependency: ' + forbidden)
if any('curl' in n.lower() or 'brotlicffi' in n.lower() for n in r.toc):
    raise ValueError('Forbidden native curl dependency')
if sys.platform == 'linux':
    for required in ('secretstorage', 'jeepney', 'cryptography', 'cffi', 'pycparser'):
        if required not in pyz.toc:
            raise ValueError('Missing Linux keyring dependency: ' + required)
    if not any(n.startswith('_cffi_backend') and n.endswith('.so') for n in r.toc):
        raise ValueError('Missing Linux keyring native CFFI backend')
packages = {}
for n in r.toc:
    if n.endswith('METADATA'):
        md = BytesParser().parsebytes(r.extract(n)); packages[md['Name']] = md['Version']
ca = r.extract(next(n for n in r.toc if n.replace('\\', '/') == 'certifi/cacert.pem'))
brotli = next(n for n in r.toc if n.startswith('_brotli'))
value = {'packages': packages, 'modules': sorted(n for n in pyz.toc if '.' not in n),
         'Brotli_native': {'entry': brotli, 'sha256': hashlib.sha256(r.extract(brotli)).hexdigest()},
         'certifi_bundle_sha256': hashlib.sha256(ca).hexdigest(),
         'forbidden_modules_and_native_curl_absent': True}
Path(sys.argv[2]).write_text(json.dumps(value, indent=2) + '\n', encoding='utf-8')
'''
            run([python, "-c", inspect_code, str(artifact), str(inventory_file), json.dumps(excluded)],
                source, environment, log)
            inventory = json.loads(inventory_file.read_text(encoding="utf-8"))
            expected = {item["name"].lower().replace("_", "-"): item["version"]
                        for item in selected["wheels"] if item["name"] in runtime}
            actual = {name.lower().replace("_", "-"): value for name, value in inventory["packages"].items()}
            if any(actual.get(name) != value for name, value in expected.items()):
                raise ValueError("Embedded distribution metadata differs from the runtime lock")
            provenance = {
                "schema": 1, "distribution": lock["distribution"], "variant": lock["variant"],
                "upstream_version": lock["upstream_version"], "platform": system,
                "built_utc": datetime.now(UTC).isoformat(),
                "python": platform.python_version(), "build_image": os.environ.get("MDA_BUILD_IMAGE", ""),
                "source": lock["source"], "lock_sha256": digest(lock_path),
                "lock_asset": {"name": f"{system}-ytdlp-build.lock.json", "sha256": digest(lock_path)},
                "builder_sha256": digest(Path(__file__)),
                "recipe_asset": {"name": f"{system}-build_ytdlp.recipe.py", "sha256": digest(Path(__file__))},
                "wheels": selected["wheels"], "excluded_modules": list(excluded),
                "artifact": {"name": selected["asset"], "sha256": digest(artifact), "size": artifact.stat().st_size},
                "inventory": inventory,
                "behavior": "Browser impersonation through optional curl_cffi is unavailable; urllib, requests, websockets and Linux SecretStorage browser cookies retained",
            }
            # Publish only after all build and static inventory gates passed.
            shutil.copy2(artifact, output / selected["asset"])
            shutil.copy2(Path(__file__), output / provenance["recipe_asset"]["name"])
            shutil.copy2(lock_path, output / provenance["lock_asset"]["name"])
            if system == "linux":
                (output / selected["asset"]).chmod(0o755)
            (output / f"{system}-provenance.json").write_text(
                json.dumps(provenance, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            return provenance
        finally:
            if log.exists():
                shutil.copy2(log, final_log)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--lock", type=Path, default=ROOT / "packaging/ytdlp-build.json")
    parser.add_argument("--output", type=Path, required=True)
    options = parser.parse_args(argv)
    try:
        result = build(options.lock.resolve(), options.output.resolve())
    except (OSError, ValueError, KeyError, subprocess.SubprocessError) as error:
        print(f"yt-dlp component build failed: {type(error).__name__}; inspect the platform build log", file=sys.stderr)
        return 1
    print(json.dumps(result["artifact"], indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
