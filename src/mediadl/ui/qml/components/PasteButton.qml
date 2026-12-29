import QtQuick
import themes

AppButton {
    property var targetField

    text: "Вставить"
    iconName: Icons.paste
    variant: "secondary"
    onClicked: {
        const value = clipboardController.currentText().trim();
        if (targetField && value.length > 0) {
            targetField.text = value;
            targetField.forceActiveFocus();
        }
    }
}
