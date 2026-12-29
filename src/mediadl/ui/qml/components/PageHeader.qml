import QtQuick
import QtQuick.Layouts
import themes

/*
    Шапка страницы: заголовок, пояснение и место для действий справа.
*/
Item {
    id: root

    property string title: ""
    property string subtitle: ""
    default property alias actions: actionRow.data

    implicitHeight: layout.implicitHeight

    RowLayout {
        id: layout
        anchors.left: parent.left
        anchors.right: parent.right
        spacing: Theme.spacing

        ColumnLayout {
            Layout.fillWidth: true
            spacing: Theme.spacingTiny / 2

            Text {
                textFormat: Text.PlainText
                Layout.fillWidth: true
                text: root.title
                font.family: Theme.displayFamily
                font.pixelSize: Theme.fontTitle
                font.weight: Theme.weightBold
                color: Theme.text
                elide: Text.ElideRight
            }

            Text {
                textFormat: Text.PlainText
                Layout.fillWidth: true
                visible: root.subtitle.length > 0
                text: root.subtitle
                font.family: Theme.fontFamily
                font.pixelSize: Theme.fontBody
                color: Theme.textMuted
                elide: Text.ElideRight
            }
        }

        RowLayout {
            id: actionRow
            Layout.alignment: Qt.AlignVCenter
            spacing: Theme.spacingSmall
        }
    }
}
