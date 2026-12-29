"""Real GUI bootloader imports product stderr helpers; no player GUI is opened."""
from __future__ import annotations

import hashlib
import logging
import os
import shutil
import struct
import subprocess
import sys
import time
from pathlib import Path

import pytest

from mediadl.utils import processes
from mediadl.watch.player_diagnostics import PlayerLogReader

ROOT = Path(__file__).resolve().parents[2]
pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="actual Windows windowed bootloader")


@pytest.fixture(scope="module")
def windowed_product(tmp_path_factory, request):
    pytest.importorskip("PyInstaller", reason="actual windowed fixture needs installed PyInstaller")
    configured = os.environ.get("MDA_ZIG", "") or shutil.which("zig")
    if not configured:
        pytest.skip("native stdio positive control requires explicitly configured MDA_ZIG")
    compiler = Path(configured).resolve(strict=True)
    children = []

    def cleanup():
        for child, readers in children:
            if child.poll() is None:
                processes.stop_tree(child)
            child.wait(timeout=10)
            for reader in readers:
                reader.close()
            for stream in (child.stdout, child.stderr):
                if stream is not None:
                    stream.close()
            processes.release_owned(child)
            assert child.poll() is not None

    request.addfinalizer(cleanup)  # before compiler/packager/child allocations
    root = tmp_path_factory.mktemp("product-windowed-diagnostics")
    dll = root / "NativeStderr.dll"
    compiled = processes.run_owned([str(compiler), "cc", "-target", "x86_64-windows-gnu",
        "-O1", "-shared", str(ROOT / "tests/fixtures/windows_stdio_probe.c"), "-o", str(dll)],
        timeout=180, cwd=root, env={**os.environ,
            "ZIG_GLOBAL_CACHE_DIR": str(root / "zig-global"),
            "ZIG_LOCAL_CACHE_DIR": str(root / "zig-local")}, **processes.quiet_kwargs())
    assert compiled.returncode == 0, compiled.stdout + compiled.stderr
    command = [sys.executable, "-m", "PyInstaller", "--noconfirm", "--clean",
        "--windowed", "--onedir", "--name", "OwnedPlayerDiagnostics",
        "--paths", str(ROOT / "src"), "--specpath", str(root),
        "--distpath", str(root / "dist"), "--workpath", str(root / "build"),
        "--log-level", "WARN", "--add-binary", str(dll) + os.pathsep + ".",
        str(ROOT / "tests/fixtures/windowed_player_diagnostics.py")]
    built = processes.run_owned(command, timeout=240, cwd=root, **processes.quiet_kwargs())
    assert built.returncode == 0, (built.stdout + built.stderr)[-128 * 1024:]
    image = root / "dist" / "OwnedPlayerDiagnostics" / "OwnedPlayerDiagnostics.exe"
    data = image.read_bytes()
    pe = struct.unpack_from("<I", data, 0x3c)[0]
    assert data[pe:pe+4] == b"PE\x00\x00"
    assert struct.unpack_from("<H", data, pe + 24 + 68)[0] == 2
    return image, children, hashlib.sha256(data).hexdigest()


@pytest.mark.parametrize("mode", ["normal", "setup-failure", "crash", "flood"])
def test_product_pipe_in_actual_windowed_bootloader(windowed_product, mode, caplog, record_property):
    image, children, digest = windowed_product
    record_property("windowed_executable_sha256", digest)
    child = processes.popen_owned([str(image), mode], stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, bufsize=0,
        env={**os.environ, "QT_FORCE_STDERR_LOGGING": "1"}, **processes.quiet_kwargs())
    readers = []
    children.append((child, readers))
    assert child.stderr is not None
    reader = PlayerLogReader(child.stderr, child.pid)
    readers.append(reader)
    try:
        deadline = time.monotonic() + 15
        with caplog.at_level(logging.DEBUG, logger="mediadl.watch.player_child"):
            while child.poll() is None:
                assert time.monotonic() < deadline, "frozen diagnostic producer blocked"
                reader.drain()
                time.sleep(.005)
            child.wait(timeout=1)
            reader.close()
        assert child.returncode == (23 if mode == "crash" else 0)
        text = caplog.text
        assert "owned product windowed кириллица" in text
        assert '"frozen": true' in text and '"console": false' in text
        assert '"inheritable": false' in text
        assert "owned native WriteFile before GUI" in text
        assert "owned native fprintf before GUI" in text
        assert "owned Qt warning before QGuiApplication" in text
        assert all(record.name == "mediadl.watch.player_child" and record.player_pid == child.pid
                   and record.stage == "player" for record in caplog.records)
        if mode == "crash":
            assert "RuntimeError: owned product early crash" in text
        if mode == "flood":
            flooded = [r for r in caplog.records if "owned frozen flood" in r.getMessage()]
            assert 0 < len(flooded) <= 32
            assert len(text) < 128 * 1024
    finally:
        if child.poll() is None:
            processes.stop_tree(child)
        child.wait(timeout=10)
        reader.close()
        processes.release_owned(child)


def test_product_helper_refuses_nonpipe_stderr_in_windowed_binary(windowed_product):
    image, children, _digest = windowed_product
    child = processes.popen_owned([str(image), "nonpipe"], stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, **processes.quiet_kwargs())
    children.append((child, []))
    output, _error = child.communicate(timeout=15)
    assert child.returncode == 0 and output.strip() == b"owned nonpipe refused"
