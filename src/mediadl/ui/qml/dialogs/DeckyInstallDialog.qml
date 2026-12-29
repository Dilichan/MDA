import QtQuick
import QtQuick.Controls.Basic
import QtQuick.Layouts

import themes
import "../components"

AppDialog {
    id: root

    readonly property bool installing: appController.deckyPluginState === "installing"
    readonly property bool failed: appController.deckyPluginState === "failed"
    readonly property bool installed: appController.deckyPluginState === "installed"

    title: root.installed ? "Плагин установлен"
          : (appController.deckyPluginIsReinstall ? "Переустановить плагин Decky"
             : (appController.deckyPluginIsUpdate ? "Обновить плагин Decky" : "Установить плагин Decky"))
    iconName: Icons.download
    preferredWidth: 500
    closePolicy: root.installing ? Popup.NoAutoClose : Popup.CloseOnEscape

    onClosed: {
        if (appController.deckyPluginState === "offered")
            appController.laterDeckyPlugin();
    }

    ColumnLayout {
        width: parent ? parent.width : 440
        spacing: Theme.spacing

        Text {
            textFormat: Text.PlainText
            Layout.fillWidth: true
            wrapMode: Text.WordWrap
            text: appController.deckyPluginDetail
            font.family: Theme.fontFamily
            font.pixelSize: Theme.fontBody
            color: root.failed ? Theme.danger : Theme.text
        }

        BusyIndicator {
            Layout.alignment: Qt.AlignHCenter
            running: root.installing
            visible: running
        }

        ColumnLayout {
            Layout.fillWidth: true
            Layout.topMargin: Theme.spacingSmall
            Layout.bottomMargin: Theme.spacing
            spacing: Theme.spacingSmall
            visible: !root.installing

            AppButton {
                Layout.fillWidth: true
                text: root.installed ? "Понятно"
                      : (root.failed ? "Повторить"
                         : (appController.deckyPluginIsReinstall ? "Переустановить"
                            : (appController.deckyPluginIsUpdate ? "Обновить" : "Установить")))
                iconName: root.installed ? Icons.success : Icons.download
                onClicked: {
                    if (root.installed)
                        root.close();
                    else
                        appController.installDeckyPlugin();
                }
            }
            AppButton {
                Layout.fillWidth: true
                visible: !root.installed
                text: root.failed ? "Закрыть" : "Позже"
                variant: "danger"
                onClicked: root.close()
            }
        }
    }
}
