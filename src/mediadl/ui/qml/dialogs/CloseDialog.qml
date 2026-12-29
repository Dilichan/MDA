import QtQuick
import QtQuick.Controls.Basic
import QtQuick.Layouts

import themes
import "../components"

/*
    Что делать при закрытии окна: свернуть в трей или выйти.
*/
AppDialog {
    id: root

    title: "Закрыть приложение"
    iconName: Icons.app
    preferredWidth: 480

    readonly property int activeTasks: queueController.activeCount

    // Значка в области уведомлений может не быть: упавший Проводник,
    // политика предприятия, сеанс без панели задач. Предлагать спрятать
    // окно туда, откуда его нечем достать, нельзя.
    property bool trayAvailable: true

    ColumnLayout {
        width: parent ? parent.width : 420
        spacing: Theme.spacing

        Text {
            textFormat: Text.PlainText
            Layout.fillWidth: true
            text: root.activeTasks > 0
                  ? "Сейчас выполняется загрузок: " + root.activeTasks +
                    ". При полном закрытии они будут остановлены."
                  : root.trayAvailable
                    ? "Свернуть приложение в системный трей или закрыть полностью?"
                    : "Закрыть приложение?"
            font.family: Theme.fontFamily
            font.pixelSize: Theme.fontBody
            color: Theme.text
            wrapMode: Text.WordWrap
        }

        AppCheckBox {
            id: rememberCheck
            text: "Запомнить выбор"
        }

        ColumnLayout {
            Layout.fillWidth: true
            Layout.topMargin: Theme.spacingSmall
            Layout.bottomMargin: Theme.spacing
            spacing: Theme.spacingSmall

            AppButton {
                Layout.fillWidth: true
                visible: root.trayAvailable
                text: "Свернуть в трей"
                iconName: Icons.chevron
                variant: "primary"
                onClicked: {
                    if (rememberCheck.checked)
                        settingsController.set("general.close_action", "tray");
                    root.close();
                    root.minimizeRequested();
                }
            }
            AppButton {
                Layout.fillWidth: true
                text: "Закрыть приложение"
                iconName: Icons.cancel
                variant: "danger"
                onClicked: {
                    if (rememberCheck.checked)
                        settingsController.set("general.close_action", "exit");
                    root.close();
                    root.quitRequested();
                }
            }
            AppButton {
                Layout.fillWidth: true
                text: "Отмена"
                variant: "danger"
                onClicked: root.close()
            }
        }
    }

    signal minimizeRequested()
    signal quitRequested()
}
