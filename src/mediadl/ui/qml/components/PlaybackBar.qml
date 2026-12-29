import QtQuick
import QtQuick.Controls.Basic
import QtQuick.Layouts
import themes

/*
    Перемотка: лента со временем и кнопки на десять секунд под ней.

    Одна на оба экрана просмотра: раскладка и правило «пока тянут — не
    дёргать значение под пальцем» одинаковы, а разошедшиеся копии дали бы
    два разных поведения у одинаковых на вид полос.

    Лента и кнопки живут в одном блоке намеренно. Перематывать нечего —
    не должно быть ни того, ни другого, и право у них общее: страница
    задаёт `enabled` один раз, дети наследуют. Пока кнопки стояли на
    странице отдельно, условия писались дважды — и на пустом экране без
    ленты кнопки оставались одни.

    Пока в проигрывателе есть ролик, место под блок занято, пропадает только
    содержимое. При смене серии проигрыватель несколько мгновений сообщает
    длительность 0, и спрятанный целиком блок ронял ряд под ним на всю свою
    высоту — вверх и обратно, на каждой серии. Спрятанная колонка высоту
    сохраняет, поэтому обёртка держит её место.

    Ролика нет вовсе — он ещё качается, — нет и блока: держать место
    нечему, а пустота под кнопками стояла бы минутами. На обеих страницах
    блок стоит под кнопками, поэтому, появившись, он кнопки не сдвигает.
*/
Item {
    id: control

    property real position: 0
    property real duration: 0
    // Контроллер нужен всем: кнопкам ±10 с он даёт шаг, времени под
    // лентой — слова, засечкам — главы и их имена. Ни шага, ни формата
    // времени, ни поиска главы тут нет.
    required property var controller
    // Есть ли ролик в проигрывателе — открытый или открывающийся. Решает
    // контроллер (`clipOpen`); обязательное, чтобы страница не забыла его
    // и не оставила молча прежнюю пустоту.
    required property bool clipOpen

    signal seekRequested(real value)

    // Есть ли что перематывать.
    readonly property bool shown: control.duration > 0

    // Главы открытого файла: где начинается каждая и как зовётся. Своих
    // закладок нет — только то, что записано в самом файле.
    readonly property var chapters: control.controller.chapterMarks

    // Нет ни ролика, ни длительности — блока нет совсем: колонка не отдаёт
    // ему ни высоты, ни промежутка.
    visible: control.clipOpen || control.shown
    implicitWidth: body.implicitWidth
    implicitHeight: body.implicitHeight

    ColumnLayout {
        id: body
        anchors.left: parent.left
        anchors.right: parent.right
        anchors.top: parent.top
        spacing: Theme.spacingSmall
        visible: control.shown

        RowLayout {
            Layout.fillWidth: true
            spacing: Theme.spacingSmall

            TimeLabel {
                text: control.controller.timeText(slider.pressed ? slider.pendingPosition : control.position)
                // Место — сразу под длительность: бегущее время дольше неё
                // не бывает, а меняется каждую секунду. Иначе надпись
                // растёт и сдвигает ленту из-под руки.
                roomFor: control.controller.timeText(control.duration)
            }

            AppSlider {
                id: slider
                objectName: "timelineSlider"

                // Пока полосу тянут, значение берётся из-под пальца: иначе доклад
                // плеера каждые четверть секунды дёргал бы её обратно.
                property real pendingPosition: control.position

                Layout.fillWidth: true
                from: 0
                to: Math.max(0, control.duration)
                // Пять секунд достаточно точны для мыши и дают заметный, предсказуемый
                // шаг стрелками с клавиатуры.
                stepSize: 5
                value: pressed ? pendingPosition : control.position
                enabled: control.enabled && to > 0
                accessibilityLabel: "Перемотка видео"
                valueText: control.controller.timelineText(pressed ? pendingPosition : value,
                                                           control.chapters)
                // Засечки — начала глав. Над лентой с главами мышь показывает
                // главу и время под собой, а не нынешнее место: своя подсказка
                // ползунка тогда молчит, чтобы подсказок не было две.
                marks: control.chapters.map(chapter => chapter.start)
                downloadedRanges: control.controller.downloadRanges
                targetRange: control.controller.bufferTargetRange
                hoverHint: control.chapters.length === 0
                onValuePreviewed: function(newValue) {
                    pendingPosition = newValue;
                }
                onValueCommitted: function(newValue) {
                    pendingPosition = newValue;
                    control.seekRequested(pendingPosition);
                }

                // Мышь над лентой. Обработчик пассивный: щелчок и
                // перетаскивание остаются ползунку, и главы перематывать не
                // мешают — как на YouTube.
                HoverHandler {
                    id: pointer
                }

                // Глава и время под мышью — у самой мыши.
                ToolTip {
                    objectName: "chapterTip"

                    readonly property real seconds: slider.valueAtX(pointer.point.position.x)

                    visible: pointer.hovered && !slider.pressed && control.chapters.length > 0
                    delay: 0
                    text: control.controller.timelineText(seconds, control.chapters)
                    x: Math.max(0, Math.min(slider.width - width,
                                            pointer.point.position.x - width / 2))
                    y: -height - Theme.spacingTiny
                }
            }

            TimeLabel {
                text: control.controller.timeText(control.duration)
            }
        }

        SeekButtons {
            Layout.fillWidth: true
            controller: control.controller
        }
    }
}
