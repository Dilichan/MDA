import QtQuick
import QtQuick.Layouts

import themes

/*
    Черта между блоками бокового меню.

    Меню выросло до шести разделов, и все они читались одним списком.
    Черта делит его на то, что делает файлы, и то, что их показывает, —
    иначе «Плеер» и «Совместный просмотр» терялись между «Конвертером» и
    «Очередью».

    Толщина в одну точку: линия должна отделять, а не рисоваться.
*/
Rectangle {
    Layout.fillWidth: true
    Layout.preferredHeight: 1
    Layout.topMargin: Theme.spacingSmall
    Layout.bottomMargin: Theme.spacingSmall
    Layout.leftMargin: Theme.spacing
    Layout.rightMargin: Theme.spacing

    color: Theme.border
}
