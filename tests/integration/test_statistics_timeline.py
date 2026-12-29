"""Actual statistics QML selects exact cached days without further SQL reads."""

from __future__ import annotations

import base64
import importlib.util
import io
import json
import os
import subprocess
import sys
import tarfile
import threading
import time
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from xml.etree import ElementTree

import pytest

from tests.unit.isolated_child import run_isolated_child

ROOT = Path(__file__).resolve().parents[2]
GROUPS = ["Общее", "Загрузки", "Мой просмотр", "Комнаты", "Качество", "Кеш и возврат", "Мои серверы"]
GROUP_IDS = [6, 0, 1, 2, 3, 4, 5]


def _group(view, identity):
    return next(row for row in view["groups"] if row["id"] == identity)


def _product(request, tmp_path):
    from mediadl.ui.controllers.statistics_controller import StatisticsController
    from mediadl.utils.paths import qml_root

    revision = request.config.getoption("--statistics-ui-baseline-revision")
    if not revision:
        return StatisticsController, qml_root()
    packed = subprocess.run(["git", "archive", revision, "src"], cwd=ROOT,
                            check=True, capture_output=True).stdout
    baseline = tmp_path / "baseline"
    baseline.mkdir()
    with tarfile.open(fileobj=io.BytesIO(packed)) as archive:
        archive.extractall(baseline, filter="data")
    path = baseline / "src/mediadl/ui/controllers/statistics_controller.py"
    spec = importlib.util.spec_from_file_location("statistics_ui_baseline", path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.StatisticsController, baseline / "src/mediadl/ui/qml"


def _data():
    today, utc_today = date.today(), datetime.now(UTC).date()
    downloads = [(29, 2, 2048), (6, 1, 1024), (2, 3, 3072), (0, 1, 512)]
    watch = [(29, 61.25), (6, 3600.5), (2, .5), (0, 125.5)]
    return {
        "downloads": 7, "bytes": 6656, "duration": 120, "audio": 0,
        "days": [{"day": (today - timedelta(days=offset)).isoformat(), "count": count,
                  "bytes": size} for offset, count, size in downloads],
        "archive": {"uptime_seconds": 123, "cpu_percent": 12.5, "rss_bytes": 2097152,
                    "playback": {"watched": 3787.75, "room": 180, "media": 4000},
                    "playback_days": [{"day": (utc_today - timedelta(days=offset)).isoformat(),
                                       "seconds": seconds} for offset, seconds in watch]},
    }


def _variant(value):
    return value.toVariant() if hasattr(value, "toVariant") else value


def _calendar(monkeypatch, controller, calendar):
    """Keep real QML deterministic on both sides of the local/UTC midnight."""
    local_today = date(2026, 11, 5)
    utc_today = local_today - timedelta(days=calendar == "split-day")

    class LocalDate(date):
        @classmethod
        def today(cls):
            return cls.fromisoformat(local_today.isoformat())

    class UtcDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            assert tz is UTC
            return cls(utc_today.year, utc_today.month, utc_today.day, 21, 30, tzinfo=UTC)

    monkeypatch.setattr(sys.modules[__name__], "date", LocalDate)
    monkeypatch.setattr(sys.modules[__name__], "datetime", UtcDateTime)
    # The same injection applies to the existing immutable controller loader.
    monkeypatch.setitem(controller._view.__globals__, "date", LocalDate)
    monkeypatch.setitem(controller._view.__globals__, "datetime", UtcDateTime)


def test_actual_controller_assigns_general_cards_and_exact_daily_units(request, tmp_path, settings, qtbot):
    cls, _ = _product(request, tmp_path)
    settings.advanced.log_level = "DEBUG"
    controller = cls(settings, archive=object(), repository=object())
    try:
        view = controller._view(_data())
        assert [row["title"] for row in view["groups"]] == GROUPS
        assert [row["id"] for row in view["groups"]] == GROUP_IDS
        assert [len(row["cards"]) for row in view["groups"]] == [3, 3, 25, 14, 8, 6, 4]
        assert len(view["cards"]) == 6, "legacy flat snapshot contract changed"
        assert {row["title"] for row in _group(view, 0)["cards"]} == {
            "Завершено загрузок", "Медиатека", "Видео и музыка",
        }
        general = _group(view, 6)["cards"]
        assert [row["title"] for row in general] == ["Время с MDA", "Средняя нагрузка CPU", "Средняя память"]
        assert [row["advanced"] for row in general] == [False, True, True]
        assert all(0 <= row["group"] < 6 for row in view["achievements"])
        assert len(view["days"]) == len(view["watchDays"]) == 365
        assert len({row["key"] for row in view["days"]}) == 365
        assert view["days"][-1]["dateLabel"] == date.today().strftime("%d.%m.%Y")
        assert view["days"][-1]["valueLabel"] == "1 загрузка"
        assert view["days"][-1]["detail"] == "Сохранено: 512 Б"
        assert view["days"][-2]["count"] == 0 and "0 загрузок" in view["days"][-2]["valueLabel"]
        tiny = view["watchDays"][-3]
        assert tiny["seconds"] == .5 and tiny["count"] > 0 and tiny["fraction"] > 0
        assert tiny["valueLabel"] == "0,5 с"
        assert view["watchDays"][-2]["valueLabel"] == "0 секунд"
        assert view["downloadTotals"]["7"] == "За период: 5 загрузок · 4,50 КБ"
        assert view["downloadTotals"]["30"] == "За период: 7 загрузок · 6,50 КБ"
        assert "1:02:06" in view["watchTotals"]["7"]
        for level, enabled in (("INFO", [True, False, False]), ("WARNING", [False] * 3)):
            settings.advanced.log_level = level
            muted = controller._view(_data())
            assert [row["enabled"] for row in _group(muted, 6)["cards"]] == enabled
            assert muted["days"] == view["days"] and muted["watchDays"] == view["watchDays"]
    finally:
        controller.shutdown()


@pytest.mark.parametrize(("width", "dark"), [(900, True), (400, True), (900, False), (400, False)])
@pytest.mark.parametrize("calendar", ["same-day", "split-day"])
def test_actual_statistics_panel_day_input_and_hidden_ownership(
        request, tmp_path, database, settings, monkeypatch, record_property, width, dark, calendar):
    if os.environ.get("MDA_STATISTICS_UI_CHILD") != "1":
        env = {**os.environ, "MDA_STATISTICS_UI_CHILD": "1", "QT_QUICK_BACKEND": "software"}
        revision = request.config.getoption("--statistics-ui-baseline-revision")
        args = (f"--statistics-ui-baseline-revision={revision}",) if revision else ()
        try:
            run_isolated_child(__file__, request.node.name, tmp_path, timeout=45, env=env, pytest_args=args)
        finally:
            report_path = tmp_path / "isolated-child.xml"
            if report_path.exists():
                report = ElementTree.parse(report_path)
                for item in report.findall(".//testcase/properties/property"):
                    if item.attrib["name"] == "statistics_image_base64":
                        output = ROOT / "Windows/work/statistics-ui-20261028" / f"{width}-{'dark' if dark else 'light'}.png"
                        output.parent.mkdir(parents=True, exist_ok=True)
                        output.write_bytes(base64.b64decode(item.attrib["value"]))
                        continue
                    record_property(item.attrib["name"], item.attrib["value"])
        return

    from PySide6.QtCore import (
        QBuffer,
        QByteArray,
        QIODevice,
        QObject,
        QPoint,
        QPointF,
        Qt,
        QUrl,
        qInstallMessageHandler,
    )
    from PySide6.QtGui import QAccessible, QColor, QFontDatabase, QGuiApplication, QInputDevice
    from PySide6.QtQml import QQmlComponent, QQmlEngine, qmlRegisterSingletonInstance
    from PySide6.QtQuick import QQuickWindow
    from PySide6.QtTest import QTest

    from mediadl.ui.controllers.theme_controller import ThemeController
    cls, qml = _product(request, tmp_path)
    _calendar(monkeypatch, cls, calendar)
    app = QGuiApplication([])
    if sys.platform == "win32":
        # The Windows offscreen plugin does not enumerate system fonts. Load
        # the same installed UI font explicitly before Theme picks a family.
        font = Path(os.environ["WINDIR"]) / "Fonts/segoeui.ttf"
        assert QFontDatabase.addApplicationFont(str(font)) >= 0
        assert "Segoe UI" in QFontDatabase.families()
    settings.advanced.log_level = "DEBUG"
    settings.general.show_advanced_settings = True
    theme = ThemeController(settings)
    qmlRegisterSingletonInstance(ThemeController, "MdaTheme", 1, 0, "ThemeSource", theme)
    data = _data()
    reads = {"history": 0, "archive": 0}
    entered, release = threading.Event(), threading.Event()
    hold = [False]

    class Repository:
        def snapshot(self):
            reads["history"] += 1
            if hold[0]:
                entered.set()
                assert release.wait(5)
            return {key: value for key, value in data.items() if key != "archive"}

    class Archive:
        def snapshot(self):
            reads["archive"] += 1
            return dict(data["archive"])

    from PySide6.QtCore import Property, Signal

    class SettingsView(QObject):
        changed = Signal()
        showAdvanced = Property(bool, lambda _self: settings.general.show_advanced_settings, notify=changed)

    settings_view = SettingsView()
    controller = cls(settings, archive=Archive(), repository=Repository())
    engine = QQmlEngine()
    engine.addImportPath(str(qml))
    engine.rootContext().setContextProperty("settingsController", settings_view)
    engine.rootContext().setContextProperty("statisticsController", controller)
    complaints = []
    old_handler = qInstallMessageHandler(lambda _kind, _context, message: complaints.append(message))
    source = f'''import QtQuick
import themes
import "components"
Rectangle {{
    width: {width}; height: panel.implicitHeight + 24
    color: Theme.background
    Component.onCompleted: Theme.dark = {str(dark).lower()}
    StatisticsPanel {{ id: panel; width: parent.width - 24; x: 12; y: 12 }}
}}'''
    component = QQmlComponent(engine)
    component.setData(source.encode(), QUrl.fromLocalFile(str(qml / "StatisticsUiProbe.qml")))
    sheet = component.create()
    assert sheet is not None, [error.toString() for error in component.errors()]
    window = QQuickWindow()
    window.setGeometry(0, 0, width, 2600)
    sheet.setParentItem(window.contentItem())
    window.show()

    def wait(predicate, timeout=3):
        deadline = time.monotonic() + timeout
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

    def obj(name):
        found = next((item for item in walk(sheet) if item.objectName() == name), None)
        if found is None:
            found = sheet.findChild(QObject, name)
        assert found is not None, f"actual QML lacks {name}"
        return found

    def invoke(item, method, *args):
        # PySide exposes QML functions directly; no source-string evaluation.
        return _variant(getattr(item, method)(*args))

    def click(item):
        point = item.mapToScene(QPointF(item.width() / 2, item.height() / 2))
        QTest.mouseClick(window, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier,
                         QPoint(round(point.x()), round(point.y())))
        app.processEvents()

    def capture():
        if (sys.platform != "win32" or os.environ.get("MDA_STATISTICS_UI_CAPTURE") != "1"
                or (width, dark) not in {(400, True), (900, False)}):
            return
        app.processEvents()
        image = window.grabWindow()
        assert not image.isNull(), "actual QQuickWindow produced no screenshot"
        image = image.copy(0, 0, width, min(image.height(), round(sheet.height())))
        encoded = QByteArray()
        buffer = QBuffer(encoded)
        assert buffer.open(QIODevice.OpenModeFlag.WriteOnly)
        assert image.save(buffer, "PNG")
        record_property("statistics_image_base64", base64.b64encode(bytes(encoded)).decode())

    try:
        wait(lambda: not controller.busy and bool(controller.snapshot.get("groups")))
        panel = obj("statisticsPanel")
        timeline = obj("statisticsTimeline")
        surface = QColor(theme.property("tokens")["colors"]["dark" if dark else "light"]["surface"])
        wait(lambda: all(item.property("color") == surface for item in walk(panel)
                         if item.metaObject().className().startswith("Card_")))
        assert [row["title"] for row in controller.snapshot["groups"]] == GROUPS
        assert panel.property("selectedGroup") == 6, "the application statistics are not selected initially"
        assert len(_variant(panel.property("activeCards"))) == 3
        assert {row["title"] for row in _variant(panel.property("activeCards"))} == {
            "Время с MDA", "Средняя нагрузка CPU", "Средняя память"}
        assert timeline.property("visible") is False
        assert not _variant(panel.property("activeAchievements"))
        assert not _variant(panel.property("activeInsights"))
        navigation = [item for item in walk(panel)
                      if item.metaObject().className().startswith("AppButton_")
                      and item.property("text") in GROUPS]
        assert [item.property("text") for item in navigation] == GROUPS
        initial_reads = dict(reads)
        # Real navigation buttons use canonical group IDs rather than their
        # new presentation index; awards, cards and timeline must agree.
        for title, identity in (("Мой просмотр", 1), ("Качество", 3), ("Загрузки", 0)):
            click(next(item for item in navigation if item.property("text") == title))
            assert panel.property("selectedGroup") == identity
            assert _variant(panel.property("activeGroup"))["id"] == identity
            assert all(row["group"] == identity for row in _variant(panel.property("activeAchievements")))
            assert all(row["group"] == identity for row in _variant(panel.property("activeInsights")))
            assert bool(timeline.property("visible")) is (identity in {0, 1})
        assert {row["title"] for row in _variant(panel.property("activeCards"))} == {
            "Завершено загрузок", "Медиатека", "Видео и музыка"}
        assert reads == initial_reads, "navigation performed extra database reads"
        assert len(_variant(timeline.property("visibleDays"))) == 30
        record_property("calendar_selection", json.dumps({
            "calendar": calendar, "selected": timeline.property("selectedKey"),
            "downloadReference": controller.snapshot["downloadReferenceDay"],
            "watchReference": controller.snapshot["watchReferenceDay"],
            "selectedValue": obj("timelineSelectedValue").property("text"),
        }))
        # Navigation preserves a calendar key. After visiting watch statistics
        # this is the UTC day, which can be yesterday in the local download
        # calendar. Assert the retained day's real value before selecting today.
        assert timeline.property("selectedKey") == controller.snapshot["watchReferenceDay"]
        selected_day = _variant(timeline.property("selectedDay"))
        assert obj("timelineSelectedValue").property("text") == selected_day["valueLabel"]
        assert obj("timelineSelectedDetail").property("text") == selected_day["detail"]
        if calendar == "split-day":
            assert selected_day["count"] == 0
            assert obj("timelineSelectedValue").property("text") == "0 загрузок"
        assert invoke(timeline, "selectDay", 29)
        assert timeline.property("selectedKey") == controller.snapshot["downloadReferenceDay"]
        assert obj("timelineSelectedValue").property("text") == "1 загрузка"
        assert obj("timelineSelectedDetail").property("text") == "Сохранено: 512 Б"
        before = dict(reads)
        chart = obj("timelineChart")
        bar = obj("timelineDay27")
        click(bar)
        assert _variant(timeline.property("selectedDay"))["count"] == 3
        assert obj("timelineSelectedValue").property("text") == "3 загрузки"
        chart.forceActiveFocus()
        QTest.keyClick(window, Qt.Key.Key_Left)
        assert timeline.property("selectedIndex") == 26
        assert obj("timelineSelectedValue").property("text") == "0 загрузок"
        QTest.keyClick(window, Qt.Key.Key_Home)
        assert timeline.property("selectedIndex") == 0
        click(obj("timelineNext"))
        assert timeline.property("selectedIndex") == 1
        chart.forceActiveFocus()
        assert chart.hasActiveFocus()
        QTest.keyClick(window, Qt.Key.Key_End)
        assert timeline.property("selectedIndex") == 29
        click(obj("timelinePrevious"))
        assert timeline.property("selectedIndex") == 28
        selected = timeline.property("selectedKey")
        click(obj("timelinePeriod7"))
        assert timeline.property("periodDays") == 7
        assert len(_variant(timeline.property("visibleDays"))) == 7
        assert timeline.property("selectedKey") == selected
        assert obj("timelineTotal").property("text") == "За период: 5 загрузок · 4,50 КБ"
        click(obj("timelinePeriod30"))
        assert timeline.property("selectedKey") == selected
        obj("timelinePeriod0").forceActiveFocus()
        QTest.keyClick(window, Qt.Key.Key_Tab)
        assert chart.hasActiveFocus(), "chart cannot be reached by Tab after the period controls"
        accessible = QAccessible.queryAccessibleInterface(chart)
        assert accessible is not None and accessible.role() == QAccessible.Role.Chart
        assert "График по дням" in accessible.text(QAccessible.Text.Name)
        assert "Стрелки" in accessible.text(QAccessible.Text.Description)
        # Qt synthesizes the same MouseArea route for a touch tap. No physical
        # touch device is claimed by this deterministic QTouchEvent exercise.
        point = obj("timelineDay27").mapToScene(QPointF(2, 2)).toPoint()
        device = QTest.createTouchDevice(QInputDevice.DeviceType.TouchScreen)
        QTest.touchEvent(window, device).press(0, point, window).commit()
        QTest.touchEvent(window, device).release(0, point, window).commit()
        app.processEvents()
        assert timeline.property("selectedIndex") == 27
        QTest.mouseMove(window, QPoint(1, 1))
        app.processEvents()
        QTest.mouseMove(window, point)
        wait(lambda: obj("timelineTooltip").property("visible") is True)
        tooltip = obj("timelineTooltip")
        assert "3 загрузки" in tooltip.property("text") and "3,00 КБ" in tooltip.property("text")
        capture()
        popup = tooltip.property("contentItem").parentItem()
        popup_spot = popup.mapToScene(QPointF())
        assert popup_spot.x() >= -1
        assert popup_spot.x() + popup.width() <= width + 1
        overflowing = []
        for item in walk(panel):
            if not item.isVisible() or item.width() <= 0 or item.height() <= 0:
                continue
            if not (item.metaObject().className().startswith("QQuickText")
                    or item.objectName().startswith("timeline")):
                continue
            spot = item.mapToScene(QPointF())
            if spot.x() < -1 or spot.x() + item.width() > width + 1:
                overflowing.append({"name": item.objectName(), "type": item.metaObject().className(),
                                    "x": spot.x(), "width": item.width()})
        record_property("layout_overflow", json.dumps(overflowing))
        assert not overflowing, f"{width}px content exceeds the actual window: {overflowing}"
        assert reads == before, "day/period commands performed another snapshot read"
        selected = timeline.property("selectedKey")
        for period in (7, 30, 90, 180, 365, 0):
            click(obj(f"timelinePeriod{period}"))
            assert timeline.property("periodDays") == period
            visible = _variant(timeline.property("visibleDays"))
            assert len(visible) == (period or 365)
            assert timeline.property("selectedKey") == selected
            buckets = _variant(timeline.property("buckets"))
            assert 0 < len(buckets) <= 60
            assert sum(row["count"] for row in buckets) == sum(row["count"] for row in visible)
            assert sum(row["bytes"] for row in buckets) == sum(row["bytes"] for row in visible)
            assert len([item for item in walk(timeline) if item.objectName().startswith("timelineDay")]) <= 60
        assert reads == before, "cached long periods performed another snapshot read"
        click(obj("timelinePeriod30"))
        oldest = (date.today() - timedelta(days=1095)).isoformat()
        data["days"].append({"day": oldest, "count": 9, "bytes": 9216})
        controller.refresh()
        wait(lambda: not controller.busy)
        long_reads = dict(reads)
        click(obj("timelinePeriod0"))
        visible = _variant(timeline.property("visibleDays"))
        buckets = _variant(timeline.property("buckets"))
        assert visible[0]["key"] == oldest and len(visible) == 366
        assert len(buckets) <= 60
        assert sum(row["count"] for row in buckets) == 16
        assert sum(row["bytes"] for row in buckets) == 15872
        members = [day for bucket in buckets for day in bucket["days"]]
        assert [day["key"] for day in members] == [day["key"] for day in visible]
        # Calendar buckets may contain zero days, but a thousand-day gap must
        # remain visible in their date ranges instead of being compressed by index.
        occupied = [row for row in buckets if row["count"] > 0]
        assert occupied[0]["days"][0]["key"] == oldest
        assert len(occupied[0]["days"]) == 1, "calendar gap was compressed into index-based columns"
        assert occupied[-1]["days"][-1]["key"] == date.today().isoformat()
        invoke(timeline, "selectBucket", 0)
        assert _variant(timeline.property("selectedBucket"))["days"][0]["key"] == oldest
        assert invoke(timeline, "selectDay", 0)
        assert _variant(timeline.property("selectedDay"))["key"] == oldest
        assert obj("timelineSelectedValue").property("text") == "9 загрузок"
        assert invoke(timeline, "selectDay", len(visible) - 1)
        assert _variant(timeline.property("selectedDay"))["key"] == date.today().isoformat()
        assert obj("timelineSelectedDetail").property("text") == "Сохранено: 512 Б"
        multi = next(index for index, bucket in enumerate(buckets) if len(bucket["days"]) > 1)
        invoke(timeline, "selectBucket", multi)
        daily_selector = obj("timelineBucketDay")
        assert daily_selector.property("visible") is True
        assert daily_selector.property("count") == len(buckets[multi]["days"])
        assert reads == long_reads, "all-time bucket/day interaction performed a dashboard read"
        data["days"].pop()
        click(obj("timelinePeriod30"))
        wait(lambda: timeline.property("periodDays") == 30
             and timeline.property("selectedIndex") >= 0)
        selected = timeline.property("selectedKey")
        controller.refresh()
        wait(lambda: not controller.busy)
        assert timeline.property("selectedKey") == selected
        for group in (2, 3, 4, 5, 6):
            panel.setProperty("selectedGroup", group)
            app.processEvents()
            assert timeline.property("visible") is False, f"group {group} displays another group's chart"
            assert all(row["group"] == group for row in _variant(panel.property("activeAchievements")))
            assert all(row["group"] == group for row in _variant(panel.property("activeInsights")))
        assert not _variant(panel.property("activeAchievements"))
        assert not _variant(panel.property("activeInsights"))
        sections = [item for item in walk(panel)
                    if item.metaObject().className().startswith("SettingsSection_")]
        assert all(not item.isVisible() for item in sections
                   if item.property("title") in {"Достижения", "Что рассказывает ваша история"})
        settings.general.show_advanced_settings = False
        settings_view.changed.emit()
        app.processEvents()
        assert [row["title"] for row in _variant(panel.property("activeCards"))] == ["Время с MDA"]
        settings.general.show_advanced_settings = True
        settings_view.changed.emit()
        panel.setProperty("selectedGroup", 1)
        app.processEvents()
        assert timeline.property("visible") is True
        assert invoke(timeline, "selectDay", 27)
        assert _variant(timeline.property("selectedDay"))["seconds"] == .5
        assert obj("timelineSelectedValue").property("text") == "0,5 с"
        settings.advanced.log_level = "WARNING"
        controller.updatePresentation()
        app.processEvents()
        assert timeline.property("available") is False
        assert obj("timelineUnavailable").property("visible") is True
        assert "INFO" in obj("timelineUnavailable").property("text")
        assert not invoke(timeline, "selectDay", 0)
        settings.advanced.log_level = "INFO"
        controller.updatePresentation()
        data["days"] = []
        data["archive"]["playback_days"] = []
        controller.refresh()
        wait(lambda: not controller.busy)
        assert timeline.property("available") is True
        assert timeline.property("hasEvents") is False
        assert obj("timelineEmpty").property("visible") is True
        assert obj("timelineSelectedValue").property("text") == "0 секунд"
        before = dict(reads)
        hold[0] = True
        controller.refresh()
        wait(entered.is_set)
        sheet.setVisible(False)
        app.processEvents()
        release.set()
        wait(lambda: controller._jobs.idle)
        assert reads["archive"] == before["archive"], "hidden cancelled read reached archive"
        assert timeline.property("presented") is False
        assert timeline.property("hoveredIndex") == -1
        hidden_reads = dict(reads)
        controller.refresh()
        controller.updatePresentation()
        app.processEvents()
        assert reads == hidden_reads and not controller._timer.isActive()
        assert not complaints, complaints
        record_property("statistics_ui", f"{width}px {'dark' if dark else 'light'}; exactdays; pointer+keyboard; cachedreads0")
    finally:
        release.set()
        controller.shutdown()
        wait(lambda: controller._jobs.idle)
        sheet.setParentItem(None)
        sheet.deleteLater()
        window.close()
        app.processEvents()
        qInstallMessageHandler(old_handler)
