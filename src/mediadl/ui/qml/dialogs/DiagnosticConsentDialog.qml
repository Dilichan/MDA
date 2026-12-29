import QtQuick
import QtQuick.Controls.Basic
import QtQuick.Layouts

import themes
import "../components"

AppDialog {
    id: root

    property string serverId: ""
    property string serverName: ""
    property string serverUrl: ""
    property bool selectForDebug: false

    title: "Разрешить отправку отчётов?"
    iconName: Icons.network
    preferredWidth: 540

    function show(serverId, serverName, serverUrl, selectForDebug) {
        root.serverId = serverId;
        root.serverName = serverName;
        root.serverUrl = serverUrl;
        root.selectForDebug = Boolean(selectForDebug);
        open();
    }

    ColumnLayout {
        width: parent ? parent.width : root.preferredWidth
        spacing: Theme.spacing

        Text {
            textFormat: Text.PlainText
            Layout.fillWidth: true
            wrapMode: Text.WrapAnywhere
            text: "Адресат: " + root.serverName + " (" + root.serverUrl + ")"
            font.family: Theme.fontFamily
            font.pixelSize: Theme.fontBody
            color: Theme.text
        }

        Text {
            textFormat: Text.PlainText
            Layout.fillWidth: true
            wrapMode: Text.WordWrap
            text: "MDA будет отправлять на этот сервер сведения о своей работе: " +
                  "в режиме DEBUG — во время использования, в остальных режимах — " +
                  "при ошибке. Отправка идёт в фоне и ждёт, пока завершатся " +
                  "загрузка и просмотр в комнате."
            font.family: Theme.fontFamily
            font.pixelSize: Theme.fontSmall
            color: Theme.textMuted
        }

        Text {
            textFormat: Text.PlainText
            Layout.fillWidth: true
            wrapMode: Text.WordWrap
            text: "Пароли и ссылки скрываются, но имена файлов могут остаться " +
                  "в отчёте. Разрешение можно отозвать в настройках; ожидающие " +
                  "отчёты тогда удалятся."
            font.family: Theme.fontFamily
            font.pixelSize: Theme.fontSmall
            color: Theme.textMuted
        }

        RowLayout {
            Layout.fillWidth: true
            Layout.topMargin: Theme.spacing
            spacing: Theme.spacingSmall

            Item { Layout.fillWidth: true }

            AppButton {
                text: "Отмена"
                variant: "danger"
                onClicked: root.close()
            }

            AppButton {
                text: "Разрешить"
                variant: "primary"
                onClicked: {
                    watchController.setDiagnosticConsent(root.serverId, true);
                    if (root.selectForDebug)
                        watchController.selectDiagnosticServer(root.serverId);
                    root.close();
                }
            }
        }
    }
}
