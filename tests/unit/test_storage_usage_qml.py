"""The server storage legend must fit without horizontal scrolling."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

QML_ROOT = Path(__file__).resolve().parents[2] / "src/mediadl/ui/qml"


_PROBE = r"""
from PySide6.QtCore import QObject, Property, QPointF, QUrl, Signal
from PySide6.QtGui import QGuiApplication
from PySide6.QtQml import QQmlComponent, QQmlEngine, qmlRegisterSingletonInstance
from PySide6.QtQuick import QQuickItem, QQuickWindow  # noqa: F401
from pathlib import Path
import sys

from mediadl.config.theme import load_pack

qml_directory = Path(sys.argv[1])


class ThemeSource(QObject):
    changed = Signal()
    _tokens = load_pack().tokens()
    tokens = Property("QVariantMap", lambda _self: ThemeSource._tokens, notify=changed)


app = QGuiApplication([])
theme = ThemeSource()
qmlRegisterSingletonInstance(ThemeSource, "MdaTheme", 1, 0, "ThemeSource", theme)
engine = QQmlEngine()
engine.addImportPath(str(qml_directory))
component = QQmlComponent(
    engine, QUrl.fromLocalFile(str(qml_directory / "components/StorageUsage.qml"))
)
assert component.isReady(), [error.toString() for error in component.errors()]
labels = [
    "Первый длинный ролик · 240 МБ",
    "Второй длинный ролик · 320 МБ",
    "Третий длинный ролик · 180 МБ",
]
storage = {
    "known": True,
    "items": [
        {"title": title, "sizeText": size, "start": i / 4, "share": 0.2,
         "color": "#55aa66"}
        for i, (title, size) in enumerate([
            ("Первый длинный ролик", "240 МБ"),
            ("Второй длинный ролик", "320 МБ"),
            ("Третий длинный ролик", "180 МБ"),
        ])
    ],
    "freeText": "Свободно 260 МБ", "totalText": "Всего 1 ГБ",
}
usage = component.createWithInitialProperties({"storage": storage})
assert usage is not None, [error.toString() for error in component.errors()]
window = QQuickWindow()
usage.setParentItem(window.contentItem())
window.show()

for width in (300, 500, 900):
    window.setWidth(width)
    usage.setWidth(width)
    for _ in range(12):
        app.processEvents()
    legend = usage.findChild(QObject, "storageLegend")
    assert legend is not None
    content_width = legend.property("contentWidth")
    assert content_width is None or content_width <= legend.width() + 1, (
        width, content_width, legend.width()
    )
    def walk(item):
        for child in item.childItems():
            yield child
            yield from walk(child)

    texts = [child for child in walk(usage)
             if child.metaObject().className().startswith("QQuickText")
             and str(child.property("text") or "")]
    found = {str(item.property("text")) for item in texts}
    assert set(labels + ["Свободно 260 МБ", "Всего 1 ГБ"]) <= found, (width, found)
    for item in texts:
        point = item.mapToItem(usage, QPointF(0, 0))
        assert point.x() >= -1, (width, item.property("text"), point.x())
        assert point.x() + item.width() <= width + 1, (
            width, item.property("text"), point.x(), item.width()
        )
        assert point.y() + item.height() <= usage.implicitHeight() + 1, (
            width, item.property("text"), point.y(), item.height(), usage.implicitHeight()
        )
"""


def test_storage_labels_fit_narrow_and_wide_cards_without_scrolling() -> None:
    env = os.environ.copy()
    env["QT_QPA_PLATFORM"] = "offscreen"
    result = subprocess.run(
        [sys.executable, "-c", _PROBE, str(QML_ROOT)],
        env=env,
        capture_output=True,
        text=True,
        timeout=20,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
