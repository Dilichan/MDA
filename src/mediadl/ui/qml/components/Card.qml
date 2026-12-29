import QtQuick
import QtQuick.Effects
import themes

/*
    Карточка-поверхность: скруглённые углы, тонкая рамка, мягкая тень.
    Тень отключается свойством `elevated` — на длинных списках это важно
    для производительности.
*/
Rectangle {
    id: card

    property bool elevated: true
    property bool interactive: false
    property bool highlighted: false
    default property alias content: container.data

    // Qt Quick Software не исполняет шейдер MultiEffect. Если оставить
    // слой включённым, пропадает не только тень, а вся карточка вместе с
    // текстом и кнопками. В безопасном режиме остаётся обычная поверхность
    // без тени — содержимое важнее украшения.
    readonly property bool shadowAvailable: GraphicsInfo.api !== GraphicsInfo.Software

    radius: Theme.radiusLarge
    color: highlighted ? Theme.accentSoft : Theme.surface
    border.width: Theme.borderWidth
    border.color: highlighted ? Theme.alpha(Theme.accent, 0.45) : Theme.border

    Behavior on color { ColorAnimation { duration: Theme.animNormal } }
    Behavior on border.color { ColorAnimation { duration: Theme.animNormal } }

    layer.enabled: elevated && shadowAvailable
    layer.effect: MultiEffect {
        shadowEnabled: true
        shadowColor: Theme.shadow
        shadowBlur: Theme.shadowBlur
        shadowVerticalOffset: Theme.shadowOffset
        shadowHorizontalOffset: 0
        shadowOpacity: Theme.shadowOpacity
    }

    Item {
        id: container
        anchors.fill: parent
    }
}
