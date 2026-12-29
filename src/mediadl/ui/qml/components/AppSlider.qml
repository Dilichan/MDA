import QtQuick
import QtQuick.Controls.Basic

import themes

/*
    Ползунок приложения: достаточно крупная зона мыши, тонкая дорожка и
    заметный фокус с клавиатуры.

    valuePreviewed приходит во время перетаскивания и годится для живого
    предпросмотра. valueCommitted приходит один раз при отпускании мыши либо
    сразу после шага клавишами. Так настройки не записываются на диск на
    каждый пиксель движения.
*/
Slider {
    id: control

    property string accessibilityLabel: ""
    property string valueText: ""
    property color accentColor: Theme.accent
    property int trackThickness: 6
    // Засечки — значения, в которых дорожка разрезана: у ленты перемотки
    // это начала глав. Это просветы в самой дорожке, мышь они не ловят и
    // перематывать не мешают.
    property var marks: []
    // Скачанные диапазоны — карта файла, как у торрент-клиента, а не
    // обещание, что время ролика с переменным битрейтом ляжет ровно по
    // байтам. Окно — то, чего ждёт нынешний барьер комнаты.
    property var downloadedRanges: []
    property var targetRange: ({})
    readonly property real targetStart: targetRange && targetRange.start !== undefined
                                        ? Math.max(0, Math.min(1, targetRange.start)) : 0
    readonly property real targetEnd: targetRange && targetRange.end !== undefined
                                      ? Math.max(targetStart, Math.min(1, targetRange.end)) : 0
    // Цвет просвета — цвет карточки, на которой стоит ползунок.
    property color markColor: Theme.surface
    // Показывать ли значение, пока мышь просто над ползунком. Лента с
    // главами показывает под мышью своё — главу и время в этой точке.
    property bool hoverHint: true

    signal valuePreviewed(real value)
    signal valueCommitted(real value)

    property bool _pointerGesture: false
    property real _gestureValue: value
    // Подсказка со значением держится ещё немного после жеста: шаг
    // клавишами длится доли секунды, и без этого значения с клавиатуры
    // не видно вовсе.
    property bool _afterGesture: false

    // Где на ползунке значение и какое значение под точкой — по тому же
    // правилу, по которому Slider сам переводит щелчок в значение: середина
    // ручки ходит от края до края дорожки без половины ручки. Засечка,
    // поставленная иначе, разошлась бы с местом, куда перемотает щелчок.
    function xOfValue(value) {
        var span = control.to - control.from;
        var share = span > 0 ? (value - control.from) / span : 0;
        var travel = control.availableWidth - control.handle.width;
        return control.leftPadding + control.handle.width / 2 + share * travel;
    }

    function valueAtX(x) {
        var travel = control.availableWidth - control.handle.width;
        if (travel <= 0)
            return control.from;
        var share = (x - control.leftPadding - control.handle.width / 2) / travel;
        return control.from + Math.max(0, Math.min(1, share)) * (control.to - control.from);
    }

    Timer {
        id: afterGesture
        interval: 1500
        onTriggered: control._afterGesture = false
    }

    implicitWidth: 200
    implicitHeight: 32
    hoverEnabled: true
    focusPolicy: Qt.StrongFocus

    Accessible.role: Accessible.Slider
    Accessible.name: accessibilityLabel
    Accessible.description: valueText

    // Жест — и мышью, и клавишами: Slider поднимает pressed на нажатой
    // стрелке и опускает на отпускании, так что commit с клавиатуры
    // идёт этим же путём.
    onPressedChanged: {
        if (pressed) {
            _pointerGesture = true;
            _gestureValue = value;
        } else if (_pointerGesture) {
            _pointerGesture = false;
            // Внешняя binding может уже вернуть value к старому значению,
            // поэтому фиксируем последнее значение именно жеста.
            valueCommitted(_gestureValue);
            control._afterGesture = true;
            afterGesture.restart();
        }
    }

    // Slider сам обрабатывает стрелки, Home/End и PageUp/PageDown. Сдвиг
    // без pressed (если сборка Qt не поднимает его на клавишах) фиксируем
    // сразу.
    onMoved: {
        _gestureValue = value;
        valuePreviewed(value);
        if (!pressed) {
            valueCommitted(value);
            control._afterGesture = true;
            afterGesture.restart();
        }
    }

    background: Item {
        x: control.leftPadding
        y: control.topPadding + (control.availableHeight - height) / 2
        implicitWidth: 200
        implicitHeight: Math.max(12, control.trackThickness)
        width: control.availableWidth
        height: implicitHeight

        Rectangle {
            anchors.left: parent.left
            anchors.right: parent.right
            anchors.verticalCenter: parent.verticalCenter
            height: control.trackThickness
            radius: height / 2
            color: control.enabled ? Theme.surfaceAlt
                                   : Theme.alpha(Theme.surfaceAlt, 0.55)
            border.width: Theme.borderWidth
            border.color: Theme.border
        }

        Rectangle {
            visible: control.targetEnd > control.targetStart
            x: parent.width * control.targetStart
            anchors.verticalCenter: parent.verticalCenter
            width: parent.width * Math.max(
                       0,
                       control.targetEnd - control.targetStart)
            height: control.trackThickness
            radius: height / 2
            color: Theme.alpha(Theme.warning, 0.48)
        }

        Repeater {
            model: control.downloadedRanges || []

            delegate: Rectangle {
                required property var modelData

                x: parent.width * Math.max(0, Math.min(1, modelData.start))
                anchors.verticalCenter: parent.verticalCenter
                width: parent.width * Math.max(
                           0,
                           Math.min(1, modelData.end) - Math.max(0, modelData.start))
                height: control.trackThickness
                radius: height / 2
                color: Theme.alpha(Theme.success, 0.72)
            }
        }

        Rectangle {
            anchors.left: parent.left
            anchors.verticalCenter: parent.verticalCenter
            width: parent.width * control.visualPosition
            height: control.trackThickness
            radius: height / 2
            color: control.enabled ? control.accentColor
                                   : Theme.alpha(control.accentColor, 0.38)

            Behavior on color { ColorAnimation { duration: Theme.animFast } }
        }

        // Засечки — поверх дорожки и заливки: просвет режет обе. Ширину
        // задаёт форма засечки, а не набор оформления.
        Repeater {
            model: control.marks

            delegate: Rectangle {
                required property var modelData

                objectName: "sliderMark"
                visible: modelData > control.from && modelData < control.to
                x: control.xOfValue(modelData) - control.leftPadding - width / 2
                anchors.verticalCenter: parent.verticalCenter
                width: 2
                height: control.trackThickness + 2
                color: control.markColor
            }
        }
    }

    handle: Rectangle {
        x: control.leftPadding + control.visualPosition * (control.availableWidth - width)
        y: control.topPadding + (control.availableHeight - height) / 2
        implicitWidth: 18
        implicitHeight: 18
        radius: width / 2
        color: control.enabled
               ? (control.pressed ? control.accentColor : Theme.elevated)
               : Theme.surfaceAlt
        border.width: control.activeFocus ? 3 : 2
        border.color: control.enabled ? control.accentColor : Theme.borderStrong
        scale: control.pressed ? 1.12 : (control.hovered ? 1.06 : 1.0)

        Behavior on scale {
            NumberAnimation { duration: Theme.animFast; easing.type: Easing.OutCubic }
        }
        Behavior on color { ColorAnimation { duration: Theme.animFast } }

        Rectangle {
            anchors.centerIn: parent
            width: parent.width + 8
            height: width
            radius: width / 2
            color: "transparent"
            border.width: Theme.borderWidth * 2
            border.color: Theme.alpha(control.accentColor, 0.32)
            visible: control.activeFocus
            z: -1
        }
    }

    // Подсказка со значением — пока за ползунок взялись, навели на него
    // или только что отпустили. Фокус не в счёт: после щелчка по ленте
    // он остаётся на ползунке, и подсказка со временем висела над лентой,
    // пока не щёлкнешь куда-нибудь ещё.
    ToolTip.visible: (control.pressed || (control.hovered && control.hoverHint)
                      || control._afterGesture)
                     && control.valueText.length > 0
    ToolTip.text: control.valueText
    ToolTip.delay: 250
}
