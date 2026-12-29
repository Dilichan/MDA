import QtQuick
import QtQuick.Controls.Basic
import QtQuick.Layouts
import themes

/*
    Строка списка роликов: значок, название, подпись и кнопка «убрать».

    Одна на очередь комнаты и на плейлист одиночного просмотра — списки
    показывают одно и то же по смыслу, и выглядеть они должны одинаково.
*/
RowLayout {
    id: control

    property string title: ""
    property string detail: ""
    property bool isLink: false
    property bool playing: false
    property bool removable: true
    // В общей очереди комнаты первый ролик выбирает сервер автоматически,
    // а последующие включает хозяин кнопкой «Следующий». У строки своей
    // кнопки «включить» там нет.
    property bool playable: true

    signal playRequested()
    signal removeRequested()

    spacing: Theme.spacingSmall

    AppIcon {
        name: control.isLink ? Icons.link : Icons.folder
        size: Theme.fontSmall
        color: control.playing ? Theme.accent : Theme.textMuted
    }

    ColumnLayout {
        Layout.fillWidth: true
        spacing: Theme.spacingTiny / 2

        Text {
            textFormat: Text.PlainText
            Layout.fillWidth: true
            text: control.title
            elide: Text.ElideRight
            font.family: Theme.fontFamily
            font.pixelSize: Theme.fontSmall
            font.weight: control.playing ? Theme.weightBold : Theme.weightRegular
            color: control.playing ? Theme.accent : Theme.text
        }

        Text {
            textFormat: Text.PlainText
            Layout.fillWidth: true
            visible: control.detail.length > 0
            text: control.detail
            elide: Text.ElideRight
            font.family: Theme.fontFamily
            font.pixelSize: Theme.fontSmall
            color: Theme.textMuted
        }
    }

    IconButton {
        iconName: Icons.play
        tooltip: "Включить"
        visible: control.playable && !control.playing
        onClicked: control.playRequested()
    }

    IconButton {
        iconName: Icons.remove
        tooltip: "Убрать из списка"
        danger: true
        visible: control.removable
        onClicked: control.removeRequested()
    }
}
