"""The shipped history page, calendar and recap perform durable explicit actions."""

from __future__ import annotations

import os
import shutil
import sys
import threading
import time
from datetime import date, datetime
from pathlib import Path
from types import SimpleNamespace

import pytest

from tests.integration.test_statistics_timeline import _product, _variant
from tests.unit.isolated_child import run_isolated_child
from tests.unit.test_viewing_history import _batch, _row
from tests.unit.test_viewing_history import archives as archives


@pytest.fixture
def api():
    from mediadl.services import statistics
    from mediadl.watch import analytics

    return SimpleNamespace(archive=statistics, analytics=analytics)


@pytest.mark.parametrize(("width", "dark"), [(400, True), (900, False)])
def test_actual_k1_history_recap_actions_gating_and_hidden_read_ownership(request, tmp_path, settings, api, archives, width, dark):
    if os.environ.get("MDA_K1_HISTORY_UI_CHILD") != "1":
        revision = request.config.getoption("--statistics-ui-baseline-revision")
        args = (f"--statistics-ui-baseline-revision={revision}",) if revision else ()
        environment = {**os.environ, "MDA_K1_HISTORY_UI_CHILD": "1", "QT_QUICK_BACKEND": "software"}
        if sys.platform == "win32":
            # The offscreen plugin needs an explicit native font directory.
            # A small owned directory excludes unsupported installed font files.
            fonts = tmp_path / "fonts"
            fonts.mkdir()
            for name in ("segoeui.ttf", "segoeuib.ttf", "consola.ttf"):
                shutil.copyfile(Path(os.environ["WINDIR"]) / "Fonts" / name, fonts / name)
            environment["QT_QPA_FONTDIR"] = str(fonts)
        run_isolated_child(__file__, request.node.name, tmp_path, timeout=70,
                           env=environment,
                           pytest_args=args)
        return

    from PySide6.QtCore import (
        Property,
        QObject,
        QPoint,
        QPointF,
        Qt,
        QUrl,
        Signal,
        qInstallMessageHandler,
    )
    from PySide6.QtGui import QFontDatabase, QGuiApplication
    from PySide6.QtQml import QQmlComponent, QQmlEngine, qmlRegisterSingletonInstance
    from PySide6.QtQuick import QQuickItem
    from PySide6.QtTest import QTest

    from mediadl.ui.controllers.theme_controller import ThemeController

    app = QGuiApplication([])
    if sys.platform == "win32":
        assert QFontDatabase.addApplicationFont(str(Path(os.environ["WINDIR"]) / "Fonts/segoeui.ttf")) >= 0
    settings.advanced.log_level = "INFO"
    settings.general.show_advanced_settings = True
    theme = ThemeController(settings)
    qmlRegisterSingletonInstance(ThemeController, "MdaTheme", 1, 0, "ThemeSource", theme)
    archive = archives()
    now = datetime.combine(date.today(), datetime.min.time()).astimezone().timestamp() + 12 * 3600
    collection = "c" * 32
    assert archive.record_history_action("collection", {"id": collection, "name": "<b>Cinema</b>",
                                         "members": [f"{index:064x}" for index in range(1, 6)]}, event_id="c" * 32)
    for index in range(1, 6):
        row = _row(now + index * 120, 60, audio="eng", subtitle="rus", explicit=True)
        row[4] = int(datetime.fromtimestamp(row[0]).astimezone().utcoffset().total_seconds() / 60)
        assert archive.record_playback(_batch(api, index, [row], content=index, visit=index, session=index, collection=collection))
    assert archive.drain(5)
    reads = {"repository": 0, "archive": 0}
    original = archive.snapshot

    def archive_snapshot():
        reads["archive"] += 1
        return original()

    archive.snapshot = archive_snapshot

    def repository_snapshot():
        reads["repository"] += 1
        return {"downloads": 0, "bytes": 0, "duration": 0, "audio": 0, "days": []}

    cls, qml = _product(request, tmp_path)
    owner = cls(settings, archive=archive, repository=SimpleNamespace(snapshot=repository_snapshot))

    class SettingsView(QObject):
        changed = Signal()
        showAdvanced = Property(bool, lambda _self: settings.general.show_advanced_settings, notify=changed)

    preferences = SettingsView()
    engine = QQmlEngine()
    engine.addImportPath(str(qml))
    engine.rootContext().setContextProperty("statisticsController", owner)
    engine.rootContext().setContextProperty("settingsController", preferences)
    complaints = []
    previous = qInstallMessageHandler(lambda _kind, _context, message: complaints.append(message))
    component = QQmlComponent(engine)
    component.setData(f'''import QtQuick
import QtQuick.Controls.Basic
import themes
import "components"
ApplicationWindow {{
    visible: true; width: {width}; height: 900
    Component.onCompleted: Theme.dark = {str(dark).lower()}
    Flickable {{
        id: scroll; objectName: "historyScroll"; anchors.fill: parent
        contentWidth: width; contentHeight: panel.implicitHeight + 24; clip: true
        StatisticsPanel {{ id: panel; x: 12; y: 12; width: parent.width - 24 }}
    }}
}}'''.encode(), QUrl.fromLocalFile(str(qml / "K1HistoryProbe.qml")))
    window = component.create()
    assert window is not None, [error.toString() for error in component.errors()]

    def wait(predicate, timeout=5):
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            app.processEvents()
            if predicate():
                return
            QTest.qWait(5)
        assert predicate(), complaints

    def walk(item):
        yield item
        for child in item.childItems() if isinstance(item, QQuickItem) else []:
            yield from walk(child)

    def obj(name):
        found = window.findChild(QObject, name)
        if found is None:
            found = next((item for item in walk(window.contentItem()) if item.objectName() == name), None)
        assert found is not None, f"shipped K1 interface lacks {name}"
        return found

    def click(item):
        scroll = obj("historyScroll")
        point = item.mapToItem(scroll.property("contentItem"), QPointF())
        scroll.setProperty("contentY", max(0, min(point.y() - 60, scroll.property("contentHeight") - scroll.height())))
        QTest.qWait(50)
        point = item.mapToScene(QPointF(item.width() / 2, item.height() / 2))
        assert 0 <= point.y() < window.height(), (item.objectName(), point)
        QTest.mouseClick(window, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier,
                         QPoint(round(point.x()), round(point.y())))
        app.processEvents()

    try:
        wait(lambda: not owner.busy and bool(owner.snapshot.get("groups")))
        assert "viewingHistory" in owner.snapshot, "actual statistics controller has no K1 history projection"
        panel = obj("statisticsPanel")
        loader = obj("statisticsHistoryLoader")
        assert loader.property("active") is False and loader.property("item") is None
        panel.setProperty("selectedGroup", 1)
        wait(lambda: loader.property("item") is not None)
        history = obj("statisticsHistory")
        assert history.property("available") is True
        assert obj("statisticsHistorySource").property("count") == 5
        assert obj("statisticsHistoryCollection").property("count") == 1
        assert obj("statisticsRecapMonth").property("count") == 1
        assert not any(row["earned"] for row in original()["achievements"] if row["id"] == "A15")
        before = dict(reads)
        timeline = obj("statisticsLocalTimeline")
        for period in (7, 30, 90, 180, 365, 0):
            timeline.setProperty("periodDays", period)
            app.processEvents()
        assert reads == before, "cached local calendar period performed SQL"
        settings.general.show_advanced_settings = False
        preferences.changed.emit()
        app.processEvents()
        assert not any(item.property("visible") is True and item.property("text") == "Языки и субтитры"
                       for item in walk(history))
        assert reads == before
        settings.general.show_advanced_settings = True
        preferences.changed.emit()
        settings.advanced.log_level = "WARNING"
        owner.updatePresentation()
        app.processEvents()
        assert history.property("available") is False
        assert not owner.setHistoryFavorite(f"{5:064x}", True)
        assert reads == before
        settings.advanced.log_level = "INFO"
        owner.updatePresentation()
        app.processEvents()

        entered, release = threading.Event(), threading.Event()
        original_action = api.archive.apply_action

        def held_action(conn, item):
            entered.set()
            assert release.wait(5)
            original_action(conn, item)

        api.archive.apply_action = held_action
        try:
            click(obj("statisticsHistoryFavorite"))
            archive._wake.set()
            wait(entered.is_set)
            assert owner.actionBusy and not original()["viewing_history"]["history"][0]["favorite"]
            assert "сохранено" not in owner.actionMessage.lower()
        finally:
            release.set()
        assert archive.drain(5)
        wait(lambda: not owner.actionBusy and owner.snapshot["viewingHistory"]["history"][0]["favorite"])
        api.archive.apply_action = original_action
        click(obj("statisticsRecapOpen"))
        dialog = obj("statisticsRecapDialog")
        wait(lambda: dialog.property("opened") is True)
        assert dialog.property("modal") is True
        assert archive.drain(5)
        wait(lambda: any(row["earned"] for row in original()["achievements"] if row["id"] == "A15"))
        assert "Неполные месяцы" in str(_variant(dialog.property("recap"))["hint"])
        dialog.close()
        wait(lambda: not owner.actionBusy and not owner.busy and dialog.property("visible") is False)
        remove = obj("statisticsHistoryRemoveCollection")
        clicked = []
        remove.clicked.connect(lambda: clicked.append(True))
        assert remove.property("enabled") and remove.property("visible")
        assert obj("statisticsHistoryCollection").property("currentIndex") == 0
        click(remove)
        assert clicked, (remove.position(), remove.size(), obj("historyScroll").property("contentY"),
                         _variant(history.property("collection")), owner.actionMessage)
        assert archive.drain(5)
        wait(lambda: not owner.actionBusy and not owner.snapshot["viewingHistory"]["collections"])
        panel.setProperty("visible", False)
        wait(lambda: loader.property("item") is None)
        assert owner._jobs.idle
        hidden_reads = dict(reads)
        owner.refresh()
        QTest.qWait(50)
        assert reads == hidden_reads
        assert not complaints, complaints
    finally:
        api.archive.apply_action = original_action if "original_action" in locals() else api.archive.apply_action
        owner.shutdown()
        wait(lambda: owner._jobs.idle)
        window.close()
        window.deleteLater()
        app.processEvents()
        qInstallMessageHandler(previous)
