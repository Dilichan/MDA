import QtQuick
import QtQuick.Layouts
import themes

/*
    Ненавязчивые уведомления внутри окна: подсказка о ссылке в буфере,
    результат операции, предупреждение. Стек снизу справа.
*/
Item {
    id: root

    property int maxVisible: 4
    property int defaultTimeout: 5000
    // Видно ли окно прямо сейчас, знает главное окно и говорит Theme.
    // Своя копия этого условия жила здесь и в `ProgressLine`, а правило
    // про анимации чинили один раз — во второй пришлось бы в трёх местах.
    readonly property bool visibleNow: Theme.visibleNow

    /*
        kind: info | success | warning | error | prompt
        Для kind == "prompt" показываются кнопки действия.
    */
    function show(message, kind, timeout, actionText, callback) {
        if (toastModel.count >= maxVisible)
            dismiss(0);
        toastModel.append({
            "message": message,
            "kind": kind !== undefined ? kind : "info",
            "timeout": timeout !== undefined ? timeout : root.defaultTimeout,
            "actionText": actionText !== undefined ? actionText : "",
            "token": ++root._token
        });
        if (callback !== undefined)
            root._callbacks[root._token] = callback;
    }

    function dismiss(index) {
        if (index < 0 || index >= toastModel.count)
            return;
        const token = toastModel.get(index).token;
        delete root._callbacks[token];
        toastModel.remove(index);
    }

    function info(message)    { show(message, "info"); }
    function success(message) { show(message, "success"); }
    function warning(message) { show(message, "warning", 8000); }
    function error(message)   { show(message, "error", 10000); }

    property int _token: 0
    property var _callbacks: ({})

    ListModel { id: toastModel }

    ColumnLayout {
        anchors.right: parent.right
        anchors.bottom: parent.bottom
        anchors.margins: Theme.spacingLarge
        spacing: Theme.spacingSmall
        width: Math.min(400, root.width - Theme.spacingLarge * 2)

        Repeater {
            model: toastModel

            delegate: Rectangle {
                id: toast
                required property int index
                required property string message
                required property string kind
                required property int timeout
                required property string actionText
                required property int token

                Layout.fillWidth: true
                Layout.preferredHeight: layout.implicitHeight + Theme.spacing * 2
                radius: Theme.radius
                color: Theme.elevated
                border.width: Theme.borderWidth
                border.color: Theme.alpha(toast.accentColor, 0.4)

                readonly property color accentColor: {
                    switch (toast.kind) {
                    case "success": return Theme.success;
                    case "warning": return Theme.warning;
                    case "error":   return Theme.danger;
                    case "prompt":  return Theme.accent;
                    default:        return Theme.info;
                    }
                }

                readonly property string iconName: {
                    switch (toast.kind) {
                    case "success": return Icons.success;
                    case "warning": return Icons.warning;
                    case "error":   return Icons.error;
                    case "prompt":  return Icons.link;
                    default:        return Icons.info;
                    }
                }

                readonly property bool hovered: hover.hovered

                HoverHandler { id: hover }

                // Полоса-акцент справа: уведомления приходят от правого
                // края экрана, и цветная кромка читается там же, где
                // взгляд уже находится.
                Rectangle {
                    anchors.right: parent.right
                    anchors.top: parent.top
                    anchors.bottom: parent.bottom
                    anchors.margins: 1
                    width: 3
                    radius: width / 2
                    color: toast.accentColor
                }

                RowLayout {
                    id: layout
                    anchors.fill: parent
                    anchors.margins: Theme.spacing
                    anchors.rightMargin: Theme.spacing + 4
                    spacing: Theme.spacingSmall

                    AppIcon {
                        Layout.alignment: Qt.AlignTop
                        name: toast.iconName
                        size: Theme.fontMedium
                        color: toast.accentColor
                    }

                    ColumnLayout {
                        Layout.fillWidth: true
                        spacing: Theme.spacingSmall

                        Text {
                            textFormat: Text.PlainText
                            Layout.fillWidth: true
                            text: toast.message
                            font.family: Theme.fontFamily
                            font.pixelSize: Theme.fontBody
                            color: Theme.text
                            wrapMode: Text.WordWrap
                        }

                        AppButton {
                            visible: toast.actionText.length > 0
                            text: toast.actionText
                            variant: "subtle"
                            compact: true
                            onClicked: {
                                const cb = root._callbacks[toast.token];
                                if (cb) cb();
                                root.dismiss(toast.index);
                            }
                        }
                    }

                    IconButton {
                        Layout.alignment: Qt.AlignTop
                        iconName: Icons.cancel
                        size: 24
                        tooltip: "Закрыть"
                        danger: true
                        onClicked: root.dismiss(toast.index)
                    }
                }

                // Появление и автоскрытие.
                opacity: 0
                x: 40
                Component.onCompleted: appear.start()

                ParallelAnimation {
                    id: appear
                    NumberAnimation { target: toast; property: "opacity"; to: 1; duration: Theme.animNormal }
                    NumberAnimation { target: toast; property: "x"; to: 0; duration: Theme.animSlow; easing.type: Easing.OutCubic }
                }

                Timer {
                    interval: toast.timeout
                    // Уведомление, пришедшее в трей или за другим окном,
                    // ждёт возвращения пользователя и не исчезает невидимым.
                    running: toast.timeout > 0 && root.visibleNow && !toast.hovered
                    onTriggered: root.dismiss(toast.index)
                }
            }
        }
    }
}
