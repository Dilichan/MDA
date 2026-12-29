import QtQuick
import QtQuick.Controls.Basic
import QtQuick.Layouts

import themes

/*
    Окно плеера поверх окон: звук, прозрачность, сквозные клики и горячие клавиши.

    Блок один на «Плеер» и «Совместный просмотр»: окно у них одно и то же —
    то самое, что рисуется поверх игры, — и настройки у него одни. Пока
    разметка жила только на странице комнаты, «Плеер» отставал: ни
    громкости, ни прозрачности, ни сквозных кликов там не было вовсе.

    `controller` — playerController или watchController. Оба наследуют
    PlaybackController, и все читаемые здесь свойства объявлены в нём.
*/
ColumnLayout {
    id: root

    required property var controller

    spacing: Theme.spacing
    Layout.fillWidth: true

    RowLayout {
        Layout.fillWidth: true
        spacing: Theme.spacingSmall

        Text {
            textFormat: Text.PlainText
            Layout.fillWidth: true
            text: "Окно плеера поверх окон"
            font.family: Theme.fontFamily
            font.pixelSize: Theme.fontBody
            color: Theme.text
        }

    }

    RowLayout {
        Layout.fillWidth: true
        spacing: Theme.spacingSmall

        Text {
            textFormat: Text.PlainText
            Layout.preferredWidth: 96
            text: "Громкость"
            font.family: Theme.fontFamily
            font.pixelSize: Theme.fontSmall
            color: Theme.textMuted
        }

        AppSlider {
            id: volumeSlider
            Layout.fillWidth: true
            from: 0
            to: 100
            stepSize: 1
            value: root.controller.volume
            accessibilityLabel: "Громкость плеера"
            valueText: Math.round(value) + " %"
            onValuePreviewed: function(newValue) {
                root.controller.previewVolume(Math.round(newValue));
            }
            onValueCommitted: function(newValue) {
                root.controller.setVolume(Math.round(newValue));
            }
        }

        Text {
            textFormat: Text.PlainText
            Layout.preferredWidth: 44
            horizontalAlignment: Text.AlignRight
            text: Math.round(volumeSlider.value) + " %"
            font.family: Theme.fontFamily
            font.pixelSize: Theme.fontSmall
            color: Theme.textMuted
        }
    }

    RowLayout {
        Layout.fillWidth: true
        spacing: Theme.spacingSmall

        Text {
            textFormat: Text.PlainText
            Layout.preferredWidth: 96
            text: "Устройство"
            font.family: Theme.fontFamily
            font.pixelSize: Theme.fontSmall
            color: Theme.textMuted
        }

        AppComboBox {
            id: deviceBox
            Layout.fillWidth: true
            model: root.controller.audioDevices
            textRole: "description"
            valueRole: "name"
            // Список приходит от живого mpv, поэтому пересобирается на ходу:
            // индекс восстанавливаем по имени, а не запоминаем числом.
            currentIndex: indexOf(root.controller.audioDevice)
            onActivated: root.controller.setAudioDevice(currentValue)
        }

        Text {
            textFormat: Text.PlainText
            Layout.preferredWidth: 44
        }
    }

    RowLayout {
        Layout.fillWidth: true
        spacing: Theme.spacingSmall

        Text {
            textFormat: Text.PlainText
            Layout.preferredWidth: 96
            text: "Прозрачность"
            font.family: Theme.fontFamily
            font.pixelSize: Theme.fontSmall
            color: Theme.textMuted
        }

        AppSlider {
            id: opacitySlider
            Layout.fillWidth: true
            from: 20
            to: 100
            stepSize: 1
            value: root.controller.opacity * 100
            accessibilityLabel: "Прозрачность окна плеера"
            valueText: Math.round(value) + " %"
            onValuePreviewed: function(newValue) {
                root.controller.previewOpacity(newValue / 100);
            }
            onValueCommitted: function(newValue) {
                root.controller.setOpacity(newValue / 100);
            }
        }

        Text {
            textFormat: Text.PlainText
            Layout.preferredWidth: 44
            horizontalAlignment: Text.AlignRight
            text: Math.round(opacitySlider.value) + " %"
            font.family: Theme.fontFamily
            font.pixelSize: Theme.fontSmall
            color: Theme.textMuted
        }
    }

    // Мышь занята игрой — управление клавишами.
    Flow {
        Layout.fillWidth: true
        spacing: Theme.spacingSmall

        Repeater {
            model: root.controller.hotkeyHints

            delegate: Badge {
                required property string modelData
                text: modelData
                accentColor: Theme.textMuted
            }
        }
    }

    Text {
        textFormat: Text.PlainText
        Layout.fillWidth: true
        wrapMode: Text.WordWrap
        text: root.controller.clickThrough
              ? "Сейчас клики проходят сквозь окно — двигать его нельзя. " +
                "Нажмите «Клики: сквозные» или " + root.controller.clicksHotkey +
                ", чтобы окно поймало мышь."
              : "Окно ловит мышь: тяните за середину — двигается, за край или угол — " +
                "меняет размер, двойной щелчок разворачивает на весь экран, Esc " +
                "возвращает обратно. Громкость меняется ползунком и горячими " +
                "клавишами. Верните сквозной режим перед игрой."
        font.family: Theme.fontFamily
        font.pixelSize: Theme.fontSmall
        color: root.controller.clickThrough ? Theme.textMuted : Theme.accent
    }

    Text {
        textFormat: Text.PlainText
        Layout.fillWidth: true
        wrapMode: Text.WordWrap
        text: "Окно рисуется поверх игр в безрамочном оконном режиме. " +
              "В эксклюзивном полноэкранном его не видно — переключите режим в настройках игры."
        font.family: Theme.fontFamily
        font.pixelSize: Theme.fontSmall
        color: Theme.textMuted
    }
}
