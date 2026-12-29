import QtQuick
import QtQuick.Controls.Basic
import QtQuick.Layouts

import themes
import "components"

/*
    Окно ожидания. Одно на всё, что происходит до появления приложения:
    подготовку, обновление компонентов и сборку интерфейса.

    Экранов было три — пустота на несколько секунд, отдельное окно
    обновления и главное окно, — и первые две-три секунды человек не знал,
    запустилось ли хоть что-нибудь.

    Без рамки и без кнопок: закрывать его нечего, оно уходит само, когда
    главное окно готово.
*/
Window {
    id: root

    property var startup

    // Форма самого окна: под ним ничего не показывают, и оно не тянется.
    width: 460
    height: 240
    minimumWidth: width
    maximumWidth: width
    minimumHeight: height
    maximumHeight: height

    visible: true
    // Окно непрозрачное: прозрачность требует композитора, а приложение
    // запускают и по удалённому рабочему столу, и на программной
    // отрисовке — там от неё остаётся чёрный прямоугольник.
    color: Theme.background
    title: "MDA"
    flags: Qt.SplashScreen

    /*
        Уходит сразу, без угасания.

        Плавное угасание — это прозрачность окна, а её Windows делает
        через layered window поверх того же D3D11, которым рисует сцена:
        драйвер AMD падал с нарушением доступа ровно на этом переходе, и
        приложение уезжало на программную отрисовку. Главное окно к этому
        моменту уже нарисовано, так что человек видит приложение, а не
        пустоту.
    */
    function leave() {
        root.visible = false;
    }

    property bool finishing: false
    property real displayedShare: root.finishing ? 1 : (root.startup ? root.startup.share : 0)

    function finish() {
        if (root.finishing)
            return;
        root.finishing = true;
        Qt.callLater(holdCompleted);
    }

    function holdCompleted() {
        if (root.finishing && root.displayedShare >= 1 && !fillAnimation.running
                && !completedPause.running && root.visible)
            completedPause.start();
    }

    Behavior on displayedShare {
        NumberAnimation {
            id: fillAnimation
            duration: Theme.animSlow
            easing.type: Easing.OutCubic
            onRunningChanged: if (!running) root.holdCompleted()
        }
    }

    Timer {
        id: completedPause
        // Время на чтение результата, а не срок ожидания готовности.
        interval: 900
        onTriggered: root.leave()
    }

    // Фраза меняется по кругу: видно, что приложение живо, а не замерло.
    // Сами фразы — у контроллера, разметка их не сочиняет.
    property int phraseIndex: 0
    readonly property var phrases: root.startup ? root.startup.phrases : []

    Timer {
        // Читаемость текста не зависит от скорости анимаций оформления.
        interval: 4000
        running: root.visible && !root.finishing && root.phrases.length > 0
        repeat: true
        onTriggered: root.phraseIndex = (root.phraseIndex + 1) % root.phrases.length
    }

    Rectangle {
        anchors.fill: parent
        color: "transparent"
        border.color: Theme.border
        border.width: Theme.borderWidth

        ColumnLayout {
            anchors.fill: parent
            anchors.margins: Theme.spacingHuge
            spacing: Theme.spacingSmall

            RowLayout {
                Layout.fillWidth: true
                spacing: Theme.spacing

                BrandMark {
                    Layout.preferredWidth: 34
                    Layout.preferredHeight: 34
                }

                Text {
                    textFormat: Text.PlainText
                    Layout.fillWidth: true
                    text: "MDA"
                    font.family: Theme.fontFamily
                    font.pixelSize: Theme.fontTitle
                    font.bold: true
                    color: Theme.text
                }
            }

            Item { Layout.fillHeight: true }

            // Что происходит на самом деле.
            Text {
                textFormat: Text.PlainText
                Layout.fillWidth: true
                wrapMode: Text.WordWrap
                elide: Text.ElideRight
                maximumLineCount: 2
                text: root.startup ? root.startup.what : ""
                font.family: Theme.fontFamily
                font.pixelSize: Theme.fontBody
                color: Theme.text
            }

            // И чем занять глаза, пока это происходит.
            Text {
                textFormat: Text.PlainText
                Layout.fillWidth: true
                elide: Text.ElideRight
                text: root.phrases.length > 0 ? root.phrases[root.phraseIndex] : ""
                font.family: Theme.fontFamily
                font.pixelSize: Theme.fontSmall
                color: Theme.textMuted
            }

            ProgressBar {
                Layout.fillWidth: true
                Layout.topMargin: Theme.spacingSmall
                from: 0
                to: 1
                value: root.startup ? root.startup.share : 0

                background: Rectangle {
                    implicitHeight: 6
                    radius: Theme.radiusSmall
                    color: Theme.surfaceAlt
                }

                contentItem: Item {
                    Rectangle {
                        width: parent.width * root.displayedShare
                        height: 6
                        radius: Theme.radiusSmall
                        color: Theme.accent

                    }
                }
            }

            Text {
                textFormat: Text.PlainText
                visible: !root.startup || !root.startup.failed
                Layout.fillWidth: true
                text: "Приложение откроется само."
                font.family: Theme.fontFamily
                font.pixelSize: Theme.fontSmall
                color: Theme.textFaint
            }

            AppButton {
                visible: root.startup ? root.startup.failed : false
                Layout.alignment: Qt.AlignRight
                text: "Закрыть MDA"
                variant: "danger"
                onClicked: root.startup.requestExit()
            }
        }
    }
}
