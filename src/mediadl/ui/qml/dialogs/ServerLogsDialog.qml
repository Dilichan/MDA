import QtQuick
import QtQuick.Controls.Basic
import QtQuick.Layouts

import themes
import "../components"

/* Журнал службы и отчёты пользователей скачиваются по SSH после ввода пароля. */
AppDialog {
    id: root

    property var installer
    property var applicationController
    property string savedPath: ""

    title: "Выгрузить логи сервера"
    iconName: Icons.download
    subtitle: "Журнал watchsync и отчёты пользователей на вашем VPS"
    preferredWidth: 560
    closePolicy: root.installer && root.installer.busy ? Popup.NoAutoClose : Popup.CloseOnEscape

    function show(host) {
        if (root.installer && root.installer.busy)
            return false;
        savedPath = "";
        credentials.reset(host);
        progress.clear();
        open();
        credentials.passwordField.forceActiveFocus();
    }

    onClosed: credentials.clearPassword()

    Connections {
        target: root.installer
        enabled: root.installer !== undefined && root.installer !== null

        function onLogsReady(path) {
            credentials.clearPassword();
            root.savedPath = path;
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
            text: "Файл появится в «Загрузки / MDA server logs». " +
                  "Он хранится отдельно от логов приложения и никуда не отправляется."
            font.family: Theme.fontFamily
            font.pixelSize: Theme.fontSmall
            color: Theme.textMuted
        }

        SshCredentialsForm {
            id: credentials
            Layout.fillWidth: true
            Layout.leftMargin: Theme.spacingLarge
            Layout.rightMargin: Theme.spacingLarge
            installer: root.installer
        }

        ProgressLog {
            id: progress
            Layout.fillWidth: true
            Layout.leftMargin: Theme.spacingLarge
            Layout.rightMargin: Theme.spacingLarge
            busy: root.installer.busy
            installer: root.installer
            secretField: credentials.passwordField
        }

        Text {
            textFormat: Text.PlainText
            Layout.fillWidth: true
            Layout.leftMargin: Theme.spacingLarge
            Layout.rightMargin: Theme.spacingLarge
            visible: root.savedPath.length > 0
            text: "Сохранено: " + root.savedPath
            wrapMode: Text.WrapAnywhere
            font.family: Theme.fontFamily
            font.pixelSize: Theme.fontSmall
            color: Theme.text
        }

        RowLayout {
            Layout.fillWidth: true
            Layout.margins: Theme.spacingLarge
            spacing: Theme.spacingSmall

            AppButton {
                text: "Показать файл"
                variant: "secondary"
                visible: root.savedPath.length > 0
                onClicked: root.applicationController.revealInExplorer(root.savedPath)
            }

            Item { Layout.fillWidth: true }

            AppButton {
                text: "Закрыть"
                variant: "danger"
                enabled: !root.installer.busy
                onClicked: root.close()
            }

            AppButton {
                text: root.installer.busy ? "Выгружаю…" : "Выгрузить"
                variant: "primary"
                enabled: !root.installer.busy && credentials.address.trim().length > 0
                         && credentials.password.length > 0
                onClicked: {
                    root.savedPath = "";
                    progress.clear();
                    root.installer.downloadLogs(
                        credentials.address, credentials.user, credentials.password,
                        root.installer.defaultSshPort
                    );
                }
            }
        }
    }
}
