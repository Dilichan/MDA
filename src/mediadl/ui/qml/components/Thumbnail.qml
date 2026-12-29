import QtQuick
import themes

/*
    Превью с учётом ориентации ролика: вертикальные не растягиваются
    и не обрезаются — вписываются в область с сохранением пропорций.
*/
Item {
    id: root

    property string source: ""
    property real aspect: 16 / 9
    property string fallbackIcon: Icons.video
    property int radius: Theme.radius

    Rectangle {
        id: frame
        anchors.fill: parent
        radius: root.radius
        color: Theme.surfaceAlt
        clip: true

        Image {
            id: image
            anchors.fill: parent
            source: root.source
            fillMode: Image.PreserveAspectFit
            asynchronous: true
            cache: true
            smooth: true
            sourceSize.width: Math.max(width * 2, 320)
            visible: status === Image.Ready
            opacity: status === Image.Ready ? 1 : 0
            Behavior on opacity { NumberAnimation { duration: Theme.animNormal } }
        }

        // Заглушка, пока изображение не загружено или отсутствует.
        AppIcon {
            anchors.centerIn: parent
            visible: image.status !== Image.Ready
            name: image.status === Image.Loading ? "" : root.fallbackIcon
            size: Math.min(parent.width, parent.height) * 0.32
            color: Theme.textFaint
        }

        // Индикатор загрузки превью.
        Rectangle {
            anchors.centerIn: parent
            visible: image.status === Image.Loading
            width: 22
            height: 22
            radius: width / 2
            color: "transparent"
            border.width: Theme.borderWidth * 2
            border.color: Theme.alpha(Theme.accent, 0.35)

            Rectangle {
                width: 6
                height: 6
                radius: width / 2
                color: Theme.accent
                x: parent.width / 2 - 3
                y: -3
            }

            RotationAnimator on rotation {
                running: image.status === Image.Loading
                loops: Animation.Infinite
                from: 0
                to: 360
                duration: 900
            }
        }
    }
}
