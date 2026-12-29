"""Нарисовано ли то, что задумано: проверка по пикселям.

Два случая, и оба нашлись глазами, а не тестами.

Кнопка сравнивала цвет со строкой `"transparent"` — QML не приводит цвет
к строке, сравнение всегда истинно, и вместо цвета варианта кнопка брала
пустой «свой цвет». Все залитые кнопки приложения были прозрачными с
первой версии.

Счётчик у пункта меню красил и кружок, и цифру акцентом: у выбранного
пункта цифра пропадала — кружок будто затирал её.

Ни QML, ни ruff, ни контракт темы такого не видят: свойства на месте,
жалоб нет, цвета из набора. Видно только в пикселях. Всё идёт в отдельном
процессе: синглтон темы регистрируется один раз за жизнь процесса.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

TIMEOUT_SEC = 120

CASES = (
    "заливка-кнопок",
    "цифра-на-счётчике",
    "счётчик-на-свёрнутом",
    "карточка-на-программной-графике",
    "файловая-иконка-на-программной-графике",
)


@pytest.mark.parametrize("case", CASES)
def test_it_is_painted_as_promised(case):
    """Ключевое требование: цвет доходит до пикселей, а не только до свойств."""
    completed = subprocess.run(
        [sys.executable, str(Path(__file__).resolve()), case],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=TIMEOUT_SEC,
    )

    assert completed.returncode == 0, completed.stdout + completed.stderr


# --------------------------------------------------------------- отдельный процесс

BUTTONS = """
import QtQuick
import QtQuick.Layouts
import themes
import "components"

Rectangle {
    id: sheet
    width: 720
    height: 120
    color: Theme.background

    // Наружу — чтобы проверка сравнивала пиксели с тем же набором, а не с
    // цифрами, переписанными в неё руками.
    property color accentColor: Theme.accent
    property color dangerColor: Theme.danger
    property color pageColor: Theme.background

    RowLayout {
        anchors.centerIn: parent
        spacing: 20

        AppButton { objectName: "первая"; text: "Главная"; variant: "primary" }
        AppButton { objectName: "вторая"; text: "Опасная"; variant: "danger" }
        AppButton { objectName: "третья"; text: "Тихая"; variant: "ghost" }
    }
}
"""

BADGE = """
import QtQuick
import themes
import "components"

Rectangle {
    width: 300
    height: 120
    color: Theme.surface

    NavItem {
        anchors.centerIn: parent
        width: 240
        text: "Совместный просмотр"
        iconName: Icons.video
        active: true
        badgeCount: 3
    }
}
"""

COLLAPSED = """
import QtQuick
import themes
import "components"

Rectangle {
    width: 200
    height: 120
    color: Theme.surface

    // Меню сворачивают в работающем приложении, а не при запуске.
    property bool folded: false

    // Пункт живёт развёрнутым, пока человек не свернёт меню. Так же он
    // и создаётся: поломка вылезает именно на переходе.
    NavItem {
        objectName: "пункт"
        anchors.centerIn: parent
        width: parent.folded ? 64 : 200
        text: "Очередь"
        iconName: Icons.queue
        collapsed: parent.folded
        badgeCount: 3
    }
}
"""

SOFTWARE_CARD = """
import QtQuick
import themes
import "components"

Rectangle {
    width: 600
    height: 160
    color: Theme.background

    Card {
        objectName: "карточка"
        anchors.centerIn: parent
        width: 480
        height: 100
        elevated: true

        Text {
            anchors.centerIn: parent
            text: "Содержимое карточки"
            color: Theme.text
        }
    }
}
"""

SOFTWARE_ICON = """
import QtQuick
import themes
import "components"

Rectangle {
    id: sheet
    width: 160
    height: 160
    color: Theme.background
    property color pageColor: Theme.background

    AppIcon {
        objectName: "иконка"
        anchors.centerIn: parent
        name: Icons.play
        size: 64
        color: Theme.accent
    }
}
"""

# Какая доля кружка обязана отличаться от заливки. Цифра «3» занимает
# заметно больше: даже единица со сглаживанием даёт около десятой части.
INK_SHARE = 0.03


def _window(sheet, width: int, height: int, application):
    import time

    from PySide6.QtQml import QQmlExpression, qmlContext
    from PySide6.QtQuick import QQuickItem, QQuickWindow

    window = QQuickWindow()
    window.setWidth(width)
    window.setHeight(height)
    assert isinstance(sheet, QQuickItem)
    sheet.setParentItem(window.contentItem())
    window.show()
    images = [item for item in sheet.findChildren(QQuickItem)
              if item.inherits("QQuickImage") and not item.property("source").isEmpty()]
    if images:
        # Image.asynchronous не обещает готовность через 250 мс. Ждём
        # декодирование, затем grabWindow сам синхронно рисует этот кадр.
        # Внешний предел процесса остаётся прежним (TIMEOUT_SEC).
        deadline = time.monotonic() + TIMEOUT_SEC - 5
        while True:
            application.processEvents()
            states = [QQmlExpression(qmlContext(item), item, "status").evaluate()
                      for item in images]
            assert all(not undefined and state != 3 for state, undefined in states), states
            if all(state == 1 for state, _undefined in states):
                break
            assert time.monotonic() < deadline, f"file images did not become Ready: {states}"
            time.sleep(0.005)
    else:
        for _ in range(50):
            application.processEvents()
            time.sleep(0.005)
    picture = window.grabWindow()
    window.hide()
    return picture


def _buttons(sheet, picture) -> int:
    from PySide6.QtQuick import QQuickItem

    expected = {
        "первая": sheet.property("accentColor"),
        "вторая": sheet.property("dangerColor"),
        "третья": sheet.property("pageColor"),
    }

    for name, wanted in expected.items():
        button = sheet.findChild(QQuickItem, name)
        if button is None:
            print("кнопки нет в дереве:", name)
            return 1
        # Заливку смотрим над подписью, а не в середине кнопки: в середине
        # стоит текст. На Windows у платформы `offscreen` шрифтов нет, и
        # середина была пустой заливкой; на Linux `offscreen` берёт
        # настоящие шрифты через fontconfig, и середина попадала в букву —
        # чёрный пиксель подписи вместо цвета кнопки. Три точки по ширине в
        # верхней полосе, далеко от скруглённых углов и от строки.
        area = button.mapRectToScene(button.boundingRect())
        row = int(area.top() + max(3.0, area.height() * 0.12))
        for share in (0.3, 0.5, 0.7):
            column = int(area.left() + area.width() * share)
            seen = picture.pixelColor(column, row)
            if seen.rgb() != wanted.rgb():
                print(
                    f"кнопка «{name}»: ждали {wanted.name()}, на экране {seen.name()} "
                    f"в точке ({column}, {row})"
                )
                return 1

    return 0


def _badge(sheet, picture) -> int:
    """Цифра на кружке должна быть видна: считаем непохожие пиксели."""
    from PySide6.QtQuick import QQuickItem

    badge = sheet.findChild(QQuickItem, "счётчик")
    if badge is None:
        print("кружка счётчика нет в дереве")
        return 1

    corner = badge.mapToScene(badge.boundingRect().topLeft())
    width = int(badge.property("width") or 0)
    height = int(badge.property("height") or 0)
    fill = badge.property("color")
    if width <= 0 or height <= 0:
        print("кружок нулевого размера")
        return 1

    ink = 0
    total = 0
    for row in range(int(corner.y()) + 2, int(corner.y()) + height - 2):
        for column in range(int(corner.x()) + 2, int(corner.x()) + width - 2):
            seen = picture.pixelColor(column, row)
            total += 1
            # Сглаживание даёт полутона, поэтому смотрим на заметную
            # разницу, а не на точное несовпадение.
            if (abs(seen.red() - fill.red()) + abs(seen.green() - fill.green())
                    + abs(seen.blue() - fill.blue())) > 90:
                ink += 1

    if total == 0 or ink / total < INK_SHARE:
        print(f"цифры на кружке не видно: своих пикселей {ink} из {total}")
        return 1
    return 0


def _fold(sheet, application):
    """Показать пункт развёрнутым, потом свернуть меню — как человек.

    Именно на этом переходе якорь и перебивал привязку: пока меню
    развёрнуто, счётчик стоит у правого края по якорю, и после
    сворачивания он там же и остаётся — далеко за краем узкой полосы.
    """
    import time

    from PySide6.QtQuick import QQuickItem, QQuickWindow

    window = QQuickWindow()
    window.setWidth(200)
    window.setHeight(120)
    assert isinstance(sheet, QQuickItem)
    sheet.setParentItem(window.contentItem())
    window.show()
    for _ in range(20):
        application.processEvents()

    sheet.setProperty("folded", True)
    # Ширина и значок едут с анимацией: ждём, пока движение кончится.
    for _ in range(60):
        application.processEvents()
        time.sleep(0.01)

    picture = window.grabWindow()
    window.hide()
    return picture


def _collapsed_badge(sheet, picture) -> int:
    """Счётчик узкого меню: на месте и с видимой цифрой.

    Место считалось привязкой к `x`, а рядом стоял якорь `anchors.right`.
    Якорь, сработав хоть раз, перебивает привязку насовсем: пункт сначала
    рисуется развёрнутым, счётчик встаёт к правому краю — и после
    сворачивания меню остаётся там же, в ста семидесяти точках от узкой
    полосы. На экране это выглядит как «цифра пропала».
    """
    from PySide6.QtQuick import QQuickItem

    item = sheet.findChild(QQuickItem, "пункт")
    badge = sheet.findChild(QQuickItem, "счётчик")
    if item is None or badge is None:
        print("пункта или кружка нет в дереве")
        return 1

    inside = badge.mapToItem(item, 0, 0)
    width = float(badge.property("width") or 0)
    height = float(badge.property("height") or 0)
    if not (inside.x() >= 0 and inside.x() + width <= float(item.property("width"))):
        print(
            f"кружок ушёл из пункта: x={inside.x():.0f}, ширина {width:.0f}, "
            f"пункт {item.property('width')}"
        )
        return 1
    if not (inside.y() >= 0 and inside.y() + height <= float(item.property("height"))):
        print(f"кружок ушёл из пункта по высоте: y={inside.y():.0f}")
        return 1

    return _badge(sheet, picture)


def _software_card(sheet, picture) -> int:
    """Программный Qt обязан рисовать карточку, даже если тени недоступны."""
    from PySide6.QtCore import QPointF
    from PySide6.QtQuick import QQuickItem

    card = sheet.findChild(QQuickItem, "карточка")
    if card is None:
        print("карточки нет в дереве")
        return 1
    corner = card.mapToScene(QPointF(8, 8))
    seen = picture.pixelColor(int(corner.x()), int(corner.y()))
    wanted = card.property("color")
    if seen.rgb() != wanted.rgb():
        print(
            "программная графика не нарисовала карточку: "
            f"ждали {wanted.name()}, на экране {seen.name()}"
        )
        return 1
    return 0


def _software_icon(sheet, picture) -> int:
    """Файловая иконка остаётся видна без шейдера перекрашивания."""
    from PySide6.QtCore import QPointF
    from PySide6.QtQuick import QQuickItem

    icon = sheet.findChild(QQuickItem, "иконка")
    if icon is None:
        print("иконки нет в дереве")
        return 1
    corner = icon.mapToScene(QPointF(0, 0))
    width = int(icon.property("width") or 0)
    height = int(icon.property("height") or 0)
    background = sheet.property("pageColor")
    ink = 0
    for row in range(int(corner.y()), int(corner.y()) + height):
        for column in range(int(corner.x()), int(corner.x()) + width):
            if picture.pixelColor(column, row).rgb() != background.rgb():
                ink += 1
    if ink < width * height * 0.02:
        print(f"файловая иконка невидима: своих пикселей {ink}")
        return 1
    return 0


def _run(case: str) -> int:
    import os

    root = Path(__file__).resolve().parents[2]
    sys.path.insert(0, str(root / "src"))
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    if case in {
        "карточка-на-программной-графике",
        "файловая-иконка-на-программной-графике",
    }:
        # Выбирается только до QGuiApplication; потом сменить renderer уже
        # нельзя, поэтому каждый случай и работает отдельным процессом.
        os.environ["QT_QUICK_BACKEND"] = "software"

    from PySide6.QtCore import QUrl
    from PySide6.QtGui import QGuiApplication
    from PySide6.QtQml import QQmlComponent, QQmlEngine, qmlRegisterSingletonInstance

    # Импорт до создания объектов: без него PySide отдаёт их как обычные
    # QObject, у которых нет ни геометрии, ни `findChild` по дереву.
    from PySide6.QtQuick import QQuickItem  # noqa: F401

    from mediadl.config.settings import AppSettings
    from mediadl.ui.controllers.theme_controller import ThemeController
    from mediadl.utils.paths import qml_root

    application = QGuiApplication.instance() or QGuiApplication([])
    controller = ThemeController(AppSettings())
    if case == "файловая-иконка-на-программной-графике":
        controller._tokens["iconFiles"]["play"] = QUrl.fromLocalFile(
            str(root / "src" / "mediadl" / "resources" / "icons" / "app.png")
        ).toString()
    qmlRegisterSingletonInstance(
        ThemeController, "MdaTheme", 1, 0, "ThemeSource", controller
    )

    engine = QQmlEngine()
    engine.addImportPath(str(qml_root()))
    component = QQmlComponent(engine)
    source = {
        "заливка-кнопок": BUTTONS,
        "цифра-на-счётчике": BADGE,
        "счётчик-на-свёрнутом": COLLAPSED,
        "карточка-на-программной-графике": SOFTWARE_CARD,
        "файловая-иконка-на-программной-графике": SOFTWARE_ICON,
    }.get(case, BADGE)
    component.setData(source.encode("utf-8"), QUrl.fromLocalFile(str(qml_root() / "проба.qml")))
    sheet = component.create()
    if sheet is None:
        print("не собралось:", [error.toString() for error in component.errors()])
        return 1

    if case == "заливка-кнопок":
        return _buttons(sheet, _window(sheet, 720, 120, application))
    if case == "цифра-на-счётчике":
        return _badge(sheet, _window(sheet, 300, 120, application))
    if case == "счётчик-на-свёрнутом":
        return _collapsed_badge(sheet, _fold(sheet, application))
    if case == "карточка-на-программной-графике":
        return _software_card(sheet, _window(sheet, 600, 160, application))
    if case == "файловая-иконка-на-программной-графике":
        return _software_icon(sheet, _window(sheet, 160, 160, application))

    print("неизвестный случай:", case)
    return 1


if __name__ == "__main__":
    sys.exit(_run(sys.argv[1]))
