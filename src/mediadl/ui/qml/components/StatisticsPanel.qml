import QtQuick
import QtQuick.Layouts
import themes

ColumnLayout {
    id: panel
    objectName: "statisticsPanel"
    readonly property var view: statisticsController.snapshot
    property int selectedGroup: 6
    readonly property bool expanded: settingsController.showAdvanced
    readonly property var groups: view.groups || []
    readonly property var activeGroup: groups.filter(function(item, index) {
        return panel.groupId(item, index) === panel.selectedGroup
    })[0] || ({})
    readonly property var activeCards: (activeGroup.cards || (view.cards || []))
        .filter(function(item) { return panel.expanded || !item.advanced })
    readonly property var chartDays: selectedGroup === 0 ? (view.days || []) : (view.watchDays || [])
    readonly property var activeAchievements: (view.achievements || []).filter(function(item) {
        return item.group === panel.selectedGroup && (panel.expanded || !item.advanced)
    })
    readonly property var activeInsights: (view.insights || []).filter(function(item) {
        return item.group === panel.selectedGroup && (panel.expanded || !item.advanced)
    })
    readonly property bool presented: panel.visible && Theme.visibleNow
    spacing: Theme.spacingLarge
    Layout.fillWidth: true
    function groupId(item, index) {
        return item.id === undefined ? index : item.id
    }
    onExpandedChanged: {
        if (!expanded && activeGroup.advanced)
            selectedGroup = 6
    }
    onPresentedChanged: {
        statisticsController.setPresented(presented)
        if (!presented) {
            cardFade.stop()
            cards.opacity = cards.targetOpacity
        }
    }
    Component.onCompleted: statisticsController.setPresented(presented)
    Component.onDestruction: statisticsController.setPresented(false)

    RowLayout {
        Layout.fillWidth: true
        ColumnLayout {
            Layout.fillWidth: true
            Text {
                text: "Ваша история с MDA"
                textFormat: Text.PlainText
                color: Theme.text
                font.family: Theme.displayFamily
                font.pixelSize: Theme.fontLarge
                font.weight: Theme.weightBold
            }
            Text {
                Layout.fillWidth: true
                text: "Коллекция растёт, достижения остаются. Всё хранится на этом устройстве."
                textFormat: Text.PlainText
                color: Theme.textMuted
                font.family: Theme.fontFamily
                font.pixelSize: Theme.fontSmall
                wrapMode: Text.WordWrap
            }
        }
        AppButton {
            text: "Обновить"
            iconName: Icons.refresh
            variant: "ghost"
            compact: true
            enabled: !statisticsController.busy
            onClicked: statisticsController.refresh()
        }
    }

    Text {
        Layout.fillWidth: true
        visible: statisticsController.error.length > 0 || (panel.view.archiveError || "").length > 0
        text: statisticsController.error || panel.view.archiveError || ""
        textFormat: Text.PlainText
        color: Theme.textMuted
        font.family: Theme.fontFamily
        font.pixelSize: Theme.fontSmall
        wrapMode: Text.WordWrap
    }

    RowLayout {
        Layout.fillWidth: true
        visible: statisticsController.busy
        ProgressLine {
            Layout.preferredWidth: 96
            Layout.preferredHeight: 4
            indeterminate: statisticsController.busy
        }
        Text {
            text: "Собираем вашу историю…"
            textFormat: Text.PlainText
            color: Theme.textMuted
            font.family: Theme.fontFamily
            font.pixelSize: Theme.fontSmall
        }
        Item { Layout.fillWidth: true }
    }

    Flow {
        Layout.fillWidth: true
        spacing: Theme.spacingSmall
        Repeater {
            model: panel.groups
            delegate: AppButton {
                required property var modelData
                required property int index
                text: modelData.title
                visible: panel.expanded || !modelData.advanced
                variant: panel.selectedGroup === panel.groupId(modelData, index) ? "primary" : "ghost"
                compact: true
                onClicked: panel.selectedGroup = panel.groupId(modelData, index)
            }
        }
    }

    Text {
        Layout.fillWidth: true
        visible: panel.selectedGroup === 1
        text: "Старые просмотры входят в общие итоги. Покрытие между открытиями и разные ролики считаются с начала устойчивого учёта."
        textFormat: Text.PlainText
        color: Theme.textMuted
        font.family: Theme.fontFamily
        font.pixelSize: Theme.fontSmall
        wrapMode: Text.WordWrap
    }

    GridLayout {
        id: cards
        readonly property real targetOpacity: statisticsController.busy ? 0.55 : 1
        onTargetOpacityChanged: {
            cardFade.stop()
            if (panel.presented) {
                cardFade.to = targetOpacity
                cardFade.start()
            } else {
                opacity = targetOpacity
            }
        }
        Layout.fillWidth: true
        columns: panel.width >= 760 ? 3 : (panel.width >= 440 ? 2 : 1)
        columnSpacing: Theme.spacing
        rowSpacing: Theme.spacing
        NumberAnimation {
            id: cardFade
            target: cards
            property: "opacity"
            duration: Theme.animNormal
            easing.type: Easing.OutCubic
        }
        Repeater {
            model: panel.activeCards
            delegate: Card {
                required property var modelData
                Layout.fillWidth: true
                Layout.preferredWidth: 200
                Layout.preferredHeight: metric.implicitHeight + Theme.spacing * 2
                elevated: false
                opacity: modelData.enabled ? 1 : 0.45
                ColumnLayout {
                    id: metric
                    anchors.left: parent.left
                    anchors.right: parent.right
                    anchors.top: parent.top
                    anchors.margins: Theme.spacing
                    spacing: Theme.spacingSmall
                    Text {
                        Layout.fillWidth: true
                        text: modelData.title
                        textFormat: Text.PlainText
                        color: Theme.textMuted
                        font.family: Theme.fontFamily
                        font.pixelSize: Theme.fontSmall
                        elide: Text.ElideRight
                    }
                    Text {
                        Layout.fillWidth: true
                        text: modelData.value
                        textFormat: Text.PlainText
                        color: modelData.enabled ? Theme.accent : Theme.textMuted
                        font.family: Theme.displayFamily
                        font.pixelSize: Theme.fontTitle
                        font.weight: Theme.weightBold
                        elide: Text.ElideRight
                    }
                    Text {
                        Layout.fillWidth: true
                        text: modelData.hint
                        textFormat: Text.PlainText
                        color: Theme.textMuted
                        font.family: Theme.fontFamily
                        font.pixelSize: Theme.fontTiny
                        wrapMode: Text.WordWrap
                    }
                }
            }
        }
    }

    Loader {
        objectName: "statisticsOwnerServersLoader"
        Layout.fillWidth: true
        Layout.minimumWidth: 0
        Layout.preferredWidth: 0
        Layout.preferredHeight: item ? (item as Item).implicitHeight : 0
        active: panel.presented && panel.selectedGroup === 5 && panel.expanded
        visible: active
        sourceComponent: ColumnLayout {
            width: parent ? parent.width : 0
            spacing: Theme.spacing
            Text {
                Layout.fillWidth: true
                visible: (panel.view.ownerServerListHint || "").length > 0
                text: panel.view.ownerServerListHint || ""
                opacity: panel.view.watchEnabled ? 1 : 0.45
                textFormat: Text.PlainText
                font.family: Theme.fontFamily
                font.pixelSize: Theme.fontSmall
                color: Theme.textMuted
                wrapMode: Text.WordWrap
            }
            Repeater {
                model: panel.view.ownerServers || []
                delegate: Card {
                    id: ownerCard
                    required property var modelData
                    property bool detailsExpanded: false
                    objectName: "statisticsOwnerServerCard"
                    Layout.fillWidth: true
                    Layout.minimumWidth: 0
                    Layout.preferredWidth: 0
                    Layout.preferredHeight: ownerContent.implicitHeight + Theme.spacing * 2
                    elevated: false
                    opacity: modelData.enabled ? 1 : 0.45

                    ColumnLayout {
                        id: ownerContent
                        anchors.left: parent.left
                        anchors.right: parent.right
                        anchors.top: parent.top
                        anchors.margins: Theme.spacing
                        spacing: Theme.spacingSmall

                        RowLayout {
                            Layout.fillWidth: true
                            Layout.minimumWidth: 0
                            Text {
                                Layout.fillWidth: true
                                Layout.minimumWidth: 0
                                Layout.preferredWidth: 0
                                text: ownerCard.modelData.label
                                textFormat: Text.PlainText
                                font.family: Theme.fontFamily
                                font.pixelSize: Theme.fontBody
                                font.weight: Theme.weightBold
                                color: Theme.text
                                wrapMode: Text.WordWrap
                            }
                            IconButton {
                                iconName: ownerCard.detailsExpanded ? Icons.chevronUp : Icons.chevron
                                tooltip: ownerCard.detailsExpanded ? "Свернуть показатели" : "Показатели сервера"
                                onClicked: ownerCard.detailsExpanded = !ownerCard.detailsExpanded
                            }
                        }
                        Text {
                            Layout.fillWidth: true
                            Layout.minimumWidth: 0
                            Layout.preferredWidth: 0
                            text: ownerCard.modelData.capturedLabel
                            textFormat: Text.PlainText
                            font.family: Theme.fontFamily
                            font.pixelSize: Theme.fontSmall
                            color: Theme.textMuted
                            wrapMode: Text.WordWrap
                        }
                        Text {
                            Layout.fillWidth: true
                            Layout.minimumWidth: 0
                            Layout.preferredWidth: 0
                            text: ownerCard.modelData.coverageHint
                            textFormat: Text.PlainText
                            font.family: Theme.fontFamily
                            font.pixelSize: Theme.fontTiny
                            color: Theme.textMuted
                            wrapMode: Text.WordWrap
                        }
                        Loader {
                            objectName: "statisticsOwnerServerDetailsLoader"
                            Layout.fillWidth: true
                            Layout.minimumWidth: 0
                            Layout.preferredWidth: 0
                            Layout.preferredHeight: item ? (item as Item).implicitHeight : 0
                            active: ownerCard.detailsExpanded
                            visible: active
                            sourceComponent: ColumnLayout {
                                width: parent ? parent.width : 0
                                spacing: Theme.spacing
                                Repeater {
                                    model: ownerCard.modelData.rows
                                    delegate: ColumnLayout {
                                        required property var modelData
                                        Layout.fillWidth: true
                                        Layout.minimumWidth: 0
                                        Layout.preferredWidth: 0
                                        spacing: Theme.spacingTiny
                                        opacity: modelData.enabled ? 1 : 0.45
                                        RowLayout {
                                            Layout.fillWidth: true
                                            Layout.minimumWidth: 0
                                            spacing: Theme.spacing
                                            Text {
                                                Layout.fillWidth: true
                                                Layout.minimumWidth: 0
                                                Layout.preferredWidth: 0
                                                text: modelData.title
                                                textFormat: Text.PlainText
                                                font.family: Theme.fontFamily
                                                font.pixelSize: Theme.fontSmall
                                                color: Theme.textMuted
                                                wrapMode: Text.WordWrap
                                            }
                                            Text {
                                                Layout.minimumWidth: 0
                                                Layout.preferredWidth: Math.min(implicitWidth, ownerContent.width / 2)
                                                Layout.maximumWidth: ownerContent.width / 2
                                                text: modelData.value
                                                textFormat: Text.PlainText
                                                font.family: Theme.fontFamily
                                                font.pixelSize: Theme.fontBody
                                                color: modelData.enabled ? Theme.accent : Theme.textMuted
                                                wrapMode: Text.WrapAnywhere
                                            }
                                        }
                                        Text {
                                            Layout.fillWidth: true
                                            Layout.minimumWidth: 0
                                            Layout.preferredWidth: 0
                                            text: modelData.hint
                                            textFormat: Text.PlainText
                                            font.family: Theme.fontFamily
                                            font.pixelSize: Theme.fontTiny
                                            color: Theme.textMuted
                                            wrapMode: Text.WordWrap
                                        }
                                    }
                                }
                            }
                        }
                    }
                }
            }
        }
    }

    SettingsSection {
        visible: panel.selectedGroup === 0 || panel.selectedGroup === 1
        title: panel.selectedGroup === 0 ? "Загрузки по дням" : "Все просмотры по дням · UTC"
        iconName: Icons.history
        description: panel.selectedGroup === 0
            ? "Выберите день: количество и объём сохранённых загрузок"
            : "Время просмотра без пауз и сна. Даты UTC. Выберите день для подробностей."
        StatisticsTimeline {
            Layout.fillWidth: true
            days: panel.chartDays
            referenceKey: panel.selectedGroup === 0 ? (panel.view.downloadReferenceDay || "")
                : (panel.view.watchReferenceDay || "")
            summaryLabels: panel.selectedGroup === 0 ? (panel.view.downloadTotals || {}) : (panel.view.watchTotals || {})
            presented: panel.presented && (panel.selectedGroup === 0 || panel.selectedGroup === 1)
            available: panel.selectedGroup === 0 || !!panel.view.watchEnabled
            unavailableHint: "Доступно при INFO"
        }
    }

    Loader {
        objectName: "statisticsHistoryLoader"
        Layout.fillWidth: true
        Layout.preferredHeight: item ? item.implicitHeight : 0
        active: panel.presented && panel.selectedGroup === 1
        visible: active
        sourceComponent: StatisticsHistory {
            view: panel.view.viewingHistory || ({})
            presented: panel.presented
            expanded: panel.expanded
            available: !!panel.view.watchEnabled
        }
    }

    SettingsSection {
        title: "Достижения"
        visible: panel.activeAchievements.length > 0
        iconName: Icons.success
        description: "Прогресс сохраняется после очистки истории загрузок"
        Repeater {
            model: panel.activeAchievements
            delegate: ColumnLayout {
                required property var modelData
                Layout.fillWidth: true
                Layout.topMargin: Theme.spacingSmall
                Layout.bottomMargin: Theme.spacingSmall
                spacing: Theme.spacingSmall
                opacity: modelData.enabled ? 1 : 0.45
                RowLayout {
                    Layout.fillWidth: true
                    AppIcon {
                        name: modelData.earned ? Icons.success : Icons.lock
                        color: modelData.earned ? (modelData.hidden ? Theme.warning : Theme.accent) : Theme.textMuted
                        size: Theme.fontLarge
                    }
                    ColumnLayout {
                        Layout.fillWidth: true
                        Text {
                            text: (modelData.hidden && modelData.earned ? "✦  " : "") + modelData.title
                            textFormat: Text.PlainText
                            color: modelData.hidden && modelData.earned ? Theme.warning : Theme.text
                            font.family: Theme.fontFamily
                            font.pixelSize: Theme.fontBody
                            font.weight: Theme.weightBold
                        }
                        Text {
                            Layout.fillWidth: true
                            text: modelData.earned || modelData.enabled ? modelData.hint : "Доступно при " + modelData.required
                            textFormat: Text.PlainText
                            color: Theme.textMuted
                            font.family: Theme.fontFamily
                            font.pixelSize: Theme.fontSmall
                            wrapMode: Text.WordWrap
                        }
                    }
                    Text {
                        text: modelData.hidden ? (modelData.earned ? "Особое достижение" : "Секретное")
                            : (modelData.earned ? "Открыто" : Math.floor(modelData.progress * 100) + "%")
                        textFormat: Text.PlainText
                        color: modelData.earned ? (modelData.hidden ? Theme.warning : Theme.accent) : Theme.textMuted
                        font.family: Theme.fontFamily
                        font.pixelSize: Theme.fontSmall
                    }
                }
                Rectangle {
                    visible: !modelData.concealed
                    Layout.fillWidth: true
                    height: 4
                    radius: Math.min(Theme.radiusSmall, height / 2)
                    color: Theme.border
                    Rectangle {
                        width: parent.width * modelData.progress
                        height: parent.height
                        radius: parent.radius
                        color: Theme.accent
                    }
                }
            }
        }
    }

    SettingsSection {
        title: "Что рассказывает ваша история"
        visible: panel.activeInsights.length > 0
        iconName: Icons.history
        Repeater {
            model: panel.activeInsights
            delegate: Text {
                required property var modelData
                Layout.fillWidth: true
                text: modelData.enabled ? modelData.text : "Доступно при " + modelData.required
                opacity: modelData.enabled ? 1 : 0.45
                textFormat: Text.PlainText
                color: Theme.textMuted
                font.family: Theme.fontFamily
                font.pixelSize: Theme.fontSmall
                wrapMode: Text.WordWrap
            }
        }
    }

    Text {
        Layout.fillWidth: true
        visible: panel.expanded && panel.selectedGroup === 6
        text: (panel.view.storage || "") + (panel.view.dropped ? " · Пропущено записей: " + panel.view.dropped : "")
        textFormat: Text.PlainText
        color: Theme.textMuted
        font.family: Theme.fontFamily
        font.pixelSize: Theme.fontTiny
        wrapMode: Text.WordWrap
    }
}
