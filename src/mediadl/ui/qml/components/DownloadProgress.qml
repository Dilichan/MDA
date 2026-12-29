import QtQuick
import QtQuick.Layouts
import themes

/*
    Ход скачивания ролика перед просмотром: полоса и подпись со скоростью.
    Пока размер неизвестен, полоса бежит без процента.

    Один и тот же блок нужен «Плееру» и «Совместному просмотру» — ролик
    в обоих случаях сначала скачивается целиком и смотрится с диска.
*/
ColumnLayout {
    id: root

    // Доля от нуля до единицы; минус один — размер ещё неизвестен.
    property real share: -1
    property string caption: ""

    spacing: Theme.spacingTiny

    ProgressLine {
        Layout.fillWidth: true
        value: root.share
        indeterminate: root.share < 0
    }

    Text {
        textFormat: Text.PlainText
        Layout.fillWidth: true
        text: root.caption
        font.family: Theme.fontFamily
        font.pixelSize: Theme.fontSmall
        color: Theme.accent
    }
}
