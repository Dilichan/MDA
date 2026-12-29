import QtQuick
import QtQuick.Controls.Basic
import QtQuick.Layouts

import themes
import "../components"

/*
    Файл с таким именем уже существует — выбор действия
    (когда в настройках указано «Спросить»).
*/
AppDialog {
    id: root

    property string taskId: ""
    property string fileName: ""

    signal resolved(string action, bool remember)

    title: "Файл уже существует"
    iconName: Icons.warning
    iconColor: Theme.warning
    preferredWidth: 520

    function show(id, name) {
        taskId = id;
        fileName = name;
        rememberCheck.checked = false;
        open();
    }

    ColumnLayout {
        width: parent ? parent.width : 460
        spacing: Theme.spacing

        Text {
            textFormat: Text.PlainText
            Layout.fillWidth: true
            text: "В папке загрузок уже есть файл с именем:"
            font.family: Theme.fontFamily
            font.pixelSize: Theme.fontBody
            color: Theme.text
            wrapMode: Text.WordWrap
        }

        Rectangle {
            Layout.fillWidth: true
            Layout.preferredHeight: 40
            radius: Theme.radiusSmall
            color: Theme.surfaceAlt

            Text {
                textFormat: Text.PlainText
                anchors.fill: parent
                anchors.margins: Theme.spacing
                text: root.fileName
                font.family: Theme.fontFamily
                font.pixelSize: Theme.fontSmall
                color: Theme.textMuted
                elide: Text.ElideMiddle
                verticalAlignment: Text.AlignVCenter
            }
        }

        AppCheckBox {
            id: rememberCheck
            text: "Запомнить выбор и больше не спрашивать"
        }

        ColumnLayout {
            Layout.fillWidth: true
            Layout.topMargin: Theme.spacingSmall
            Layout.bottomMargin: Theme.spacing
            spacing: Theme.spacingSmall

            AppButton {
                Layout.fillWidth: true
                text: "Сохранить с новым именем"
                iconName: Icons.save
                variant: "primary"
                onClicked: root.finish("rename")
            }
            AppButton {
                Layout.fillWidth: true
                text: "Перезаписать существующий файл"
                iconName: Icons.refresh
                variant: "secondary"
                onClicked: root.finish("overwrite")
            }
            AppButton {
                Layout.fillWidth: true
                text: "Пропустить загрузку"
                variant: "ghost"
                onClicked: root.finish("skip")
            }
        }
    }

    function finish(action) {
        if (rememberCheck.checked)
            settingsController.set("download.conflict_policy", action);
        // Обработчик закрывает этот вопрос до выдачи ответа контроллеру:
        // ответ может немедленно показать здесь следующую задачу.
        resolved(action, rememberCheck.checked);
    }
}
