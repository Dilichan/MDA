"""The real timeline keeps long calendar history interactive with bounded items."""

from __future__ import annotations

import os
import sys
import time
from datetime import date, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

from tests.integration.test_statistics_timeline import _product, _variant
from tests.unit.isolated_child import run_isolated_child


@pytest.mark.parametrize("scenario", ["period-controls", "bounded-history", "bucket-labels", "hidden-earned-emphasis"])
def test_actual_long_timeline_period_controls_and_bounded_calendar(request, tmp_path, scenario):
    if os.environ.get("MDA_LONG_TIMELINE_CHILD") != "1":
        revision = request.config.getoption("--statistics-ui-baseline-revision")
        args = (f"--statistics-ui-baseline-revision={revision}",) if revision else ()
        run_isolated_child(__file__, request.node.name, tmp_path, timeout=40,
                           env={**os.environ, "MDA_LONG_TIMELINE_CHILD": "1", "QT_QUICK_BACKEND": "software"},
                           pytest_args=args)
        return

    from PySide6.QtCore import Property, QObject, QPoint, QPointF, Qt, QUrl, qInstallMessageHandler
    from PySide6.QtGui import QFontDatabase, QGuiApplication
    from PySide6.QtQml import QQmlComponent, QQmlEngine, qmlRegisterSingletonInstance
    from PySide6.QtQuick import QQuickWindow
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
    cls, qml = _product(request, tmp_path)
    today = date.today()
    offsets = [1095, *reversed(range(365))]
    rows = [{"key": (today - timedelta(days=offset)).isoformat(),
             "dateLabel": (today - timedelta(days=offset)).strftime("%d.%m.%Y"),
             "day": (today - timedelta(days=offset)).strftime("%d.%m"),
             "count": 9 if offset == 1095 else 1, "bytes": 9216 if offset == 1095 else 1024,
             "valueLabel": "9 загрузок" if offset == 1095 else "1 загрузка",
             "detail": "Сохранено: 9,00 КБ" if offset == 1095 else "Сохранено: 1,00 КБ"}
            for offset in offsets]
    complaints = []
    old_handler = qInstallMessageHandler(lambda _kind, _context, message: complaints.append(message))
    engine = QQmlEngine()
    engine.addImportPath(str(qml))
    engine.rootContext().setContextProperty("timelineRows", rows)
    owner = None
    if scenario == "hidden-earned-emphasis":
        data = {"downloads": 0, "bytes": 0, "duration": 0, "audio": 0, "days": [],
                "archive": {"playback": {"cache_hits": 1, "sleep_recoveries": 1}}}
        settings = AppSettings()
        owner = cls(settings, repository=SimpleNamespace(snapshot=lambda: {key: value for key, value in data.items() if key != "archive"}),
                    archive=SimpleNamespace(snapshot=lambda: data["archive"]))

        class SettingsView(QObject):
            showAdvanced = Property(bool, lambda _self: True, constant=True)

        settings_view = SettingsView()
        engine.rootContext().setContextProperty("settingsController", settings_view)
        engine.rootContext().setContextProperty("statisticsController", owner)
    source = '''import QtQuick
import themes
import "components"
Rectangle {
    width: 400; height: chart.implicitHeight + 24
    color: Theme.background
    StatisticsTimeline {
        id: chart; width: parent.width - 24; x: 12; y: 12
        days: timelineRows
        summaryLabels: ({"7":"seven", "30":"thirty", "90":"ninety", "180":"half-year", "365":"year", "0":"all"})
    }
}'''
    if scenario == "hidden-earned-emphasis":
        source = '''import QtQuick
import themes
import "components"
Rectangle {
    width: 400; height: panel.implicitHeight + 24
    color: Theme.background
    StatisticsPanel { id: panel; width: parent.width - 24; x: 12; y: 12; selectedGroup: 4 }
}'''
    component = QQmlComponent(engine)
    component.setData(source.encode(), QUrl.fromLocalFile(str(qml / "TimelineLongHistoryProbe.qml")))
    sheet = component.create()
    assert sheet is not None, [error.toString() for error in component.errors()]
    window = QQuickWindow()
    window.setGeometry(0, 0, 400, 1400)
    sheet.setParentItem(window.contentItem())
    window.show()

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

    def settle():
        deadline = time.monotonic() + .15
        while time.monotonic() < deadline:
            app.processEvents()
            QTest.qWait(5)

    def click(item):
        point = item.mapToScene(QPointF(item.width() / 2, item.height() / 2))
        QTest.mouseClick(window, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier,
                         QPoint(round(point.x()), round(point.y())))
        settle()

    try:
        settle()
        timeline = obj("statisticsTimeline")
        if scenario == "hidden-earned-emphasis":
            deadline = time.monotonic() + 3
            while (owner.busy or not owner.snapshot.get("groups")) and time.monotonic() < deadline:
                settle()
            assert not owner.busy and owner.snapshot.get("groups")
            panel = obj("statisticsPanel")
            special = next(item for item in walk(panel) if "Невидимая страховка" in str(item.property("text") or ""))
            ordinary = next(item for item in walk(panel) if item.property("text") == "Уже на месте")
            award = next(row for row in owner.snapshot["achievements"] if row["id"] == "secret.cache.return")
            assert award["earned"] and award["hidden"] and not award["concealed"]
            assert str(special.property("text")).startswith("✦"), "earned hidden award has no visible special badge"
            assert special.property("color") != ordinary.property("color"), "earned hidden award uses ordinary text emphasis"
        elif scenario == "period-controls":
            for period, title in ((7, "7 дней"), (30, "30 дней"), (90, "3 месяца"),
                                  (180, "Полгода"), (365, "Год"), (0, "Всё время")):
                button = obj(f"timelinePeriod{period}")
                assert button.property("text") == title
                click(button)
                assert timeline.property("periodDays") == period
                assert len(_variant(timeline.property("visibleDays"))) == (period or len(rows))
                assert obj("timelineTotal").property("text") in {"seven", "thirty", "ninety", "half-year", "year", "all"}
                spot = button.mapToScene(QPointF())
                assert spot.x() >= 0 and spot.x() + button.width() <= window.width()
        elif scenario == "bounded-history":
            timeline.setProperty("periodDays", 0)
            settle()
            rendered = [item for item in walk(timeline) if item.objectName().startswith("timelineDay")]
            assert 0 < len(rendered) <= 60, f"all-time view created {len(rendered)} daily chart items"
            buckets = _variant(timeline.property("buckets"))
            assert isinstance(buckets, list) and len(buckets) <= 60
            assert sum(bucket["count"] for bucket in buckets) == 374
            assert sum(bucket["bytes"] for bucket in buckets) == 374 * 1024
            assert sum(bucket["seconds"] for bucket in buckets) == 0
            assert len(buckets[0]["days"]) == 1, "sparse calendar history was grouped by array position"
            assert [day["key"] for bucket in buckets for day in bucket["days"]] == [row["key"] for row in rows]
            timeline.selectDay(0)
            settle()
            assert _variant(timeline.property("selectedDay"))["key"] == rows[0]["key"]
            assert obj("timelineSelectedValue").property("text") == "9 загрузок"
            timeline.selectDay(len(rows) - 1)
            settle()
            assert _variant(timeline.property("selectedDay"))["key"] == rows[-1]["key"]
            populated = next(index for index, bucket in enumerate(buckets) if len(bucket["days"]) > 1)
            timeline.selectBucket(populated)
            settle()
            selected = _variant(timeline.property("selectedBucket"))
            assert selected == buckets[populated]
            chooser = obj("timelineBucketDay")
            assert chooser.property("visible") is True and chooser.property("count") == len(selected["days"])
        else:
            from mediadl.utils.formatting import format_size

            timeline.setProperty("periodDays", 0)
            settle()
            buckets = _variant(timeline.property("buckets"))
            errors = []
            first = buckets[0]
            description = timeline.describeDay(first)
            assert first["startKey"] != first["endKey"]
            for key in (first["startKey"], first["endKey"]):
                if not any(label in description for label in (key, date.fromisoformat(key).strftime("%d.%m.%Y"))):
                    errors.append(f"bucket range endpoint {key} is absent from {description!r}")
            multi = next(bucket for bucket in buckets if len(bucket["days"]) > 1)
            description = timeline.describeDay(multi)
            if not any(value in description for value in (format_size(multi["bytes"]), f"{int(multi['bytes'])} байт", f"{int(multi['bytes'])} Б")):
                errors.append(f"bucket download size {multi['bytes']} is absent from {description!r}")
            watch_rows = [{**row, "count": .5 / 60 if index == 0 else 0,
                           "seconds": .5 if index == 0 else 0,
                           "valueLabel": "0,5 с" if index == 0 else "0 секунд",
                           "detail": "Подтверждённый просмотр"} for index, row in enumerate(rows)]
            for row in watch_rows:
                row.pop("bytes")
            timeline.setProperty("days", watch_rows)
            settle()
            watch_bucket = _variant(timeline.property("buckets"))[0]
            description = timeline.describeDay(watch_bucket)
            if not any(value in description for value in ("0,5 с", "0.5 с")):
                errors.append(f"positive subsecond watch duration was lost in {description!r}")
            assert not errors, errors
        assert not complaints, complaints
    finally:
        if owner is not None:
            owner.shutdown()
            deadline = time.monotonic() + 3
            while not owner._jobs.idle and time.monotonic() < deadline:
                app.processEvents()
                QTest.qWait(5)
            assert owner._jobs.idle
        sheet.setParentItem(None)
        sheet.deleteLater()
        window.close()
        app.processEvents()
        qInstallMessageHandler(old_handler)
