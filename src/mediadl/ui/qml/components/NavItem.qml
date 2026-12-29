import QtQuick
import QtQuick.Controls.Basic
import themes

/*
    Пункт бокового меню с индикатором активности и счётчиком.
*/
ItemDelegate {
    id: control

    property string iconName: ""
    property string tooltipText: ""
    property bool active: false
    property int badgeCount: 0
    property bool collapsed: false

    implicitHeight: 42
    padding: 0
    hoverEnabled: true

    // Цвет подложки пункта. Читают двое: сама подложка и кольцо вокруг
    // счётчика — оно вырезает кружок из значка, на котором лежит. Два
    // выражения разошлись бы на первой же правке набора.
    //
    // Цвет покоя — цвет самого меню, а не «прозрачный»: пункт живёт только
    // в боковом меню, и разницы на экране нет, зато кольцу есть чем
    // краситься.
    readonly property color pillColor: control.active ? Theme.accentSoft
                                     : control.hovered ? Theme.surfaceHover
                                     : Theme.surface

    background: Rectangle {
        radius: Theme.radius
        color: control.pillColor
        border.width: control.activeFocus ? Theme.borderWidth * 2 : 0
        border.color: Theme.accent
        Behavior on color { ColorAnimation { duration: Theme.animFast } }
    }

    contentItem: Item {
        // Индикатор активного пункта.
        Rectangle {
            id: marker
            anchors.verticalCenter: parent.verticalCenter
            x: 0
            width: 3
            height: control.active ? 20 : 0
            radius: width / 2
            color: Theme.accent
            Behavior on height { NumberAnimation { duration: Theme.animNormal; easing.type: Easing.OutCubic } }
        }

        AppIcon {
            id: iconText
            anchors.verticalCenter: parent.verticalCenter
            x: control.collapsed ? (parent.width - width) / 2 : 14
            name: control.iconName
            size: Theme.fontLarge
            color: control.active ? Theme.accent : (control.hovered ? Theme.text : Theme.textMuted)
            Behavior on x { NumberAnimation { duration: Theme.animNormal; easing.type: Easing.OutCubic } }
        }

        Text {
            textFormat: Text.PlainText
            anchors.verticalCenter: parent.verticalCenter
            anchors.left: iconText.right
            anchors.leftMargin: Theme.spacing
            anchors.right: badge.left
            anchors.rightMargin: Theme.spacingSmall
            opacity: control.collapsed ? 0 : 1
            visible: opacity > 0.01
            text: control.text
            font.family: Theme.fontFamily
            font.pixelSize: Theme.fontBody
            font.weight: control.active ? Theme.weightBold : Theme.weightRegular
            color: control.active ? Theme.text : (control.hovered ? Theme.text : Theme.textMuted)
            elide: Text.ElideRight
            verticalAlignment: Text.AlignVCenter
            // Та же длительность, что у ширины меню: иначе подпись
            // исчезает раньше, чем меню доехало, и движение выглядит
            // дёрганым.
            Behavior on opacity {
                NumberAnimation { duration: Theme.animNormal; easing.type: Easing.OutCubic }
            }
            Behavior on color { ColorAnimation { duration: Theme.animFast } }
        }

        Rectangle {
            id: badge

            // Имя нужно проверке: она ищет кружок в дереве и смотрит, видна
            // ли на нём цифра. Глазами это заметили, тестом — нет.
            objectName: "счётчик"

            // Место — числами, без единого якоря. Якорь, сработав хоть раз,
            // перебивает привязку `x` насовсем: пункт сначала рисуется
            // развёрнутым, якорь ставит счётчик к правому краю — и после
            // сворядывания меню он оставался там же, за краем узкой полосы.
            // Пользователь видел это как «цифра куда-то делась».
            //
            // У свёрнутого меню значок стоит по центру, и счётчик садится
            // на его верхний правый угол — как отметка на иконке. Кольцо
            // цвета подложки вырезает кружок из значка: без него они
            // сливались в одно пятно.
            x: control.collapsed
               ? Math.round(iconText.x + iconText.width - width / 2)
               : Math.round(parent.width - width - 12)
            y: control.collapsed
               ? Math.round(iconText.y - height / 3)
               : Math.round((parent.height - height) / 2)

            visible: control.badgeCount > 0
            width: control.collapsed
                   ? Math.max(16, label.implicitWidth + 8)
                   : Math.max(18, label.implicitWidth + 10)
            height: control.collapsed ? 16 : 18
            radius: height / 2
            // Заливка непрозрачная: сквозь полупрозрачную просвечивает
            // значок, на котором кружок лежит, и цифра тонет в нём.
            color: control.active ? Theme.accent : Theme.surfaceAlt
            border.width: control.collapsed ? 2 : 0
            border.color: control.pillColor
            Behavior on color { ColorAnimation { duration: Theme.animFast } }

            Text {
                textFormat: Text.PlainText
                id: label
                anchors.centerIn: parent
                // В свёрнутом виде места на три знака нет: кружок раздувался
                // бы шире самого значка.
                text: control.collapsed
                      ? (control.badgeCount > 9 ? "9+" : control.badgeCount)
                      : (control.badgeCount > 99 ? "99+" : control.badgeCount)
                font.family: Theme.fontFamily
                font.pixelSize: Theme.fontTiny
                font.weight: Theme.weightBold
                // Цвет цифры считается от заливки кружка, а не задаётся
                // сам по себе. У выбранного пункта заливка — акцент, и
                // цифра акцентом же становилась невидимой: кружок будто
                // затирал её. Акцент выбирает пользователь, поэтому и
                // чёрный, и белый здесь одинаково возможны.
                color: control.active
                       ? Theme.contrastForeground(Theme.accent)
                       : Theme.text
            }
        }
    }

    ToolTip.visible: (collapsed && hovered) || activeFocus
    ToolTip.delay: 400
    ToolTip.text: tooltipText.length > 0 ? tooltipText : text
}
