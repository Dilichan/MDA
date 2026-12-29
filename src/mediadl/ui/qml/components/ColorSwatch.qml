import QtQuick
import QtQuick.Controls.Basic

import themes

/*
    Кружок цвета: показывает и выбирает.

    Выбранный обведён рамкой цвета текста, а не самим цветом: тёмно-синий
    на тёмном фоне иначе не отличить от невыбранного.
*/
Control {
    id: control

    property color value: Theme.accent
    property bool selected: false
    property string tooltip: ""

    implicitWidth: Theme.fontLarge * 1.6
    implicitHeight: implicitWidth

    background: Rectangle {
        radius: width / 2
        color: control.value
        border.width: control.selected ? 2 : 1
        border.color: control.selected ? Theme.text
                    : hover.hovered ? Theme.borderStrong : Theme.border

        Behavior on border.color { ColorAnimation { duration: Theme.animFast } }

        HoverHandler { id: hover }

        TapHandler { onTapped: control.clicked() }
    }

    ToolTip.visible: control.tooltip.length > 0 && hover.hovered
    ToolTip.text: control.tooltip
    ToolTip.delay: 500

    signal clicked()
}
