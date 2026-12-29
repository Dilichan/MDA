"""A Linux reinstall must respect the application's real single-instance flock."""

from __future__ import annotations

import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
TEMPLATE = ROOT / "linux" / "installer" / "mda-installer.sh"
LINUX_ONLY = pytest.mark.skipif(
    not sys.platform.startswith("linux"), reason="flock and the .run installer need Linux"
)


def _installation(tmp_path: Path, application: str) -> tuple[Path, Path, Path, dict[str, str]]:
    """Run the bundled shell directly with a small executable stand-in for AppImage."""
    home = tmp_path / "home"
    home.mkdir()
    root = tmp_path / "install root"
    app_dir = tmp_path / "AppDir"
    app_dir.mkdir()
    (app_dir / "mda.png").write_bytes(b"test icon")
    (app_dir / "uninstall.sh").write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    installer = app_dir / "mda-installer.sh"
    installer.write_text(
        TEMPLATE.read_text(encoding="utf-8").replace("@MDA_INSTALLER_VERSION@", "test"),
        encoding="utf-8",
    )
    source = tmp_path / "MDA.run"
    source.write_text(application, encoding="utf-8")
    source.chmod(0o755)
    environment = {
        **os.environ,
        "HOME": str(home),
        "MDA_INSTALL_ROOT": str(root),
        "MDA_ALLOW_ROOT": "1",
        "APPIMAGE": str(source),
        "APPDIR": str(app_dir),
        "MDA_LAUNCH_MARKER": str(tmp_path / "launched.txt"),
    }
    return installer, source, root, environment


def _run(installer: Path, environment: dict[str, str], *, launch: bool = False):
    options = ["--yes"] if launch else ["--yes", "--no-launch"]
    return subprocess.run(
        ["sh", str(installer), *options],
        env=environment, capture_output=True, text=True, timeout=30, check=False,
    )


@LINUX_ONLY
def test_running_old_app_blocks_replacement_and_launch_until_flock_is_released(
    tmp_path: Path,
) -> None:
    import fcntl

    old = "#!/bin/sh\nprintf 'old\\n' >> \"$MDA_LAUNCH_MARKER\"\n"
    new = "#!/bin/sh\nprintf 'new\\n' >> \"$MDA_LAUNCH_MARKER\"\n"
    installer, source, root, environment = _installation(tmp_path, old)
    installed = root / "app" / "MDA.AppImage"
    assert _run(installer, environment).returncode == 0
    assert installed.read_text(encoding="utf-8") == old

    source.write_text(new, encoding="utf-8")
    lock = root / "share" / "MDA" / ".mda-single-instance.lock"
    lock.parent.mkdir(parents=True, exist_ok=True)
    with lock.open("w+") as owner:
        owner.write(str(os.getpid()))
        owner.flush()
        fcntl.flock(owner.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        try:
            refused = _run(installer, environment, launch=True)
            assert refused.returncode != 0
            message = (refused.stdout + refused.stderr).lower()
            assert "mda" in message
            assert any(word in message for word in ("запущ", "закрой", "работает", "занят"))
            assert installed.read_text(encoding="utf-8") == old
            assert not Path(environment["MDA_LAUNCH_MARKER"]).exists()
        finally:
            fcntl.flock(owner.fileno(), fcntl.LOCK_UN)

    assert _run(installer, environment).returncode == 0
    assert installed.read_text(encoding="utf-8") == new


@LINUX_ONLY
def test_stale_unlocked_single_instance_file_does_not_block_install(tmp_path: Path) -> None:
    application = "#!/bin/sh\nexit 0\n"
    installer, _source, root, environment = _installation(tmp_path, application)
    lock = root / "share" / "MDA" / ".mda-single-instance.lock"
    lock.parent.mkdir(parents=True)
    lock.write_text("12345", encoding="ascii")

    result = _run(installer, environment)

    assert result.returncode == 0, result.stderr
    assert (root / "app" / "MDA.AppImage").read_text(encoding="utf-8") == application


@LINUX_ONLY
def test_installer_does_not_leave_its_flock_in_the_launched_application(tmp_path: Path) -> None:
    application = """#!/bin/sh
sleep 1
lock="$MDA_INSTALL_ROOT/share/MDA/.mda-single-instance.lock"
exec 9>> "$lock"
if flock -n 9; then
    printf 'acquired' > "$MDA_LAUNCH_MARKER"
else
    printf 'blocked' > "$MDA_LAUNCH_MARKER"
fi
"""
    installer, _source, root, environment = _installation(tmp_path, application)
    (root / "share" / "MDA").mkdir(parents=True)
    marker = Path(environment["MDA_LAUNCH_MARKER"])

    result = _run(installer, environment, launch=True)

    assert result.returncode == 0, result.stderr
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline and not marker.exists():
        time.sleep(0.05)
    assert marker.exists(), "installed application did not launch"
    assert marker.read_text(encoding="ascii") == "acquired"
