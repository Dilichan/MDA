"""Pinned secure yt-dlp, removal of legacy overrides and actual bundle checks."""

from __future__ import annotations

import contextlib
import hashlib
import importlib.util
import json
import re
import subprocess
import sys
import threading
from email.parser import BytesParser
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest
from packaging.utils import canonicalize_name
from packaging.version import Version

from mediadl.downloader import ytdlp_cli
from mediadl.services import components
from mediadl.utils import paths
from tests.unit.test_security_boundaries import load_security_source

ROOT = Path(__file__).resolve().parents[2]
FLOORS = {"brotli": "1.2.1", "certifi": "2026.10.19", "urllib3": "2.8.0"}
# Brotli-compressed HTML with one local video; no Brotli package is needed
# in the test runner. The supplied native executable must decode it itself.
BROTLI_HTML = bytes.fromhex(
    "1b6000a08c9354fd3d4cdd96ea39dd17f340b1f4235804c7e55a3c4dd08c0387ee25c0341fd0602e030f59c9f62954c"
    "30b0dc27734e919ff6cb13bcb0181147f734dcf087a2a5378abf27d6068c0fa6300"
)


@pytest.fixture
def component_manifest(request):
    revision = request.config.getoption("--security-baseline-revision")
    raw = subprocess.run(
        ["git", "show", f"{revision}:packaging/components.json"], cwd=ROOT,
        check=True, capture_output=True,
    ).stdout if revision else (ROOT / "packaging/components.json").read_bytes()
    return json.loads(raw)


@pytest.mark.parametrize("section,asset", [("components", "yt-dlp.exe"), ("linux", "yt-dlp_linux")])
def test_both_platforms_pin_the_security_bundle_without_an_upstream_update_source(
    component_manifest, section, asset,
):
    item = next(value for value in component_manifest[section] if value["name"] == "yt-dlp")
    assert not item.get("свежее"), "an upstream refresh can restore vulnerable native Brotli"
    assert item.get("закреплён"), "the security pin must explain why updates use MDA releases"
    assert "/releases/download/yt-dlp-2026.10.21-mda1/" in item["url"]
    assert item["url"].startswith("https://github.com/") and item["url"].endswith("/" + asset)
    assert item["version"] == "2026.10.21" and item["archive"] == "file"
    assert re.fullmatch(r"[a-f0-9]{64}", item["sha256"])


@pytest.mark.parametrize("cached_relation", ["same", "higher"])
def test_security_pin_drops_recorded_same_or_newer_legacy_override_and_resolves_bundled(
    request, tmp_path, monkeypatch, component_manifest, cached_relation,
):
    cu = load_security_source(
        request, tmp_path, monkeypatch, "src/mediadl/services/component_update.py",
        "mediadl.services.security_component_update",
    )
    project = tmp_path / "project"
    (project / "packaging").mkdir(parents=True)
    (project / "packaging/components.json").write_text(json.dumps(component_manifest), encoding="utf-8")
    monkeypatch.setattr(paths, "project_root", lambda: project)
    monkeypatch.setattr(paths, "is_frozen", lambda: False)
    section = "components" if sys.platform == "win32" else "linux"
    vendor = project / ("vendor" if section == "components" else "vendor-linux")
    item = next(value for value in cu.manifest() if value["name"] == "yt-dlp")
    cached_version = item["version"] if cached_relation == "same" else "9999.01.01"
    bundled = vendor / item["files"][0]["target"]
    bundled.parent.mkdir(parents=True)
    bundled.write_bytes(b"fixture secure bundled executable")
    cu.bin_dir().mkdir(parents=True)
    cached = cu.bin_dir() / Path(item["files"][0]["target"]).name
    cached.write_bytes(b"fixture old upstream executable with native Brotli 1.2.0")
    assert cu.remember_version("yt-dlp", cached_version)
    control_versions = {}
    controls = []
    # Linux currently pins all its components. Windows has genuinely active
    # FFmpeg/Deno updates; use the actual policy of each native manifest.
    for active in cu.manifest():
        if active["name"] == "yt-dlp" or not active.get("свежее"):
            continue
        for entry in active["files"]:
            control = cu.bin_dir() / Path(entry["target"]).name
            control.write_bytes(b"fixture valid unrelated active update")
            controls.append(control)
        control_versions[active["name"]] = "9999.1.1"
        assert cu.remember_version(active["name"], "9999.1.1")
    if section == "components":
        assert "deno" in control_versions, "the native active-update control disappeared"
    sentinel = cu.bin_dir() / "unowned-data.bin"
    sentinel.write_bytes(b"unowned sentinel")
    assert cu.installed_versions() == {"yt-dlp": cached_version, **control_versions}
    assert components.ytdlp_path() == cached.resolve(), "the legacy override never had precedence"

    def forbidden(*_args, **_kwargs):
        pytest.fail("security pin migration launched a program or requested update metadata")

    monkeypatch.setattr(cu, "fit_for_us", forbidden)
    monkeypatch.setattr(cu, "works", forbidden)
    monkeypatch.setattr(cu, "_ask_json", forbidden)
    monkeypatch.setattr(cu, "_ask_text", forbidden)
    assert cu.drop_broken() == [cached.name]
    assert not cached.exists()
    assert components.ytdlp_path() == bundled.resolve()
    assert cu.installed_versions() == control_versions
    assert all(control.read_bytes() == b"fixture valid unrelated active update" for control in controls)
    assert sentinel.read_bytes() == b"unowned sentinel"
    assert cu.current_version(item) == item["version"]
    assert cu.look_for_update(item) is None
    assert cu.drop_broken() == [], "a repeated launch must not remove unrelated updated components"


@pytest.fixture
def secure_artifact(request, component_manifest):
    supplied = request.config.getoption("--secure-ytdlp-artifact")
    if not supplied:
        pytest.skip("no native build artifact supplied; this does not verify the bundled dependency closure")
    binary = Path(supplied).resolve(strict=True)
    section = "components" if sys.platform == "win32" else "linux"
    item = next(value for value in component_manifest[section] if value["name"] == "yt-dlp")
    assert hashlib.sha256(binary.read_bytes()).hexdigest() == item["sha256"], "artifact differs from the shipping manifest"
    return binary, item


def test_built_archive_metadata_and_native_closure_exclude_optional_old_decoders(secure_artifact):
    from PyInstaller.archive.readers import CArchiveReader

    binary, _item = secure_artifact
    archive = CArchiveReader(str(binary))
    names = set(archive.toc)
    for name, entry in archive.toc.items():
        if entry[-1] == "z":
            names.update(archive.open_embedded_archive(name).toc)
    forbidden = [name for name in names if any(
        value in name.lower() for value in ("curl_cffi", "brotlicffi", "libcurl", "libbrotli")
    )]
    assert forbidden == [], f"additional native HTTP/Brotli closure remains: {sorted(forbidden)}"
    native_brotli = [name for name in archive.toc if Path(name).name.startswith("_brotli")
                     and Path(name).suffix in {".pyd", ".so"}]
    assert len(native_brotli) == 1, "the bundle must contain exactly the audited Brotli native extension"
    distributions = {}
    for name in archive.toc:
        if name.replace("\\", "/").endswith(".dist-info/METADATA"):
            metadata = BytesParser().parsebytes(archive.extract(name))
            distributions[canonicalize_name(metadata["Name"])] = metadata["Version"]
    for package, floor in FLOORS.items():
        assert package in distributions, f"actual archive lacks {package} distribution metadata"
        assert Version(distributions[package]) >= Version(floor), distributions
    assert not {"curl-cffi", "brotlicffi"} & distributions.keys()
    if sys.platform == "linux":
        # CFFI is required by the existing Linux Secret Service dependency
        # closure. Its presence alone does not add an alternate Brotli decoder.
        required = {"secretstorage", "jeepney", "cryptography", "cffi", "pycparser"}
        assert required <= distributions.keys(), "Linux browser-keyring support was removed"
        lock = json.loads((ROOT / "packaging/ytdlp-build.json").read_text(encoding="utf-8"))
        locked_versions = {
            canonicalize_name(wheel["name"]): wheel["version"]
            for wheel in lock["platforms"]["linux"]["wheels"]
        }
        assert {name: distributions[name] for name in required} == {
            name: locked_versions[name] for name in required
        }
        assert {"secretstorage", "jeepney", "cryptography", "cffi"} <= names
        assert any(Path(name).name.startswith("_cffi_backend") and name.endswith(".so")
                   for name in archive.toc)
        assert any("cryptography/hazmat/bindings/_rust" in name.replace("\\", "/")
                   and name.endswith(".so") for name in archive.toc)
    else:
        assert "cffi" not in distributions
        assert not any("_cffi_backend" in name for name in names)


def test_built_provenance_binds_locked_source_wheels_actual_recipe_and_native_bytes(secure_artifact):
    from PyInstaller.archive.readers import CArchiveReader

    binary, item = secure_artifact
    platform = "windows" if sys.platform == "win32" else "linux"
    provenance = json.loads((binary.parent / f"{platform}-provenance.json").read_text(encoding="utf-8"))
    lock_file = ROOT / "packaging/ytdlp-build.json"
    lock = json.loads(lock_file.read_text(encoding="utf-8"))
    archived_lock = provenance["lock_asset"]
    archived_lock_file = binary.parent / archived_lock["name"]
    assert Path(archived_lock["name"]).name == archived_lock["name"]
    assert archived_lock["sha256"] == provenance["lock_sha256"]
    assert hashlib.sha256(archived_lock_file.read_bytes()).hexdigest() == provenance["lock_sha256"]
    historical_inputs = json.loads(archived_lock_file.read_text(encoding="utf-8"))
    assert historical_inputs["source"] == lock["source"]
    assert historical_inputs["platforms"][platform] == lock["platforms"][platform]
    assert provenance["source"] == lock["source"]
    assert re.fullmatch(r"[a-f0-9]{40}", provenance["source"]["commit"])
    assert provenance["source"]["commit"] in provenance["source"]["url"]
    assert provenance["wheels"] == lock["platforms"][platform]["wheels"]
    assert provenance["distribution"] == lock["distribution"]
    assert provenance["variant"] == lock["variant"] == item["distribution"]
    assert provenance["upstream_version"] == item["version"] == lock["upstream_version"]
    assert provenance["python"].startswith(lock["python_minor"] + ".")
    assert provenance["artifact"] == {
        "name": binary.name, "sha256": item["sha256"], "size": binary.stat().st_size,
    }
    # The current builder may have undergone unrelated controller refactoring.
    # The archived recipe is the exact input that produced these bytes.
    recipe = binary.parent / provenance["recipe_asset"]["name"]
    assert recipe.name == provenance["recipe_asset"]["name"]
    assert provenance["recipe_asset"] == {"name": recipe.name, "sha256": provenance["builder_sha256"]}
    assert hashlib.sha256(recipe.read_bytes()).hexdigest() == provenance["builder_sha256"]
    archive = CArchiveReader(str(binary))
    native = provenance["inventory"]["Brotli_native"]
    assert native["entry"] in archive.toc
    assert hashlib.sha256(archive.extract(native["entry"])).hexdigest() == native["sha256"]


def test_built_executable_reports_fixed_embedded_libraries_through_the_real_auditor(
    secure_artifact, tmp_path, monkeypatch,
):
    monkeypatch.syspath_prepend(str(ROOT / "scripts"))
    import vendor_integrity

    binary, item = secure_artifact
    spec = importlib.util.spec_from_file_location("mda_security_bundle_auditor", ROOT / "scripts/audit_dependencies.py")
    assert spec is not None and spec.loader is not None
    audit = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(audit)
    vendor = tmp_path / "vendor"
    staged = vendor / item["files"][0]["target"]
    staged.parent.mkdir(parents=True)
    staged.write_bytes(binary.read_bytes())
    staged.chmod(0o700)
    vendor_integrity.remember(item, vendor, binary)
    packages, info = audit.embedded_ytdlp(staged, item, vendor)
    assert Version(packages["yt-dlp"]) == Version(item["version"])
    assert info["sha256"] == item["sha256"]
    for package, floor in FLOORS.items():
        assert Version(packages[package]) >= Version(floor), packages
    assert packages["idna"] and packages["charset-normalizer"], "debug header omitted real transitive distributions"
    assert not {"curl-cffi", "brotlicffi"} & packages.keys()
    if sys.platform == "linux":
        assert {"secretstorage", "jeepney", "cryptography", "cffi", "pycparser"} <= packages.keys()
    else:
        assert "cffi" not in packages


@pytest.mark.skipif(sys.platform != "linux", reason="GNOME keyring is a Linux dependency")
def test_linux_built_executable_imports_its_gnome_keyring_dependency_closure(secure_artifact):
    binary, _item = secure_artifact
    lock = json.loads((ROOT / "packaging/ytdlp-build.json").read_text(encoding="utf-8"))
    locked_versions = {
        canonicalize_name(wheel["name"]): wheel["version"]
        for wheel in lock["platforms"]["linux"]["wheels"]
    }
    completed = subprocess.run(
        [str(binary), "--ignore-config", "--no-plugin-dirs", "--verbose", "--no-cache-dir"],
        stdin=subprocess.DEVNULL, capture_output=True, timeout=30, check=False,
    )
    assert completed.returncode == 2, "the no-URL inventory must finish with a usage error"
    output = completed.stderr.decode("utf-8", errors="replace")
    header = re.search(r"^\[debug\] Optional libraries: (.+)$", output, re.MULTILINE)
    assert header is not None, output
    # This is the executable's runtime import result, independently of the
    # METADATA union used by the auditor. Importing SecretStorage traverses its
    # Jeepney and cryptography implementation; no real user D-Bus is contacted.
    assert f"secretstorage-{locked_versions['secretstorage']}" in header[1].lower().split(", "), output
    assert not any(value in header[1].lower() for value in ("curl_cffi", "brotlicffi"))


def test_built_executable_handles_mda_metadata_and_a_byte_exact_local_download(
    secure_artifact, tmp_path, monkeypatch,
):
    from mediadl.config.settings import AppSettings

    binary, _item = secure_artifact
    media = (ROOT / "tests/media/mda_room_sample.mp4").read_bytes()
    requests = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            requests.append(self.path)
            if self.path == "/brotli.html":
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Encoding", "br")
                self.send_header("Content-Length", str(len(BROTLI_HTML)))
                self.end_headers()
                self.wfile.write(BROTLI_HTML)
                return
            if self.path != "/mda_room_sample.mp4":
                self.send_error(404)
                return
            self.send_response(200)
            self.send_header("Content-Type", "video/mp4")
            self.send_header("Content-Length", str(len(media)))
            self.end_headers()
            # Generic metadata intentionally closes its body early.
            with contextlib.suppress(BrokenPipeError, ConnectionResetError):
                self.wfile.write(media)

        def log_message(self, *_args):
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    worker = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
    worker.start()
    monkeypatch.setattr(components, "ytdlp_path", lambda: binary)
    monkeypatch.setattr(components, "deno_path", lambda: None)
    settings = AppSettings()
    url = f"http://127.0.0.1:{server.server_port}/mda_room_sample.mp4"
    output = tmp_path / "downloaded.mp4"
    try:
        safe_extra = ("--no-plugin-dirs", "--no-cache-dir", "--proxy", "")
        info = ytdlp_cli.describe_link(url, settings, extra=safe_extra)
        assert info["id"] == "mda_room_sample" and info["ext"] == "mp4"
        assert info["url"] == url and info.get("title")
        brotli_info = ytdlp_cli.describe_link(
            url.rsplit("/", 1)[0] + "/brotli.html", settings, extra=safe_extra,
        )
        assert "MDA Brotli control" in brotli_info["title"]
        assert brotli_info.get("url") == url or any(
            value.get("url") == url for value in brotli_info.get("formats", [])
        )
        done = ytdlp_cli.run([
            *ytdlp_cli.base_arguments(settings), *safe_extra, "--no-progress",
            *ytdlp_cli.fresh_report(tmp_path), "--output", str(output), "--", url,
        ], timeout=60)
        assert done.returncode == 0, done.stderr
        assert output.read_bytes() == media
        reported, title = ytdlp_cli.reported_file(tmp_path)
        assert reported is not None and reported.resolve() == output.resolve() and title
        assert requests.count("/mda_room_sample.mp4") >= 2 and "/brotli.html" in requests
    finally:
        server.shutdown()
        server.server_close()
        worker.join(2)
        assert not worker.is_alive()
