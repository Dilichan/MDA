import QtQuick
import QtQuick.Controls.Basic
import QtQuick.Layouts
import Qt.labs.platform as Platform

import themes
import "../components"

PageShell {
    id: page

    title: "Конвертер"
    subtitle: "Видео в аудио и преобразование аудиофайлов"

    PageScroll {
        Card {
            id: dropCard
            Layout.fillWidth: true
            Layout.preferredHeight: converterController.sourcePath ? 122 : 190
            highlighted: dropArea.containsDrag

            DropArea {
                id: dropArea
                anchors.fill: parent
                keys: ["text/uri-list"]
                onDropped: function(drop) {
                    if (drop.urls && drop.urls.length > 0) {
                        converterController.selectFile(drop.urls[0].toString());
                        drop.acceptProposedAction();
                    }
                }
            }

            ColumnLayout {
                anchors.fill: parent
                anchors.margins: Theme.spacingLarge
                spacing: Theme.spacingSmall

                RowLayout {
                    Layout.fillWidth: true
                    spacing: Theme.spacing

                    Rectangle {
                        Layout.preferredWidth: 48
                        Layout.preferredHeight: 48
                        radius: Theme.radius
                        color: Theme.accentSoft

                        AppIcon {
                            anchors.centerIn: parent
                            name: converterController.sourcePath ? Icons.audio : Icons.dragDrop
                            size: 23
                            color: Theme.accent
                        }
                    }

                    ColumnLayout {
                        Layout.fillWidth: true
                        spacing: Theme.spacingTiny / 2

                        Text {
                            textFormat: Text.PlainText
                            Layout.fillWidth: true
                            text: converterController.sourcePath
                                  ? converterController.sourceName
                                  : "Перетащите сюда видео или аудиофайл"
                            font.family: Theme.displayFamily
                            font.pixelSize: Theme.fontMedium
                            font.weight: Theme.weightBold
                            color: Theme.text
                            elide: Text.ElideMiddle
                        }
                        Text {
                            textFormat: Text.PlainText
                            Layout.fillWidth: true
                            text: converterController.analyzing
                                  ? "Анализируем файл…"
                                  : (converterController.sourcePath
                                     ? converterController.sourceSummary
                                     : "Или выберите файл с компьютера")
                            font.family: Theme.fontFamily
                            font.pixelSize: Theme.fontBody
                            color: Theme.textMuted
                            elide: Text.ElideRight
                        }
                        Text {
                            textFormat: Text.PlainText
                            Layout.fillWidth: true
                            visible: converterController.sourcePath.length > 0 && !converterController.analyzing
                            text: converterController.audioSummary
                            font.family: Theme.fontFamily
                            font.pixelSize: Theme.fontSmall
                            color: converterController.canConvert ? Theme.textMuted : Theme.warning
                            elide: Text.ElideRight
                        }
                    }

                    BusyIndicator {
                        running: converterController.analyzing
                        visible: running
                    }

                    AppButton {
                        text: converterController.sourcePath ? "Заменить" : "Выбрать файл"
                        variant: converterController.sourcePath ? "secondary" : "primary"
                        iconName: Icons.folder
                        enabled: !converterController.converting
                        onClicked: sourceDialog.open()
                    }
                }

                Text {
                    textFormat: Text.PlainText
                    // Центрируем выравниванием текста, а не layout-ом: с
                    // `Layout.alignment` и без `fillWidth` строка занимает всю
                    // свою длину и раздувает колонку шире карточки — за край
                    // уезжала кнопка «Выбрать файл» в строке выше.
                    Layout.fillWidth: true
                    horizontalAlignment: Text.AlignHCenter
                    wrapMode: Text.WordWrap
                    visible: !converterController.sourcePath
                    text: "Поддерживаются любые форматы, которые может прочитать FFmpeg"
                    font.family: Theme.fontFamily
                    font.pixelSize: Theme.fontSmall
                    color: Theme.textFaint
                }
            }
        }

        Card {
            Layout.fillWidth: true
            Layout.preferredHeight: settingsLayout.implicitHeight + Theme.spacingLarge * 2
            visible: converterController.sourcePath.length > 0

            GridLayout {
                id: settingsLayout
                anchors.fill: parent
                anchors.margins: Theme.spacingLarge
                columns: page.width < 850 ? 1 : 2
                columnSpacing: Theme.spacingLarge
                rowSpacing: Theme.spacing

                ColumnLayout {
                    Layout.fillWidth: true
                    spacing: Theme.spacingSmall

                    Text {
                        textFormat: Text.PlainText
                        text: "Формат"
                        font.family: Theme.fontFamily
                        font.pixelSize: Theme.fontSmall
                        color: Theme.textMuted
                    }
                    AppComboBox {
                        id: formatBox
                        Layout.fillWidth: true
                        model: converterController.formatOptions
                        textRole: "label"
                        valueRole: "value"
                        currentIndex: formatBox.indexOf(converterController.outputFormat)
                        enabled: !converterController.converting
                        onActivated: function(index) {
                            converterController.setOutputFormat(model[index].value);
                        }
                    }
                }

                ColumnLayout {
                    Layout.fillWidth: true
                    spacing: Theme.spacingSmall

                    Text {
                        textFormat: Text.PlainText
                        text: "Качество"
                        font.family: Theme.fontFamily
                        font.pixelSize: Theme.fontSmall
                        color: Theme.textMuted
                    }
                    AppComboBox {
                        Layout.fillWidth: true
                        model: converterController.bitrateOptions
                        textRole: "label"
                        valueRole: "value"
                        currentIndex: indexOf(converterController.audioBitrate)
                        enabled: converterController.bitrateEnabled && !converterController.converting
                        displayText: converterController.bitrateEnabled
                                     ? currentText : "Без потерь"
                        onActivated: function(index) {
                            converterController.setAudioBitrate(model[index].value);
                        }
                    }
                }

                ColumnLayout {
                    Layout.fillWidth: true
                    spacing: Theme.spacingSmall

                    Text {
                        textFormat: Text.PlainText
                        text: "Имя файла"
                        font.family: Theme.fontFamily
                        font.pixelSize: Theme.fontSmall
                        color: Theme.textMuted
                    }
                    AppTextField {
                        Layout.fillWidth: true
                        text: converterController.outputStem
                        enabled: !converterController.converting
                        onEditingFinished: converterController.setOutputStem(text)
                    }
                }

                ColumnLayout {
                    Layout.fillWidth: true
                    spacing: Theme.spacingSmall

                    Text {
                        textFormat: Text.PlainText
                        text: "Папка"
                        font.family: Theme.fontFamily
                        font.pixelSize: Theme.fontSmall
                        color: Theme.textMuted
                    }
                    RowLayout {
                        Layout.fillWidth: true
                        AppTextField {
                            Layout.fillWidth: true
                            text: converterController.outputDirectory
                            readOnly: true
                            iconName: Icons.folder
                        }
                        AppButton {
                            text: "Обзор"
                            variant: "secondary"
                            enabled: !converterController.converting
                            onClicked: outputFolderDialog.open()
                        }
                    }
                }

                Text {
                    textFormat: Text.PlainText
                    Layout.columnSpan: settingsLayout.columns
                    Layout.fillWidth: true
                    text: "Результат: " + converterController.outputPath
                    font.family: Theme.fontFamily
                    font.pixelSize: Theme.fontSmall
                    color: Theme.textFaint
                    elide: Text.ElideMiddle
                }
            }
        }

        Card {
            Layout.fillWidth: true
            Layout.preferredHeight: progressLayout.implicitHeight + Theme.spacingLarge * 2
            visible: converterController.converting || converterController.completed

            ColumnLayout {
                id: progressLayout
                anchors.fill: parent
                anchors.margins: Theme.spacingLarge
                spacing: Theme.spacing

                RowLayout {
                    Layout.fillWidth: true
                    Text {
                        textFormat: Text.PlainText
                        Layout.fillWidth: true
                        text: converterController.stage
                        font.family: Theme.displayFamily
                        font.pixelSize: Theme.fontMedium
                        font.weight: Theme.weightBold
                        color: converterController.completed ? Theme.success : Theme.text
                    }
                    Text {
                        textFormat: Text.PlainText
                        visible: !converterController.indeterminate
                        text: Math.round(Math.max(0, converterController.progress) * 100) + " %"
                        font.family: Theme.fontFamily
                        font.pixelSize: Theme.fontBody
                        color: Theme.textMuted
                    }
                }

                ProgressLine {
                    Layout.fillWidth: true
                    value: converterController.progress
                    indeterminate: converterController.indeterminate
                    barColor: converterController.completed ? Theme.success : Theme.accent
                }

                Text {
                    textFormat: Text.PlainText
                    Layout.fillWidth: true
                    visible: converterController.warning.length > 0
                    text: converterController.warning
                    wrapMode: Text.WordWrap
                    font.family: Theme.fontFamily
                    font.pixelSize: Theme.fontSmall
                    color: Theme.warning
                }

                RowLayout {
                    Layout.alignment: Qt.AlignRight
                    AppButton {
                        visible: converterController.converting
                        text: "Отменить"
                        variant: "danger"
                        iconName: Icons.cancel
                        onClicked: converterController.cancel()
                    }
                    AppButton {
                        visible: converterController.completed
                        text: "Показать в папке"
                        variant: "secondary"
                        iconName: Icons.folder
                        onClicked: appController.revealInExplorer(converterController.outputPath)
                    }
                    AppButton {
                        visible: converterController.completed
                        text: "Открыть файл"
                        iconName: Icons.openFile
                        onClicked: appController.openPath(converterController.outputPath)
                    }
                }
            }
        }

        RowLayout {
            Layout.fillWidth: true
            visible: converterController.sourcePath.length > 0 && !converterController.completed
            Item { Layout.fillWidth: true }
            AppButton {
                text: converterController.converting ? "Конвертация…" : "Конвертировать"
                iconName: Icons.converter
                enabled: converterController.canConvert && !converterController.converting
                onClicked: converterController.start()
            }
        }

    }

    Platform.FileDialog {
        id: sourceDialog
        title: "Выберите видео или аудиофайл"
        nameFilters: [
            "Медиафайлы (*.mp4 *.mkv *.webm *.mov *.avi *.m4v *.mp3 *.wav *.flac *.m4a *.aac *.ogg *.opus *.wma)",
            "Все файлы (*)"
        ]
        onAccepted: converterController.selectFile(file.toString())
    }

    Platform.FolderDialog {
        id: outputFolderDialog
        title: "Выберите папку для результата"
        onAccepted: converterController.setOutputDirectory(folder.toString())
    }
}
