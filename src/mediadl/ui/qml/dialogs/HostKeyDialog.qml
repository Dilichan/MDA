import QtQuick
import QtQuick.Controls.Basic
import QtQuick.Layouts

import themes
import "../components"

/*
    Первый SSH-ключ нельзя принимать за пользователя: до подтверждения
    root-пароль не отправляется. Отпечаток сверяют в панели VPS-провайдера
    или в уже доверенной консоли машины.
*/
AppDialog {
    id: root

    property var installer
    property string host: ""
    property string fingerprint: ""
    property string previous: ""

    title: previous.length > 0 ? "SSH-ключ сервера изменился" : "Подтвердите SSH-ключ"
    subtitle: "Пароль ещё не отправлен"
    iconName: Icons.lock
    iconColor: Theme.warning
    preferredWidth: 600

    function showKey(address, current, oldKey) {
        host = address || "";
        fingerprint = current || "";
        previous = oldKey || "";
        open();
    }

    Connections {
        target: root.installer
        enabled: root.installer !== null && root.installer !== undefined

        function onHostKeyConfirmationRequired(host, fingerprint, previous) {
            root.showKey(host, fingerprint, previous);
        }
    }

    ColumnLayout {
        width: parent ? parent.width : 540
        spacing: Theme.spacing

        Text {
            textFormat: Text.PlainText
            Layout.fillWidth: true
            text: root.previous.length > 0
                  ? "Ключ машины не совпадает с сохранённым. Это бывает после переустановки VPS, но так же выглядит подмена соединения."
                  : "Приложение видит эту машину впервые. Сравните отпечаток с тем, который показывает панель VPS-провайдера или доверенная SSH-консоль."
            wrapMode: Text.WordWrap
            font.family: Theme.fontFamily
            font.pixelSize: Theme.fontBody
            color: Theme.text
        }

        Text {
            textFormat: Text.PlainText
            Layout.fillWidth: true
            text: "Сервер: " + root.host
            font.family: Theme.fontFamily
            font.pixelSize: Theme.fontSmall
            color: Theme.textMuted
        }

        Rectangle {
            Layout.fillWidth: true
            Layout.preferredHeight: keyText.implicitHeight + Theme.spacing * 2
            radius: Theme.radiusSmall
            color: Theme.surfaceAlt
            border.width: Theme.borderWidth
            border.color: Theme.border

            Text {
                id: keyText
                anchors.fill: parent
                anchors.margins: Theme.spacing
                textFormat: Text.PlainText
                text: root.fingerprint
                wrapMode: Text.WrapAnywhere
                font.family: Theme.monoFamily
                font.pixelSize: Theme.fontSmall
                color: Theme.text
            }
        }

        Text {
            textFormat: Text.PlainText
            Layout.fillWidth: true
            visible: root.previous.length > 0
            text: "Ранее: " + root.previous
            wrapMode: Text.WrapAnywhere
            font.family: Theme.monoFamily
            font.pixelSize: Theme.fontTiny
            color: Theme.textMuted
        }

        Text {
            textFormat: Text.PlainText
            Layout.fillWidth: true
            text: "Если отпечаток совпадает, подтвердите его. Затем приложение попросит снова ввести пароль и повторить действие."
            wrapMode: Text.WordWrap
            font.family: Theme.fontFamily
            font.pixelSize: Theme.fontSmall
            color: Theme.textMuted
        }

        RowLayout {
            Layout.fillWidth: true
            Layout.topMargin: Theme.spacingSmall
            Layout.bottomMargin: Theme.spacing
            spacing: Theme.spacingSmall

            Item { Layout.fillWidth: true }

            AppButton {
                text: "Отмена"
                variant: "danger"
                onClicked: root.close()
            }

            AppButton {
                text: "Отпечаток совпадает"
                variant: "primary"
                enabled: root.host.length > 0 && root.fingerprint.length > 0
                onClicked: {
                    root.installer.trustHostKey(root.host, root.fingerprint);
                    root.close();
                }
            }
        }
    }
}
