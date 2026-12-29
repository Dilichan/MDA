import QtQuick
import QtQuick.Controls.Basic
import QtQuick.Layouts

import themes

/*
    Сегментированная квота текущей комнаты.

    Каждый ролик получает свой цвет на стороне контроллера. Цвет закреплён
    за файлом между опросами, поэтому полоса не мигает раз в тридцать секунд.
    Чужие комнаты сервер сюда вообще не отдаёт.
*/
Item {
    id: root

    property var storage: ({})
    readonly property var entries: storage && storage.items ? storage.items : []

    implicitWidth: 400
    implicitHeight: content.implicitHeight
    visible: storage && storage.known === true

    ColumnLayout {
        id: content
        anchors.left: parent.left
        anchors.right: parent.right
        spacing: Theme.spacingSmall

        // Тонкий вложенный трек выглядит легче обычной полосы с
        // рамкой. Внешний слой даёт контраст и в светлой, и в тёмной теме.
        Rectangle {
            id: meterFrame
            Layout.fillWidth: true
            Layout.preferredHeight: Theme.spacingSmall + Theme.borderWidth * 2
            radius: Theme.radiusPill
            color: Theme.alpha(Theme.borderStrong, Theme.dark ? 0.30 : 0.18)

            Rectangle {
                id: bar
                objectName: "storageBar"
                anchors.fill: parent
                anchors.margins: Theme.borderWidth
                radius: Theme.radiusPill
                clip: true
                color: Theme.alpha(Theme.success, Theme.dark ? 0.34 : 0.24)

                Repeater {
                    model: root.entries

                    Rectangle {
                        id: segment
                        required property var modelData
                        required property int index

                        x: Math.floor(bar.width * Number(modelData.start || 0))
                        width: Math.max(Theme.borderWidth * 2, Math.ceil(
                            bar.width * Number(modelData.share || 0)))
                        height: bar.height
                        color: modelData.color || Theme.textFaint
                        opacity: segmentMouse.containsMouse ? 1.0 : 0.90

                        Behavior on opacity {
                            NumberAnimation { duration: Theme.animFast }
                        }

                        // Сегменты не сливаются, даже если случайные цвета близки.
                        Rectangle {
                            visible: segment.index > 0
                            anchors.left: parent.left
                            width: Theme.borderWidth
                            height: parent.height
                            color: Theme.alpha(Theme.surface, 0.72)
                        }

                        MouseArea {
                            id: segmentMouse
                            anchors.fill: parent
                            hoverEnabled: true
                            ToolTip.visible: containsMouse
                            ToolTip.delay: 250
                            ToolTip.text: String(segment.modelData.title || "Ролик")
                                          + " · "
                                          + String(segment.modelData.sizeText || "")
                        }
                    }
                }
            }
        }

        ColumnLayout {
            Layout.fillWidth: true
            spacing: Theme.spacingTiny

            // Каждая доля остаётся видимой. При узком окне подписи переходят
            // на следующие строки вместе с высотой карточки.
            Flow {
                id: legendFlow
                objectName: "storageLegend"
                Layout.fillWidth: true
                Layout.preferredHeight: Math.max(legendFlow.childrenRect.height,
                                                Theme.spacingSmall)
                spacing: Theme.spacing

                Repeater {
                    model: root.entries

                    Row {
                        required property var modelData
                        spacing: Theme.spacingTiny

                        Rectangle {
                            anchors.verticalCenter: parent.verticalCenter
                            width: Theme.spacingSmall
                            height: Theme.spacingSmall
                            radius: height / 2
                            color: modelData.color || Theme.textFaint
                        }

                        Text {
                            anchors.verticalCenter: parent.verticalCenter
                            width: Math.min(implicitWidth, Math.max(0,
                                legendFlow.width - Theme.spacingSmall - Theme.spacingTiny))
                            textFormat: Text.PlainText
                            text: String(modelData.title || "Ролик")
                                  + (modelData.uploading ? " · загрузка" : "")
                                  + " · " + String(modelData.sizeText || "")
                            wrapMode: Text.WrapAnywhere
                            font.family: Theme.fontFamily
                            font.pixelSize: Theme.fontTiny
                            color: Theme.textMuted
                        }
                    }
                }

                Row {
                    spacing: Theme.spacingTiny

                    Rectangle {
                        anchors.verticalCenter: parent.verticalCenter
                        width: Theme.spacingSmall
                        height: Theme.spacingSmall
                        radius: height / 2
                        color: Theme.success
                    }

                    Text {
                        anchors.verticalCenter: parent.verticalCenter
                        width: Math.min(implicitWidth, Math.max(0,
                            legendFlow.width - Theme.spacingSmall - Theme.spacingTiny))
                        textFormat: Text.PlainText
                        text: String(root.storage.freeText || "")
                        wrapMode: Text.WrapAnywhere
                        font.family: Theme.fontFamily
                        font.pixelSize: Theme.fontTiny
                        color: Theme.textMuted
                    }
                }
            }

            Text {
                objectName: "storageTotal"
                Layout.alignment: Qt.AlignRight
                visible: text.length > 0
                textFormat: Text.PlainText
                text: String(root.storage.totalText || "")
                font.family: Theme.fontFamily
                font.pixelSize: Theme.fontTiny
                font.weight: Theme.weightMedium
                color: Theme.textMuted
            }
        }
    }
}
