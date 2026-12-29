import QtQuick
import QtQuick.Controls.Basic
import QtQuick.Layouts

import themes
import "../components"

/*
    Серверы комнат: свои и чужие.

    Общего сервера у приложения нет. Каждый разворачивает свой на своём
    VPS и зовёт друзей ссылкой — поэтому серверам отведён раздел, а не
    строка в настройках: их несколько, у каждого своё имя, адрес и
    сертификат, и с каждым нужно что-то делать.

    На чистой установке список пуст. Это не поломка: пока сервер не
    добавлен, смотреть вместе не с кем.
*/
PageShell {
    id: page

    title: "Серверы"
    subtitle: watchController.servers.length === 0
              ? "Добавьте сервер по ссылке или установите свой"
              : "Выберите сервер для комнат"

    actions: [
        AppButton {
            text: "Проверить"
            iconName: Icons.refresh
            variant: "ghost"
            onClicked: watchController.refreshServerLoad()
        },
        AppButton {
            text: "Добавить"
            iconName: Icons.link
            variant: "secondary"
            onClicked: addServerDialog.show()
        },
        AppButton {
            text: "Установить"
            iconName: Icons.add
            variant: "primary"
            onClicked: installServerDialog.show()
        }
    ]

    // Пусто — значит человек здесь впервые. Тот же пустой экран, что и
    // на остальных страницах: одна заглушка на всё приложение.
    EmptyState {
        Layout.fillWidth: true
        Layout.fillHeight: true
        visible: watchController.servers.length === 0
        iconName: Icons.network
        title: "Серверов пока нет"
        description: "Добавьте ссылку друга или установите сервер на своём VPS."
        actionText: "Установить сервер"
        onActionTriggered: installServerDialog.show()
    }

    // Настоящий список, а не Repeater внутри ScrollView. При обновлении
    // QVariantList из Python старая связка иногда оставляла делегаты с
    // нулевой геометрией: счётчик показывал «1», а страница была пустой.
    // ListView сам владеет делегатами и пересчитывает их при смене модели.
    ListView {
        id: serverList
        Layout.fillWidth: true
        Layout.fillHeight: true
        visible: watchController.servers.length > 0
        model: watchController.servers
        spacing: Theme.spacing
        clip: true
        boundsBehavior: Flickable.StopAtBounds
        ScrollBar.vertical: AppScrollBar {}

        delegate: Card {
                required property var modelData

                objectName: "serverCard"
                width: serverList.width
                implicitHeight: rowLayout.implicitHeight + Theme.spacingLarge * 2
                elevated: false

                ColumnLayout {
                    id: rowLayout
                    anchors.left: parent.left
                    anchors.right: parent.right
                    anchors.top: parent.top
                    anchors.margins: Theme.spacingLarge
                    spacing: Theme.spacingSmall

                    RowLayout {
                        Layout.fillWidth: true
                        spacing: Theme.spacingSmall

                        AppIcon {
                            name: modelData.mine ? Icons.check : Icons.link
                            size: Theme.fontLarge
                            color: modelData.current ? Theme.accent : Theme.textMuted
                        }

                        Text {
                            textFormat: Text.PlainText
                            text: modelData.name
                            elide: Text.ElideRight
                            font.family: Theme.fontFamily
                            font.pixelSize: Theme.fontBody
                            color: Theme.text
                        }

                        Badge {
                            visible: modelData.current
                            text: "выбран"
                            accentColor: Theme.accent
                            filled: true
                        }

                        Badge {
                            visible: modelData.mine
                            text: "мой"
                            accentColor: Theme.success
                        }

                        // Про открытую связь молчать нельзя: всё, что
                        // смотрит комната, видно любому по дороге.
                        Badge {
                            visible: !modelData.secure
                            text: "без шифрования"
                            accentColor: Theme.warning
                        }

                        Item { Layout.fillWidth: true }
                    }

                    Text {
                        textFormat: Text.PlainText
                        Layout.fillWidth: true
                        text: modelData.url
                        elide: Text.ElideMiddle
                        font.family: Theme.monoFamily
                        font.pixelSize: Theme.fontSmall
                        color: Theme.textFaint
                    }

                    // Что с сервером — только у своего: хозяин вправе знать,
                    // кто на нём сидит и жив ли он вообще. Чужую машину об
                    // этом не спрашиваем.
                    //
                    // Строка приходит готовой. Собирать её здесь нельзя:
                    // молчащая машина и снятый сервер — разные советы
                    // человеку, и выбирает их контроллер по приговору.
                    Text {
                        textFormat: Text.PlainText
                        Layout.fillWidth: true
                        visible: modelData.mine && modelData.stateText.length > 0
                        text: modelData.stateText
                        wrapMode: Text.WordWrap
                        font.family: Theme.fontFamily
                        font.pixelSize: Theme.fontSmall
                        color: modelData.stateBad ? Theme.warning : Theme.textMuted
                    }

                    // Для выбранного сервера во время активной комнаты:
                    // её собственная квота и её ролики. Данные соседних
                    // комнат в эту модель сервер не присылает.
                    StorageUsage {
                        Layout.fillWidth: true
                        storage: modelData.storage
                    }

                    SettingsRow {
                        label: "Статистика просмотра вместе"
                        hint: "Сопоставлять время воспроизведения с участниками на этом сервере"
                              + (modelData.secure ? "" : ". Нужна защищённая связь.")
                        controlWidth: 40

                        AppSwitch {
                            objectName: "serverAnalyticsConsent"
                            Accessible.name: "Статистика просмотра вместе на сервере " + modelData.name
                            checked: modelData.analyticsConsent
                            enabled: modelData.secure
                            onToggled: watchController.setAnalyticsConsent(modelData.id, checked)
                        }
                    }

                    SettingsRow {
                        visible: modelData.analyticsConsent && settingsController.showAdvanced
                        label: "Псевдоним для повторных встреч"
                        hint: "Необязательно. Один псевдоним помогает узнавать повторные встречи на этом сервере."
                        controlWidth: 0

                        AppTextField {
                            id: analyticsPseudonym
                            property bool edited: false
                            objectName: "serverAnalyticsPseudonym"
                            Accessible.name: "Псевдоним для повторных встреч"
                            placeholderText: "Можно оставить пустым"
                            maximumLength: 64
                            onTextEdited: edited = true
                            onEditingFinished: {
                                const value = text;
                                const changed = edited && value !== modelData.analyticsPseudonym;
                                edited = false;
                                if (modelData.analyticsConsent && changed)
                                    watchController.setAnalyticsPseudonym(modelData.id, value);
                            }

                            Binding {
                                target: analyticsPseudonym
                                property: "text"
                                value: modelData.analyticsPseudonym || ""
                                when: !analyticsPseudonym.activeFocus && !analyticsPseudonym.edited
                                restoreMode: Binding.RestoreNone
                            }
                        }
                    }

                    Flow {
                        Layout.fillWidth: true
                        Layout.topMargin: Theme.spacingSmall
                        spacing: Theme.spacingSmall

                        AppButton {
                            text: "Обновить"
                            iconName: Icons.refresh
                            variant: "primary"
                            compact: true
                            visible: modelData.needsUpdate
                            onClicked: installServerDialog.showForUpdate(
                                modelData.id, modelData.host, modelData.name)
                        }

                        AppButton {
                            text: modelData.current ? "Выбран" : "Выбрать"
                            iconName: Icons.check
                            variant: "secondary"
                            compact: true
                            enabled: !modelData.current && !modelData.protocolMismatch
                            onClicked: watchController.selectServer(modelData.id)
                        }

                        AppButton {
                            text: "Копировать"
                            iconName: Icons.copy
                            variant: "ghost"
                            compact: true
                            enabled: !modelData.protocolMismatch
                            onClicked: {
                                watchController.selectServer(modelData.id);
                                clipboardController.setText(watchController.serverLink);
                            }
                        }

                        // Размер комнаты задавали при установке, а место
                        // кончается позже. Переставлять ради одного числа
                        // весь сервер незачем — и только на своей машине:
                        // до чужой приложению дела нет.
                        AppButton {
                            text: "Настройки"
                            iconName: Icons.settings
                            variant: "ghost"
                            compact: true
                            visible: modelData.mine
                            enabled: !modelData.protocolMismatch
                            onClicked: serverSettingsDialog.show(
                                modelData.id, modelData.host,
                                modelData.roomLimitMb, modelData.freeText)
                        }

                        AppButton {
                            text: "Логи"
                            iconName: Icons.download
                            variant: "ghost"
                            compact: true
                            visible: modelData.mine
                            onClicked: serverLogsDialog.show(modelData.host)
                        }

                        AppButton {
                            text: "Статистика"
                            iconName: Icons.speed
                            variant: "ghost"
                            compact: true
                            visible: modelData.mine
                            onClicked: serverStatisticsDialog.show(modelData.host)
                        }

                        AppButton {
                            text: modelData.diagnosticsSelected ? "Отключить отчёты"
                                  : modelData.diagnosticsConsent ? "Выбрать для отчётов"
                                  : "Диагностические отчёты"
                            iconName: Icons.network
                            variant: "ghost"
                            compact: true
                            visible: modelData.secure || modelData.diagnosticsConsent
                            onClicked: {
                                if (modelData.diagnosticsSelected)
                                    watchController.clearDiagnosticServer();
                                else if (modelData.diagnosticsConsent)
                                    watchController.selectDiagnosticServer(modelData.id);
                                else
                                    diagnosticConsentDialog.show(
                                        modelData.id, modelData.name, modelData.url, true);
                            }
                        }

                        // Одна кнопка, а не две. У своего сервера удалять
                        // его из списка отдельно незачем: он остаётся
                        // работать на VPS, а найти его больше нечем.
                        // Чужой удаляется только из списка — до чужой
                        // машины приложению дела нет.
                        AppButton {
                            text: modelData.mine ? "Удалить с VPS" : "Удалить"
                            iconName: Icons.remove
                            variant: "ghost"
                            compact: true
                            onClicked: {
                                if (modelData.mine)
                                    removeServerDialog.show(
                                        modelData.id, modelData.host, modelData.name);
                                else
                                    watchController.removeServer(modelData.id);
                            }
                        }
                    }
                }
        }
    }
}
