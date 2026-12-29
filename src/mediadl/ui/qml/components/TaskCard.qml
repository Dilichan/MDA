import QtQuick
import QtQuick.Controls.Basic
import QtQuick.Layouts
import themes

/*
    Карточка задачи очереди: превью, название, этап, прогресс, скорость,
    оставшееся время и действия.
*/
Card {
    id: root

    property var task: ({})
    property bool compact: false

    readonly property string status: task.status !== undefined ? task.status : "queued"
    readonly property bool active: task.isActive === true
    readonly property bool failed: task.isFailed === true
    readonly property bool completed: task.isCompleted === true

    implicitHeight: layout.implicitHeight + Theme.spacing * 2
    elevated: !compact

    RowLayout {
        id: layout
        anchors.fill: parent
        anchors.margins: Theme.spacing
        spacing: Theme.spacing

        Thumbnail {
            Layout.alignment: Qt.AlignVCenter
            Layout.preferredWidth: root.compact ? 56 : 76
            Layout.preferredHeight: root.compact ? 40 : 54
            source: root.task.thumbnail || ""
            radius: Theme.radiusSmall
        }

        ColumnLayout {
            Layout.fillWidth: true
            spacing: Theme.spacingTiny

            RowLayout {
                Layout.fillWidth: true
                spacing: Theme.spacingSmall

                Text {
                    textFormat: Text.PlainText
                    Layout.fillWidth: true
                    text: root.task.title || ""
                    font.family: Theme.fontFamily
                    font.pixelSize: Theme.fontBody
                    font.weight: Theme.weightMedium
                    color: Theme.text
                    elide: Text.ElideRight
                }

                Badge {
                    visible: !root.active
                    text: root.task.statusLabel || ""
                    accentColor: Theme.statusColor(root.status)
                    iconName: root.completed ? Icons.success : (root.failed ? Icons.error : "")
                }
            }

            RowLayout {
                Layout.fillWidth: true
                spacing: Theme.spacingSmall

                Text {
                    textFormat: Text.PlainText
                    text: root.task.platform || ""
                    font.family: Theme.fontFamily
                    font.pixelSize: Theme.fontTiny
                    color: Theme.textFaint
                }
                Text {
                    textFormat: Text.PlainText
                    visible: (root.task.qualityText || "").length > 0
                    text: "·  " + (root.task.qualityText || "")
                    font.family: Theme.fontFamily
                    font.pixelSize: Theme.fontTiny
                    color: Theme.textFaint
                    elide: Text.ElideRight
                    Layout.maximumWidth: 240
                }
                Text {
                    textFormat: Text.PlainText
                    visible: (root.task.modeLabel || "").length > 0 && !root.compact
                    text: "·  " + (root.task.modeLabel || "")
                    font.family: Theme.fontFamily
                    font.pixelSize: Theme.fontTiny
                    color: Theme.textFaint
                }
                Item { Layout.fillWidth: true }
            }

            // Прогресс
            ColumnLayout {
                Layout.fillWidth: true
                Layout.topMargin: Theme.spacingTiny / 2
                visible: root.task.showsProgress === true
                spacing: Theme.spacingTiny / 2

                ProgressLine {
                    Layout.fillWidth: true
                    value: (root.task.progress || 0) / 100
                    indeterminate: root.active && (root.task.progress || 0) <= 0
                    barColor: Theme.statusColor(root.status)
                }

                RowLayout {
                    Layout.fillWidth: true
                    spacing: Theme.spacingSmall

                    Text {
                        textFormat: Text.PlainText
                        text: root.task.stageLabel || ""
                        font.family: Theme.fontFamily
                        font.pixelSize: Theme.fontTiny
                        color: root.active ? Theme.accent : Theme.textMuted
                    }

                    Text {
                        textFormat: Text.PlainText
                        visible: root.active
                        text: Math.round(root.task.progress || 0) + " %"
                        font.family: Theme.fontFamily
                        font.pixelSize: Theme.fontTiny
                        font.weight: Theme.weightBold
                        color: Theme.text
                    }

                    Item { Layout.fillWidth: true }

                    Text {
                        textFormat: Text.PlainText
                        visible: root.active && (root.task.speedText || "").length > 0
                        text: root.task.speedText || ""
                        font.family: Theme.fontFamily
                        font.pixelSize: Theme.fontTiny
                        color: Theme.textMuted
                    }

                    Text {
                        textFormat: Text.PlainText
                        visible: root.active && (root.task.etaText || "").length > 0
                        text: "· осталось " + (root.task.etaText || "")
                        font.family: Theme.fontFamily
                        font.pixelSize: Theme.fontTiny
                        color: Theme.textMuted
                    }

                    Text {
                        textFormat: Text.PlainText
                        visible: (root.task.sizeText || "").length > 0 && !root.compact
                        text: root.task.sizeText || ""
                        font.family: Theme.fontFamily
                        font.pixelSize: Theme.fontTiny
                        color: Theme.textFaint
                    }
                }
            }

            // Ошибка
            RowLayout {
                Layout.fillWidth: true
                visible: root.failed && (root.task.error || "").length > 0
                spacing: Theme.spacingSmall

                AppIcon {
                    name: Icons.error
                    size: Theme.fontSmall
                    color: Theme.danger
                }
                Text {
                    textFormat: Text.PlainText
                    Layout.fillWidth: true
                    text: root.task.error || ""
                    font.family: Theme.fontFamily
                    font.pixelSize: Theme.fontTiny
                    color: Theme.danger
                    elide: Text.ElideRight
                }
                AppButton {
                    visible: (root.task.errorDetails || "").length > 0
                    text: "Подробнее"
                    variant: "ghost"
                    compact: true
                    onClicked: root.detailsRequested()
                }
            }

            // Готовый файл
            RowLayout {
                Layout.fillWidth: true
                visible: root.completed && (root.task.outputPath || "").length > 0
                spacing: Theme.spacingSmall

                Text {
                    textFormat: Text.PlainText
                    Layout.fillWidth: true
                    text: root.task.outputPath || ""
                    font.family: Theme.fontFamily
                    font.pixelSize: Theme.fontTiny
                    color: Theme.textFaint
                    elide: Text.ElideMiddle
                }
            }
        }

        // Действия
        RowLayout {
            Layout.alignment: Qt.AlignVCenter
            spacing: Theme.spacingTiny / 2

            IconButton {
                visible: root.completed
                iconName: Icons.play
                size: 30
                tooltip: "Открыть файл"
                onClicked: appController.openPath(root.task.outputPath || "")
            }
            IconButton {
                visible: root.completed
                iconName: Icons.folder
                size: 30
                tooltip: "Показать в папке"
                onClicked: appController.revealInExplorer(root.task.outputPath || "")
            }
            IconButton {
                visible: root.task.canRetry === true
                iconName: Icons.retry
                size: 30
                tooltip: "Повторить"
                onClicked: queueController.retry(root.task.id)
            }
            IconButton {
                visible: root.task.canResume === true
                iconName: Icons.play
                size: 30
                tooltip: "Продолжить"
                onClicked: queueController.resumeTask(root.task.id)
            }
            IconButton {
                visible: root.task.isQueued === true
                iconName: Icons.pause
                size: 30
                tooltip: "Приостановить"
                onClicked: queueController.pauseTask(root.task.id)
            }
            IconButton {
                visible: root.active
                iconName: Icons.stop
                size: 30
                tooltip: "Отменить"
                danger: true
                onClicked: queueController.cancel(root.task.id)
            }
            IconButton {
                iconName: Icons.copy
                size: 30
                tooltip: "Скопировать ссылку"
                visible: !root.compact
                onClicked: queueController.copyUrl(root.task.id)
            }
            IconButton {
                visible: root.task.canRemove === true
                iconName: Icons.remove
                size: 30
                tooltip: "Убрать из списка"
                danger: true
                onClicked: queueController.remove(root.task.id)
            }
        }
    }

    signal detailsRequested()
}
