import QtQuick
import QtQuick.Controls.Basic
import QtQuick.Dialogs
import QtQuick.Layouts

import themes
import "../components"

/*
    Просмотр в одиночку: плейлист из ссылок, файлов и папок.

    Тот же проигрыватель, что и на «Совместном просмотре», только без
    комнаты — смотреть можно сразу, никого не приглашая.
*/
PageShell {
    id: page

    readonly property string removableMediaUrl:
        typeof appController !== "undefined" ? appController.removableMediaUrl : ""

    function submitLink() {
        if (playerController.addLink(linkField.text))
            linkField.text = "";
    }

    title: "Плеер"
    subtitle: "Личный просмотр ссылок, файлов и папок"
    Component.onCompleted: playerController.loadSavedFolder()

    PageScroll {
        // Во время просмотра управление важнее формы добавления. Без
        // ролика Loader не занимает места, и форма снова становится первой.
        Loader {
            Layout.fillWidth: true
            Layout.preferredHeight: item ? item.implicitHeight : 0
            active: playerController.sourceTitle.length > 0
                    || playerController.downloading
            visible: active
            sourceComponent: nowPlayingCard
        }

        // ------------------------------------------------ пополнение
        Card {
            Layout.fillWidth: true
            Layout.preferredHeight: addLayout.implicitHeight + Theme.spacingLarge * 2

            ColumnLayout {
                id: addLayout
                anchors.fill: parent
                anchors.margins: Theme.spacingLarge
                spacing: Theme.spacing

                RowLayout {
                    Layout.fillWidth: true
                    spacing: Theme.spacingSmall

                    AppTextField {
                        id: linkField
                        Layout.fillWidth: true
                        iconName: Icons.link
                        placeholderText: "Ссылка на видео"
                        onAccepted: page.submitLink()
                    }

                    AppButton {
                        text: "Добавить"
                        iconName: Icons.add
                        variant: "primary"
                        enabled: linkField.text.trim().length > 0
                        onClicked: page.submitLink()
                    }
                }

                // Flow, а не RowLayout: строка переносится, когда окно узкое.
                // RowLayout переносить не умеет — он оставлял элементам их
                // ширину и выпускал их за правый край, где нажать их уже
                // нечем. Проверяется `checks.pages --width 900`.
                Flow {
                    Layout.fillWidth: true
                    spacing: Theme.spacingSmall

                    AppButton {
                        text: "Добавить файлы"
                        iconName: Icons.openFile
                        variant: "secondary"
                        onClicked: filesDialog.open()
                    }

                    AppButton {
                        text: "Добавить папку"
                        iconName: Icons.folder
                        variant: "secondary"
                        onClicked: {
                            if (playerController.lastFolder.length > 0)
                                folderDialog.currentFolder = playerController.lastFolder
                            folderDialog.open()
                        }
                    }

                    AppButton {
                        text: "SD-карта"
                        iconName: Icons.folder
                        variant: "secondary"
                        visible: page.removableMediaUrl.length > 0
                        onClicked: {
                            folderDialog.currentFolder = page.removableMediaUrl
                            folderDialog.open()
                        }
                    }

                    Text {
                        textFormat: Text.PlainText
                        text: "Порядок"
                        height: orderBox.height
                        verticalAlignment: Text.AlignVCenter
                        font.family: Theme.fontFamily
                        font.pixelSize: Theme.fontSmall
                        color: Theme.textMuted
                    }

                    AppComboBox {
                        id: orderBox
                        width: 200
                        model: playerController.orders
                        textRole: "label"
                        valueRole: "value"
                        onActivated: playerController.setOrder(currentValue)
                    }
                }

                Text {
                    textFormat: Text.PlainText
                    Layout.fillWidth: true
                    wrapMode: Text.WordWrap
                    text: "Папка добавляется без вложенных: серии идут по номерам, " +
                          "а не по алфавиту — вторая раньше десятой."
                    font.family: Theme.fontFamily
                    font.pixelSize: Theme.fontSmall
                    color: Theme.textMuted
                }
            }
        }

        // Карточка объявлена один раз, а Loader выше ставит её первой,
        // только когда действительно есть активный просмотр.
        Component {
            id: nowPlayingCard

            Card {
                implicitHeight: nowLayout.implicitHeight + Theme.spacingLarge * 2

                ColumnLayout {
                    id: nowLayout
                    anchors.fill: parent
                    anchors.margins: Theme.spacingLarge
                    spacing: Theme.spacingSmall

                Text {
                    textFormat: Text.PlainText
                    Layout.fillWidth: true
                    text: playerController.sourceTitle
                    elide: Text.ElideRight
                    font.family: Theme.fontFamily
                    font.pixelSize: Theme.fontBody
                    color: Theme.text
                }

                // «Перемотка…» и «Буферизация» мигают по нескольку раз в
                // минуту. Строка держит место всегда, иначе кнопки под ней
                // прыгали бы вместе с ней.
                StatusLine {
                    Layout.fillWidth: true
                    text: playerController.bufferingText
                }

                Flow {
                    Layout.fillWidth: true
                    Layout.preferredHeight: childrenRect.height
                    spacing: Theme.spacingSmall

                    AppButton {
                        text: "Назад"
                        iconName: Icons.back
                        variant: "danger"
                        enabled: playerController.hasPrevious
                        onClicked: playerController.playPrevious()
                    }

                    AppButton {
                        text: playerController.playing ? "Пауза" : "Играть"
                        iconName: playerController.playing ? Icons.pause : Icons.play
                        variant: "primary"
                        onClicked: playerController.togglePlayback()
                    }

                    AppButton {
                        text: "Вперёд"
                        iconName: Icons.chevron
                        variant: "secondary"
                        enabled: playerController.hasNext
                        onClicked: playerController.playNext()
                    }

                    AppButton {
                        text: playerController.overlayVisible ? "Спрятать окно" : "Показать окно"
                        iconName: Icons.video
                        variant: "secondary"
                        onClicked: playerController.toggleOverlay()
                    }

                    AppButton {
                        text: playerController.fullScreen ? "Из полного экрана" : "На весь экран"
                        iconName: Icons.video
                        variant: "secondary"
                        enabled: playerController.playbackReady
                        onClicked: playerController.toggleFullScreen()
                    }

                    ClickThroughButton { controller: playerController }

                    AppButton {
                        text: "Стоп"
                        iconName: Icons.stop
                        variant: "danger"
                        onClicked: playerController.stop()
                    }

                    AppButton {
                        text: "Сначала"
                        iconName: Icons.back
                        variant: "ghost"
                        enabled: playerController.seekable
                        onClicked: playerController.seekTo(0)
                    }
                }

                // Лента и кнопки ±10 с — один блок: перематывать нечего,
                // значит не должно быть ни того, ни другого.
                //
                // Под кнопками, как в комнате. Пока ссылка качается, ролика
                // нет и ленты нет; стой она над кнопками — ряд уезжал бы
                // вниз, когда ролик откроется.
                PlaybackBar {
                    Layout.fillWidth: true
                    controller: playerController
                    clipOpen: playerController.clipOpen
                    position: playerController.position
                    duration: playerController.duration
                    // У прямого эфира может быть длительность, но не индекс
                    // для безопасной перемотки.
                    enabled: playerController.seekable
                    onSeekRequested: (value) => playerController.seekTo(value)
                }

                // Ссылка скачивается целиком: смотреть с диска ровнее, чем
                // тянуть поток, который источник придерживает.
                //
                // Под кнопками, а не над ними: полоса появляется и исчезает
                // с каждой ссылкой и сдвигала «Играть» из-под руки.
                DownloadProgress {
                    Layout.fillWidth: true
                    visible: playerController.downloading
                    share: playerController.downloadProgress
                    caption: playerController.downloadText
                }
                }
            }
        }

        // ------------------------------------------------ окно поверх игры
        //
        // Видно всегда: звук и прозрачность настраивают до того, как
        // начнётся ролик, а список горячих клавиш нужен раньше всего —
        // мышь во время игры занята.
        //
        // Стоит ВЫШЕ плейлиста. Плейлист растёт: сезон — это двенадцать
        // строк, и под ним громкость, прозрачность и клавиши уезжали за
        // край, к ним приходилось листать через весь список.
        Card {
            Layout.fillWidth: true
            Layout.preferredHeight: overlayLayout.implicitHeight + Theme.spacingLarge * 2

            OverlayControls {
                id: overlayLayout
                anchors.left: parent.left
                anchors.right: parent.right
                anchors.top: parent.top
                anchors.margins: Theme.spacingLarge
                controller: playerController
            }
        }

        // ------------------------------------------------ плейлист
        Card {
            Layout.fillWidth: true
            Layout.preferredHeight: listLayout.implicitHeight + Theme.spacingLarge * 2

            ColumnLayout {
                id: listLayout
                anchors.fill: parent
                anchors.margins: Theme.spacingLarge
                spacing: Theme.spacingSmall

                RowLayout {
                    Layout.fillWidth: true

                    Text {
                        textFormat: Text.PlainText
                        Layout.fillWidth: true
                        text: playerController.playlistCount > 0
                              ? "Плейлист · " + playerController.playlistCount
                              : "Плейлист пуст"
                        font.family: Theme.fontFamily
                        font.pixelSize: Theme.fontSmall
                        color: Theme.textMuted
                    }

                    AppButton {
                        text: "Сохранить коллекцию"
                        iconName: Icons.save
                        variant: "ghost"
                        compact: true
                        visible: playerController.playlistCount > 0
                        enabled: !playerController.collectionBusy
                        onClicked: collectionDialog.open()
                    }

                    AppButton {
                        text: "Очистить"
                        iconName: Icons.clear
                        variant: "ghost"
                        visible: playerController.playlistCount > 0
                        onClicked: playerController.clearPlaylist()
                    }
                }

                EmptyState {
                    Layout.fillWidth: true
                    illustration: "empty-playlist"
                    visible: playerController.playlistCount === 0
                    iconName: Icons.playlist
                    title: "Пока нечего смотреть"
                    description: "Добавьте ссылку, файлы или целую папку — первый ролик начнётся сам."
                }

                Repeater {
                    model: playerController.playlist

                    delegate: PlaylistRow {
                        required property var modelData

                        Layout.fillWidth: true
                        title: modelData.title
                        detail: modelData.detail
                        isLink: modelData.isLink
                        playing: modelData.current
                        onPlayRequested: playerController.playItem(modelData.id)
                        onRemoveRequested: playerController.removeItem(modelData.id)
                    }
                }
            }
        }
    }

    AppDialog {
        id: collectionDialog
        objectName: "playerCollectionDialog"
        title: "Сохранить плейлист как коллекцию"
        subtitle: "Состав сохранится на этом устройстве. Последующие открытия из текущего плейлиста будут связаны с коллекцией."
        iconName: Icons.playlist
        ColumnLayout {
            width: parent.width
            spacing: Theme.spacing
            AppTextField {
                id: collectionName
                objectName: "playerCollectionName"
                Layout.fillWidth: true
                placeholderText: "Название коллекции"
                maximumLength: 80
                enabled: !playerController.collectionBusy
                onAccepted: playerController.savePlaylistCollection(text)
            }
            Text {
                Layout.fillWidth: true
                visible: playerController.collectionMessage.length > 0
                text: playerController.collectionMessage
                textFormat: Text.PlainText
                color: Theme.textMuted
                font.family: Theme.fontFamily
                font.pixelSize: Theme.fontSmall
                wrapMode: Text.WordWrap
            }
            Flow {
                Layout.fillWidth: true
                spacing: Theme.spacingSmall
                AppButton {
                    text: playerController.collectionBusy ? "Сохраняем…" : "Сохранить"
                    iconName: Icons.save
                    variant: "primary"
                    enabled: !playerController.collectionBusy && collectionName.text.trim().length > 0
                    onClicked: playerController.savePlaylistCollection(collectionName.text)
                }
                AppButton {
                    text: "Закрыть"
                    variant: "danger"
                    onClicked: collectionDialog.close()
                }
            }
            Item { Layout.preferredHeight: Theme.spacingSmall }
        }
        onOpened: collectionName.forceActiveFocus()
        Connections {
            target: playerController
            function onCollectionSaved() { collectionDialog.close() }
        }
    }

    FileDialog {
        id: filesDialog
        title: "Выберите видео"
        fileMode: FileDialog.OpenFiles
        nameFilters: [playerController.fileFilter, "Все файлы (*)"]
        onAccepted: {
            var list = []
            for (var i = 0; i < selectedFiles.length; i++)
                list.push(selectedFiles[i].toString())
            playerController.addFiles(list)
        }
    }

    FolderDialog {
        id: folderDialog
        title: "Выберите папку с видео"
        onAccepted: playerController.addFolder(selectedFolder.toString())
    }
}
