"""Launch the trusted Linux media guard before decoding any media bytes.

Landlock ABI 3+ and a default-deny seccomp filter are required. No user
namespace, root/setuid helper or insecure fallback is used. The native
helper closes extra descriptors, limits resources and links lifetime to
its explicit parent. File output permits one exact RW file and pthreads.
Metadata-only pathname operations are not hidden.
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any


def _helper_path() -> Path:
    if getattr(sys, "frozen", False):
        return Path(sys._MEIPASS) / "mda-media-probe"  # type: ignore[attr-defined]
    local = Path(__file__).resolve().parents[3] / "vendor-linux" / "mda-media-probe"
    return local if local.is_file() else Path("/usr/local/libexec/mda-media-probe")


def popen_factory(
    trusted_executable: Path, *, output_limit: int | None = None, encode_cpu_seconds: int | None = None,
) -> Callable[..., subprocess.Popen[Any]]:
    """Use the exact-file launcher with an encoding-specific memory budget if requested."""
    if output_limit is not None and (type(output_limit) is not int or not 0 < output_limit <= (1 << 63) - 1):
        raise ValueError("Sandbox output limit must be a positive signed 64-bit byte count")
    if encode_cpu_seconds is not None and (output_limit is None or type(encode_cpu_seconds) is not int
                                           or not 0 < encode_cpu_seconds < (1 << 31)):
        raise ValueError("Sandbox encoding requires positive output and CPU limits")
    if not trusted_executable.is_absolute():
        raise ValueError("Sandbox executable must be an absolute selected path")
    binary = trusted_executable.resolve(strict=True)
    helper = _helper_path().resolve(strict=True)
    if not binary.is_file() or not helper.is_file() or not os.access(helper, os.X_OK):
        raise OSError("Native Linux media isolation launcher is unavailable")

    def create(args: list[str], **kwargs: Any) -> subprocess.Popen[Any]:
        if (not isinstance(args, (list, tuple)) or not args
                or not all(isinstance(arg, str) for arg in args)
                or Path(args[0]).resolve(strict=True) != binary):
            raise ValueError("Sandbox requires its explicitly selected executable")
        if (kwargs.get("shell") or kwargs.get("executable") is not None
                or kwargs.get("preexec_fn") is not None or kwargs.get("pass_fds")
                or kwargs.get("close_fds") is False or kwargs.get("cwd") is not None):
            raise ValueError("Sandbox requires a closed standard-handle launch")
        if kwargs.get("stderr") != subprocess.PIPE or (
            output_limit is None and kwargs.get("stdout") != subprocess.PIPE
        ):
            raise ValueError("Sandbox diagnostics must use captured pipes")
        if output_limit is not None and kwargs.get("stdout") in (None, subprocess.PIPE, subprocess.DEVNULL):
            raise ValueError("Sandbox requires a preopened regular output")
        environment = kwargs.get("env")
        owner = environment.get("MDA_PROCESS_OWNER", "") if isinstance(environment, dict) else ""
        if not isinstance(owner, str) or re.fullmatch("[0-9a-f]{64}", owner) is None:
            raise OSError("Sandbox requires the existing owned-process launcher")
        # The helper's own dynamic loader runs before main()/Landlock. Scrub
        # LD_PRELOAD/LD_AUDIT/etc here, not just before its eventual codec exec.
        kwargs["env"] = {"LANG": "C", "LC_ALL": "C", "HOME": "/nonexistent",
                         "TMPDIR": "/nonexistent", "MDA_PROCESS_OWNER": owner}
        kwargs["close_fds"] = True
        kwargs["cwd"] = "/"
        mode = []
        if encode_cpu_seconds is not None:
            mode = ["--encode", str(output_limit), str(encode_cpu_seconds)]
        elif output_limit is not None:
            mode = ["--remux", str(output_limit)]
        return subprocess.Popen([str(helper), str(os.getpid()), *mode, *args], **kwargs)

    return create
