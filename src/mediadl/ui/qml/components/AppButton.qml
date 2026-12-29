import QtQuick
import QtQuick.Controls.Basic
import themes

/*
    Кнопка приложения. Варианты: primary, secondary, ghost, danger, subtle.
*/
Button {
    id: control

    property string variant: "primary"
    property string iconName: ""
    property int iconSize: Math.round(Theme.fontMedium * 1.05)
    property bool compact: false

    implicitHeight: compact ? 32 : Theme.controlHeight
    implicitWidth: Math.max(compact ? 72 : 96, contentRow.implicitWidth + Theme.spacingLarge * 2)
    padding: 0
    hoverEnabled: true
    font.family: Theme.fontFamily
    font.pixelSize: compact ? Theme.fontSmall : Theme.fontBody
    font.weight: variant === "primary" ? Theme.weightBold : Theme.weightMedium

    // Цвет заливки. Сравнивать цвет со строкой нельзя ни `!==`, ни `!=`:
    // QML не приводит одно к другому, и такое сравнение всегда истинно.
    // Из-за одной такой строки все залитые кнопки приложения оставались
    // прозрачными: и «Создать комнату», и «Поставить свой» выглядели
    // надписью без кнопки.
    readonly property color _base: {
        switch (variant) {
        case "primary":   return Theme.accent;
        case "danger":    return Theme.danger;
        case "secondary": return Theme.surfaceAlt;
        case "subtle":    return Theme.accentSoft;
        default:          return "transparent";
        }
    }

    // На залитой кнопке цвет подписи считается от её же фона: акцент
    // выбирает пользователь, и на жёлтом или светло-зелёном фиксированный
    // белый превращал кнопку в белое пятно.
    readonly property color _fg: {
        switch (variant) {
        case "primary": return Theme.contrastForeground(control._base);
        case "danger":  return Theme.contrastForeground(control._base);
        case "subtle":  return Theme.accent;
        case "ghost":   return Theme.textMuted;
        default:        return Theme.text;
        }
    }

    background: Rectangle {
        radius: Theme.radius
        color: {
            if (!control.enabled)
                return control.variant === "ghost" ? "transparent" : Theme.alpha(Theme.borderStrong, 0.35);
            if (control.pressed)
                return control.variant === "primary" || control.variant === "danger"
                    ? Qt.darker(control._base, 1.15)
                    : Theme.surfaceHover;
            if (control.hovered)
                return control.variant === "primary" || control.variant === "danger"
                    ? Qt.lighter(control._base, 1.1)
                    : (control.variant === "ghost" ? Theme.surfaceAlt : Theme.surfaceHover);
            return control._base;
        }

        border.width: control.activeFocus ? Theme.borderWidth * 2
                      : control.variant === "secondary" ? Theme.borderWidth : 0
        border.color: control.activeFocus ? Theme.accent : Theme.border

        scale: control.pressed ? 0.985 : 1.0
    }

    contentItem: Item {
        implicitWidth: contentRow.implicitWidth
        implicitHeight: contentRow.implicitHeight

        Row {
            id: contentRow
            anchors.centerIn: parent
            spacing: control.text.length > 0 && control.iconName.length > 0 ? Theme.spacingSmall : 0

            AppIcon {
                anchors.verticalCenter: parent.verticalCenter
                name: control.iconName
                size: control.iconSize
                color: control.enabled ? control._fg : Theme.textFaint
            }

            Text {
                textFormat: Text.PlainText
                visible: control.text.length > 0
                anchors.verticalCenter: parent.verticalCenter
                text: control.text
                font: control.font
                color: control.enabled ? control._fg : Theme.textFaint
            }
        }
    }
}
