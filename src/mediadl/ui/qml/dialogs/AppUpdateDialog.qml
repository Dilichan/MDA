import QtQuick
import QtQuick.Controls.Basic
import QtQuick.Layouts

import themes
import "../components"

/*
    Вышла новая версия — вопрос одним окном.

    Слова и решения — в `updateController`: здесь только показ. Пока
    обновление качается, окно не закрывается и не спрашивает ничего
    нового: по окончании приложение само закроется, поставит новую
    версию и откроется снова.
*/
AppDialog {
    id: root

    readonly property bool downloading: updateController.state === "downloading"
    readonly property bool failed: updateController.state === "failed"

    title: updateController.title
    iconName: Icons.download
    preferredWidth: 480
    closePolicy: root.downloading ? Popup.NoAutoClose : Popup.CloseOnEscape

    onClosed: updateController.later()

    ColumnLayout {
        width: parent ? parent.width : 420
        spacing: Theme.spacing

        Text {
            textFormat: Text.PlainText
            Layout.fillWidth: true
            wrapMode: Text.WordWrap
            text: updateController.detail
            font.family: Theme.fontFamily
            font.pixelSize: Theme.fontBody
            color: root.failed ? Theme.danger : Theme.text
        }

        ProgressLine {
            Layout.fillWidth: true
            visible: root.downloading
            value: updateController.progress
        }

        ColumnLayout {
            Layout.fillWidth: true
            Layout.topMargin: Theme.spacingSmall
            Layout.bottomMargin: Theme.spacing
            spacing: Theme.spacingSmall
            visible: !root.downloading

            AppButton {
                Layout.fillWidth: true
                visible: !root.failed
                text: "Обновить"
                iconName: Icons.download
                onClicked: updateController.install()
            }
            AppButton {
                Layout.fillWidth: true
                text: root.failed ? "Закрыть" : "Позже"
                variant: "danger"
                onClicked: root.close()
            }
        }
    }
}
