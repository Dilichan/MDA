"""Desktop publishing preserves signed Windows/Linux assets and rejects retired CLI input."""

from __future__ import annotations

import base64
import importlib.util
import json
import sys
from pathlib import Path

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from mediadl.utils import processes

ROOT = Path(__file__).resolve().parents[2]
PUBLISHER_SOURCE = None


def _publisher():
    spec = importlib.util.spec_from_file_location(
        "publish_release_desktop", ROOT / "scripts" / "publish_release.py"
    )
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _release(tmp_path, monkeypatch):
    """An isolated dry run uses no real release key, repository, or network."""
    script = _publisher()
    key = Ed25519PrivateKey.generate()
    public = key.public_key().public_bytes(
        serialization.Encoding.Raw, serialization.PublicFormat.Raw
    )
    monkeypatch.setattr(script, "ROOT", tmp_path)
    monkeypatch.setattr(script, "load_key", lambda: key)
    monkeypatch.setattr(script.app_update, "PUBLIC_KEY", base64.b64encode(public).decode())
    monkeypatch.setattr(script.mediadl, "__version__", "9.8.7")
    packaging = tmp_path / "packaging"
    packaging.mkdir()
    (packaging / "build_number.txt").write_text("42\n", encoding="utf-8")
    (packaging / "release.json").write_text("{}\n", encoding="utf-8")
    setup = tmp_path / "MDA-Setup-9.8.7.42.exe"
    setup.write_bytes(b"MZ" * 100)
    return script, setup


def test_desktop_dry_run_publishes_only_windows_linux_assets(tmp_path, monkeypatch, capsys):
    script, setup = _release(tmp_path, monkeypatch)
    linux = tmp_path / "linux"
    linux.mkdir()
    (linux / "version.properties").write_text(
        "linuxVersion=0.2.0\nlinuxBuild=4\n", encoding="utf-8"
    )
    appimage = tmp_path / "MDA-Windows-9.8.7.42-Linux-0.2.0.4-x86_64.AppImage"
    installer = tmp_path / "MDA-Windows-9.8.7.42-Linux-0.2.0.4-x86_64.run"
    appimage.write_bytes(b"ELF" * 100)
    installer.write_bytes(b"ELF" * 100)
    assert script.main([
        "--setup", str(setup), "--appimage", str(appimage),
        "--linux-installer", str(installer), "--dry-run",
    ]) == 0
    manifest = json.loads(capsys.readouterr().out)
    assert set(manifest) == {"schema", "published", "windows", "linux"}
    assert manifest["windows"]["url"].endswith(setup.name)
    assert manifest["linux"]["url"].endswith(appimage.name)
    assert manifest["linux"]["installer"]["url"].endswith(installer.name)
    readme = script.readme(manifest)
    assert "Windows" in readme and "Linux и SteamOS" in readme
    assert setup.name in readme and installer.name in readme
    assert appimage.name not in readme and ".apk" not in readme


def test_automatic_publish_and_ci_keep_supported_platforms():
    build = (ROOT / "scripts" / "build.ps1").read_text(encoding="utf-8")
    publish = build.split("# ---------------------------------------------------------------- 8. публикация", 1)[1]
    assert "if ($Publish)" in publish
    assert "build_linux.ps1" in publish
    assert "publish_release.py" in publish
    checks = (ROOT / ".github" / "workflows" / "checks.yml").read_text(encoding="utf-8")
    assert "runs-on: windows-latest" in checks
    assert "  linux:" in checks and "  decky:" in checks


def test_retired_platform_sources_and_builder_are_absent():
    assert not (ROOT / "Android").exists()
    assert not (ROOT / "scripts" / "build_android.ps1").exists()
    release = json.loads((ROOT / "packaging" / "release.json").read_text(encoding="utf-8"))
    assert "androidCertificateSha256" not in release


def test_cli_rejects_retired_artifact_before_key_or_network(tmp_path):
    setup, artifact, touched = tmp_path / "setup.exe", tmp_path / "retired-release.apk", tmp_path / "touched"
    setup.write_bytes(b"MZ-owned-test")
    artifact.write_bytes(b"PK-owned-test")
    packaging = tmp_path / "packaging"
    packaging.mkdir()
    (packaging / "release.json").write_text("{}\n", encoding="utf-8")
    wrapper = '''import importlib.util, pathlib, sys
source, repository, temporary, setup, artifact, marker = map(pathlib.Path, sys.argv[1:])
sys.path[:0] = [str(repository / 'src'), str(repository / 'scripts')]
spec = importlib.util.spec_from_file_location('publisher_cli_boundary', source)
module = importlib.util.module_from_spec(spec)
module.__file__ = str(repository / 'scripts/publish_release.py')
spec.loader.exec_module(module)
module.ROOT = temporary
module.KEY_FILE = temporary / 'never-open-a-key'
module.RELEASE_REPO_DIR = temporary / 'never-publish'
def blocked(name):
    def call(*args, **kwargs):
        marker.write_text(name, encoding='utf-8')
        print('BLOCKED_SIDE_EFFECT:' + name, flush=True)
        raise SystemExit(91)
    return call
module.load_key = blocked('key')
module.create_key = blocked('create-key')
module.run = blocked('external-command')
module.gh_executable = blocked('network-cli')
module.verify_android_release = blocked('retired-artifact-verification')
sys.argv = ['publish_release.py', '--setup', str(setup), '--apk', str(artifact), '--dry-run']
raise SystemExit(module.main())
'''
    result = processes.run_owned([
        sys.executable, "-c", wrapper, str(PUBLISHER_SOURCE or ROOT / "scripts/publish_release.py"),
        str(ROOT), str(tmp_path), str(setup), str(artifact), str(touched),
    ], text=True, encoding="utf-8", timeout=10, **processes.quiet_kwargs())
    assert result.returncode == 2, (result.returncode, result.stdout, result.stderr)
    assert "unrecognized arguments" in result.stderr and "--apk" in result.stderr
    assert not touched.exists() and "BLOCKED_SIDE_EFFECT" not in result.stdout
    assert setup.read_bytes() == b"MZ-owned-test" and artifact.read_bytes() == b"PK-owned-test"
