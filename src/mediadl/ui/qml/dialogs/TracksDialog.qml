import QtQuick
import QtQuick.Controls.Basic
import QtQuick.Layouts

import themes
import "../components"

/*
    Что играть у каждого добавленного ролика: звуковая дорожка и субтитры.

    Окно одно на оба экрана. В «Плеере» выбор решает, что играет, в
    комнате — что уедет на сервер вместе с видео; спрашивают одинаково.

    Строка на ролик: у одной серии бывает четыре звуковых дорожки —
    оригинал, два дубляжа и авторский перевод — и пять текстовых. Выбор
    без человека делал mpv, и человек с русской озвучкой внутри файла
    слушал японскую.

    Выбрано заранее то, что уже отвечали про этот файл, а если не
    отвечали — первая дорожка каждого рода. Пустая строка заставляет
    ткнуть в каждый ролик даже того, кого первая устраивает; а первая
    дорожка вместо прежнего ответа молча его отменяет — так «нужная
    дорожка» и играла через раз.

    Одна звуковая дорожка выбором не является — её показывают строкой.
    Список из одного пункта выглядит как выбор, которого нет.

    «Без субтитров» убирает подписи, но не звук: молчащий ролик — не то,
    о чём просили. «Отмена» отменяет действие целиком: ролики не
    добавляются в плейлист, в очередь комнаты не уходят и ничего не
    запускают.

    Лишний ролик убирается прямо здесь — опенинг, превью, уже просмотренная
    серия. Убранный не добавляется, файл на диске не трогается. Убрали всё
    — подтверждать нечего, остаётся только «Отмена».

    Убранная строка не исчезает, а гаснет, и на месте кнопки встаёт
    «Вернуть». Пока строки уходили, соседняя вставала ровно на место
    убранной, и второй щелчок двойного убирал и её.

    Пока файлы разбираются, окно уже открыто и показывает ход, если разбор
    затянулся: у сезона это секунда с лишним, и без окна «Добавить папку»
    выглядела несработавшей. Когда открыть, решает контроллер
    (`SLOW_LOOK_MS`), окно только показывает.
*/
AppDialog {
    id: root

    property var controller

    // Строки окна — свой снимок, а не привязка к контроллеру.
    //
    // Контроллер объявляет новый список раньше, чем зовёт окно, и окно,
    // привязанное к нему напрямую, собирало строки ДО того, как успевало
    // записать выборы: выпадающие списки брали выбор прошлого вопроса или
    // первую дорожку, а «Сохранить» отправляла новые. На экране дубляж —
    // сохраняется оригинал. Со своим снимком строки заводятся только после
    // выборов, и собираются уже с верными значениями.
    property var rows: []

    // Что выбрано в каждой строке: номер дорожки или -1.
    property var audioChosen: []
    property var subtitlesChosen: []
    // Какие строки оставлены: погашенная стоит на месте, выборы в ней целы.
    property var keep: []

    readonly property bool anyKept: root.keep.indexOf(true) >= 0

    // Файлы ещё разбираются: выбирать пока не из чего, окно показывает ход.
    property bool waiting: false

    // Сколько места может занять список. Пока идёт разбор, оно уже занято:
    // окно, выросшее вместе со строками, встаёт по центру заново, и
    // «Отмена» уезжает из-под руки на высоту списка.
    readonly property int listRoom: Theme.spacingHuge * 9
    // Окно открылось на разборе — держим это место до конца вопроса, даже
    // если строк оказалось меньше: иначе окно осело бы, и «Отмена» уехала
    // бы вверх.
    property bool wideOpen: false

    title: "Дорожки"
    iconName: Icons.check
    subtitle: "Что играть у каждого ролика"
    preferredWidth: 720
    closePolicy: Popup.NoAutoClose

    function show(target) {
        const clips = target.trackClips;
        const audio = [];
        const subtitles = [];
        const keep = [];
        for (let i = 0; i < clips.length; ++i) {
            // Что показать заранее, решает контроллер: у ролика, о котором
            // уже спрашивали, это прежний ответ, а не первая дорожка.
            audio.push(clips[i].chosenAudio);
            subtitles.push(clips[i].chosenSubtitles);
            keep.push(true);
        }
        // Порядок — вся суть: сначала выборы, потом строки. Строки
        // собираются в момент присваивания и читают выборы тут же.
        root.audioChosen = audio;
        root.subtitlesChosen = subtitles;
        root.keep = keep;
        root.wideOpen = root.visible && root.waiting;
        root.waiting = false;
        root.rows = clips;
        root.controller = target;
        root.open();
    }

    // Разбор затянулся: окно открывается сразу, строки придут в show().
    function wait(target) {
        root.keep = [];
        root.rows = [];
        root.waiting = true;
        root.wideOpen = true;
        root.controller = target;
        root.open();
    }

    // Вопрос закрыт, а окно всё ещё про него: разбор кончился и выбирать
    // оказалось не из чего. Окно чужого вопроса не трогаем.
    function settle(target) {
        if (root.controller === target && root.visible)
            root.close();
    }

    // Массив меняется целиком: правка по месту не будит привязки QML.
    function pickAudio(row, value) {
        const next = root.audioChosen.slice();
        next[row] = value;
        root.audioChosen = next;
    }

    function pickSubtitles(row, value) {
        const next = root.subtitlesChosen.slice();
        next[row] = value;
        root.subtitlesChosen = next;
    }

    // Строка не уходит, а гаснет: номера не сдвигаются, и выборы остаются
    // при своих роликах. Убрать ролик из дела или вернуть его решает
    // контроллер — окно только показывает.
    function toggleRow(row) {
        const next = root.keep.slice();
        next[row] = !next[row];
        root.keep = next;
        root.controller.keepTrackClip(row, next[row]);
    }

    ColumnLayout {
        width: parent ? parent.width : root.preferredWidth
        spacing: Theme.spacing

        Text {
            textFormat: Text.PlainText
            Layout.fillWidth: true
            Layout.leftMargin: Theme.spacingLarge
            Layout.rightMargin: Theme.spacingLarge
            wrapMode: Text.WordWrap
            text: "У каждого ролика свои дорожки: слева звук, справа субтитры. "
                  + "Пока не ответите, ролики не добавлены и ничего не играет. "
                  + "Лишнее можно убрать — файл на диске останется."
            font.family: Theme.fontFamily
            font.pixelSize: Theme.fontSmall
            color: Theme.textMuted
        }

        // Сезон из двенадцати серий в окно не помещается: список
        // прокручивается, кнопки остаются на месте.
        ScrollView {
            id: scroller
            objectName: "clipList"
            Layout.fillWidth: true
            Layout.leftMargin: Theme.spacingLarge
            Layout.rightMargin: Theme.spacingLarge
            Layout.preferredHeight: root.waiting || root.wideOpen
                                    ? root.listRoom
                                    : Math.min(rows.implicitHeight, root.listRoom)
            clip: true

            ColumnLayout {
                id: rows
                width: scroller.availableWidth
                spacing: Theme.spacingSmall

                // Ход разбора стоит на месте списка: так окно с первой
                // секунды той же высоты, что и со строками.
                ColumnLayout {
                    objectName: "lookProgress"
                    Layout.fillWidth: true
                    visible: root.waiting
                    spacing: Theme.spacingSmall

                    Text {
                        textFormat: Text.PlainText
                        Layout.fillWidth: true
                        text: root.controller ? root.controller.trackLookText : ""
                        elide: Text.ElideRight
                        font.family: Theme.fontFamily
                        font.pixelSize: Theme.fontSmall
                        color: Theme.textMuted
                    }

                    ProgressLine {
                        Layout.fillWidth: true
                        value: root.controller ? root.controller.trackLookShare : 0
                    }
                }

                Repeater {
                    id: clipRows
                    model: root.rows

                    delegate: ColumnLayout {
                        id: line
                        required property int index
                        required property var modelData
                        readonly property bool kept: root.keep[line.index] !== false

                        Layout.fillWidth: true
                        spacing: Theme.spacingTiny

                        RowLayout {
                            Layout.fillWidth: true
                            // Высота одна в обоих видах: «Вернуть» ниже
                            // квадратной кнопки, и строка бы подпрыгивала.
                            Layout.minimumHeight: dropButton.implicitHeight
                            spacing: Theme.spacingSmall

                            Text {
                                textFormat: Text.PlainText
                                Layout.fillWidth: true
                                text: line.modelData.title
                                elide: Text.ElideMiddle
                                font.family: Theme.fontFamily
                                font.pixelSize: Theme.fontSmall
                                color: line.kept ? Theme.text : Theme.textFaint
                            }

                            // Та же кнопка, что у строки плейлиста: «убрать»
                            // выглядит одинаково везде, где встречается.
                            IconButton {
                                id: dropButton
                                objectName: "dropClip"
                                visible: line.kept
                                iconName: Icons.remove
                                tooltip: "Не добавлять"
                                danger: true
                                onClicked: root.toggleRow(line.index)
                            }

                            // На том же месте и у того же края: второй щелчок
                            // двойного попадает сюда и отменяет первый.
                            AppButton {
                                objectName: "returnClip"
                                visible: !line.kept
                                text: "Вернуть"
                                iconName: Icons.retry
                                variant: "ghost"
                                compact: true
                                onClicked: root.toggleRow(line.index)
                            }
                        }

                        GridLayout {
                            Layout.fillWidth: true
                            // Погашенный ролик не выбирают: списки гаснут
                            // вместе со строкой, выбор в них остаётся.
                            enabled: line.kept
                            columns: width < 520 ? 1 : 2
                            columnSpacing: Theme.spacing
                            rowSpacing: Theme.spacingTiny

                            // Звук
                            AppComboBox {
                                objectName: "audioChoice"
                                Layout.fillWidth: true
                                visible: line.modelData.audio.length > 1
                                model: line.modelData.audio
                                textRole: "label"
                                valueRole: "value"
                                // Присваивание, а не привязка: список за
                                // время окна не меняется, а привязка,
                                // зовущая метод, всё равно замрёт на
                                // первом значении. Из своих выборов окна:
                                // там уже стоит прежний ответ (см. show()).
                                Component.onCompleted:
                                    currentIndex = indexOf(root.audioChosen[line.index])
                                onActivated: root.pickAudio(line.index, currentValue)
                            }

                            Text {
                                textFormat: Text.PlainText
                                Layout.fillWidth: true
                                visible: line.modelData.audio.length <= 1
                                text: line.modelData.audio.length === 1
                                      ? line.modelData.audio[0].label
                                      : "звука нет"
                                elide: Text.ElideRight
                                font.family: Theme.fontFamily
                                font.pixelSize: Theme.fontSmall
                                color: line.kept ? Theme.textMuted : Theme.textFaint
                            }

                            // Субтитры
                            AppComboBox {
                                objectName: "subtitleChoice"
                                Layout.fillWidth: true
                                visible: line.modelData.subtitles.length > 0
                                model: line.modelData.subtitles
                                textRole: "label"
                                valueRole: "value"
                                Component.onCompleted:
                                    currentIndex = indexOf(root.subtitlesChosen[line.index])
                                onActivated: root.pickSubtitles(line.index, currentValue)
                            }

                            Text {
                                textFormat: Text.PlainText
                                Layout.fillWidth: true
                                visible: line.modelData.subtitles.length === 0
                                text: "субтитров нет"
                                elide: Text.ElideRight
                                font.family: Theme.fontFamily
                                font.pixelSize: Theme.fontSmall
                                color: line.kept ? Theme.textMuted : Theme.textFaint
                            }
                        }
                    }
                }
            }
        }

        RowLayout {
            Layout.fillWidth: true
            Layout.margins: Theme.spacingLarge
            spacing: Theme.spacingSmall

            AppButton {
                text: "Отмена"
                variant: "danger"
                onClicked: {
                    root.controller.cancelTracks();
                    root.close();
                }
            }

            Item { Layout.fillWidth: true }

            AppButton {
                text: "Без субтитров"
                variant: "secondary"
                visible: !root.waiting
                enabled: root.anyKept
                onClicked: {
                    // Звук — выбранный в окне: «без субтитров» не значит
                    // «с первой озвучкой».
                    root.controller.refuseSubtitles(root.audioChosen);
                    root.close();
                }
            }

            AppButton {
                text: "Сохранить"
                variant: "primary"
                visible: !root.waiting
                enabled: root.anyKept
                onClicked: {
                    root.controller.chooseTracks(root.audioChosen, root.subtitlesChosen);
                    root.close();
                }
            }
        }
    }
}
