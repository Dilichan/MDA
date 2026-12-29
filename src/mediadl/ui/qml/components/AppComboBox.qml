import QtQuick
import QtQuick.Controls.Basic
import themes

/*
    Выпадающий список с прокруткой и подсветкой выбранного элемента.
*/
ComboBox {
    id: control

    property int maxPopupHeight: 320

    // Строка по значению (через valueRole). Промах — первая строка: пустое
    // поле там, где человек ждёт ответа, читалось бы как поломка.
    // Обходит `count`, а не `model`: так привязка пересчитывается и при
    // смене модели — две страницы держали свои копии этого цикла, и они
    // расходились в том, что делать при промахе.
    function indexOf(value) {
        for (let i = 0; i < count; ++i) {
            if (valueAt(i) === value)
                return i;
        }
        return 0;
    }

    implicitHeight: Theme.controlHeight
    implicitWidth: 180
    font.family: Theme.fontFamily
    font.pixelSize: Theme.fontBody

    delegate: ItemDelegate {
        id: option
        required property int index

        width: control.width
        height: 34
        highlighted: control.highlightedIndex === option.index

        contentItem: Text {
            textFormat: Text.PlainText
            // textAt() корректно разбирает и JS-массивы объектов, и модели с ролями.
            text: control.textAt(option.index) || ""
            font.family: Theme.fontFamily
            font.pixelSize: Theme.fontBody
            color: control.currentIndex === option.index ? Theme.accent : Theme.text
            verticalAlignment: Text.AlignVCenter
            elide: Text.ElideRight
            leftPadding: Theme.spacing
        }

        background: Rectangle {
            color: highlighted ? Theme.surfaceHover : "transparent"
            radius: Theme.radiusSmall
        }
    }

    indicator: AppIcon {
        x: control.width - width - Theme.spacing
        y: control.topPadding + (control.availableHeight - height) / 2
        name: Icons.chevron
        size: Theme.fontSmall
        color: Theme.textMuted
        rotation: control.popup.visible ? 180 : 0
        Behavior on rotation { NumberAnimation { duration: Theme.animNormal; easing.type: Easing.OutCubic } }
    }

    contentItem: Text {
        textFormat: Text.PlainText
        leftPadding: Theme.spacing
        rightPadding: control.indicator.width + Theme.spacing * 2
        text: control.displayText
        font: control.font
        color: control.enabled ? Theme.text : Theme.textFaint
        verticalAlignment: Text.AlignVCenter
        elide: Text.ElideRight
    }

    background: Rectangle {
        radius: Theme.radius
        color: control.enabled ? Theme.surfaceAlt : Theme.alpha(Theme.surfaceAlt, 0.5)
        border.width: control.activeFocus ? 2 : 1
        border.color: control.activeFocus ? Theme.accent
                    : control.hovered ? Theme.borderStrong
                    : Theme.border
        Behavior on color { ColorAnimation { duration: Theme.animFast } }
        Behavior on border.color { ColorAnimation { duration: Theme.animFast } }
    }

    popup: Popup {
        y: control.height + 4
        width: control.width
        implicitHeight: Math.min(contentItem.implicitHeight + 8, control.maxPopupHeight)
        padding: Theme.spacingTiny

        enter: Transition {
            NumberAnimation { property: "opacity"; from: 0; to: 1; duration: Theme.animFast }
            NumberAnimation { property: "scale"; from: 0.97; to: 1; duration: Theme.animNormal; easing.type: Easing.OutCubic }
        }
        exit: Transition {
            NumberAnimation { property: "opacity"; from: 1; to: 0; duration: Theme.animFast }
        }

        contentItem: ListView {
            clip: true
            implicitHeight: contentHeight
            model: control.popup.visible ? control.delegateModel : null
            currentIndex: control.highlightedIndex
            boundsBehavior: Flickable.StopAtBounds
            ScrollBar.vertical: AppScrollBar {}
        }

        background: Rectangle {
            radius: Theme.radius
            color: Theme.elevated
            border.width: Theme.borderWidth
            border.color: Theme.border
        }
    }
}
