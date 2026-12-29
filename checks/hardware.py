"""Приложение на чужом железе: другие драйверы, экраны и настройки.

Разработчик видит одну машину. Пользователь ставит приложение на всё
подряд: ноутбук 1366×768 с масштабом 125%, рабочий стол по удалёнке без
видеокарты, виртуалку, немецкую Windows. Половина этих условий
воспроизводится переменными среды прямо здесь.

Каждая настройка проверяется **отдельным процессом**: способ отрисовки и
масштаб задаются до создания приложения Qt и в одном процессе не
меняются. Дочерний процесс поднимает настоящее приложение, дожидается
показанного кадра, обходит все страницы и отвечает одной строкой.

Что считается сбоем:

* процесс не дожил до конца — на этом сочетании приложение не запустится;
* кадр не показан — окно есть, но пустое (так выглядит сломанный драйвер);
* жалоба QML — привязка молча превратилась в пустоту;
* карточка нулевой высоты — страница показывает один заголовок;
* окно не помещается на экран — нижний край с кнопками под панелью задач.

Запуск::

    .venv\\Scripts\\python.exe -m checks.hardware
    .venv\\Scripts\\python.exe -m checks.hardware --only графика
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

# Уровень для сборщика (см. checks/registry.py).
# Шестнадцать сочетаний, каждое отдельным процессом — минуты.
BUILD_CHECK = "full"


ROOT = Path(__file__).resolve().parents[1]

# Разрешения, с которыми приложение встретится чаще всего, в логических
# точках — это то, что видит разметка: экран, поделённый на масштаб.
#
# Эмулируются они масштабом: на экране 2560 точек ширины масштаб 1,875
# даёт разметке ровно 1366 — столько же, сколько настоящий ноутбук.
# Приложение при этом не подозревает подмены.
SCREENS = {
    # ASCII ``x`` здесь намеренно: Windows PowerShell 5.1 нередко оставляет
    # stdout Python в cp1251, где знака умножения нет. Диагностика чужого
    # железа не должна сама падать из-за украшения в названии экрана.
    "1366x768 ноутбук": 1366,
    "1366x768 при 125%": 1092,
    "1920x1080": 1920,
    "1920x1080 при 150%": 1280,
    "1280x720": 1280,
}

# Способы отрисовки. Программная обязана работать везде: это последняя
# ступень, на которую спускается приложение с неисправным драйвером.
BACKENDS = ("d3d11", "opengl", "software")

# Масштабы интерфейса Windows.
SCALES = ("1.0", "1.25", "1.5", "2.0")

# Языки системы: разделитель дробной части и порядок дат отличаются.
LOCALES = ("ru_RU", "en_US", "de_DE", "C")

# Имя пользователя Windows часто пишут кириллицей, а «C:\Users\Иван
# Петров» — это ещё и пробел. Оба случая ломали приложения не раз.
# Имя папки не может заканчиваться пробелом — Windows его отбрасывает, и
# путь перестаёт существовать. Поэтому длинный случай собран из вложений.
DATA_DIRS = {
    "кириллица в пути": "Иван Петров",
    "пробелы и точки": "Local App Data v1.2",
    "глубокая вложенность": "/".join(["Документы и настройки"] * 6),
}


def child() -> int:
    """Один прогон приложения. Печатает итог строкой JSON."""
    sys.path.insert(0, str(ROOT))
    sys.path.insert(0, str(ROOT / "src"))

    import checks.common  # noqa: F401  (песочница вместо каталога пользователя)

    # Каталог данных с чужими буквами в имени. Песочницу проверка ставит
    # при импорте, поэтому подменять её нужно уже после — и сбросить кеш
    # путей, иначе первый же вызов вернёт прежнее значение.
    custom = os.environ.get("MDA_CHECK_DATA_DIR")
    if custom:
        Path(custom).mkdir(parents=True, exist_ok=True)
        os.environ["LOCALAPPDATA"] = custom
        from mediadl.utils import paths as _paths

        _paths.app_data_dir.cache_clear()
        _paths.is_portable.cache_clear()


    from checks.common import (
        PAGES,
        QmlComplaints,
        block,
        count_frames,
        start_application,
        transparent_window,
        walk,
    )

    idle = block
    complaints = QmlComplaints()
    transparent_window()
    stand = start_application()
    controllers, window = stand.controllers, stand.window
    frames = count_frames(window)

    idle(2.5)

    # Место, которое система отвела окну: экран без панели задач, в тех же
    # логических точках, в которых считается разметка.
    from PySide6.QtGui import QGuiApplication

    area = QGuiApplication.primaryScreen().availableGeometry()
    fits = (window.property("width") <= area.width()
            and window.property("height") <= area.height())

    collapsed: list[str] = []
    for index, _name in PAGES:
        controllers["app"].navigate(index)
        idle(0.6)
        for item in walk(window):
            if (item.metaObject().className().startswith("Card")
                    and item.property("visible") is True
                    and float(item.property("height") or 0) == 0):
                collapsed.append(f"страница {index}")
                break

    from mediadl.utils import paths

    print("ИТОГ " + json.dumps({
        "frames": frames(),
        "fits": bool(fits),
        "window": [window.property("width"), window.property("height")],
        "screen": [area.width(), area.height()],
        "complaints": complaints[:3],
        "collapsed": collapsed,
        "database": (paths.app_data_dir() / "mda.db").is_file(),
    }, ensure_ascii=False))
    return 0


def run_case(env: dict[str, str]) -> tuple[bool, str]:
    """Запустить дочерний процесс и разобрать его ответ."""
    child_env = dict(os.environ)
    child_env.update(env)
    child_env["QT_QPA_PLATFORM"] = "windows"
    # Без этого Python пишет в трубу кодировкой консоли (cp1251), а читаем
    # мы UTF-8: русский заголовок строки итога превращается в мусор, и
    # разобрать ответ становится нечем.
    child_env["PYTHONIOENCODING"] = "utf-8"

    try:
        finished = subprocess.run(
            [sys.executable, "-m", "checks.hardware", "--child"],
            cwd=ROOT, env=child_env, capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=180,
        )
    except subprocess.TimeoutExpired:
        return False, "процесс завис"

    if finished.returncode != 0:
        tail = (finished.stderr or "").strip().splitlines()
        return False, f"процесс упал ({finished.returncode}): {tail[-1] if tail else '—'}"

    line = next((row for row in finished.stdout.splitlines()
                 if row.startswith("ИТОГ ")), "")
    if not line:
        return False, "приложение не дошло до конца"

    result = json.loads(line[5:])
    window = f"{result['window'][0]}x{result['window'][1]}"
    screen = f"{result['screen'][0]}x{result['screen'][1]}"
    if not result["frames"]:
        return False, "ни одного показанного кадра — окно пустое"
    if result["complaints"]:
        return False, "жалоба QML: " + result["complaints"][0][:90]
    if result["collapsed"]:
        return False, "карточка нулевой высоты: " + ", ".join(result["collapsed"][:3])
    if not result["fits"]:
        return False, f"окно {window} не помещается в экран {screen}"
    if not result["database"]:
        return False, "база данных не создана"
    return True, f"экран {screen}, окно {window}, кадров {result['frames']}"


def screen_width() -> int:
    """Ширина экрана в точках — от неё считается масштаб для эмуляции."""
    from PySide6.QtGui import QGuiApplication

    app = QGuiApplication.instance() or QGuiApplication([sys.argv[0]])
    return app.primaryScreen().geometry().width()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--child", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--only", default="", help="только один раздел")
    arguments = parser.parse_args()

    if arguments.child:
        return child()

    from checks.common import Report

    report = Report("Приложение на чужом железе")
    real = screen_width()
    report.note(f"экран этой машины: {real} точек по ширине")

    if arguments.only in ("", "графика"):
        report.section("Способ отрисовки")
        for backend in BACKENDS:
            ok, detail = run_case({"MDA_GRAPHICS": backend})
            report.check(f"работает на «{backend}»", ok, detail)

    if arguments.only in ("", "экраны"):
        report.section("Экраны, каких у разработчика нет")
        for title, logical in SCREENS.items():
            scale = round(real / logical, 3)
            ok, detail = run_case({"QT_SCALE_FACTOR": str(scale)})
            report.check(f"помещается на {title}", ok, detail)

    if arguments.only in ("", "масштаб"):
        report.section("Масштаб интерфейса Windows")
        for scale in SCALES:
            ok, detail = run_case({"QT_SCALE_FACTOR": scale})
            report.check(f"масштаб {scale}", ok, detail)

    if arguments.only in ("", "языки"):
        report.section("Язык системы")
        for locale in LOCALES:
            ok, detail = run_case({"LC_ALL": locale, "LANG": locale})
            report.check(f"язык {locale}", ok, detail)

    if arguments.only in ("", "пути"):
        report.section("Каталог данных с чужими буквами в пути")
        base = Path(tempfile.gettempdir())
        for title, folder in DATA_DIRS.items():
            ok, detail = run_case({"MDA_CHECK_DATA_DIR": str(base / folder)})
            report.check(title, ok, detail)

    return report.finish()


if __name__ == "__main__":
    sys.exit(main())
