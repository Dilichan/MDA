import QtQuick
import QtQuick.Layouts
import themes

/*
    Строка настройки: подпись слева, элемент управления справа.
    На узком окне управление переносится под подпись.

    Раскладка построена на GridLayout: высота строки считается самим
    layout-ом, поэтому нет циклической зависимости между текстом и
    элементом управления (из-за неё строки раньше наезжали друг на друга).

    Элементы управления кладутся внутрь контейнера и растягиваются
    по нему: `width: parent.width`.
*/
Item {
    id: root

    property string label: ""
    property string hint: ""
    property bool warning: false
    // Строка для тех, кто знает, зачем её трогает. Скрытая строка обязана
    // не занимать высоту, иначе карточка раздела остаётся в прежний рост с
    // пустотой внутри: `visible: false` выключает элемент и в раскладке.
    property bool advanced: false
    // controlWidth = 0 у строки с дочерним элементом → элемент занимает
    // отдельную строку во всю ширину. Без дочернего элемента это просто текст.
    property int controlWidth: 260
    default property alias control: controlContainer.data

    readonly property bool hasControl: controlContainer.children.length > 0
    readonly property bool fullWidthControl: hasControl && controlWidth <= 0
    readonly property bool stacked: hasControl && (fullWidthControl || (width > 0 && width < 560))

    visible: !root.advanced || settingsController.showAdvanced

    Layout.fillWidth: true
    implicitHeight: grid.implicitHeight + Theme.spacing * 2

    Rectangle {
        anchors.fill: parent
        radius: Theme.radiusSmall
        color: hoverArea.hovered ? Theme.alpha(Theme.surfaceHover, 0.6) : "transparent"
        Behavior on color { ColorAnimation { duration: Theme.animFast } }
    }

    HoverHandler { id: hoverArea }

    GridLayout {
        id: grid

        anchors.left: parent.left
        anchors.right: parent.right
        anchors.verticalCenter: parent.verticalCenter
        anchors.leftMargin: Theme.spacing
        anchors.rightMargin: Theme.spacing

        columns: root.stacked || !root.hasControl ? 1 : 2
        columnSpacing: Theme.spacingLarge
        rowSpacing: Theme.spacingSmall

        ColumnLayout {
            Layout.fillWidth: true
            Layout.alignment: Qt.AlignVCenter
            spacing: Theme.spacingTiny / 2

            Text {
                textFormat: Text.PlainText
                Layout.fillWidth: true
                text: root.label
                font.family: Theme.fontFamily
                font.pixelSize: Theme.fontBody
                color: Theme.text
                wrapMode: Text.WordWrap
            }

            Text {
                textFormat: Text.PlainText
                Layout.fillWidth: true
                visible: root.hint.length > 0
                text: root.hint
                font.family: Theme.fontFamily
                font.pixelSize: Theme.fontTiny
                color: root.warning ? Theme.warning : Theme.textMuted
                wrapMode: Text.WordWrap
                lineHeight: 1.25
            }
        }

        Item {
            id: controlContainer

            visible: root.hasControl
            // Дочерние элементы задают только ширину, поэтому childrenRect.height
            // вычисляется без обратной связи с высотой контейнера.
            Layout.preferredWidth: root.stacked ? -1 : root.controlWidth
            Layout.fillWidth: root.stacked
            Layout.preferredHeight: root.hasControl ? childrenRect.height : 0
            Layout.alignment: Qt.AlignRight | Qt.AlignVCenter

            // Любой элемент управления занимает всю колонку — так строки
            // выравниваются по правому краю независимо от типа контрола.
            function stretchChildren() {
                for (let i = 0; i < children.length; ++i) {
                    children[i].width = Qt.binding(function () { return controlContainer.width; });
                }
            }

            Component.onCompleted: stretchChildren()
            onChildrenChanged: Qt.callLater(stretchChildren)
        }
    }
}
