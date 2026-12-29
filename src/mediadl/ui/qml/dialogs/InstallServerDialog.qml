import QtQuick
import QtQuick.Controls.Basic
import QtQuick.Layouts

import themes
import "../components"

/*
    Установка своего сервера на VPS — та самая одна кнопка.

    Пароль вводится здесь и живёт только на время установки: приложение не
    сохраняет его ни в настройках, ни в журнале. Ход установки виден
    построчно — человек, отдающий root-пароль, должен видеть, что именно
    происходит на его машине.
*/
AppDialog {
    id: root

    property var installer
    property var controller
    property bool updating: false
    property string previousServerId: ""
    property string previousServerName: ""

    title: updating ? "Обновление сервера на VPS" : "Свой сервер на VPS"
    iconName: updating ? Icons.refresh : Icons.add
    subtitle: updating
              ? "Поставлю сервер заново с протоколом этой версии приложения"
              : "Ubuntu или Debian, доступ по SSH. Займёт пару минут"
    preferredWidth: 560
    closePolicy: root.installer && root.installer.busy ? Popup.NoAutoClose : Popup.CloseOnEscape

    function show() {
        if (root.installer && root.installer.busy)
            return false;
        updating = false;
        previousServerId = "";
        previousServerName = "";
        credentials.reset("");
        port.text = "";
        log.clear();
        open();
        credentials.addressField.forceActiveFocus();
    }

    function showForUpdate(serverId, host, name) {
        if (root.installer && root.installer.busy)
            return false;
        updating = true;
        previousServerId = serverId || "";
        previousServerName = name || host || "";
        credentials.reset(host || "");
        // Пустой порт здесь намеренный: установщик сам читает порт уже
        // стоящей службы и сохраняет его, чтобы старые ссылки не сломались.
        port.text = "";
        log.clear();
        open();
        credentials.passwordField.forceActiveFocus();
    }

    Connections {
        target: root.installer
        enabled: root.installer !== undefined

        function onFinished(address, fingerprint) {
            credentials.clearPassword();
            if (root.updating)
                root.controller.rememberReinstalled(
                    root.previousServerId, address, fingerprint,
                    root.previousServerName || credentials.address.trim());
            else
                root.controller.rememberInstalled(
                    address, fingerprint, credentials.address.trim());
            root.close();
        }
    }

    ColumnLayout {
        width: parent ? parent.width : root.preferredWidth
        spacing: Theme.spacing

        SshCredentialsForm {
            id: credentials
            Layout.fillWidth: true
            Layout.leftMargin: Theme.spacingLarge
            Layout.rightMargin: Theme.spacingLarge
            installer: root.installer
            addressPlaceholder: "203.0.113.7"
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
                text: "Порт"
                font.family: Theme.fontFamily
                font.pixelSize: Theme.fontSmall
                color: Theme.textMuted
            }

            // Пустое поле — «подбери сам»: 8443 занимают и VPN, и панели
            // управления, а какой порт свободен на его машине, человек не
            // знает. Занятый порт роняет службу уже после установки.
            AppTextField {
                id: port
                Layout.fillWidth: true
                placeholderText: "подберу свободный"
                enabled: !root.installer.busy
                validator: IntValidator { bottom: 1; top: 65535 }
            }

            Text {
                textFormat: Text.PlainText
                text: "Размер комнаты"
                font.family: Theme.fontFamily
                font.pixelSize: Theme.fontSmall
                color: Theme.textMuted
            }

            // Столько занимает один ролик комнаты — под этот размер он и
            // пережимается. Ноль означает «без ограничения»: тогда потолок
            // считает сам сервер по свободному месту на диске. Пустое
            // поле — тот же ноль: «ничего не указал» и «указал ноль»
            // должны значить одно.
            //
            // Меньше гигабайта не бывает: под потолок в триста мегабайт
            // серия пережимается до каши. Число поднимает сервер, здесь
            // об этом сказано подписью — чтобы не оказалось сюрпризом.
            AppTextField {
                id: roomSize
                Layout.fillWidth: true
                text: "1024"
                placeholderText: "0 — без ограничения, иначе от 1024"
                enabled: !root.installer.busy
                validator: IntValidator { bottom: 0; top: 1000000 }
            }
        }

        Text {
            textFormat: Text.PlainText
            Layout.fillWidth: true
            Layout.leftMargin: Theme.spacingLarge
            Layout.rightMargin: Theme.spacingLarge
            wrapMode: Text.WordWrap
            text: "Порт можно не указывать — приложение возьмёт свободный и " +
                  "напишет какой. Размер комнаты — это потолок на один ролик, под " +
                  "него он и пережимается; ноль или пустое поле снимают " +
                  "ограничение, и сервер считает потолок сам по свободному " +
                  "месту. Пароль нужен один раз, приложение не сохраняет его " +
                  "нигде: если ключ машины сменится, " +
                  "установка остановится, не отправив пароль."
            font.family: Theme.fontFamily
            font.pixelSize: Theme.fontSmall
            color: Theme.textMuted
        }

        // Ход установки: полоса, текущий шаг и весь вывод.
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
                text: "Закрыть"
                variant: "danger"
                enabled: !root.installer.busy
                onClicked: root.close()
            }

            AppButton {
                text: root.installer.busy
                      ? (root.updating ? "Обновляю…" : "Ставлю…")
                      : (root.updating ? "Обновить" : "Установить")
                variant: "primary"
                enabled: !root.installer.busy && credentials.address.trim().length > 0
                         && credentials.password.length > 0
                onClicked: {
                    log.clear();
                    // Ноль означает «подбери свободный»: какой именно взят,
                    // видно строкой в журнале установки.
                    root.installer.install(
                        credentials.address, credentials.user, credentials.password,
                        root.installer.defaultSshPort,
                        parseInt(port.text) || 0,
                        parseInt(roomSize.text) || 0
                    );
                }
            }
        }
    }
}
