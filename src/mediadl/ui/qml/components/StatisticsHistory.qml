import QtQuick
import QtQuick.Layouts
import themes

ColumnLayout {
    id: root
    objectName: "statisticsHistory"
    property var view: ({})
    property bool presented: false
    property bool expanded: false
    property bool available: false
    readonly property var history: view.history || []
    readonly property var collections: view.collections || []
    readonly property var months: view.months || []
    readonly property var source: history[sourceBox.currentIndex] || ({})
    readonly property var collection: collections[collectionBox.currentIndex] || ({})
    spacing: Theme.spacingLarge

    Text {
        Layout.fillWidth: true
        visible: !root.available || statisticsController.actionMessage.length > 0
        text: root.available ? statisticsController.actionMessage : "Личная история и действия доступны при INFO"
        textFormat: Text.PlainText
        color: Theme.textMuted
        font.family: Theme.fontFamily
        font.pixelSize: Theme.fontSmall
        wrapMode: Text.WordWrap
    }

    SettingsSection {
        title: "Последние видео"
        iconName: Icons.history
        description: "До 100 последних источников. Процент учитывает реально просмотренные участки между открытиями."
        opacity: root.available ? 1 : 0.45
        enabled: root.available
        AppComboBox {
            id: sourceBox
            objectName: "statisticsHistorySource"
            Layout.fillWidth: true
            model: root.history
            textRole: "title"
            valueRole: "id"
            enabled: count > 0
            displayText: count ? textAt(currentIndex) : "История пока пуста"
        }
        ColumnLayout {
            Layout.fillWidth: true
            visible: root.history.length > 0
            spacing: Theme.spacingSmall
            Text {
                Layout.fillWidth: true
                text: root.source.coverage || ""
                textFormat: Text.PlainText
                color: Theme.accent
                font.family: Theme.displayFamily
                font.pixelSize: Theme.fontLarge
                font.weight: Theme.weightBold
                wrapMode: Text.WordWrap
            }
            Rectangle {
                Layout.fillWidth: true
                visible: !!root.source.durationKnown
                Layout.preferredHeight: Theme.spacingTiny
                radius: Theme.radiusSmall
                color: Theme.border
                Rectangle {
                    width: parent.width * (root.source.coverageFraction || 0)
                    height: parent.height
                    radius: parent.radius
                    color: Theme.accent
                }
            }
            Text {
                Layout.fillWidth: true
                text: (root.source.coverageDetail || "") + "\n" + (root.source.detail || "")
                    + "\n" + (root.source.status || "") + " · " + (root.source.lastLabel || "")
                textFormat: Text.PlainText
                color: Theme.textMuted
                font.family: Theme.fontFamily
                font.pixelSize: Theme.fontSmall
                wrapMode: Text.WordWrap
            }
            AppButton {
                objectName: "statisticsHistoryFavorite"
                text: root.source.favorite ? "Убрать из избранного" : "В избранное"
                iconName: root.source.favorite ? Icons.check : Icons.add
                variant: "ghost"
                compact: true
                enabled: !statisticsController.actionBusy
                onClicked: statisticsController.setHistoryFavorite(root.source.id, !root.source.favorite)
            }
        }
    }

    SettingsSection {
        title: "Коллекции"
        iconName: Icons.playlist
        description: "Сохраните плейлист в Плеере, чтобы связать будущие просмотры с коллекцией."
        opacity: root.available ? 1 : 0.45
        enabled: root.available
        AppComboBox {
            id: collectionBox
            objectName: "statisticsHistoryCollection"
            Layout.fillWidth: true
            model: root.collections
            textRole: "name"
            valueRole: "id"
            enabled: count > 0
            displayText: count ? textAt(currentIndex) : "Сохранённых коллекций пока нет"
        }
        Text {
            Layout.fillWidth: true
            visible: root.collections.length > 0
            text: root.collection.detail || ""
            textFormat: Text.PlainText
            color: Theme.textMuted
            font.family: Theme.fontFamily
            font.pixelSize: Theme.fontSmall
            wrapMode: Text.WordWrap
        }
        AppButton {
            objectName: "statisticsHistoryRemoveCollection"
            visible: root.collections.length > 0
            text: "Удалить коллекцию"
            iconName: Icons.remove
            variant: "ghost"
            compact: true
            enabled: !statisticsController.actionBusy
            onClicked: statisticsController.removeHistoryCollection(root.collection.id)
        }
    }

    SettingsSection {
        title: "Месяц в MDA"
        iconName: Icons.history
        description: "Итог по наблюдавшимся местным датам. Выбор месяца использует уже загруженные данные."
        opacity: root.available ? 1 : 0.45
        enabled: root.available
        AppComboBox {
            id: monthBox
            objectName: "statisticsRecapMonth"
            Layout.fillWidth: true
            model: root.months
            textRole: "label"
            valueRole: "month"
            enabled: count > 0
            displayText: count ? textAt(currentIndex) : "Пока нет наблюдавшихся месяцев"
        }
        AppButton {
            objectName: "statisticsRecapOpen"
            text: "Открыть итог месяца"
            iconName: Icons.history
            variant: "secondary"
            compact: true
            enabled: root.months.length > 0 && !statisticsController.actionBusy
            onClicked: recap.showMonth(root.months[monthBox.currentIndex])
        }
    }

    SettingsSection {
        title: "Местные даты просмотра"
        iconName: Icons.clock
        description: "Смещение часового пояса фиксируется во время просмотра. " + (root.view.calendarHint || "")
        StatisticsTimeline {
            objectName: "statisticsLocalTimeline"
            Layout.fillWidth: true
            days: root.view.days || []
            referenceKey: root.view.referenceDay || ""
            summaryLabels: root.view.totals || ({})
            presented: root.presented
            available: root.available
            unavailableHint: "Доступно при INFO"
        }
    }

    Loader {
        Layout.fillWidth: true
        Layout.preferredHeight: item ? item.implicitHeight : 0
        active: root.presented && root.expanded
        visible: active
        sourceComponent: ColumnLayout {
            spacing: Theme.spacingLarge
            SettingsSection {
                title: "Языки и субтитры"
                iconName: Icons.subtitles
                description: "Время только с подтверждёнными дорожками. Явный выбор показан отдельно."
                opacity: root.available ? 1 : 0.45
                enabled: root.available
                AppComboBox {
                    id: trackBox
                    Layout.fillWidth: true
                    model: root.view.tracks || []
                    textRole: "label"
                    enabled: count > 0
                    displayText: count ? textAt(currentIndex) : "Нет наблюдавшихся дорожек"
                }
                Text {
                    text: ((root.view.tracks || [])[trackBox.currentIndex] || {}).detail || ""
                    textFormat: Text.PlainText
                    color: Theme.textMuted
                    font.family: Theme.fontFamily
                    font.pixelSize: Theme.fontSmall
                }
            }
            SettingsSection {
                title: "Время суток"
                iconName: Icons.clock
                description: "Местный час и наблюдавшееся смещение UTC. Переходы часового пояса не объединяются."
                opacity: root.available ? 1 : 0.45
                enabled: root.available
                AppComboBox {
                    id: hourBox
                    Layout.fillWidth: true
                    model: root.view.hours || []
                    textRole: "label"
                    enabled: count > 0
                    displayText: count ? textAt(currentIndex) : "Нет наблюдений времени суток"
                }
                Text {
                    text: ((root.view.hours || [])[hourBox.currentIndex] || {}).detail || ""
                    textFormat: Text.PlainText
                    color: Theme.textMuted
                    font.family: Theme.fontFamily
                    font.pixelSize: Theme.fontSmall
                }
            }
        }
    }

    StatisticsRecapDialog {
        id: recap
    }
}
