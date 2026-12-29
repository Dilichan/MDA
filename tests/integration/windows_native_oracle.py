"""Compile the shared Win32 actor; no CLR grants or downloads during pytest."""
from __future__ import annotations

import ctypes
import os
import shutil
from contextlib import contextmanager
from ctypes import wintypes
from pathlib import Path

import pytest

from mediadl.utils import processes

ROOT = Path(__file__).resolve().parents[2]


def ordinary_appcontainer_attributes(factory):
    """Explicit positive-control policy; product launches never call this."""
    @contextmanager
    def attributes(api, *args, **kwargs):
        update = api.kernel.UpdateProcThreadAttribute
        policy = wintypes.DWORD(0)

        def ordinary(storage, flags, key, value, size, previous, returned):
            if key == 0x2000F:
                value, size = ctypes.byref(policy), ctypes.sizeof(policy)
            return update(storage, flags, key, value, size, previous, returned)

        api.kernel.UpdateProcThreadAttribute = ordinary
        try:
            with factory(api, *args, **kwargs) as selected:
                yield selected
        finally:
            api.kernel.UpdateProcThreadAttribute = update

    return attributes


def compile_native_oracle(destination: Path) -> Path:
    configured = os.environ.get("MDA_ZIG", "") or shutil.which("zig")
    if not configured:
        pytest.skip("Native Windows C oracle requires an explicitly configured MDA_ZIG compiler")
    compiler = Path(configured).resolve(strict=True)
    assert compiler.is_file(), "Configured native compiler is unavailable"
    binary = destination / "WindowsNativeProbe.exe"
    cache = Path(os.environ["TEMP"]) / "native-oracle-cache"
    cache.mkdir(exist_ok=True)
    environment = dict(os.environ, ZIG_GLOBAL_CACHE_DIR=str(cache / "global"),
                       ZIG_LOCAL_CACHE_DIR=str(cache / "local"))
    result = processes.run_owned([str(compiler), "cc", "-target", "x86_64-windows-gnu",
        "-O1", "-municode", "-static", str(ROOT / "tests/fixtures/windows_native_probe.c"),
        "-ladvapi32", "-lws2_32", "-lshell32", "-lole32", "-o", str(binary)],
        env=environment, timeout=180, **processes.quiet_kwargs())
    assert result.returncode == 0, result.stdout + result.stderr
    assert binary.is_file()
    return binary
