import QtQuick
import themes

/*
    Небольшая метка-«пилюля»: статус, кодек, разрешение, тип файла.
*/
Rectangle {
    id: root

    property string text: ""
    property string iconName: ""
    property color accentColor: Theme.textMuted
    property bool filled: false
    property int fontSize: Theme.fontTiny
    readonly property color foregroundColor: filled
                                              ? Theme.contrastForeground(accentColor)
                                              : accentColor

    implicitHeight: 20
    implicitWidth: content.implicitWidth + Theme.spacingSmall * 2
    radius: Theme.radiusPill

    color: filled ? accentColor : Theme.alpha(accentColor, Theme.dark ? 0.16 : 0.12)
    border.width: filled ? 0 : 1
    border.color: Theme.alpha(accentColor, 0.32)

    Behavior on color { ColorAnimation { duration: Theme.animNormal } }

    Row {
        id: content
        anchors.centerIn: parent
        spacing: Theme.spacingTiny

        AppIcon {
            anchors.verticalCenter: parent.verticalCenter
            name: root.iconName
            size: root.fontSize
            color: root.foregroundColor
        }

        Text {
            textFormat: Text.PlainText
            anchors.verticalCenter: parent.verticalCenter
            text: root.text
            font.family: Theme.fontFamily
            font.pixelSize: root.fontSize
            font.weight: Theme.weightMedium
            color: root.foregroundColor
        }
    }
}
