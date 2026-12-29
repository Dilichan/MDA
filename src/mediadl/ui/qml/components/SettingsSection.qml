import QtQuick
import QtQuick.Layouts
import themes

/*
    Раздел настроек: заголовок с иконкой и карточка со строками.
*/
ColumnLayout {
    id: root

    property string title: ""
    property string iconName: ""
    property string description: ""
    // Раздел целиком для тех, кто знает, зачем его трогает. Для разделов со
    // смешанным содержимым это не нужно: скрываются сами строки.
    property bool advanced: false
    default property alias rows: rowsColumn.data

    visible: !root.advanced || settingsController.showAdvanced

    spacing: Theme.spacingSmall
    Layout.fillWidth: true

    RowLayout {
        Layout.fillWidth: true
        Layout.leftMargin: Theme.spacingTiny
        spacing: Theme.spacingSmall

        AppIcon {
            name: root.iconName
            size: Theme.fontMedium
            color: Theme.accent
        }

        Text {
            textFormat: Text.PlainText
            text: root.title
            font.family: Theme.displayFamily
            font.pixelSize: Theme.fontMedium
            font.weight: Theme.weightBold
            color: Theme.text
        }

        Item { Layout.fillWidth: true }
    }

    Text {
        textFormat: Text.PlainText
        Layout.fillWidth: true
        Layout.leftMargin: Theme.spacingTiny
        Layout.bottomMargin: Theme.spacingTiny
        visible: root.description.length > 0
        text: root.description
        font.family: Theme.fontFamily
        font.pixelSize: Theme.fontSmall
        color: Theme.textMuted
        wrapMode: Text.WordWrap
    }

    Card {
        Layout.fillWidth: true
        Layout.preferredHeight: rowsColumn.implicitHeight + Theme.spacing * 2
        elevated: false

        ColumnLayout {
            id: rowsColumn
            anchors.left: parent.left
            anchors.right: parent.right
            anchors.top: parent.top
            anchors.margins: Theme.spacing
            spacing: Theme.spacingTiny
        }
    }
}
