import QtQuick
import QtQuick.Layouts

/*
    Страница, которая собирается при первом открытии.

    Все восемь страниц, собранные на запуске, стоили около полутора секунд
    до появления окна — больше, чем база, поиск компонентов и все
    контроллеры вместе. Семь из восьми человеку в эту секунду не нужны:
    он открывает приложение, чтобы вставить ссылку.

    Открытая страница дальше живёт: возврат назад обязан быть мгновенным,
    а набранный текст и прокрутка — остаться на месте. Поэтому `active`
    один раз поднимается и больше не гаснет.
*/
Loader {
    id: root

    // Имя файла в `pages/` — без расширения.
    required property string page

    // Своё место в StackLayout и то, что открыто сейчас.
    required property int pageIndex
    required property int current

    property bool opened: false

    Layout.fillWidth: true
    Layout.fillHeight: true

    active: opened
    source: Qt.resolvedUrl("../pages/" + page + ".qml")

    onCurrentChanged: if (current === pageIndex) opened = true
    Component.onCompleted: if (current === pageIndex) opened = true
}
