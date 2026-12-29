import QtQuick
import themes

/*
    Переключатель сквозных кликов у окна плеера.

    Стоит рядом с «Играть» и «Показать окно», а не в блоке настроек окна:
    режим кликов переключают во время просмотра — окно поймало мышь,
    подвинули, вернули сквозной режим, — и искать его среди ползунков
    громкости и прозрачности неудобно.

    `controller` — playerController или watchController: окно у них одно
    и то же, и режим кликов тоже.
*/
AppButton {
    id: control

    required property var controller

    text: control.controller.clickThrough ? "Клики: сквозные" : "Клики: обычные"
    iconName: Icons.settings
    variant: "ghost"
    enabled: control.controller.playbackReady
    onClicked: control.controller.toggleClickThrough()
}
