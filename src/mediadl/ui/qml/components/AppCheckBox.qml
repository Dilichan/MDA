import QtQuick
import QtQuick.Controls.Basic
import themes

CheckBox {
    id: control

    implicitHeight: 26
    font.family: Theme.fontFamily
    font.pixelSize: Theme.fontBody
    hoverEnabled: true
    spacing: Theme.spacingSmall

    // Метрики той же надписи, что стоит рядом. Нужны квадратику: строка
    // текста выше самих букв на подъём и спуск, и квадратик, честно
    // выровненный по середине строки, оказывается выше середины слова —
    // на глаз он «съезжает вверх». У Segoe UI Variable это полтора пикселя
    // при кегле 13, и человек это видит.
    FontMetrics {
        id: metrics
        font: control.font
    }

    // Середина строчных букв подписи в координатах самой галочки.
    readonly property real labelMiddle:
        control.topPadding
        + (control.availableHeight - metrics.height) / 2
        + metrics.ascent - metrics.xHeight / 2

    indicator: Rectangle {
        implicitWidth: 18
        implicitHeight: 18
        x: control.leftPadding
        // Без подписи равняться не на что: тогда просто по середине.
        y: control.text.length > 0
           ? Math.round(control.labelMiddle - height / 2)
           : Math.round((control.height - height) / 2)
        radius: Theme.radiusSmall - 2

        color: control.checked || control.checkState === Qt.PartiallyChecked
               ? Theme.accent
               : (control.hovered ? Theme.surfaceHover : Theme.surfaceAlt)
        border.width: control.activeFocus ? Theme.borderWidth * 2
                      : control.checked || control.checkState === Qt.PartiallyChecked
                        ? 0 : Theme.borderWidth
        border.color: control.activeFocus ? Theme.accent
                      : control.hovered ? Theme.borderStrong : Theme.border

        Behavior on color { ColorAnimation { duration: Theme.animFast } }

        AppIcon {
            anchors.centerIn: parent
            visible: control.checkState === Qt.Checked
            name: Icons.check
            size: 11
            color: Theme.contrastForeground(Theme.accent)
            scale: control.checkState === Qt.Checked ? 1 : 0.4
            Behavior on scale { NumberAnimation { duration: Theme.animFast; easing.type: Easing.OutBack } }
        }

        Rectangle {
            anchors.centerIn: parent
            visible: control.checkState === Qt.PartiallyChecked
            width: 9
            height: 2
            radius: height / 2
            color: Theme.contrastForeground(Theme.accent)
        }
    }

    contentItem: Text {
        textFormat: Text.PlainText
        text: control.text
        font: control.font
        color: control.enabled ? Theme.text : Theme.textFaint
        verticalAlignment: Text.AlignVCenter
        leftPadding: control.indicator.width + control.spacing
        elide: Text.ElideRight
    }
}
