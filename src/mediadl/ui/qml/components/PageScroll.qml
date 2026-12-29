import QtQuick
import QtQuick.Controls.Basic
import QtQuick.Layouts
import themes

/*
    Прокручиваемое содержимое страницы внутри `PageShell`.

    Отдельно от рамы, потому что прокрутка нужна не всем: страницы со
    списками отдают всю высоту самому списку, и вложенная прокрутка там
    только мешает — колесо мыши достаётся не тому, кому надо.

    Ширина внутренней колонки берётся у области прокрутки, а не у окна:
    иначе появление полосы прокрутки обрезает содержимое справа.
*/
ScrollView {
    id: scroll

    default property alias content: column.data

    // Не `spacing`: у Control оно уже есть и помечено final — своё
    // свойство с таким именем не даёт загрузиться всему компоненту.
    property alias contentSpacing: column.spacing

    Layout.fillWidth: true
    Layout.fillHeight: true

    contentWidth: availableWidth
    clip: true

    ScrollBar.vertical: AppScrollBar {}

    ColumnLayout {
        id: column
        width: scroll.availableWidth
        spacing: Theme.spacingLarge
    }
}
