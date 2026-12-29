"""Что получилось из набора оформления — на настоящем экране.

Заглушка проверяет, что JSON разобрался. Она не покажет, что подписи
не читаются на фоне, что иконки съехали и что светлая тема осталась
тёмной. Этот стенд собирает витрину из настоящих компонентов приложения
и настоящей темы: палитра, шрифты, кнопки, поля, значки, пустой экран.

Два режима:

* без ключей — печатает сводку набора и молча закрывается, годится для
  быстрой проверки после правки JSON;
* с ``--window`` — открывает окно и держит его, пока не закроют. Тогда же
  работает ``--watch``: файл набора перечитывается на лету, и правка
  видна без перезапуска.

Запуск::

    .venv\\Scripts\\python.exe -m checks.theme
    .venv\\Scripts\\python.exe -m checks.theme --pack мой --window --watch
"""

from __future__ import annotations

import argparse
import sys

from checks.common import Report

from mediadl.config.theme import BUILTIN_NAME, available_packs, load_pack  # isort: skip
from mediadl.utils import paths  # isort: skip

# Уровень для сборщика (см. checks/registry.py).
# Набор оформления читается с диска, сети не нужно.
BUILD_CHECK = "fast"


# Разметка витрины лежит рядом с проверкой: она не часть приложения и в
# сборку попадать не должна.
SHOWCASE = "showcase.qml"


def summary(name: str, report: Report) -> int:
    """Сводка набора без единого окна."""
    pack = load_pack(name)

    report.section("Набор")
    report.check("набор загрузился тот, который просили", pack.name == name,
                 f"просили «{name}», получили «{pack.name}»")
    report.note(f"{pack.title} — {pack.author or 'без автора'}")
    if pack.description:
        report.note(pack.description)

    report.section("Что в наборе")
    report.note(f"шрифт текста: {', '.join(pack.fonts.text[:2])}")
    report.note(f"акцент: {pack.colors.accent}, вариантов: {len(pack.colors.accentPresets)}")
    report.note(f"фон тёмной: {pack.colors.dark.background}, "
                f"светлой: {pack.colors.light.background}")
    report.note(f"радиус: {pack.metrics.radius}, отступ: {pack.metrics.spacing}, "
                f"высота поля: {pack.metrics.controlHeight}")
    report.note(f"анимация: {pack.motion.fast}/{pack.motion.normal}/{pack.motion.slow} мс")

    report.section("Свои файлы")
    report.note(f"иконок заменено: {len(pack.iconFiles)}"
                + (f" ({', '.join(sorted(pack.iconFiles)[:8])})" if pack.iconFiles else ""))
    report.note(f"картинок: {len(pack.images)}"
                + (f" ({', '.join(sorted(pack.images))})" if pack.images else ""))
    report.note(f"шрифтов приложено: {len(pack.fontFiles)}")

    report.section("Проверки")
    report.check("акцент отличается от фона", pack.colors.accent != pack.colors.dark.background)
    report.check("тёмная и светлая стороны различаются",
                 pack.colors.dark.background != pack.colors.light.background)
    report.check("текст не сливается с фоном (тёмная)",
                 pack.colors.dark.text != pack.colors.dark.background)
    report.check("текст не сливается с фоном (светлая)",
                 pack.colors.light.text != pack.colors.light.background)
    report.check("глифы на месте", len(pack.icons.glyphs) >= 40,
                 f"их {len(pack.icons.glyphs)}")
    return report.finish()


def window(name: str, watch: bool, report: Report) -> int:
    """Витрина в настоящем окне."""
    from pathlib import Path

    from PySide6.QtCore import QFileSystemWatcher, QUrl
    from PySide6.QtGui import QGuiApplication
    from PySide6.QtQml import QQmlApplicationEngine, QQmlEngine, qmlRegisterSingletonType

    from mediadl.config.settings import AppSettings
    from mediadl.ui.controllers.theme_controller import ThemeController

    application = QGuiApplication.instance() or QGuiApplication(sys.argv)

    settings = AppSettings()
    settings.general.theme_pack = name
    controller = ThemeController(settings)

    def accepted_pack() -> bool:
        return report.check("показан запрошенный набор", controller.pack == name,
                            f"просили «{name}», получили «{controller.pack}»")

    if not accepted_pack():
        return report.finish()
    # Тем же способом, что в приложении: готовый экземпляр достаётся одному
    # движку, а обратный вызов — любому. Стенд, который регистрирует иначе,
    # рано или поздно разойдётся с приложением в поведении.
    QQmlEngine.setObjectOwnership(controller, QQmlEngine.ObjectOwnership.CppOwnership)
    qmlRegisterSingletonType(
        ThemeController, "MdaTheme", 1, 0, "ThemeSource", lambda _engine: controller
    )

    engine = QQmlApplicationEngine()
    engine.addImportPath(str(paths.qml_root()))
    engine.rootContext().setContextProperty("checkPack", controller.pack)

    showcase = Path(__file__).resolve().parent / SHOWCASE
    engine.load(QUrl.fromLocalFile(str(showcase)))
    if not report.check("витрина собралась", bool(engine.rootObjects())):
        return report.finish()

    if watch:
        folder = paths.themes_dir() / name if name != BUILTIN_NAME else None
        target = str((folder or Path()) / "theme.json") if folder else ""
        if target and Path(target).is_file():
            observer = QFileSystemWatcher([target])
            observer.fileChanged.connect(lambda _path: controller.reload())
            report.note(f"слежу за {target} — правьте, окно обновится само")
        else:
            report.note("следить не за чем: у встроенного набора файл в исходниках")

    report.note("окно открыто, закройте его чтобы выйти")
    application.exec()
    accepted_pack()
    return report.finish()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--pack", default=BUILTIN_NAME, help="имя набора (папка)")
    parser.add_argument("--window", action="store_true", help="показать витрину в окне")
    parser.add_argument("--watch", action="store_true",
                        help="перечитывать набор при изменении файла")
    parser.add_argument("--list", action="store_true", help="перечислить наборы и выйти")
    arguments = parser.parse_args()

    report = Report("Набор оформления")

    if arguments.list:
        for item in available_packs():
            mark = " (встроенный)" if item["builtin"] else ""
            report.note(f"{item['name']}: {item['title']}{mark}")
        report.note(f"свои наборы: {paths.themes_dir()}")
        return report.finish()

    if arguments.window:
        return window(arguments.pack, arguments.watch, report)
    return summary(arguments.pack, report)


if __name__ == "__main__":
    sys.exit(main())
