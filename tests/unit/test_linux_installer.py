"""Однофайловый Linux-установщик и его жизненный цикл."""

from __future__ import annotations

import importlib.util
import os
import shutil
import signal
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
BUILDER_PATH = ROOT / "linux" / "installer" / "build_run.py"
TEMPLATE = ROOT / "linux" / "installer" / "mda-installer.sh"
UNINSTALLER = ROOT / "linux" / "installer" / "uninstall.sh"
APP_RUN = ROOT / "linux" / "build" / "AppRun"
ICON = ROOT / "src" / "mediadl" / "resources" / "icons" / "app.png"


def builder():
    spec = importlib.util.spec_from_file_location("mda_run_builder", BUILDER_PATH)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def make_installer(
    tmp_path: Path,
    *,
    template: Path = TEMPLATE,
) -> tuple[Path, Path, bytes]:
    appimage = tmp_path / "payload.AppImage"
    app_bytes = b"\x7fELF\x02\x01\x01\x00" + b"synthetic AppImage payload"
    appimage.write_bytes(app_bytes)
    app_dir = tmp_path / "AppDir"
    app_dir.mkdir()
    script = template.read_text(encoding="utf-8").replace(
        "@MDA_INSTALLER_VERSION@", "0.4.0.7"
    )
    (app_dir / "mda-installer.sh").write_text(script, encoding="utf-8")
    (app_dir / "mda.png").write_bytes(ICON.read_bytes())
    (app_dir / "uninstall.sh").write_bytes(UNINSTALLER.read_bytes())
    output = tmp_path / "MDA.run"
    builder().build(appimage=appimage, output=output)
    return output, app_dir, app_bytes


def run_installer_with_fake_kdialog(
    tmp_path: Path,
    *,
    interactive: bool,
) -> tuple[subprocess.CompletedProcess[str], list[str], Path, bytes]:
    template = Path(os.environ.get("MDA_INSTALLER_TEST_TEMPLATE", str(TEMPLATE)))
    installer, app_dir, app_bytes = make_installer(tmp_path, template=template)
    home = tmp_path / "home"
    runtime = tmp_path / "runtime"
    staging = tmp_path / "staging"
    root = tmp_path / "install-root"
    fake_bin = tmp_path / "bin"
    dialog_log = tmp_path / "kdialog.log"
    for directory in (home, runtime, staging, fake_bin):
        directory.mkdir()
    runtime.chmod(0o700)
    kdialog = fake_bin / "kdialog"
    kdialog.write_text(
        "#!/bin/sh\n"
        "for arg do\n"
        '    case "$arg" in\n'
        "        --yesno|--msgbox|--error)\n"
        '            printf \'%s\\n\' "$arg" >> "$MDA_DIALOG_LOG"\n'
        '            if [ "${MDA_DIALOG_BLOCK:-0}" = 1 ]; then\n'
        "                while :; do sleep 1; done\n"
        "            fi\n"
        "            exit 0\n"
        "            ;;\n"
        "    esac\n"
        "done\n"
        "exit 42\n",
        encoding="utf-8",
    )
    kdialog.chmod(0o755)
    environment = {
        **os.environ,
        "HOME": str(home),
        "XDG_DATA_HOME": str(tmp_path / "xdg-data"),
        "XDG_CONFIG_HOME": str(tmp_path / "xdg-config"),
        "XDG_CACHE_HOME": str(tmp_path / "xdg-cache"),
        "XDG_RUNTIME_DIR": str(runtime),
        "TMPDIR": str(staging),
        "MDA_INSTALL_ROOT": str(root),
        "MDA_ALLOW_ROOT": "1",
        "APPIMAGE": str(installer),
        "APPDIR": str(app_dir),
        "XDG_SESSION_TYPE": "wayland",
        "XDG_CURRENT_DESKTOP": "KDE",
        "WAYLAND_DISPLAY": "wayland-test",
        "DISPLAY": ":99",
        "MDA_DIALOG_LOG": str(dialog_log),
        "MDA_DIALOG_BLOCK": "0" if interactive else "1",
        "PATH": str(fake_bin) + os.pathsep + os.environ.get("PATH", os.defpath),
    }
    command = ["sh", str(app_dir / "mda-installer.sh"), "--no-launch"]
    if not interactive:
        command.append("--yes")
    process = subprocess.Popen(
        command,
        env=environment,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=True,
    )
    try:
        stdout, stderr = process.communicate(timeout=10)
    except subprocess.TimeoutExpired:
        os.killpg(process.pid, signal.SIGKILL)
        process.communicate()
        calls = dialog_log.read_text(encoding="utf-8") if dialog_log.exists() else ""
        pytest.fail(f"installer blocked by kdialog; calls: {calls!r}")
    result = subprocess.CompletedProcess(command, process.returncode, stdout, stderr)
    calls = dialog_log.read_text(encoding="utf-8").splitlines() if dialog_log.exists() else []
    return result, calls, root, app_bytes


def run_uninstaller_with_fake_systemctl(
    tmp_path: Path,
    *,
    isolated: bool,
) -> tuple[subprocess.CompletedProcess[str], list[str]]:
    template = Path(os.environ.get("MDA_UNINSTALLER_TEST_TEMPLATE", str(UNINSTALLER)))
    home = tmp_path / "home"
    runtime = tmp_path / "runtime"
    fake_bin = tmp_path / "bin"
    root = tmp_path / "install-root"
    data_home = root / "share" if isolated else tmp_path / "xdg-data"
    config_home = root / "config" if isolated else tmp_path / "xdg-config"
    install_dir = root / "app" if isolated else home / ".local/opt/MDA"
    systemctl_log = tmp_path / "systemctl.log"
    dialog_log = tmp_path / "kdialog.log"
    for directory in (home, runtime, fake_bin, install_dir, data_home, config_home):
        directory.mkdir(parents=True, exist_ok=True)
    runtime.chmod(0o700)
    (install_dir / "MDA.AppImage").write_bytes(b"inert test payload")
    uninstaller = install_dir / "uninstall.sh"
    uninstaller.write_bytes(template.read_bytes())
    service_file = config_home / "systemd/user/mda.service"
    service_file.parent.mkdir(parents=True)
    service_file.write_text("test service\n", encoding="utf-8")
    systemctl = fake_bin / "systemctl"
    systemctl.write_text(
        '#!/bin/sh\nprintf "%s\\n" "$*" >> "$MDA_SYSTEMCTL_LOG"\n',
        encoding="utf-8",
    )
    systemctl.chmod(0o755)
    kdialog = fake_bin / "kdialog"
    kdialog.write_text(
        '#!/bin/sh\nprintf "%s\\n" "$*" >> "$MDA_DIALOG_LOG"\nexit 99\n',
        encoding="utf-8",
    )
    kdialog.chmod(0o755)
    environment = {
        **os.environ,
        "HOME": str(home),
        "XDG_DATA_HOME": str(data_home),
        "XDG_CONFIG_HOME": str(config_home),
        "XDG_CACHE_HOME": str(tmp_path / "xdg-cache"),
        "XDG_RUNTIME_DIR": str(runtime),
        "MDA_SYSTEMCTL_LOG": str(systemctl_log),
        "MDA_DIALOG_LOG": str(dialog_log),
        "DISPLAY": "",
        "WAYLAND_DISPLAY": "",
        "PATH": str(fake_bin) + os.pathsep + os.environ.get("PATH", os.defpath),
    }
    if isolated:
        environment["MDA_INSTALL_ROOT"] = str(root)
    else:
        environment.pop("MDA_INSTALL_ROOT", None)
    result = subprocess.run(
        ["sh", str(uninstaller), "--yes", "--keep-data"],
        env=environment,
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert not dialog_log.exists()
    assert not service_file.exists()
    assert not (install_dir / "MDA.AppImage").exists()
    calls = systemctl_log.read_text(encoding="utf-8").splitlines() if systemctl_log.exists() else []
    return result, calls


def test_run_is_an_executable_elf_copy_of_the_appimage(tmp_path: Path) -> None:
    installer, _app_dir, app_bytes = make_installer(tmp_path)

    assert installer.read_bytes() == app_bytes
    assert installer.read_bytes().startswith(b"\x7fELF")
    if os.name != "nt":
        assert installer.stat().st_mode & 0o111


def test_builder_rejects_non_elf_and_preserves_previous_output_on_copy_failure(
    tmp_path: Path, monkeypatch,
) -> None:
    source = tmp_path / "payload.AppImage"
    output = tmp_path / "MDA.run"
    output.write_bytes(b"previous complete file")
    module = builder()

    source.write_bytes(b"#!/bin/sh\n")
    with pytest.raises(ValueError):
        module.build(appimage=source, output=output)
    assert output.read_bytes() == b"previous complete file"

    source.write_bytes(b"\x7fELF" + b"synthetic payload")

    def interrupted_copy(_source, destination, length):
        assert length > 0
        destination.write(b"partial")
        raise OSError("copy interrupted")

    monkeypatch.setattr(module.shutil, "copyfileobj", interrupted_copy)
    with pytest.raises(OSError, match="copy interrupted"):
        module.build(appimage=source, output=output)
    assert output.read_bytes() == b"previous complete file"
    assert not list(tmp_path.glob(".MDA.run.*.new"))


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="AppRun — POSIX shell")
def test_app_run_uses_argv0_to_choose_installer_or_application(tmp_path: Path) -> None:
    app_dir = tmp_path / "AppDir"
    program = app_dir / "usr" / "lib" / "mda" / "MDA"
    program.parent.mkdir(parents=True)
    installer = app_dir / "mda-installer.sh"
    for path, label in ((program, "app"), (installer, "installer")):
        path.write_text(
            '#!/bin/sh\nprintf "%s\\n" "' + label + '" "$1" > "$MDA_PROBE_FILE"\n',
            encoding="utf-8",
        )
        path.chmod(0o755)
    app_run = app_dir / "AppRun"
    app_run.write_bytes(APP_RUN.read_bytes())
    app_run.chmod(0o755)
    probe = tmp_path / "dispatch.txt"

    for name, expected in (("MDA.run", "installer"), ("MDA.AppImage", "app")):
        environment = {
            **os.environ,
            "ARGV0": str(tmp_path / name),
            "APPDIR": str(app_dir),
            "MDA_PROBE_FILE": str(probe),
        }
        subprocess.run(
            ["sh", str(app_run), "--probe"], check=True, env=environment, timeout=10,
        )
        assert probe.read_text(encoding="utf-8").splitlines() == [expected, "--probe"]


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="жизненный цикл .run — Linux")
def test_reinstall_keeps_data_and_uninstall_purges_only_when_asked(tmp_path: Path) -> None:
    installer, app_dir, app_bytes = make_installer(tmp_path)
    home = tmp_path / "home"
    root = tmp_path / "install root 100%"
    home.mkdir()
    environment = {
        **os.environ,
        "HOME": str(home),
        "MDA_INSTALL_ROOT": str(root),
        "MDA_ALLOW_ROOT": "1",
        "APPIMAGE": str(installer),
        "APPDIR": str(app_dir),
    }

    command = ["sh", str(app_dir / "mda-installer.sh"), "--yes", "--no-launch"]
    version = subprocess.run(
        ["sh", str(app_dir / "mda-installer.sh"), "--version"],
        check=True, capture_output=True, text=True, env=environment, timeout=10,
    )
    assert version.stdout.strip() == "0.4.0.7"
    assert not root.exists()
    subprocess.run(command, check=True, env=environment, timeout=30)
    data = root / "share" / "MDA" / "settings.json"
    # Установщик может создать каталог данных раньше для общего flock.
    data.parent.mkdir(parents=True, exist_ok=True)
    data.write_text("keep me", encoding="utf-8")
    locks = [data.parent / ".mda-single-instance.lock", data.parent / ".mda-maintenance.lock"]
    lock_inodes = {lock: lock.stat().st_ino for lock in locks}

    # Переустановка заменяет только программу: настройки — другой каталог.
    subprocess.run(command, check=True, env=environment, timeout=30)
    assert (root / "app" / "MDA.AppImage").read_bytes() == app_bytes
    assert data.read_text(encoding="utf-8") == "keep me"
    desktop = (root / "share" / "applications" / "mda.desktop").read_text(encoding="utf-8")
    assert "X-MDA-Installer=true" in desktop
    assert "100%%" in desktop

    plugin = home / "homebrew" / "plugins" / "MDA"
    plugin.mkdir(parents=True)
    (plugin / "plugin.json").write_text(
        '{"name":"MDA","author":"Dilichan"}', encoding="utf-8"
    )
    # The ELF above proves byte-for-byte installation. Uninstall now asks
    # the installed executable to recover files first; this inert fixture
    # has no real Qt payload or external ownership records to process.
    recovery_program = (
        '#!/bin/sh\ncase "$1" in --recover-files|--remove-decky-plugin) exit 0;; '
        '*) exit 89;; esac\n'
    )
    (root / "app" / "MDA.AppImage").write_text(recovery_program, encoding="utf-8")
    uninstall = root / "app" / "uninstall.sh"
    subprocess.run(
        [str(uninstall), "--yes", "--keep-data"],
        check=True,
        env=environment,
        timeout=30,
    )
    assert not (root / "app" / "MDA.AppImage").exists()
    assert not plugin.exists()
    assert data.read_text(encoding="utf-8") == "keep me"

    subprocess.run(command, check=True, env=environment, timeout=30)
    (root / "app" / "MDA.AppImage").write_text(recovery_program, encoding="utf-8")
    subprocess.run(
        [str(root / "app" / "uninstall.sh"), "--yes", "--purge-data"],
        check=True,
        env=environment,
        timeout=30,
    )
    # Both owners keep their original flock inode through deletion. These
    # empty files prevent a competing launcher/recovery creating a new lock.
    assert sorted(data.parent.iterdir()) == sorted(locks)
    assert all(lock.stat().st_ino == lock_inodes[lock] for lock in locks)
    assert all(lock.stat().st_size == 0 for lock in locks)


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="установщик — Linux")
def test_corrupt_staged_appimage_refuses_replacement_and_preserves_previous_install(tmp_path):
    installer, app_dir, _app_bytes = make_installer(tmp_path)
    home = tmp_path / "home"
    root = tmp_path / "install \\ root"
    previous = root / "app" / "MDA.AppImage"
    previous.parent.mkdir(parents=True)
    previous.write_bytes(b"previous installed program")
    home.mkdir()
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    real_cp = shutil.which("cp")
    assert real_cp
    fake_cp = fake_bin / "cp"
    fake_cp.write_text(
        '#!/bin/sh\n"$MDA_TEST_REAL_CP" "$@" || exit $?\n'
        'for target do :; done\n'
        'case "$target" in */MDA.AppImage) printf corrupted >> "$target";; esac\n',
        encoding="utf-8",
    )
    fake_cp.chmod(0o755)
    result = subprocess.run(
        ["sh", str(app_dir / "mda-installer.sh"), "--yes", "--no-launch"],
        env={
            **os.environ, "HOME": str(home), "MDA_INSTALL_ROOT": str(root),
            "MDA_ALLOW_ROOT": "1", "APPIMAGE": str(installer), "APPDIR": str(app_dir),
            "PATH": str(fake_bin) + os.pathsep + os.environ.get("PATH", os.defpath),
            "MDA_TEST_REAL_CP": real_cp,
        },
        capture_output=True, text=True, timeout=30,
    )
    assert result.returncode == 1, result.stdout + result.stderr
    assert "контрольная сумма" in result.stderr
    assert previous.read_bytes() == b"previous installed program"
    assert not list(previous.parent.glob(".mda-install.*"))


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="установщик — Linux")
def test_yes_no_launch_does_not_open_kdialog_on_plasma_wayland(tmp_path: Path) -> None:
    result, calls, root, app_bytes = run_installer_with_fake_kdialog(
        tmp_path,
        interactive=False,
    )

    assert result.returncode == 0, result.stderr
    assert calls == []
    assert (root / "app/MDA.AppImage").read_bytes() == app_bytes


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="установщик — Linux")
def test_interactive_install_keeps_confirmation_and_success_dialog(tmp_path: Path) -> None:
    result, calls, root, app_bytes = run_installer_with_fake_kdialog(
        tmp_path,
        interactive=True,
    )

    assert result.returncode == 0, result.stderr
    assert calls == ["--yesno", "--msgbox"]
    assert (root / "app/MDA.AppImage").read_bytes() == app_bytes


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="удаление — Linux")
@pytest.mark.parametrize(
    ("isolated", "expected_calls"),
    [
        (True, []),
        (False, ["--user stop mda.service", "--user disable mda.service", "--user daemon-reload"]),
    ],
)
def test_uninstall_service_calls_follow_install_root(
    tmp_path: Path,
    isolated: bool,
    expected_calls: list[str],
) -> None:
    result, calls = run_uninstaller_with_fake_systemctl(
        tmp_path,
        isolated=isolated,
    )

    assert result.returncode == 0, result.stderr
    assert calls == expected_calls


def test_build_pipeline_produces_installer_without_hiding_update_payload() -> None:
    linux_build = (ROOT / "linux" / "build" / "build.sh").read_text(encoding="utf-8")
    orchestrator = (ROOT / "scripts" / "build_linux.ps1").read_text(encoding="utf-8")
    publisher = (ROOT / "scripts" / "publish_release.py").read_text(encoding="utf-8")

    assert "build_run.py" in linux_build
    assert "MDA_RUN_NAME" in linux_build
    assert '"$app/mda-installer.sh"' in linux_build
    assert "@MDA_INSTALLER_VERSION@" in linux_build
    assert "*.run" in orchestrator
    assert "--linux-installer" in publisher
