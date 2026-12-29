"""Страницы просмотра собираются и занимают место на экране.

Ошибка в QML не ломает ни ruff, ни mypy, ни остальные тесты: она всплывает
у пользователя пустой страницей и строкой в журнале. Список очереди особенно
уязвим — его делегат создаётся, только когда в очереди что-то есть, то есть
никогда во время обычной проверки.

Мало собраться — нужно ещё иметь высоту. `Card` не считает её от
содержимого, высоту ей задаёт страница. В «Плеере» этого не было, и все
карточки получились нулевой высоты: страница показывала один заголовок,
а QML не жаловался — с его точки зрения всё правильно.

Сборка идёт отдельным процессом намеренно. QtQuick требует графического
``QGuiApplication``, а другие тесты создают обычное ``QCoreApplication``:
кому какое достанется, решал бы порядок запуска, и в неудачном порядке
процесс падал бы с access violation вместо внятной ошибки.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

TIMEOUT_SEC = 120

# Очередь из всех состояний сразу: делегат должен пережить каждое.
ITEMS = [
    {
        "id": "aa11", "kind": "personal", "isLink": False, "owner": "me", "ownerName": "Аня",
        "title": "Серия 01", "state": "preparing", "progress": 0.4,
        "size": 0, "mine": True, "detailText": "вы · готовится · 40 %",
    },
    {
        "id": "bb22", "kind": "link", "isLink": True, "owner": "other", "ownerName": "Боря",
        "title": "Ролик", "state": "ready", "progress": 1.0,
        "size": 0, "mine": False, "detailText": "Боря · готов",
    },
    {
        "id": "cc33", "kind": "personal", "isLink": False, "owner": "other", "ownerName": "Вера",
        "title": "", "state": "no_space", "progress": -1.0,
        "size": 0, "mine": False, "detailText": "Вера · ждёт места на сервере",
    },
    {
        "id": "dd44", "kind": "personal", "isLink": False, "owner": "me", "ownerName": "Аня",
        "title": "Не вышло", "state": "failed", "progress": -1.0,
        "size": 0, "mine": True, "detailText": "вы · не удалось",
    },
]

MEMBERS = [
    {"id": "p0", "name": "Аня", "host": True, "statusText": "готов смотреть",
     "download": "ready", "statusTone": "success", "downloadShare": 1.0, "canControl": True},
    {"id": "p1", "name": "Боря", "host": False, "statusText": "скачивает · 37 %",
     "download": "running", "statusTone": "muted", "downloadShare": 0.37, "canControl": False},
    {"id": "p2", "name": "Вера", "host": False, "statusText": "готовит файл · 40 %",
     "download": "idle", "statusTone": "muted", "downloadShare": -1.0, "canControl": False},
]

PLAYLIST = [
    {"id": "p1", "kind": "file", "isLink": False, "title": "Серия 1", "detail": "1,2 ГБ", "current": True},
    {"id": "p2", "kind": "link", "isLink": True, "title": "Ролик", "detail": "", "current": False},
]

QUALITY = [
    {"value": 1080, "label": "Качество", "hint": "1080p"},
    {"value": 720, "label": "Баланс", "hint": "720p"},
]

ORDERS = [
    {"value": "name", "label": "По названию"},
    {"value": "date", "label": "По дате изменения"},
]

PUBLIC_ROOMS = [{
    "key": "server-1:ACD-34F", "serverId": "server-1",
    "serverName": "Домашний сервер", "code": "ACD-34F", "name": "Аня",
    "participantText": "2 из 5", "storageText": "занято 512 МБ из 12 ГБ",
    "title": "Серия 1", "full": False,
}]


PAGES = ("WatchPage", "PlayerPage")
PAGE_WIDTH, PAGE_HEIGHT = 960, 760

# Что меняется на странице по ходу вечера. Всё это обязано жить под
# кнопками или держать место: иначе оно сдвигает «Играть» из-под руки.
#
# Очередь комнаты стоит ниже управления просмотром. Её перемены (ушла
# серия, готовится своё видео, изменилась квота комнаты) поэтому не могут
# двигать «Играть» и в этот список не входят; порядок стережёт отдельный
# замер.
STORAGE = {
    "known": True,
    "totalText": "Всего 2,05 ГБ",
    "freeText": "Доступно в комнате · 1,55 ГБ",
    "freeShare": 0.75,
    "items": [
        {
            "id": "clip-1", "title": "Серия 01", "bytes": 512 * 1024**2,
            "sizeText": "512 МБ", "start": 0.0, "share": 0.25,
            "mine": True, "uploading": False, "color": "#42A5F5",
        }
    ],
}
QUIET = {"waitText": "", "downloading": False, "downloadDeclined": False,
         "downloadFailed": False, "publishing": False, "queue": ITEMS,
         "sourceTitle": "Что-то идёт", "nowPlaying": True,
         "serverStorage": STORAGE,
         "clipOpen": True, "duration": 0.0}
# Ролик скачался и открылся: пока он качался, ленты не было вовсе.
OPENED = ({"clipOpen": False, "downloading": True}, {"clipOpen": True, "duration": 1440.0})
# Что было и что стало — поверх тишины.
MOVING_PARTS = {
    "WatchPage": [
        ("своя копия качается", {}, {"downloading": True}),
        ("от ролика отказались", {}, {"downloadDeclined": True}),
        ("ролик не скачался", {}, {"downloadFailed": True}),
        ("ждём участника", {}, {"waitText": "Ждём Борю · скачано 37 %"}),
        ("хозяин включил ролик", {"sourceTitle": "", "nowPlaying": False}, {}),
        ("своя копия скачалась и открылась", *OPENED),
    ],
    "PlayerPage": [
        ("ссылка качается", {}, {"downloading": True}),
        ("ссылка скачалась и открылась", *OPENED),
    ],
}


def _run(page: str, mode: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, str(Path(__file__).resolve()), page, mode],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=TIMEOUT_SEC,
        # Иначе дочерний процесс пишет в кодировке консоли, и отчёт о
        # сдвиге читается вопросительными знаками.
        env={**os.environ, "PYTHONIOENCODING": "utf-8"},
    )


@pytest.mark.parametrize("page", PAGES)
def test_page_builds_with_a_full_list(page):
    """Ключевое требование: делегаты списков создаются без ошибок QML."""
    completed = _run(page, "сборка")

    assert completed.returncode == 0, completed.stdout + completed.stderr


def test_room_discovery_card_builds_without_qml_errors():
    """Делегат открытой комнаты создаётся только вне активной комнаты."""
    completed = _run("WatchPage", "комнаты")

    assert completed.returncode == 0, completed.stdout + completed.stderr


def test_room_paste_only_fills_the_code():
    completed = _run("WatchPage", "вставка")
    assert completed.returncode == 0, completed.stdout + completed.stderr


def test_the_first_clip_needs_no_start_button_but_later_clips_keep_next():
    """Первый SOURCE приходит от сервера; NEXT нужен лишь после него."""
    completed = _run("WatchPage", "первый-ролик")
    assert completed.returncode == 0, completed.stdout + completed.stderr


@pytest.mark.parametrize("page", PAGES)
def test_the_play_row_stays_put(page):
    """Ключевое требование: на странице что-то поменялось — «Играть» и лента на месте.

    Полоса загрузки, «Не качать», отказ, неудача и «Ждём Борю…» стояли над
    кнопками и сдвигали их на свою высоту. Хуже всех была «Ждём…»: она
    гасла ровно тогда, когда «Играть» включалась, и кнопка уезжала из-под
    руки в момент нажатия. Очередь комнаты теперь стоит ниже кнопок и её
    перемены сюда не входят (см. MOVING_PARTS).
    """
    completed = _run(page, "прыжки")

    assert completed.returncode == 0, completed.stdout + completed.stderr


def test_playback_sits_between_the_room_code_and_the_queue():
    """Ключевое требование: код, управление просмотром, затем очередь.

    Основной сценарий комнаты — смотреть уже выбранный ролик. Самоизменение
    очереди не должно сдвигать «Играть» из-под руки.
    """
    completed = _run("WatchPage", "порядок")

    assert completed.returncode == 0, completed.stdout + completed.stderr


def test_invalid_link_text_is_not_discarded():
    """Новичок должен увидеть и поправить ошибку, а не вводить всё заново."""
    player = (
        Path(__file__).resolve().parents[2] / "src/mediadl/ui/qml/pages/PlayerPage.qml"
    ).read_text(encoding="utf-8")
    watch = (
        Path(__file__).resolve().parents[2] / "src/mediadl/ui/qml/pages/WatchPage.qml"
    ).read_text(encoding="utf-8")

    assert "if (playerController.addLink(linkField.text))" in player
    assert "if (watchController.queueLink(linkField.text))" in watch
    assert "if (watchController.setSource(linkField.text))" in watch


def test_watch_file_dialog_uses_the_controller_filter():
    watch = (
        Path(__file__).resolve().parents[2] / "src/mediadl/ui/qml/pages/WatchPage.qml"
    ).read_text(encoding="utf-8")

    assert 'nameFilters: [watchController.fileFilter, "Все файлы (*)"]' in watch
    assert "*.mp4 *.webm" not in watch


def test_timeline_is_gated_by_seekable_not_just_playback_ready():
    pages = Path(__file__).resolve().parents[2] / "src/mediadl/ui/qml/pages"
    player = (pages / "PlayerPage.qml").read_text(encoding="utf-8")
    watch = (pages / "WatchPage.qml").read_text(encoding="utf-8")

    assert "enabled: playerController.seekable" in player
    assert "&& watchController.seekable" in watch
    # Проверяем саму полосу, а не всю страницу: `playbackReady` законно
    # включает и выключает кнопки — например, «на весь экран». Полоса — от
    # её начала до обработчика перемотки, а не сколько-то знаков: строка,
    # добавленная в полосу, выталкивала `enabled` за отмеренный край.
    timeline = player[player.index("PlaybackBar {"):]
    timeline = timeline[:timeline.index("onSeekRequested")]
    assert "enabled: playerController.seekable" in timeline
    assert "enabled: playerController.playbackReady" not in timeline


def test_player_keeps_wide_link_field_and_wraps_playback_buttons():
    """Ссылка не сжимается, а Stop/Play остаются доступны на узком окне."""
    player = (
        Path(__file__).resolve().parents[2] / "src/mediadl/ui/qml/pages/PlayerPage.qml"
    ).read_text(encoding="utf-8")

    link_field = player.index("id: linkField")
    playback = player.index('text: "Назад"')
    assert "RowLayout {" in player[max(0, link_field - 250):link_field]
    assert "Flow {" in player[max(0, playback - 250):playback]
    assert "Layout.preferredHeight: childrenRect.height" in player[playback - 250:playback]


# --------------------------------------------------------------- отдельный процесс

def _build() -> int:
    """Собрать страницу с заполненной очередью. Ноль — получилось.

    Режим «прыжки» вместо проверок сборки меряет, стоят ли кнопки на
    месте, когда блоки под ними появляются и исчезают.
    """
    import os

    root = Path(__file__).resolve().parents[2]
    sys.path.insert(0, str(root / "src"))
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

    from PySide6.QtCore import (
        Property,
        QObject,
        QtMsgType,
        QUrl,
        Signal,
        Slot,
        qInstallMessageHandler,
    )
    from PySide6.QtGui import QGuiApplication
    from PySide6.QtQml import QQmlComponent, QQmlEngine, qmlRegisterSingletonInstance

    from mediadl.config.theme import load_pack
    from mediadl.utils.formatting import format_duration
    from mediadl.utils.paths import qml_root

    class StubTheme(QObject):
        """Встроенный набор оформления вместо контроллера."""

        changed = Signal()
        _pack = load_pack().tokens()

        tokens = Property("QVariantMap", lambda _self: StubTheme._pack, notify=changed)

    class StubWatch(QObject):
        """Ровно те свойства, которые читает разметка страницы."""

        changed = Signal()
        collectionChanged = Signal()
        collectionSaved = Signal()

        def __init__(self) -> None:
            super().__init__()
            # Что меняется по ходу вечера. Для сборки видно почти всё сразу,
            # замер прыжков переключает по одному (`put`).
            self.shown = {"inRoom": True,
                          "waitText": "Ждём Борю · скачано 37 %", "downloading": True,
                          "downloadDeclined": False, "downloadFailed": True,
                          "publishing": True, "queue": ITEMS, "sourceTitle": "Что-то идёт",
                          "nowPlaying": True,
                          "serverStorage": STORAGE,
                          "clipOpen": True, "duration": 0.0}

        def put(self, **values) -> None:
            self.shown.update(values)
            self.changed.emit()

        connected = Property(bool, lambda _self: True, notify=changed)
        inRoom = Property(bool, lambda self: self.shown["inRoom"], notify=changed)
        isHost = Property(bool, lambda _self: True, notify=changed)
        hasNext = Property(bool, lambda _self: True, notify=changed)
        playing = Property(bool, lambda _self: False, notify=changed)
        roomRunning = Property(bool, lambda _self: False, notify=changed)
        controlWithoutClip = Property(bool, lambda _self: False, notify=changed)
        nowPlaying = Property(bool, lambda self: self.shown["nowPlaying"], notify=changed)
        clipOpen = Property(bool, lambda self: self.shown["clipOpen"], notify=changed)
        fullScreen = Property(bool, lambda _self: False, notify=changed)
        playbackReady = Property(bool, lambda _self: True, notify=changed)
        seekable = Property(bool, lambda _self: True, notify=changed)
        publishing = Property(bool, lambda self: self.shown["publishing"], notify=changed)
        overlayVisible = Property(bool, lambda _self: False, notify=changed)
        clickThrough = Property(bool, lambda _self: True, notify=changed)
        buffering = Property(bool, lambda _self: False, notify=changed)
        playerAvailable = Property(bool, lambda _self: True, notify=changed)

        queue = Property("QVariantList", lambda self: self.shown["queue"], notify=changed)
        members = Property("QVariantList", lambda _self: MEMBERS, notify=changed)
        hotkeyHints = Property("QStringList", lambda _self: [], notify=changed)
        noServerWords = Property(str, lambda _self: "нет сервера", notify=changed)

        queueCount = Property(int, lambda self: len(self.shown["queue"]), notify=changed)
        memberCount = Property(int, lambda _self: 0, notify=changed)
        maxMembers = Property(int, lambda _self: 5, notify=changed)
        serverCount = Property(int, lambda _self: 1, notify=changed)
        publicRoomCount = Property(int, lambda _self: len(PUBLIC_ROOMS), notify=changed)
        volume = Property(int, lambda _self: 60, notify=changed)

        position = Property(float, lambda _self: 0.0, notify=changed)
        duration = Property(float, lambda self: self.shown["duration"], notify=changed)
        opacity = Property(float, lambda _self: 0.9, notify=changed)
        publishingProgress = Property(float, lambda _self: 0.4, notify=changed)

        status = Property(str, lambda _self: "на связи", notify=changed)
        roomCode = Property(str, lambda _self: "ACD-34F", notify=changed)
        sourceTitle = Property(str, lambda self: self.shown["sourceTitle"], notify=changed)
        driftText = Property(str, lambda _self: "в ногу с комнатой", notify=changed)
        bufferingText = Property(str, lambda _self: "", notify=changed)
        publishingStage = Property(str, lambda _self: "Подготовка", notify=changed)
        publishingItemId = Property(str, lambda _self: "aa11", notify=changed)
        waitText = Property(str, lambda self: self.shown["waitText"], notify=changed)
        waitingNames = Property("QStringList", lambda _self: ["Боря"], notify=changed)
        everyoneReady = Property(bool, lambda _self: False, notify=changed)
        canControl = Property(bool, lambda _self: True, notify=changed)
        canStartAnyway = Property(bool, lambda _self: True, notify=changed)
        downloading = Property(bool, lambda self: self.shown["downloading"], notify=changed)
        downloadProgress = Property(float, lambda _self: 0.42, notify=changed)
        downloadDeclined = Property(
            bool, lambda self: self.shown["downloadDeclined"], notify=changed
        )
        downloadFailed = Property(bool, lambda self: self.shown["downloadFailed"], notify=changed)
        downloadErrorText = Property(
            str,
            lambda _self: "Видеохостинг отказался выдать дорожки",
            notify=changed,
        )
        downloadText = Property(str, lambda _self: "Скачиваю ролик · 7,0 МБ/с", notify=changed)
        quality = Property(int, lambda _self: 720, notify=changed)
        qualityHint = Property(
            str,
            lambda _self: "Авто: 720p — на 1080p ждать пришлось бы 12 мин",
            notify=changed,
        )
        qualityModes = Property("QVariantList", lambda _self: QUALITY, notify=changed)
        lastRoomCode = Property(str, lambda _self: "", notify=changed)
        serverUrl = Property(str, lambda _self: "wss://host/watch/ws", notify=changed)
        roomPrivate = Property(bool, lambda _self: False, notify=changed)
        publicRooms = Property("QVariantList", lambda _self: PUBLIC_ROOMS, notify=changed)
        # Заглушка повторяет договор целиком: недостающее поле даёт
        # разметке `undefined`, и страница падает уже при сборке.
        # Порядок сортировки папки — тот же договор, что у плеера.
        folderOrders = Property(
            "QVariantList",
            lambda _self: [
                {"value": "name", "label": "По названию"},
                {"value": "date", "label": "По дате изменения"},
            ],
            notify=changed,
        )
        folderOrder = Property(str, lambda _self: "name", notify=changed)
        hasMyItems = Property(bool, lambda _self: True, notify=changed)

        serverStorage = Property(
            "QVariantMap", lambda self: self.shown["serverStorage"], notify=changed
        )
        serverLink = Property(
            str,
            lambda _self: "mda://join?server=wss%3A%2F%2Fhost%2Fwatch%2Fws",
            notify=changed,
        )
        clicksHotkey = Property(str, lambda _self: "Ctrl+Alt+M", notify=changed)

        # Свойства страницы «Плеер».
        playlist = Property("QVariantList", lambda _self: PLAYLIST, notify=changed)
        playlistCount = Property(int, lambda _self: len(PLAYLIST), notify=changed)
        hasPrevious = Property(bool, lambda _self: True, notify=changed)
        orders = Property("QVariantList", lambda _self: ORDERS, notify=changed)
        order = Property(str, lambda _self: "name", notify=changed)
        fileFilter = Property(str, lambda _self: "Видео (*.mp4)", notify=changed)
        noPlayerText = Property(str, lambda _self: "Проигрывателя нет", notify=changed)
        # PlayerController exposes the collection dialog's idle state and
        # completion signal even before a collection has been saved.
        collectionBusy = Property(bool, lambda _self: False, notify=collectionChanged)
        collectionMessage = Property(str, lambda _self: "", notify=collectionChanged)

        @Slot()
        def loadSavedFolder(self) -> None:
            pass

        @Slot(float, result=str)
        def timeText(self, seconds: float) -> str:
            """Как у настоящего контроллера: слова о времени берутся у Python."""
            return format_duration(max(0.0, seconds))

        # Главы открытого файла — у серии они есть, засечки ставятся.
        chapterMarks = Property(
            "QVariantList",
            lambda _self: [{"start": 0.0, "name": "Вступление"},
                           {"start": 600.0, "name": "Глава 2"}],
            notify=changed,
        )

        @Slot(float, "QVariantList", result=str)
        def timelineText(self, seconds: float, _marks: list) -> str:
            return format_duration(max(0.0, seconds))

        # Таймер комнаты зовёт его, как только страницу видно, — в окне
        # замера прыжков это случается сразу.
        @Slot()
        def refreshServerLoad(self) -> None:
            pass

        @Slot(bool)
        def setRoomPrivate(self, _private: bool) -> None:
            pass

        @Slot(str, str)
        def joinPublicRoom(self, _server: str, _code: str) -> None:
            pass

    # Ошибка в привязке — это предупреждение Qt, а не ошибка создания:
    # component.errors() о ней молчит, а на экране пропадает надпись или
    # иконка. Ловим по имени файла: «...qml:42: ReferenceError...».
    complaints: list[str] = []

    def collect(mode, context, message):
        noisy = (QtMsgType.QtWarningMsg, QtMsgType.QtCriticalMsg, QtMsgType.QtFatalMsg)
        if mode in noisy and ".qml:" in message:
            complaints.append(message)

    qInstallMessageHandler(collect)

    class StubSettings(QObject):
        changed = Signal()
        values = Property("QVariantMap", lambda _self: {"watch": {"allow_1440p": False}}, notify=changed)

    class StubClipboard(QObject):
        text = ""

        @Slot(result=str)
        def currentText(self) -> str:
            return self.text

    application = QGuiApplication.instance() or QGuiApplication([])
    # Ссылку держим сами: Qt на синглтон её не берёт, и временный объект
    # успевает исчезнуть до первой привязки — тема становится undefined.
    theme_source = StubTheme()
    qmlRegisterSingletonInstance(
        StubTheme, "MdaTheme", 1, 0, "ThemeSource", theme_source
    )
    engine = QQmlEngine()
    engine.addImportPath(str(qml_root()))
    stub = StubWatch()
    engine.rootContext().setContextProperty("watchController", stub)
    engine.rootContext().setContextProperty("playerController", stub)
    engine.rootContext().setContextProperty("resourcesPath", "")
    settings = StubSettings()
    clipboard = StubClipboard()
    engine.rootContext().setContextProperty("settingsController", settings)
    engine.rootContext().setContextProperty("clipboardController", clipboard)

    name = sys.argv[1] if len(sys.argv) > 1 else "WatchPage"
    mode = sys.argv[2] if len(sys.argv) > 2 else "сборка"
    page_url = QUrl.fromLocalFile(str(qml_root() / "pages" / f"{name}.qml"))
    component = QQmlComponent(engine, page_url)
    # Замеру прыжков страница нужна сразу в размер окна: поля страницы
    # плавно доезжают до нового размера, и сужающаяся колонка переносила
    # строки у карточки над кнопками — замер видел сдвиг, которого нет.
    measured = mode in ("прыжки", "порядок")
    size = {"width": PAGE_WIDTH, "height": PAGE_HEIGHT} if measured else {}
    page = component.createWithInitialProperties(size)

    errors = [error.toString() for error in component.errors()]
    if errors:
        print("\n".join(errors))
        return 1
    if page is None:
        print("Страница не создалась, а об ошибках QML не сообщил")
        return 1
    if complaints:
        print("\n".join(complaints))
        return 1

    if mode == "вставка":
        from PySide6.QtCore import QMetaObject

        button = page.findChild(QObject, "roomPaste")
        assert button is not None
        field = button.property("targetField")
        field.setProperty("text", "OLD-123")
        clipboard.text = "  ACD-34F \n"
        QMetaObject.invokeMethod(button, "clicked")
        application.processEvents()
        assert field.property("text") == "ACD-34F"
        clipboard.text = ""
        QMetaObject.invokeMethod(button, "clicked")
        assert field.property("text") == "ACD-34F"
        assert not complaints, complaints
        return 0

    if mode == "комнаты":
        stub.put(inRoom=False)
        window, settle = _show_in_window(page)
        settle()
        if complaints:
            print("\n".join(complaints))
            window.close()
            return 1
        collapsed = _collapsed_cards(page, application)
        window.close()
        if collapsed:
            print("Видимые карточки нулевой высоты: " + ", ".join(collapsed))
            print("Задайте Card.Layout.preferredHeight от содержимого.")
            return 1
        return 0

    if mode == "первый-ролик":
        def queue_actions(root_item):
            found = []

            def visit(item):
                for child in item.children():
                    if (
                        "AppButton" in child.metaObject().className()
                        and child.property("text") in {"Старт", "Следующий"}
                        and child.property("visible") is True
                    ):
                        found.append(str(child.property("text")))
                    visit(child)

            visit(root_item)
            return found

        # Очередь уже готова, но SOURCE ещё не пришёл. Раньше здесь была
        # кнопка «Старт», которую человек обязан был догадаться нажать.
        stub.put(**{**QUIET, "nowPlaying": False, "queue": ITEMS})
        window, settle = _show_in_window(page)
        settle()
        before = queue_actions(page)
        if before:
            print("До первого SOURCE видна лишняя кнопка: " + ", ".join(before))
            window.close()
            return 1

        # После SOURCE тот же участок интерфейса снова нужен: теперь он
        # переключает уже текущий ролик на следующий готовый.
        stub.put(nowPlaying=True)
        settle()
        after = queue_actions(page)
        window.close()
        if "Следующий" not in after or "Старт" in after:
            print("После SOURCE ожидалась только «Следующий», получили: " + repr(after))
            return 1
        return 0

    if mode == "прыжки":
        # Жалобы QML собираются и на переключениях: блок, который при
        # появлении ругается на привязку, тоже поломка.
        moved = _play_row_moves(page, stub, MOVING_PARTS[name]) + complaints
        del page, engine, application, theme_source
        print("\n".join(moved))
        return 1 if moved else 0

    if mode == "порядок":
        stub.put(**QUIET)
        misplaced = _block_order(page) + complaints
        del page, engine, application, theme_source
        print("\n".join(misplaced))
        return 1 if misplaced else 0

    collapsed = _collapsed_cards(page, application)
    if collapsed:
        print("Видимые карточки нулевой высоты: " + ", ".join(collapsed))
        print("Задайте Card.Layout.preferredHeight от содержимого.")
        return 1

    orphans = _seek_without_timeline(page)
    if orphans:
        print("Кнопки перемотки без ленты: " + ", ".join(orphans))
        print("Лента и кнопки живут в одном блоке: PlaybackBar.qml.")
        return 1

    del page, engine, application, theme_source
    return 0


def _collapsed_cards(page, application) -> list[str]:
    """Видимые карточки, схлопнувшиеся в ноль.

    Страница разворачивается в настоящий размер окна: до этого высоты
    считаются от нуля, и в ноль схлопнуто вообще всё.
    """
    page.setProperty("width", PAGE_WIDTH)
    page.setProperty("height", PAGE_HEIGHT)
    application.processEvents()

    found: list[str] = []

    def visit(item, depth=0):
        if depth > 8:
            return
        for child in item.children():
            name = child.metaObject().className()
            height = child.property("height")
            if (name.startswith("Card") and height == 0
                    and child.property("visible") is True):
                object_name = child.objectName() or "без имени"
                parent = child.parent()
                parent_name = (
                    f"{parent.metaObject().className()}#{parent.objectName() or 'без имени'}"
                    if parent is not None else "нет"
                )
                found.append(
                    f"{name}#{object_name} (ширина {child.property('width'):.0f}; "
                    f"родитель {parent_name})"
                )
            visit(child, depth + 1)

    visit(page)
    return found


def _show_in_window(page):
    """Страница в окне и способ дождаться её раскладки.

    Без окна колонки не раскладывают детей, и все координаты остаются
    нулями — любой замер проходит при любой поломке. Окно не
    показывается: платформа `offscreen`. Раскладка пересчитывается при
    отрисовке кадра, поэтому после каждой смены ждём кадр, а не
    processEvents (см. test_status_line.py).
    """
    from PySide6.QtCore import QEventLoop, QTimer
    from PySide6.QtQuick import QQuickWindow

    window = QQuickWindow()
    window.setWidth(PAGE_WIDTH)
    window.setHeight(PAGE_HEIGHT)
    # Через свойство: страница собрана до того, как PySide узнал про
    # QtQuick, и её обёртка — голый QObject без setParentItem.
    page.setProperty("parent", window.contentItem())
    window.show()

    frames = [0]
    window.frameSwapped.connect(lambda: frames.__setitem__(0, frames[0] + 1))

    def settle() -> None:
        # Два кадра: колонка внутри карточки меняет высоту карточки, и
        # страница раскладывается уже после неё.
        for _ in range(2):
            loop = QEventLoop()
            window.frameSwapped.connect(loop.quit)
            QTimer.singleShot(5000, loop.quit)
            before = frames[0]
            window.update()
            loop.exec()
            window.frameSwapped.disconnect(loop.quit)
            if frames[0] == before:
                raise SystemExit("окно не отрисовало кадр — замер не состоялся")

    return window, settle


def _block_order(page) -> list[str]:
    """Что стоит не на своём месте сверху вниз. Пусто — всё на месте."""
    from PySide6.QtCore import QPointF
    from PySide6.QtQuick import QQuickItem

    window, settle = _show_in_window(page)
    settle()
    shown = [item for item in page.findChildren(QQuickItem) if item.isVisible()]

    def top_of(test) -> float | None:
        found = [item for item in shown if test(item)]
        return found[0].mapToScene(QPointF(0, 0)).y() if len(found) == 1 else None

    def says(item, words: str) -> bool:
        return str(item.property("text") or "").startswith(words)

    # Сверху вниз — как должно быть.
    marks = [
        ("шапка комнаты", top_of(
            lambda item: item.objectName() == "roomHeader"
        )),
        ("«Играть»", top_of(
            lambda item: item.metaObject().className().startswith("AppButton")
            and item.property("text") == "Играть"
        )),
        ("ссылка в очередь",
         top_of(lambda item: item.property("placeholderText") == "Ссылка на видео")),
        ("заголовок очереди", top_of(lambda item: says(item, "Дальше в очереди"))),
    ]
    window.close()

    missing = [name for name, top in marks if top is None]
    if missing:
        return ["на странице не нашлось ровно по одному: " + ", ".join(missing)]
    wanted = [name for name, _top in marks]
    seen = [name for name, _top in sorted(marks, key=lambda mark: mark[1])]
    if seen != wanted:
        return ["сверху вниз стоит " + " → ".join(seen) + ", а нужно " + " → ".join(wanted)]
    return []


def _play_row_moves(page, stub, parts) -> list[str]:
    """Куда уехали «Играть» и лента, когда страница поменялась. Пусто — никуда."""
    from PySide6.QtCore import QPointF
    from PySide6.QtQuick import QQuickItem

    window, settle = _show_in_window(page)
    items = page.findChildren(QQuickItem)

    def only(kind: str, text: str | None = None) -> QQuickItem | None:
        found = [
            item for item in items
            if item.metaObject().className().startswith(kind)
            and (text is None or item.property("text") == text)
        ]
        return found[0] if len(found) == 1 else None

    play, bar = only("AppButton", "Играть"), only("PlaybackBar")
    if play is None or bar is None:
        return ["на странице не нашлось ровно по одной кнопке «Играть» и ленте"]

    def places() -> dict[str, float | None]:
        settle()
        # Ленты без ролика нет, и её место не меряется: у спрятанного
        # элемента координаты не обновляются.
        watched = {"«Играть»": play, "лента": bar}
        return {
            what: item.mapToScene(QPointF(0, 0)).y() if item.isVisible() else None
            for what, item in watched.items()
        }

    def seen() -> list[str]:
        # Что написано на странице и видно. По нему понятно, что перемена
        # до страницы дошла, — иначе замер пустой. Спрашиваем заново:
        # строки очереди пересоздаются вместе со списком.
        return sorted(
            text for item in page.findChildren(QQuickItem)
            if item.isVisible() and isinstance(text := item.property("text"), str) and text
        )

    moved: list[str] = []
    for label, was, now in parts:
        stub.put(**{**QUIET, **was})
        before, before_seen = places(), seen()
        stub.put(**{**QUIET, **now})
        after, after_seen = places(), seen()
        if after_seen == before_seen:
            moved.append(f"{label}: на странице ничего не поменялось — замер пустой")
        for what in ("«Играть»", "лента"):
            was, now = before[what], after[what]
            if was is not None and now is not None and abs(now - was) > 0.5:
                moved.append(f"{label}: {what} уехала с {was:.0f} на {now:.0f}")

    # Пустоты нет: ролика в проигрывателе нет — нет и ленты. А серия
    # открывается — место ленты держится, чтобы ряд под ней не прыгал.
    stub.put(**{**QUIET, "clipOpen": False})
    settle()
    if bar.isVisible():
        moved.append("ролика нет, а лента держит под себя пустое место")
    stub.put(**QUIET)
    settle()
    if not bar.isVisible():
        moved.append("серия открывается, а место ленты пропало")
    window.close()
    return moved


def _seek_without_timeline(page) -> list[str]:
    """Кнопки перемотки, оставшиеся на экране без ленты.

    У заглушки длительность равна нулю — то самое состояние, в котором
    ленты нет: ролик ещё разбирается, или это прямой эфир. Перематывать
    нечем, и кнопок быть не должно. Пока они стояли на странице отдельно
    от ленты, условие видимости было только у ленты, и человек видел
    две кнопки без всего.

    Сам блок ленты при этом виден: он нарочно держит своё место, чтобы при
    смене серии ряд кнопок под ним не прыгал. Невидимым обязано быть его
    содержимое — кнопки и ползунок.
    """
    found: list[str] = []

    def visit(item, depth=0):
        if depth > 12:
            return
        for child in item.children():
            name = child.metaObject().className()
            timeline = child.objectName() == "timelineSlider"
            if (name.startswith("SeekButtons") or timeline) and child.property("visible") is True:
                found.append("лента" if timeline else name)
            visit(child, depth + 1)

    visit(page)
    return found


if __name__ == "__main__":
    sys.exit(_build())


def test_room_discovery_has_one_background_timer_and_manual_refresh():
    """Один 30-секундный таймер обслуживает комнаты и серверы без дублей QML."""
    root = Path(__file__).resolve().parents[2]
    watch = (root / "src/mediadl/ui/qml/pages/WatchPage.qml").read_text(encoding="utf-8")
    servers = (root / "src/mediadl/ui/qml/pages/ServersPage.qml").read_text(encoding="utf-8")
    controller = (root / "src/mediadl/ui/controllers/watch_controller.py").read_text(
        encoding="utf-8"
    )

    assert "ROOM_DISCOVERY_INTERVAL_MS = 30_000" in controller
    assert "self._room_discovery.timeout.connect(self.refreshServerLoad)" in controller
    assert "onTriggered: watchController.refreshServerLoad()" not in watch + servers
    assert "onClicked: watchController.refreshServerLoad()" in watch
    assert "onClicked: watchController.refreshServerLoad()" in servers


def test_the_room_takes_a_whole_folder():
    """Сезон добавляется одной кнопкой, а не двенадцатью нажатиями.

    Порядок берётся тот же, что в плеере, и выбирается рядом: сортировать
    сезон после добавления уже поздно — очередь общая, и её видят все.
    """
    pages = Path(__file__).resolve().parents[2] / "src/mediadl/ui/qml/pages"
    watch = (pages / "WatchPage.qml").read_text(encoding="utf-8")

    assert "watchController.uploadFolder(selectedFolder.toString())" in watch
    assert "model: watchController.folderOrders" in watch
    assert "watchController.setFolderOrder(currentValue)" in watch


def test_the_subtitles_window_offers_a_choice_per_clip():
    """Ключевое требование: список роликов и дорожка у каждого.

    Окно из двух кнопок «да/нет» отдавало выбор mpv: у файла бывает пять
    текстовых дорожек, и человек с русским переводом внутри смотрел
    японские подписи.

    Три кнопки внизу делают три разных дела, и «Отмена» — отмена действия
    целиком: ролики не добавляются и ничего не запускают.
    """
    dialog = (
        Path(__file__).resolve().parents[2]
        / "src/mediadl/ui/qml/dialogs/TracksDialog.qml"
    ).read_text(encoding="utf-8")
    main = (
        Path(__file__).resolve().parents[2] / "src/mediadl/ui/qml/Main.qml"
    ).read_text(encoding="utf-8")

    # Список читается у того, кто спросил, — в show(), и в строки уходит
    # своим снимком: привязанное к контроллеру напрямую окно собирало
    # строки раньше, чем записывало выборы, и показывало не то, что
    # сохраняло (проверяется живым стендом «окно-как-в-main»).
    assert "target.trackClips" in dialog, "список роликов не читается"
    assert "model: root.rows" in dialog, "строки снова привязаны к контроллеру"
    assert "root.controller.chooseTracks(root.audioChosen, root.subtitlesChosen)" in dialog
    assert "root.controller.refuseSubtitles(root.audioChosen)" in dialog, (
        "«Без субтитров» снова не несёт выбранный звук"
    )
    assert "root.controller.cancelTracks()" in dialog
    assert "answerSubtitles" not in dialog, "вопрос «да/нет» вернулся"

    assert main.count("function onTrackChoiceNeeded()") == 2, (
        "вопрос показывает только один экран из двух"
    )
    assert "tracksDialog.show(playerController)" in main
    assert "tracksDialog.show(watchController)" in main
    # Пока файлы разбираются, окно уже открыто — на обоих экранах, и на
    # обоих закрывается вместе с вопросом.
    for controller in ("playerController", "watchController"):
        assert f"tracksDialog.wait({controller})" in main, controller
        assert f"tracksDialog.settle({controller})" in main, controller
    assert main.count("function onTrackLookSlow()") == 2
    assert main.count("function onTrackChoiceSettled()") == 2

def test_transfer_notices_go_where_the_person_is():
    """Ключевое требование: окно не видно — зовём системным уведомлением.

    Просьба хозяина проекта дословно: уведомления о загрузке на сервер и
    скачивании с сервера — системные, когда окно не активно или свёрнуто в
    трей, и обычные в приложении, когда окно перед глазами.

    Не «и то и другое»: два сообщения об одном событии человек читает как
    два события. И не «только в трей»: без значка (упавший Проводник,
    политика предприятия) сообщение пропало бы совсем.
    """
    main = (
        Path(__file__).resolve().parents[2] / "src/mediadl/ui/qml/Main.qml"
    ).read_text(encoding="utf-8")
    block = main[main.index("function onTransferNotice"):][:600]

    assert "window.active || !tray.visible" in block, "решение о видимости другое"
    assert "toastArea.show(message, kind)" in block
    assert "tray.showMessage(title, message)" in block
    assert block.index("toastArea.show") < block.index("tray.showMessage"), (
        "ветки перепутаны местами"
    )


def test_only_the_room_offers_opt_in_1440_not_a_fake_quality_list():
    """Плеер не меняется, комната разрешает 1440p для новых загрузок."""
    pages = Path(__file__).resolve().parents[2] / "src/mediadl/ui/qml/pages"
    for name in ("PlayerPage", "WatchPage"):
        page = (pages / f"{name}.qml").read_text(encoding="utf-8")

        assert "quality" not in page.lower(), name
        if name == "PlayerPage":
            assert "1440p" not in page
        else:
            assert 'text: "Разрешить загрузку 1440p"' in page
            assert 'settingsController.set("watch.allow_1440p", checked)' in page

    settings = (pages / "SettingsPage.qml").read_text(encoding="utf-8")

    assert "Потолок качества" not in settings
    assert "watch.max_height" not in settings
