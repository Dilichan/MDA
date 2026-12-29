"""Round 1 critic checks for shared Windows UI behavior."""

from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
QML = ROOT / "src" / "mediadl" / "ui" / "qml"


def _tabs_fill_width(page: str) -> bool:
    source = (QML / "pages" / page).read_text(encoding="utf-8")
    match = re.search(r"DownloadTabs\s*\{(?P<body>[^}]*)\}", source, re.DOTALL)
    assert match is not None, f"{page} has no DownloadTabs"
    return bool(re.search(r"Layout\.fillWidth\s*:\s*true", match.group("body")))


def test_download_tabs_keep_the_settings_style_width_on_every_page():
    """Key requirement: Add/Queue/History must be one stable segmented control.

    A person changes from Add to Queue or History and the control's background
    suddenly expands across the page, unlike the compact Settings control.
    ``QueuePage.qml:45-46`` and ``HistoryPage.qml:41-42`` opt the shared
    ``SegmentedControl`` into ``Layout.fillWidth`` while ``HomePage.qml:87``
    does not.  This check feeds those real page choices through Qt's real layout
    engine and measures the painted control width rather than matching a string.
    """
    fill = [
        _tabs_fill_width("HomePage.qml"),
        _tabs_fill_width("QueuePage.qml"),
        _tabs_fill_width("HistoryPage.qml"),
    ]
    completed = subprocess.run(
        [sys.executable, str(Path(__file__).resolve()), "--qml-harness", *map(str, fill)],
        cwd=ROOT,
        text=True,
        capture_output=True,
        timeout=30,
        check=False,
    )

    assert completed.returncode == 0, completed.stdout + completed.stderr


def _qml_harness(flags: list[bool]) -> int:
    import os

    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

    from PySide6.QtCore import Property, QObject, QUrl, Signal, Slot
    from PySide6.QtGui import QGuiApplication
    from PySide6.QtQml import QQmlComponent, QQmlEngine, qmlRegisterSingletonInstance
    from PySide6.QtTest import QTest

    sys.path.insert(0, str(ROOT / "src"))
    from mediadl.config.theme import load_pack

    class StubTheme(QObject):
        changed = Signal()
        _pack = load_pack().tokens()
        tokens = Property("QVariantMap", lambda _self: StubTheme._pack, notify=changed)

    class StubApp(QObject):
        routeChanged = Signal()

        currentRoute = Property(str, lambda _self: "download", notify=routeChanged)

        @Slot(str)
        def navigateTo(self, _route: str) -> None:
            pass

    application = QGuiApplication.instance() or QGuiApplication([])
    theme_source = StubTheme()
    qmlRegisterSingletonInstance(
        StubTheme, "MdaTheme", 1, 0, "ThemeSource", theme_source
    )
    engine = QQmlEngine()
    engine.addImportPath(str(QML))
    app = StubApp()
    engine.rootContext().setContextProperty("appController", app)

    qml = f"""
        import QtQuick
        import QtQuick.Controls.Basic
        import QtQuick.Layouts
        import themes
        import "components"

        ApplicationWindow {{
            width: 900
            height: 260
            visible: true

            ColumnLayout {{
                anchors.fill: parent
                DownloadTabs {{ objectName: "addTabs"; Layout.fillWidth: {str(flags[0]).lower()} }}
                DownloadTabs {{ objectName: "queueTabs"; Layout.fillWidth: {str(flags[1]).lower()} }}
                DownloadTabs {{ objectName: "historyTabs"; Layout.fillWidth: {str(flags[2]).lower()} }}
            }}
        }}
    """
    component = QQmlComponent(engine)
    component.setData(qml.encode("utf-8"), QUrl.fromLocalFile(str(QML / "TabsHarness.qml")))
    window = component.create()
    errors = [error.toString() for error in component.errors()]
    if window is None or errors:
        print("\n".join(errors) or "QML harness did not create a window")
        return 2

    application.processEvents()
    QTest.qWait(80)
    tabs = [window.findChild(QObject, name) for name in ("addTabs", "queueTabs", "historyTabs")]
    if any(tab is None for tab in tabs):
        print("QML harness did not expose every DownloadTabs instance")
        return 2
    widths = [float(tab.property("width")) for tab in tabs]
    if max(widths) - min(widths) > 1.0:
        print(
            "DownloadTabs background jumps between pages: "
            f"Add={widths[0]:.0f}, Queue={widths[1]:.0f}, History={widths[2]:.0f}. "
            "QueuePage/HistoryPage stretch the shared SegmentedControl while "
            "HomePage and SettingsPage keep its compact animated background."
        )
        return 1
    return 0


if __name__ == "__main__" and "--qml-harness" in sys.argv:
    position = sys.argv.index("--qml-harness")
    values = [value == "True" for value in sys.argv[position + 1 : position + 4]]
    raise SystemExit(_qml_harness(values))
