import QtQuick
import QtQuick.Controls.Basic
import QtQuick.Layouts

import themes
import "../components"

/*
    История загрузок: поиск, фильтры, повторная загрузка, работа с файлами.
    Удаление записи никогда не удаляет файл без отдельного подтверждения.
*/
PageShell {
    id: page

    title: "История"
    subtitle: historyController.totalCount > 0
              ? "Записей: " + historyController.totalCount +
                " · показано: " + historyController.visibleCount +
                " · всего скачано: " + historyController.totalSizeText
              : "Пока ничего не скачано"

    actions: [
        AppButton {
            text: "Обновить"
            iconName: Icons.refresh
            variant: "ghost"
            compact: true
            onClicked: historyController.refresh()
        },

        AppButton {
            text: "Очистить"
            iconName: Icons.remove
            variant: "ghost"
            compact: true
            visible: historyController.totalCount > 0
            enabled: !historyController.actionBusy
            onClicked: clearHistoryDialog.open()
        }
    ]

    DownloadTabs {}

    // ---------------------------------------------------- фильтры

    Card {
        Layout.fillWidth: true
        Layout.preferredHeight: filterFlow.implicitHeight + Theme.spacing * 2
        elevated: false

        Flow {
            id: filterFlow
            anchors.left: parent.left
            anchors.right: parent.right
            anchors.top: parent.top
            anchors.margins: Theme.spacing
            spacing: Theme.spacingSmall

            AppTextField {
                id: searchField
                width: Math.min(300, filterFlow.width - Theme.spacing)
                iconName: Icons.search
                placeholderText: "Поиск по названию или автору"
                text: historyController.search
                onTextChanged: searchDebounce.restart()

                Timer {
                    id: searchDebounce
                    interval: 300
                    // Именно `searchField`, а не `parent`: у Timer как у
                    // QObject родителя нет, имя разрешалось на корне
                    // страницы, и в контроллер уходило `undefined` —
                    // поиск не работал ни по одному запросу.
                    onTriggered: historyController.search = searchField.text
                }
            }

            AppComboBox {
                width: 190
                model: {
                    const list = [{ value: "", label: "Все источники" }];
                    const platforms = historyController.platforms;
                    for (let i = 0; i < platforms.length; ++i)
                        list.push({ value: platforms[i], label: platforms[i] });
                    return list;
                }
                textRole: "label"
                valueRole: "value"
                onActivated: function(index) {
                    historyController.platformFilter = model[index] ? model[index].value : "";
                }
            }

            AppComboBox {
                width: 200
                // Подписи — у контроллера: свой список в разметке уже
                // разошёлся с тем, что написано в самой строке истории.
                model: historyController.mediaTypeFilters
                textRole: "label"
                valueRole: "value"
                onActivated: function(index) {
                    historyController.mediaTypeFilter = model[index] ? model[index].value : "";
                }
            }

            AppComboBox {
                width: 160
                model: historyController.statusFilters
                textRole: "label"
                valueRole: "value"
                onActivated: function(index) {
                    historyController.statusFilter = model[index] ? model[index].value : "";
                }
            }

            AppCheckBox {
                anchors.verticalCenter: undefined
                height: Theme.controlHeight
                text: "Только существующие файлы"
                checked: historyController.onlyExisting
                onToggled: historyController.onlyExisting = checked
            }

            AppButton {
                text: "Сбросить"
                variant: "ghost"
                compact: true
                height: Theme.controlHeight
                onClicked: historyController.resetFilters()
            }
        }
    }

    // ---------------------------------------------------- список

    ListView {
        id: historyList
        Layout.fillWidth: true
        Layout.fillHeight: true
        // visibleCount, а не model.count(): модель константна для QML, и
        // привязка на её методе замирает в том виде, в каком была при
        // создании страницы — то есть на пустом списке.
        visible: historyController.visibleCount > 0
        model: historyController.model
        spacing: Theme.spacingSmall
        clip: true
        cacheBuffer: 500
        boundsBehavior: Flickable.StopAtBounds
        ScrollBar.vertical: AppScrollBar {}

        delegate: Card {
            id: recordCard
            required property int index
            required property int id
            required property string title
            required property string author
            required property string platform
            required property string mediaType
            required property bool isAudio
            required property bool isCompleted
            required property bool isFailed
            required property string quality
            required property string resolution
            required property string filePath
            required property string fileName
            required property string sizeText
            required property string durationText
            required property string status
            required property string statusLabel
            required property string createdAt
            required property string sourceUrl
            required property bool fileExists

            width: historyList.width
            implicitHeight: recordLayout.implicitHeight + Theme.spacing * 2
            elevated: false

            RowLayout {
                id: recordLayout
                anchors.fill: parent
                anchors.margins: Theme.spacing
                spacing: Theme.spacing

                Rectangle {
                    Layout.alignment: Qt.AlignVCenter
                    width: 38
                    height: 38
                    radius: Theme.radiusSmall
                    color: Theme.alpha(Theme.statusColor(recordCard.status), 0.14)

                    AppIcon {
                        anchors.centerIn: parent
                        name: recordCard.isAudio ? Icons.audio : Icons.video
                        size: Theme.fontMedium
                        color: Theme.statusColor(recordCard.status)
                    }
                }

                ColumnLayout {
                    Layout.fillWidth: true
                    spacing: Theme.spacingTiny / 2

                    Text {
                        textFormat: Text.PlainText
                        Layout.fillWidth: true
                        text: recordCard.title
                        font.family: Theme.fontFamily
                        font.pixelSize: Theme.fontBody
                        font.weight: Theme.weightMedium
                        color: Theme.text
                        elide: Text.ElideRight
                    }

                    Text {
                        textFormat: Text.PlainText
                        Layout.fillWidth: true
                        text: {
                            let parts = [];
                            if (recordCard.author) parts.push(recordCard.author);
                            if (recordCard.platform) parts.push(recordCard.platform);
                            if (recordCard.resolution) parts.push(recordCard.resolution);
                            if (recordCard.durationText) parts.push(recordCard.durationText);
                            if (recordCard.sizeText) parts.push(recordCard.sizeText);
                            parts.push(recordCard.createdAt);
                            return parts.join(" · ");
                        }
                        font.family: Theme.fontFamily
                        font.pixelSize: Theme.fontTiny
                        color: Theme.textFaint
                        elide: Text.ElideRight
                    }
                }

                Badge {
                    visible: !recordCard.fileExists && recordCard.isCompleted
                    text: "файл удалён"
                    accentColor: Theme.textFaint
                }

                Badge {
                    visible: recordCard.isFailed
                    text: recordCard.statusLabel
                    accentColor: Theme.danger
                    iconName: Icons.error
                }

                RowLayout {
                    spacing: Theme.spacingTiny / 2

                    IconButton {
                        iconName: Icons.play
                        size: 30
                        enabled: recordCard.fileExists
                        tooltip: "Открыть файл"
                        onClicked: appController.openPath(recordCard.filePath)
                    }
                    IconButton {
                        iconName: Icons.folder
                        size: 30
                        enabled: recordCard.filePath.length > 0
                        tooltip: "Показать в папке"
                        onClicked: appController.revealInExplorer(recordCard.filePath)
                    }
                    IconButton {
                        iconName: Icons.retry
                        size: 30
                        tooltip: "Скачать снова"
                        onClicked: {
                            appController.navigateTo("download");
                            linkController.analyzeUrl(recordCard.sourceUrl);
                        }
                    }
                    IconButton {
                        iconName: Icons.copy
                        size: 30
                        tooltip: "Скопировать ссылку"
                        onClicked: historyController.copyUrl(recordCard.id)
                    }
                    IconButton {
                        iconName: Icons.remove
                        size: 30
                        danger: true
                        tooltip: "Удалить запись"
                        enabled: !historyController.actionBusy
                        onClicked: deleteRecordDialog.show(recordCard.id, recordCard.title,
                                                           recordCard.fileExists)
                    }
                }
            }
        }
    }

    EmptyState {
        Layout.fillWidth: true
        Layout.fillHeight: true
        illustration: "empty-history"
        visible: historyController.visibleCount === 0
        iconName: Icons.history
        title: historyController.totalCount > 0 ? "Ничего не найдено" : "История пуста"
        description: historyController.totalCount > 0
                     ? "Попробуйте изменить условия поиска или сбросить фильтры."
                     : "Здесь появятся все скачанные файлы с возможностью открыть их или скачать повторно."
        actionText: historyController.totalCount > 0 ? "Сбросить фильтры" : ""
        onActionTriggered: historyController.resetFilters()
    }

    // ---------------------------------------------------- диалоги

    AppDialog {
        id: deleteRecordDialog

        property int recordId: 0
        property string recordTitle: ""
        property bool hasFile: false

        title: "Удалить запись"
        iconName: Icons.remove
        iconColor: Theme.danger
        preferredWidth: 480

        function show(id, title, fileExists) {
            recordId = id;
            recordTitle = title;
            hasFile = fileExists;
            deleteFileCheck.checked = false;
            open();
        }

        ColumnLayout {
            width: parent ? parent.width : 420
            spacing: Theme.spacing

            Text {
                textFormat: Text.PlainText
                Layout.fillWidth: true
                text: "Запись «" + deleteRecordDialog.recordTitle + "» будет удалена из истории."
                font.family: Theme.fontFamily
                font.pixelSize: Theme.fontBody
                color: Theme.text
                wrapMode: Text.WordWrap
            }

            Text {
                textFormat: Text.PlainText
                Layout.fillWidth: true
                visible: deleteRecordDialog.hasFile
                text: "Скачанный файл останется на диске, если не отметить пункт ниже."
                font.family: Theme.fontFamily
                font.pixelSize: Theme.fontSmall
                color: Theme.textMuted
                wrapMode: Text.WordWrap
            }

            AppCheckBox {
                id: deleteFileCheck
                visible: deleteRecordDialog.hasFile
                text: "Удалить также файл с диска"
            }

            RowLayout {
                Layout.fillWidth: true
                Layout.topMargin: Theme.spacingSmall
                Layout.bottomMargin: Theme.spacing
                spacing: Theme.spacingSmall

                Item { Layout.fillWidth: true }

                AppButton {
                    text: "Отмена"
                    variant: "danger"
                    onClicked: deleteRecordDialog.close()
                }
                AppButton {
                    text: deleteFileCheck.checked ? "Удалить запись и файл" : "Удалить запись"
                    enabled: !historyController.actionBusy
                    variant: "danger"
                    onClicked: {
                        if (deleteFileCheck.checked)
                            historyController.deleteRecordWithFile(deleteRecordDialog.recordId);
                        else
                            historyController.deleteRecord(deleteRecordDialog.recordId);
                        deleteRecordDialog.close();
                    }
                }
            }
        }
    }

    AppDialog {
        id: clearHistoryDialog
        title: "Очистить историю"
        iconName: Icons.warning
        iconColor: Theme.warning
        preferredWidth: 460

        ColumnLayout {
            width: parent ? parent.width : 400
            spacing: Theme.spacing

            Text {
                textFormat: Text.PlainText
                Layout.fillWidth: true
                text: "Все записи истории будут удалены. Скачанные файлы останутся на диске без изменений."
                font.family: Theme.fontFamily
                font.pixelSize: Theme.fontBody
                color: Theme.text
                wrapMode: Text.WordWrap
            }

            RowLayout {
                Layout.fillWidth: true
                Layout.topMargin: Theme.spacingSmall
                Layout.bottomMargin: Theme.spacing
                spacing: Theme.spacingSmall

                Item { Layout.fillWidth: true }

                AppButton {
                    text: "Отмена"
                    variant: "danger"
                    onClicked: clearHistoryDialog.close()
                }
                AppButton {
                    text: "Очистить историю"
                    enabled: !historyController.actionBusy
                    variant: "danger"
                    onClicked: {
                        historyController.clearHistory();
                        clearHistoryDialog.close();
                    }
                }
            }
        }
    }
}
