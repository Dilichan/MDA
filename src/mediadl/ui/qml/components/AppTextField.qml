import QtQuick
import QtQuick.Controls.Basic
import themes

/*
    Поле ввода с иконкой, подсказкой и анимированной рамкой фокуса.
*/
TextField {
    id: control

    property string iconName: ""
    property bool invalid: false
    property int radius: Theme.radius

    implicitHeight: Theme.controlHeight
    leftPadding: iconName.length > 0 ? 38 : Theme.spacing
    rightPadding: Theme.spacing
    topPadding: 0
    bottomPadding: 0
    verticalAlignment: TextInput.AlignVCenter

    font.family: Theme.fontFamily
    font.pixelSize: Theme.fontBody
    color: Theme.text
    placeholderTextColor: Theme.textFaint
    selectionColor: Theme.accent
    selectedTextColor: Theme.accentForeground
    selectByMouse: true

    background: Rectangle {
        radius: control.radius
        color: control.enabled ? Theme.surfaceAlt : Theme.alpha(Theme.surfaceAlt, 0.5)
        border.width: control.activeFocus || control.invalid ? 2 : 1
        border.color: control.invalid ? Theme.danger
                    : control.activeFocus ? Theme.accent
                    : control.hovered ? Theme.borderStrong
                    : Theme.border

        Behavior on color { ColorAnimation { duration: Theme.animFast } }
        Behavior on border.color { ColorAnimation { duration: Theme.animFast } }

        AppIcon {
            anchors.left: parent.left
            anchors.leftMargin: Theme.spacing
            anchors.verticalCenter: parent.verticalCenter
            name: control.iconName
            size: Theme.fontMedium
            color: control.activeFocus ? Theme.accent : Theme.textFaint
        }
    }
}
