import QtQuick
import QtQuick.Controls.Basic
import QtQuick.Layouts

import themes
import "../components"

/*
    Снятие своего сервера с VPS.

    Убирается всё, что ставило приложение: служба, каталог, сертификат,
    пользователь и открытый порт. Сертификат уходит вместе с остальным,
    поэтому розданные друзьям ссылки после снятия перестают работать —
    об этом человеку сказано прямо, до нажатия.

    Пароль спрашивается заново: приложение его не хранит.
*/
AppDialog {
    id: root

    property var installer
    property var controller

    property string serverId: ""
    property string serverName: ""

    title: "Снять сервер с VPS"
    iconName: Icons.remove
    subtitle: "Приложение уберёт с машины всё, что ставило само"
    preferredWidth: 560
    closePolicy: root.installer && root.installer.busy ? Popup.NoAutoClose : Popup.CloseOnEscape

    function show(id, host, name) {
        if (root.installer && root.installer.busy)
            return false;
        root.serverId = id;
        root.serverName = name;
        credentials.reset(host);
        log.clear();
        open();
        credentials.passwordField.forceActiveFocus();
    }

    Connections {
        target: root.installer
        enabled: root.installer !== undefined

        function onRemoved() {
            credentials.clearPassword();
            root.controller.forgetInstalled(root.serverId);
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
            text: "С машины уйдут служба, файлы, временные видео и сертификат. " +
                  "Ссылка на этот сервер после снятия работать перестанет: новая " +
                  "установка выпишет новый сертификат и новую ссылку."
            font.family: Theme.fontFamily
            font.pixelSize: Theme.fontSmall
            color: Theme.textMuted
        }

        Text {
            textFormat: Text.PlainText
            Layout.fillWidth: true
            Layout.leftMargin: Theme.spacingLarge
            Layout.rightMargin: Theme.spacingLarge
            wrapMode: Text.WordWrap
            text: "Машины больше нет или пароль к ней не подходит — уберите " +
                  "сервер только из списка. Приложение к ней не пойдёт, и всё, " +
                  "что на ней есть, останется как есть."
            font.family: Theme.fontFamily
            font.pixelSize: Theme.fontSmall
            color: Theme.textFaint
        }

        SshCredentialsForm {
            id: credentials
            Layout.fillWidth: true
            Layout.leftMargin: Theme.spacingLarge
            Layout.rightMargin: Theme.spacingLarge
            installer: root.installer
        }

        // Ход снятия: полоса, текущий шаг и весь вывод.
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

            // Выход для того, у кого машины уже нет. Не требует SSH-пароля:
            // удаляется только локальная запись, служба на VPS не трогается.
            AppButton {
                text: "Убрать из приложения"
                iconName: Icons.remove
                variant: "secondary"
                enabled: !root.installer.busy
                onClicked: {
                    root.controller.disconnectFrom(root.serverId);
                    root.controller.forgetServer(root.serverId);
                    root.close();
                }
            }

            Item { Layout.fillWidth: true }

            AppButton {
                text: "Отмена"
                variant: "danger"
                enabled: !root.installer.busy
                onClicked: root.close()
            }

            AppButton {
                text: root.installer.busy ? "Снимаю…" : "Снять"
                variant: "danger"
                enabled: !root.installer.busy && credentials.address.trim().length > 0
                         && credentials.password.length > 0
                onClicked: {
                    log.clear();
                    // Сначала отходим от сервера: снимать его из-под
                    // живого соединения значит получить «нет связи»
                    // ровно тогда, когда сам это и затеял.
                    root.controller.disconnectFrom(root.serverId);
                    root.installer.remove(credentials.address, credentials.user, credentials.password,
                                          root.installer.defaultSshPort);
                }
            }
        }
    }
}
