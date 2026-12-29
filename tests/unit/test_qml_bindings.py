"""Привязки QML, которые не могут обновиться.

QML пересчитывает привязку, когда меняется прочитанное в ней **свойство**.
Вызов метода — не свойство: зависимости у такой привязки нет, и она
считается ровно один раз, при создании страницы.

Так «Загрузки» и «История» перестали показывать списки. Строка

    visible: queueController.model.count() > 0

вычислялась на пустой очереди при запуске приложения и оставалась
ложной навсегда: `model` отдана в QML как `constant`, а `count()` —
обычный слот. Пользователь добавлял загрузку и видел «Очередь пуста»,
пока файл качался.

Ошибки при этом нет ни одной: ни в журнале, ни в выводе QML.
"""

from __future__ import annotations

import re

import pytest

from mediadl.utils.paths import qml_root

QML_FILES = sorted(qml_root().rglob("*.qml"))

# Привязка — это «свойство: выражение». Обработчик сигнала (`onClicked:`)
# не привязка: его код выполняется заново на каждое событие, и вызывать
# методы там ровно то, что нужно.
_IS_BINDING = re.compile(r"^\s*(?!on[A-Z])(?!.*\bon[A-Z])[\w.]+\s*:\s*[^{]")

# Опасен вызов у контроллера или модели: он достаёт данные из состояния,
# которое QML не отслеживает. Аргументы не спасают — `model.get(index)`
# в делегате выглядит безобидно, а карточка задачи из-за него замирала с
# нулевым прогрессом, пока файл качался.
#
# `Math.max(...)`, `controller.timeText(position)` и подобные безопасны:
# они чистые функции от свойств, прочитанных тут же, и зависимость
# создаётся самими аргументами.
_CALL = re.compile(r"\b\w*(?:[Cc]ontroller|[Mm]odel)\.\w+\s*\(")

# Что можно звать в привязке: это не источник данных, а чистая функция от
# уже прочитанных свойств.
ALLOWED = ("Theme.alpha", "Theme.statusColor", "Theme.image", "Theme.pick",
           "Icons.glyph", "Icons.source", "Qt.rgba", "Qt.lighter", "Qt.darker",
           "Qt.fontFamilies", "toString", "toFixed", "indexOf", "join",
           "toLowerCase", "toUpperCase", "trim", "slice", "map", "filter",
           "themeController.folder", "linkController.allUrls",
           "linkController.buildOverrides",
           # Форматирует переданное число и ничего не читает у себя:
           # зависимость привязке дают аргументы.
           "controller.timeText",
           # То же: и секунда, и засечки глав приходят аргументами.
           "controller.timelineText")


def offenders(text: str) -> list[str]:
    found = []
    for line in text.split("\n"):
        if not _IS_BINDING.match(line) or not _CALL.search(line):
            continue
        if any(name in line for name in ALLOWED):
            continue
        found.append(line.strip())
    return found


def test_files_found():
    assert len(QML_FILES) >= 30


@pytest.mark.parametrize("path", QML_FILES, ids=lambda p: p.name)
def test_no_frozen_bindings(path):
    """Ключевое требование: привязка обязана уметь пересчитаться.

    Если значение приходит из метода, у привязки нет зависимости — она
    замрёт на том, что было при создании. Нужное значение отдаётся
    свойством с сигналом: `totalCount`, `visibleCount` и подобными.
    """
    found = offenders(path.read_text(encoding="utf-8"))

    assert not found, (
        f"{path.name}: привязка вызывает метод и потому никогда не "
        f"обновится: {found}"
    )
