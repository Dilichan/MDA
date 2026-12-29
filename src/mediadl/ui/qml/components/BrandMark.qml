import QtQuick

import themes

/*
    Знак приложения: плашка со значком или картинка из набора оформления.

    Набор вправе подменить его файлом `images/logo` — тогда рисуется он, без
    плашки. Правило одно на оба окна: пока знак был написан в главном окне
    и скопирован в окно ожидания, копия умела только встроенную плашку —
    человек с собственным логотипом видел его в приложении и чужую плашку
    на первом же экране.

    Размер задаёт тот, кто ставит: у бокового меню он один, у окна
    ожидания другой.
*/
Item {
    id: root

    readonly property string picture: Theme.image("logo")

    implicitWidth: 34
    implicitHeight: 34

    Rectangle {
        anchors.fill: parent
        visible: root.picture === ""
        radius: Theme.radius
        gradient: Gradient {
            GradientStop { position: 0.0; color: Theme.accent }
            GradientStop { position: 1.0; color: Qt.darker(Theme.accent, 1.4) }
        }

        AppIcon {
            anchors.centerIn: parent
            name: Icons.download
            size: Math.round(parent.width / 2)
            color: Theme.contrastForeground(Theme.accent)
        }
    }

    Image {
        anchors.fill: parent
        visible: root.picture !== ""
        source: root.picture
        sourceSize.width: 102
        sourceSize.height: 102
        fillMode: Image.PreserveAspectFit
        smooth: true
        mipmap: true
    }
}
