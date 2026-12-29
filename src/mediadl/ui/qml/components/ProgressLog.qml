import QtQuick
import QtQuick.Controls.Basic
import QtQuick.Layouts

import themes

/*
    Ход долгой работы на чужой машине: полоса, текущий шаг и весь вывод.

    Общее для установки и снятия сервера. Человек, отдавший root-пароль,
    должен видеть, что происходит на его машине, — поэтому строки видны
    все, а не только последняя.

    Полоса неопределённая намеренно. Сколько займёт apt на чужой машине,
    не знает никто: рисовать проценты, взятые из головы, хуже, чем честно
    показать, что работа идёт.
*/
ColumnLayout {
    id: root

    property bool busy: false
    readonly property int count: lines.count
    readonly property string last: lines.count > 0 ? lines.get(lines.count - 1).line : ""

    /*
        За кем следим. Установщик сам рассказывает и о ходе работы, и о
        неудаче — эти два обработчика были написаны в каждом из трёх
        диалогов, вместе с решением, как выглядит строка отказа.
    */
    property var installer: null

    /*
        Поле пароля, которое стирается при неудаче. Root-пароль не должен
        оставаться в окне, которое человек сейчас закроет, — и решение
        это одно на все три окна.
    */
    property var secretField: null

    spacing: Theme.spacingSmall

    function append(text) {
        lines.append({"line": text});
    }

    function clear() {
        lines.clear();
    }

    function fail(message) {
        if (root.secretField)
            root.secretField.text = "";
        append("✕ " + message);
    }

    ListModel { id: lines }

    Connections {
        target: root.installer
        enabled: root.installer !== null && root.installer !== undefined

        function onLine(text) { root.append(text); }
        function onFailed(message) { root.fail(message); }
        function onHostKeyConfirmationRequired(host, fingerprint, previous) {
            if (root.secretField)
                root.secretField.text = "";
            root.append("SSH-ключ нужно сверить; пароль не отправлен.");
        }
    }

    ProgressLine {
        Layout.fillWidth: true
        visible: root.busy
        indeterminate: true
    }

    Text {
        textFormat: Text.PlainText
        Layout.fillWidth: true
        visible: root.last.length > 0
        text: root.last
        elide: Text.ElideRight
        font.family: Theme.fontFamily
        font.pixelSize: Theme.fontSmall
        color: Theme.text
    }

    // Пока ничего не началось, показывать нечего — и места это не занимает.
    Rectangle {
        Layout.fillWidth: true
        Layout.preferredHeight: 160
        visible: lines.count > 0
        radius: Theme.radiusSmall
        color: Theme.surfaceAlt
        border.width: Theme.borderWidth
        border.color: Theme.border

        ListView {
            id: view
            anchors.fill: parent
            anchors.margins: Theme.spacingSmall
            clip: true
            model: lines
            onCountChanged: positionViewAtEnd()

            // Роль называется `line`, а не `text`: свойство `text` у
            // делегата-`Text` уже занято, и привязка `text: text`
            // замыкается на себя. Список тогда рисует пустые строки —
            // ровно то самое «пустое окно» вместо хода установки.
            delegate: Text {
                required property string line
                textFormat: Text.PlainText
                width: view.width
                text: line
                wrapMode: Text.NoWrap
                elide: Text.ElideRight
                font.family: Theme.monoFamily
                font.pixelSize: Theme.fontTiny
                color: Theme.textMuted
            }
        }
    }
}
