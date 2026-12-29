"""Resolved inventory, trusted embedded probes and fail-closed audit results."""

from __future__ import annotations

import hashlib
import importlib.util
import json
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture
def audit_tool(request, tmp_path, monkeypatch):
    revision = request.config.getoption("--security-baseline-revision")
    script = ROOT / "scripts/audit_dependencies.py"
    if revision:
        result = subprocess.run(
            ["git", "show", f"{revision}:scripts/audit_dependencies.py"], cwd=ROOT,
            capture_output=True,
        )
        assert result.returncode == 0, "baseline has no dependency inventory/audit gate"
        script = tmp_path / "audit_dependencies.py"
        script.write_bytes(result.stdout)
    monkeypatch.syspath_prepend(str(ROOT / "scripts"))
    spec = importlib.util.spec_from_file_location("mda_security_dependency_audit", script)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, module)
    spec.loader.exec_module(module)
    return module


def _installed(monkeypatch, audit_tool, distributions):
    def distribution(name):
        version, requires = distributions[name]
        return SimpleNamespace(version=version, requires=requires)
    monkeypatch.setattr(audit_tool.metadata, "distribution", distribution)


def test_inventory_follows_runtime_edges_markers_extras_and_cycles(audit_tool, monkeypatch):
    _installed(monkeypatch, audit_tool, {
        "root-app": ("1.0", ["child>=2", "extra-lib; extra == 'net'", "never; sys_platform == 'unreleased'", "root-app[net]>=1"]),
        "child": ("2.1", []), "extra-lib": ("3.0", ["child>=2"]),
        "unused-development-tool": ("9.0", []),
    })
    assert audit_tool.installed_closure(["Root_App[net]>=1"]) == {
        "child": "2.1", "extra-lib": "3.0", "root-app": "1.0",
    }
    with pytest.raises(ValueError):
        audit_tool.installed_closure(["child>=3"])


def test_inventory_keeps_desktop_server_and_build_scopes_separate(audit_tool, tmp_path, monkeypatch):
    root = tmp_path / "project"
    root.mkdir()
    (root / "server").mkdir()
    (root / "pyproject.toml").write_text(
        '[project]\ndependencies=["desktop-core>=1"]\n'
        '[build-system]\nrequires=["setuptools>=84"]\n',
    )
    (root / "server/requirements.txt").write_text("# service\naiohttp>=3.14.4,<3.15 # patched parser\n")
    _installed(monkeypatch, audit_tool, {
        "desktop-core": ("1.0", ["shared>=2"]), "shared": ("2.0", []),
        "aiohttp": ("3.14.5", ["http-parser>=3"]), "http-parser": ("3.0", []),
        "setuptools": ("84.2.1", []), "pyinstaller": ("6.22.3", ["shared>=2"]),
    })
    collect = getattr(audit_tool, "collect_inventory", None) or audit_tool.collect
    scopes = collect(root)["scopes"]
    assert scopes == {
        "desktop": {"desktop-core": "1.0", "shared": "2.0"},
        "server": {"aiohttp": "3.14.5", "http-parser": "3.0"},
        "build": {"pyinstaller": "6.22.3", "setuptools": "84.2.1", "shared": "2.0"},
    }


def test_embedded_probe_requires_verified_identity_and_never_extracts_a_url(audit_tool, tmp_path, monkeypatch):
    import vendor_integrity

    archive = tmp_path / "archive"
    archive.write_bytes(b"fixture pinned archive")
    vendor = tmp_path / "vendor"
    executable = vendor / "yt-dlp/yt-dlp"
    executable.parent.mkdir(parents=True)
    executable.write_bytes(b"fixture binary")
    component = {
        "name": "yt-dlp", "version": "2026.08.19", "url": "https://example.invalid/yt-dlp",
        "sha256": hashlib.sha256(archive.read_bytes()).hexdigest(), "archive": "file",
        "files": [{"name": "yt-dlp", "target": "yt-dlp/yt-dlp"}],
    }
    vendor_integrity.remember(component, vendor, archive)
    calls = []

    def probe(argv, **kwargs):
        calls.append(argv)
        assert argv == [str(executable.resolve()), "--ignore-config", "--no-plugin-dirs", "--verbose", "--no-cache-dir"]
        assert kwargs == {"capture_output": True, "timeout": 30, "check": False, "stdin": subprocess.DEVNULL}
        return subprocess.CompletedProcess(argv, 2, b"", (
            b"[debug] yt-dlp version stable@2026.08.19 from fixture\n"
            b"[debug] Optional libraries: Brotli-1.2.0, certifi-2026.07.22, Cryptodome-3.23.0, sqlite3-3.50.0, urllib3-2.7.0\n"
        ))

    monkeypatch.setattr(audit_tool.subprocess, "run", probe)
    packages, info = audit_tool.embedded_ytdlp(executable, component, vendor)
    assert packages == {"brotli": "1.2.0", "certifi": "2026.07.22", "pycryptodomex": "3.23.0", "urllib3": "2.7.0", "yt-dlp": "2026.08.19"}
    assert info["native_not_pypi_audited"] == {"sqlite3": "3.50.0"}
    executable.write_bytes(b"changed binary")
    with pytest.raises(ValueError):
        audit_tool.embedded_ytdlp(executable, component, vendor)
    assert len(calls) == 1, "an unverified executable was launched before the trust gate"


def _custom_bundle(audit_tool, tmp_path, monkeypatch, entries):
    import vendor_integrity
    from PyInstaller.archive import readers

    vendor = tmp_path / "vendor"
    executable = vendor / "yt-dlp/yt-dlp"
    executable.parent.mkdir(parents=True)
    executable.write_bytes(b"fixture exact custom bundle")
    component = {
        "name": "yt-dlp", "version": "2026.10.21", "distribution": "MDA-security1",
        "url": "https://example.invalid/secure", "archive": "file",
        "sha256": hashlib.sha256(executable.read_bytes()).hexdigest(),
        "files": [{"name": "yt-dlp", "target": "yt-dlp/yt-dlp"}],
    }
    vendor_integrity.remember(component, vendor, executable)
    calls = {"probe": 0, "archive": 0}

    def probe(argv, **kwargs):
        calls["probe"] += 1
        assert argv == [str(executable.resolve()), "--ignore-config", "--no-plugin-dirs", "--verbose", "--no-cache-dir"]
        assert kwargs == {"capture_output": True, "timeout": 30, "check": False, "stdin": subprocess.DEVNULL}
        return subprocess.CompletedProcess(argv, 2, b"", (
            b"[debug] yt-dlp version stable@2026.10.21 from fixture\n"
            b"[debug] Optional libraries: Brotli-1.2.1, certifi-2026.10.19, urllib3-2.8.0\n"
        ))

    class Archive:
        def __init__(self, path):
            assert path == str(executable)
            calls["archive"] += 1
            self.toc = dict.fromkeys(entries)

        def extract(self, name):
            return entries[name]

    monkeypatch.setattr(audit_tool.subprocess, "run", probe)
    monkeypatch.setattr(readers, "CArchiveReader", Archive)
    return executable, component, vendor, calls


def test_custom_bundle_audits_transitive_metadata_after_identity_gate(audit_tool, tmp_path, monkeypatch):
    executable, component, vendor, calls = _custom_bundle(audit_tool, tmp_path, monkeypatch, {
        "Brotli-1.2.1.dist-info/METADATA": b"Name: Brotli\nVersion: 1.2.1\n",
        "idna-3.20.dist-info/METADATA": b"Name: idna\nVersion: 3.20\n",
        "charset_normalizer-3.5.2.dist-info/METADATA": b"Name: charset_normalizer\nVersion: 3.5.2\n",
    })
    packages, _info = audit_tool.embedded_ytdlp(executable, component, vendor)
    assert packages == {
        "brotli": "1.2.1", "certifi": "2026.10.19", "urllib3": "2.8.0", "yt-dlp": "2026.10.21",
        "idna": "3.20", "charset-normalizer": "3.5.2",
    }
    assert calls == {"probe": 1, "archive": 1}
    executable.write_bytes(b"changed custom bundle")
    with pytest.raises(ValueError):
        audit_tool.embedded_ytdlp(executable, component, vendor)
    assert calls == {"probe": 1, "archive": 1}, "untrusted bytes reached a CLI or archive reader"


@pytest.mark.parametrize("entries", [
    {},
    {"broken.dist-info/METADATA": b"Version: 1.2.1\n"},
    {"broken.dist-info/METADATA": b"Name: Brotli\n"},
    {"Brotli-1.2.0.dist-info/METADATA": b"Name: Brotli\nVersion: 1.2.0\n"},
    {"one.dist-info/METADATA": b"Name: idna\nVersion: 3.20\n",
     "two.dist-info/METADATA": b"Name: idna\nVersion: 3.19\n"},
])
def test_custom_bundle_refuses_empty_malformed_or_conflicting_metadata(
    audit_tool, tmp_path, monkeypatch, entries,
):
    executable, component, vendor, _calls = _custom_bundle(audit_tool, tmp_path, monkeypatch, entries)
    with pytest.raises(ValueError):
        audit_tool.embedded_ytdlp(executable, component, vendor)


@pytest.mark.parametrize("version,status", [("1.2.0", 1), ("1.2.1", 0)])
def test_vulnerable_audit_result_refuses_gate_and_preserves_inventory(
    audit_tool, tmp_path, monkeypatch, version, status,
):
    def collect(*_args, **_kwargs):
        return {"schema": 1, "scopes": {"yt-dlp": {"brotli": version}}}

    monkeypatch.setattr(audit_tool, "collect_inventory" if hasattr(audit_tool, "collect_inventory") else "collect", collect)
    calls = []

    def audit(argv, **kwargs):
        calls.append(argv)
        assert argv[:3] == [sys.executable, "-m", "pip_audit"]
        requirements = Path(argv[argv.index("--requirement") + 1])
        assert requirements.read_text() == f"brotli=={version}\n"
        output = Path(argv[argv.index("--output") + 1])
        output.write_text(json.dumps({"dependencies": [{"name": "brotli", "version": version,
            "vulns": [{"id": "GHSA-9v8h-qqgm-4m35"}] if status else []}]}))
        assert kwargs == {"check": False, "timeout": 300}
        return subprocess.CompletedProcess(argv, status)

    monkeypatch.setattr(audit_tool.subprocess, "run", audit)
    output = tmp_path / "evidence"
    assert audit_tool.main(["--output", str(output), "--audit"]) == status
    assert json.loads((output / "inventory.json").read_text())["scopes"]["yt-dlp"]["brotli"] == version
    assert (output / "yt-dlp-audit.json").is_file() and len(calls) == 1
