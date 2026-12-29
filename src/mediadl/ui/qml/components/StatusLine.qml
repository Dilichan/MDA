import QtQuick
import themes

/*
    Строка состояния, которая держит место, даже когда ей нечего сказать.

    «Перемотка…», «Буферизация · запас 2,7 с», «расхождение +0,4 с»
    появляются и исчезают по нескольку раз в минуту. Пока строка рождалась
    и пропадала вместе с текстом, всё, что под ней, прыгало на её высоту —
    кнопки уезжали из-под мыши прямо в момент нажатия. Теперь место под
    строку занято всегда: нечего сказать — строка пустая, но на месте.

    Высота берётся у шрифта, а не у текста: пустой текст её не задаёт.
    Строка одна и без переноса — длинная подпись во вторую строку дала бы
    тот же прыжок, только реже.
*/
Item {
    id: root

    property alias text: label.text
    property alias color: label.color

    implicitWidth: label.implicitWidth
    implicitHeight: metrics.height

    FontMetrics {
        id: metrics
        font: label.font
    }

    Text {
        id: label
        anchors.fill: parent
        textFormat: Text.PlainText
        verticalAlignment: Text.AlignVCenter
        maximumLineCount: 1
        elide: Text.ElideRight
        font.family: Theme.fontFamily
        font.pixelSize: Theme.fontSmall
        color: Theme.textMuted
    }
}
