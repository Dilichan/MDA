import QtQuick
import QtQuick.Layouts
import QtQuick.Window
import themes

/*
    Рама страницы: поля, предел ширины, шапка. Одна на все семь экранов.

    Раньше каждая страница задавала поля сама, и они разъехались: у шести
    было 28 точек по краям, у «Плеера» — ноль, и заголовок упирался в
    боковое меню. Такое не ловится ни одним тестом логики, зато видно
    любому пользователю.

    Поля растут вместе с окном. На узком экране 28 точек с каждой стороны
    съедают заметную долю строки, на широком — теряются. Содержимое при
    этом не растягивается бесконечно: строка в две тысячи точек нечитаема,
    а окно на большом мониторе бывает и шире. Сверх предела появляются
    поля по бокам, и содержимое остаётся посередине.

    Размеры берутся из темы, поэтому масштаб Windows (125/150/200 %)
    учитывается сам: Qt умножает логические точки на коэффициент экрана.

    Содержимое кладётся внутрь и занимает всю оставшуюся высоту. Если оно
    длинное и должно прокручиваться — оберните его в `PageScroll`.

        PageShell {
            title: "Плеер"
            subtitle: "..."

            PageScroll {
                Card { ... }
            }
        }
*/
Item {
    id: shell

    property alias title: header.title
    property alias subtitle: header.subtitle

    // Кнопки в правой части шапки.
    property alias actions: header.actions

    default property alias content: body.data

    // Слой поверх всей страницы: приём перетаскивания, подсветка при нём и
    // прочее, что накрывает экран целиком. В `content` такому нельзя —
    // там всем управляет layout, а якоря внутри него дают неопределённое
    // поведение и предупреждение Qt.
    property alias overlay: cover.data

    /*
        Область уведомлений главного окна: страница показывает через неё
        то, что случилось прямо здесь. Искала её каждая страница сама —
        обходом родителей вверх, слово в слово в трёх файлах.

        Спрашиваем окно, а не родителей: `Window.window` — свойство, и
        привязка пересчитается, когда страница в окно попадёт. Обход
        родителей выполнялся один раз при создании и молча давал `null`
        тому, кого создали раньше.
    */
    readonly property var toastArea: Window.window ? Window.window.toasts : null

    // Предел ширины содержимого. Страницы с таблицами могут поднять.
    property int maxContentWidth: 1240

    // Пороги подобраны от минимального окна приложения (900 точек минус
    // боковое меню): при обычном размере поле остаётся прежним, 28 точек,
    // и сжимается только когда окно и правда узкое.
    readonly property int pad: width < 600 ? Theme.spacing
                             : width < 800 ? Theme.spacingLarge
                             : Theme.spacingHuge

    readonly property int side: Math.max(
        pad, Math.round((width - maxContentWidth) / 2))

    ColumnLayout {
        anchors.fill: parent
        anchors.leftMargin: shell.side
        anchors.rightMargin: shell.side
        anchors.topMargin: shell.pad
        anchors.bottomMargin: shell.pad
        spacing: Theme.spacing

        Behavior on anchors.leftMargin { NumberAnimation { duration: Theme.animFast } }
        Behavior on anchors.rightMargin { NumberAnimation { duration: Theme.animFast } }

        PageHeader {
            id: header
            Layout.fillWidth: true
        }

        ColumnLayout {
            id: body
            Layout.fillWidth: true
            Layout.fillHeight: true
            spacing: Theme.spacingLarge
        }
    }

    Item {
        id: cover
        anchors.fill: parent
    }
}
