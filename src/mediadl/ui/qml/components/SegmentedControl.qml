import QtQuick
import QtQuick.Controls.Basic
import themes

/*
    Переключатель режимов с «плавающим» индикатором:
    [Видео со звуком] [Видео] [Аудио]

    model — массив объектов { text, iconName, value }.
*/
Item {
    id: root

    property var model: []
    property int currentIndex: 0
    // Обычный переключатель сам выбирает нажатый сегмент. Управляемый
    // снаружи (например, маршрутом приложения) только сообщает о нажатии:
    // иначе присваивание currentIndex разрывает внешнюю QML-привязку.
    property bool selectOnActivate: true
    // Сохранённые страницы, управляемые общим маршрутом, должны сразу
    // показать его состояние при появлении, без пролёта от старой вкладки.
    property bool animateSelection: true
    property string currentValue: model.length > 0 && currentIndex >= 0 && currentIndex < model.length
                                  ? (model[currentIndex].value !== undefined ? model[currentIndex].value : "")
                                  : ""
    signal activated(int index, string value)

    activeFocusOnTab: true
    Accessible.role: Accessible.PageTabList
    Accessible.name: "Переключатель разделов"

    implicitHeight: Theme.controlHeight + 6
    implicitWidth: row.implicitWidth + 8

    Rectangle {
        anchors.fill: parent
        radius: Theme.radius + 2
        color: Theme.surfaceAlt
        border.width: Theme.borderWidth
        border.color: root.activeFocus ? Theme.accent : Theme.border
        Behavior on color { ColorAnimation { duration: Theme.animNormal } }
        Behavior on border.color { ColorAnimation { duration: Theme.animFast } }
    }

    // Индикатор выбранного сегмента.
    Rectangle {
        id: indicator
        y: 4
        height: parent.height - 8
        radius: Theme.radius
        color: Theme.accent
        visible: root.model.length > 0
        x: 4
        width: 0

    }

    NumberAnimation {
        id: indicatorXAnimation
        target: indicator
        property: "x"
        duration: Theme.animNormal
        easing.type: Easing.OutCubic
    }

    NumberAnimation {
        id: indicatorWidthAnimation
        target: indicator
        property: "width"
        duration: Theme.animNormal
        easing.type: Easing.OutCubic
    }

    Row {
        id: row
        anchors.fill: parent
        anchors.margins: Theme.spacingTiny
        spacing: 0

        Repeater {
            id: repeater
            model: root.model

            delegate: Item {
                id: segment
                required property int index
                required property var modelData

                height: row.height
                width: Math.max(96, Math.max(regularMetrics.advanceWidth,
                                             boldMetrics.advanceWidth)
                                      + (iconItem.visible
                                         ? iconItem.implicitWidth + Theme.spacingSmall : 0)
                                      + Theme.spacingLarge * 2)

                readonly property bool selected: root.currentIndex === segment.index

                Accessible.role: Accessible.PageTab
                Accessible.name: segment.modelData.text !== undefined
                                 ? segment.modelData.text : ""
                Accessible.selected: segment.selected
                Accessible.onPressAction: root.activate(segment.index)

                TextMetrics {
                    id: regularMetrics
                    text: segment.modelData.text !== undefined
                          ? segment.modelData.text : ""
                    font.family: Theme.fontFamily
                    font.pixelSize: Theme.fontBody
                    font.weight: Theme.weightRegular
                }

                TextMetrics {
                    id: boldMetrics
                    text: regularMetrics.text
                    font.family: Theme.fontFamily
                    font.pixelSize: Theme.fontBody
                    font.weight: Theme.weightBold
                }

                onWidthChanged: root.updateIndicator()
                onXChanged: root.updateIndicator()

                Row {
                    anchors.centerIn: parent
                    spacing: Theme.spacingSmall

                    AppIcon {
                        id: iconItem
                        anchors.verticalCenter: parent.verticalCenter
                        name: segment.modelData.iconName !== undefined ? segment.modelData.iconName : ""
                        size: Theme.fontMedium
                        color: segment.selected ? Theme.contrastForeground(Theme.accent) : Theme.textMuted
                    }

                    Text {
                        textFormat: Text.PlainText
                        id: label
                        anchors.verticalCenter: parent.verticalCenter
                        text: segment.modelData.text !== undefined ? segment.modelData.text : ""
                        font.family: Theme.fontFamily
                        font.pixelSize: Theme.fontBody
                        font.weight: segment.selected ? Theme.weightBold : Theme.weightRegular
                        color: segment.selected ? Theme.contrastForeground(Theme.accent) : Theme.textMuted
                        Behavior on color { ColorAnimation { duration: Theme.animFast } }
                    }
                }

                MouseArea {
                    anchors.fill: parent
                    cursorShape: Qt.PointingHandCursor
                    hoverEnabled: true
                    onClicked: root.activate(segment.index)
                }
            }
        }
    }

    Keys.onPressed: function(event) {
        if (event.key === Qt.Key_Left) {
            move(-1);
        } else if (event.key === Qt.Key_Right) {
            move(1);
        } else if (event.key === Qt.Key_Home) {
            activate(0);
        } else if (event.key === Qt.Key_End) {
            activate(model.length - 1);
        } else if (event.key === Qt.Key_Space || event.key === Qt.Key_Enter
                   || event.key === Qt.Key_Return) {
            activate(currentIndex);
        } else {
            return;
        }
        event.accepted = true;
    }

    function activate(index) {
        if (index < 0 || index >= model.length)
            return;
        forceActiveFocus();
        if (selectOnActivate)
            currentIndex = index;
        const item = model[index];
        activated(index, item.value !== undefined ? item.value : "");
    }

    function move(step) {
        if (model.length === 0)
            return;
        const next = (currentIndex + step + model.length) % model.length;
        activate(next);
    }

    function updateIndicator() {
        if (currentIndex < 0 || currentIndex >= repeater.count)
            return;
        // StackLayout не полирует геометрию скрытой страницы до её показа.
        // Без принудительной раскладки индикатор на первом кадре получает
        // старую координату, хотя выбранный индекс уже новый.
        row.forceLayout();
        const item = repeater.itemAt(currentIndex);
        if (item) {
            const targetX = item.x + 4;
            const targetWidth = item.width;
            if (animateSelection && indicator.width > 0) {
                indicatorXAnimation.stop();
                indicatorXAnimation.from = indicator.x;
                indicatorXAnimation.to = targetX;
                indicatorXAnimation.start();
                indicatorWidthAnimation.stop();
                indicatorWidthAnimation.from = indicator.width;
                indicatorWidthAnimation.to = targetWidth;
                indicatorWidthAnimation.start();
            } else {
                indicatorXAnimation.stop();
                indicatorWidthAnimation.stop();
                indicator.x = targetX;
                indicator.width = targetWidth;
            }
        }
    }

    onCurrentIndexChanged: updateIndicator()
    onModelChanged: Qt.callLater(updateIndicator)
    Component.onCompleted: Qt.callLater(updateIndicator)

    function selectByValue(value) {
        for (let i = 0; i < model.length; ++i) {
            if (model[i].value === value) {
                currentIndex = i;
                return true;
            }
        }
        return false;
    }
}
