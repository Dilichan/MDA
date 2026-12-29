import QtQuick
import QtQuick.Controls.Basic
import QtQuick.Layouts
import QtQuick.Window
import Qt.labs.platform as Platform

import themes
import "components"
import "pages"
import "dialogs"

ApplicationWindow {
    id: window

    /*
        Размеры считаются от экрана, а не задаются числом.

        1366×768 — до сих пор одно из самых частых разрешений ноутбуков,
        а при масштабе 125% это 1092×594 точки интерфейса. Окно высотой
        800 туда не помещалось вовсе, а предел в 620 не давал уменьшить
        его до экрана: нижний край с кнопками уезжал под панель задач.
        Проверяется `python -m checks.hardware --only экраны`.
    */
    /*
        Зазор от края экрана — числом, а не токеном набора.

        Это поправка на панель задач и рамку окна, а не оформление. Пока
        здесь стоял `Theme.spacingHuge`, размер окна был привязан к набору:
        смена оформления пересчитывала привязку и схлопывала окно до
        стартового размера — то, что пользователь растянул руками,
        пропадало. Набор со своим отступом двигал окно ещё и сам по себе:
        1180×772 превращались в 740×740.
    */
    readonly property int screenGap: 28

    width: Math.min(1180, Screen.desktopAvailableWidth - screenGap)
    height: Math.min(800, Screen.desktopAvailableHeight - screenGap)
    minimumWidth: Math.min(900, Screen.desktopAvailableWidth)
    minimumHeight: Math.min(620, Screen.desktopAvailableHeight)
    visible: true
    title: "MDA"
    color: Theme.background

    /*
        Прозрачностью самого окна не анимируем ничего и никогда.

        Плавное проявление окна выглядело хорошо ровно до первой машины с
        видеокартой AMD: прозрачность окна Windows делает через layered
        window поверх того же D3D11, которым рисует сцена, и драйвер
        (`amdxx64.dll`) падал с нарушением доступа через две секунды после
        запуска. Приложение считало это отказом видеокарты и спускалось на
        программную отрисовку — у человека пропадали половина меню и
        содержимое страниц.

        Прозрачность окна остаётся только у живых проверок: они рисуют
        настоящее окно, но человеку его не показывают
        (`checks/common.transparent_window`). Анимировать её нельзя —
        значение выставляется один раз и не трогается.
    */

    Behavior on color { ColorAnimation { duration: Theme.animNormal } }

    // Тема управляется контроллером (учитывает системную тему Windows).
    Binding {
        target: Theme
        property: "dark"
        value: appController.darkMode
    }
    Binding {
        target: Theme
        property: "accentBase"
        value: appController.accentColor
    }
    Binding {
        target: Theme
        property: "accentMode"
        value: appController.accentMode
    }
    Binding {
        target: Theme
        property: "accentPulseSeconds"
        value: appController.accentPulseSeconds
    }
    /*
        Живой акцент перекрашивает весь интерфейс: каждый шаг запускает
        Behavior у всех элементов, и сцена рисуется шестьдесят раз в
        секунду. Замер на настоящем окне: 14,6% ядра при движении против
        1,6% в покое.

        Поэтому те же условия, что у остальных анимаций. Свёрнутое в панель
        задач окно остаётся `visible: true` — Windows показывает миниатюру,
        — а окно позади чужого стоило 11,5% ядра, пока на него никто не
        смотрел. Вернули фокус — движение продолжилось.
    */
    Binding {
        target: Theme
        property: "visibleNow"
        // Само правило — в services/power.PowerSaver: там же, где частота
        // снимков очереди. Здесь оно только отдаётся набору.
        value: powerSaver.visibleNow
    }

    property alias toasts: toastArea

    // ---------------------------------------------------------------- макет

    RowLayout {
        anchors.fill: parent
        spacing: 0

        // ------------------------------------------------------ боковое меню
        Rectangle {
            id: sidebar
            Layout.fillHeight: true
            Layout.preferredWidth: collapsed ? Theme.sidebarCollapsed : Theme.sidebarWidth
            color: Theme.surface

            /*
                Свёрнутое меню: узкое окно сворачивает его само, а на
                широком решает человек кнопкой. Его выбор переживает
                перезапуск — иначе разворачивать пришлось бы каждый раз.
            */
            readonly property bool narrow: window.width < 1020
            readonly property bool collapsed:
                narrow || settingsController.values.window.sidebar_collapsed

            Behavior on Layout.preferredWidth {
                NumberAnimation { duration: Theme.animNormal; easing.type: Easing.OutCubic }
            }
            Behavior on color { ColorAnimation { duration: Theme.animNormal } }

            Rectangle {
                anchors.right: parent.right
                width: Theme.borderWidth
                height: parent.height
                color: Theme.border
            }

            ColumnLayout {
                anchors.fill: parent
                anchors.margins: Theme.spacingSmall
                anchors.topMargin: Theme.spacing
                spacing: Theme.spacingTiny

                // Логотип
                Item {
                    Layout.fillWidth: true
                    // Свёрнутому меню кнопка рядом со знаком не помещается:
                    // она уходит под него, и шапка становится выше ровно на
                    // её рост. Раньше кнопка наезжала на сам знак.
                    Layout.preferredHeight: sidebar.collapsed && !sidebar.narrow
                                            ? 48 + foldButton.height + Theme.spacingSmall
                                            : 48
                    Layout.bottomMargin: Theme.spacing

                    Behavior on Layout.preferredHeight {
                        NumberAnimation { duration: Theme.animNormal; easing.type: Easing.OutCubic }
                    }

                    // Знак приложения. Набор оформления может подменить его
                    // файлом images/logo — тогда рисуется он, без плашки.
                    Item {
                        id: logoMark
                        objectName: "appMark"
                        x: sidebar.collapsed ? (parent.width - width) / 2 : 10
                        // По верху, а не по центру шапки: у свёрнутого меню
                        // шапка выше, и знак уезжал бы вниз вместе с ней.
                        y: (48 - height) / 2
                        width: 34
                        height: 34

                        Behavior on x { NumberAnimation { duration: Theme.animNormal; easing.type: Easing.OutCubic } }

                        BrandMark { anchors.fill: parent }
                    }

                    ColumnLayout {
                        anchors.left: logoMark.right
                        anchors.leftMargin: Theme.spacing
                        anchors.right: parent.right
                        anchors.verticalCenter: logoMark.verticalCenter
                        spacing: 0
                        // Подпись гаснет ровно столько же, сколько едет
                        // ширина: разные длительности и давали рывок.
                        opacity: sidebar.collapsed ? 0 : 1
                        visible: opacity > 0.01
                        Behavior on opacity {
                            NumberAnimation { duration: Theme.animNormal; easing.type: Easing.OutCubic }
                        }

                        Text {
                            id: sidebarVersion
                            textFormat: Text.PlainText
                            text: "MDA"
                            font.family: Theme.displayFamily
                            font.pixelSize: Theme.fontMedium
                            font.weight: Theme.weightBold
                            color: Theme.text
                            elide: Text.ElideRight
                            Layout.fillWidth: true
                        }
                        Text {
                            textFormat: Text.PlainText
                            // Номер сборки виден сразу: по скриншоту от
                            // пользователя понятно, какая версия у него стоит.
                            text: "версия " + appController.appFullVersion
                            elide: Text.ElideRight
                            Layout.fillWidth: true
                            font.family: Theme.fontFamily
                            font.pixelSize: Theme.fontTiny
                            color: sidebarVersionMouse.containsMouse ? Theme.accent : Theme.textFaint
                            font.underline: sidebarVersionMouse.containsMouse

                            MouseArea {
                                id: sidebarVersionMouse
                                anchors.fill: parent
                                enabled: appController.releaseNotesAvailable
                                hoverEnabled: true
                                cursorShape: enabled ? Qt.PointingHandCursor : Qt.ArrowCursor
                                onClicked: appController.openReleaseNotes()
                            }
                        }
                    }

                    /*
                        Свернуть меню руками.

                        На узком окне меню сворачивается само, и кнопка там
                        не нужна: разворачивать всё равно некуда. Выбор
                        человека хранится в настройках — иначе меню
                        разворачивалось бы при каждом запуске.
                    */
                    IconButton {
                        id: foldButton
                        objectName: "sidebarFold"
                        // Развёрнутое меню держит кнопку справа от подписи,
                        // свёрнутое — под знаком: рядом с ним места нет.
                        x: sidebar.collapsed
                           ? (parent.width - width) / 2
                           : parent.width - width
                        y: sidebar.collapsed
                           ? logoMark.y + logoMark.height + Theme.spacingSmall
                           : logoMark.y + (logoMark.height - height) / 2
                        visible: !sidebar.narrow
                        iconName: sidebar.collapsed ? Icons.forward : Icons.back
                        tooltip: sidebar.collapsed ? "Развернуть меню" : "Свернуть меню"
                        onClicked: settingsController.set(
                            "window.sidebar_collapsed", !sidebar.collapsed)

                        // Едет столько же, сколько сама ширина меню: разные
                        // длительности и давали рваное движение.
                        Behavior on x {
                            NumberAnimation { duration: Theme.animNormal; easing.type: Easing.OutCubic }
                        }
                        Behavior on y {
                            NumberAnimation { duration: Theme.animNormal; easing.type: Easing.OutCubic }
                        }
                    }
                }

                // Сначала ежедневный сценарий: войти в комнату, выбрать
                // сервер и открыть личный плеер.

                NavItem {
                    Layout.fillWidth: true
                    text: "Комнаты"
                    iconName: Icons.rooms
                    tooltipText: "Комнаты совместного просмотра"
                    collapsed: sidebar.collapsed
                    active: appController.currentRoute === "watch"
                    badgeCount: watchController.inRoom
                                ? watchController.memberCount
                                : watchController.publicRoomCount
                    onClicked: appController.navigateTo("watch")
                }

                // Серверы — свой раздел, а не строка в настройках: их
                // несколько, у каждого своё имя, адрес и сертификат.
                NavItem {
                    Layout.fillWidth: true
                    text: "Серверы"
                    iconName: Icons.link
                    collapsed: sidebar.collapsed
                    active: appController.currentRoute === "servers"
                    badgeCount: watchController.serverCount
                    onClicked: appController.navigateTo("servers")
                }

                NavItem {
                    Layout.fillWidth: true
                    text: "Плеер"
                    iconName: Icons.play
                    collapsed: sidebar.collapsed
                    active: appController.currentRoute === "player"
                    onClicked: appController.navigateTo("player")
                }

                NavDivider {}

                // Загрузка, очередь и история — этапы одного дела. Внутри
                // раздела между ними переключает одна строка вкладок.
                NavItem {
                    Layout.fillWidth: true
                    text: "Загрузки"
                    iconName: Icons.download
                    collapsed: sidebar.collapsed
                    active: appController.currentRoute === "download"
                            || appController.currentRoute === "queue"
                            || appController.currentRoute === "history"
                    badgeCount: queueController.activeCount
                    onClicked: {
                        if (!active)
                            appController.navigateTo("download");
                    }
                }

                NavItem {
                    Layout.fillWidth: true
                    text: "Конвертер"
                    iconName: Icons.converter
                    collapsed: sidebar.collapsed
                    active: appController.currentRoute === "converter"
                    onClicked: appController.navigateTo("converter")
                }

                Item { Layout.fillHeight: true }

                // Правовое уведомление
                Text {
                    textFormat: Text.PlainText
                    Layout.fillWidth: true
                    Layout.margins: Theme.spacingSmall
                    Layout.bottomMargin: Theme.spacing
                    visible: !sidebar.collapsed
                    text: appController.legalNotice
                    font.family: Theme.fontFamily
                    font.pixelSize: Theme.fontTiny
                    color: Theme.textFaint
                    wrapMode: Text.WordWrap
                    lineHeight: 1.25
                }

                NavItem {
                    Layout.fillWidth: true
                    text: "Настройки"
                    iconName: Icons.settings
                    collapsed: sidebar.collapsed
                    active: appController.currentRoute === "settings"
                    onClicked: appController.navigateTo("settings")
                }

                // Переключатель темы
                Item {
                    Layout.fillWidth: true
                    Layout.preferredHeight: 42

                    IconButton {
                        id: themeButton
                        anchors.verticalCenter: parent.verticalCenter
                        x: sidebar.collapsed ? (parent.width - width) / 2 : Theme.spacingSmall
                        iconName: Theme.dark ? Icons.light : Icons.darkMode
                        size: 34
                        tooltip: Theme.dark ? "Светлая тема" : "Тёмная тема"
                        onClicked: appController.toggleTheme()
                        Behavior on x { NumberAnimation { duration: Theme.animNormal; easing.type: Easing.OutCubic } }
                    }

                    Text {
                        textFormat: Text.PlainText
                        anchors.verticalCenter: parent.verticalCenter
                        anchors.left: themeButton.right
                        anchors.leftMargin: Theme.spacingSmall
                        visible: !sidebar.collapsed
                        text: appController.themeMode === "system"
                              ? "Тема: как в Windows"
                              : (Theme.dark ? "Тёмная тема" : "Светлая тема")
                        font.family: Theme.fontFamily
                        font.pixelSize: Theme.fontTiny
                        color: Theme.textFaint
                        elide: Text.ElideRight
                    }
                }
            }
        }

        // ------------------------------------------------------ содержимое
        StackLayout {
            id: pages
            // По имени его находит обход страниц (checks/pages.py).
            objectName: "pageStack"
            Layout.fillWidth: true
            Layout.fillHeight: true
            currentIndex: appController.currentPage

            // Страница собирается при первом открытии: восемь сразу стоили
            // полторы секунды до появления окна, а нужна человеку одна.
            LazyPage { id: homePage; page: "HomePage"; pageIndex: 0; current: pages.currentIndex }
            LazyPage { page: "QueuePage";     pageIndex: 1; current: pages.currentIndex }
            LazyPage { page: "HistoryPage";   pageIndex: 2; current: pages.currentIndex }
            LazyPage {
                page: "SettingsPage"; pageIndex: 3; current: pages.currentIndex
                onLoaded: {
                    if (item)
                        item.trayAvailable = Qt.binding(function() { return tray.available; });
                }
            }
            LazyPage { page: "ConverterPage"; pageIndex: 4; current: pages.currentIndex }
            LazyPage { page: "WatchPage";     pageIndex: 5; current: pages.currentIndex }
            LazyPage { page: "PlayerPage";    pageIndex: 6; current: pages.currentIndex }
            LazyPage { page: "ServersPage";   pageIndex: 7; current: pages.currentIndex }
        }
    }

    // ---------------------------------------------------------------- оверлеи

    ToastArea {
        id: toastArea
        anchors.fill: parent
        z: 100
    }

    PlaylistDialog  { id: playlistDialog }
    DuplicateDialog { id: duplicateDialog }
    ErrorDialog     { id: errorDialog }
    ReleaseNotesDialog { id: releaseNotesDialog }
    DeckyInstallDialog { id: deckyInstallDialog }
    AchievementDialog {
        id: achievementDialog
        onAcknowledged: function(identity) {
            if (typeof achievementController !== "undefined")
                achievementController.acknowledge(identity)
        }
    }
    Connections {
        target: achievementDialog
        function onClosed() { Qt.callLater(window.presentAchievement); }
    }
    function presentAchievement() {
        if (typeof achievementController !== "undefined"
                && achievementController.canPresent && !achievementDialog.opened) {
            achievementDialog.notice = achievementController.pending
            achievementDialog.open()
        }
    }
    Item {
        readonly property bool presented: window.visible && Theme.visibleNow
                                         && appController.startupDialogsPending !== true
        onPresentedChanged: {
            if (typeof achievementController !== "undefined")
                achievementController.setPresented(presented)
        }
        Component.onCompleted: {
            if (typeof achievementController !== "undefined")
                achievementController.setPresented(presented)
        }
        Connections {
            target: typeof achievementController !== "undefined" ? achievementController : null
            function onChanged() { window.presentAchievement(); }
        }
    }

    Connections {
        target: releaseNotesDialog
        function onClosed() { appController.requestDeckyPluginIfNeeded(); }
    }

    AddServerDialog {
        id: addServerDialog
        controller: watchController
    }

    InstallServerDialog {
        id: installServerDialog
        controller: watchController
        installer: vpsInstaller
    }

    RemoveServerDialog {
        id: removeServerDialog
        controller: watchController
        installer: vpsInstaller
    }

    ServerSettingsDialog {
        id: serverSettingsDialog
        controller: watchController
        installer: vpsInstaller
    }

    ServerLogsDialog {
        id: serverLogsDialog
        installer: vpsInstaller
        applicationController: appController
    }

    ServerStatisticsDialog {
        id: serverStatisticsDialog
        installer: vpsInstaller
        preferences: settingsController
    }

    DiagnosticConsentDialog { id: diagnosticConsentDialog }

    HostKeyDialog {
        id: hostKeyDialog
        installer: vpsInstaller
    }
    ConflictDialog {
        id: conflictDialog
        // Задача ждёт ответа перед скачиванием и не начнёт качать, пока
        // он не придёт. Закрытие окна без выбора равносильно «сохранить
        // с новым именем»: так задача не потеряется.
        onResolved: function(action, remember) {
            const taskId = conflictDialog.taskId;
            // resolveConflict может синхронно открыть следующий вопрос.
            // Всё завершение старого окна должно предшествовать этому вызову.
            conflictDialog.taskId = "";
            conflictDialog.close();
            if (taskId.length > 0)
                queueController.resolveConflict(taskId, action);
        }
        onClosed: {
            const taskId = conflictDialog.taskId;
            conflictDialog.taskId = "";
            if (taskId.length > 0)
                queueController.resolveConflict(taskId, "rename");
        }
    }

    // Вопрос про дорожки живёт в окне, а не на странице: ролик готовится
    // и когда человек ушёл смотреть другой раздел, а ответ нужен до того,
    // как FFmpeg начнёт работу.
    //
    // Окно одно, спрашивают двое. Кто спросил, тот и отвечает на нажатие:
    // в плеере ответ решает, что играть, в комнате — что уедет на сервер.
    TracksDialog {
        id: tracksDialog
    }

    // Разбор затянулся — окно открывается сразу и показывает ход: без
    // него «Добавить папку» выглядела несработавшей. Вопрос закрылся —
    // окно, открытое на время разбора, закрывается вместе с ним.
    Connections {
        target: watchController
        function onTrackChoiceNeeded() {
            tracksDialog.show(watchController);
        }
        function onTrackLookSlow() {
            tracksDialog.wait(watchController);
        }
        function onTrackChoiceSettled() {
            tracksDialog.settle(watchController);
        }
    }

    Connections {
        target: playerController
        function onTrackChoiceNeeded() {
            tracksDialog.show(playerController);
        }
        function onTrackLookSlow() {
            tracksDialog.wait(playerController);
        }
        function onTrackChoiceSettled() {
            tracksDialog.settle(playerController);
        }
    }

    AppUpdateDialog { id: appUpdateDialog }

    // Вышла новая версия: спросить одним окном. Установка просит уйти
    // совсем, как и удаление: установщик ждёт, пока приложение закроется.
    Connections {
        target: updateController
        function onStateChanged() {
            if (updateController.state === "offered" && !appUpdateDialog.opened)
                appUpdateDialog.open();
        }
        function onQuitRequested() { window.forceQuit(); }
    }

    Connections {
        target: appController

        function onDeckyPluginOfferRequested() {
            if (!deckyInstallDialog.opened)
                deckyInstallDialog.open();
        }

        function onDeckyPluginStateChanged() {
            if (appController.deckyPluginState === "installed") {
                if (!deckyInstallDialog.opened)
                    deckyInstallDialog.open();
            } else if (appController.deckyPluginState === "removed") {
                toastArea.success(appController.deckyPluginDetail);
            } else if (appController.deckyPluginState === "remove_failed") {
                toastArea.error(appController.deckyPluginDetail);
            }
        }
    }

    // Удаление приложения просит уйти совсем. Обычный выход спросил бы,
    // свернуть ли в трей, — и приложение осталось бы работать, держа свои
    // файлы, пока деинсталлятор пытается их убрать.
    Connections {
        target: settingsController
        function onQuitRequested() { window.forceQuit(); }
    }

    CloseDialog {
        id: closeDialog
        trayAvailable: tray.available
        onMinimizeRequested: window.hideToTray()
        onQuitRequested: window.forceQuit()
    }

    // ---------------------------------------------------------------- трей

    Platform.SystemTrayIcon {
        id: tray
        // Значка может не быть вовсе: упавший Проводник, политика
        // предприятия, сеанс без области уведомлений. Без этой проверки окно
        // пряталось туда, откуда его нечем достать.
        //
        // Настройкой значок не выключается. Он не украшение, а единственный
        // способ вернуть спрятанное окно и источник уведомления о
        // завершённой загрузке; выключатель у него означал бы «спрятать
        // приложение без следа».
        visible: tray.available
        // PNG читается одинаково на Windows, Linux и в AppImage; ICO на
        // некоторых Linux-системах давал пустой значок трея.
        icon.source: resourcesPath + "/icons/app.png"
        tooltip: queueController.activeCount > 0
                 ? "MDA — активных загрузок: " + queueController.activeCount
                 : "MDA"

        onActivated: function(reason) {
            if (reason === Platform.SystemTrayIcon.Trigger || reason === Platform.SystemTrayIcon.DoubleClick)
                window.restoreFromTray();
        }

        menu: Platform.Menu {
            Platform.MenuItem {
                text: "Открыть приложение"
                onTriggered: window.restoreFromTray()
            }
            Platform.MenuItem {
                text: "Вставить ссылку из буфера"
                onTriggered: {
                    window.restoreFromTray();
                    appController.navigateTo("download");
                    linkController.pasteFromClipboard();
                }
            }
            Platform.MenuItem {
                text: "Активные загрузки"
                onTriggered: {
                    window.restoreFromTray();
                    appController.navigateTo("queue");
                }
            }
            Platform.MenuSeparator {}
            Platform.MenuItem {
                text: queueController.paused ? "Продолжить очередь" : "Приостановить очередь"
                onTriggered: queueController.togglePauseAll()
            }
            Platform.MenuItem {
                text: "Открыть папку загрузок"
                onTriggered: appController.openPath(settingsController.downloadDirectory)
            }
            Platform.MenuSeparator {}
            Platform.MenuItem {
                text: "Выход"
                onTriggered: window.forceQuit()
            }
        }
    }

    // ---------------------------------------------------------------- поведение окна

    property bool _quitting: false
    property bool _trayHintShown: false

    /*
        Единственное место, где окно прячется.

        Значка в области уведомлений может не быть: упавший Проводник,
        политика предприятия, сеанс без панели задач. Спрятанное в этом
        случае окно достать нечем — приложение остаётся работать процессом
        без единого следа на экране. Проверяется `test_foreign_machines.py`.
    */
    function hideToTray() {
        if (!tray.available)
            return false;
        window.hide();
        if (!window._trayHintShown) {
            window._trayHintShown = true;
            // Внутренний toast после hide никто не увидит. Системное
            // уведомление заодно объясняет новичку, где искать приложение.
            Qt.callLater(function() {
                if (tray.visible)
                    tray.showMessage("MDA продолжает работать",
                                     "Открыть приложение можно значком в системном трее");
            });
        }
        return true;
    }

    function restoreFromTray() {
        window.show();
        window.raise();
        window.requestActivate();
        if (window.visibility === Window.Minimized)
            window.visibility = Window.Windowed;
    }

    function forceQuit(preserveRoom) {
        if (!preserveRoom)
            appController.cancelSessionHandoff();
        window._quitting = true;
        Qt.quit();
    }

    onClosing: function(close) {
        if (window._quitting)
            return;

        // KWin закрывает Wayland-окна при выходе из Desktop Mode тем же
        // событием, что и крестик. Сворачивание в трей или диалог удержали бы
        // сеанс Plasma и переход в Gaming Mode.
        if (appController.sessionEnding()) {
            window.forceQuit(true);
            return;
        }

        const action = settingsController.closeAction;
        // Закрытия окна мало: приложение живёт в трее, поэтому цикл событий
        // не останавливается сам (`setQuitOnLastWindowClosed(False)`). Без
        // явного выхода процесс оставался невидимым — без окна и без значка,
        // с работающей очередью и с окном mpv поверх всех окон, — и снять
        // его можно было только диспетчером задач.
        if (action === "exit") {
            window.forceQuit();
            return;
        }
        if (action === "tray") {
            if (window.hideToTray()) {
                close.accepted = false;
                return;
            }
            window.forceQuit();   // трея нет — обычное закрытие
            return;
        }
        close.accepted = false;
        closeDialog.open();
    }

    Component.onCompleted: {
        // Компоненты приходят вместе с установщиком. Если их нет — значит,
        // установка повреждена, и лечится это переустановкой, а не кнопкой.
        const missing = appController.missingComponents;
        if (missing.length > 0) {
            toastArea.show(missing + " — переустановите приложение",
                           "error", 0);
        }

        const warnings = appController.startupWarnings;
        for (let i = 0; i < warnings.length; ++i)
            toastArea.warning(warnings[i]);
    }

    Connections {
        target: watchController

        function onNotice(text, kind) {
            toastArea.show(text, kind);
        }

        // Перенос файла идёт минутами, и всё это время человек занят чем-то
        // другим: играет, работает, свернул окно в трей. Показать окончание
        // в окне, которого не видно, — значит не показать вовсе.
        //
        // Окно перед глазами — говорим в нём, как обычно; иначе зовём
        // системным уведомлением. Не «и то и другое»: два сообщения об
        // одном событии человек читает как два события. Если значка в
        // трее нет (упавший Проводник, политика предприятия), остаётся
        // окно — иначе сообщение пропало бы совсем.
        function onTransferNotice(title, message, kind) {
            if (window.active || !tray.visible)
                toastArea.show(message, kind);
            else
                tray.showMessage(title, message);
        }
    }

    // У «Плеера» это единственный канал сообщений: без него страница молчала
    // обо всём — от «Проигрыватель не найден, переустановите приложение» до
    // «в папке нет видеофайлов». Пользователь добавлял файл и не получал
    // ни окна, ни объяснения.
    Connections {
        target: playerController

        function onNotice(text, kind) {
            toastArea.show(text, kind);
        }
    }

    // ---------------------------------------------------------------- горячие клавиши

    Shortcut {
        sequence: "Ctrl+L"
        context: Qt.ApplicationShortcut
        onActivated: {
            appController.navigateTo("download");
            // Стартовой теперь является комната, поэтому страница новой
            // загрузки может ещё не быть собрана. Даём LazyPage один такт.
            Qt.callLater(function() {
                if (homePage.item)
                    homePage.item.focusLinkField();
            });
        }
    }
    Shortcut {
        sequence: "Ctrl+J"
        context: Qt.ApplicationShortcut
        onActivated: appController.navigateTo("queue")
    }
    Shortcut {
        sequence: "Ctrl+H"
        context: Qt.ApplicationShortcut
        onActivated: appController.navigateTo("history")
    }
    Shortcut {
        sequence: "Ctrl+,"
        context: Qt.ApplicationShortcut
        onActivated: appController.navigateTo("settings")
    }
    Shortcut {
        sequence: "Ctrl+K"
        context: Qt.ApplicationShortcut
        onActivated: appController.navigateTo("converter")
    }
    Shortcut {
        sequence: "Ctrl+Shift+O"
        context: Qt.ApplicationShortcut
        onActivated: appController.openPath(settingsController.downloadDirectory)
    }
    Shortcut {
        sequence: "Ctrl+D"
        context: Qt.ApplicationShortcut
        onActivated: appController.toggleTheme()
    }

    // ---------------------------------------------------------------- сигналы контроллеров

    Connections {
        target: appController

        function onReleaseNotesRequested() {
            releaseNotesDialog.open();
        }
    }

    Connections {
        target: linkController

        function onAnalysisFailed(title, message, details, code, hint, needsCookies) {
            errorDialog.show(title, message, details, code, hint, needsCookies);
        }
        function onPlaylistDetected(count, title) {
            playlistDialog.show(count, title);
        }
        function onNotice(message, kind) {
            toastArea.show(message, kind);
        }
    }

    Connections {
        target: converterController

        function onErrorOccurred(title, message, details, code, hint, needsCookies) {
            errorDialog.show(title, message, details, code, hint, needsCookies);
        }
        function onNotice(message, kind) {
            toastArea.show(message, kind);
        }
    }

    // Уведомления слушает окно, а не страница. Пока они висели на
    // «Настройках», а страница собиралась при первом открытии, «История
    // очищена» и «Ссылка скопирована» не показывались вовсе: человек
    // удалял запись и не видел ни строчки.
    Connections {
        target: settingsController

        function onNotice(message, kind) {
            toastArea.show(message, kind);
        }
    }

    Connections {
        target: historyController

        function onNotice(message, kind) {
            toastArea.show(message, kind);
        }
    }

    Connections {
        target: queueController

        function onDuplicateDetected(taskId, title, reason) {
            duplicateDialog.show(taskId, title, reason);
        }
        function onTaskFailedNotice(title, message) {
            toastArea.error(title + ": " + message);
        }
        function onTaskCompletedNotice(title, path) {
            if (settingsController.showCompletionNotification) {
                toastArea.show("Загрузка завершена: " + title, "success", 7000,
                               "Открыть папку", function() { appController.revealInExplorer(path); });
                if (tray.visible && !window.active)
                    tray.showMessage("Загрузка завершена", title);
            }
        }
        function onQueueNotice(message, kind) {
            toastArea.show(message, kind);
        }
        function onConflictDetected(taskId, fileName) {
            conflictDialog.show(taskId, fileName);
        }
        function onConflictDismissed(taskId) {
            // Задача перестала ждать ответа: отвечать за неё при закрытии
            // окна уже нечего.
            if (conflictDialog.taskId === taskId) {
                conflictDialog.taskId = "";
                conflictDialog.close();
            }
        }
    }

    Connections {
        target: clipboardController

        function onCopied(message) {
            toastArea.success(message);
        }

        function onLinkDetected(url, platform) {
            toastArea.show("Найдена ссылка: " + platform, "prompt", 12000, "Проанализировать",
                           function() {
                               appController.navigateTo("download");
                               linkController.analyzeUrl(url);
                           });
        }
    }

}
