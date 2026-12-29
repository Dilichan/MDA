import QtQuick
import QtQuick.Controls.Basic
import themes

/*
    Переключатель в стиле Windows 11.
*/
Switch {
    id: control

    implicitHeight: 28
    font.family: Theme.fontFamily
    font.pixelSize: Theme.fontBody
    hoverEnabled: true

    indicator: Rectangle {
        id: track
        implicitWidth: 40
        implicitHeight: 22
        // Переключатель всегда прижат к правому краю — так колонка настроек
        // выглядит ровной независимо от наличия подписи.
        x: control.width - width - control.rightPadding
        y: (control.height - height) / 2
        radius: height / 2

        color: control.checked ? (control.enabled ? Theme.accent : Theme.alpha(Theme.accent, 0.4))
                               : (control.hovered ? Theme.surfaceHover : Theme.surfaceAlt)
        border.width: control.activeFocus ? Theme.borderWidth * 2
                      : control.checked ? 0 : Theme.borderWidth
        border.color: control.activeFocus ? Theme.accent : Theme.borderStrong

        Behavior on color { ColorAnimation { duration: Theme.animNormal } }

        Rectangle {
            id: handle
            width: control.checked ? 14 : 12
            height: width
            radius: width / 2
            y: (track.height - height) / 2
            x: control.checked ? track.width - width - 4 : 4
            color: control.checked ? Theme.contrastForeground(Theme.accent) : Theme.textMuted

            Behavior on x { NumberAnimation { duration: Theme.animNormal; easing.type: Easing.OutBack; easing.overshoot: 0.9 } }
            Behavior on width { NumberAnimation { duration: Theme.animFast } }
            Behavior on color { ColorAnimation { duration: Theme.animNormal } }
        }
    }

    contentItem: Text {
        textFormat: Text.PlainText
        text: control.text
        font: control.font
        color: control.enabled ? Theme.text : Theme.textFaint
        verticalAlignment: Text.AlignVCenter
        leftPadding: 0
        rightPadding: control.indicator.width + Theme.spacing
        elide: Text.ElideRight
    }
}
