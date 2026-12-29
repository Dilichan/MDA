import QtQuick
import QtQuick.Controls.Basic
import QtQuick.Layouts

import themes
import "../components"

/* Заметка выпуска: автоматически один раз, вручную — по номеру версии. */
AppDialog {
    id: root

    objectName: "releaseNotesDialog"
    title: appController.releaseNotesTitle
    subtitle: "Версия " + appController.appVersion + " · "
              + appController.releaseNotesDate
    iconName: Icons.info
    preferredWidth: 700

    ColumnLayout {
        width: parent ? parent.width : 640
        spacing: Theme.spacing

        Rectangle {
            Layout.fillWidth: true
            Layout.preferredHeight: styleRow.implicitHeight + Theme.spacing * 2
            radius: Theme.radiusSmall
            color: Theme.accentSoft

            RowLayout {
                id: styleRow
                anchors.fill: parent
                anchors.margins: Theme.spacing
                spacing: Theme.spacingSmall

                AppIcon {
                    name: Icons.app
                    size: Theme.fontBody
                    color: Theme.accent
                }

                Text {
                    textFormat: Text.PlainText
                    Layout.fillWidth: true
                    text: "Стиль выпуска: " + appController.releaseNotesStyle
                    font.family: Theme.fontFamily
                    font.pixelSize: Theme.fontSmall
                    font.weight: Theme.weightMedium
                    color: Theme.text
                    wrapMode: Text.WordWrap
                }
            }
        }

        Rectangle {
            Layout.fillWidth: true
            Layout.preferredHeight: 380
            radius: Theme.radiusSmall
            color: Theme.surfaceAlt
            border.width: Theme.borderWidth
            border.color: Theme.border
            clip: true

            ScrollView {
                anchors.fill: parent
                anchors.margins: Theme.spacingSmall
                clip: true

                TextArea {
                    objectName: "releaseNotesBody"
                    textFormat: TextEdit.PlainText
                    text: appController.releaseNotesBody
                    readOnly: true
                    selectByMouse: true
                    wrapMode: TextArea.Wrap
                    font.family: Theme.fontFamily
                    font.pixelSize: Theme.fontBody
                    color: Theme.text
                    background: null
                    padding: Theme.spacingSmall
                }
            }
        }

        RowLayout {
            Layout.fillWidth: true
            Layout.bottomMargin: Theme.spacing
            spacing: Theme.spacingSmall

            AppButton {
                text: "Скопировать"
                iconName: Icons.copy
                variant: "ghost"
                compact: true
                onClicked: clipboardController.setText(appController.releaseNotesBody)
            }

            Item { Layout.fillWidth: true }

            AppButton {
                text: "Понятно"
                variant: "primary"
                onClicked: root.close()
            }
        }
    }
}
