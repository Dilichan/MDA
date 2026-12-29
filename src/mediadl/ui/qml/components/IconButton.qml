import QtQuick
import QtQuick.Controls.Basic
import themes

/*
    Квадратная кнопка с одной иконкой и всплывающей подсказкой.
*/
Button {
    id: control

    property string iconName: ""
    property int size: 34
    property int iconSize: Math.round(size * 0.44)
    property color iconColor: Theme.textMuted
    property color hoverColor: Theme.text
    property string tooltip: ""
    property bool round: false
    property bool danger: false

    implicitWidth: size
    implicitHeight: size
    padding: 0
    hoverEnabled: true
    Accessible.name: tooltip

    background: Rectangle {
        radius: control.round ? width / 2 : Theme.radiusSmall
        color: control.pressed ? Theme.surfaceHover
             : control.hovered ? (control.danger ? Theme.dangerSoft : Theme.surfaceAlt)
             : "transparent"
        border.width: control.activeFocus ? Theme.borderWidth * 2 : 0
        border.color: Theme.accent
    }

    contentItem: AppIcon {
        name: control.iconName
        size: control.iconSize
        color: !control.enabled ? Theme.textFaint
             : control.danger && control.hovered ? Theme.danger
             : control.hovered ? control.hoverColor
             : control.iconColor
    }

    ToolTip.visible: (hovered || activeFocus) && tooltip.length > 0
    ToolTip.delay: 500
    ToolTip.text: tooltip
}
