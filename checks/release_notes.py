"""Живая проверка окна заметок выпуска и повторного открытия по версии."""

from __future__ import annotations

import os
import sys

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QObject  # isort: skip

from checks.common import Loop, Report, start_application  # isort: skip
from mediadl import __version__  # isort: skip

BUILD_CHECK = "fast"


def _already_seen(controllers: dict) -> None:
    """Не дать первому кадру опередить проверки ручного открытия."""
    controllers["app"]._settings.general.release_notes_seen_version = __version__


def main() -> int:
    report = Report("Заметка выпуска")
    stand = start_application(before_window=_already_seen)
    loop = Loop()
    loop.pump(0.5)

    controller = stand.controllers["app"]
    dialog = stand.window.findChild(QObject, "releaseNotesDialog")
    body = stand.window.findChild(QObject, "releaseNotesBody")

    report.check("диалог собран", dialog is not None)
    report.check("поле текста собрано", body is not None)
    if dialog is None or body is None:
        stand.engine.deleteLater()
        return report.finish()

    report.section("Повторное открытие")
    controller.openReleaseNotes()
    opened = loop.wait_for(lambda: dialog.property("visible") is True, 2)
    report.check("клик по версии открывает окно", opened)
    report.check("показан текст текущей версии",
                 body.property("text") == controller.property("releaseNotesBody"))
    report.check("назван выпавший стиль",
                 bool(controller.property("releaseNotesStyle")))
    report.check(
        "окно помещается на экране",
        float(dialog.property("width") or 0) <= float(stand.window.property("width") or 0)
        and float(dialog.property("height") or 0) <= float(stand.window.property("height") or 0),
        f"диалог {dialog.property('width')}×{dialog.property('height')}, "
        f"окно {stand.window.property('width')}×{stand.window.property('height')}",
    )
    dialog.close()
    loop.pump(0.2)

    report.section("Один раз после обновления")
    controller._settings.general.release_notes_seen_version = ""
    first = controller.request_release_notes_if_needed()
    opened = loop.wait_for(lambda: dialog.property("visible") is True, 2)
    report.check("новая версия просит показать заметку", first and opened)
    report.check("просмотр запомнен до закрытия",
                 controller._settings.general.release_notes_seen_version == __version__)
    dialog.close()
    loop.pump(0.2)
    report.check("второй автоматический показ не повторяется",
                 controller.request_release_notes_if_needed() is False)

    stand.engine.deleteLater()
    return report.finish()


if __name__ == "__main__":
    sys.exit(main())
