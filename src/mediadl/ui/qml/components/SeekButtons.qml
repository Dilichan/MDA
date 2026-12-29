import QtQuick
import QtQuick.Layouts

import themes

/*
    Перемотка на десять секунд — обычными кнопками по краям под лентой.

    Знак — стрелка по кругу влево и вправо, подпись — «−10 сек» и
    «+10 сек». К этому виду пришли в три захода: сначала были подписи со
    стрелкой «назад» и галкой от выпадающих списков — вид получился
    случайным; потом круглые кнопки с одной стрелкой, и человек не понял,
    что они делают. Подпись нужна, а стрелка по кругу остаётся: она не
    путается с «предыдущий ролик» и «следующий».

    Шаг берётся у контроллера, а не пишется здесь числом: клавиши и кнопки
    обязаны отматывать одинаково, и подпись показывает тот же шаг.

    `controller` — playerController или watchController: перемотка у них
    разная (одному себе, в комнате всем сразу), а шаг общий.
*/
RowLayout {
    id: root

    required property var controller

    spacing: Theme.spacingSmall

    AppButton {
        objectName: "seekBackButton"
        text: "−" + root.controller.seekStep + " сек"
        iconName: Icons.seekBack
        variant: "secondary"
        onClicked: root.controller.seekBy(-root.controller.seekStep)
    }

    Item { Layout.fillWidth: true }

    AppButton {
        objectName: "seekForwardButton"
        text: "+" + root.controller.seekStep + " сек"
        iconName: Icons.seekForward
        variant: "secondary"
        onClicked: root.controller.seekBy(root.controller.seekStep)
    }
}
