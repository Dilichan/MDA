import QtQuick
import QtQuick.Layouts
import themes

AppDialog {
    id: root
    objectName: "statisticsRecapDialog"
    property var recap: ({})
    title: "Ваш месяц · " + (recap.label || "")
    subtitle: "Личная история на этом устройстве"
    iconName: Icons.history
    preferredWidth: 560

    function showMonth(month) {
        if (!month || !month.month)
            return
        recap = month
        open()
    }
    onOpened: statisticsController.recordRecapOpened(recap.month)

    ColumnLayout {
        width: parent.width
        spacing: Theme.spacing
        Text {
            Layout.fillWidth: true
            text: root.recap.watched || "—"
            textFormat: Text.PlainText
            color: Theme.accent
            font.family: Theme.displayFamily
            font.pixelSize: Theme.fontTitle
            font.weight: Theme.weightBold
            wrapMode: Text.WordWrap
        }
        Text {
            Layout.fillWidth: true
            text: "Активных дней: " + (root.recap.activeDays || 0)
                + " · видео с минутой просмотра: " + (root.recap.sources || 0)
            textFormat: Text.PlainText
            color: Theme.text
            font.family: Theme.fontFamily
            font.pixelSize: Theme.fontBody
            wrapMode: Text.WordWrap
        }
        Text {
            Layout.fillWidth: true
            text: root.recap.comparison || ""
            textFormat: Text.PlainText
            color: Theme.textMuted
            font.family: Theme.fontFamily
            font.pixelSize: Theme.fontSmall
            wrapMode: Text.WordWrap
        }
        Text {
            Layout.fillWidth: true
            text: root.recap.hint || ""
            textFormat: Text.PlainText
            color: Theme.textMuted
            font.family: Theme.fontFamily
            font.pixelSize: Theme.fontSmall
            wrapMode: Text.WordWrap
        }
        AppButton {
            Layout.alignment: Qt.AlignRight
            text: "Закрыть"
            variant: "danger"
            onClicked: root.close()
        }
        Item { Layout.preferredHeight: Theme.spacingSmall }
    }
}
