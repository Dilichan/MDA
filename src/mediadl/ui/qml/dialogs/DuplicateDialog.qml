import QtQuick
import QtQuick.Controls.Basic
import QtQuick.Layouts

import themes
import "../components"

/*
    Ссылка уже в очереди: перейти к задаче, скачать в другом формате или отменить.
*/
AppDialog {
    id: root

    property string existingTaskId: ""
    property string existingTitle: ""
    // Слова выбирает не окно: у совпадения два случая — та же ссылка с теми
    // же параметрами и та же ссылка с другими. Разбирается в этом
    // DuplicateMatch, окно только показывает.
    property string reason: ""

    title: "Ссылка уже в очереди"
    iconName: Icons.warning
    iconColor: Theme.warning
    preferredWidth: 500

    function show(taskId, taskTitle, why) {
        existingTaskId = taskId;
        existingTitle = taskTitle;
        reason = why;
        open();
    }

    ColumnLayout {
        width: parent ? parent.width : 440
        spacing: Theme.spacing

        Text {
            textFormat: Text.PlainText
            Layout.fillWidth: true
            text: root.reason
            font.family: Theme.fontFamily
            font.pixelSize: Theme.fontBody
            color: Theme.text
            wrapMode: Text.WordWrap
        }

        Rectangle {
            Layout.fillWidth: true
            Layout.preferredHeight: 44
            radius: Theme.radiusSmall
            color: Theme.surfaceAlt

            RowLayout {
                anchors.fill: parent
                anchors.leftMargin: Theme.spacing
                anchors.rightMargin: Theme.spacing
                spacing: Theme.spacingSmall

                AppIcon {
                    name: Icons.queue
                    size: Theme.fontBody
                    color: Theme.accent
                }
                Text {
                    textFormat: Text.PlainText
                    Layout.fillWidth: true
                    text: root.existingTitle
                    font.family: Theme.fontFamily
                    font.pixelSize: Theme.fontSmall
                    color: Theme.textMuted
                    elide: Text.ElideRight
                }
            }
        }

        ColumnLayout {
            Layout.fillWidth: true
            Layout.topMargin: Theme.spacingSmall
            Layout.bottomMargin: Theme.spacing
            spacing: Theme.spacingSmall

            AppButton {
                Layout.fillWidth: true
                text: "Перейти к существующей задаче"
                iconName: Icons.queue
                variant: "primary"
                onClicked: {
                    root.close();
                    appController.navigateTo("queue");
                }
            }
            AppButton {
                Layout.fillWidth: true
                text: "Скачать в другом формате"
                iconName: Icons.settings
                variant: "secondary"
                onClicked: {
                    root.close();
                    appController.navigateTo("download");
                }
            }
            AppButton {
                Layout.fillWidth: true
                text: "Отмена"
                variant: "danger"
                onClicked: root.close()
            }
        }
    }
}
