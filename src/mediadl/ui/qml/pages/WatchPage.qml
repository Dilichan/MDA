import QtQuick
import QtQuick.Controls.Basic
import QtQuick.Dialogs
import QtQuick.Layouts

import themes
import "../components"

/*
    Совместный просмотр: комната, участники, ролик и оверлей.

    Видео показывается не здесь, а в отдельном окне поверх остальных —
    смотрят во время игры, и мышь занята. Поэтому на этой странице только
    то, что настраивают до начала: код комнаты, ссылка и оверлей.
*/
PageShell {
    id: page

    readonly property bool ready: watchController.playerAvailable
    readonly property bool active: watchController.inRoom
    // В комнате включён ролик. От этого зависят две части страницы:
    // «Что смотрим» и блоки своей копии под кнопками.
    readonly property bool hasClip: watchController.sourceTitle.length > 0
    readonly property string removableMediaUrl:
        typeof appController !== "undefined" ? appController.removableMediaUrl : ""

    function enqueueLink() {
        if (watchController.queueLink(linkField.text))
            linkField.text = "";
    }

    function watchLinkNow() {
        if (watchController.setSource(linkField.text))
            linkField.text = "";
    }

    title: "Комнаты"
    subtitle: page.active
              ? (watchController.roomPrivate ? "Приватная" : "Публичная") + " комната · " +
                watchController.memberCount + " из " + watchController.maxMembers +
                (watchController.isHost ? " · вы хозяин" : "")
              : "Смотрите одно видео одновременно с друзьями"

    actions: [
        AppButton {
            text: "Выйти"
            iconName: Icons.cancel
            variant: "danger"
            compact: true
            visible: page.active
            onClicked: watchController.leaveRoom()
        },
        AppButton {
            text: "Обновить"
            iconName: Icons.refresh
            variant: "ghost"
            compact: true
            visible: !page.active && watchController.serverCount > 0
            onClicked: watchController.refreshServerLoad()
        }
    ]

    PageScroll {
        contentSpacing: Theme.spacing
        // ---------------------------------------------------- нет проигрывателя

        Card {
            Layout.fillWidth: true
            Layout.preferredHeight: missingLayout.implicitHeight + Theme.spacing * 2
            visible: !page.ready

            RowLayout {
                id: missingLayout
                anchors.fill: parent
                anchors.margins: Theme.spacing
                spacing: Theme.spacing

                AppIcon {
                    name: Icons.error
                    size: Theme.fontLarge
                    color: Theme.danger
                }

                Text {
                    textFormat: Text.PlainText
                    Layout.fillWidth: true
                    wrapMode: Text.WordWrap
                    font.family: Theme.fontFamily
                    font.pixelSize: Theme.fontBody
                    color: Theme.text
                    text: watchController.noPlayerText
                }
            }
        }

        // ---------------------------------------------------- вход в комнату

        Card {
            objectName: "roomDiscoveryCard"
            Layout.fillWidth: true
            Layout.preferredHeight: joinLayout.implicitHeight + Theme.spacing * 2
            visible: page.ready && !page.active && watchController.serverUrl.length > 0

            ColumnLayout {
                id: joinLayout
                anchors.left: parent.left
                anchors.right: parent.right
                anchors.top: parent.top
                anchors.margins: Theme.spacing
                spacing: Theme.spacing

                Text {
                    textFormat: Text.PlainText
                    // Без fillWidth и переноса строка занимает всю свою длину
                    // и раздувает колонку шире карточки: на узком окне за
                    // край уезжала не она, а кнопки под ней.
                    Layout.fillWidth: true
                    wrapMode: Text.WordWrap
                    text: "Открытые комнаты на ваших серверах"
                    font.family: Theme.fontFamily
                    font.pixelSize: Theme.fontBody
                    color: Theme.textMuted
                }

                Flow {
                    Layout.fillWidth: true
                    Layout.preferredHeight: childrenRect.height
                    spacing: Theme.spacingSmall

                    Text {
                        textFormat: Text.PlainText
                        text: watchController.publicRoomCount === 0
                              ? "Пока никто не создал открытую комнату"
                              : "Доступно: " + watchController.publicRoomCount
                        font.family: Theme.fontFamily
                        font.pixelSize: Theme.fontSmall
                        color: Theme.textMuted
                        height: parent.children[0].height
                        verticalAlignment: Text.AlignVCenter
                    }
                }

                AppSwitch {
                    Layout.fillWidth: true
                    text: "Создать приватную комнату"
                    checked: watchController.roomPrivate === true
                    onToggled: watchController.setRoomPrivate(checked)
                }

                Text {
                    textFormat: Text.PlainText
                    Layout.fillWidth: true
                    wrapMode: Text.WordWrap
                    text: "Приватная комната не появится в списке, а её случайный код станет паролем."
                    font.family: Theme.fontFamily
                    font.pixelSize: Theme.fontSmall
                    color: Theme.textMuted
                }

                AppButton {
                    text: watchController.roomPrivate
                          ? "Создать приватную комнату"
                          : "Создать открытую комнату"
                    iconName: Icons.add
                    variant: "primary"
                    onClicked: watchController.createRoom()
                }

                Repeater {
                    model: watchController.publicRooms

                    delegate: Card {
                        required property var modelData

                        objectName: "publicRoomCard"

                        Layout.fillWidth: true
                        Layout.preferredHeight: publicRoomLayout.implicitHeight + Theme.spacing * 2
                        elevated: false

                        RowLayout {
                            id: publicRoomLayout
                            anchors.fill: parent
                            anchors.margins: Theme.spacing
                            spacing: Theme.spacing

                            AppIcon {
                                name: Icons.rooms
                                size: Theme.fontLarge
                                color: Theme.accent
                            }

                            ColumnLayout {
                                Layout.fillWidth: true
                                spacing: Theme.spacingTiny

                                Text {
                                    textFormat: Text.PlainText
                                    Layout.fillWidth: true
                                    text: modelData.name
                                    elide: Text.ElideRight
                                    font.family: Theme.fontFamily
                                    font.pixelSize: Theme.fontBody
                                    font.bold: true
                                    color: Theme.text
                                }

                                Text {
                                    textFormat: Text.PlainText
                                    Layout.fillWidth: true
                                    text: modelData.serverName + " · участников " +
                                          modelData.participantText + " · " + modelData.storageText
                                    elide: Text.ElideRight
                                    font.family: Theme.fontFamily
                                    font.pixelSize: Theme.fontSmall
                                    color: Theme.textMuted
                                }

                                Text {
                                    textFormat: Text.PlainText
                                    Layout.fillWidth: true
                                    visible: modelData.title.length > 0
                                    text: "Смотрят: " + modelData.title
                                    elide: Text.ElideRight
                                    font.family: Theme.fontFamily
                                    font.pixelSize: Theme.fontSmall
                                    color: Theme.textMuted
                                }
                            }

                            AppButton {
                                text: modelData.full ? "Заполнена" : "Войти"
                                iconName: Icons.rooms
                                variant: "secondary"
                                enabled: !modelData.full
                                onClicked: watchController.joinPublicRoom(
                                    modelData.serverId, modelData.code)
                            }
                        }
                    }
                }

                Text {
                    textFormat: Text.PlainText
                    Layout.fillWidth: true
                    text: "Приватная комната"
                    font.family: Theme.fontFamily
                    font.pixelSize: Theme.fontBody
                    font.bold: true
                    color: Theme.text
                }

                Text {
                    textFormat: Text.PlainText
                    Layout.fillWidth: true
                    wrapMode: Text.WordWrap
                    text: "Введите пароль комнаты, который прислал хозяин. Приватные комнаты в списке не показываются."
                    font.family: Theme.fontFamily
                    font.pixelSize: Theme.fontSmall
                    color: Theme.textMuted
                }

                Flow {
                    Layout.fillWidth: true
                    Layout.preferredHeight: childrenRect.height
                    spacing: Theme.spacingSmall

                    AppTextField {
                        id: codeField
                        width: 200
                        iconName: Icons.lock
                        placeholderText: "Пароль: ACD-34F"
                        text: watchController.lastRoomCode
                        onAccepted: watchController.joinRoom(text)
                    }

                    PasteButton {
                        objectName: "roomPaste"
                        targetField: codeField
                    }

                    AppButton {
                        text: "Войти в приватную"
                        iconName: Icons.link
                        variant: "secondary"
                        enabled: codeField.text.length > 0
                        onClicked: watchController.joinRoom(codeField.text)
                    }

                }

            }
        }

        // ---------------------------------------------------- комната

        Card {
            Layout.fillWidth: true
            Layout.preferredHeight: roomLayout.implicitHeight + Theme.spacing * 2
            visible: page.active

            ColumnLayout {
                id: roomLayout
                anchors.left: parent.left
                anchors.right: parent.right
                anchors.top: parent.top
                anchors.margins: Theme.spacing
                spacing: Theme.spacing

                // Код нужен только приватной комнате: для открытой вход
                // выполняется карточкой и показывать технический адрес незачем.
                RowLayout {
                    objectName: "roomHeader"
                    Layout.fillWidth: true
                    spacing: Theme.spacing

                    Text {
                        textFormat: Text.PlainText
                        visible: watchController.roomPrivate === true
                        text: "Пароль " + watchController.roomCode
                        font.family: Theme.displayFamily
                        font.pixelSize: Theme.fontDisplay
                        font.letterSpacing: 4
                        font.bold: true
                        color: Theme.accent
                    }

                    AppButton {
                        text: "Копировать пароль"
                        iconName: Icons.copy
                        variant: "ghost"
                        compact: true
                        visible: watchController.roomPrivate === true
                        onClicked: clipboardController.setText(watchController.roomCode)
                    }

                    AppButton {
                        text: "Копировать сервер"
                        iconName: Icons.link
                        variant: "ghost"
                        compact: true
                        enabled: watchController.serverLink.length > 0
                        onClicked: clipboardController.setText(watchController.serverLink)
                    }

                    Item { Layout.fillWidth: true }

                    Badge {
                        text: watchController.status
                        accentColor: watchController.connected ? Theme.success : Theme.warning
                        filled: true
                    }
                }

                // Участники: у каждого видно, скачал ли он ролик и можно ли
                // ему перематывать. Права раздаёт хозяин — тут же, галочкой.
                ColumnLayout {
                    Layout.fillWidth: true
                    spacing: Theme.spacingTiny

                    Repeater {
                        model: watchController.members

                        delegate: RowLayout {
                            required property var modelData

                            Layout.fillWidth: true
                            spacing: Theme.spacingSmall

                            Badge {
                                text: modelData.name + (modelData.host ? " · хозяин" : "")
                                accentColor: modelData.host ? Theme.accent : Theme.textMuted
                                filled: modelData.host
                            }

                            // Слова собирает контроллер: их выбор зависит и
                            // от очереди комнаты, а не только от состояния
                            // участника. Пока разметка решала сама, «скачивает»
                            // доставалось всем, кто ещё не начал, — а не начать
                            // можно потому, что качать нечего.
                            Text {
                                textFormat: Text.PlainText
                                Layout.fillWidth: true
                                text: modelData.statusText
                                elide: Text.ElideRight
                                font.family: Theme.fontFamily
                                font.pixelSize: Theme.fontSmall
                                color: modelData.statusTone === "warning" ? Theme.warning
                                     : modelData.statusTone === "success" ? Theme.success
                                     : Theme.textMuted
                            }

                            // Управление — это старт, стоп и перемотка:
                            // всё, что двигает просмотр всей комнаты. Одно
                            // право на всё, потому что делить их не за что.
                            AppCheckBox {
                                visible: watchController.isHost && !modelData.host
                                text: "управление"
                                checked: modelData.canControl
                                onToggled: watchController.grantControl(modelData.id, checked)
                                ToolTip.visible: hovered
                                ToolTip.delay: 400
                                ToolTip.text: "Разрешить ставить на паузу, продолжать и перематывать всей комнате"
                            }
                        }
                    }
                }
            }
        }

        // Управление текущим просмотром всегда сразу под шапкой комнаты.
        // Очередь меняется сама и больше не сдвигает «Играть» из-под руки.
        Loader {
            Layout.fillWidth: true
            Layout.preferredHeight: item ? item.implicitHeight : 0
            active: page.active
            visible: active
            sourceComponent: watchingCard
        }

        // ---------------------------------------------------- очередь
        //
        // После управления текущим роликом: очередь меняется сама — серия
        // ушла, своё видео подготовилось, освободилось место, — и не должна
        // сдвигать главную кнопку во время просмотра.

        Card {
            Layout.fillWidth: true
            Layout.preferredHeight: queueLayout.implicitHeight + Theme.spacing * 2
            visible: page.active

            ColumnLayout {
                id: queueLayout
                anchors.left: parent.left
                anchors.right: parent.right
                anchors.top: parent.top
                anchors.margins: Theme.spacing
                spacing: Theme.spacing

                // Место видят все участники. Здесь только квота этой
                // комнаты и её ролики; чужие комнаты сервер не присылает.
                StorageUsage {
                    Layout.fillWidth: true
                    storage: watchController.serverStorage
                }

                // Очередь общая: ролики приносит любой участник.
                AppSwitch {
                    Layout.fillWidth: true
                    text: "Разрешить загрузку 1440p"
                    checked: settingsController.values.watch.allow_1440p
                    onToggled: settingsController.set("watch.allow_1440p", checked)
                }

                AppSwitch {
                    Layout.fillWidth: true
                    text: "Приватная комната"
                    checked: watchController.roomPrivate === true
                    enabled: watchController.isHost && watchController.connected
                    onToggled: watchController.setRoomPrivate(checked)
                }

                Text {
                    textFormat: Text.PlainText
                    Layout.fillWidth: true
                    text: watchController.roomPrivate
                          ? "Комната скрыта из общего списка. Код выше работает как пароль."
                          : "Комната видна всем, кто добавил этот сервер. Вход выполняется без кода."
                    wrapMode: Text.WordWrap
                    font.family: Theme.fontFamily
                    font.pixelSize: Theme.fontSmall
                    color: Theme.textMuted
                }

                Text {
                    textFormat: Text.PlainText
                    Layout.fillWidth: true
                    text: "Для следующих загрузок и своих файлов. Качество зависит от места на сервере. Уже готовые файлы комнаты не пережимаются."
                    wrapMode: Text.WordWrap
                    font.family: Theme.fontFamily
                    font.pixelSize: Theme.fontSmall
                    color: Theme.textMuted
                }

                RowLayout {
                    Layout.fillWidth: true
                    spacing: Theme.spacingSmall

                    AppTextField {
                        id: linkField
                        Layout.fillWidth: true
                        iconName: Icons.link
                        placeholderText: "Ссылка на видео"
                        onAccepted: page.enqueueLink()
                    }

                    AppButton {
                        text: "В очередь"
                        iconName: Icons.add
                        variant: "secondary"
                        enabled: watchController.connected && linkField.text.trim().length > 0
                        onClicked: page.enqueueLink()
                    }

                    AppButton {
                        text: "Смотреть сейчас"
                        iconName: Icons.play
                        variant: "primary"
                        visible: watchController.isHost
                        enabled: watchController.connected && linkField.text.trim().length > 0
                        onClicked: page.watchLinkNow()
                    }
                }

                RowLayout {
                    Layout.fillWidth: true
                    spacing: Theme.spacingSmall

                    AppButton {
                        text: watchController.publishing ? "Подготовка…" : "Добавить файл"
                        iconName: Icons.folder
                        variant: "secondary"
                        enabled: watchController.connected && !watchController.publishing
                        onClicked: personalVideoDialog.open()
                    }

                    // Сезон целиком: каждая серия встаёт отдельной строкой,
                    // а готовятся они по одной — место в комнате одно.
                    AppButton {
                        text: "Папка"
                        iconName: Icons.folder
                        variant: "secondary"
                        enabled: watchController.connected && !watchController.publishing
                        onClicked: personalFolderDialog.open()
                    }

                    AppButton {
                        text: "SD-карта"
                        iconName: Icons.folder
                        variant: "secondary"
                        visible: page.removableMediaUrl.length > 0
                        enabled: watchController.connected && !watchController.publishing
                        onClicked: {
                            personalFolderDialog.currentFolder = page.removableMediaUrl
                            personalFolderDialog.open()
                        }
                    }

                    // Снимает текущий свой ролик и остаток своей очереди
                    // одним нажатием. Комната выбирает следующий готовый.
                    AppButton {
                        text: "Убрать мои"
                        iconName: Icons.remove
                        variant: "ghost"
                        enabled: watchController.connected && watchController.hasMyItems
                        onClicked: watchController.clearMyQueue()
                    }

                    AppComboBox {
                        id: folderOrderBox
                        width: 200
                        enabled: watchController.connected
                        model: watchController.folderOrders
                        textRole: "label"
                        valueRole: "value"
                        onActivated: watchController.setFolderOrder(currentValue)
                        Component.onCompleted:
                            currentIndex = indexOf(watchController.folderOrder)
                    }

                    Text {
                        textFormat: Text.PlainText
                        Layout.fillWidth: true
                        wrapMode: Text.WordWrap
                        text: "Файл готовится заранее и отправится, когда освободится место. " +
                              "Из папки берутся видео без вложенных, по одному."
                        font.family: Theme.fontFamily
                        font.pixelSize: Theme.fontSmall
                        color: Theme.textMuted
                    }
                }

                ColumnLayout {
                    Layout.fillWidth: true
                    spacing: Theme.spacingSmall
                    visible: watchController.publishing

                    Text {
                        textFormat: Text.PlainText
                        Layout.fillWidth: true
                        text: watchController.publishingStage +
                              (watchController.publishingProgress >= 0
                               ? " · " + Math.round(watchController.publishingProgress * 100) + " %"
                               : "")
                        font.family: Theme.fontFamily
                        font.pixelSize: Theme.fontSmall
                        color: Theme.accent
                    }

                    ProgressLine {
                        Layout.fillWidth: true
                        value: watchController.publishingProgress
                        indeterminate: watchController.publishingProgress < 0
                    }
                }

                // Очередь роликов.
                ColumnLayout {
                    Layout.fillWidth: true
                    spacing: Theme.spacingSmall
                    visible: watchController.queueCount > 0

                    RowLayout {
                        Layout.fillWidth: true
                        spacing: Theme.spacingSmall

                        Text {
                            textFormat: Text.PlainText
                            Layout.fillWidth: true
                            text: "Дальше в очереди · " + watchController.queueCount
                            font.family: Theme.fontFamily
                            font.pixelSize: Theme.fontSmall
                            color: Theme.textMuted
                        }

                        // Первый готовый ролик сервер сам отдаёт участникам
                        // для скачивания. Кнопка нужна только для перехода
                        // от уже выбранного ролика к следующему.
                        AppButton {
                            text: "Следующий"
                            iconName: Icons.play
                            variant: "secondary"
                            visible: watchController.isHost && watchController.nowPlaying
                            enabled: watchController.hasNext
                            onClicked: watchController.playNext()
                        }
                    }

                    Repeater {
                        model: watchController.queue

                        delegate: PlaylistRow {
                            required property var modelData

                            Layout.fillWidth: true
                            title: modelData.title
                            isLink: modelData.isLink
                            // Очередь общая: первый ролик выбирает сервер,
                            // последующие переключает хозяин.
                            playable: false
                            removable: modelData.mine || watchController.isHost
                            // Слова собирает контроллер — там же, где подпись
                            // участника: два словаря на одни состояния
                            // разъезжаются в первый же вечер.
                            detail: modelData.detailText
                            onRemoveRequested: watchController.removeFromQueue(modelData.id)
                        }
                    }
                }

                Text {
                    textFormat: Text.PlainText
                    Layout.fillWidth: true
                    visible: !watchController.isHost
                    wrapMode: Text.WordWrap
                    text: "Что смотреть сейчас, решает хозяин комнаты. Ваши ролики он увидит в очереди."
                    font.family: Theme.fontFamily
                    font.pixelSize: Theme.fontSmall
                    color: Theme.textMuted
                }
            }
        }

        // Карточка объявлена один раз, а Loader выше ставит её перед
        // очередью. Component сам места в ColumnLayout не занимает.
        Component {
            id: watchingCard

            Card {
                implicitHeight: watchingLayout.implicitHeight + Theme.spacing * 2
                visible: page.active

                ColumnLayout {
                    id: watchingLayout
                    anchors.left: parent.left
                    anchors.right: parent.right
                    anchors.top: parent.top
                    anchors.margins: Theme.spacing
                    spacing: Theme.spacing

                // Что смотрим. Блок держит место и без ролика: иначе с
                // началом ролика он появлялся над кнопками и сдвигал их.
                ColumnLayout {
                    Layout.fillWidth: true
                    spacing: Theme.spacingSmall

                    // Высота кнопки «Убрать» — и когда кнопки нет: она
                    // появляется вместе с роликом.
                    RowLayout {
                        Layout.fillWidth: true
                        Layout.minimumHeight: dropClip.implicitHeight
                        spacing: Theme.spacingSmall

                        Text {
                            textFormat: Text.PlainText
                            Layout.fillWidth: true
                            text: page.hasClip ? watchController.sourceTitle
                                               : "Пока ничего не смотрим"
                            elide: Text.ElideRight
                            font.family: Theme.fontFamily
                            font.pixelSize: Theme.fontBody
                            color: page.hasClip ? Theme.text : Theme.textMuted
                        }

                        // Ролик по ссылке в очереди не лежит, и убрать его
                        // было нечем: «Следующий» на пустой очереди ничего
                        // не делает.
                        IconButton {
                            id: dropClip
                            visible: watchController.isHost && watchController.nowPlaying
                            iconName: Icons.remove
                            tooltip: "Убрать ролик у всех"
                            danger: true
                            onClicked: watchController.clearSource()
                        }
                    }

                    // Расхождение с комнатой то появляется, то пропадает.
                    // Строка держит место всегда — иначе всё ниже прыгало
                    // бы на её высоту.
                    StatusLine {
                        Layout.fillWidth: true
                        text: watchController.driftText
                    }

                    // Полоса буферизации держит место так же. Сама она
                    // прячется целиком, а не прозрачностью: спрятанная,
                    // она перестаёт и двигаться (`ProgressLine.visibleNow`).
                    Item {
                        Layout.fillWidth: true
                        implicitHeight: bufferingBar.implicitHeight

                        ProgressLine {
                            id: bufferingBar
                            anchors.fill: parent
                            visible: watchController.buffering
                            indeterminate: true
                        }
                    }

                    StatusLine {
                        Layout.fillWidth: true
                        text: watchController.bufferingText
                        color: Theme.accent
                    }
                }

                Flow {
                    Layout.fillWidth: true
                    Layout.preferredHeight: childrenRect.height
                    spacing: Theme.spacingSmall

                    AppButton {
                        text: watchController.roomRunning ? "Пауза" : "Играть"
                        iconName: watchController.roomRunning ? Icons.pause : Icons.play
                        variant: "primary"
                        // Ждём всех: пока хоть один качает, запускать рано —
                        // он всё равно не увидит начала. Остановить же можно
                        // всегда, и назначенный после перемотки запуск тоже.
                        // Право одно на всё: хозяин и тот, кому он выдал
                        // управление.
                        enabled: watchController.canControl && watchController.connected
                                 && (watchController.playbackReady
                                     || watchController.controlWithoutClip)
                                 && (watchController.everyoneReady || watchController.roomRunning)
                        onClicked: watchController.togglePlayback()
                    }

                    AppButton {
                        text: watchController.overlayVisible ? "Спрятать окно" : "Показать окно"
                        iconName: Icons.video
                        variant: "secondary"
                        enabled: watchController.playbackReady
                        onClicked: watchController.toggleOverlay()
                    }

                    // Режим кликов переключают во время просмотра, а не
                    // среди ползунков громкости и прозрачности.
                    AppButton {
                        text: watchController.fullScreen ? "Из полного экрана" : "На весь экран"
                        iconName: Icons.video
                        variant: "secondary"
                        enabled: watchController.playbackReady
                        onClicked: watchController.toggleFullScreen()
                    }

                    ClickThroughButton { controller: watchController }
                }

                // Лента и кнопки ±10 с — один блок: перематывать нечего,
                // значит не должно быть ни того, ни другого. Право у них
                // тоже общее — перемотка в комнате двигает всех сразу.
                PlaybackBar {
                    Layout.fillWidth: true
                    controller: watchController
                    clipOpen: watchController.clipOpen
                    position: watchController.position
                    duration: watchController.duration
                    // Перематывает хозяин и тот, кому он выдал право галочкой
                    // у участника: команда уходит всей комнате.
                    enabled: watchController.canControl && watchController.connected
                             && watchController.seekable
                    onSeekRequested: (value) => watchController.seekTo(value)
                }

                // Ниже — всё, что появляется и исчезает: под кнопками и
                // лентой, а не над ними. Сверху оно сдвигало «Играть» из-под
                // руки — строка «Ждём…» гасла ровно тогда, когда кнопка
                // включалась.
                //
                // Ждём всех: пока хоть один качает, смотреть рано. Но
                // ждать вечно нельзя — сервер разрешает продолжить без
                // недоступного участника, в том числе без спящего хозяина.
                RowLayout {
                    Layout.fillWidth: true
                    visible: watchController.waitText.length > 0
                    spacing: Theme.spacingSmall

                    Text {
                        textFormat: Text.PlainText
                        Layout.fillWidth: true
                        wrapMode: Text.WordWrap
                        text: watchController.waitText
                        font.family: Theme.fontFamily
                        font.pixelSize: Theme.fontSmall
                        color: Theme.accent
                    }

                    AppButton {
                        visible: watchController.canStartAnyway
                        text: "Начать без ожидания"
                        iconName: Icons.play
                        variant: "secondary"
                        compact: true
                        onClicked: watchController.startAnyway()
                    }
                }

                // Свою копию качает каждый: смотреть с диска ровнее.
                //
                // Комната ждёт всех, кто качает. Медленный интернет или
                // просто нежелание смотреть эту серию не должны держать
                // остальных: отказ выводит из ожидания, а вернуться
                // можно в любой момент.
                ColumnLayout {
                    Layout.fillWidth: true
                    visible: page.hasClip && watchController.downloading
                    spacing: Theme.spacingSmall

                    DownloadProgress {
                        Layout.fillWidth: true
                        share: watchController.downloadProgress
                        caption: watchController.downloadText
                    }

                    AppButton {
                        Layout.fillWidth: true
                        text: "Не скачивать"
                        iconName: Icons.cancel
                        variant: "danger"
                        compact: true
                        onClicked: watchController.cancelDownload()
                    }
                }

                RowLayout {
                    Layout.fillWidth: true
                    visible: page.hasClip && watchController.downloadDeclined
                    spacing: Theme.spacingSmall

                    Text {
                        textFormat: Text.PlainText
                        Layout.fillWidth: true
                        wrapMode: Text.WordWrap
                        text: "Вы отказались от этого ролика — комната вас не ждёт"
                        font.family: Theme.fontFamily
                        font.pixelSize: Theme.fontSmall
                        color: Theme.textMuted
                    }

                    AppButton {
                        text: "Скачать и смотреть"
                        iconName: Icons.download
                        variant: "secondary"
                        compact: true
                        onClicked: watchController.resumeDownload()
                    }
                }

                // Скачать не вышло. Вставить ссылку заново нельзя: она
                // уже стоит в очереди комнаты, и второй такой же ролик
                // качали бы все. Поэтому повтор живёт здесь, рядом с
                // причиной отказа, и трогает только нашу копию.
                ColumnLayout {
                    Layout.fillWidth: true
                    visible: page.hasClip && watchController.downloadFailed
                    spacing: Theme.spacingSmall

                    Text {
                        textFormat: Text.PlainText
                        Layout.fillWidth: true
                        wrapMode: Text.WordWrap
                        text: watchController.downloadErrorText
                        font.family: Theme.fontFamily
                        font.pixelSize: Theme.fontSmall
                        color: Theme.danger
                    }

                    AppButton {
                        Layout.fillWidth: true
                        text: "Попробовать снова"
                        iconName: Icons.retry
                        variant: "secondary"
                        compact: true
                        onClicked: watchController.retryDownload()
                    }
                }

                OverlayControls {
                    Layout.fillWidth: true
                    controller: watchController
                }
                }
            }
        }

    }

    // ---------------------------------------------------------------- пусто

    EmptyState {
        // Не anchors: внутри рамы страницы элементами управляет layout, и
        // якоря там дают неопределённое поведение.
        Layout.fillWidth: true
        Layout.fillHeight: true
        visible: page.ready && !page.active && watchController.serverUrl.length === 0
        iconName: Icons.network
        title: "Нужен сервер комнат"
        description: watchController.noServerWords
        actionText: "Открыть серверы"
        onActionTriggered: appController.navigateTo("servers")
    }

    FileDialog {
        id: personalVideoDialog
        title: "Выберите видео для совместного просмотра"
        fileMode: FileDialog.OpenFile
        nameFilters: [watchController.fileFilter, "Все файлы (*)"]
        onAccepted: watchController.uploadVideo(selectedFile.toString())
    }

    FolderDialog {
        id: personalFolderDialog
        title: "Выберите папку с видео"
        onAccepted: watchController.uploadFolder(selectedFolder.toString())
    }
}
