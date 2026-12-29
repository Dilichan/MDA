import QtQuick
import QtQuick.Controls.Basic
import themes

/*
    Тонкая полоса прокрутки, расширяющаяся при наведении.
*/
ScrollBar {
    id: control

    policy: ScrollBar.AsNeeded
    minimumSize: 0.08

    contentItem: Rectangle {
        implicitWidth: control.hovered || control.pressed ? 8 : 5
        implicitHeight: control.hovered || control.pressed ? 8 : 5
        radius: width / 2
        color: control.pressed ? Theme.textMuted : Theme.alpha(Theme.textFaint, 0.75)
        opacity: control.policy === ScrollBar.AlwaysOn || control.active ? 1 : 0

        Behavior on implicitWidth { NumberAnimation { duration: Theme.animFast } }
        Behavior on implicitHeight { NumberAnimation { duration: Theme.animFast } }
        Behavior on opacity { NumberAnimation { duration: Theme.animNormal } }
        Behavior on color { ColorAnimation { duration: Theme.animFast } }
    }

    background: Rectangle {
        color: "transparent"
    }
}
