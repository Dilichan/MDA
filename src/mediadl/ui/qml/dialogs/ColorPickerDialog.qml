import QtQuick
import QtQuick.Controls.Basic
import QtQuick.Layouts

import themes
import "../components"

/*
    Выбор акцентного цвета в оформлении приложения.

    Системный диалог не подошёл по двум причинам. Он выглядит чужим — белая
    рамка Windows посреди тёмного окна, — и он же ронял приложение: падение
    приходило из драйвера видеокарты (amdxx64.dll, код c0000005), когда
    экранная пипетка захватывала картинку у окна, которое Qt рисует через
    Direct3D. Свой диалог рисуется той же сценой, что и всё остальное.

    Состояние держится в HSV, а не в готовом цвете. Иначе при уводе яркости
    в ноль теряется тон: из чёрного не следует, каким он был, и вернуть
    ползунок обратно нечем.
*/
AppDialog {
    id: root

    title: "Акцентный цвет"
    iconName: Icons.image
    subtitle: "Тон, насыщенность и яркость — или впишите код цвета"
    preferredWidth: 460

    property real hue: 0
    property real saturation: 1
    property real brightness: 1

    readonly property color chosen: Qt.hsva(hue, saturation, brightness, 1)

    signal picked(color value)

    function show(current) {
        const start = Qt.color(current);
        root.hue = Math.max(0, start.hsvHue);
        root.saturation = start.hsvSaturation;
        root.brightness = start.hsvValue;
        hexField.text = root.chosen.toString();
        open();
    }

    ColumnLayout {
        width: parent ? parent.width : root.preferredWidth
        spacing: Theme.spacing

        // ------------------------------------------ насыщенность и яркость

        Item {
            Layout.fillWidth: true
            Layout.leftMargin: Theme.spacingLarge
            Layout.rightMargin: Theme.spacingLarge
            Layout.preferredHeight: 200

            Rectangle {
                id: field

                function take(x, y) {
                    root.saturation = Math.max(0, Math.min(1, x / width));
                    root.brightness = Math.max(0, Math.min(1, 1 - y / height));
                    hexField.text = root.chosen.toString();
                }

                anchors.fill: parent
                radius: Theme.radiusSmall
                color: Qt.hsva(root.hue, 1, 1, 1)
                clip: true

                // Белый слева направо, чёрный сверху вниз — так устроен
                // квадрат HSV. Это математика цвета, а не оформление.
                Rectangle {
                    anchors.fill: parent
                    gradient: Gradient {
                        orientation: Gradient.Horizontal
                        GradientStop { position: 0.0; color: Qt.rgba(1, 1, 1, 1) }
                        GradientStop { position: 1.0; color: Qt.rgba(1, 1, 1, 0) }
                    }
                }

                Rectangle {
                    anchors.fill: parent
                    gradient: Gradient {
                        GradientStop { position: 0.0; color: Qt.rgba(0, 0, 0, 0) }
                        GradientStop { position: 1.0; color: Qt.rgba(0, 0, 0, 1) }
                    }
                }

                Rectangle {
                    width: Theme.fontLarge
                    height: width
                    radius: width / 2
                    color: Qt.rgba(0, 0, 0, 0)
                    border.width: Theme.borderWidth * 2
                    border.color: Theme.contrastForeground(root.chosen)
                    x: root.saturation * field.width - width / 2
                    y: (1 - root.brightness) * field.height - height / 2
                }

                MouseArea {
                    anchors.fill: parent
                    onPressed: function(mouse) { field.take(mouse.x, mouse.y); }
                    onPositionChanged: function(mouse) { field.take(mouse.x, mouse.y); }
                }
            }
        }

        // ------------------------------------------ тон

        Item {
            Layout.fillWidth: true
            Layout.leftMargin: Theme.spacingLarge
            Layout.rightMargin: Theme.spacingLarge
            Layout.preferredHeight: Theme.controlHeight

            Rectangle {
                id: hueBar

                function take(x) {
                    root.hue = Math.max(0, Math.min(0.999, x / width));
                    hexField.text = root.chosen.toString();
                }

                anchors.verticalCenter: parent.verticalCenter
                width: parent.width
                height: Theme.spacing
                radius: height / 2
                gradient: Gradient {
                    orientation: Gradient.Horizontal
                    GradientStop { position: 0.000; color: Qt.hsva(0.000, 1, 1, 1) }
                    GradientStop { position: 0.167; color: Qt.hsva(0.167, 1, 1, 1) }
                    GradientStop { position: 0.333; color: Qt.hsva(0.333, 1, 1, 1) }
                    GradientStop { position: 0.500; color: Qt.hsva(0.500, 1, 1, 1) }
                    GradientStop { position: 0.667; color: Qt.hsva(0.667, 1, 1, 1) }
                    GradientStop { position: 0.833; color: Qt.hsva(0.833, 1, 1, 1) }
                    GradientStop { position: 1.000; color: Qt.hsva(1.000, 1, 1, 1) }
                }

                Rectangle {
                    width: Theme.fontLarge
                    height: width
                    radius: width / 2
                    x: root.hue * parent.width - width / 2
                    y: (parent.height - height) / 2
                    color: Qt.hsva(root.hue, 1, 1, 1)
                    border.width: Theme.borderWidth * 2
                    border.color: Theme.text
                }

                MouseArea {
                    anchors.fill: parent
                    anchors.topMargin: -Theme.spacingSmall
                    anchors.bottomMargin: -Theme.spacingSmall
                    onPressed: function(mouse) { hueBar.take(mouse.x); }
                    onPositionChanged: function(mouse) { hueBar.take(mouse.x); }
                }
            }
        }

        // ------------------------------------------ образец и код цвета

        RowLayout {
            Layout.fillWidth: true
            Layout.leftMargin: Theme.spacingLarge
            Layout.rightMargin: Theme.spacingLarge
            spacing: Theme.spacing

            Rectangle {
                Layout.preferredWidth: Theme.controlHeightLarge
                Layout.preferredHeight: Theme.controlHeightLarge
                radius: Theme.radiusSmall
                color: root.chosen
                border.width: Theme.borderWidth
                border.color: Theme.border
            }

            AppTextField {
                id: hexField
                Layout.fillWidth: true
                // Подсказка — нынешний акцент: заодно видно, какого вида
                // строку здесь ждут.
                placeholderText: Theme.accent.toString()

                // Код цвета вписывают руками — например тот, что прислал
                // дизайнер. Непонятную строку Qt превращает в чёрный, и
                // молча принять её значило бы стереть выбранное.
                onEditingFinished: {
                    const cleaned = text.trim().toLowerCase();
                    const value = Qt.color(cleaned);
                    const black = Qt.rgba(0, 0, 0, 1);
                    if (!Qt.colorEqual(value, black) || cleaned === black.toString()) {
                        root.hue = Math.max(0, value.hsvHue);
                        root.saturation = value.hsvSaturation;
                        root.brightness = value.hsvValue;
                    }
                    text = root.chosen.toString();
                }
            }
        }

        RowLayout {
            Layout.fillWidth: true
            Layout.margins: Theme.spacingLarge
            spacing: Theme.spacingSmall

            Item { Layout.fillWidth: true }

            AppButton {
                text: "Отмена"
                variant: "danger"
                onClicked: root.close()
            }

            AppButton {
                text: "Выбрать"
                variant: "primary"
                onClicked: {
                    root.picked(root.chosen);
                    root.close();
                }
            }
        }
    }
}
