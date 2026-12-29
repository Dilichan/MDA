import QtQuick
import QtQuick.Controls.Basic
import QtQuick.Layouts

import themes
import "../src/mediadl/ui/qml/components"

/*
    Витрина набора оформления: настоящие компоненты приложения, собранные
    на одном экране. Часть проверок, а не приложения — в сборку не идёт.

    Здесь должно быть видно всё, что задаёт набор: обе стороны темы,
    палитра состояний, шрифты, все иконки, элементы управления и пустой
    экран с иллюстрацией.
*/
ApplicationWindow {
    id: window

    width: 1080
    height: 760
    visible: true
    title: "Набор оформления: " + checkPack
    color: Theme.background

    ScrollView {
        id: scroll
        anchors.fill: parent
        contentWidth: availableWidth
        clip: true

        ColumnLayout {
            width: scroll.availableWidth
            spacing: Theme.spacingLarge

            // ---------------------------------------------------- шапка
            RowLayout {
                Layout.fillWidth: true
                Layout.margins: Theme.spacingHuge
                Layout.bottomMargin: 0
                spacing: Theme.spacing

                ColumnLayout {
                    Layout.fillWidth: true
                    spacing: 2
                    Text {
                        text: "Набор «" + checkPack + "»"
                        font.family: Theme.displayFamily
                        font.pixelSize: Theme.fontDisplay
                        font.weight: Font.DemiBold
                        color: Theme.text
                    }
                    Text {
                        text: Theme.dark ? "тёмная сторона" : "светлая сторона"
                        font.family: Theme.fontFamily
                        font.pixelSize: Theme.fontBody
                        color: Theme.textMuted
                    }
                }

                AppButton {
                    text: Theme.dark ? "Показать светлую" : "Показать тёмную"
                    iconName: Theme.dark ? Icons.light : Icons.darkMode
                    variant: "secondary"
                    onClicked: Theme.dark = !Theme.dark
                }
            }

            // ---------------------------------------------------- палитра
            SettingsSection {
                Layout.fillWidth: true
                Layout.leftMargin: Theme.spacingHuge
                Layout.rightMargin: Theme.spacingHuge
                title: "Палитра"
                iconName: Icons.image

                Flow {
                    width: parent.width
                    spacing: Theme.spacingSmall

                    Repeater {
                        model: [
                            { name: "background", value: Theme.background },
                            { name: "surface", value: Theme.surface },
                            { name: "surfaceAlt", value: Theme.surfaceAlt },
                            { name: "elevated", value: Theme.elevated },
                            { name: "border", value: Theme.border },
                            { name: "text", value: Theme.text },
                            { name: "textMuted", value: Theme.textMuted },
                            { name: "textFaint", value: Theme.textFaint },
                            { name: "accent", value: Theme.accent },
                            { name: "success", value: Theme.success },
                            { name: "warning", value: Theme.warning },
                            { name: "danger", value: Theme.danger },
                            { name: "info", value: Theme.info }
                        ]

                        Rectangle {
                            required property var modelData
                            width: 108
                            height: 62
                            radius: Theme.radiusSmall
                            color: modelData.value
                            border.width: 1
                            border.color: Theme.border

                            Text {
                                anchors.centerIn: parent
                                width: parent.width - 8
                                horizontalAlignment: Text.AlignHCenter
                                text: modelData.name + "\n" + modelData.value
                                font.family: Theme.fontFamily
                                font.pixelSize: Theme.fontTiny
                                color: Theme.dark ? "#FFFFFF" : "#000000"
                                style: Text.Outline
                                styleColor: Theme.dark ? "#000000" : "#FFFFFF"
                            }
                        }
                    }
                }
            }

            // ---------------------------------------------------- типографика
            SettingsSection {
                Layout.fillWidth: true
                Layout.leftMargin: Theme.spacingHuge
                Layout.rightMargin: Theme.spacingHuge
                title: "Типографика — " + Theme.fontFamily
                iconName: Icons.edit

                ColumnLayout {
                    width: parent.width
                    spacing: Theme.spacingTiny

                    Repeater {
                        model: [
                            { name: "display", size: Theme.fontDisplay },
                            { name: "title", size: Theme.fontTitle },
                            { name: "large", size: Theme.fontLarge },
                            { name: "medium", size: Theme.fontMedium },
                            { name: "body", size: Theme.fontBody },
                            { name: "small", size: Theme.fontSmall },
                            { name: "tiny", size: Theme.fontTiny }
                        ]

                        Text {
                            required property var modelData
                            text: modelData.name + " · " + modelData.size + " — Съешь ещё этих мягких булок 0123"
                            font.family: Theme.fontFamily
                            font.pixelSize: modelData.size
                            color: Theme.text
                        }
                    }
                }
            }

            // ---------------------------------------------------- управление
            SettingsSection {
                Layout.fillWidth: true
                Layout.leftMargin: Theme.spacingHuge
                Layout.rightMargin: Theme.spacingHuge
                title: "Элементы управления"
                iconName: Icons.settings

                ColumnLayout {
                    width: parent.width
                    spacing: Theme.spacing

                    Flow {
                        width: parent.width
                        spacing: Theme.spacingSmall

                        AppButton { text: "Основная"; iconName: Icons.download }
                        AppButton { text: "Вторая"; variant: "secondary"; iconName: Icons.folder }
                        AppButton { text: "Тихая"; variant: "ghost"; iconName: Icons.settings }
                        AppButton { text: "Опасная"; variant: "danger"; iconName: Icons.remove }
                        AppButton { text: "Выключена"; enabled: false }
                        IconButton { iconName: Icons.play; tooltip: "Играть" }
                        IconButton { iconName: Icons.pause; tooltip: "Пауза" }
                        IconButton { iconName: Icons.remove; danger: true; tooltip: "Убрать" }
                    }

                    Flow {
                        width: parent.width
                        spacing: Theme.spacingSmall

                        Badge { text: "готово"; iconName: Icons.success; accentColor: Theme.success }
                        Badge { text: "идёт"; accentColor: Theme.accent; filled: true }
                        Badge { text: "внимание"; iconName: Icons.warning; accentColor: Theme.warning }
                        Badge { text: "ошибка"; iconName: Icons.error; accentColor: Theme.danger }
                    }

                    RowLayout {
                        width: parent.width
                        spacing: Theme.spacing

                        AppTextField {
                            Layout.preferredWidth: 320
                            iconName: Icons.link
                            placeholderText: "Вставьте ссылку"
                        }
                        AppComboBox {
                            Layout.preferredWidth: 220
                            model: Theme.accentPresets
                            textRole: "label"
                            valueRole: "value"
                        }
                        AppCheckBox { text: "Галочка"; checked: true }
                        AppSwitch { checked: true }
                    }

                    ProgressLine {
                        Layout.fillWidth: true
                        value: 0.62
                    }
                }
            }

            // ---------------------------------------------------- иконки
            SettingsSection {
                Layout.fillWidth: true
                Layout.leftMargin: Theme.spacingHuge
                Layout.rightMargin: Theme.spacingHuge
                title: "Иконки — " + Icons.family
                iconName: Icons.app

                Flow {
                    width: parent.width
                    spacing: Theme.spacingSmall

                    Repeater {
                        model: Object.keys(Icons.glyphs)

                        Rectangle {
                            required property string modelData
                            width: 96
                            height: 68
                            radius: Theme.radiusSmall
                            color: Theme.surfaceAlt

                            ColumnLayout {
                                anchors.centerIn: parent
                                spacing: 2

                                AppIcon {
                                    Layout.alignment: Qt.AlignHCenter
                                    name: modelData
                                    size: 22
                                    color: Theme.text
                                }
                                Text {
                                    Layout.alignment: Qt.AlignHCenter
                                    text: modelData
                                    font.family: Theme.fontFamily
                                    font.pixelSize: Theme.fontTiny
                                    color: Icons.source(modelData) !== "" ? Theme.accent : Theme.textFaint
                                }
                            }
                        }
                    }
                }
            }

            // ---------------------------------------------------- пустой экран
            SettingsSection {
                Layout.fillWidth: true
                Layout.leftMargin: Theme.spacingHuge
                Layout.rightMargin: Theme.spacingHuge
                Layout.bottomMargin: Theme.spacingHuge
                title: "Пустой экран"
                iconName: Icons.queue

                EmptyState {
                    width: parent.width
                    iconName: Icons.queue
                    illustration: "empty-queue"
                    title: "Очередь пуста"
                    description: "Вставьте ссылку на главной — задача появится здесь."
                    actionText: "На главную"
                }
            }
        }
    }
}
