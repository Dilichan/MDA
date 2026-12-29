"""Договор с установщиками Windows и Linux: ключи и файлы.

Приложение запускает их само — деинсталлятор кнопкой «Удалить приложение»,
установщик новой версии при обновлении — и в обоих случаях говорит с ними
одними и теми же ключами. Строки совпадают с тем, что читают
`packaging/installer.iss` и `packaging/uninstall_wait.iss`; совпадение
проверяет `test_installer_contract.py`.
"""

from __future__ import annotations

import os
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from mediadl.utils import paths

# Как зовут деинсталлятор Inno Setup. Имя одно на приложение: второй файл
# с таким именем появляется только у второй установки, а её не бывает —
# обновление снимает предыдущую версию.
UNINSTALLER = "unins000.exe"
LINUX_UNINSTALLER = "uninstall.sh"

# Своих окон ни установщик, ни деинсталлятор не показывают: вопросы задаёт
# приложение — своим окном и в своём оформлении. Раскрашивать чужое окно
# нечем: полосу и кнопки в нём рисует Windows, и получалась смесь нашей
# шапки с системной серединой.
SILENTLY = "/VERYSILENT"
NO_QUESTIONS = "/SUPPRESSMSGBOXES"
NO_REBOOT = "/NORESTART"
KEEP_DATA = "/KEEPDATA"
PURGE_DATA = "/PURGEDATA"

# По этому номеру установщик и деинсталлятор дожидаются, пока приложение
# отпустит свои файлы. Дожидаются по факту — процесс сам сообщает, что
# кончился, — а не отсчитывают секунды наугад.
AFTER_PROCESS = "/AFTERPID="

# Установщик, запущенный обновлением, после установки запускает приложение
# снова: само оно к этому времени уже закрылось.
RESTART_AFTER = "/RESTARTAPP"


# Деинсталлятор Linux просит AppImage снять плагин Decky перед тем, как
# удалить сам AppImage: каталог плагина принадлежит root, и стереть его
# может только Decky. Ключ читает `linux/installer/uninstall.sh`.
REMOVE_DECKY_PLUGIN = "--remove-decky-plugin"


def uninstaller() -> Path | None:
    """Деинсталлятор рядом с программой. Нет его — значит, не установлено."""
    # Сначала обычная установленная Windows-копия. Такой порядок заодно
    # позволяет проверять договор Inno Setup в Linux-контейнере.
    candidate = paths.executable_dir() / UNINSTALLER
    if candidate.is_file():
        return candidate
    if sys.platform.startswith("linux"):
        current = os.environ.get("APPIMAGE", "").strip()
        if not current:
            return None
        candidate = Path(current).expanduser().parent / LINUX_UNINSTALLER
        return candidate if candidate.is_file() else None
    return None


def uninstall_command(program: Path, *, purge: bool, pid: int) -> list[str]:
    """Тихое удаление, которое дождётся выхода приложения с номером ``pid``."""
    if program.name == LINUX_UNINSTALLER:
        return [
            str(program),
            "--yes",
            "--purge-data" if purge else "--keep-data",
            "--wait-pid",
            str(pid),
        ]
    return [str(program), SILENTLY, PURGE_DATA if purge else KEEP_DATA, f"{AFTER_PROCESS}{pid}"]


@contextmanager
def maintenance_lease() -> Iterator[int]:
    """Exclude Decky recovery until the detached Linux restart takes over."""
    if sys.platform == "win32":
        raise OSError("Обслуживание AppImage доступно только в Linux")
    import fcntl

    directory = paths.app_data_dir()
    if directory.is_symlink():
        raise OSError("Папка данных MDA не должна быть ссылкой")
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    descriptor = os.open(
        directory / ".mda-maintenance.lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600,
    )
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield descriptor
    finally:
        os.close(descriptor)


def appimage_restart_command(
    appimage: Path, *, pid: int, maintenance_fd: int | None = None,
) -> list[str]:
    """Запустить обновлённый AppImage, когда этот процесс закончится.

    Linux-аналог ожидания по номеру процесса у установщика Windows:
    запусти новая копия раньше — замок каталога данных ещё был бы занят
    уходящей, и человек увидел бы «приложение уже запущено». Путь и номер
    идут аргументами оболочки, а не текстом скрипта: в него не попадает
    ничего от человека.
    """
    script = 'while kill -0 "$1" 2>/dev/null; do sleep 0.2; done; '
    shell = "sh"
    if maintenance_fd is not None:
        # dash cannot close inherited fd >=10. Bash is shipped by SteamOS;
        # availability is checked before replacing the image. Only our int fd
        # enters script text; the user path and PID remain positional args.
        shell = "/bin/bash"
        script += f"exec {maintenance_fd}>&-; "
    script += 'exec "$0"'
    return [shell, "-c", script, str(appimage), str(pid)]


def update_command(setup: Path, *, pid: int) -> list[str]:
    """Тихая установка новой версии поверх этой — и запуск приложения после неё."""
    return [str(setup), SILENTLY, NO_QUESTIONS, NO_REBOOT, f"{AFTER_PROCESS}{pid}", RESTART_AFTER]
