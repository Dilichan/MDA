import QtQuick
import QtQuick.Controls.Basic
import QtQuick.Layouts

import themes
import "../components"

/*
    Настройки уже поставленного сервера: размер комнаты.

    Размер задавали при установке, а место на машине кончается позже —
    переставлять ради одного числа весь сервер незачем. Здесь правится
    строка в файле службы, и служба перезапускается: секунды вместо минут.

    Сколько на машине свободно, видно прямо здесь: выставлять предел, не
    зная свободного места, — гадание. Пароль спрашивается заново,
    приложение его не хранит.
*/
AppDialog {
    id: root

    property var installer
    property var controller

    property string serverId: ""
    property string spaceText: ""

    title: "Настройки сервера"
    iconName: Icons.settings
    subtitle: "Размер комнаты — потолок на один ролик"
    preferredWidth: 560
    closePolicy: root.installer && root.installer.busy ? Popup.NoAutoClose : Popup.CloseOnEscape

    function show(id, host, currentMb, space) {
        if (root.installer && root.installer.busy)
            return false;
        root.serverId = id;
        root.spaceText = space;
        credentials.reset(host);
        // Нынешний предел, а не наш любимый: человек пришёл менять своё
        // число и должен увидеть, от чего отталкивается.
        roomSize.text = currentMb >= 0 ? String(currentMb) : "";
        log.clear();
        open();
        credentials.passwordField.forceActiveFocus();
    }

    Connections {
        target: root.installer
        enabled: root.installer !== undefined

        function onConfigured(roomBytes) {
            credentials.clearPassword();
            root.controller.serverConfigured(root.serverId, roomBytes);
            root.close();
        }
    }

    ColumnLayout {
        width: parent ? parent.width : root.preferredWidth
        spacing: Theme.spacing

        Text {
            textFormat: Text.PlainText
            Layout.fillWidth: true
            Layout.leftMargin: Theme.spacingLarge
            Layout.rightMargin: Theme.spacingLarge
            wrapMode: Text.WordWrap
            visible: root.spaceText.length > 0
            text: "На сервере " + root.spaceText + "."
            font.family: Theme.fontFamily
            font.pixelSize: Theme.fontSmall
            color: Theme.text
        }

        GridLayout {
            Layout.fillWidth: true
            Layout.leftMargin: Theme.spacingLarge
            Layout.rightMargin: Theme.spacingLarge
            columns: 2
            columnSpacing: Theme.spacing
            rowSpacing: Theme.spacingSmall

            Text {
                textFormat: Text.PlainText
                text: "Размер комнаты"
                font.family: Theme.fontFamily
                font.pixelSize: Theme.fontSmall
                color: Theme.textMuted
            }

            // Мегабайты на один ролик. Ноль и пустое поле — одно и то же:
            // без ограничения, потолок считает сам сервер по свободному
            // месту.
            AppTextField {
                id: roomSize
                Layout.fillWidth: true
                placeholderText: "0 — без ограничения, иначе от 1024"
                enabled: !root.installer.busy
                validator: IntValidator { bottom: 0; top: 1000000 }
            }
        }

        SshCredentialsForm {
            id: credentials
            Layout.fillWidth: true
            Layout.leftMargin: Theme.spacingLarge
            Layout.rightMargin: Theme.spacingLarge
            installer: root.installer
        }

        Text {
            textFormat: Text.PlainText
            Layout.fillWidth: true
            Layout.leftMargin: Theme.spacingLarge
            Layout.rightMargin: Theme.spacingLarge
            wrapMode: Text.WordWrap
            text: "Под этот размер ролик и пережимается перед отправкой в " +
                  "комнату. Сервер перезапустится — те, кто смотрит прямо " +
                  "сейчас, потеряют связь на несколько секунд."
            font.family: Theme.fontFamily
            font.pixelSize: Theme.fontSmall
            color: Theme.textMuted
        }

        // Ход настройки: полоса, текущий шаг и весь вывод.
        ProgressLog {
            id: log
            Layout.fillWidth: true
            Layout.leftMargin: Theme.spacingLarge
            Layout.rightMargin: Theme.spacingLarge
            busy: root.installer.busy
            // Ход работы и отказ журнал слушает сам: одинаковы они у всех
            // трёх окон, а пароль после отказа стирается в одном месте.
            installer: root.installer
            secretField: credentials.passwordField
        }

        RowLayout {
            Layout.fillWidth: true
            Layout.margins: Theme.spacingLarge
            spacing: Theme.spacingSmall

            Item { Layout.fillWidth: true }

            AppButton {
                text: "Отмена"
                variant: "danger"
                enabled: !root.installer.busy
                onClicked: root.close()
            }

            AppButton {
                text: root.installer.busy ? "Меняю…" : "Применить"
                variant: "primary"
                enabled: !root.installer.busy && credentials.address.trim().length > 0
                         && credentials.password.length > 0
                onClicked: {
                    log.clear();
                    root.installer.configure(
                        credentials.address, credentials.user, credentials.password,
                        root.installer.defaultSshPort,
                        parseInt(roomSize.text) || 0
                    );
                }
            }
        }
    }
}
