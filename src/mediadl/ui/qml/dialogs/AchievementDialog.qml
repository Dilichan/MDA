import QtQuick
import QtQuick.Layouts
import themes
import "../components"

AppDialog {
    id: award
    objectName: "achievementDialog"
    property var notice: ({})
    signal acknowledged(string identity)
    title: notice.hidden ? "Особое достижение!" : "Новое достижение"
    subtitle: notice.hidden ? "Вы нашли скрытую историю MDA" : "Ещё одна глава вашей истории"
    iconName: Icons.success
    iconColor: notice.hidden ? Theme.warning : Theme.accent
    preferredWidth: 540
    onClosed: acknowledged(String(notice.id || ""))

    ColumnLayout {
        width: parent ? parent.width : 480
        spacing: Theme.spacingLarge
        Rectangle {
            Layout.fillWidth: true
            Layout.preferredHeight: achievementText.implicitHeight + Theme.spacingLarge * 2
            radius: Theme.radiusLarge
            color: award.notice.hidden ? Theme.warningSoft : Theme.accentSoft
            border.width: award.notice.hidden ? Theme.borderWidth * 2 : Theme.borderWidth
            border.color: award.notice.hidden ? Theme.warning : Theme.border
            ColumnLayout {
                id: achievementText
                anchors.left: parent.left
                anchors.right: parent.right
                anchors.top: parent.top
                anchors.margins: Theme.spacingLarge
                spacing: Theme.spacing
                Text {
                    textFormat: Text.PlainText
                    Layout.fillWidth: true
                    text: (award.notice.hidden ? "✦  " : "") + (award.notice.title || "")
                    color: award.notice.hidden ? Theme.warning : Theme.text
                    font.family: Theme.displayFamily
                    font.pixelSize: Theme.fontTitle
                    font.weight: Theme.weightBold
                    wrapMode: Text.WordWrap
                }
                Text {
                    textFormat: Text.PlainText
                    Layout.fillWidth: true
                    text: award.notice.hint || ""
                    color: Theme.text
                    font.family: Theme.fontFamily
                    font.pixelSize: Theme.fontBody
                    wrapMode: Text.WordWrap
                }
            }
        }
        AppButton {
            objectName: "achievementAcknowledge"
            text: "Продолжить"
            variant: "primary"
            Layout.alignment: Qt.AlignRight
            onClicked: award.close()
        }
    }
}
