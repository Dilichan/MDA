import QtQuick
import QtQuick.Controls.Basic
import QtQuick.Layouts
import themes

// The page supplies a small, ready-to-display daily snapshot. Selection and
// period changes never request another snapshot or start background work.
ColumnLayout {
    id: timeline
    objectName: "statisticsTimeline"

    property var days: []
    property var summaryLabels: ({})
    property bool presented: visible && Theme.visibleNow
    property bool available: true
    property string unavailableHint: ""
    property int periodDays: 30
    property string selectedKey: ""
    property int hoveredIndex: -1
    property string referenceKey: days.length ? days[days.length - 1].key : ""

    readonly property var visibleDays: (days || []).filter(function(day) {
        return timeline.periodDays === 0 || (day.key >= timeline.cutoffKey()
            && day.key <= timeline.referenceKey)
    })
    readonly property int columnLimit: Math.max(8, Math.min(60, Math.floor(width / 10)))
    readonly property var buckets: makeBuckets()
    readonly property int selectedIndex: visibleDays.findIndex(function(day) {
        return day.key === timeline.selectedKey
    })
    readonly property var selectedDay: selectedIndex >= 0 ? visibleDays[selectedIndex] : null
    readonly property var selectedBucket: buckets.find(function(bucket) {
        return timeline.selectedDay && bucket.startKey <= timeline.selectedDay.key
            && timeline.selectedDay.key <= bucket.endKey
    }) || null
    readonly property real bucketMaximum: buckets.reduce(function(value, bucket) {
        return Math.max(value, timeline.amount(bucket))
    }, 0)
    readonly property real maximum: visibleDays.reduce(function(value, day) {
        return Math.max(value, timeline.amount(day))
    }, 0)
    readonly property var peakDay: visibleDays.find(function(day) {
        return timeline.amount(day) === timeline.maximum && timeline.maximum > 0
    }) || null
    readonly property bool hasEvents: maximum > 0
    readonly property string periodLabel: visibleDays.length
        ? visibleDays[0].dateLabel + " — " + visibleDays[visibleDays.length - 1].dateLabel : ""
    readonly property string selectionLabel: selectedDay
        ? describeDay(selectedDay) : "Нет сохранённых событий"

    spacing: Theme.spacing
    Layout.fillWidth: true

    function amount(day) {
        const value = Number(day.count)
        return isFinite(value) && value > 0 ? value : 0
    }

    function utcDay(key) {
        return new Date(key + "T00:00:00Z").getTime()
    }

    function cutoffKey() {
        if (!referenceKey || periodDays === 0)
            return ""
        return new Date(utcDay(referenceKey) - (periodDays - 1) * 86400000).toISOString().slice(0, 10)
    }

    function exactNumber(value) {
        return Number(value).toFixed(3).replace(/0+$/, "").replace(/\.$/, "").replace(".", ",")
    }

    function makeBuckets() {
        const result = []
        if (!visibleDays.length)
            return result
        const first = utcDay(visibleDays[0].key)
        const span = Math.round((utcDay(visibleDays[visibleDays.length - 1].key) - first) / 86400000) + 1
        const step = Math.max(1, Math.ceil(span / columnLimit))
        for (let slot = 0; slot < Math.ceil(span / step); ++slot) {
            const start = new Date(first + slot * step * 86400000).toISOString().slice(0, 10)
            const end = new Date(Math.min(first + (slot + 1) * step * 86400000 - 86400000,
                utcDay(visibleDays[visibleDays.length - 1].key))).toISOString().slice(0, 10)
            result.push({ key: start, startKey: start, endKey: end,
                dateLabel: start === end ? start : start + " — " + end,
                count: 0, bytes: 0, seconds: 0, days: [] })
        }
        for (let index = 0; index < visibleDays.length; ++index) {
            const day = visibleDays[index]
            const slot = Math.floor((utcDay(day.key) - first) / 86400000 / step)
            const bucket = result[slot]
            bucket.count += amount(day)
            bucket.bytes += Number(day.bytes || 0)
            bucket.seconds += Number(day.seconds || 0)
            bucket.days.push(day)
        }
        for (let index = 0; index < result.length; ++index) {
            const bucket = result[index]
            bucket.day = bucket.startKey.slice(8, 10) + "." + bucket.startKey.slice(5, 7)
            bucket.valueLabel = visibleDays[0].seconds === undefined
                ? bucket.count + " загрузок" : exactNumber(bucket.seconds) + " с"
            bucket.detail = bucket.days.length > 1 ? "Выберите день для точного значения"
                : bucket.days.length ? bucket.days[0].detail : "Нет сохранённых событий"
            if (visibleDays[0].seconds === undefined && bucket.days.length)
                bucket.detail = "Сохранено: " + bucket.bytes + " байт · " + bucket.detail
            if (bucket.startKey === bucket.endKey && bucket.days.length === 1) {
                bucket.valueLabel = bucket.days[0].valueLabel
                bucket.dateLabel = bucket.days[0].dateLabel
            }
        }
        return result
    }

    function describeDay(day) {
        return String(day.dateLabel || day.day || "") + ": " + String(day.valueLabel || "")
            + (day.detail ? " · " + String(day.detail) : "")
    }

    function reconcileSelection() {
        hoveredIndex = -1
        // A binding to selectedIndex can still refer to the previous period
        // while this change handler is running. Inspect the new row set.
        if (visibleDays.some(function(day) { return day.key === timeline.selectedKey }))
            return
        // Prefer a day with actual saved activity to an unexplained zero bar.
        for (let index = visibleDays.length - 1; index >= 0; --index) {
            if (amount(visibleDays[index]) > 0) {
                selectedKey = visibleDays[index].key
                return
            }
        }
        selectedKey = visibleDays.length ? visibleDays[visibleDays.length - 1].key : ""
    }

    function selectDay(index) {
        if (!available || index < 0 || index >= visibleDays.length)
            return false
        selectedKey = visibleDays[index].key
        return true
    }

    function selectBucket(index) {
        if (!available || index < 0 || index >= buckets.length || !buckets[index].days.length)
            return false
        const candidates = buckets[index].days
        const chosen = candidates.find(function(day) { return timeline.amount(day) > 0 }) || candidates[0]
        selectedKey = chosen.key
        return true
    }

    function moveSelection(step) {
        if (selectedIndex < 0)
            return selectDay(visibleDays.length - 1)
        return selectDay(Math.max(0, Math.min(visibleDays.length - 1, selectedIndex + step)))
    }

    onVisibleDaysChanged: reconcileSelection()
    onPresentedChanged: {
        if (!presented)
            hoveredIndex = -1
    }
    Component.onCompleted: reconcileSelection()

    Flow {
        Layout.fillWidth: true
        spacing: Theme.spacingSmall
        Text {
            height: Theme.controlHeight
            verticalAlignment: Text.AlignVCenter
            text: "Период"
            textFormat: Text.PlainText
            color: Theme.textMuted
            font.family: Theme.fontFamily
            font.pixelSize: Theme.fontSmall
            elide: Text.ElideRight
        }
        Repeater {
            model: [{ days: 7, title: "7 дней" }, { days: 30, title: "30 дней" },
                { days: 90, title: "3 месяца" }, { days: 180, title: "Полгода" },
                { days: 365, title: "Год" }, { days: 0, title: "Всё время" }]
            delegate: AppButton {
                required property var modelData
                objectName: "timelinePeriod" + modelData.days
                text: modelData.title
                compact: true
                variant: timeline.periodDays === modelData.days ? "primary" : "ghost"
                enabled: timeline.available && timeline.presented
                Accessible.name: "Показать: " + modelData.title
                onClicked: timeline.periodDays = modelData.days
            }
        }
    }

    Text {
        objectName: "timelinePeriodLabel"
        Layout.fillWidth: true
        visible: timeline.available && timeline.periodLabel.length > 0
        text: timeline.periodLabel
        textFormat: Text.PlainText
        color: Theme.textMuted
        font.family: Theme.fontFamily
        font.pixelSize: Theme.fontTiny
        wrapMode: Text.WordWrap
    }

    Text {
        objectName: "timelineTotal"
        Layout.fillWidth: true
        visible: timeline.available && text.length > 0
        text: timeline.summaryLabels[String(timeline.periodDays)] || ""
        textFormat: Text.PlainText
        color: Theme.text
        font.family: Theme.fontFamily
        font.pixelSize: Theme.fontSmall
        wrapMode: Text.WordWrap
    }

    Text {
        objectName: "timelineUnavailable"
        Layout.fillWidth: true
        visible: !timeline.available
        text: timeline.unavailableHint || "Для этого графика пока нет данных"
        textFormat: Text.PlainText
        color: Theme.textMuted
        font.family: Theme.fontFamily
        font.pixelSize: Theme.fontSmall
        wrapMode: Text.WordWrap
    }

    Text {
        objectName: "timelineEmpty"
        Layout.fillWidth: true
        visible: timeline.available && !timeline.hasEvents
        text: "Нет сохранённых событий"
        textFormat: Text.PlainText
        color: Theme.textMuted
        font.family: Theme.fontFamily
        font.pixelSize: Theme.fontSmall
        wrapMode: Text.WordWrap
    }

    Item {
        id: chart
        objectName: "timelineChart"
        Layout.fillWidth: true
        Layout.preferredHeight: Theme.controlHeightLarge * 3
        visible: timeline.available && timeline.visibleDays.length > 0
        enabled: timeline.presented && timeline.available
        activeFocusOnTab: true
        Accessible.role: Accessible.Chart
        Accessible.name: "График по дням: " + timeline.periodLabel
        Accessible.description: timeline.selectionLabel
            + ". Стрелки влево и вправо выбирают день; Home и End — первый и последний день."

        Keys.onPressed: function(event) {
            if (event.key === Qt.Key_Left)
                timeline.moveSelection(-1)
            else if (event.key === Qt.Key_Right)
                timeline.moveSelection(1)
            else if (event.key === Qt.Key_Home)
                timeline.selectDay(0)
            else if (event.key === Qt.Key_End)
                timeline.selectDay(timeline.visibleDays.length - 1)
            else
                return
            event.accepted = true
        }

        Rectangle {
            anchors.fill: parent
            radius: Theme.radiusSmall
            color: "transparent"
            border.width: chart.activeFocus ? Theme.borderWidth * 2 : 0
            border.color: Theme.accent
        }

        Item {
            id: plot
            anchors.fill: parent
            anchors.margins: Theme.spacingTiny

            Rectangle {
                anchors.left: parent.left
                anchors.right: parent.right
                anchors.top: parent.top
                height: Theme.borderWidth
                color: Theme.border
                opacity: 0.5
            }
            Rectangle {
                anchors.left: parent.left
                anchors.right: parent.right
                anchors.verticalCenter: parent.verticalCenter
                height: Theme.borderWidth
                color: Theme.border
                opacity: 0.5
            }
            Rectangle {
                anchors.left: parent.left
                anchors.right: parent.right
                anchors.bottom: parent.bottom
                height: Theme.borderWidth
                color: Theme.border
            }

            Row {
                id: bars
                anchors.fill: parent
                spacing: Math.min(Theme.spacingTiny,
                                  width / Math.max(1, timeline.buckets.length) / 3)
                Repeater {
                    model: timeline.buckets
                    delegate: Item {
                        required property var modelData
                        required property int index
                        readonly property bool selected: timeline.selectedBucket === modelData
                        objectName: "timelineDay" + index
                        width: Math.max(0, (bars.width - bars.spacing
                            * Math.max(0, timeline.buckets.length - 1))
                            / Math.max(1, timeline.buckets.length))
                        height: bars.height
                        Accessible.role: Accessible.StaticText
                        Accessible.name: timeline.describeDay(modelData)
                        Accessible.selected: selected

                        Rectangle {
                            anchors.fill: parent
                            radius: Math.min(Theme.radiusSmall, width / 2)
                            color: parent.selected ? Theme.accentSoft : "transparent"
                        }
                        Rectangle {
                            anchors.left: parent.left
                            anchors.right: parent.right
                            anchors.bottom: parent.bottom
                            height: Math.max(Theme.borderWidth,
                                (parent.height - Theme.spacingTiny)
                                * (timeline.bucketMaximum > 0
                                   ? timeline.amount(modelData) / timeline.bucketMaximum : 0))
                            radius: Math.min(Theme.radiusSmall, width / 2)
                            color: timeline.amount(modelData) <= 0 ? Theme.borderStrong
                                : parent.selected || timeline.hoveredIndex === index
                                    ? Theme.accent : Theme.alpha(Theme.accent, 0.65)
                        }
                    }
                }
            }

            MouseArea {
                id: pointer
                anchors.fill: parent
                hoverEnabled: true
                cursorShape: Qt.PointingHandCursor
                function indexAt(position) {
                    return Math.max(0, Math.min(timeline.buckets.length - 1,
                        Math.floor(position / Math.max(1, width)
                                   * timeline.buckets.length)))
                }
                onPositionChanged: function(mouse) {
                    timeline.hoveredIndex = indexAt(mouse.x)
                }
                onExited: timeline.hoveredIndex = -1
                onClicked: function(mouse) {
                    timeline.selectBucket(indexAt(mouse.x))
                    chart.forceActiveFocus(Qt.MouseFocusReason)
                }
            }

            ToolTip {
                id: dayTip
                objectName: "timelineTooltip"
                visible: timeline.presented && timeline.available && pointer.containsMouse
                    && timeline.hoveredIndex >= 0
                    && timeline.hoveredIndex < timeline.buckets.length
                delay: 0
                enter: Transition {}
                exit: Transition {}
                text: visible ? timeline.describeDay(timeline.buckets[timeline.hoveredIndex]) : ""
                x: Math.max(0, Math.min(plot.width - width, pointer.mouseX - width / 2))
                y: -height - Theme.spacingTiny
                width: Math.min(implicitWidth, Math.max(Theme.controlHeightLarge, plot.width))
                padding: Theme.spacingSmall
                contentItem: Text {
                    text: dayTip.text
                    textFormat: Text.PlainText
                    color: Theme.text
                    font.family: Theme.fontFamily
                    font.pixelSize: Theme.fontSmall
                    wrapMode: Text.WordWrap
                }
                background: Rectangle {
                    color: Theme.elevated
                    radius: Theme.radiusSmall
                    border.width: Theme.borderWidth
                    border.color: Theme.border
                }
            }
        }
    }

    RowLayout {
        Layout.fillWidth: true
        visible: chart.visible
        spacing: Theme.spacingTiny
        Text {
            Layout.fillWidth: true
            Layout.minimumWidth: 0
            text: timeline.visibleDays.length ? timeline.visibleDays[0].day : ""
            textFormat: Text.PlainText
            color: Theme.textMuted
            font.family: Theme.fontFamily
            font.pixelSize: Theme.fontTiny
            elide: Text.ElideRight
        }
        Text {
            Layout.fillWidth: true
            Layout.minimumWidth: 0
            text: timeline.visibleDays.length > 2
                ? timeline.visibleDays[Math.floor((timeline.visibleDays.length - 1) / 2)].day : ""
            textFormat: Text.PlainText
            color: Theme.textMuted
            font.family: Theme.fontFamily
            font.pixelSize: Theme.fontTiny
            horizontalAlignment: Text.AlignHCenter
            elide: Text.ElideRight
        }
        Text {
            Layout.fillWidth: true
            Layout.minimumWidth: 0
            text: timeline.visibleDays.length ? timeline.visibleDays[timeline.visibleDays.length - 1].day : ""
            textFormat: Text.PlainText
            color: Theme.textMuted
            font.family: Theme.fontFamily
            font.pixelSize: Theme.fontTiny
            horizontalAlignment: Text.AlignRight
            elide: Text.ElideRight
        }
    }

    Text {
        objectName: "timelineMaximum"
        Layout.fillWidth: true
        visible: timeline.available && timeline.hasEvents
        text: timeline.peakDay ? "Максимум за день: " + timeline.peakDay.valueLabel
            + " · " + timeline.peakDay.dateLabel : ""
        textFormat: Text.PlainText
        color: Theme.textMuted
        font.family: Theme.fontFamily
        font.pixelSize: Theme.fontTiny
        wrapMode: Text.WordWrap
    }

    Rectangle {
        Layout.fillWidth: true
        implicitHeight: detailColumn.implicitHeight + Theme.spacing * 2
        visible: timeline.available && timeline.selectedDay !== null
        radius: Theme.radius
        color: Theme.surfaceAlt

        ColumnLayout {
            id: detailColumn
            anchors.left: parent.left
            anchors.right: parent.right
            anchors.top: parent.top
            anchors.margins: Theme.spacing
            spacing: Theme.spacingSmall
            RowLayout {
                Layout.fillWidth: true
                spacing: Theme.spacingSmall
                IconButton {
                    objectName: "timelinePrevious"
                    iconName: Icons.back
                    size: Theme.controlHeight
                    tooltip: "Предыдущий день"
                    enabled: timeline.presented && timeline.selectedIndex > 0
                    onClicked: timeline.moveSelection(-1)
                }
                Text {
                    objectName: "timelineSelectedDate"
                    Layout.fillWidth: true
                    Layout.minimumWidth: 0
                    text: timeline.selectedDay ? timeline.selectedDay.dateLabel : ""
                    textFormat: Text.PlainText
                    color: Theme.textMuted
                    font.family: Theme.fontFamily
                    font.pixelSize: Theme.fontSmall
                    horizontalAlignment: Text.AlignHCenter
                    wrapMode: Text.WordWrap
                }
                IconButton {
                    objectName: "timelineNext"
                    iconName: Icons.forward
                    size: Theme.controlHeight
                    tooltip: "Следующий день"
                    enabled: timeline.presented && timeline.selectedIndex >= 0
                        && timeline.selectedIndex < timeline.visibleDays.length - 1
                    onClicked: timeline.moveSelection(1)
                }
            }
            AppComboBox {
                objectName: "timelineBucketDay"
                Layout.fillWidth: true
                visible: timeline.selectedBucket !== null && timeline.selectedBucket.days.length > 1
                model: timeline.selectedBucket ? timeline.selectedBucket.days : []
                textRole: "dateLabel"
                valueRole: "key"
                currentIndex: timeline.selectedBucket ? timeline.selectedBucket.days.findIndex(function(day) {
                    return day.key === timeline.selectedKey
                }) : -1
                onActivated: function(index) {
                    timeline.selectedKey = valueAt(index)
                }
                enabled: timeline.presented && timeline.available
            }
            Text {
                objectName: "timelineSelectedValue"
                Layout.fillWidth: true
                text: timeline.selectedDay ? timeline.selectedDay.valueLabel : ""
                textFormat: Text.PlainText
                color: Theme.accent
                font.family: Theme.displayFamily
                font.pixelSize: Theme.fontLarge
                font.weight: Theme.weightBold
                horizontalAlignment: Text.AlignHCenter
                wrapMode: Text.WordWrap
            }
            Text {
                objectName: "timelineSelectedDetail"
                Layout.fillWidth: true
                visible: text.length > 0
                text: timeline.selectedDay ? timeline.selectedDay.detail || "" : ""
                textFormat: Text.PlainText
                color: Theme.textMuted
                font.family: Theme.fontFamily
                font.pixelSize: Theme.fontSmall
                horizontalAlignment: Text.AlignHCenter
                wrapMode: Text.WordWrap
            }
        }
    }
}
