"""The MDA plugin bounds its file within Decky's real logger contract."""

from __future__ import annotations

import asyncio
import importlib.util
import io
import logging
import os
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[2]
FILE_LIMIT = 1024 * 1024


@pytest.fixture
def plugin_archive(tmp_path, monkeypatch):
    """Check a supplied release ZIP or use the real packager in an isolated tree."""
    release_archive = os.environ.get("MDA_DECKY_TEST_ARCHIVE")
    if release_archive:
        artifact = Path(release_archive).resolve()
        assert artifact.is_file(), f"Decky archive is missing: {artifact}"
        return artifact
    source = tmp_path / "source"
    plugin_source = source / "linux" / "decky"
    plugin_source.mkdir(parents=True)
    for name in ("plugin.json", "main.py", "README.md", "LICENSE", "package.json"):
        shutil.copy2(ROOT / "linux" / "decky" / name, plugin_source / name)
    revision = os.environ.get("MDA_DECKY_BACKEND_REVISION")
    if revision:
        previous = subprocess.run(
            ["git", "show", f"{revision}:linux/decky/main.py"], cwd=ROOT,
            capture_output=True, timeout=15, check=True,
        )
        (plugin_source / "main.py").write_bytes(previous.stdout)
    (plugin_source / "dist").mkdir()
    (plugin_source / "dist" / "index.js").write_text("// isolated frontend fixture\n", encoding="utf-8")
    shared_source = ROOT / "src" / "mediadl" / "utils" / "bounded_logging.py"
    if shared_source.is_file():
        target = source / "src" / "mediadl" / "utils" / shared_source.name
        target.parent.mkdir(parents=True)
        shutil.copy2(shared_source, target)
    spec = importlib.util.spec_from_file_location("mda_decky_packager_test", ROOT / "linux/decky/build_plugin.py")
    assert spec is not None and spec.loader is not None
    builder = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(builder)
    monkeypatch.setattr(builder, "ROOT", plugin_source)
    archive_path = tmp_path / "MDA.zip"
    monkeypatch.setattr(sys, "argv", ["build_plugin.py", "--output", str(archive_path), "--version", "0.0.0-test"])
    assert builder.main() == 0
    return archive_path


@pytest.fixture
def decky_logging(tmp_path, monkeypatch, plugin_archive):
    directory = tmp_path / "decky" / "logs" / "MDA"
    directory.mkdir(parents=True)
    for number in range(4):
        (directory / f"2026-10-14 14.00.{number:02d}.log").write_bytes(
            b"previous plugin session\n" * 50_000 + f"legacy-session-{number}-marker\n".encode()
        )
    foreign = directory / "keep-user-note.txt"
    foreign.write_bytes(b"foreign file")
    active = directory / "2026-10-15 14.00.00.log"
    root = logging.getLogger()
    original_handlers, original_level = list(root.handlers), root.level
    for handler in original_handlers:
        root.removeHandler(handler)
    # Decky v3.2.10 uses basicConfig(filename=...), adds stdout, and keeps
    # four previous timestamp logs. It has no byte or record size limit.
    file_handler = logging.FileHandler(active, encoding="utf-8")
    file_handler.setFormatter(logging.Formatter("[%(levelname)s] %(message)s"))
    stream = io.StringIO()
    stream_handler = logging.StreamHandler(stream)
    root.addHandler(file_handler)
    root.addHandler(stream_handler)
    root.setLevel(logging.INFO)
    provider = SimpleNamespace(
        logger=root, DECKY_PLUGIN_LOG=str(active), DECKY_PLUGIN_LOG_DIR=str(directory)
    )
    monkeypatch.setitem(sys.modules, "decky", provider)
    installed = tmp_path / "installed"
    with zipfile.ZipFile(plugin_archive) as archive:
        archive.extractall(installed)
    monkeypatch.delitem(sys.modules, "bounded_logging", raising=False)
    spec = importlib.util.spec_from_file_location("mda_decky_log_test", installed / "MDA" / "main.py")
    assert spec is not None and spec.loader is not None
    backend = importlib.util.module_from_spec(spec)
    try:
        spec.loader.exec_module(backend)
        plugin = backend.Plugin()

        async def ready():
            return None

        monkeypatch.setattr(plugin, "_ensure_service", ready)
        asyncio.run(plugin._main())
        yield directory, active, provider, stream_handler, backend
    finally:
        for handler in list(root.handlers):
            root.removeHandler(handler)
            handler.close()
        if not file_handler._closed:
            file_handler.close()
        for handler in original_handlers:
            root.addHandler(handler)
        root.setLevel(original_level)


def test_decky_mda_file_is_bounded_for_huge_errors_and_long_sessions(decky_logging):
    directory, _active, provider, stream_handler, _backend = decky_logging
    provider.logger.error("MDA provider error: %s", "Ж" * FILE_LIMIT)
    for number in range(800):
        provider.logger.info("session-sample-%s %s", number, "x" * 4096)
    provider.logger.info("latest-plugin-recovery-marker")
    sizes = {path.name: path.stat().st_size for path in directory.iterdir() if path.is_file() and path.name != "keep-user-note.txt"}

    assert all(size <= FILE_LIMIT for size in sizes.values()), sizes
    assert sum(sizes.values()) <= 5 * FILE_LIMIT, sizes
    content = "\n".join(path.read_text(encoding="utf-8") for path in directory.iterdir())
    assert "latest-plugin-recovery-marker" in content
    assert "MDA provider error" in content or "session-sample-799" in content
    assert stream_handler in provider.logger.handlers, "MDA removed Decky's stdout handler"
    assert (directory / "keep-user-note.txt").read_bytes() == b"foreign file"


def test_plugin_archive_contains_the_same_standalone_logging_helper(plugin_archive):
    with zipfile.ZipFile(plugin_archive) as archive:
        assert "MDA/bounded_logging.py" in archive.namelist(), "Decky cannot import the bounded handler"
        expected = (ROOT / "src/mediadl/utils/bounded_logging.py").read_bytes()
        assert archive.read("MDA/bounded_logging.py") == expected


_SANDBOX_IMPORT = r'''
import asyncio
import importlib.util
import logging
import pathlib
import sys
import types

installed = pathlib.Path(sys.argv[1])
directory = pathlib.Path(sys.argv[2])
if sys.argv[3] == "shadow":
    # Other plugins/dependencies must not replace the helper bundled with MDA.
    shadow = directory / "unrelated"
    shadow.mkdir()
    (shadow / "bounded_logging.py").write_text(
        'raise RuntimeError("foreign logging helper executed")\n', encoding="utf-8")
    sys.path.insert(0, str(shadow))

assert importlib.util.find_spec("mediadl") is None, "source checkout leaked into subprocess"
assert str(installed) not in sys.path, "test must model Decky's exec_module import"
before = list(sys.path)
logger = logging.getLogger("mda-independent-sandbox")
logger.setLevel(logging.INFO)
legacy = directory / "2026-10-16 08.44.55.log"
handler = logging.FileHandler(legacy, encoding="utf-8")
logger.addHandler(handler)
decky = types.ModuleType("decky")
decky.logger = logger
decky.DECKY_PLUGIN_LOG_DIR = str(directory)
sys.modules["decky"] = decky

# This is how Decky loads main.py: the plugin root is not added to sys.path.
spec = importlib.util.spec_from_file_location("MDA", installed / "main.py")
backend = importlib.util.module_from_spec(spec)
spec.loader.exec_module(backend)
assert sys.path == before, "backend changed global import search paths"
assert pathlib.Path(backend.BoundedFormatter.format.__code__.co_filename).resolve() == (
    installed / "bounded_logging.py").resolve(), "bundled helper was not used"

plugin = backend.Plugin()
async def ready():
    return None
async def request(method, params):
    assert method == "state" and params == {}
    return {"room": {"playerUrl": "http://127.0.0.1/player", "visible": True}}
plugin._ensure_service = ready
plugin._request = request
async def scenario():
    await plugin._main()
    assert plugin._request_id == 0 and plugin._spawned is None
    result = await plugin.status()
    assert result["room"]["visible"] is True
    assert "error" not in result
    await plugin._unload()
asyncio.run(scenario())
logger.error("bounded-marker %s", "x" * (2 * 1024 * 1024))
for active in list(logger.handlers):
    logger.removeHandler(active)
    active.close()
assert handler._closed, "Decky's legacy log handler remained open"
files = list(directory.glob("*.log*"))
assert files and all(item.stat().st_size <= 1024 * 1024 for item in files)
assert any("bounded-marker" in item.read_text(encoding="utf-8") for item in files)
print("isolated Decky load, lifecycle, status and bounded logging passed")
'''


@pytest.mark.parametrize("import_environment", ["clean", "shadow"])
def test_packaged_backend_loads_in_decky_sandbox_without_source_checkout(
    plugin_archive, tmp_path, import_environment,
):
    """A shipped archive must work under Decky's loader, without pip/source paths."""
    installed = tmp_path / "isolated-install"
    with zipfile.ZipFile(plugin_archive) as archive:
        archive.extractall(installed)
    directory = tmp_path / "isolated-logs"
    directory.mkdir()
    result = subprocess.run(
        [sys.executable, "-I", "-S", "-c", _SANDBOX_IMPORT,
         str(installed / "MDA"), str(directory), import_environment],
        cwd=directory, capture_output=True, text=True, timeout=15, check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr


def test_repeated_plugin_configuration_and_provider_restart_keep_one_file_chain(decky_logging, monkeypatch):
    directory, _active, provider, stream_handler, backend = decky_logging

    async def ready():
        return None

    for number in range(8):
        # A real Decky restart creates a fresh timestamp FileHandler. Its
        # logger object is still the provider's root logger in this fixture.
        active = directory / f"2026-10-15 14.01.{number:02d}.log"
        provider.DECKY_PLUGIN_LOG = str(active)
        provider.logger.addHandler(logging.FileHandler(active, encoding="utf-8"))
        plugin = backend.Plugin()
        monkeypatch.setattr(plugin, "_ensure_service", ready)
        asyncio.run(plugin._main())
        asyncio.run(plugin._main())
        provider.logger.info("restart-%s-recovery-marker %s", number, "Ж" * 20_000)

    files = [path for path in directory.iterdir() if path.is_file() and path.name != "keep-user-note.txt"]
    assert len(files) <= 5, [path.name for path in files]
    assert sum(path.stat().st_size for path in files) <= 5 * FILE_LIMIT
    assert all(path.stat().st_size <= FILE_LIMIT for path in files)
    content = "\n".join(path.read_text(encoding="utf-8") for path in files)
    assert "restart-7-recovery-marker" in content
    assert stream_handler in provider.logger.handlers
    file_handlers = [handler for handler in provider.logger.handlers if isinstance(handler, logging.FileHandler)]
    assert len(file_handlers) == 1, "repeated setup duplicates the plugin file writer"
    assert (directory / "keep-user-note.txt").read_bytes() == b"foreign file"
