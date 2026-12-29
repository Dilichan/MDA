import QtQuick
import QtQuick.Controls.Basic
import QtQuick.Layouts
import QtQuick.Dialogs

import themes
import "../components"

/*
    Главный экран: ввод ссылки, сведения о найденном медиа,
    выбор режима и качества, запуск загрузки.
*/
PageShell {
    id: page

    title: "Новая загрузка"
    subtitle: "Вставьте ссылку и выберите формат"

    actions: [
        IconButton {
            iconName: Icons.importIcon
            tooltip: "Импортировать список ссылок из TXT"
            onClicked: importDialog.open()
        },
        IconButton {
            iconName: Icons.folder
            tooltip: "Открыть папку загрузок"
            onClicked: appController.openPath(settingsController.downloadDirectory)
        }
    ]

    function focusLinkField() {
        linkField.forceActiveFocus();
        linkField.selectAll();
    }

    // Ссылки перетаскиваются прямо в окно, поэтому приём и подсветка
    // накрывают страницу целиком — им место в слое поверх, а не в потоке.
    overlay: [
        DropArea {
            anchors.fill: parent
            keys: ["text/uri-list", "text/plain"]

            onEntered: function(drag) { dropHighlight.active = true; }
            onExited: dropHighlight.active = false
            onDropped: function(drop) {
                dropHighlight.active = false;
                if (drop.hasText) {
                    linkController.setDroppedText(drop.text);
                } else if (drop.hasUrls && drop.urls.length > 0) {
                    const local = appController.toLocalFile(drop.urls[0].toString());
                    if (local.toLowerCase().endsWith(".txt"))
                        linkController.importUrlsFromFile(local);
                    else
                        linkController.setDroppedText(drop.urls[0].toString());
                }
            }
        },

        Rectangle {
            id: dropHighlight
            property bool active: false
            anchors.fill: parent
            anchors.margins: Theme.spacing
            radius: Theme.radiusLarge
            color: Theme.accentSoft
            border.width: Theme.borderWidth * 2
            border.color: Theme.accent
            opacity: active ? 1 : 0
            visible: opacity > 0
            Behavior on opacity { NumberAnimation { duration: Theme.animNormal } }

            Text {
                textFormat: Text.PlainText
                anchors.centerIn: parent
                text: "Отпустите, чтобы добавить ссылку"
                font.family: Theme.displayFamily
                font.pixelSize: Theme.fontLarge
                font.weight: Theme.weightBold
                color: Theme.accent
            }
        }
    ]

    PageScroll {

        DownloadTabs {}

        // ------------------------------------------------ поле ссылки

        Card {
            Layout.fillWidth: true
            Layout.preferredHeight: linkColumn.implicitHeight + Theme.spacingLarge * 2

            ColumnLayout {
                id: linkColumn
                anchors.fill: parent
                anchors.margins: Theme.spacingLarge
                spacing: Theme.spacing

                RowLayout {
                    Layout.fillWidth: true
                    spacing: Theme.spacingSmall

                    AppTextField {
                        id: linkField
                        Layout.fillWidth: true
                        Layout.preferredHeight: Theme.controlHeightLarge
                        iconName: Icons.link
                        placeholderText: "Вставьте ссылку на видео или текст со ссылкой"
                        text: linkController.linkText
                        onTextChanged: {
                            if (text !== linkController.linkText)
                                linkController.linkText = text;
                        }
                        onAccepted: linkController.analyze()

                        Connections {
                            target: linkController
                            function onLinkTextChanged() {
                                if (linkField.text !== linkController.linkText)
                                    linkField.text = linkController.linkText;
                            }
                        }
                    }

                    IconButton {
                        iconName: Icons.paste
                        size: Theme.controlHeightLarge
                        tooltip: "Вставить из буфера обмена (Ctrl+V)"
                        onClicked: linkController.pasteFromClipboard()
                    }

                    IconButton {
                        iconName: Icons.clear
                        size: Theme.controlHeightLarge
                        enabled: linkController.linkText.length > 0
                        tooltip: "Очистить"
                        onClicked: linkController.clearLink()
                    }

                    AppButton {
                        Layout.preferredHeight: Theme.controlHeightLarge
                        text: linkController.analyzing ? "Анализ…" : "Анализировать"
                        iconName: linkController.analyzing ? "" : Icons.search
                        enabled: !linkController.analyzing && linkController.foundCount > 0
                        onClicked: linkController.analyze()

                        BusyIndicator {
                            anchors.verticalCenter: parent.verticalCenter
                            anchors.left: parent.left
                            anchors.leftMargin: Theme.spacing
                            width: 16
                            height: 16
                            running: linkController.analyzing
                            visible: running
                        }
                    }
                }

                // Найденные ссылки
                Flow {
                    id: foundFlow
                    Layout.fillWidth: true
                    visible: linkController.foundCount > 1
                    spacing: Theme.spacingSmall

                    // Высота строки — по метке: остальное выравнивается по ней.
                    readonly property int rowHeight: Theme.spacingLarge + Theme.spacingTiny

                    Text {
                        textFormat: Text.PlainText
                        // Не anchors: внутри Flow они запрещены, и Qt
                        // отключает раскладку целиком — строка ссылок
                        // складывалась в кучу, как только их находилось
                        // больше одной.
                        height: foundFlow.rowHeight
                        verticalAlignment: Text.AlignVCenter
                        text: linkController.foundSummary + ":"
                        font.family: Theme.fontFamily
                        font.pixelSize: Theme.fontSmall
                        color: Theme.textMuted
                    }

                    Repeater {
                        model: linkController.foundUrls

                        delegate: Badge {
                            required property var modelData
                            required property int index
                            text: modelData.platform + " · " + modelData.domain
                            accentColor: Theme.accent
                            implicitHeight: foundFlow.rowHeight
                            fontSize: Theme.fontSmall

                            MouseArea {
                                anchors.fill: parent
                                cursorShape: Qt.PointingHandCursor
                                onClicked: linkController.analyzeUrl(parent.modelData.url)
                            }
                        }
                    }

                    AppButton {
                        text: "Добавить все в очередь"
                        variant: "subtle"
                        compact: true
                        onClicked: {
                            const count = queueController.addMany(linkController.allUrls(),
                                                                  linkController.buildOverrides());
                            if (count > 0) appController.navigateTo("queue");
                        }
                    }
                }
            }
        }

        // ------------------------------------------------ сведения о медиа

        Card {
            id: mediaCard
            Layout.fillWidth: true
            Layout.preferredHeight: visible ? mediaLayout.implicitHeight + Theme.spacingLarge * 2 : 0
            visible: linkController.hasMedia
            opacity: visible ? 1 : 0
            Behavior on opacity { NumberAnimation { duration: Theme.animSlow } }

            readonly property var info: linkController.media

            RowLayout {
                id: mediaLayout
                anchors.fill: parent
                anchors.margins: Theme.spacingLarge
                spacing: Theme.spacingLarge

                Thumbnail {
                    Layout.alignment: Qt.AlignTop
                    Layout.preferredWidth: mediaCard.info.orientation === "vertical" ? 116 : 200
                    Layout.preferredHeight: mediaCard.info.orientation === "vertical" ? 206
                                          : (mediaCard.info.orientation === "square" ? 200 : 113)
                    source: mediaCard.info.thumbnail || ""
                    Behavior on Layout.preferredWidth { NumberAnimation { duration: Theme.animNormal } }
                    Behavior on Layout.preferredHeight { NumberAnimation { duration: Theme.animNormal } }
                }

                ColumnLayout {
                    Layout.fillWidth: true
                    Layout.alignment: Qt.AlignTop
                    spacing: Theme.spacingSmall

                    Text {
                        textFormat: Text.PlainText
                        Layout.fillWidth: true
                        text: mediaCard.info.title || ""
                        font.family: Theme.displayFamily
                        font.pixelSize: Theme.fontLarge
                        font.weight: Theme.weightBold
                        color: Theme.text
                        wrapMode: Text.WordWrap
                        maximumLineCount: 2
                        elide: Text.ElideRight
                    }

                    RowLayout {
                        Layout.fillWidth: true
                        spacing: Theme.spacingSmall
                        visible: (mediaCard.info.author || "").length > 0

                        AppIcon {
                            name: Icons.app
                            size: Theme.fontSmall
                            color: Theme.textFaint
                        }
                        Text {
                            textFormat: Text.PlainText
                            Layout.fillWidth: true
                            text: mediaCard.info.author || ""
                            font.family: Theme.fontFamily
                            font.pixelSize: Theme.fontBody
                            color: Theme.textMuted
                            elide: Text.ElideRight
                        }
                    }

                    Flow {
                        Layout.fillWidth: true
                        Layout.topMargin: Theme.spacingTiny
                        spacing: Theme.spacingSmall

                        Badge {
                            text: mediaCard.info.platform || ""
                            accentColor: Theme.accent
                            iconName: Icons.network
                        }
                        Badge {
                            visible: (mediaCard.info.durationText || "").length > 0
                            text: mediaCard.info.durationText || ""
                            iconName: Icons.clock
                            accentColor: Theme.textMuted
                        }
                        Badge {
                            text: mediaCard.info.resolutionText || ""
                            iconName: Icons.video
                            accentColor: Theme.info
                        }
                        Badge {
                            text: mediaCard.info.orientationText || ""
                            accentColor: Theme.textMuted
                        }
                        Badge {
                            visible: (mediaCard.info.fps || 0) > 0
                            text: Math.round(mediaCard.info.fps || 0) + " FPS"
                            accentColor: Theme.textMuted
                        }
                        Badge {
                            visible: (mediaCard.info.uploadDate || "").length > 0
                            text: mediaCard.info.uploadDate || ""
                            accentColor: Theme.textMuted
                        }
                        Badge {
                            visible: !mediaCard.info.hasAudio
                            text: "без звука"
                            accentColor: Theme.warning
                            iconName: Icons.warning
                        }
                        Badge {
                            visible: mediaCard.info.isLive === true
                            text: "прямой эфир"
                            accentColor: Theme.danger
                        }
                        Badge {
                            visible: (mediaCard.info.subtitleCount || 0) > 0
                            text: "субтитры: " + mediaCard.info.subtitleCount
                            iconName: Icons.subtitles
                            accentColor: Theme.success
                        }
                        Badge {
                            visible: mediaCard.info.isPlaylist === true
                            text: "плейлист: " + (mediaCard.info.playlistCount || 0)
                            iconName: Icons.playlist
                            accentColor: Theme.accent
                        }
                    }

                    Text {
                        textFormat: Text.PlainText
                        Layout.fillWidth: true
                        Layout.topMargin: Theme.spacingTiny
                        visible: (mediaCard.info.description || "").length > 0
                        text: mediaCard.info.description || ""
                        font.family: Theme.fontFamily
                        font.pixelSize: Theme.fontSmall
                        color: Theme.textFaint
                        wrapMode: Text.WordWrap
                        maximumLineCount: 3
                        elide: Text.ElideRight
                        lineHeight: 1.3
                    }
                }
            }
        }

        // ------------------------------------------------ параметры загрузки

        Card {
            Layout.fillWidth: true
            Layout.preferredHeight: visible ? optionsColumn.implicitHeight + Theme.spacingLarge * 2 : 0
            visible: linkController.hasMedia

            ColumnLayout {
                id: optionsColumn
                anchors.fill: parent
                anchors.margins: Theme.spacingLarge
                spacing: Theme.spacing

                Text {
                    textFormat: Text.PlainText
                    text: "Что скачать"
                    font.family: Theme.displayFamily
                    font.pixelSize: Theme.fontMedium
                    font.weight: Theme.weightBold
                    color: Theme.text
                }

                SegmentedControl {
                    id: modeSelector
                    Layout.fillWidth: false
                    model: [
                        { text: "Видео со звуком", value: "video_audio", iconName: Icons.video },
                        { text: "Видео", value: "video_only", iconName: Icons.image },
                        { text: "Аудио", value: "audio_only", iconName: Icons.audio },
                        { text: "Дорожки отдельно", value: "separate_tracks", iconName: Icons.playlist }
                    ]
                    onActivated: function(index, value) { linkController.setMode(value); }
                }

                GridLayout {
                    Layout.fillWidth: true
                    Layout.topMargin: Theme.spacingSmall
                    columns: page.width > 900 ? 2 : 1
                    columnSpacing: Theme.spacingLarge
                    rowSpacing: Theme.spacing

                    // Качество
                    ColumnLayout {
                        Layout.fillWidth: true
                        spacing: Theme.spacingTiny

                        Text {
                            textFormat: Text.PlainText
                            text: "Качество"
                            font.family: Theme.fontFamily
                            font.pixelSize: Theme.fontSmall
                            color: Theme.textMuted
                        }

                        AppComboBox {
                            id: qualityBox
                            Layout.fillWidth: true
                            model: linkController.formatModel
                            textRole: "label"
                            valueRole: "key"

                            onActivated: function(index) {
                                const item = linkController.formatModel.get(index);
                                if (item) linkController.setQualityKey(item.key);
                            }

                            Connections {
                                target: linkController
                                function onOptionsChanged() {
                                    const row = linkController.qualityRow;
                                    if (row >= 0 && row !== qualityBox.currentIndex)
                                        qualityBox.currentIndex = row;
                                }
                            }
                        }

                        Text {
                            textFormat: Text.PlainText
                            Layout.fillWidth: true
                            text: linkController.qualityDetail
                            font.family: Theme.fontFamily
                            font.pixelSize: Theme.fontTiny
                            color: Theme.textFaint
                            wrapMode: Text.WordWrap
                        }
                    }

                    // Контейнер или формат аудио
                    ColumnLayout {
                        Layout.fillWidth: true
                        spacing: Theme.spacingTiny

                        Text {
                            textFormat: Text.PlainText
                            text: linkController.mode === "audio_only" ? "Формат аудио" : "Контейнер"
                            font.family: Theme.fontFamily
                            font.pixelSize: Theme.fontSmall
                            color: Theme.textMuted
                        }

                        AppComboBox {
                            id: formatBox
                            Layout.fillWidth: true
                            model: linkController.mode === "audio_only"
                                   ? settingsController.audioFormatChoices
                                   : settingsController.containerChoices
                            textRole: "label"
                            valueRole: "value"

                            onActivated: function(index) {
                                const item = model[index];
                                if (!item) return;
                                if (linkController.mode === "audio_only")
                                    linkController.setAudioFormat(item.value);
                                else
                                    linkController.setContainer(item.value);
                            }

                            Component.onCompleted: syncSelection()
                            onModelChanged: Qt.callLater(syncSelection)

                            function syncSelection() {
                                const wanted = linkController.mode === "audio_only"
                                             ? linkController.audioFormat : linkController.container;
                                currentIndex = indexOf(wanted);
                            }
                        }

                        AppComboBox {
                            Layout.fillWidth: true
                            visible: linkController.mode === "audio_only"
                            model: settingsController.audioBitrateChoices
                            textRole: "label"
                            valueRole: "value"
                            onActivated: function(index) {
                                const item = model[index];
                                if (item) linkController.setAudioBitrate(item.value);
                            }
                        }
                    }
                }

                ColumnLayout {
                    Layout.fillWidth: true
                    visible: linkController.mode !== "video_only"
                             && linkController.audioLanguageChoices.length > 1
                    spacing: Theme.spacingTiny

                    Text {
                        textFormat: Text.PlainText
                        text: "Язык звука"
                        font.family: Theme.fontFamily
                        font.pixelSize: Theme.fontSmall
                        color: Theme.textMuted
                    }

                    AppComboBox {
                        objectName: "downloadAudioLanguage"
                        Layout.fillWidth: true
                        model: linkController.audioLanguageChoices
                        textRole: "label"
                        valueRole: "value"
                        currentIndex: linkController.audioLanguageRow
                        onActivated: function(index) {
                            const item = model[index];
                            if (item) linkController.setAudioLanguage(item.value);
                        }
                    }
                }

                AppCheckBox {
                    Layout.topMargin: Theme.spacingTiny
                    visible: linkController.mode !== "audio_only"
                    text: "Разрешить преобразование — показать разрешения, которых нет у источника"
                    checked: linkController.allowTranscode
                    onToggled: linkController.setAllowTranscode(checked)
                }

                // Предупреждения
                Repeater {
                    model: linkController.warnings

                    delegate: Rectangle {
                        required property string modelData
                        Layout.fillWidth: true
                        Layout.preferredHeight: warnText.implicitHeight + Theme.spacing * 2
                        radius: Theme.radiusSmall
                        color: Theme.warningSoft
                        border.width: Theme.borderWidth
                        border.color: Theme.alpha(Theme.warning, 0.35)

                        RowLayout {
                            anchors.fill: parent
                            anchors.margins: Theme.spacing
                            spacing: Theme.spacingSmall

                            AppIcon {
                                Layout.alignment: Qt.AlignTop
                                name: Icons.warning
                                size: Theme.fontBody
                                color: Theme.warning
                            }
                            Text {
                                textFormat: Text.PlainText
                                id: warnText
                                Layout.fillWidth: true
                                text: parent.parent.modelData
                                font.family: Theme.fontFamily
                                font.pixelSize: Theme.fontSmall
                                color: Theme.text
                                wrapMode: Text.WordWrap
                            }
                        }
                    }
                }

                // Субтитры
                ColumnLayout {
                    Layout.fillWidth: true
                    Layout.topMargin: Theme.spacingSmall
                    visible: (linkController.media.subtitleCount || 0) > 0
                             && linkController.mode !== "audio_only"
                    spacing: Theme.spacingSmall

                    RowLayout {
                        spacing: Theme.spacingSmall
                        AppIcon {
                            name: Icons.subtitles
                            size: Theme.fontBody
                            color: Theme.textMuted
                        }
                        Text {
                            textFormat: Text.PlainText
                            text: "Субтитры: отмеченные скачаются вместе с роликом"
                            font.family: Theme.fontFamily
                            font.pixelSize: Theme.fontSmall
                            color: Theme.textMuted
                        }
                    }

                    Flow {
                        Layout.fillWidth: true
                        spacing: Theme.spacingSmall

                        Repeater {
                            model: linkController.subtitleModel

                            delegate: AppCheckBox {
                                required property int index
                                required property string displayName
                                required property bool selected
                                text: displayName
                                checked: selected
                                onToggled: linkController.subtitleModel.setSelected(index, checked)
                            }
                        }
                    }
                }

                Rectangle {
                    Layout.fillWidth: true
                    Layout.topMargin: Theme.spacingSmall
                    height: Theme.borderWidth
                    color: Theme.border
                }

                // Папка и кнопка загрузки
                RowLayout {
                    Layout.fillWidth: true
                    spacing: Theme.spacing

                    ColumnLayout {
                        Layout.fillWidth: true
                        spacing: Theme.spacingTiny / 2

                        Text {
                            textFormat: Text.PlainText
                            text: "Папка сохранения"
                            font.family: Theme.fontFamily
                            font.pixelSize: Theme.fontTiny
                            color: Theme.textFaint
                        }

                        RowLayout {
                            Layout.fillWidth: true
                            spacing: Theme.spacingSmall

                            Text {
                                textFormat: Text.PlainText
                                Layout.fillWidth: true
                                text: settingsController.downloadDirectory
                                font.family: Theme.fontFamily
                                font.pixelSize: Theme.fontSmall
                                color: Theme.textMuted
                                elide: Text.ElideMiddle
                            }

                            IconButton {
                                iconName: Icons.folder
                                size: 28
                                tooltip: "Выбрать папку"
                                onClicked: folderDialog.open()
                            }
                        }
                    }

                    ColumnLayout {
                        Layout.alignment: Qt.AlignRight
                        spacing: Theme.spacingTiny / 2

                        Text {
                            textFormat: Text.PlainText
                            Layout.alignment: Qt.AlignRight
                            text: "Примерный размер: " + linkController.estimatedSizeText
                            font.family: Theme.fontFamily
                            font.pixelSize: Theme.fontTiny
                            color: Theme.textFaint
                        }

                        AppButton {
                            Layout.alignment: Qt.AlignRight
                            Layout.preferredHeight: Theme.controlHeightLarge
                            Layout.preferredWidth: 190
                            text: "Скачать"
                            iconName: Icons.download
                            variant: "primary"
                            onClicked: page.startDownload()
                        }
                    }
                }
            }
        }

        // ------------------------------------------------ пустое состояние

        EmptyState {
            Layout.fillWidth: true
            Layout.preferredHeight: 320
            visible: !linkController.hasMedia && !linkController.analyzing
            iconName: Icons.link
            title: "Вставьте ссылку"
            description: "Видео и аудио с популярных сервисов. Ссылку также можно перетащить в окно."
            actionText: "Вставить из буфера"
            onActionTriggered: linkController.pasteFromClipboard()
        }

        // ------------------------------------------------ активные загрузки

        Card {
            Layout.fillWidth: true
            Layout.preferredHeight: activeDownloads.implicitHeight + Theme.spacing * 2
            visible: queueController.totalCount > 0
            elevated: false

            RowLayout {
                id: activeDownloads
                anchors.fill: parent
                anchors.margins: Theme.spacing
                spacing: Theme.spacingSmall

                Text {
                    textFormat: Text.PlainText
                    Layout.fillWidth: true
                    text: "В очереди: " + queueController.totalCount
                          + (queueController.activeCount > 0
                             ? " · активных: " + queueController.activeCount : "")
                    font.family: Theme.fontFamily
                    font.pixelSize: Theme.fontBody
                    color: Theme.textMuted
                }

                AppButton {
                    text: "Открыть очередь"
                    variant: "ghost"
                    compact: true
                    iconName: Icons.chevron
                    onClicked: appController.navigateTo("queue")
                }
            }
        }
    }

    // ------------------------------------------------------------ диалоги

    FolderDialog {
        id: folderDialog
        title: "Выберите папку для загрузок"
        onAccepted: settingsController.setDownloadDirectory(selectedFolder.toString())
    }

    FileDialog {
        id: importDialog
        title: "Выберите файл со списком ссылок"
        nameFilters: ["Текстовые файлы (*.txt)", "Все файлы (*)"]
        onAccepted: linkController.importUrlsFromFile(selectedFile.toString())
    }

    // ------------------------------------------------------------ действия

    function startDownload() {
        const info = linkController.media;
        if (!info || !info.title) {
            toastArea.warning("Сначала проанализируйте ссылку");
            return;
        }

        const overrides = linkController.buildOverrides();
        overrides.url = info.webpageUrl || linkController.foundUrls[0].url;

        const taskId = queueController.addFromAnalysis(overrides, linkController.mediaInfoObject);
        if (taskId)
            appController.navigateTo("queue");
    }
}
