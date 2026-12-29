import QtQuick
import QtQuick.Controls.Basic
import QtQuick.Layouts

import themes
import "../components"

/*
    Понятное сообщение об ошибке. Технические сведения скрыты за кнопкой
    и уже очищены от cookies, токенов и приватных заголовков.
*/
AppDialog {
    id: root

    property string message: ""
    property string hint: ""
    property string details: ""
    property string code: ""
    property bool needsCookies: false
    property bool detailsVisible: false

    title: "Ошибка"
    iconName: Icons.error
    iconColor: Theme.danger
    preferredWidth: 560

    function show(errorTitle, errorMessage, errorDetails, errorCode, errorHint, cookiesHelp) {
        title = errorTitle || "Ошибка";
        message = errorMessage || "";
        hint = errorHint || "";
        details = errorDetails || "";
        code = errorCode || "";
        needsCookies = cookiesHelp === true;
        detailsVisible = false;
        open();
    }

    ColumnLayout {
        width: parent ? parent.width : 500
        spacing: Theme.spacing

        Text {
            textFormat: Text.PlainText
            Layout.fillWidth: true
            text: root.message
            font.family: Theme.fontFamily
            font.pixelSize: Theme.fontBody
            color: Theme.text
            wrapMode: Text.WordWrap
            lineHeight: 1.35
        }

        // Подсказки по частым причинам
        Rectangle {
            Layout.fillWidth: true
            Layout.preferredHeight: hintText.implicitHeight + Theme.spacing * 2
            visible: root.hint.length > 0
            radius: Theme.radiusSmall
            color: Theme.accentSoft

            RowLayout {
                anchors.fill: parent
                anchors.margins: Theme.spacing
                spacing: Theme.spacingSmall

                AppIcon {
                    Layout.alignment: Qt.AlignTop
                    name: Icons.info
                    size: Theme.fontBody
                    color: Theme.accent
                }

                Text {
                    textFormat: Text.PlainText
                    id: hintText
                    Layout.fillWidth: true
                    text: root.hint
                    font.family: Theme.fontFamily
                    font.pixelSize: Theme.fontSmall
                    color: Theme.text
                    wrapMode: Text.WordWrap
                }
            }
        }

        // Технические сведения
        AppButton {
            Layout.alignment: Qt.AlignLeft
            visible: root.details.length > 0
            text: root.detailsVisible ? "Скрыть технические сведения" : "Показать технические сведения"
            iconName: root.detailsVisible ? Icons.chevronUp : Icons.chevron
            variant: "ghost"
            compact: true
            onClicked: root.detailsVisible = !root.detailsVisible
        }

        Rectangle {
            Layout.fillWidth: true
            Layout.preferredHeight: root.detailsVisible ? 200 : 0
            visible: root.detailsVisible
            radius: Theme.radiusSmall
            color: Theme.surfaceAlt
            border.width: Theme.borderWidth
            border.color: Theme.border
            clip: true

            Behavior on Layout.preferredHeight {
                NumberAnimation { duration: Theme.animNormal; easing.type: Easing.OutCubic }
            }

            ScrollView {
                anchors.fill: parent
                anchors.margins: Theme.spacingSmall
                clip: true

                TextArea {
                    textFormat: TextEdit.PlainText
                    text: root.details
                    readOnly: true
                    wrapMode: TextArea.Wrap
                    selectByMouse: true
                    font.family: Theme.monoFamily
                    font.pixelSize: Theme.fontSmall
                    color: Theme.textMuted
                    background: null
                }
            }
        }

        RowLayout {
            Layout.fillWidth: true
            Layout.topMargin: Theme.spacingSmall
            Layout.bottomMargin: Theme.spacing
            spacing: Theme.spacingSmall

            AppButton {
                visible: root.detailsVisible
                text: "Скопировать"
                variant: "ghost"
                compact: true
                iconName: Icons.copy
                onClicked: clipboardController.setText(root.details)
            }

            AppButton {
                visible: root.needsCookies
                text: "Открыть настройки cookies"
                variant: "secondary"
                compact: true
                onClicked: {
                    root.close();
                    appController.navigateTo("settings");
                }
            }

            Item { Layout.fillWidth: true }

            AppButton {
                text: "Закрыть"
                variant: "danger"
                onClicked: root.close()
            }
        }
    }

}
