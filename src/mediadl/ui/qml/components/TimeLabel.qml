import QtQuick
import QtQuick.Layouts

import themes

/*
    Время у ленты перемотки: место под него занято заранее.

    Строка со временем меняется каждую секунду, и вместе с ней менялась
    ширина надписи. Лента стоит между двумя такими надписями и дёргалась
    следом — то влево, то вправо, под рукой у человека.

    Ширину меняли две разные причины, и закрыты обе:

    * цифры у шрифта разной ширины. На Windows 11 приложение пишет
      шрифтом `Segoe UI Variable`, а у него «1» на две точки уже
      остальных цифр: `11:11` занимает 23 точки, `00:00` — 31. Какая
      цифра самая широкая, знает только шрифт — у другого набора
      оформления ответ свой, — поэтому она не записана здесь буквой, а
      измеряется;
    * длина самой строки. На переходе через час `59:59` превращается в
      `1:00:05` и становится длиннее на два знака.

    Поэтому ширину задаёт не нынешнее время, а `roomFor` — самое длинное,
    какое эта надпись когда-нибудь покажет. У бегущего времени это
    длительность ролика: дольше неё оно не бывает.
*/
Text {
    id: label
    textFormat: Text.PlainText

    // Самая длинная строка, которую эта надпись покажет. По умолчанию —
    // она сама: надпись, которая не меняется, ничего не занимает впрок.
    property string roomFor: label.text

    // Какая цифра в `roomFor` занимает больше всех и сколько тогда
    // занимает вся строка. Считаются в `measureRoom()`.
    property string widestDigit: "0"
    property real roomWidth: 0

    // Сколько места надписи нужно. Нынешняя строка бывает шире
    // отведённого: у прямого эфира длительности нет вовсе, а время идёт.
    readonly property real neededWidth:
        Math.ceil(Math.max(label.roomWidth, shownMetrics.advanceWidth))

    font.family: Theme.fontFamily
    font.pixelSize: Theme.fontSmall
    color: Theme.textMuted

    // Ширина задаётся ряду, а не себе: `implicitWidth` у `Text` только
    // для чтения — его считает сам QtQuick по нынешней строке.
    Layout.preferredWidth: label.neededWidth

    Component.onCompleted: label.measureRoom()
    onFontChanged: label.measureRoom()
    onRoomForChanged: label.measureRoom()

    // Перебором всей строки с каждой из десяти цифр, а не по одному знаку:
    // ширина глифа дробная, и строка из самых широких по одному знаку не
    // всегда самая широкая целиком.
    function measureRoom() {
        // Шрифт — прямо здесь, а не привязкой: привязка замера и этот
        // обработчик слушают одно и то же изменение шрифта, и в каком
        // порядке их позовут, Qt не обещает. Замер старым шрифтом
        // оставил бы место от прежнего набора оформления.
        probe.font = label.font;
        var best = "0";
        var widest = 0;
        for (var digit = 0; digit <= 9; digit++) {
            probe.text = label.roomFor.replace(/[0-9]/g, String(digit));
            if (probe.advanceWidth > widest) {
                widest = probe.advanceWidth;
                best = String(digit);
            }
        }
        label.widestDigit = best;
        label.roomWidth = widest;
    }

    TextMetrics {
        id: probe
    }

    TextMetrics {
        id: shownMetrics
        font: label.font
        text: label.text
    }
}
