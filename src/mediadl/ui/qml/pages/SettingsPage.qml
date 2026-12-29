import QtQuick
import QtQuick.Controls.Basic
import QtQuick.Layouts
import QtQuick.Dialogs

import themes
import "../components"
import "../dialogs"

/*
    Настройки разделены по тому, на что они влияют: всё приложение,
    загрузку и обработку видео либо общее окно плеера. В каждый момент
    видна только одна из трёх групп, чтобы не угадывать назначение строки
    по её соседям.

    Строк здесь несколько десятков, и каждый день нужны от силы двадцать.
    Остальные помечены `advanced: true` и по умолчанию не показываются:
    настройка, смысл которой понятен одному человеку из ста, для остальных
    девяноста девяти — не возможность, а повод растеряться.

    Признак расширенной: пользователь не может решить, что поставить, не
    зная, как приложение устроено внутри. Адрес сервера комнат, свой путь
    к FFmpeg и уровень логирования — расширенные. Папка загрузок и
    качество — нет, даже если пользуются ими редко.

    Того, что задаёт само приложение, здесь нет вовсе: внутренние повторы,
    тайм-ауты и управление ресурсами остаются рядом со своими операциями.
*/
PageShell {
    id: page

    readonly property var s: settingsController.values
    property string settingsGroup: "general"
    // Main.qml даёт фактическую доступность значка в текущем сеансе.
    property bool trayAvailable: true

    // Что ответило приложение на назначение клавиши. Свойство — не метод:
    // привязка обновляется по смене свойства, а вызов ей не зависимость.
    property var hotkeyAnswers: ({})

    function rememberHotkeyAnswer(action, text) {
        var fresh = {};
        for (var key in page.hotkeyAnswers)
            fresh[key] = page.hotkeyAnswers[key];
        fresh[action] = text;
        page.hotkeyAnswers = fresh;
    }

    title: "Настройки"
    subtitle: "Версия " + appController.appFullVersion + " · yt-dlp " + settingsController.ytdlpVersion

    actions: [
        AppButton {
            text: settingsController.showAdvanced ? "Скрыть расширенные" : "Показать расширенные"
            iconName: settingsController.showAdvanced ? Icons.chevronUp : Icons.chevron
            variant: "ghost"
            compact: true
            onClicked: settingsController.set("general.show_advanced_settings",
                                              !settingsController.showAdvanced)
        },
        AppButton {
            text: "Сбросить"
            iconName: Icons.refresh
            variant: "ghost"
            compact: true
            onClicked: resetDialog.open()
        }
    ]

    PageScroll {
        SegmentedControl {
            objectName: "settingsGroups"
            Layout.alignment: Qt.AlignLeft
            model: [
                {"text": "Общие", "iconName": Icons.settings, "value": "general"},
                {"text": "Загрузка видео", "iconName": Icons.download, "value": "download"},
                {"text": "Плеер и комнаты", "iconName": Icons.play, "value": "player"},
                {"text": "Статистика", "iconName": Icons.history, "value": "statistics"}
            ]
            onActivated: function(_index, value) { page.settingsGroup = value; }
        }

        StatisticsPanel {
            visible: page.settingsGroup === "statistics"
        }

        // ---------------------------------------------- общие

        SettingsSection {
            visible: page.settingsGroup === "general"
            title: "Общие"
            iconName: Icons.settings

            SettingsRow {
                label: "Тема оформления"
                hint: "«Как в Windows» переключается автоматически вместе с системой"
                AppComboBox {
                    width: parent.width
                    model: settingsController.themeChoices
                    textRole: "label"
                    valueRole: "value"
                    Component.onCompleted: currentIndex = indexOf(appController.themeMode)
                    onActivated: function(i) { appController.themeMode = model[i].value; }
                }
            }

            SettingsRow {
                label: "Акцентный цвет"
                hint: "Готовые — из набора оформления; последний кружок открывает палитру"
                controlWidth: 0

                Flow {
                    width: parent.width
                    spacing: Theme.spacingSmall

                    Repeater {
                        model: Theme.accentPresets

                        delegate: ColorSwatch {
                            required property var modelData
                            value: modelData.value
                            tooltip: modelData.label
                            selected: Qt.colorEqual(appController.accentColor, modelData.value)
                            onClicked: appController.accentColor = modelData.value
                        }
                    }

                    ColorSwatch {
                        value: appController.accentColor
                        tooltip: "Свой цвет: " + appController.accentColor
                        // Обведён, когда выбранного нет среди готовых.
                        selected: Theme.accentPresets.every(function(preset) {
                            return !Qt.colorEqual(appController.accentColor, preset.value);
                        })
                        onClicked: colorPicker.show(appController.accentColor)
                    }
                }
            }

            SettingsRow {
                label: "Движение цвета"
                hint: "Перелив ведёт акцент по кругу, пульсация меняет его яркость. " +
                      "У свёрнутого окна движение замирает"
                AppComboBox {
                    width: parent.width
                    model: settingsController.accentModeChoices
                    textRole: "label"
                    valueRole: "value"
                    Component.onCompleted: currentIndex = indexOf(appController.accentMode)
                    onActivated: function(i) { appController.accentMode = model[i].value; }
                }
            }

            SettingsRow {
                // Показывается только при пульсации: у перелива своя скорость,
                // и лишний рычаг рядом с ним сбивал бы с толку.
                visible: appController.accentMode === "pulse"
                label: "Длительность пульсации"
                hint: "Секунды на полный вдох и выдох"
                AppTextField {
                    width: parent.width
                    text: appController.accentPulseSeconds.toFixed(1)
                    validator: DoubleValidator { bottom: 0.5; top: 20.0; decimals: 1 }
                    onEditingFinished: {
                        appController.accentPulseSeconds = parseFloat(text.replace(",", "."));
                        text = appController.accentPulseSeconds.toFixed(1);
                    }
                }
            }

            SettingsRow {
                advanced: true          // свой набор кладут руками в папку
                label: "Набор оформления"
                hint: "Свой набор рисуется без программиста: откройте папку — " +
                      "там инструкция и образец со всеми значениями"
                RowLayout {
                    width: parent.width
                    spacing: Theme.spacingSmall

                    AppComboBox {
                        id: packBox
                        Layout.fillWidth: true
                        model: themeController.packs
                        textRole: "title"
                        valueRole: "name"
                        Component.onCompleted: currentIndex = indexOf(themeController.pack)
                        onActivated: function(i) { themeController.pack = model[i].name; }
                    }

                    IconButton {
                        iconName: Icons.refresh
                        tooltip: "Перечитать наборы с диска"
                        onClicked: {
                            themeController.reload();
                            packBox.currentIndex = packBox.indexOf(themeController.pack);
                        }
                    }

                    IconButton {
                        iconName: Icons.folder
                        tooltip: "Открыть папку наборов"
                        onClicked: appController.openPath(themeController.folder())
                    }
                }
            }

            SettingsRow {
                label: settingsController.autostartLabel
                AppSwitch {
                    checked: page.s.general.autostart_with_windows
                    onToggled: settingsController.set("general.autostart_with_windows", checked)
                }
            }

            SettingsRow {
                label: "Поведение при закрытии окна"
                hint: page.trayAvailable
                      ? "Свёрнутое приложение живёт значком в системном трее — " +
                        "оттуда его и открывать"
                      : "Системный трей недоступен в этом сеансе"
                AppComboBox {
                    id: closeActionChoice
                    width: parent.width
                    model: page.trayAvailable ? settingsController.closeChoices
                          : settingsController.closeChoices.filter(function(choice) {
                              return choice.value !== "tray";
                            })
                    textRole: "label"
                    valueRole: "value"
                    function showSavedChoice() {
                        const saved = page.s.general.close_action;
                        currentIndex = indexOf(!page.trayAvailable && saved === "tray"
                                               ? "exit" : saved);
                    }
                    Component.onCompleted: showSavedChoice()
                    Connections {
                        target: page
                        function onTrayAvailableChanged() {
                            Qt.callLater(function() { closeActionChoice.showSavedChoice(); });
                        }
                    }
                    onActivated: function(i) { settingsController.set("general.close_action", model[i].value); }
                }
            }

        }

        // ---------------------------------------------- загрузка

        SettingsSection {
            visible: page.settingsGroup === "download"
            title: "Загрузка видео и аудио"
            iconName: Icons.download

            SettingsRow {
                label: "Папка загрузок"
                hint: settingsController.downloadDirectory
                AppButton {
                    width: parent.width
                    text: "Выбрать папку"
                    iconName: Icons.folder
                    variant: "secondary"
                    onClicked: folderDialog.open()
                }
            }

            SettingsRow {
                label: "Ограничение скорости"
                hint: "0 — без ограничения. Значение в КБ/с на одну загрузку, " +
                      "одновременно их две"
                AppTextField {
                    width: parent.width
                    text: page.s.download.speed_limit_kib
                    validator: IntValidator { bottom: 0; top: 1000000 }
                    onEditingFinished: settingsController.set("download.speed_limit_kib", text)
                }
            }

            SettingsRow {
                label: "При совпадении имени файла"
                AppComboBox {
                    width: parent.width
                    model: settingsController.conflictChoices
                    textRole: "label"
                    valueRole: "value"
                    Component.onCompleted: currentIndex = indexOf(page.s.download.conflict_policy)
                    onActivated: function(i) { settingsController.set("download.conflict_policy", model[i].value); }
                }
            }

            SettingsRow {
                label: "Отслеживать ссылки в буфере обмена"
                hint: "Приложение только предложит проанализировать ссылку — загрузка не начнётся сама"
                AppSwitch {
                    checked: page.s.download.monitor_clipboard
                    onToggled: {
                        settingsController.set("download.monitor_clipboard", checked);
                        clipboardController.setActive(checked);
                    }
                }
            }

            SettingsRow {
                advanced: true
                label: "Сохранять обложку отдельным файлом"
                AppSwitch {
                    checked: page.s.download.write_thumbnail
                    onToggled: settingsController.set("download.write_thumbnail", checked)
                }
            }

            SettingsRow {
                advanced: true
                label: "Сохранять описание в TXT"
                AppSwitch {
                    checked: page.s.download.write_description
                    onToggled: settingsController.set("download.write_description", checked)
                }
            }

            SettingsRow {
                label: "Записывать метаданные в файл"
                AppSwitch {
                    checked: page.s.download.embed_metadata
                    onToggled: settingsController.set("download.embed_metadata", checked)
                }
            }

            SettingsRow {
                label: "Уведомлять о завершении загрузки"
                AppSwitch {
                    checked: page.s.general.show_completion_notification
                    onToggled: settingsController.set("general.show_completion_notification", checked)
                }
            }
        }

        // ---------------------------------------------- видео

        SettingsSection {
            visible: page.settingsGroup === "download"
            title: "Видео"
            iconName: Icons.video

            SettingsRow {
                label: "Контейнер по умолчанию"
                hint: "MKV принимает любые кодеки и не требует перекодирования"
                AppComboBox {
                    width: parent.width
                    model: settingsController.containerChoices
                    textRole: "label"
                    valueRole: "value"
                    Component.onCompleted: currentIndex = indexOf(page.s.video.container)
                    onActivated: function(i) { settingsController.set("video.container", model[i].value); }
                }
            }

            SettingsRow {
                label: "Предпочитать оригинальное качество"
                hint: "Максимальные дорожки без перекодирования"
                AppSwitch {
                    checked: page.s.video.prefer_original
                    onToggled: settingsController.set("video.prefer_original", checked)
                }
            }

            SettingsRow {
                advanced: true
                label: "Разрешать перекодирование"
                hint: "Нужно для разрешений, которых нет у источника"
                AppSwitch {
                    checked: page.s.video.allow_transcode
                    onToggled: settingsController.set("video.allow_transcode", checked)
                }
            }

            SettingsRow {
                advanced: true
                label: "Разрешать увеличение разрешения"
                hint: "Увеличение не добавляет детализации и обычно не нужно"
                AppSwitch {
                    checked: page.s.video.allow_upscale
                    onToggled: settingsController.set("video.allow_upscale", checked)
                }
            }

            SettingsRow {
                advanced: true
                label: "Добавлять чёрные поля при масштабировании"
                hint: "По умолчанию выключено — пропорции сохраняются без полей"
                AppSwitch {
                    checked: page.s.video.add_padding
                    onToggled: settingsController.set("video.add_padding", checked)
                }
            }

            SettingsRow {
                label: "Аппаратное ускорение"
                hint: settingsController.detectedEncoders.length > 0
                      ? "Обнаружено: " + settingsController.detectedEncoders
                            .filter(function(e) { return e.available; })
                            .map(function(e) { return e.label; }).join(", ")
                      : "FFmpeg не найден — определение недоступно"
                AppComboBox {
                    width: parent.width
                    model: settingsController.hardwareChoices
                    textRole: "label"
                    valueRole: "value"
                    Component.onCompleted: currentIndex = indexOf(page.s.video.hardware_acceleration)
                    onActivated: function(i) { settingsController.set("video.hardware_acceleration", model[i].value); }
                }
            }

            SettingsRow {
                advanced: true
                label: "Проверка энкодера"
                AppButton {
                    width: parent.width
                    text: "Проверить"
                    enabled: !settingsController.hardwareChecking
                    variant: "secondary"
                    iconName: Icons.check
                    onClicked: settingsController.testHardwareEncoder()
                }
            }

            SettingsRow {
                advanced: true
                label: "MP4: быстрый старт воспроизведения"
                hint: "Переносит индекс в начало файла (faststart)"
                AppSwitch {
                    checked: page.s.video.faststart
                    onToggled: settingsController.set("video.faststart", checked)
                }
            }
        }

        // ---------------------------------------------- аудио

        SettingsSection {
            visible: page.settingsGroup === "download"
            title: "Аудио"
            iconName: Icons.audio

            SettingsRow {
                label: "Формат по умолчанию"
                AppComboBox {
                    width: parent.width
                    model: settingsController.audioFormatChoices
                    textRole: "label"
                    valueRole: "value"
                    Component.onCompleted: currentIndex = indexOf(page.s.audio.format)
                    onActivated: function(i) { settingsController.set("audio.format", model[i].value); }
                }
            }

            SettingsRow {
                label: "Битрейт"
                hint: "Битрейт выше исходного не улучшает качество звука"
                AppComboBox {
                    width: parent.width
                    model: settingsController.audioBitrateChoices
                    textRole: "label"
                    valueRole: "value"
                    Component.onCompleted: currentIndex = indexOf(page.s.audio.bitrate)
                    onActivated: function(i) { settingsController.set("audio.bitrate", model[i].value); }
                }
            }

            SettingsRow {
                advanced: true
                label: "Нормализация громкости"
                hint: "Выравнивает громкость по стандарту EBU R128"
                AppSwitch {
                    checked: page.s.audio.normalize
                    onToggled: settingsController.set("audio.normalize", checked)
                }
            }

            SettingsRow {
                label: "Встраивать обложку"
                AppSwitch {
                    checked: page.s.audio.embed_cover
                    onToggled: settingsController.set("audio.embed_cover", checked)
                }
            }

            // «Сохранять теги» отсюда убрана: её значение не читал никто, а
            // теги на самом деле включает «Записывать метаданные в файл» в
            // разделе «Загрузка». Две галочки про одно и то же, и работала
            // из них другая.
        }

        // ---------------------------------------------- субтитры

        SettingsSection {
            visible: page.settingsGroup === "download"
            title: "Субтитры"
            iconName: Icons.subtitles
            description: "По умолчанию субтитры не скачиваются — они выбираются на главном экране."

            SettingsRow {
                label: "Языки по умолчанию"
                hint: "Коды через запятую, например: ru, en"
                AppTextField {
                    width: parent.width
                    text: page.s.subtitles.languages.join(", ")
                    onEditingFinished: settingsController.set("subtitles.languages", text)
                }
            }

            SettingsRow {
                label: "Включать автоматические субтитры"
                AppSwitch {
                    checked: page.s.subtitles.include_automatic
                    onToggled: settingsController.set("subtitles.include_automatic", checked)
                }
            }

            SettingsRow {
                advanced: true
                label: "Формат файла"
                AppComboBox {
                    width: parent.width
                    model: settingsController.subtitleFormatChoices
                    textRole: "label"
                    valueRole: "value"
                    Component.onCompleted: currentIndex = indexOf(page.s.subtitles.format)
                    onActivated: function(i) { settingsController.set("subtitles.format", model[i].value); }
                }
            }

            SettingsRow {
                advanced: true
                label: "Встраивать субтитры в контейнер"
                hint: "Отдельной дорожкой — изображение не изменяется"
                AppSwitch {
                    checked: page.s.subtitles.embed
                    onToggled: settingsController.set("subtitles.embed", checked)
                }
            }

            SettingsRow {
                advanced: true
                label: "Накладывать субтитры на изображение"
                hint: "Требует перекодирования видео"
                AppSwitch {
                    checked: page.s.subtitles.burn_in
                    onToggled: settingsController.set("subtitles.burn_in", checked)
                }
            }
        }

        // ---------------------------------------------- cookies

        SettingsSection {
            visible: page.settingsGroup === "download"
            title: "Cookies"
            iconName: Icons.lock
            description: "Нужны там, где сервис просит войти в аккаунт: приватная запись, " +
                         "возрастное ограничение, «подтвердите, что вы не робот». Приложение " +
                         "не хранит их у себя — читает у браузера в момент загрузки, никуда " +
                         "не отправляет и не записывает в логи."

            SettingsRow {
                label: "Текущее состояние"
                hint: settingsController.cookieStatus
                controlWidth: 0
            }

            SettingsRow {
                label: "Использовать cookies браузера"
                hint: "В списке только те браузеры, что стоят на этом компьютере. " +
                      "Открытый Chrome свою базу не отдаёт, а Edge шифрует её " +
                      "по-новому — тогда берите файл"
                AppComboBox {
                    width: parent.width
                    model: settingsController.browserChoices
                    textRole: "label"
                    valueRole: "value"
                    Component.onCompleted: currentIndex = indexOf(page.s.cookies.browser)
                    onActivated: function(i) { settingsController.setCookieBrowser(model[i].value); }
                }
            }

            SettingsRow {
                label: "Файл cookies.txt"
                hint: settingsController.cookieChecking ? settingsController.cookieAnswer
                      : "Выгружается расширением браузера: «Get cookies.txt LOCALLY» " +
                      "для Chrome, «cookies.txt» для Firefox. Работает всегда — и с " +
                      "открытым браузером, и с новым шифрованием"
                AppButton {
                    text: page.s.cookies.file.length > 0 ? "Заменить файл" : "Выбрать файл"
                    iconName: Icons.folder
                    variant: "secondary"
                    onClicked: cookieFileDialog.open()
                }
            }

            SettingsRow {
                label: "Не использовать cookies"
                hint: "Выбор браузера снимается, копия файла удаляется"
                AppButton {
                    text: "Отключить"
                    iconName: Icons.remove
                    variant: "ghost"
                    enabled: settingsController.hasCookies
                    onClicked: settingsController.forgetCookies()
                }
            }

            SettingsRow {
                // Проверка — для случая, когда что-то не так: обычному
                // человеку хватает того, что он видит в состоянии.
                advanced: true
                label: "Проверить сейчас"
                hint: "Приложение попробует прочитать cookies и скажет, что вышло"
                AppButton {
                    text: "Проверить"
                    iconName: Icons.check
                    variant: "secondary"
                    enabled: !settingsController.cookieChecking
                    onClicked: settingsController.checkCookies()
                }
            }

            SettingsRow {
                advanced: true
                visible: settingsController.cookieAnswer.length > 0
                label: "Ответ"
                hint: settingsController.cookieAnswer
                controlWidth: 0
            }
        }

        SettingsSection {
            visible: page.settingsGroup === "download"
            title: "Инструменты загрузки"
            iconName: Icons.more

            SettingsRow {
                label: "FFmpeg"
                hint: appController.ffmpegAvailable
                      ? settingsController.ffmpegPath
                      : "Не найден. Переустановите приложение — FFmpeg входит " +
                        "в установщик. Без него недоступны объединение дорожек, " +
                        "смена разрешения и преобразование звука."
                warning: !appController.ffmpegAvailable
                controlWidth: 0
            }

            SettingsRow {
                advanced: true
                label: "Свой путь к FFmpeg"
                hint: "Если хотите использовать не тот, что идёт с приложением"
                AppButton {
                    width: parent.width
                    text: "Указать вручную"
                    variant: "secondary"
                    iconName: Icons.folder
                    onClicked: ffmpegDialog.open()
                }
            }

            SettingsRow {
                advanced: true
                label: "FFprobe"
                hint: settingsController.ffprobePath
                controlWidth: 0
            }

            SettingsRow {
                advanced: true
                label: "Только IPv4"
                hint: "Помогает, когда скачивание замирает на подключении по IPv6"
                AppSwitch {
                    checked: page.s.network.force_ipv4
                    onToggled: settingsController.set("network.force_ipv4", checked)
                }
            }

            // Только число, без кнопки: yt-dlp обновляется до запуска
            // приложения, с проверкой годности и откатом.
            SettingsRow {
                advanced: true
                label: "Версия yt-dlp"
                hint: "Установлено: " + settingsController.ytdlpVersion
            }
        }

        // ---------------------------------------------- плеер и комната

        // ---------------------------------------------- горячие клавиши

        SettingsSection {
            visible: page.settingsGroup === "player"
            title: "Горячие клавиши"
            iconName: Icons.settings
            description: "Работают, когда активна игра, а не приложение: окно " +
                         "просмотра смотрят во время игры, и мышь занята. " +
                         "Часть сочетаний бывает занята другими программами — " +
                         "тогда приложение берёт запасное и говорит об этом."

            Repeater {
                model: settingsController.hotkeyRows

                delegate: SettingsRow {
                    required property var modelData

                    label: modelData.label
                    hint: hotkeyAnswers[modelData.action] || ""

                    HotkeyField {
                        width: parent.width
                        action: modelData.action
                        combination: modelData.combination
                        onAssigned: function(text) {
                            var trouble = settingsController.setHotkey(
                                modelData.action, text);
                            page.rememberHotkeyAnswer(
                                modelData.action,
                                trouble.length > 0 ? trouble : "Назначено: " + text);
                        }
                    }
                }
            }
        }

        SettingsSection {
            visible: page.settingsGroup === "player"
            title: "Плеер и совместный просмотр"
            iconName: Icons.play

            // Адрес сервера сюда не вернётся: серверов может быть несколько,
            // и выбирают их в меню слева — там же, где добавляют чужой по
            // ссылке и ставят свой на VPS. Настройка на одно поле означала
            // бы один сервер на всё приложение.

            SettingsRow {
                label: "Имя в комнате"
                hint: "Как вас видят остальные. Пусто — имя пользователя Windows."

                AppTextField {
                    width: parent.width
                    placeholderText: "Аня"
                    text: page.s.watch.display_name
                    onEditingFinished: settingsController.set("watch.display_name", text)
                }
            }

            SettingsRow {
                label: "Включать следующий ролик сам"
                hint: "Действует и в «Плеере», и в комнате. В комнате переключает хозяин"
                AppSwitch {
                    checked: page.s.watch.autoplay_next
                    onToggled: settingsController.set("watch.autoplay_next", checked)
                }
            }

            SettingsRow {
                label: "Прятать окно на долгой паузе"
                hint: "Действует и в «Плеере», и в комнате. Кнопка «Играть» " +
                      "снова покажет окно"
                AppSwitch {
                    checked: page.s.watch.auto_hide_on_pause
                    onToggled: settingsController.set("watch.auto_hide_on_pause", checked)
                }
            }

            SettingsRow {
                visible: page.s.watch.auto_hide_on_pause
                label: "Через сколько секунд прятать"
                hint: "От 5 секунд до 1 часа"
                AppTextField {
                    width: parent.width
                    text: page.s.watch.auto_hide_pause_seconds
                    validator: IntValidator {
                        bottom: settingsController.autoHidePauseMinSeconds
                        top: settingsController.autoHidePauseMaxSeconds
                    }
                    onEditingFinished: settingsController.set(
                        "watch.auto_hide_pause_seconds", text)
                }
            }

            // Прозрачность окна, громкость, устройство звука, сквозные клики и
            // горячие клавиши здесь не повторяются: они лежат в блоке «Окно
            // плеера поверх окон» и на «Плеере», и в «Совместном просмотре» —
            // там, где на них смотрят во время просмотра.
        }

        // ---------------------------------------------- дополнительно

        SettingsSection {
            id: advancedSection
            visible: page.settingsGroup === "general"
            title: "Диагностика и данные"
            iconName: Icons.more

            SettingsRow {
                advanced: true
                label: "Уровень логирования"
                hint: "DEBUG записывает подробности для поиска ошибок"
                AppComboBox {
                    width: parent.width
                    model: settingsController.logLevels
                    Component.onCompleted: currentIndex = Math.max(0, model.indexOf(page.s.advanced.log_level))
                    onActivated: function(i) { settingsController.set("advanced.log_level", model[i]); }
                }
            }

            SettingsRow {
                visible: page.s.advanced.log_level === "DEBUG" && settingsController.showAdvanced
                label: "Сервер отладочных журналов"
                hint: "Выберите, куда отправлять отчёты. Удалить выбор можно ниже"
                controlWidth: 0

                ColumnLayout {
                    width: parent.width
                    spacing: Theme.spacingSmall

                    AppComboBox {
                        id: debugServerChoice
                        width: parent.width
                        model: [{ id: "", name: "Выберите сервер…" }].concat(
                            watchController.servers.filter(function(server) { return server.secure; }))
                        textRole: "name"
                        valueRole: "id"
                        enabled: model.length > 1
                        function showSavedChoice() {
                            currentIndex = indexOf(watchController.diagnosticServerId);
                        }
                        Component.onCompleted: showSavedChoice()
                        Connections {
                            target: watchController
                            function onServersChanged() {
                                debugServerChoice.showSavedChoice();
                            }
                        }
                        onActivated: function(i) {
                            const server = model[i];
                            if (!server || !server.id) return;
                            if (server.diagnosticsConsent)
                                watchController.selectDiagnosticServer(server.id);
                            else
                                diagnosticConsentDialog.show(server.id, server.name, server.url, true);
                            // Пока согласие не дано, выбранным остаётся
                            // прежний сервер. Диалог обновит список при «Разрешить».
                            Qt.callLater(function() { debugServerChoice.showSavedChoice(); });
                        }
                    }

                    Text {
                        textFormat: Text.PlainText
                        visible: debugServerChoice.model.length === 1
                        Layout.fillWidth: true
                        text: "Добавьте защищённый сервер в разделе «Серверы»"
                        wrapMode: Text.WordWrap
                        font.family: Theme.fontFamily
                        font.pixelSize: Theme.fontSmall
                        color: Theme.textMuted
                    }

                    RowLayout {
                        Layout.fillWidth: true
                        visible: watchController.diagnosticServerId !== ""
                        Text {
                            textFormat: Text.PlainText
                            Layout.fillWidth: true
                            text: "Выбран: " + watchController.diagnosticServerName
                            wrapMode: Text.WrapAnywhere
                            font.family: Theme.fontFamily
                            font.pixelSize: Theme.fontSmall
                            color: Theme.text
                        }
                        AppButton {
                            text: "Отправить"
                            variant: "secondary"
                            onClicked: watchController.sendDiagnosticNow()
                        }
                        AppButton {
                            text: "Удалить"
                            variant: "ghost"
                            onClicked: watchController.clearDiagnosticServer()
                        }
                    }
                    Text {
                        textFormat: Text.PlainText
                        Layout.fillWidth: true
                        visible: text.length > 0
                        text: watchController.diagnosticSendStatus
                        wrapMode: Text.WordWrap
                        font.family: Theme.fontFamily
                        font.pixelSize: Theme.fontSmall
                        color: Theme.textMuted
                    }
                }
            }

            SettingsRow {
                label: "Логи приложения"
                hint: settingsController.logPath
                AppButton {
                    width: parent.width
                    text: "Открыть папку логов"
                    variant: "secondary"
                    iconName: Icons.folder
                    onClicked: appController.openLogsFolder()
                }
            }

            SettingsRow {
                label: "Временные файлы"
                hint: "Каталог данных: " + settingsController.dataPath
                AppButton {
                    width: parent.width
                    text: "Очистить кеш"
                    enabled: !settingsController.cacheCleaning
                    variant: "secondary"
                    iconName: Icons.clear
                    onClicked: settingsController.clearCaches()
                }
            }
        }

        // ---------------------------------------------- о программе

        Card {
            visible: page.settingsGroup === "general"
            Layout.fillWidth: true
            Layout.bottomMargin: Theme.spacingHuge
            Layout.preferredHeight: aboutColumn.implicitHeight + Theme.spacingLarge * 2
            elevated: false

            ColumnLayout {
                id: aboutColumn
                anchors.fill: parent
                anchors.margins: Theme.spacingLarge
                spacing: Theme.spacingSmall

                Text {
                    id: aboutVersion
                    textFormat: Text.PlainText
                    text: "MDA " + appController.appFullVersion
                    font.family: Theme.displayFamily
                    font.pixelSize: Theme.fontMedium
                    font.weight: Theme.weightBold
                    color: aboutVersionMouse.containsMouse ? Theme.accent : Theme.text
                    font.underline: aboutVersionMouse.containsMouse

                    MouseArea {
                        id: aboutVersionMouse
                        anchors.fill: parent
                        enabled: appController.releaseNotesAvailable
                        hoverEnabled: true
                        cursorShape: enabled ? Qt.PointingHandCursor : Qt.ArrowCursor
                        onClicked: appController.openReleaseNotes()
                    }
                }

                Text {
                    textFormat: Text.PlainText
                    visible: appController.buildDate.length > 0
                    text: "Собрано " + appController.buildDate
                    font.family: Theme.fontFamily
                    font.pixelSize: Theme.fontTiny
                    color: Theme.textFaint
                }

                Text {
                    textFormat: Text.PlainText
                    Layout.fillWidth: true
                    text: appController.legalNotice
                    font.family: Theme.fontFamily
                    font.pixelSize: Theme.fontSmall
                    color: Theme.textMuted
                    wrapMode: Text.WordWrap
                }

                Text {
                    textFormat: Text.PlainText
                    Layout.fillWidth: true
                    Layout.topMargin: Theme.spacingTiny
                    text: "Python " + appController.pythonVersion +
                          " · yt-dlp " + settingsController.ytdlpVersion +
                          (appController.isPortable ? " · portable-режим" : "")
                    font.family: Theme.fontFamily
                    font.pixelSize: Theme.fontTiny
                    color: Theme.textFaint
                }
            }
        }

        Card {
            Layout.fillWidth: true
            Layout.preferredHeight: deckyColumn.implicitHeight + Theme.spacingLarge * 2
            visible: page.settingsGroup === "general" && appController.deckyPluginInstalled
            elevated: false

            ColumnLayout {
                id: deckyColumn
                anchors.fill: parent
                anchors.margins: Theme.spacingLarge
                spacing: Theme.spacingSmall

                Text {
                    textFormat: Text.PlainText
                    text: "Плагин Decky Loader"
                    font.family: Theme.displayFamily
                    font.pixelSize: Theme.fontMedium
                    font.weight: Theme.weightBold
                    color: Theme.text
                }

                Text {
                    textFormat: Text.PlainText
                    Layout.fillWidth: true
                    wrapMode: Text.WordWrap
                    text: "Управление плагином MDA на SteamOS. Само приложение при удалении плагина останется."
                    font.family: Theme.fontFamily
                    font.pixelSize: Theme.fontSmall
                    color: Theme.textMuted
                }

                RowLayout {
                    Layout.topMargin: Theme.spacingSmall
                    spacing: Theme.spacingSmall

                    AppButton {
                        text: "Переустановить плагин"
                        iconName: Icons.refresh
                        enabled: !appController.deckyPluginBusy
                        onClicked: appController.requestDeckyPluginReinstall()
                    }
                    AppButton {
                        text: "Удалить плагин"
                        iconName: Icons.remove
                        variant: "danger"
                        enabled: !appController.deckyPluginBusy
                        onClicked: deckyRemoveDialog.open()
                    }
                }

                Text {
                    textFormat: Text.PlainText
                    Layout.fillWidth: true
                    visible: appController.deckyPluginState === "installed"
                             || appController.deckyPluginState === "removing"
                             || appController.deckyPluginState === "remove_failed"
                    text: appController.deckyPluginDetail
                    font.family: Theme.fontFamily
                    font.pixelSize: Theme.fontSmall
                    color: appController.deckyPluginState === "remove_failed"
                           ? Theme.danger : Theme.textMuted
                    wrapMode: Text.WordWrap
                }
            }
        }

        // Удаление в самом низу и последним: искать деинсталлятор человеку
        // негде — установка идёт в профиль, а не в «Program Files», и в
        // «Параметрах → Приложения» его находят не все.
        Card {
            Layout.fillWidth: true
            Layout.bottomMargin: Theme.spacingHuge
            Layout.preferredHeight: removeColumn.implicitHeight + Theme.spacingLarge * 2
            visible: page.settingsGroup === "general" && settingsController.canUninstall
            elevated: false

            ColumnLayout {
                id: removeColumn
                anchors.fill: parent
                anchors.margins: Theme.spacingLarge
                spacing: Theme.spacingSmall

                Text {
                    textFormat: Text.PlainText
                    text: "Удалить приложение"
                    font.family: Theme.displayFamily
                    font.pixelSize: Theme.fontMedium
                    font.weight: Theme.weightBold
                    color: Theme.text
                }

                Text {
                    textFormat: Text.PlainText
                    Layout.fillWidth: true
                    wrapMode: Text.WordWrap
                    text: "Скачанные видео и музыка останутся на месте. "
                          + "Об истории, настройках и cookies спросим отдельно."
                    font.family: Theme.fontFamily
                    font.pixelSize: Theme.fontSmall
                    color: Theme.textMuted
                }

                AppButton {
                    Layout.topMargin: Theme.spacingSmall
                    text: "Удалить MDA"
                    variant: "danger"
                    iconName: Icons.remove
                    // Вопрос задаёт приложение, а не деинсталлятор: своё
                    // окно тот рисует средствами Windows, и тёмная шапка
                    // поверх системной середины выглядела заплаткой.
                    onClicked: uninstallDialog.open()
                }
            }
        }
    }

    // ---------------------------------------------------- диалоги

    UninstallDialog {
        id: uninstallDialog
    }

    AppDialog {
        id: deckyRemoveDialog
        title: "Удалить плагин Decky?"
        iconName: Icons.remove
        preferredWidth: 460

        ColumnLayout {
            width: parent ? parent.width : 420
            spacing: Theme.spacing

            Text {
                textFormat: Text.PlainText
                Layout.fillWidth: true
                wrapMode: Text.WordWrap
                text: "Из Decky Loader удалится только плагин MDA. Приложение и ваши файлы останутся."
                font.family: Theme.fontFamily
                font.pixelSize: Theme.fontBody
                color: Theme.text
            }

            AppButton {
                Layout.fillWidth: true
                text: "Удалить плагин"
                variant: "danger"
                iconName: Icons.remove
                onClicked: {
                    deckyRemoveDialog.close();
                    appController.uninstallDeckyPlugin();
                }
            }
            AppButton {
                Layout.fillWidth: true
                text: "Отмена"
                variant: "danger"
                onClicked: deckyRemoveDialog.close()
            }
        }
    }

    FolderDialog {
        id: folderDialog
        title: "Выберите папку для загрузок"
        onAccepted: settingsController.setDownloadDirectory(selectedFolder.toString())
    }

    ColorPickerDialog {
        id: colorPicker
        // Прозрачность отбрасываем: настройки хранят «#rrggbb», а
        // полупрозрачная кнопка выглядит сломанной, а не оформленной.
        onPicked: function(value) {
            appController.accentColor =
                Qt.rgba(value.r, value.g, value.b, 1).toString();
        }
    }

    FileDialog {
        id: cookieFileDialog
        title: "Выберите файл cookies.txt"
        nameFilters: ["Файлы cookies (*.txt)", "Все файлы (*)"]
        onAccepted: {
            settingsController.setCookieFile(selectedFile.toString());
        }
    }

    FileDialog {
        id: ffmpegDialog
        title: "Укажите ffmpeg.exe"
        nameFilters: ["Исполняемые файлы (*.exe)", "Все файлы (*)"]
        onAccepted: settingsController.setFfmpegPath(selectedFile.toString())
    }

    AppDialog {
        id: resetDialog
        title: "Сбросить настройки"
        iconName: Icons.warning
        iconColor: Theme.warning
        preferredWidth: 460

        ColumnLayout {
            width: parent ? parent.width : 400
            spacing: Theme.spacing

            Text {
                textFormat: Text.PlainText
                Layout.fillWidth: true
                text: "Все параметры вернутся к значениям по умолчанию. Папка загрузок, импортированные cookies и серверы комнат сохранятся."
                font.family: Theme.fontFamily
                font.pixelSize: Theme.fontBody
                color: Theme.text
                wrapMode: Text.WordWrap
            }

            RowLayout {
                Layout.fillWidth: true
                Layout.bottomMargin: Theme.spacing
                spacing: Theme.spacingSmall

                Item { Layout.fillWidth: true }

                AppButton {
                    text: "Отмена"
                    variant: "danger"
                    onClicked: resetDialog.close()
                }
                AppButton {
                    text: "Сбросить"
                    variant: "danger"
                    onClicked: {
                        settingsController.resetSettings();
                        resetDialog.close();
                    }
                }
            }
        }
    }

}
