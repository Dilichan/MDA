import QtQuick
import QtQuick.Controls.Basic
import QtQuick.Layouts

import themes
import "../components"

/*
    Экран очереди загрузок с виртуализированным списком задач.
*/
PageShell {
    id: page

    title: "Очередь"
    subtitle: {
        if (queueController.totalCount === 0)
            return "Очередь пуста";
        let text = "Активных: " + queueController.activeCount +
                   " · выполняется: " + queueController.runningCount;
        if (queueController.totalSpeedText.length > 0)
            text += " · общая скорость: " + queueController.totalSpeedText;
        return text;
    }

    actions: [
        AppButton {
            text: queueController.paused ? "Продолжить" : "Пауза"
            iconName: queueController.paused ? Icons.play : Icons.pause
            variant: queueController.paused ? "primary" : "secondary"
            compact: true
            visible: queueController.totalCount > 0
            onClicked: queueController.togglePauseAll()
        },

        AppButton {
            text: "Очистить завершённые"
            iconName: Icons.clear
            variant: "ghost"
            compact: true
            visible: queueController.hasFinished
            onClicked: queueController.clearFinished()
        }
    ]

    DownloadTabs {}

    // Уведомление о паузе
    Rectangle {
        Layout.fillWidth: true
        Layout.preferredHeight: 40
        visible: queueController.paused && queueController.totalCount > 0
        radius: Theme.radius
        color: Theme.warningSoft
        border.width: Theme.borderWidth
        border.color: Theme.alpha(Theme.warning, 0.35)

        RowLayout {
            anchors.fill: parent
            anchors.leftMargin: Theme.spacing
            anchors.rightMargin: Theme.spacing
            spacing: Theme.spacingSmall

            AppIcon {
                name: Icons.pause
                size: Theme.fontBody
                color: Theme.warning
            }
            Text {
                textFormat: Text.PlainText
                Layout.fillWidth: true
                text: "Очередь приостановлена — новые задачи не запускаются"
                font.family: Theme.fontFamily
                font.pixelSize: Theme.fontSmall
                color: Theme.text
            }
            AppButton {
                text: "Продолжить"
                variant: "subtle"
                compact: true
                onClicked: queueController.togglePauseAll()
            }
        }
    }

    ListView {
        id: taskList
        Layout.fillWidth: true
        Layout.fillHeight: true
        // По totalCount, а не по model.count(): модель отдана в QML как
        // constant, а count() — обычный метод. Привязка на нём считается
        // один раз, на пустой очереди, и список не появляется никогда.
        visible: queueController.totalCount > 0
        model: queueController.model
        spacing: Theme.spacingSmall
        clip: true
        cacheBuffer: 400
        boundsBehavior: Flickable.StopAtBounds
        ScrollBar.vertical: AppScrollBar {}

        // Плавное добавление и удаление задач.
        add: Transition {
            ParallelAnimation {
                NumberAnimation { property: "opacity"; from: 0; to: 1; duration: Theme.animNormal }
                NumberAnimation { property: "x"; from: 30; to: 0; duration: Theme.animSlow; easing.type: Easing.OutCubic }
            }
        }
        remove: Transition {
            ParallelAnimation {
                NumberAnimation { property: "opacity"; to: 0; duration: Theme.animFast }
                NumberAnimation { property: "x"; to: 40; duration: Theme.animNormal }
            }
        }
        displaced: Transition {
            NumberAnimation { properties: "x,y"; duration: Theme.animNormal; easing.type: Easing.OutCubic }
        }

        delegate: TaskCard {
            required property int index
            // Данные строки берутся у делегата, а не вызовом get(index):
            // вызов не создаёт зависимости, и карточка навсегда остаётся
            // такой, какой была при создании — с нулевым прогрессом и
            // статусом «в очереди», пока файл качается.
            required property var model
            width: taskList.width
            task: model
            onDetailsRequested: {
                const item = queueController.model.get(index);
                if (item) errorDetailsDialog.show(item);
            }
        }

        Keys.onDeletePressed: {
            if (currentIndex >= 0) {
                const item = queueController.model.get(currentIndex);
                if (item) queueController.remove(item.id);
            }
        }

        Keys.onSpacePressed: {
            if (currentIndex >= 0) {
                const item = queueController.model.get(currentIndex);
                if (item) queueController.toggleTask(item.id);
            }
        }
    }

    EmptyState {
        Layout.fillWidth: true
        Layout.fillHeight: true
        illustration: "empty-queue"
        visible: queueController.totalCount === 0
        iconName: Icons.queue
        title: "Очередь пуста"
        description: "Добавьте ссылку на главном экране — задача появится здесь с прогрессом, скоростью и оставшимся временем."
        actionText: "Перейти на главную"
        onActionTriggered: appController.navigateTo("download")
    }

    // Подробности ошибки конкретной задачи.
    AppDialog {
        id: errorDetailsDialog

        property string detailsText: ""

        title: "Технические сведения"
        iconName: Icons.error
        iconColor: Theme.danger
        subtitle: "Cookies, токены и приватные заголовки скрыты"
        preferredWidth: 640
        standardButtons: Dialog.Close

        function show(item) {
            detailsText = item.errorDetails || item.error || "Нет дополнительных сведений";
            open();
        }

        ColumnLayout {
            width: parent ? parent.width : 560
            spacing: Theme.spacing

            Rectangle {
                Layout.fillWidth: true
                Layout.preferredHeight: 260
                radius: Theme.radiusSmall
                color: Theme.surfaceAlt
                border.width: Theme.borderWidth
                border.color: Theme.border

                ScrollView {
                    anchors.fill: parent
                    anchors.margins: Theme.spacingSmall
                    clip: true

                    TextArea {
                        textFormat: TextEdit.PlainText
                        text: errorDetailsDialog.detailsText
                        readOnly: true
                        wrapMode: TextArea.Wrap
                        selectByMouse: true
                        font.family: Theme.monoFamily
                        font.pixelSize: Theme.fontSmall
                        color: Theme.textMuted
                        background: null
                    }
                }
            }

            AppButton {
                Layout.alignment: Qt.AlignRight
                Layout.bottomMargin: Theme.spacing
                text: "Скопировать"
                variant: "secondary"
                iconName: Icons.copy
                onClicked: clipboardController.setText(errorDetailsDialog.detailsText)
            }
        }
    }
}
