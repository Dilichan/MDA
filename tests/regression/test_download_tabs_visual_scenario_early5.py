"""Round 5 critic check for the painted state of route-controlled tabs."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
QML = ROOT / "src" / "mediadl" / "ui" / "qml"


def test_new_download_page_does_not_paint_the_departed_route():
    """The destination heading and its highlighted pill must change together.

    Each download page owns a persisted ``DownloadTabs`` instance.  While a
    page is hidden its indicator sits on the route that was visible when the
    page was left.  On return, ``currentIndex`` changes immediately but the
    indicator animates from that stale position, briefly painting the old tab
    under the new page heading.  That is the contradictory state visible in
    the user's screenshots (for example, heading "History", pill "Queue").
    """
    completed = subprocess.run(
        [sys.executable, str(Path(__file__).resolve()), "--qml-harness"],
        cwd=ROOT,
        text=True,
        capture_output=True,
        timeout=30,
        check=False,
    )

    assert completed.returncode == 0, completed.stdout + completed.stderr


def _qml_harness() -> int:
    import os

    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

    from PySide6.QtCore import Property, QObject, QUrl, Signal, Slot
    from PySide6.QtGui import QGuiApplication
    from PySide6.QtQml import QQmlComponent, QQmlEngine, qmlRegisterSingletonInstance
    from PySide6.QtQuick import QQuickItem
    from PySide6.QtTest import QTest

    sys.path.insert(0, str(ROOT / "src"))
    from mediadl.config.theme import load_pack

    class StubTheme(QObject):
        changed = Signal()
        _pack = load_pack().tokens()
        tokens = Property("QVariantMap", lambda _self: StubTheme._pack, notify=changed)

    class StubApp(QObject):
        routeChanged = Signal()

        def __init__(self) -> None:
            super().__init__()
            self._route = "download"

        currentRoute = Property(
            str,
            lambda self: self._route,
            lambda self, route: self._change(route),
            notify=routeChanged,
        )

        def _change(self, route: str) -> None:
            if route != self._route:
                self._route = route
                self.routeChanged.emit()

        @Slot(str)
        def navigateTo(self, route: str) -> None:
            self._change(route)

    application = QGuiApplication.instance() or QGuiApplication([])
    theme_source = StubTheme()
    qmlRegisterSingletonInstance(StubTheme, "MdaTheme", 1, 0, "ThemeSource", theme_source)
    engine = QQmlEngine()
    engine.addImportPath(str(QML))
    app = StubApp()
    engine.rootContext().setContextProperty("appController", app)

    component = QQmlComponent(engine)
    component.setData(
        b"""
            import QtQuick
            import QtQuick.Controls.Basic
            import QtQuick.Layouts
            import themes
            import "components"

            ApplicationWindow {
                width: 900
                height: 260
                visible: true

                StackLayout {
                    anchors.fill: parent
                    currentIndex: appController.currentRoute === "queue" ? 1
                                  : appController.currentRoute === "history" ? 2 : 0

                    DownloadTabs { objectName: "downloadTabs" }
                    DownloadTabs { objectName: "queueTabs" }
                    DownloadTabs { objectName: "historyTabs" }
                }
            }
        """,
        QUrl.fromLocalFile(str(QML / "DownloadTabsVisualCriticHarness.qml")),
    )
    window = component.create()
    errors = [error.toString() for error in component.errors()]
    if window is None or errors:
        print("\n".join(errors) or "QML harness did not create a window")
        return 2

    application.processEvents()
    QTest.qWait(300)
    download = window.findChild(QQuickItem, "downloadTabs")
    queue = window.findChild(QQuickItem, "queueTabs")
    if download is None or queue is None:
        print("QML harness did not expose the download tab controls")
        return 2

    # SegmentedControl declares the full-size background first and the narrow
    # moving indicator second.  Identify the indicator by geometry instead of
    # relying on a private QML id.
    def indicator(control):
        candidates = [
            item
            for item in control.childItems()
            if "Rectangle" in item.metaObject().className()
            and 0 < float(item.height()) < float(control.height())
        ]
        if len(candidates) != 1:
            print(
                "could not identify indicator: "
                + repr(
                    [
                        (item.metaObject().className(), item.x(), item.width(), item.height())
                        for item in control.childItems()
                    ]
                )
            )
            return None
        return candidates[0]

    queue_indicator = indicator(queue)
    if queue_indicator is None:
        return 2

    # All three controls have settled on Add.  Navigating to Queue reveals a
    # different persisted control.  Its currentIndex is already 1, but its pill
    # must not remain under Add while the Queue page heading is visible.
    download.activate(1)
    application.processEvents()
    immediate_x = float(queue_indicator.x())
    index = int(queue.property("currentIndex"))
    QTest.qWait(300)
    settled_x = float(queue_indicator.x())

    if index != 1:
        print(f"route binding itself is stale: currentIndex={index}")
        return 1
    if abs(immediate_x - settled_x) > 1.0:
        print(
            "Queue heading became visible while its pill still painted the "
            f"departed tab: x={immediate_x:.1f}, correct x={settled_x:.1f}"
        )
        return 1
    return 0


if __name__ == "__main__" and "--qml-harness" in sys.argv:
    raise SystemExit(_qml_harness())
