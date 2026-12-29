import QtQuick
import QtQuick.Layouts

import themes

/*
    Одна навигация для всего цикла загрузки: создать задачу, проследить за
    ней и найти результат. Раньше три соседних пункта занимали половину
    бокового меню и выглядели как несвязанные возможности.

    Страницы остаются ленивыми и отдельными: тяжёлые списки не собираются,
    пока человек их не открыл. Для пользователя это один раздел с тремя
    вкладками, для приложения — прежние дешёвые страницы.
*/
SegmentedControl {
    id: root

    Layout.alignment: Qt.AlignLeft
    // Источник выбора — маршрут. Сам SegmentedControl не должен присваивать
    // currentIndex: такое присваивание разрывает binding, и сохранённый экран
    // при возврате подсвечивает вкладку, на которую с него ушли.
    selectOnActivate: false
    animateSelection: false
    currentIndex: appController.currentRoute === "queue" ? 1
                  : appController.currentRoute === "history" ? 2 : 0
    model: [
        {"text": "Добавить", "iconName": Icons.add, "value": "download"},
        {"text": "Очередь", "iconName": Icons.queue, "value": "queue"},
        {"text": "История", "iconName": Icons.history, "value": "history"}
    ]

    onActivated: function(_index, value) {
        appController.navigateTo(value);
    }
}
