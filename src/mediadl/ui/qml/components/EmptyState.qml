import QtQuick
import QtQuick.Layouts
import themes

/*
    Заглушка для пустых списков: картинка, заголовок, пояснение, действие.

    По умолчанию картинка — иконка в круге. Если набор оформления даёт
    файл `images/<illustration>`, вместо круга рисуется он: пустой экран —
    первое, что видит новый пользователь, и там иллюстрация к месту.
*/
ColumnLayout {
    id: root

    property string iconName: Icons.info
    property string illustration: ""
    property string title: ""
    property string description: ""
    property string actionText: ""
    signal actionTriggered()

    readonly property string picture: Theme.image(illustration)

    spacing: Theme.spacing

    /*
        Растяжка по ширине. Без неё блок вставал не по центру страницы.

        Всё, что ниже, выровнено по центру — а выровненный элемент layout
        не растягивает и берёт его ширину за предельную. Предел всей
        колонки становился шириной самой широкой строки (420 точек),
        `Layout.fillWidth` упирался в него, и «по центру» означало центр
        этих 420 точек у левого края, а не центр экрана.

        Пустая строка во всю ширину растягиваться умеет — и снимает
        ограничение со всей колонки.
    */
    Item {
        Layout.fillWidth: true
        Layout.preferredHeight: 0
    }

    Item { Layout.fillHeight: true }

    Rectangle {
        Layout.alignment: Qt.AlignHCenter
        visible: root.picture === ""
        width: 72
        height: 72
        radius: width / 2
        color: Theme.surfaceAlt

        AppIcon {
            anchors.centerIn: parent
            name: root.iconName
            size: 30
            color: Theme.textFaint
        }
    }

    Image {
        Layout.alignment: Qt.AlignHCenter
        visible: root.picture !== ""
        source: root.picture
        sourceSize.height: 320
        fillMode: Image.PreserveAspectFit
        // Высоту задаём по содержимому, ширину — по пропорции: иллюстрации
        // приходят разной формы, и растягивать их нельзя.
        Layout.preferredHeight: visible ? Math.min(implicitHeight, 160) : 0
        Layout.preferredWidth: visible && implicitHeight > 0
                               ? Layout.preferredHeight * (implicitWidth / implicitHeight)
                               : 0
        smooth: true
        mipmap: true
        asynchronous: true
    }

    Text {
        textFormat: Text.PlainText
        Layout.alignment: Qt.AlignHCenter
        Layout.topMargin: Theme.spacingSmall
        text: root.title
        font.family: Theme.displayFamily
        font.pixelSize: Theme.fontLarge
        font.weight: Theme.weightBold
        color: Theme.text
        horizontalAlignment: Text.AlignHCenter
    }

    Text {
        textFormat: Text.PlainText
        Layout.alignment: Qt.AlignHCenter
        Layout.maximumWidth: 420
        visible: root.description.length > 0
        text: root.description
        font.family: Theme.fontFamily
        font.pixelSize: Theme.fontBody
        color: Theme.textMuted
        wrapMode: Text.WordWrap
        horizontalAlignment: Text.AlignHCenter
        lineHeight: 1.35
    }

    AppButton {
        Layout.alignment: Qt.AlignHCenter
        Layout.topMargin: Theme.spacingSmall
        visible: root.actionText.length > 0
        text: root.actionText
        variant: "secondary"
        onClicked: root.actionTriggered()
    }

    Item { Layout.fillHeight: true }
}
