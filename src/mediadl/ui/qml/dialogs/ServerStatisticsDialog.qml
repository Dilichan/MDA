import QtQuick
import QtQuick.Controls.Basic
import QtQuick.Layouts

import themes
import "../components"

/* One explicit SSH read, sharing the existing credentials and host-key flow. */
AppDialog {
    id: root

    property var installer
    property var preferences
    property var snapshot: ({})
    readonly property string logLevel: root.preferences && root.preferences.values
        && root.preferences.values.advanced
        ? root.preferences.values.advanced.log_level : "INFO"
    readonly property bool levelAllowed: logLevel === "INFO" || logLevel === "DEBUG"
    readonly property bool working: root.installer !== undefined && root.installer !== null
        && root.installer.busy

    title: "Статистика сервера"
    iconName: Icons.speed
    subtitle: "Состояние вашего VPS по защищённому SSH"
    preferredWidth: 680
    closePolicy: root.working ? Popup.NoAutoClose : Popup.CloseOnEscape

    function show(host) {
        if (root.working)
            return false;
        root.snapshot = ({});
        credentials.reset(host);
        progress.clear();
        open();
        credentials.passwordField.forceActiveFocus();
        return true;
    }

    onClosed: {
        credentials.clearPassword();
        root.snapshot = ({});
    }

    Connections {
        target: root.installer
        enabled: root.visible && root.installer !== undefined && root.installer !== null
        function onOwnerSnapshotReady(value) {
            credentials.clearPassword();
            root.snapshot = value;
        }
    }

    ColumnLayout {
        width: parent ? parent.width : root.preferredWidth
        spacing: Theme.spacing

        ScrollView {
            id: scroll
            Layout.fillWidth: true
            Layout.preferredHeight: Math.min(content.implicitHeight,
                Math.max(Theme.spacingHuge * 4,
                    (root.parent ? root.parent.height : 720) - Theme.spacingHuge * 6))
            contentWidth: availableWidth
            clip: true
            ScrollBar.vertical: AppScrollBar {}

            ColumnLayout {
                id: content
                width: scroll.availableWidth
                spacing: Theme.spacing

                Text {
                    textFormat: Text.PlainText
                    Layout.fillWidth: true
                    wrapMode: Text.WordWrap
                    text: root.levelAllowed
                        ? "Получите состояние сервера, сведения о месте и нагрузке."
                        : "Для снимка выберите INFO или DEBUG в настройках журналирования."
                    font.family: Theme.fontFamily
                    font.pixelSize: Theme.fontSmall
                    color: root.levelAllowed ? Theme.textMuted : Theme.text
                }

                SshCredentialsForm {
                    id: credentials
                    Layout.fillWidth: true
                    installer: root.installer
                }

                ProgressLog {
                    id: progress
                    Layout.fillWidth: true
                    busy: root.visible && root.working
                    installer: root.visible ? root.installer : null
                    secretField: credentials.passwordField
                }

                Text {
                    textFormat: Text.PlainText
                    Layout.fillWidth: true
                    visible: (root.snapshot.captured_utc || "").length > 0
                    text: "Время сервера: " + (root.snapshot.captured_utc || "")
                    wrapMode: Text.WordWrap
                    font.family: Theme.fontFamily
                    font.pixelSize: Theme.fontSmall
                    color: Theme.textMuted
                }

                Repeater {
                    model: root.snapshot.rows || []
                    delegate: ColumnLayout {
                        required property var modelData
                        readonly property bool permitted: modelData.requiredLevel === "DEBUG"
                            ? root.logLevel === "DEBUG" : root.levelAllowed
                        Layout.fillWidth: true
                        spacing: Theme.spacingTiny

                        RowLayout {
                            Layout.fillWidth: true
                            spacing: Theme.spacing
                            Text {
                                textFormat: Text.PlainText
                                Layout.fillWidth: true
                                Layout.preferredWidth: scroll.availableWidth / 2
                                text: modelData.label
                                wrapMode: Text.WordWrap
                                font.family: Theme.fontFamily
                                font.pixelSize: Theme.fontSmall
                                color: permitted && modelData.known ? Theme.text : Theme.textMuted
                            }
                            Text {
                                textFormat: Text.PlainText
                                Layout.fillWidth: true
                                Layout.preferredWidth: scroll.availableWidth / 2
                                text: permitted ? modelData.value : "Нужен " + modelData.requiredLevel
                                wrapMode: Text.WordWrap
                                horizontalAlignment: Text.AlignRight
                                font.family: Theme.monoFamily
                                font.pixelSize: Theme.fontSmall
                                color: permitted && modelData.known ? Theme.text : Theme.textMuted
                            }
                        }
                        Text {
                            textFormat: Text.PlainText
                            Layout.fillWidth: true
                            visible: (modelData.hint || "").length > 0
                            text: modelData.hint || ""
                            wrapMode: Text.WordWrap
                            font.family: Theme.fontFamily
                            font.pixelSize: Theme.fontTiny
                            color: Theme.textMuted
                        }
                    }
                }

                Text {
                    textFormat: Text.PlainText
                    Layout.fillWidth: true
                    wrapMode: Text.WordWrap
                    text: "Разовый снимок. Для обновления нажмите «Получить снимок» ещё раз."
                    font.family: Theme.fontFamily
                    font.pixelSize: Theme.fontSmall
                    color: Theme.textMuted
                }
            }
        }

        RowLayout {
            Layout.fillWidth: true
            Layout.topMargin: Theme.spacingSmall
            Layout.bottomMargin: Theme.spacingLarge
            spacing: Theme.spacingSmall
            Item { Layout.fillWidth: true }
            AppButton {
                text: "Закрыть"
                variant: "danger"
                enabled: !root.working
                onClicked: root.close()
            }
            AppButton {
                text: root.working ? "Читаю…" : "Получить снимок"
                iconName: Icons.refresh
                variant: "primary"
                enabled: !root.working && root.levelAllowed
                    && credentials.address.trim().length > 0 && credentials.password.length > 0
                onClicked: {
                    root.snapshot = ({});
                    progress.clear();
                    root.installer.inspectServer(credentials.address, credentials.user,
                        credentials.password, root.installer.defaultSshPort);
                }
            }
        }
    }
}
