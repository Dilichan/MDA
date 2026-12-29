"""Round 2 critic checks for the persisted download navigation tabs."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
QML = ROOT / "src" / "mediadl" / "ui" / "qml"


def test_saved_download_tabs_follow_the_route_after_revisiting_a_page():
    """The highlighted tab must agree with the heading after every revisit.

    ``Main.qml`` keeps already opened pages alive in its stack.  Each page owns
    a separate ``DownloadTabs``.  ``SegmentedControl.activate`` assigns its
    ``currentIndex`` and thereby breaks ``DownloadTabs.qml``'s binding to
    ``appController.currentRoute``.  After Add -> Queue -> History -> Add, the
    Add page is shown again but its saved control still highlights Queue.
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

        def _get_route(self) -> str:
            return self._route

        def _set_route(self, route: str) -> None:
            if route == self._route:
                return
            self._route = route
            self.routeChanged.emit()

        currentRoute = Property(
            str,
            _get_route,
            _set_route,
            notify=routeChanged,
        )

        @Slot(str)
        def navigateTo(self, route: str) -> None:
            self._set_route(route)

    application = QGuiApplication.instance() or QGuiApplication([])
    theme_source = StubTheme()
    qmlRegisterSingletonInstance(
        StubTheme,
        "MdaTheme",
        1,
        0,
        "ThemeSource",
        theme_source,
    )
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
        QUrl.fromLocalFile(str(QML / "DownloadTabsCriticHarness.qml")),
    )
    window = component.create()
    errors = [error.toString() for error in component.errors()]
    if window is None or errors:
        print("\n".join(errors) or "QML harness did not create a window")
        return 2

    application.processEvents()
    tabs = {
        "download": window.findChild(QObject, "downloadTabs"),
        "queue": window.findChild(QObject, "queueTabs"),
        "history": window.findChild(QObject, "historyTabs"),
    }
    if any(tab is None for tab in tabs.values()):
        print("QML harness did not keep all three page controls")
        return 2

    expected = {"download": 0, "queue": 1, "history": 2}

    def assert_active(route: str) -> bool:
        application.processEvents()
        actual = int(tabs[route].property("currentIndex"))
        if actual == expected[route]:
            return True
        print(
            f"route={route} opens the correct heading, but its saved "
            f"DownloadTabs highlights index {actual} instead of {expected[route]}"
        )
        return False

    def activate(from_route: str, index: int, destination: str) -> bool:
        control = tabs[from_route]
        method = getattr(control, "activate", None)
        if not callable(method):
            print(f"{from_route} DownloadTabs does not expose activate()")
            return False
        method(index)
        return app.currentRoute == destination and assert_active(destination)

    if not assert_active("download"):
        return 1
    if not activate("download", 1, "queue"):
        return 1
    if not activate("queue", 2, "history"):
        return 1
    if not activate("history", 0, "download"):
        return 1
    if not activate("download", 1, "queue"):
        return 1
    if not activate("queue", 2, "history"):
        return 1
    return 0


if __name__ == "__main__" and "--qml-harness" in sys.argv:
    raise SystemExit(_qml_harness())
