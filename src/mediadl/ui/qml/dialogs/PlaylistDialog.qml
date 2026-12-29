import QtQuick
import QtQuick.Controls.Basic
import QtQuick.Layouts

import themes
import "../components"

/*
    Обнаружен плейлист: скачать один элемент, весь плейлист или выбрать вручную.
*/
AppDialog {
    id: root

    property int itemCount: 0
    property string playlistTitle: ""
    property bool selectionMode: false

    title: "Обнаружен плейлист"
    iconName: Icons.playlist
    subtitle: playlistTitle
    preferredWidth: selectionMode ? 760 : 520

    Behavior on width { NumberAnimation { duration: Theme.animNormal; easing.type: Easing.OutCubic } }

    function show(count, title) {
        itemCount = count;
        playlistTitle = title;
        selectionMode = false;
        open();
    }

    ColumnLayout {
        width: parent ? parent.width : 480
        spacing: Theme.spacing

        Text {
            textFormat: Text.PlainText
            Layout.fillWidth: true
            visible: !root.selectionMode
            text: "Плейлист содержит " + root.itemCount + " " + root.plural(root.itemCount) + "."
            font.family: Theme.fontFamily
            font.pixelSize: Theme.fontBody
            color: Theme.text
            wrapMode: Text.WordWrap
        }

        // ------------------------------------------------ выбор элементов

        ColumnLayout {
            Layout.fillWidth: true
            visible: root.selectionMode
            spacing: Theme.spacingSmall

            RowLayout {
                Layout.fillWidth: true
                spacing: Theme.spacingSmall

                AppButton {
                    text: "Выбрать все"
                    variant: "ghost"
                    compact: true
                    onClicked: linkController.playlistModel.setAllSelected(true)
                }
                AppButton {
                    text: "Снять выбор"
                    variant: "ghost"
                    compact: true
                    onClicked: linkController.playlistModel.setAllSelected(false)
                }

                Item { Layout.fillWidth: true }

                Text {
                    textFormat: Text.PlainText
                    text: "Выбрано: " + linkController.playlistModel.selectedCount
                    font.family: Theme.fontFamily
                    font.pixelSize: Theme.fontSmall
                    color: Theme.textMuted
                }
            }

            // Заголовок таблицы
            Rectangle {
                Layout.fillWidth: true
                Layout.preferredHeight: 30
                radius: Theme.radiusSmall
                color: Theme.surfaceAlt

                RowLayout {
                    anchors.fill: parent
                    anchors.leftMargin: Theme.spacing
                    anchors.rightMargin: Theme.spacing
                    spacing: Theme.spacing

                    Item { Layout.preferredWidth: 22 }
                    Text {
                        textFormat: Text.PlainText
                        Layout.preferredWidth: 34
                        text: "№"
                        font.family: Theme.fontFamily
                        font.pixelSize: Theme.fontTiny
                        color: Theme.textMuted
                    }
                    Text {
                        textFormat: Text.PlainText
                        Layout.fillWidth: true
                        text: "Название"
                        font.family: Theme.fontFamily
                        font.pixelSize: Theme.fontTiny
                        color: Theme.textMuted
                    }
                    Text {
                        textFormat: Text.PlainText
                        Layout.preferredWidth: 70
                        text: "Время"
                        font.family: Theme.fontFamily
                        font.pixelSize: Theme.fontTiny
                        color: Theme.textMuted
                    }
                    Text {
                        textFormat: Text.PlainText
                        Layout.preferredWidth: 90
                        text: "Статус"
                        font.family: Theme.fontFamily
                        font.pixelSize: Theme.fontTiny
                        color: Theme.textMuted
                    }
                }
            }

            // Виртуализированный список элементов
            ListView {
                id: entryList
                Layout.fillWidth: true
                Layout.preferredHeight: 340
                model: linkController.playlistModel
                clip: true
                cacheBuffer: 300
                boundsBehavior: Flickable.StopAtBounds
                ScrollBar.vertical: AppScrollBar {}

                delegate: Rectangle {
                    id: entryRow
                    required property int index
                    required property int modelIndex
                    required property string title
                    required property string durationText
                    required property bool selected
                    required property string status

                    width: entryList.width
                    height: 36
                    color: hover.hovered ? Theme.surfaceHover : "transparent"
                    radius: Theme.radiusSmall

                    HoverHandler { id: hover }

                    RowLayout {
                        anchors.fill: parent
                        anchors.leftMargin: Theme.spacing
                        anchors.rightMargin: Theme.spacing
                        spacing: Theme.spacing

                        AppCheckBox {
                            Layout.preferredWidth: 22
                            checked: entryRow.selected
                            onToggled: linkController.playlistModel.setSelected(entryRow.index, checked)
                        }
                        Text {
                            textFormat: Text.PlainText
                            Layout.preferredWidth: 34
                            text: entryRow.modelIndex
                            font.family: Theme.fontFamily
                            font.pixelSize: Theme.fontSmall
                            color: Theme.textFaint
                        }
                        Text {
                            textFormat: Text.PlainText
                            Layout.fillWidth: true
                            text: entryRow.title
                            font.family: Theme.fontFamily
                            font.pixelSize: Theme.fontSmall
                            color: Theme.text
                            elide: Text.ElideRight
                        }
                        Text {
                            textFormat: Text.PlainText
                            Layout.preferredWidth: 70
                            text: entryRow.durationText
                            font.family: Theme.fontFamily
                            font.pixelSize: Theme.fontSmall
                            color: Theme.textMuted
                        }
                        Text {
                            textFormat: Text.PlainText
                            Layout.preferredWidth: 90
                            text: entryRow.status
                            font.family: Theme.fontFamily
                            font.pixelSize: Theme.fontSmall
                            color: Theme.textMuted
                        }
                    }
                }
            }
        }

        // ------------------------------------------------ кнопки

        ColumnLayout {
            Layout.fillWidth: true
            Layout.topMargin: Theme.spacingSmall
            Layout.bottomMargin: Theme.spacing
            visible: !root.selectionMode
            spacing: Theme.spacingSmall

            AppButton {
                Layout.fillWidth: true
                text: "Скачать только выбранное видео"
                iconName: Icons.video
                variant: "primary"
                onClicked: {
                    root.close();
                    root.downloadSingle();
                }
            }
            AppButton {
                Layout.fillWidth: true
                text: "Скачать весь плейлист (" + root.itemCount + ")"
                iconName: Icons.playlist
                variant: "secondary"
                onClicked: {
                    root.close();
                    root.downloadAll();
                }
            }
            AppButton {
                Layout.fillWidth: true
                text: "Выбрать элементы"
                iconName: Icons.check
                variant: "secondary"
                onClicked: root.selectionMode = true
            }
            AppButton {
                Layout.fillWidth: true
                text: "Отмена"
                variant: "danger"
                onClicked: root.close()
            }
        }

        RowLayout {
            Layout.fillWidth: true
            Layout.topMargin: Theme.spacingSmall
            Layout.bottomMargin: Theme.spacing
            visible: root.selectionMode
            spacing: Theme.spacingSmall

            AppButton {
                text: "Назад"
                variant: "danger"
                iconName: Icons.back
                onClicked: root.selectionMode = false
            }

            Item { Layout.fillWidth: true }

            AppButton {
                text: "Отмена"
                variant: "danger"
                onClicked: root.close()
            }
            AppButton {
                text: "Добавить выбранные"
                variant: "primary"
                iconName: Icons.download
                enabled: linkController.playlistModel.selectedCount > 0
                onClicked: {
                    root.close();
                    root.downloadSelected();
                }
            }
        }
    }

    // ------------------------------------------------------------ действия

    function downloadSingle() {
        const info = linkController.media;
        const overrides = linkController.buildOverrides();
        overrides.url = info.webpageUrl;
        const taskId = queueController.addFromAnalysis(overrides, linkController.mediaInfoObject);
        if (taskId) appController.navigateTo("queue");
    }

    function downloadAll() {
        const urls = [];
        const model = linkController.playlistModel;
        for (let i = 0; i < model.count; ++i) {
            const item = model.get(i);
            if (item && item.url) urls.push(item.url);
        }
        if (urls.length > 0 && queueController.addMany(urls, linkController.buildOverrides()) > 0)
            appController.navigateTo("queue");
    }

    function downloadSelected() {
        const urls = linkController.selectedPlaylistUrls();
        if (urls.length > 0 && queueController.addMany(urls, linkController.buildOverrides()) > 0)
            appController.navigateTo("queue");
    }

    function plural(count) {
        return linkController.itemsWord(count);
    }
}
