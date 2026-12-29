import QtQuick
import themes

/*
    Тонкий индикатор прогресса. Поддерживает неопределённое состояние
    (бегущая полоса) для этапов, где процент неизвестен — например,
    объединение дорожек без сообщений о прогрессе.
*/
Item {
    id: root

    property real value: 0.0          // 0…1
    property bool indeterminate: false
    property color barColor: Theme.accent
    property int thickness: 5

    implicitHeight: thickness
    implicitWidth: 200

    /*
        Полосу действительно видно, и на неё смотрят.

        Плавность стоит шестидесяти кадров в секунду. Она оправдана, пока
        пользователь работает с окном, и не оправдана в остальных трёх
        случаях: страница закрыта, окно свёрнуто, окно позади другого
        приложения. Одного `visible` мало — у свёрнутого приложения
        элементы остаются видимыми, скрыто окно, а не они.

        Без плавности полоса не замирает, а идёт ступеньками — с той
        частотой, с какой приходят данные (см. `_REFRESH_BY_PACE`).
    */
    // Про окно спрашиваем Theme: там это условие одно на всё приложение.
    // Своё здесь только про сам элемент — скрытую полосу двигать незачем.
    readonly property bool visibleNow: root.visible && Theme.visibleNow

    Rectangle {
        id: track
        anchors.fill: parent
        radius: height / 2
        color: Theme.alpha(Theme.borderStrong, 0.55)
        clip: true

        // Определённый прогресс.
        Rectangle {
            visible: !root.indeterminate
            height: parent.height
            radius: height / 2
            width: parent.width * Math.max(0, Math.min(1, root.value))
            color: root.barColor

            /*
                Не анимируем обычный прогресс между каждым докладом.

                Данные приходят четыре раза в секунду, а прежняя анимация
                длилась 220 мс — почти до следующего доклада. Одна полоса
                поэтому держала render loop на 60 FPS и тратила до 9% ядра.
                Ступень в четверть секунды читается так же хорошо и не греет
                ноутбук. Неопределённый этап ниже остаётся плавным: там без
                движения нельзя отличить работу от зависания.
            */
            Behavior on color {
                enabled: root.visibleNow
                ColorAnimation { duration: Theme.animNormal }
            }
        }

        // Неопределённый прогресс.
        Rectangle {
            id: pulse
            visible: root.indeterminate
            height: parent.height
            width: parent.width * 0.32
            radius: height / 2
            color: root.barColor

            SequentialAnimation on x {
                running: root.indeterminate && root.visibleNow
                loops: Animation.Infinite
                NumberAnimation {
                    from: -pulse.width
                    to: track.width
                    duration: 1150
                    easing.type: Easing.InOutQuad
                }
            }
        }
    }
}
