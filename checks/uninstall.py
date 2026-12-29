r"""Деинсталлятор ждёт, пока приложение отпустит свои файлы.

Кнопка «Удалить приложение» в настройках запускает деинсталлятор и
закрывает приложение — в таком порядке: закрывшись первым, оно не успело
бы ничего запустить. Несколько мгновений программа ещё жива и держит свой
exe и десятки DLL. Начав в этот момент, деинсталлятор убирал что мог и
заканчивал словами «часть элементов не удалось удалить», а в каталоге
оставалась половина программы — следующая установка спрашивала, ставить
ли в уже существующую папку.

Ожидание написано на Pascal и живёт в `packaging/uninstall_wait.iss`.
Прочитать его глазами мало: `external 'OpenProcess@kernel32.dll'` Inno
проверяет не при сборке, а при вызове — опечатка в имени пройдёт
компиляцию и вылезет отказом у человека, который нажал «Удалить».

Поэтому здесь собирается **настоящий** пробный установщик с тем же
файлом, ставится, и его деинсталлятор запускается дважды: с номером
живого процесса и без него. Разница во времени и есть проверяемое.

Тем же пробным установщиком проверяется и второй договор — мьютекс
`INSTALLER_MUTEX`, которым приложение сообщает «мои файлы заняты».
Удаление из меню «Пуск» при живом приложении обязано отказать целиком,
а не убрать половину и сказать «часть элементов не удалось удалить».

Пробное приложение зовётся своим именем и имеет свой AppId — MDA на
машине оно не трогает.

Запуск::

    .venv\Scripts\python.exe -m checks.uninstall
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from checks.common import ROOT, Report
from checks.sandbox import ORIGINAL_USERPROFILE

from mediadl.app import single_instance  # isort: skip
from mediadl.services import installer  # isort: skip

# Уровень для сборщика (см. checks/registry.py).
# Нужен Inno Setup — он же нужен и самой сборке. Идёт около двадцати секунд.
BUILD_CHECK = "full"

# Сколько живёт подставной процесс. Больше времени самой установки и
# заметно больше разброса: без ожидания удаление укладывается в пару секунд.
VICTIM_LIFE_SEC = 7

# Ниже этого порога «ждали» и «не ждали» уже не различить.
WAITED_AT_LEAST_SEC = 4.0

PROBE_NAME = "MdaUninstallProbe"
# Проверяем механизм AppMutex, не блокировку установленного у пользователя
# приложения. Совпадение настоящих имён отдельно проверяет test_uninstall_button.
PROBE_MUTEX = f"{single_instance.INSTALLER_MUTEX}-probe-{os.getpid()}"

PROBE_SCRIPT = r"""[Setup]
AppName={name}
AppVersion=1
AppId={{{{9C4E77A1-2D3B-4F16-8E5C-6A0B1D2E3F44}}
DefaultDirName={{localappdata}}\{name}
OutputDir=.
OutputBaseFilename=probe
PrivilegesRequired=lowest
DisableProgramGroupPage=yes
AppMutex={mutex}

[Files]
Source: "payload.txt"; DestDir: "{{app}}"

[Code]
#include "{include}"
"""


def compiler() -> Path | None:
    """Где ISCC. Ищется там же, где его ищет сборка."""
    # Both USERPROFILE and LOCALAPPDATA are already redirected by common.
    # Read the sandbox's one pre-redirect snapshot only for tool discovery.
    profile = Path(ORIGINAL_USERPROFILE)
    places = [
        profile / "AppData" / "Local" / "Programs" / "Inno Setup 6" / "ISCC.exe",
        Path(os.environ.get("PROGRAMFILES(X86)", "")) / "Inno Setup 6" / "ISCC.exe",
        Path(os.environ.get("PROGRAMFILES", "")) / "Inno Setup 6" / "ISCC.exe",
    ]
    for place in places:
        if place.is_file():
            return place
    found = shutil.which("ISCC.exe")
    return Path(found) if found else None


def build_probe(iscc: Path, folder: Path) -> Path | None:
    """Собрать пробный установщик с настоящим кодом ожидания."""
    include = (ROOT / "packaging" / "uninstall_wait.iss").resolve()
    (folder / "payload.txt").write_text("x", encoding="utf-8")
    script = folder / "probe.iss"
    script.write_text(
        PROBE_SCRIPT.format(
            name=PROBE_NAME,
            include=str(include).replace("\\", "\\\\"),
            mutex=PROBE_MUTEX,
        ),
        encoding="utf-8",
    )
    done = subprocess.run(
        [str(iscc), str(script)], capture_output=True, text=True,
        encoding="utf-8", errors="replace", cwd=str(folder),
    )
    if done.returncode != 0:
        print(done.stdout[-800:])
        print(done.stderr[-800:])
        return None
    return folder / "probe.exe"


def install(probe: Path, target: Path) -> bool:
    """Поставить пробу во временный каталог.

    Каталог назначается ключом, а не берётся из `{localappdata}`: путь
    туда Inno спрашивает у Windows, а не у переменной среды, — песочница
    проверок его не удержала бы, и проба встала бы в настоящий профиль.
    """
    done = subprocess.run(
        [str(probe), installer.SILENTLY, "/SUPPRESSMSGBOXES", f"/DIR={target}"], check=False
    )
    if done.returncode != 0:
        print(f"Пробная установка завершилась с кодом {done.returncode}")
        return False
    for _ in range(50):
        if (target / "unins000.exe").is_file():
            return True
        time.sleep(0.2)
    return False


def remove(target: Path, *extra: str) -> float:
    """Снять пробное приложение и вернуть, сколько это заняло."""
    started = time.monotonic()
    subprocess.Popen(
        [str(target / "unins000.exe"), installer.SILENTLY, "/SUPPRESSMSGBOXES", *extra]
    )
    while target.exists() and time.monotonic() - started < 40:
        time.sleep(0.2)
    return time.monotonic() - started


def busy_process() -> subprocess.Popen[bytes]:
    """Процесс, который точно проживёт известное время."""
    return subprocess.Popen(
        [sys.executable, "-c", f"import time; time.sleep({VICTIM_LIFE_SEC})"],
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )


def running_application() -> subprocess.Popen[bytes]:
    """Процесс, который заявляет установщику то же, что и приложение.

    Тем же вызовом, что `single_instance`, но с именем пробной установки:
    настоящее приложение пользователя не должно влиять на проверку.
    """
    return subprocess.Popen(
        [sys.executable, "-c",
         "import ctypes, time; "
         "ctypes.windll.kernel32.CreateMutexW(None, False, "
         f"{PROBE_MUTEX!r}); "
         f"time.sleep({VICTIM_LIFE_SEC * 3})"],
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )


def refused(target: Path) -> bool:
    """Отказался ли деинсталлятор, не тронув каталог."""
    done = subprocess.run(
        [str(target / "unins000.exe"), installer.SILENTLY, "/SUPPRESSMSGBOXES"],
        check=False, timeout=60,
    )
    return done.returncode != 0 and (target / "unins000.exe").is_file()


def main() -> int:
    report = Report("Ожидание перед удалением")

    iscc = compiler()
    if not report.check("Inno Setup найден", iscc is not None,
                        "без ISCC не собрать пробный установщик"):
        return report.finish()
    assert iscc is not None

    folder = Path(tempfile.mkdtemp(prefix="mda-uninstall-"))
    target = folder / "installed"
    try:
        report.section("Пробный установщик")
        probe = build_probe(iscc, folder)
        if not report.check("собран с настоящим кодом ожидания", probe is not None):
            return report.finish()
        assert probe is not None

        report.section("Ждёт названный процесс")
        if not report.check("пробное приложение поставлено", install(probe, target)):
            return report.finish()

        victim = busy_process()
        waited = remove(target, f"{installer.AFTER_PROCESS}{victim.pid}")
        victim.wait(timeout=30)
        report.check(
            "удаление дождалось конца процесса",
            waited >= WAITED_AT_LEAST_SEC,
            f"кончилось за {waited:.1f} с, а процесс жил {VICTIM_LIFE_SEC} с",
        )
        report.check("каталог убран", not target.exists())

        report.section("Без номера не ждёт")
        if not report.check("пробное приложение поставлено заново", install(probe, target)):
            return report.finish()

        idle = busy_process()
        alone = remove(target)
        idle.kill()
        report.check(
            "удаление без номера идёт сразу",
            alone < WAITED_AT_LEAST_SEC,
            f"заняло {alone:.1f} с — столько же, сколько с ожиданием: "
            "проверка не различает эти случаи",
        )
        report.note(f"с ожиданием {waited:.1f} с, без него {alone:.1f} с")

        report.section("Работающее приложение останавливает удаление")
        if not report.check("пробное приложение поставлено в третий раз",
                            install(probe, target)):
            return report.finish()

        # Удаление из меню «Пуск» при живом приложении. Ждать здесь некого:
        # номера процесса нет, — и деинсталлятор обязан отказать словами
        # «закройте MDA», а не убрать половину и сказать «не удалось».
        application = running_application()
        time.sleep(1.0)
        try:
            report.check(
                "при живом приложении деинсталлятор отказывает целиком",
                refused(target),
                "удаление пошло при занятых файлах",
            )
        finally:
            application.kill()
            application.wait(timeout=10)
        time.sleep(0.5)
        report.check("после выхода приложения удаляется",
                     remove(target) < 40 and not target.exists())
    finally:
        if target.exists():
            remove(target)
        shutil.rmtree(folder, ignore_errors=True)

    return report.finish()


if __name__ == "__main__":
    sys.exit(main())
