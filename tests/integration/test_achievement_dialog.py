"""The shipped AppDialog renders ordinary and special notices and closes once."""

from __future__ import annotations

import os
import sys
import time
from pathlib import Path

import pytest

from tests.integration.test_statistics_timeline import _product
from tests.unit.isolated_child import run_isolated_child


@pytest.mark.parametrize(("width", "dark"), [(900, True), (400, False)])
def test_actual_achievement_app_dialog_appearance_plain_text_and_close(request, tmp_path, width, dark):
    if os.environ.get("MDA_ACHIEVEMENT_DIALOG_CHILD") != "1":
        revision = request.config.getoption("--statistics-ui-baseline-revision")
        args = (f"--statistics-ui-baseline-revision={revision}",) if revision else ()
        run_isolated_child(__file__, request.node.name, tmp_path, timeout=40,
                           env={**os.environ, "MDA_ACHIEVEMENT_DIALOG_CHILD": "1", "QT_QUICK_BACKEND": "software"},
                           pytest_args=args)
        return

    from PySide6.QtCore import QObject, QPoint, QPointF, Qt, QUrl, qInstallMessageHandler
    from PySide6.QtGui import QFontDatabase, QGuiApplication
    from PySide6.QtQml import (
        QQmlComponent,
        QQmlEngine,
        QQmlExpression,
        QQmlProperty,
        qmlRegisterSingletonInstance,
    )
    from PySide6.QtQuick import QQuickItem
    from PySide6.QtTest import QTest

    from mediadl.config.settings import AppSettings
    from mediadl.ui.controllers.theme_controller import ThemeController

    app = QGuiApplication([])
    if sys.platform == "win32":
        font = Path(os.environ["WINDIR"]) / "Fonts/segoeui.ttf"
        assert QFontDatabase.addApplicationFont(str(font)) >= 0
        assert "Segoe UI" in QFontDatabase.families()
    theme = ThemeController(AppSettings())
    qmlRegisterSingletonInstance(ThemeController, "MdaTheme", 1, 0, "ThemeSource", theme)
    _, qml = _product(request, tmp_path)
    assert (qml / "dialogs/AchievementDialog.qml").is_file(), "shipped QML has no achievement AppDialog"
    complaints = []
    old_handler = qInstallMessageHandler(lambda _kind, _context, message: complaints.append(message))
    engine = QQmlEngine()
    engine.addImportPath(str(qml))
    component = QQmlComponent(engine)
    component.setData(f'''import QtQuick
import QtQuick.Controls.Basic
import themes
import "dialogs"
ApplicationWindow {{
    width: {width}; height: 700; visible: true
    Component.onCompleted: Theme.dark = {str(dark).lower()}
    AchievementDialog {{ }}
}}'''.encode(), QUrl.fromLocalFile(str(qml / "AchievementDialogProbe.qml")))
    window = component.create()
    assert window is not None, [error.toString() for error in component.errors()]
    dialog = window.findChild(QObject, "achievementDialog")
    assert dialog is not None
    acknowledgements = []
    dialog.acknowledged.connect(acknowledgements.append)

    def wait(predicate):
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline:
            app.processEvents()
            if predicate():
                return
            QTest.qWait(5)
        assert predicate(), complaints

    def walk(item):
        yield item
        for child in item.childItems():
            yield from walk(child)

    def visible_items():
        content = dialog.property("contentItem")
        assert isinstance(content, QQuickItem)
        return [item for item in walk(content) if item.isVisible()]

    try:
        normal = {"id": "ordinary-earned", "scope": "downloads", "title": "Обычная <b>награда</b>",
                  "hint": "Подтверждённое условие <i>без разметки</i>", "hidden": False}
        dialog.setProperty("notice", normal)
        dialog.open()
        wait(lambda: dialog.property("opened") is True)
        assert dialog.property("modal") is True
        assert dialog.property("focus") is True
        normal_color = dialog.property("iconColor")
        items = visible_items()
        title = next(item for item in items if item.property("text") == normal["title"])
        hint = next(item for item in items if item.property("text") == normal["hint"])
        for text in (title, hint):
            plain, undefined = QQmlExpression(engine.rootContext(), text, "textFormat === 0").evaluate()
            assert plain and not undefined, "earned notice interpreted title or condition as rich text"
        normal_title_color = title.property("color")
        normal_border = max(float(QQmlProperty.read(item, "border.width") or 0) for item in items)
        button = window.findChild(QObject, "achievementAcknowledge")
        assert button is not None
        point = button.mapToScene(QPointF(button.width() / 2, button.height() / 2))
        QTest.mouseClick(window, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier,
                         QPoint(round(point.x()), round(point.y())))
        wait(lambda: acknowledgements == ["ordinary-earned"] and dialog.property("visible") is False)
        special = {**normal, "id": "secret-earned", "title": "Невидимая страховка", "hidden": True}
        dialog.setProperty("notice", special)
        dialog.open()
        wait(lambda: dialog.property("opened") is True)
        assert dialog.property("iconColor") != normal_color
        assert "Особое" in dialog.property("title")
        items = visible_items()
        secret_title = next(item for item in items if special["title"] in str(item.property("text") or ""))
        assert str(secret_title.property("text")).startswith("✦")
        assert secret_title.property("color") != normal_title_color
        special_border = max(float(QQmlProperty.read(item, "border.width") or 0) for item in items)
        assert special_border > normal_border, "special award has the same frame emphasis as an ordinary award"
        for item in items:
            if item.width() <= 0 or item.height() <= 0:
                continue
            spot = item.mapToScene(QPointF())
            assert spot.x() >= -1 and spot.x() + item.width() <= width + 1
        QTest.keyClick(window, Qt.Key.Key_Escape)
        wait(lambda: acknowledgements == ["ordinary-earned", "secret-earned"]
             and dialog.property("visible") is False)
        assert not complaints, complaints
    finally:
        window.close()
        window.deleteLater()
        app.processEvents()
        qInstallMessageHandler(old_handler)
