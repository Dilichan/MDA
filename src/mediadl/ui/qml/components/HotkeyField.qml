import QtQuick
import QtQuick.Controls.Basic
import themes

/*
    Поле для назначения горячей клавиши: нажали кнопку — нажали сочетание.

    Печатать «Ctrl+Alt+P» руками неудобно и легко ошибиться, поэтому
    сочетание снимается прямо с клавиатуры. Строку из нажатия собирает
    приложение (`settingsController.formatHotkey`), а не разметка: одна и
    та же строка потом разбирается при регистрации, и два разных разбора
    разошлись бы на первой же клавише.
*/
Item {
    id: root

    property string action: ""
    property string combination: ""
    signal assigned(string text)

    implicitHeight: Theme.controlHeight
    implicitWidth: 200

    readonly property bool listening: catcher.activeFocus

    Rectangle {
        anchors.fill: parent
        radius: Theme.radius
        color: root.listening ? Theme.surfaceHover : Theme.surfaceAlt
        border.width: Theme.borderWidth
        border.color: root.listening ? Theme.accent : Theme.border

        Behavior on border.color { ColorAnimation { duration: Theme.animFast } }

        Text {
            textFormat: Text.PlainText
            anchors.centerIn: parent
            width: parent.width - Theme.spacing * 2
            horizontalAlignment: Text.AlignHCenter
            elide: Text.ElideRight
            text: root.listening ? "нажмите сочетание…" : root.combination
            font.family: Theme.fontFamily
            font.pixelSize: Theme.fontSmall
            color: root.listening ? Theme.accent : Theme.text
        }

        MouseArea {
            anchors.fill: parent
            cursorShape: Qt.PointingHandCursor
            onClicked: catcher.forceActiveFocus()
        }
    }

    Item {
        id: catcher
        anchors.fill: parent
        focus: false

        Keys.onPressed: function(event) {
            event.accepted = true;
            // Esc — отказ от назначения: человек передумал.
            if (event.key === Qt.Key_Escape) {
                root.parent.forceActiveFocus();
                return;
            }
            var text = settingsController.formatHotkey(event.key, event.modifiers);
            if (text.length === 0)
                return;               // одни модификаторы — ждём саму клавишу
            root.assigned(text);
            root.parent.forceActiveFocus();
        }
    }
}
