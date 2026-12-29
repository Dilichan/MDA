import QtQuick
import QtQuick.Layouts

import themes

/*
    Адрес, пользователь и пароль для SSH — одна форма на установку, снятие
    и настройку сервера. Три окна держали по своей копии: поле, поправленное
    в одном, в двух других отставало.

    Значения читают через `address`, `user`, `password`; `reset(host)`
    ставит адрес и пользователя по умолчанию и стирает пароль. Поле пароля
    отдаётся наружу: журнал хода работы стирает его после отказа.
*/
GridLayout {
    id: form

    property var installer
    property string addressPlaceholder: ""

    property alias address: addressField.text
    property alias user: userField.text
    property alias password: secretField.text
    readonly property alias addressField: addressField
    readonly property alias passwordField: secretField

    readonly property bool busy: form.installer !== undefined && form.installer !== null
                                 && form.installer.busy

    function reset(host) {
        addressField.text = host || "";
        userField.text = form.installer ? form.installer.defaultUser : "";
        secretField.text = "";
    }

    function clearPassword() {
        secretField.text = "";
    }

    columns: 2
    columnSpacing: Theme.spacing
    rowSpacing: Theme.spacingSmall

    Text {
        textFormat: Text.PlainText
        text: "Адрес"
        font.family: Theme.fontFamily
        font.pixelSize: Theme.fontSmall
        color: Theme.textMuted
    }

    AppTextField {
        id: addressField
        Layout.fillWidth: true
        placeholderText: form.addressPlaceholder
        enabled: !form.busy
    }

    Text {
        textFormat: Text.PlainText
        text: "Пользователь"
        font.family: Theme.fontFamily
        font.pixelSize: Theme.fontSmall
        color: Theme.textMuted
    }

    AppTextField {
        id: userField
        Layout.fillWidth: true
        text: form.installer ? form.installer.defaultUser : ""
        enabled: !form.busy
    }

    Text {
        textFormat: Text.PlainText
        text: "Пароль"
        font.family: Theme.fontFamily
        font.pixelSize: Theme.fontSmall
        color: Theme.textMuted
    }

    AppTextField {
        id: secretField
        objectName: "secretField"
        Layout.fillWidth: true
        echoMode: TextInput.Password
        enabled: !form.busy
    }
}
