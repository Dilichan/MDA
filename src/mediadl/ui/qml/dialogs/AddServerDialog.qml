import QtQuick
import QtQuick.Controls.Basic
import QtQuick.Layouts

import themes
import "../components"

/*
    Добавление чужого сервера по ссылке.

    Ссылку присылает хозяин сервера — в ней адрес и отпечаток сертификата.
    Отпечаток обязателен для сервера со своим сертификатом: без него
    доверять такому серверу нечему, а с ним подменить его по дороге
    невозможно.
*/
AppDialog {
    id: root

    property var controller

    title: "Сервер по ссылке"
    iconName: Icons.link
    subtitle: "Вставьте ссылку, которую прислал хозяин сервера"
    preferredWidth: 520

    function show() {
        field.text = "";
        open();
        field.forceActiveFocus();
    }

    ColumnLayout {
        width: parent ? parent.width : root.preferredWidth
        spacing: Theme.spacing

        RowLayout {
            Layout.fillWidth: true
            Layout.leftMargin: Theme.spacingLarge
            Layout.rightMargin: Theme.spacingLarge
            spacing: Theme.spacingSmall

            AppTextField {
                id: field
                Layout.fillWidth: true
                placeholderText: "mda://join/v1/..."
                onAccepted: add.clicked()
            }

            PasteButton { targetField: field }
        }

        Text {
            textFormat: Text.PlainText
            Layout.fillWidth: true
            Layout.leftMargin: Theme.spacingLarge
            Layout.rightMargin: Theme.spacingLarge
            wrapMode: Text.WordWrap
            text: "Подойдёт и просто адрес вида wss://сервер/ws. Ссылка не " +
                  "пускает в комнату — она только говорит, куда идти; войти " +
                  "можно по коду комнаты."
            font.family: Theme.fontFamily
            font.pixelSize: Theme.fontSmall
            color: Theme.textMuted
        }

        RowLayout {
            Layout.fillWidth: true
            Layout.margins: Theme.spacingLarge
            spacing: Theme.spacingSmall

            Item { Layout.fillWidth: true }

            AppButton {
                text: "Отмена"
                variant: "danger"
                onClicked: root.close()
            }

            AppButton {
                id: add
                text: "Добавить"
                variant: "primary"
                enabled: field.text.trim().length > 0
                onClicked: {
                    if (root.controller.addServer(field.text))
                        root.close();
                }
            }
        }
    }
}
