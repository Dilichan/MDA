import QtQuick
import QtQuick.Controls.Basic
import QtQuick.Layouts
import themes

/*
    Базовое модальное окно: затемнение фона, плавное появление,
    заголовок с иконкой и полоса кнопок внизу.
*/
Dialog {
    id: control

    property string iconName: ""
    property color iconColor: Theme.accent
    property string subtitle: ""
    property int preferredWidth: 520
    default property alias body: bodyContainer.data
    property bool _achievementBlockingRegistered: false

    function syncAchievementBlocking() {
        if (typeof achievementController === "undefined")
            return
        const blocking = visible && modal
        if (blocking === _achievementBlockingRegistered)
            return
        _achievementBlockingRegistered = blocking
        if (blocking)
            achievementController.modalOpened()
        else
            achievementController.modalClosed()
    }
    onVisibleChanged: syncAchievementBlocking()
    onModalChanged: syncAchievementBlocking()
    Component.onDestruction: {
        if (_achievementBlockingRegistered && typeof achievementController !== "undefined")
            achievementController.modalClosed()
    }

    anchors.centerIn: Overlay.overlay
    parent: Overlay.overlay
    modal: true
    focus: true
    closePolicy: Popup.CloseOnEscape
    padding: 0

    width: Math.min(preferredWidth, (parent ? parent.width : 800) - Theme.spacingHuge * 2)

    enter: Transition {
        ParallelAnimation {
            NumberAnimation { property: "opacity"; from: 0; to: 1; duration: Theme.animNormal }
            NumberAnimation { property: "scale"; from: 0.94; to: 1; duration: Theme.animSlow; easing.type: Easing.OutBack; easing.overshoot: 0.6 }
        }
    }
    exit: Transition {
        ParallelAnimation {
            NumberAnimation { property: "opacity"; from: 1; to: 0; duration: Theme.animFast }
            NumberAnimation { property: "scale"; from: 1; to: 0.97; duration: Theme.animFast }
        }
    }

    Overlay.modal: Rectangle {
        color: Theme.overlay
        Behavior on opacity { NumberAnimation { duration: Theme.animNormal } }
    }

    background: Rectangle {
        radius: Theme.radiusLarge
        color: Theme.elevated
        border.width: Theme.borderWidth
        border.color: Theme.border
    }

    header: Item {
        visible: control.title.length > 0
        implicitHeight: control.title.length > 0 ? headerLayout.implicitHeight + Theme.spacingLarge * 2 : 0

        RowLayout {
            id: headerLayout
            anchors.fill: parent
            anchors.margins: Theme.spacingLarge
            anchors.bottomMargin: Theme.spacing
            spacing: Theme.spacing

            Rectangle {
                visible: control.iconName.length > 0
                Layout.alignment: Qt.AlignTop
                width: 38
                height: 38
                radius: Theme.radius
                color: Theme.alpha(control.iconColor, 0.14)

                AppIcon {
                    anchors.centerIn: parent
                    name: control.iconName
                    size: Theme.fontLarge
                    color: control.iconColor
                }
            }

            ColumnLayout {
                Layout.fillWidth: true
                spacing: Theme.spacingTiny / 2

                Text {
                    textFormat: Text.PlainText
                    Layout.fillWidth: true
                    text: control.title
                    font.family: Theme.displayFamily
                    font.pixelSize: Theme.fontLarge
                    font.weight: Theme.weightBold
                    color: Theme.text
                    wrapMode: Text.WordWrap
                }

                Text {
                    textFormat: Text.PlainText
                    Layout.fillWidth: true
                    visible: control.subtitle.length > 0
                    text: control.subtitle
                    font.family: Theme.fontFamily
                    font.pixelSize: Theme.fontSmall
                    color: Theme.textMuted
                    wrapMode: Text.WordWrap
                }
            }
        }
    }

    contentItem: Item {
        implicitHeight: bodyContainer.childrenRect.height

        Item {
            id: bodyContainer
            anchors.left: parent.left
            anchors.right: parent.right
            anchors.top: parent.top
            anchors.leftMargin: Theme.spacingLarge
            anchors.rightMargin: Theme.spacingLarge
            height: childrenRect.height
        }
    }
}
