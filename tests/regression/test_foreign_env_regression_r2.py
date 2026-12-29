"""Исправления финального критика 2: системные программы не получают библиотек AppImage.

Что видит человек на Linux. Собранное приложение (AppImage, внутри —
PyInstaller) направляет `LD_LIBRARY_PATH` на свои библиотеки, а значение
человека прячет в `LD_LIBRARY_PATH_ORIG`. Системная программа, запущенная
с нашим окружением, грузит наш Qt, glib и OpenSSL вместо своих: оболочка
деинсталлятора или `systemctl` падает или ведёт себя непредсказуемо, и
кнопка «Удалить приложение» не удаляет ничего, а служба Decky не
обновляется.

Где правка (коммит 63c83be): деинсталлятор из
`ui/controllers/settings_controller.SettingsController.uninstall` и
`systemctl --user daemon-reload` из `services/linux_integration` (через
`remember_launcher` при запуске) получают `utils/processes.foreign_env()`.

Программы настоящие — маленькие `sh`-скрипты на месте деинсталлятора и
`systemctl`, которые записывают окружение, с которым их запустили.
Собранный вид изображается так, как его видит код: `sys.frozen` и
переменные, которые выставляет загрузчик PyInstaller.

Требуют Linux: гоняются в контейнере `mda-linux-test`.
"""

from __future__ import annotations

import os
import sys
import time
from pathlib import Path

import pytest

from mediadl.services import installer, linux_integration
from mediadl.ui.controllers import settings_controller

linux_only = pytest.mark.skipif(not sys.platform.startswith("linux"), reason="AppImage и systemd — Linux")

# Куда загрузчик собранного приложения направил поиск библиотек.
BUNDLED = "/tmp/.mount_MDAx1y2z3/usr/lib:/tmp/_MEIabc123"
# Что было у человека до запуска MDA.
HUMANS = "/opt/human/lib"

_RECORDER = """#!/bin/sh
{{
    echo "ARGS=$*"
    echo "LD_LIBRARY_PATH=${{LD_LIBRARY_PATH-<нет>}}"
}} > "{target}.tmp"
mv "{target}.tmp" "{target}"
"""


class _Boot:
    ffmpeg_path = None
    ffprobe_path = None
    ytdlp_version = "2026.08.19"
    warnings: tuple[str, ...] = ()

    @property
    def ytdlp_version_text(self) -> str:
        return self.ytdlp_version


def _recorder(path: Path, target: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(_RECORDER.format(target=target), encoding="utf-8")
    path.chmod(0o755)


def _told(target: Path, timeout: float = 15.0) -> dict[str, str]:
    """Окружение, с которым программу запустили (ждём, пока она его запишет)."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if target.exists():
            return dict(
                line.split("=", 1) for line in target.read_text(encoding="utf-8").splitlines() if "=" in line
            )
        time.sleep(0.05)
    raise AssertionError(f"программа так и не запустилась: нет {target}")


@pytest.fixture
def built_appimage(monkeypatch, tmp_path):
    """MDA, запущенная из собранного AppImage: так её видит `processes.foreign_env`."""
    appimage = tmp_path / "Applications" / "MDA.AppImage"
    appimage.parent.mkdir()
    appimage.write_text("#!/bin/sh\n", encoding="utf-8")
    appimage.chmod(0o755)
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setenv("APPIMAGE", str(appimage))
    monkeypatch.setenv("LD_LIBRARY_PATH", BUNDLED)
    return appimage


def _uninstall(settings, monkeypatch, tmp_path, appimage: Path, settings_controller_factory) -> dict[str, str]:
    """Человек нажимает «Удалить приложение» → «Удалить»."""
    record = tmp_path / "uninstall.env"
    _recorder(appimage.parent / installer.LINUX_UNINSTALLER, record)
    # Windows-деинсталлятора рядом нет: найдётся именно Linux-скрипт.
    empty = tmp_path / "no-windows-uninstaller"
    empty.mkdir()
    monkeypatch.setattr(settings_controller.paths, "executable_dir", lambda: empty)
    control = settings_controller_factory(_Boot())
    left: list[bool] = []
    control.quitRequested.connect(lambda: left.append(True))

    control.uninstall(False)

    told = _told(record)
    assert left == [True], "приложение не ушло с дороги деинсталлятора"
    assert told["ARGS"].startswith("--yes --keep-data --wait-pid"), told
    return told


@linux_only
def test_uninstaller_shell_gets_the_humans_libraries_not_the_appimage_ones(
    built_appimage, settings, monkeypatch, tmp_path, settings_controller_factory
):
    """Ключевое требование: деинсталлятор запускается с `LD_LIBRARY_PATH` человека, а не AppImage.

    У человека был свой `LD_LIBRARY_PATH` (`/opt/human/lib`); загрузчик
    собранного приложения спрятал его в `LD_LIBRARY_PATH_ORIG`. Системная
    оболочка деинсталлятора обязана получить именно его — без каталогов
    AppImage, которые к тому же исчезнут, как только приложение выйдет.
    """
    monkeypatch.setenv("LD_LIBRARY_PATH_ORIG", HUMANS)

    told = _uninstall(settings, monkeypatch, tmp_path, built_appimage, settings_controller_factory)

    assert told["LD_LIBRARY_PATH"] == HUMANS, (
        f"деинсталлятор запущен с LD_LIBRARY_PATH={told['LD_LIBRARY_PATH']!r}: "
        "системная оболочка получила библиотеки AppImage"
    )


@linux_only
def test_uninstaller_shell_gets_no_library_path_when_the_human_had_none(
    built_appimage, settings, monkeypatch, tmp_path, settings_controller_factory
):
    """Ключевое требование: не было своего `LD_LIBRARY_PATH` — деинсталлятор запускается вовсе без него."""
    monkeypatch.delenv("LD_LIBRARY_PATH_ORIG", raising=False)

    told = _uninstall(settings, monkeypatch, tmp_path, built_appimage, settings_controller_factory)

    assert told["LD_LIBRARY_PATH"] == "<нет>", (
        f"деинсталлятор запущен с LD_LIBRARY_PATH={told['LD_LIBRARY_PATH']!r}, "
        "хотя у человека его не было"
    )


@linux_only
def test_systemctl_reload_on_start_gets_no_appimage_libraries(built_appimage, monkeypatch, tmp_path):
    """Ключевое требование: `systemctl --user daemon-reload` при запуске не получает библиотек AppImage.

    При каждом запуске собранного приложения `remember_launcher` обновляет
    юнит службы Decky и просит systemd перечитать его. `systemctl` —
    системная программа на системных libsystemd/glib: с нашим
    `LD_LIBRARY_PATH` юнит не перечитывается, и Decky запускает прежний
    путь к AppImage.
    """
    monkeypatch.setenv("LD_LIBRARY_PATH_ORIG", HUMANS)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    tools = tmp_path / "bin"
    record = tmp_path / "systemctl.env"
    _recorder(tools / "systemctl", record)
    monkeypatch.setenv("PATH", f"{tools}{os.pathsep}{os.environ.get('PATH', '')}")

    linux_integration.remember_launcher()

    told = _told(record)
    assert told["ARGS"] == "--user daemon-reload", told
    assert told["LD_LIBRARY_PATH"] == HUMANS, (
        f"systemctl запущен с LD_LIBRARY_PATH={told['LD_LIBRARY_PATH']!r}: "
        "системная программа получила библиотеки AppImage"
    )
