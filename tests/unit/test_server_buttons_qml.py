"""Кнопки выбора сервера действительно нажимаются.

Разметка проверялась двумя способами: страница строится без жалоб QML и
переживает случайные клики. Оба молчат про главное — доходит ли нажатие
до кода. Кнопка с опечаткой в имени слота выглядит рабочей, гаснет при
наведении и не делает ничего; кнопка, оторванная от контроллера,
выглядит так же.

Цена такой поломки выросла: одна из этих кнопок отправляет root-пароль от
чужой машины, вторая добавляет сервер, которому приложение будет
доверять. Поэтому здесь нажимают по-настоящему — сигналом самой кнопки,
как это делает мышь, — и смотрят, что получил контроллер.

Всё идёт в отдельном процессе: QML-синглтон темы регистрируется один раз
за жизнь процесса, и делить его с другими тестами нельзя.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path
from typing import ClassVar

import pytest

TIMEOUT_SEC = 120

# Приговор о снятом сервере — тот же, что пишет контроллер. Здесь он
# нужен целиком: проверка смотрит, дошёл ли он до экрана слово в слово.
GONE_WORDS = "сервера комнат на этой машине нет: поставьте заново или уберите из списка"
MISMATCH_WORDS = "версия сервера не совпадает с приложением: обновите сервер"

CASES = (
    "карточка-сервера-видна",
    "обновление-старого-сервера",
    "выбор-сервера",
    "что-с-сервером",
    "копирование-ссылки",
    "добавление-по-ссылке",
    "вставка-ссылки",
    "установка",
    "порт-подбирается",
    "размер-комнаты",
    "настройки-сервера",
    "снятие",
    "убрать-из-списка",
    "ход-работы",
    "выбор-субтитров",
    "не-добавлять",
    "двойной-щелчок",
    "разбор-дорожек",
    "окно-как-в-main",
    "отказ-от-машины",
    "подтверждение-ssh-ключа",
    "выгрузка-логов-своего-сервера",
    "согласие-на-отчёты-для-адресата",
    "выбор-debug-адресата-в-настройках",
    "нет-трея-настройка-закрытия",
    "нет-трея-диалог-закрытия",
)


@pytest.mark.parametrize("case", CASES)
def test_button_reaches_the_controller(case):
    """Ключевое требование: нажатие доходит до кода, а не только рисуется."""
    completed = subprocess.run(
        [sys.executable, str(Path(__file__).resolve()), case],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=TIMEOUT_SEC,
    )

    assert completed.returncode == 0, completed.stdout + completed.stderr


# --------------------------------------------------------------- отдельный процесс


def _press(item) -> None:
    """Нажать кнопку так же, как это делает мышь.

    У кнопки из QML нет питоновской обёртки с сигналом `clicked`: PySide
    отдаёт её как обычный QQuickItem. Сигнал зовётся через метаобъект — и
    строкой, а не байтами: заглушки типов требуют bytes, но библиотека на
    них бросает ValueError (правило проекта про invokeMethod).
    """
    from PySide6.QtCore import QMetaObject

    QMetaObject.invokeMethod(item, "clicked")


def _find(root, kind: str, text: str = ""):
    """Найти элемент по имени класса и, если нужно, по подписи.

    Обход пропускает удалённые объекты: Qt переиспользует и удаляет
    элементы, и обращение к такому даёт RuntimeError — обычная жизнь
    дерева, а не поломка.
    """
    import shiboken6

    found: list = []
    # Ключ — адрес объекта в C++, а не id() обёртки: обёртки PySide
    # создаются заново на каждое обращение, умирают сразу же, и их id
    # переиспользуется — по нему обход выбрасывал целые ветки дерева.
    #
    # И только ПЕРВЫЙ адрес из `getCppPointer`, а не весь кортеж. Кортеж
    # у одного и того же объекта бывает разным: через `children()` PySide
    # отдаёт его как QObject (один адрес), через `childItems()` — как
    # QQuickItem (адресов по числу базовых классов). Весь кортеж как ключ
    # пропускал один объект дважды, и проверки то видели лишнюю строку,
    # то нет — плавали раз в несколько прогонов. Первый адрес у всех
    # обёрток один: QObject — первая база.
    seen: set = set()

    def offspring(item) -> list:
        """Дети и по объектам, и по картинке.

        Строки `Repeater` — визуальные дети: их QObject-родитель остаётся
        прежним, и обход только по `children()` их не видит. Именно на
        этом первая версия проверки «проходила», не нажав ничего.
        """
        kids = list(item.children())
        visual = getattr(item, "childItems", None)
        if callable(visual):
            kids += list(visual())
        return kids

    def visit(item, depth=0):
        if depth > 14 or not shiboken6.isValid(item):
            return
        for child in offspring(item):
            if not shiboken6.isValid(child):
                continue
            key = shiboken6.getCppPointer(child)[0]
            if key in seen:
                continue
            seen.add(key)
            name = child.metaObject().className()
            if name.startswith(kind) and (
                not text or str(child.property("text") or "") == text
            ):
                found.append(child)
            visit(child, depth + 1)

    visit(root)
    return found


class _TracksWindow:
    """Окно дорожек в настоящем окне — как в Main.qml.

    Без окна у всплывающего окна нет ни видимости, ни места на экране: ни
    щелчка мышью в точку, ни проверки «что видно» не сделать. Человеку окно
    не показывается: платформа `offscreen`.
    """

    def __init__(self, engine, built: list, qml_dir: Path) -> None:
        from PySide6.QtCore import QObject, QUrl
        from PySide6.QtQml import QQmlComponent

        component = QQmlComponent(engine)
        component.setData(
            b"""
            import QtQuick
            import QtQuick.Window
            import "dialogs"

            Window {
                width: 900
                height: 700
                visible: true
                TracksDialog { objectName: "tracks" }
            }
            """,
            # Адрес — внутри каталога разметки: по нему находится "dialogs".
            QUrl.fromLocalFile(str(qml_dir / "probe.qml")),
        )
        built.append(component)
        window = component.create()
        if window is None:
            raise SystemExit(
                "окно не собралось: " + "; ".join(e.toString() for e in component.errors())
            )
        built.append(window)
        # Не через свойство окна: у типа из QML нет перевода в питоновский,
        # и PySide отвечает ошибкой. По имени находится тот же объект.
        dialog = window.findChild(QObject, "tracks")
        if dialog is None:
            raise SystemExit("в окне нет окна дорожек")
        self.window = window
        self.dialog = dialog
        self._frames = 0
        window.frameSwapped.connect(self._count)

    def _count(self) -> None:
        self._frames += 1

    def frame(self) -> None:
        """Дождаться кадра: раскладка пересчитывается при отрисовке."""
        from PySide6.QtCore import QCoreApplication, QEvent, QEventLoop, QTimer

        loop = QEventLoop()
        self.window.frameSwapped.connect(loop.quit)
        QTimer.singleShot(5000, loop.quit)
        before = self._frames
        self.window.update()
        loop.exec()
        self.window.frameSwapped.disconnect(loop.quit)
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        if self._frames == before:
            raise SystemExit("окно не отрисовало кадр — проверка не состоялась")

    def until(self, done, what: str) -> None:
        """Ждать, пока окно само не скажет «готово». Срок — чтобы не висеть."""
        import time

        deadline = time.monotonic() + 10
        while not done():
            if time.monotonic() > deadline:
                raise SystemExit(what)
            self.frame()

    def opened(self) -> None:
        # Окно появляется с анимацией масштаба, и пока она идёт, кнопки не
        # на своих местах. Ждём, когда окно само скажет, что открылось.
        self.until(lambda: self.dialog.property("opened"), "окно дорожек так и не открылось")

    def call(self, name: str, *args) -> None:
        function = getattr(self.dialog, name, None)
        if not callable(function):
            raise SystemExit(f"у окна нет {name}()")
        function(*args)

    def shown(self, kind: str, name: str = "", text: str = "") -> list:
        return [
            item for item in _find(self.dialog, kind, text)
            if item.isVisible() and (not name or item.objectName() == name)
        ]


def _run(case: str) -> int:
    import os

    root = Path(__file__).resolve().parents[2]
    sys.path.insert(0, str(root / "src"))
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

    from PySide6.QtCore import Property, QObject, QUrl, Signal, Slot
    from PySide6.QtGui import QGuiApplication
    from PySide6.QtQml import QQmlComponent, QQmlEngine, qmlRegisterSingletonInstance

    # Импорт нужен ради обёрток: без него PySide отдаёт элементы как
    # обычные QObject, у которых нет `childItems()`, — а строки списка
    # именно визуальные дети. Обход без него находил пустое дерево и
    # «проходил», ничего не нажав.
    from PySide6.QtQuick import QQuickItem, QQuickWindow  # noqa: F401

    from mediadl.config.theme import load_pack
    from mediadl.utils.paths import qml_root

    class StubTheme(QObject):
        changed = Signal()
        _pack = load_pack().tokens()

        tokens = Property("QVariantMap", lambda _self: StubTheme._pack, notify=changed)

    class StubWatch(QObject):
        """Контроллер, который только записывает, что его позвали."""

        changed = Signal()

        def __init__(self) -> None:
            super().__init__()
            self.selected: list[str] = []
            self.added: list[str] = []
            self.remembered: list[tuple[str, str, str]] = []
            self.reinstalled: list[tuple[str, str, str, str]] = []
            self.forgotten: list[str] = []
            self.dropped: list[str] = []
            self.left: list[str] = []
            self.resized: list[tuple[str, int]] = []
            self.subtitle_answers: list[list[int]] = []
            self.audio_answers: list[list[int]] = []
            self.refused = 0
            self.cancelled = 0
            self.kept_calls: list[tuple[int, bool]] = []
            self.refused_audio: list[list[int]] = []
            self._clips = StubWatch.TWO_CLIPS
            self._show_servers = True
            self._first_state = GONE_WORDS
            self.diagnostic_consents: list[tuple[str, bool]] = []
            self.diagnostic_selections: list[str] = []
            self._diagnostics_consent = False
            self._diagnostics_selected = False
            self.diagnostics_cleared = 0
            self.manual_diagnostic_sends = 0

        # Список роликов с дорожками — тот же договор, что у контроллера.
        TWO_CLIPS: ClassVar[list] = [
                {
                    "title": "Серия 01",
                    "audio": [
                        {"value": 0, "label": "Оригинал · JPN · стерео"},
                        {"value": 1, "label": "Дубляж · RUS · 5.1"},
                    ],
                    # Как у настоящего контроллера: первой строкой —
                    # «никаких субтитров» с номером −1.
                    "subtitles": [
                        {"value": -1, "label": "Не показывать"},
                        {"value": 0, "label": "Надписи (AniSlovo) · RUS"},
                        {"value": 1, "label": "Полные (AniSlovo) · RUS"},
                    ],
                    # Про этот файл уже спрашивали, и ответ был не первый.
                    # Заглушка обязана это отдавать: без такой строки
                    # проверка не заметила бы, что окно забыло ответ.
                    "chosenAudio": 1,
                    "chosenSubtitles": 1,
                },
                {"title": "Без дорожек", "audio": [], "subtitles": [],
                 "chosenAudio": -1, "chosenSubtitles": -1},
            ]

        trackClips = Property("QVariantList", lambda _self: _self._clips, notify=changed)
        trackLookText = Property(
            str, lambda _self: "Разбираю дорожки: 3 из 12", notify=changed
        )
        trackLookShare = Property(float, lambda _self: 0.25, notify=changed)

        def set_clips(self, rows: list) -> None:
            self._clips = list(rows)
            self.changed.emit()

        @Slot(int, bool)
        def keepTrackClip(self, row: int, keep: bool) -> None:
            # Как у настоящего контроллера: список роликов не меняется —
            # строка остаётся в окне, меняется только, поедет ли ролик.
            self.kept_calls.append((row, keep))

        @Slot("QVariantList", "QVariantList")
        def chooseTracks(self, audio: list, subtitles: list) -> None:
            self.audio_answers.append([int(value) for value in audio])
            self.subtitle_answers.append([int(value) for value in subtitles])

        @Slot("QVariantList")
        def refuseSubtitles(self, audio: list) -> None:
            self.refused += 1
            self.refused_audio.append([int(value) for value in audio])

        @Slot()
        def cancelTracks(self) -> None:
            self.cancelled += 1

        # Строка договора — вся целиком. Заглушка, у которой полей меньше,
        # чем у настоящей модели, даёт делегату `undefined`: привязка
        # тихо гаснет, а проверка нажимает кнопки и радостно проходит.
        def _server_rows(self) -> list[dict]:
            if not self._show_servers:
                return []
            return [
                {"id": "мой", "name": "Мой сервер", "url": "wss://example.com/ws",
                 "host": "example.com",
                 "stateText": self._first_state, "stateBad": True,
                 "protocolMismatch": self._first_state == MISMATCH_WORDS,
                 "needsUpdate": self._first_state == MISMATCH_WORDS,
                 "freeText": "свободно 4,0 ГБ из 9,6 ГБ", "roomLimitMb": 800,
                 "storage": {"known": False, "items": []},
                 "mine": True, "secure": True, "current": True,
                 "diagnosticsConsent": self._diagnostics_consent,
                 "diagnosticsSelected": self._diagnostics_selected},
                {"id": "друга", "name": "У Бори", "url": "ws://203.0.113.7:8443/ws",
                 "host": "203.0.113.7",
                 "stateText": "", "stateBad": False,
                 "protocolMismatch": False, "needsUpdate": False,
                 "freeText": "", "roomLimitMb": -1,
                 "storage": {"known": False, "items": []},
                 "mine": False, "secure": False, "current": False,
                 "diagnosticsConsent": False, "diagnosticsSelected": False},
            ]

        servers = Property("QVariantList", _server_rows, notify=changed)
        diagnosticServerId = Property(
            str, lambda _self: "мой" if _self._diagnostics_selected else "",
            notify=changed,
        )
        diagnosticServerName = Property(
            str, lambda _self: "Мой сервер" if _self._diagnostics_selected else "",
            notify=changed,
        )
        diagnosticSendStatus = Property(
            str, lambda _self: "Сохранено" if _self.manual_diagnostic_sends else "",
            notify=changed,
        )
        serverLink = Property(
            str, lambda _self: "mda://join?server=wss%3A%2F%2Fexample.com%2Fws",
            notify=changed,
        )

        @Slot(str)
        def selectServer(self, server_id: str) -> None:
            self.selected.append(server_id)

        @Slot(str, bool)
        def setDiagnosticConsent(self, server_id: str, enabled: bool) -> None:
            self.diagnostic_consents.append((server_id, enabled))
            self._diagnostics_consent = enabled
            self.changed.emit()

        @Slot(str)
        def selectDiagnosticServer(self, server_id: str) -> None:
            self.diagnostic_selections.append(server_id)
            self._diagnostics_selected = True
            self.changed.emit()

        @Slot()
        def clearDiagnosticServer(self) -> None:
            self.diagnostics_cleared += 1
            self._diagnostics_selected = False
            self._diagnostics_consent = False
            self.changed.emit()

        @Slot()
        def sendDiagnosticNow(self) -> None:
            self.manual_diagnostic_sends += 1
            self.changed.emit()

        @Slot(str, result=bool)
        def addServer(self, text: str) -> bool:
            self.added.append(text)
            return True

        @Slot(str, str, str)
        def rememberInstalled(self, address: str, fingerprint: str, name: str) -> None:
            self.remembered.append((address, fingerprint, name))

        @Slot(str, str, str, str)
        def rememberReinstalled(
            self, previous_id: str, address: str, fingerprint: str, name: str
        ) -> None:
            self.reinstalled.append((previous_id, address, fingerprint, name))

        @Slot(str)
        def forgetInstalled(self, server_id: str) -> None:
            self.forgotten.append(server_id)

        @Slot(str)
        def forgetServer(self, server_id: str) -> None:
            self.dropped.append(server_id)

        @Slot(str, int)
        def serverConfigured(self, server_id: str, room_bytes: int) -> None:
            self.resized.append((server_id, room_bytes))

        @Slot(str)
        def disconnectFrom(self, server_id: str) -> None:
            self.left.append(server_id)

        @Slot()
        def refreshServerLoad(self) -> None:
            pass

    class StubClipboard(QObject):
        def __init__(self) -> None:
            super().__init__()
            self.copied: list[str] = []
            self.text = ""

        @Slot(result=str)
        def currentText(self) -> str:
            return self.text

        @Slot(str)
        def setText(self, text: str) -> None:
            self.copied.append(text)

    class StubInstaller(QObject):
        """Установщик без сети: помнит, с чем его позвали."""

        line = Signal(str)
        finished = Signal(str, str)
        removed = Signal()
        configured = Signal(int)
        logsReady = Signal(str)
        failed = Signal(str)
        hostKeyConfirmationRequired = Signal(str, str, str)
        busyChanged = Signal()

        def __init__(self) -> None:
            super().__init__()
            self.calls: list[tuple[str, str, str, int, int, int]] = []
            self.removals: list[tuple[str, str, str, int]] = []
            self.settings: list[tuple[str, str, str, int, int]] = []
            self.log_downloads: list[tuple[str, str, str, int]] = []
            self.trusted: list[tuple[str, str]] = []

        busy = Property(bool, lambda _self: False, notify=busyChanged)
        defaultUser = Property(str, lambda _self: "root", notify=busyChanged)
        defaultSshPort = Property(int, lambda _self: 22, notify=busyChanged)

        @Slot(str, str, str, int, int, int)
        def install(self, host: str, user: str, password: str,
                    ssh_port: int, server_port: int, room_mb: int) -> None:
            self.calls.append(
                (host, user, password, ssh_port, server_port, room_mb)
            )

        @Slot(str, str, str, int)
        def remove(self, host: str, user: str, password: str, ssh_port: int) -> None:
            self.removals.append((host, user, password, ssh_port))

        @Slot(str, str, str, int, int)
        def configure(self, host: str, user: str, password: str,
                      ssh_port: int, room_mb: int) -> None:
            self.settings.append((host, user, password, ssh_port, room_mb))

        @Slot(str, str, str, int)
        def downloadLogs(self, host: str, user: str, password: str,
                         ssh_port: int) -> None:
            self.log_downloads.append((host, user, password, ssh_port))

        @Slot(str, str)
        def trustHostKey(self, host: str, fingerprint: str) -> None:
            self.trusted.append((host, fingerprint))

    class StubInstallDialog(QObject):
        def __init__(self) -> None:
            super().__init__()
            self.updates: list[tuple[str, str, str]] = []

        @Slot(str, str, str)
        def showForUpdate(self, server_id: str, host: str, name: str) -> None:
            self.updates.append((server_id, host, name))

    class StubLogsDialog(QObject):
        def __init__(self) -> None:
            super().__init__()
            self.hosts: list[str] = []

        @Slot(str)
        def show(self, host: str) -> None:
            self.hosts.append(host)

    class StubDiagnosticDialog(QObject):
        def __init__(self) -> None:
            super().__init__()
            self.addresses: list[tuple[str, str, str]] = []
            self.debug_requests: list[bool] = []

        @Slot(str, str, str, bool)
        @Slot(str, str, str)
        def show(self, server_id: str, name: str, url: str,
                 select_for_debug: bool = False) -> None:
            self.addresses.append((server_id, name, url))
            self.debug_requests.append(select_for_debug)

    class StubSettings(QObject):
        changed = Signal()

        def __init__(self) -> None:
            super().__init__()
            from mediadl.config.settings import AppSettings

            self._values = AppSettings().model_dump()
            self._values["advanced"]["log_level"] = "DEBUG"

        values = Property("QVariantMap", lambda _self: _self._values, notify=changed)
        showAdvanced = Property(bool, lambda _self: True, notify=changed)
        logLevels = Property("QStringList", lambda _self: ["INFO", "DEBUG"])
        closeChoices = Property("QVariantList", lambda _self: [
            {"label": "Спрашивать", "value": "ask"},
            {"label": "Свернуть в трей", "value": "tray"},
            {"label": "Закрыть приложение", "value": "exit"},
        ])
        ytdlpVersion = Property(str, lambda _self: "test")

    class StubApp(QObject):
        appFullVersion = Property(str, lambda _self: "test")

    class StubQueue(QObject):
        activeCount = Property(int, lambda _self: 0)

    application = QGuiApplication.instance() or QGuiApplication([])
    theme = StubTheme()
    qmlRegisterSingletonInstance(StubTheme, "MdaTheme", 1, 0, "ThemeSource", theme)

    engine = QQmlEngine()
    qml_warnings: list[str] = []
    engine.warnings.connect(
        lambda warnings: qml_warnings.extend(error.toString() for error in warnings)
    )
    engine.addImportPath(str(qml_root()))
    watch = StubWatch()
    clipboard = StubClipboard()
    installer = StubInstaller()
    install_dialog = StubInstallDialog()
    logs_dialog = StubLogsDialog()
    diagnostic_dialog = StubDiagnosticDialog()
    settings = StubSettings()
    app_stub = StubApp()
    queue_stub = StubQueue()
    theme_stub = QObject()
    context = engine.rootContext()
    context.setContextProperty("watchController", watch)
    context.setContextProperty("clipboardController", clipboard)
    context.setContextProperty("vpsInstaller", installer)
    context.setContextProperty("installServerDialog", install_dialog)
    context.setContextProperty("serverLogsDialog", logs_dialog)
    context.setContextProperty("diagnosticConsentDialog", diagnostic_dialog)
    context.setContextProperty("settingsController", settings)
    context.setContextProperty("appController", app_stub)
    context.setContextProperty("queueController", queue_stub)
    context.setContextProperty("themeController", theme_stub)

    built: list = []

    def build(relative: str, extra: str = "") -> object:
        """Собрать компонент, отдав ему контроллер сразу при создании.

        Подставить свойство после `create()` мало: `Repeater` уже успел
        построиться на пустом списке, и делегатов в дереве не окажется —
        проверка тогда пройдёт вхолостую, ничего не нажав.
        """
        component = QQmlComponent(engine, QUrl.fromLocalFile(str(qml_root() / relative)))
        # Компонент держим сами: с его исчезновением PySide уносит и всё,
        # что он создал, — дерево пустеет ещё до первой проверки.
        built.append(component)
        # «Голое» окно — как в Main.qml: создаётся без контроллера и
        # получает его только в show(). Отдав контроллер сразу, проверка
        # шла бы удобным путём, а не тем, каким идёт человек, — и так
        # однажды не заметила, что окно показывает одну дорожку, а
        # сохраняет другую.
        initial = {} if extra == "bare" else {"controller": watch}
        if relative.startswith("pages/"):
            initial.update({"width": 1180, "height": 800})
        if extra == "installer":
            initial["installer"] = installer
        item = component.createWithInitialProperties(initial)
        if item is None:
            print("не собралось:", [error.toString() for error in component.errors()])
            raise SystemExit(1)
        # Созданное из QML принадлежит движку, и сборщик мусора JavaScript
        # успевает забрать его на первом же processEvents: дальше всё
        # дерево «пустое», а проверка радостно проходит.
        QQmlEngine.setObjectOwnership(item, QQmlEngine.ObjectOwnership.CppOwnership)
        built.append(item)
        if relative.startswith("pages/"):
            # ListView создаёт только делегаты настоящей сцены. Голый Item
            # без окна оставляет один пробный делегат и делает тест кнопок
            # второго сервера бессмысленным.
            window = QQuickWindow()
            window.setWidth(1180)
            window.setHeight(800)
            item.setParentItem(window.contentItem())
            window.show()
            built.append(window)
        return item

    if case == "обновление-старого-сервера":
        watch._first_state = MISMATCH_WORDS
        page = build("pages/ServersPage.qml")
        application.processEvents()
        update = _find(page, "AppButton", "Обновить")
        if not update or not update[0].isVisible():
            print("у старого своего сервера нет кнопки обновления")
            return 1
        _press(update[0])
        application.processEvents()
        if install_dialog.updates != [("мой", "example.com", "Мой сервер")]:
            print("в окно обновления ушёл не тот сервер:", install_dialog.updates)
            return 1

        dialog = build("dialogs/InstallServerDialog.qml", extra="installer")
        show_for_update = getattr(dialog, "showForUpdate", None)
        if not callable(show_for_update):
            print("у окна установки нет режима обновления")
            return 1
        show_for_update("мой", "example.com", "Мой сервер")
        application.processEvents()
        fields = _find(dialog, "AppTextField")
        if not fields or fields[0].property("text") != "example.com":
            print("адрес старого сервера не подставлен")
            return 1
        fields[2].setProperty("text", "пароль")
        start = _find(dialog, "AppButton", "Обновить")
        if not start:
            print("кнопки подтверждения обновления нет")
            return 1
        _press(start[0])
        application.processEvents()
        if not installer.calls or installer.calls[-1][0] != "example.com":
            print("обновление не дошло до установщика:", installer.calls)
            return 1
        fingerprint = "sha256:" + "c3" * 32
        installer.finished.emit("wss://example.com:8443/ws", fingerprint)
        application.processEvents()
        expected = [("мой", "wss://example.com:8443/ws", fingerprint, "Мой сервер")]
        if watch.reinstalled != expected:
            print("обновлённая запись не заменила старую:", watch.reinstalled)
            return 1
        return 0

    if case == "карточка-сервера-видна":
        # Объект в дереве ещё не означает, что человек его видит. Страница
        # однажды создавала карточки с нулевой геометрией: счётчик слева
        # показывал сервер, а сам раздел оставался совершенно пустым.
        # Воспроизводим настоящий порядок: страница уже открыта, затем
        # асинхронная проверка протокола присылает новый приговор и модель
        # перечитывается. Именно после этого карточка исчезала на снимке.
        watch._show_servers = False
        component = QQmlComponent(engine)
        component.setData(
            b"""
            import QtQuick
            import QtQuick.Window
            import "pages"

            Window {
                width: 1180
                height: 800
                visible: true
                ServersPage { objectName: "serversPage"; anchors.fill: parent }
            }
            """,
            QUrl.fromLocalFile(str(qml_root() / "server-page-probe.qml")),
        )
        built.append(component)
        window = component.create()
        if window is None:
            print("окно не собралось:", [error.toString() for error in component.errors()])
            return 1
        built.append(window)
        application.processEvents()
        watch._first_state = MISMATCH_WORDS
        watch._show_servers = True
        watch.changed.emit()
        # На холодном offscreen-runner ListView создаёт делегат раньше, чем
        # первый layout pass выдаёт ему ширину. Один processEvents() видел
        # честное промежуточное состояние 0×144 и превращал проверку в
        # гонку с renderer. Ждём готовую геометрию, но не принимаем любой
        # Card страницы за серверный делегат.
        import time

        from PySide6.QtTest import QTest

        deadline = time.monotonic() + 5
        cards = []
        while time.monotonic() < deadline:
            application.processEvents()
            window.update()
            cards = [
                item
                for item in _find(window, "Card")
                if item.objectName() == "serverCard" and item.isVisible()
            ]
            if any(card.width() >= 100 and card.height() >= 40 for card in cards):
                break
            QTest.qWait(25)
        if not cards:
            print("видимой карточки сервера нет")
            return 1
        card = max(cards, key=lambda item: item.width() * item.height())
        if card.width() < 100 or card.height() < 40:
            print("карточка имеет нулевую геометрию:", card.width(), card.height())
            return 1
        if card.y() >= window.height() or card.y() + card.height() <= 0:
            print("карточка вне окна:", card.x(), card.y(), card.width(), card.height())
            return 1
        return 0

    if case == "что-с-сервером":
        # Приговор доходит до экрана целиком. Ошибка в имени поля модели
        # даёт делегату `undefined`: строка просто не появляется, ошибки
        # при этом нет ни одной, и человек так и не узнает, что сервера
        # на машине больше нет.
        page = build("pages/ServersPage.qml")
        application.processEvents()
        # Считать, скольким серверам достался приговор, нельзя: `Repeater`
        # держит уходящий делегат ещё кадр, и одна и та же строка живёт в
        # дереве дважды. Проверка на «ровно один» падала примерно раз из
        # трёх — и не на поломке, а на своей же арифметике.
        shown = [str(item.property("text") or "") for item in _find(page, "QQuickText")]
        if GONE_WORDS not in shown:
            print("приговор не дошёл до экрана:", shown)
            return 1
        return 0

    if case == "выбор-сервера":
        page = build("pages/ServersPage.qml")
        application.processEvents()
        choose = _find(page, "AppButton", "Выбрать")
        if not choose:
            cards = _find(page, "Card")
            print("кнопки «Выбрать» нет; карточки:", [
                (item.x(), item.y(), item.width(), item.height()) for item in cards
            ])
            print("QML:", qml_warnings)
            return 1
        _press(choose[0])
        application.processEvents()
        if watch.selected != ["друга"]:
            print("выбор сервера не дошёл:", watch.selected)
            return 1
        return 0

    if case == "копирование-ссылки":
        page = build("pages/ServersPage.qml")
        application.processEvents()
        copy = _find(page, "AppButton", "Копировать")
        if not copy:
            print("кнопки копирования нет")
            return 1
        _press(copy[0])
        application.processEvents()
        if clipboard.copied != [watch.serverLink]:
            print("в буфер ушло не то:", clipboard.copied)
            return 1
        return 0

    if case == "вставка-ссылки":
        dialog = build("dialogs/AddServerDialog.qml")
        application.processEvents()
        field = _find(dialog, "AppTextField")[0]
        paste = _find(dialog, "PasteButton")[0]
        clipboard.text = "  wss://новый.example/ws \n"
        _press(paste)
        application.processEvents()
        assert field.property("text") == "wss://новый.example/ws"
        assert watch.added == [], "вставка не должна сама добавлять сервер"
        clipboard.text = ""
        _press(paste)
        assert field.property("text") == "wss://новый.example/ws"
        return 0

    if case == "добавление-по-ссылке":
        dialog = build("dialogs/AddServerDialog.qml")
        application.processEvents()
        fields = _find(dialog, "AppTextField")
        if not fields:
            print("поля ввода нет")
            return 1
        fields[0].setProperty("text", "wss://новый.example/ws")
        add = _find(dialog, "AppButton", "Добавить")
        if not add:
            print("кнопки «Добавить» нет")
            return 1
        _press(add[0])
        application.processEvents()
        if watch.added != ["wss://новый.example/ws"]:
            print("контроллер не получил ссылку:", watch.added)
            return 1
        return 0

    if case == "установка":
        dialog = build("dialogs/InstallServerDialog.qml", extra="installer")
        application.processEvents()
        fields = _find(dialog, "AppTextField")
        if len(fields) < 3:
            print("полей меньше трёх:", len(fields))
            return 1
        fields[0].setProperty("text", "203.0.113.7")
        fields[1].setProperty("text", "root")
        fields[2].setProperty("text", "пароль")
        application.processEvents()
        start = _find(dialog, "AppButton", "Установить")
        if not start:
            print("кнопки «Установить» нет")
            return 1
        _press(start[0])
        application.processEvents()
        if not installer.calls:
            print("установка не запустилась")
            return 1
        host, user, password, _ssh, server_port, _room = installer.calls[0]
        if (host, user, password) != ("203.0.113.7", "root", "пароль"):
            print("установщик получил не то:", installer.calls[0])
            return 1
        # Поле порта осталось пустым — значит «подбери свободный». Ноль
        # здесь важнее числа: 8443 на чужой машине занимают VPN и панели,
        # и подставленный по умолчанию порт уронил бы службу после
        # установки, а не до неё.
        if server_port != 0:
            print("пустое поле порта дало не подбор, а число:", server_port)
            return 1
        # Ответ установщика доходит до контроллера: сервер обязан появиться
        # в списке сам, без второго действия человека.
        installer.finished.emit("wss://203.0.113.7:8443/ws", "sha256:" + "c3" * 32)
        application.processEvents()
        if not watch.remembered:
            print("поставленный сервер не запомнен")
            return 1
        return 0

    if case == "порт-подбирается":
        # Названный человеком порт обязан дойти до установщика как есть:
        # он выбирал его зачем-то — например, только этот открыт снаружи.
        dialog = build("dialogs/InstallServerDialog.qml", extra="installer")
        application.processEvents()
        fields = _find(dialog, "AppTextField")
        if len(fields) < 4:
            print("поля порта нет:", len(fields))
            return 1
        fields[0].setProperty("text", "203.0.113.7")
        fields[2].setProperty("text", "пароль")
        fields[3].setProperty("text", "9001")
        start = _find(dialog, "AppButton", "Установить")
        _press(start[0])
        application.processEvents()
        if not installer.calls or installer.calls[0][4] != 9001:
            print("порт до установщика не дошёл:", installer.calls)
            return 1
        return 0

    if case == "отказ-от-машины":
        # Отказ выглядит одинаково во всех трёх окнах: пароль из поля
        # стёрт, причина видна в журнале. Написано это было трижды — в
        # каждом окне свой обработчик со своим «✕».
        for name in ("InstallServerDialog", "RemoveServerDialog", "ServerSettingsDialog"):
            dialog = build(f"dialogs/{name}.qml", extra="installer")
            application.processEvents()
            secret = dialog.findChild(QObject, "secretField")
            if secret is None:
                print(name, "— поля пароля нет")
                return 1
            secret.setProperty("text", "пароль")
            application.processEvents()

            installer.failed.emit("нет связи с машиной")
            application.processEvents()

            if secret.property("text") != "":
                print(name, "— пароль остался в поле после отказа")
                return 1
            log = _find(dialog, "ProgressLog")
            if not log:
                print(name, "— журнала хода работы нет")
                return 1
            if log[0].property("last") != "✕ нет связи с машиной":
                print(name, "— в журнале не то:", repr(log[0].property("last")))
                return 1
        return 0

    if case == "подтверждение-ssh-ключа":
        dialog = build("dialogs/HostKeyDialog.qml", extra="installer")
        application.processEvents()
        installer.hostKeyConfirmationRequired.emit(
            "203.0.113.7", "SHA256:новый-ключ", ""
        )
        application.processEvents()
        if dialog.property("host") != "203.0.113.7":
            print("вопрос о первом SSH-ключе не получил адрес")
            return 1
        accept = _find(dialog, "AppButton", "Отпечаток совпадает")
        if not accept:
            print("нет явной кнопки подтверждения SSH-ключа")
            return 1
        _press(accept[0])
        application.processEvents()
        if installer.trusted != [("203.0.113.7", "SHA256:новый-ключ")]:
            print("подтверждённый ключ не дошёл до установщика:", installer.trusted)
            return 1
        return 0

    if case == "выбор-субтитров":
        # Окно со списком роликов: у каждого свои дорожки, первая выбрана
        # заранее. Прежнее окно было из двух кнопок «да/нет», и какую из
        # пяти дорожек показать, решал mpv.
        dialog = build("dialogs/TracksDialog.qml")
        # Функцию QML зовут атрибутом: `invokeMethod` в PySide 6.9 бросает
        # ValueError на строковых аргументах (правило проекта).
        show = getattr(dialog, "show", None)
        if not callable(show):
            print("у окна нет show()")
            return 1
        show(watch)
        application.processEvents()

        # Считать делегаты нельзя: `Repeater` держит уходящий ещё кадр, и
        # проверка ловила бы то два списка, то три. Спрашиваем ответ — в
        # нём и виден выбор по умолчанию.
        save = _find(dialog, "AppButton", "Сохранить")
        if not save:
            print("кнопки «Сохранить» нет")
            return 1
        _press(save[0])
        application.processEvents()
        # Выбрано заранее то, что уже отвечали про этот файл (1), а у
        # ролика без дорожек −1. Ответов два: звук и субтитры, каждый
        # своим списком.
        #
        # Именно здесь пряталась жалоба «через раз нужная дорожка»: окно
        # показывало первую строку и такой же ответ и отправляло, молча
        # отменяя прежний выбор.
        if watch.subtitle_answers != [[1, -1]]:
            print("ответ про субтитры не тот:", watch.subtitle_answers)
            return 1
        if watch.audio_answers != [[1, -1]]:
            print("ответ про звук не тот:", watch.audio_answers)
            return 1

        show(watch)
        application.processEvents()
        refuse = _find(dialog, "AppButton", "Без субтитров")
        cancel = _find(dialog, "AppButton", "Отмена")
        if not refuse or not cancel:
            print("не хватает кнопок:", bool(refuse), bool(cancel))
            return 1
        _press(cancel[0])
        application.processEvents()
        if (watch.cancelled, watch.refused) != (1, 0):
            print("отмена сработала не так:", watch.cancelled, watch.refused)
            return 1

        # «Без субтитров» уносит выбранный звук: у первой серии выбран
        # дубляж (1), у ролика без дорожек выбора нет (−1). Без этого окно
        # молча сбрасывало озвучку на первую.
        show(watch)
        application.processEvents()
        _press(_find(dialog, "AppButton", "Без субтитров")[0])
        application.processEvents()
        if watch.refused_audio != [[1, -1]]:
            print("«Без субтитров» унесла не тот звук:", watch.refused_audio)
            return 1
        return 0

    if case == "не-добавлять":
        # Убрать лишнюю серию прямо в окне дорожек. Строка не уходит, а
        # гаснет: номера не сдвигаются, выбор человека в соседних строках
        # остаётся, а «Вернуть» отменяет «Не добавлять».
        def two(first: str, second: str) -> list:
            return [{"value": 0, "label": first}, {"value": 1, "label": second}]

        watch.set_clips([
            {"title": "Серия 01", "audio": two("Оригинал", "Дубляж"),
             "subtitles": two("Надписи", "Полные"),
             "chosenAudio": 1, "chosenSubtitles": 1},
            # Заранее выбран оригинал — человек поменяет на дубляж в окне.
            {"title": "Серия 02", "audio": two("Оригинал", "Дубляж"),
             "subtitles": two("Надписи", "Полные"),
             "chosenAudio": 0, "chosenSubtitles": 0},
            {"title": "Серия 03", "audio": two("Оригинал", "Дубляж"),
             "subtitles": two("Надписи", "Полные"),
             "chosenAudio": 1, "chosenSubtitles": 1},
        ])
        dialog = build("dialogs/TracksDialog.qml")
        show = getattr(dialog, "show", None)
        if not callable(show):
            print("у окна нет show()")
            return 1
        show(watch)
        application.processEvents()

        from PySide6.QtCore import Q_ARG, QCoreApplication, QEvent, QMetaObject

        def settle() -> None:
            # Строки, которые Repeater выбросил, удаляются отложенно; без
            # этого обход находил бы и уходящие, и новые.
            for _ in range(3):
                application.processEvents()
                QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)

        def combo_of(title: str):
            for combo in _find(dialog, "AppComboBox"):
                if combo.objectName() != "audioChoice":
                    continue
                line = combo.parentItem().parentItem()
                if title in [str(text.property("text") or "")
                             for text in _find(line, "QQuickText")]:
                    return combo
            return None

        # Человек меняет звук второй серии в самом списке: список сам
        # показывает выбор и сообщает его окну.
        second = combo_of("Серия 02")
        if second is None:
            print("у «Серия 02» нет списка звука")
            return 1
        second.setProperty("currentIndex", 1)
        QMetaObject.invokeMethod(second, "activated", Q_ARG(int, 1))

        def button_of(title: str, kind: str, name: str):
            for button in _find(dialog, kind):
                if button.objectName() != name:
                    continue
                row = button.parentItem()
                labels = [str(item.property("text") or "")
                          for item in (row.childItems() if row else [])]
                if title in labels:
                    return button
            return None

        def audio_shown() -> list[int]:
            # По видимости не отбираем: у всплывающего окна без экрана она
            # всегда «нет». Видимость проверяет «двойной-щелчок» — в окне.
            return sorted(
                int(combo.property("currentValue"))
                for combo in _find(dialog, "AppComboBox")
                if combo.objectName() == "audioChoice"
            )

        first = button_of("Серия 01", "IconButton", "dropClip")
        if first is None:
            print("у строки «Серия 01» нет кнопки «Не добавлять»")
            return 1
        _press(first)
        settle()
        if watch.kept_calls != [(0, False)]:
            print("контроллер получил не то:", watch.kept_calls)
            return 1
        # Строка на месте, выборы целы: у всех трёх серий по-прежнему
        # дубляж — у второй выбранный в окне, у остальных прежний ответ.
        if audio_shown() != [1, 1, 1]:
            print("после «Не добавлять» строки или выборы поменялись:", audio_shown())
            return 1

        back = button_of("Серия 01", "AppButton", "returnClip")
        if back is None:
            print("у погашенной строки нет «Вернуть»")
            return 1
        _press(back)
        settle()
        if watch.kept_calls != [(0, False), (0, True)]:
            print("«Вернуть» не дошла до контроллера:", watch.kept_calls)
            return 1

        # Убрали снова и сохранили: ответ — по всем строкам и по прежним
        # номерам, а что убрано, контроллер уже знает.
        _press(first)
        settle()
        save = _find(dialog, "AppButton", "Сохранить")
        if not save:
            print("кнопки «Сохранить» нет")
            return 1
        _press(save[0])
        application.processEvents()
        if watch.audio_answers != [[1, 1, 1]]:
            print("ответ разошёлся со строками:", watch.audio_answers)
            return 1

        # Убрано всё — подтверждать нечего; вернули одну — снова есть что.
        show(watch)
        settle()

        def confirms() -> list:
            return (_find(dialog, "AppButton", "Сохранить")
                    + _find(dialog, "AppButton", "Без субтитров"))

        for title in ("Серия 01", "Серия 02", "Серия 03"):
            button = button_of(title, "IconButton", "dropClip")
            if button is None:
                print("нет кнопки у", title)
                return 1
            _press(button)
            settle()
        if len(confirms()) != 2 or any(button.property("enabled") for button in confirms()):
            print("всё убрано, а подтверждение осталось доступным")
            return 1
        _press(button_of("Серия 02", "AppButton", "returnClip"))
        settle()
        if not all(button.property("enabled") for button in confirms()):
            print("вернули серию, а подтвердить нечем")
            return 1
        return 0

    if case == "двойной-щелчок":
        # Жалоба: двойной щелчок по «Не добавлять» убирал две серии — после
        # первого щелчка кнопка следующей строки вставала почти на то же
        # место. Поэтому щёлкают мышью и в одну точку, в настоящем окне:
        # нажатие сигналом кнопки этого не увидит, оно всегда попадает в ту
        # кнопку, которую нашли, где бы она ни стояла.
        from PySide6.QtCore import QPointF, Qt
        from PySide6.QtTest import QTest

        def two(first: str, second: str) -> list:
            return [{"value": 0, "label": first}, {"value": 1, "label": second}]

        # Сезон, а не три ролика: у короткого списка окно после «Не
        # добавлять» становится ниже и встаёт по центру заново, и соседняя
        # строка до места не доезжает. У сезона список упирается в свой
        # предел высоты, окно не двигается, и соседняя встаёт ровно туда.
        season = 12
        watch.set_clips([
            {"title": f"Серия {number:02d}", "audio": two("Оригинал", "Дубляж"),
             "subtitles": two("Надписи", "Полные"),
             "chosenAudio": 0, "chosenSubtitles": 0}
            for number in range(1, season + 1)
        ])
        tracks = _TracksWindow(engine, built, qml_root())
        tracks.call("show", watch)
        tracks.opened()

        drops = tracks.shown("IconButton", "dropClip")
        if len(drops) != season:
            print("в окне не весь сезон:", len(drops))
            return 1
        first = min(drops, key=lambda item: item.mapToScene(QPointF(0, 0)).y())
        centre = first.mapToScene(QPointF(first.width() / 2, first.height() / 2))

        problems: list[str] = []
        QTest.mouseClick(tracks.window, Qt.MouseButton.LeftButton,
                         Qt.KeyboardModifier.NoModifier, centre.toPoint())
        tracks.frame()
        tracks.frame()
        back = tracks.shown("AppButton", "returnClip")
        if len(back) != 1:
            problems.append(f"после первого щелчка «Вернуть» видно у строк: {len(back)}")
        elif not back[0].contains(back[0].mapFromScene(centre)):
            problems.append("«Вернуть» встала не туда, куда придёт второй щелчок")

        QTest.mouseClick(tracks.window, Qt.MouseButton.LeftButton,
                         Qt.KeyboardModifier.NoModifier, centre.toPoint())
        tracks.frame()
        tracks.frame()
        kept = tracks.shown("IconButton", "dropClip")
        if len(kept) != season or tracks.shown("AppButton", "returnClip"):
            problems.append(f"после двойного щелчка оставлено строк: {len(kept)} из {season}")
        if watch.kept_calls != [(0, False), (0, True)]:
            problems.append(f"контроллер получил: {watch.kept_calls}")
        if problems:
            print("\n".join(problems))
            return 1
        return 0

    if case == "разбор-дорожек":
        # Пока файлы разбираются, окно уже открыто: у сезона это секунда с
        # лишним, и без окна «Добавить папку» выглядела несработавшей. В
        # окне — ход разбора и «Отмена»; подтверждать ещё нечего.
        tracks = _TracksWindow(engine, built, qml_root())
        dialog = tracks.dialog
        tracks.call("wait", watch)
        tracks.opened()

        texts = [str(item.property("text")) for item in tracks.shown("QQuickText")]
        if "Разбираю дорожки: 3 из 12" not in texts:
            print("ход разбора не виден:", texts)
            return 1
        early = (tracks.shown("AppButton", text="Сохранить")
                 + tracks.shown("AppButton", text="Без субтитров"))
        if early:
            print("пока разбор идёт, видно подтверждение:", len(early))
            return 1
        cancel = tracks.shown("AppButton", text="Отмена")
        if not cancel:
            print("пока разбор идёт, отменить нечем")
            return 1
        _press(cancel[0])
        tracks.until(lambda: not dialog.property("visible"), "«Отмена» не закрыла окно")
        if watch.cancelled != 1:
            print("«Отмена» во время разбора не дошла до контроллера:", watch.cancelled)
            return 1

        # Разбор кончился и есть что выбрать: то же окно показывает строки,
        # и «Отмена» остаётся ровно там, где была. Окно, выросшее вместе со
        # строками, встаёт по центру заново, и рука с «Отмены» попадала в
        # список — щелчок в этот миг гасил серию.
        from PySide6.QtCore import QPointF

        def cancel_place() -> float:
            found = tracks.shown("AppButton", text="Отмена")
            if len(found) != 1:
                raise SystemExit(f"кнопок «Отмена» видно: {len(found)}")
            return found[0].mapToScene(QPointF(0, 0)).y()

        def rows_after_waiting(clips: list, what: str) -> str:
            watch.set_clips(clips)
            tracks.call("wait", watch)
            tracks.opened()
            before = cancel_place()
            tracks.call("show", watch)
            tracks.frame()
            tracks.frame()
            after = cancel_place()
            if abs(after - before) > 0.5:
                return f"{what}: «Отмена» уехала с {before:.0f} на {after:.0f}"
            shown_texts = [str(item.property("text")) for item in tracks.shown("QQuickText")]
            if "Разбираю дорожки: 3 из 12" in shown_texts:
                return f"{what}: ход разбора остался на экране"
            if len(tracks.shown("IconButton", "dropClip")) != len(clips):
                return f"{what}: строки не показаны целиком"
            tracks.call("settle", watch)
            tracks.until(lambda: not dialog.property("visible"), f"{what}: окно не закрылось")
            return ""

        season = [dict(StubWatch.TWO_CLIPS[0], title=f"Серия {number:02d}")
                  for number in range(1, 13)]
        for clips, what in ((season, "сезон"), (list(StubWatch.TWO_CLIPS), "два ролика")):
            trouble = rows_after_waiting(clips, what)
            if trouble:
                print(trouble)
                return 1
        watch.set_clips(StubWatch.TWO_CLIPS)

        # Вопрос закрылся, выбирать не из чего: окно закрывается само. Но
        # только своё: чужой вопрос его не закрывает.
        tracks.call("wait", watch)
        tracks.opened()
        tracks.call("settle", clipboard)
        tracks.frame()
        if not dialog.property("visible"):
            print("окно закрыл чужой вопрос")
            return 1
        tracks.call("settle", watch)
        tracks.until(lambda: not dialog.property("visible"), "окно разбора не закрылось")
        return 0

    if case == "окно-как-в-main":
        # Окно создано без контроллера, контроллер приходит в show() —
        # ровно как в Main.qml. И второй вопрос за сеанс идёт через то же
        # окно. Главное здесь — ЧТО НА ЭКРАНЕ, а не только что уйдёт в
        # «Сохранить»: расходились именно они.
        def labelled(prefix: str) -> list:
            return [{"value": 0, "label": prefix + " Оригинал"},
                    {"value": 1, "label": prefix + " Дубляж"}]

        def shown_audio(window) -> list:
            combos = [combo for combo in _find(window, "AppComboBox")
                      if combo.objectName() == "audioChoice"]
            got = sorted(str(combo.property("currentText") or "") for combo in combos)
            return got

        from PySide6.QtCore import QCoreApplication, QEvent

        def settle() -> None:
            for _ in range(3):
                application.processEvents()
                QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)

        dialog = build("dialogs/TracksDialog.qml", "bare")
        show = getattr(dialog, "show", None)
        if not callable(show):
            print("у окна нет show()")
            return 1

        # Вопрос 1: про первую серию уже отвечали — дубляж.
        watch.set_clips([
            {"title": "Серия 1", "audio": labelled("С1"), "subtitles": [],
             "chosenAudio": 1, "chosenSubtitles": -1},
            {"title": "Серия 2", "audio": labelled("С2"), "subtitles": [],
             "chosenAudio": 0, "chosenSubtitles": -1},
        ])
        show(watch)
        settle()
        if shown_audio(dialog) != ["С1 Дубляж", "С2 Оригинал"]:
            print("вопрос 1: на экране не то, что выбрано:", shown_audio(dialog))
            return 1
        save = _find(dialog, "AppButton", "Сохранить")
        _press(save[0])
        settle()
        if watch.audio_answers != [[1, 0]]:
            print("вопрос 1: ушло не то, что на экране:", watch.audio_answers)
            return 1

        # Вопрос 2 в том же окне: новая папка, выбора прошлого вопроса на
        # экране быть не должно.
        watch.set_clips([
            {"title": "Фильм А", "audio": labelled("ФА"), "subtitles": [],
             "chosenAudio": 0, "chosenSubtitles": -1},
            {"title": "Фильм Б", "audio": labelled("ФБ"), "subtitles": [],
             "chosenAudio": 1, "chosenSubtitles": -1},
        ])
        show(watch)
        settle()
        if shown_audio(dialog) != ["ФА Оригинал", "ФБ Дубляж"]:
            print("вопрос 2: на экране выбор прошлого вопроса:", shown_audio(dialog))
            return 1
        _press(_find(dialog, "AppButton", "Сохранить")[0])
        settle()
        if watch.audio_answers[-1] != [0, 1]:
            print("вопрос 2: ушло не то, что на экране:", watch.audio_answers)
            return 1

        # Вопрос 3: про серию уже ответили «без субтитров» (−1). На экране
        # обязано стоять «Не показывать», а не первая дорожка: список на
        # незнакомое значение ставит первую строку, и так было видно одно, а
        # сохранялось другое.
        watch.set_clips([
            {"title": "Серия 7", "audio": labelled("С7"),
             "subtitles": [{"value": -1, "label": "Не показывать"},
                           {"value": 0, "label": "С7 Надписи"}],
             "chosenAudio": 0, "chosenSubtitles": -1},
        ])
        show(watch)
        settle()
        shown = [str(combo.property("currentText") or "")
                 for combo in _find(dialog, "AppComboBox")
                 if combo.objectName() == "subtitleChoice"]
        if shown != ["Не показывать"]:
            print("вопрос 3: «без субтитров» показано как", shown)
            return 1
        _press(_find(dialog, "AppButton", "Сохранить")[0])
        settle()
        if watch.subtitle_answers[-1] != [-1]:
            print("вопрос 3: ушло не то, что на экране:", watch.subtitle_answers)
            return 1
        return 0

    if case == "ход-работы":
        # Строки установки должны быть видны. Раньше делегат списка
        # объявлял `required property string text` и присваивал себе же —
        # привязка замыкалась, и человек видел пустую рамку вместо хода
        # работы на своей машине.
        component = QQmlComponent(
            engine, QUrl.fromLocalFile(str(qml_root() / "components/ProgressLog.qml"))
        )
        built.append(component)
        log = component.createWithInitialProperties({"width": 400, "height": 260})
        if log is None:
            print("не собралось:", [error.toString() for error in component.errors()])
            return 1
        QQmlEngine.setObjectOwnership(log, QQmlEngine.ObjectOwnership.CppOwnership)
        built.append(log)
        # Строки списка появляются только там, где идёт разметка и
        # отрисовка: без окна `ListView` не создаёт ни одного делегата, и
        # проверка прошла бы вхолостую.
        from PySide6.QtQuick import QQuickWindow

        window = QQuickWindow()
        window.setWidth(400)
        window.setHeight(260)
        log.setParentItem(window.contentItem())
        window.show()
        built.append(window)
        append = getattr(log, "append", None)
        if not callable(append):
            print("у журнала нет append")
            return 1
        append("Подключаюсь к 203.0.113.7")
        append("Система: ubuntu")
        for _ in range(10):
            application.processEvents()
        shown = [
            str(item.property("text") or "")
            for item in _find(log, "QQuickText")
        ]
        # Обе строки, а не последняя: последнюю показывает подпись над
        # списком, и по ней проверка проходила бы с пустым списком.
        if not {"Подключаюсь к 203.0.113.7", "Система: ubuntu"} <= set(shown):
            print("строки установки не видно:", shown)
            return 1
        return 0

    if case == "размер-комнаты":
        # Пустое поле и ноль — одно и то же: «без ограничения». Раньше
        # пустое значило третье, «оставить как на машине», и человек не
        # мог сказать по экрану, что окажется на сервере.
        dialog = build("dialogs/InstallServerDialog.qml", extra="installer")
        application.processEvents()
        fields = _find(dialog, "AppTextField")
        if len(fields) < 5:
            print("поля размера комнаты нет:", len(fields))
            return 1
        fields[0].setProperty("text", "203.0.113.7")
        fields[2].setProperty("text", "пароль")
        fields[4].setProperty("text", "1500")
        start = _find(dialog, "AppButton", "Установить")
        _press(start[0])
        application.processEvents()
        if not installer.calls or installer.calls[0][5] != 1500:
            print("размер комнаты до установщика не дошёл:", installer.calls)
            return 1

        fields[4].setProperty("text", "")
        _press(start[0])
        application.processEvents()
        if len(installer.calls) < 2 or installer.calls[1][5] != 0:
            print("пустое поле дало не ноль:", installer.calls)
            return 1
        return 0

    if case == "настройки-сервера":
        # Размер комнаты меняют, не переставляя сервер. Кнопка обязана
        # довести число до установщика, а ответ — до контроллера: иначе
        # на карточке останется прежний предел.
        dialog = build("dialogs/ServerSettingsDialog.qml", extra="installer")
        application.processEvents()
        # Функцию QML зовём атрибутом, а не invokeMethod: правило проекта.
        show = getattr(dialog, "show", None)
        if not callable(show):
            print("у окна нет show()")
            return 1
        show("мой", "203.0.113.7", 800, "свободно 5 ГБ из 20 ГБ")
        application.processEvents()
        fields = _find(dialog, "AppTextField")
        if len(fields) < 4:
            print("полей меньше четырёх:", len(fields))
            return 1
        # Первое поле — размер комнаты: он тут главный.
        if fields[0].property("text") != "800":
            print("нынешний предел не подставлен:", fields[0].property("text"))
            return 1
        fields[0].setProperty("text", "2000")
        fields[3].setProperty("text", "пароль")
        apply_button = _find(dialog, "AppButton", "Применить")
        if not apply_button:
            print("кнопки «Применить» нет")
            return 1
        _press(apply_button[0])
        application.processEvents()
        if not installer.settings or installer.settings[0][4] != 2000:
            print("размер до установщика не дошёл:", installer.settings)
            return 1
        installer.configured.emit(2000 * 1024 * 1024)
        application.processEvents()
        if watch.resized != [("мой", 2000 * 1024 * 1024)]:
            print("ответ сервера до контроллера не дошёл:", watch.resized)
            return 1
        return 0

    if case == "снятие":
        dialog = build("dialogs/RemoveServerDialog.qml", extra="installer")
        application.processEvents()
        dialog.show("мой", "203.0.113.7", "Мой сервер")
        application.processEvents()
        fields = _find(dialog, "AppTextField")
        if len(fields) < 3:
            print("полей меньше трёх:", len(fields))
            return 1
        fields[2].setProperty("text", "пароль")
        application.processEvents()
        take_down = _find(dialog, "AppButton", "Снять")
        if not take_down:
            print("кнопки «Снять» нет")
            return 1
        _press(take_down[0])
        application.processEvents()
        if installer.removals != [("203.0.113.7", "root", "пароль", 22)]:
            print("снятие не запустилось:", installer.removals)
            return 1
        # От сервера отходят до того, как служба умрёт под ногами.
        if watch.left != ["мой"]:
            print("не отключились от снимаемого сервера:", watch.left)
            return 1
        # Только после ответа установщика сервер уходит из списка: не
        # сняли — значит он остался работать на машине.
        if watch.forgotten:
            print("сервер убрали из списка до ответа машины")
            return 1
        installer.removed.emit()
        application.processEvents()
        if watch.forgotten != ["мой"]:
            print("снятый сервер остался в списке:", watch.forgotten)
            return 1
        return 0

    if case == "убрать-из-списка":
        # Выход для того, у кого машины уже нет. Пароля он не знает и
        # знать не может — значит, кнопка обязана работать без него и не
        # ходить к машине вовсе.
        dialog = build("dialogs/RemoveServerDialog.qml", extra="installer")
        application.processEvents()
        dialog.show("мой", "203.0.113.7", "Мой сервер")
        application.processEvents()
        drop = _find(dialog, "AppButton", "Убрать из приложения")
        if not drop:
            print("понятной кнопки «Убрать из приложения» нет")
            return 1
        if not drop[0].property("enabled"):
            print("кнопка требует пароль, которого у человека нет")
            return 1
        _press(drop[0])
        application.processEvents()
        if watch.dropped != ["мой"]:
            print("сервер не убрали из списка:", watch.dropped)
            return 1
        if installer.removals:
            print("приложение всё-таки пошло к машине:", installer.removals)
            return 1
        if watch.forgotten:
            print("сказано «снят с VPS», хотя к машине не ходили:", watch.forgotten)
            return 1
        return 0

    if case == "согласие-на-отчёты-для-адресата":
        main_source = (qml_root() / "Main.qml").read_text(encoding="utf-8")
        if "DiagnosticConsentDialog { id: diagnosticConsentDialog }" not in main_source:
            print("главное окно не создало диалог согласия")
            return 1
        main_component = QQmlComponent(
            engine, QUrl.fromLocalFile(str(qml_root() / "Main.qml"))
        )
        built.append(main_component)
        if main_component.isError():
            print("главное окно не разбирается:",
                  [error.toString() for error in main_component.errors()])
            return 1
        page = build("pages/ServersPage.qml")
        application.processEvents()
        cards = [card for card in _find(page, "Card") if card.objectName() == "serverCard"]
        if len(cards) != 2:
            print("не видны обе карточки серверов")
            return 1
        offer = _find(cards[0], "AppButton", "Диагностические отчёты")
        insecure = _find(cards[1], "AppButton", "Диагностические отчёты")
        if len(offer) != 1 or not offer[0].isVisible():
            print("для защищённого сервера нет предложения")
            return 1
        if len(insecure) != 1 or insecure[0].isVisible():
            print("открытый сервер предлагает отчёты")
            return 1
        _press(offer[0])
        application.processEvents()
        address = ("мой", "Мой сервер", "wss://example.com/ws")
        if diagnostic_dialog.addresses != [address] or watch.diagnostic_consents:
            print("согласие установлено до показа адресата:",
                  diagnostic_dialog.addresses, watch.diagnostic_consents)
            return 1

        dialog = build("dialogs/DiagnosticConsentDialog.qml")
        dialog.show(*address, False)
        application.processEvents()
        visible_texts = [str(item.property("text") or "") for item in _find(dialog, "QQuickText")]
        if not any("Адресат: Мой сервер (wss://example.com/ws)" in text
                   for text in visible_texts):
            print("в окне не показан адресат:", visible_texts)
            return 1
        cancel = _find(dialog, "AppButton", "Отмена")
        allow = _find(dialog, "AppButton", "Разрешить")
        if len(cancel) != 1 or len(allow) != 1:
            print("нет явных кнопок отказа и разрешения")
            return 1
        _press(cancel[0])
        application.processEvents()
        if watch.diagnostic_consents:
            print("отмена всё равно дала согласие")
            return 1
        dialog.show(*address, False)
        _press(allow[0])
        application.processEvents()
        if watch.diagnostic_consents != [("мой", True)]:
            print("разрешение не дошло до нужного сервера:", watch.diagnostic_consents)
            return 1
        cards = [card for card in _find(page, "Card") if card.objectName() == "serverCard"]
        choose = _find(cards[0], "AppButton", "Выбрать для отчётов")
        if len(choose) != 1 or not choose[0].isVisible():
            print("после согласия нет явного выбора адресата")
            return 1
        _press(choose[0])
        application.processEvents()
        if watch.diagnostic_selections != ["мой"]:
            print("выбор адресата не дошёл до контроллера:", watch.diagnostic_selections)
            return 1
        cards = [card for card in _find(page, "Card") if card.objectName() == "serverCard"]
        revoke = _find(cards[0], "AppButton", "Отключить отчёты")
        if len(revoke) != 1 or not revoke[0].isVisible():
            print("после выбора нет кнопки удаления адресата")
            return 1
        _press(revoke[0])
        application.processEvents()
        if watch.diagnostics_cleared != 1:
            print("удаление адресата не дошло до контроллера:", watch.diagnostics_cleared)
            return 1
        dialog.show(*address, True)
        _press(allow[0])
        application.processEvents()
        if watch.diagnostic_selections != ["мой", "мой"]:
            print("выбор DEBUG-адресата не дошёл до контроллера:",
                  watch.diagnostic_selections)
            return 1
        return 0

    if case == "выбор-debug-адресата-в-настройках":
        from PySide6.QtCore import Q_ARG, QMetaObject

        page = build("pages/SettingsPage.qml")
        application.processEvents()
        combos = [item for item in _find(page, "AppComboBox")
                  if item.property("valueRole") == "id"]
        if len(combos) != 1:
            print("нет выпадающего списка адресатов:", len(combos), qml_warnings[-5:])
            return 1
        combo = combos[0]
        if combo.property("count") != 2 or combo.property("currentIndex") != 0:
            print("неверный начальный список или выбор:",
                  combo.property("count"), combo.property("currentIndex"))
            return 1
        if not combo.isVisible():
            print("при DEBUG список адресатов не виден")
            return 1
        send = _find(page, "AppButton", "Отправить")
        if send and send[0].isVisible():
            print("ручная отправка доступна без выбранного сервера")
            return 1
        settings._values["advanced"]["log_level"] = "INFO"
        settings.changed.emit()
        application.processEvents()
        if combo.isVisible():
            print("при INFO выбор DEBUG-адресата всё ещё виден")
            return 1
        settings._values["advanced"]["log_level"] = "DEBUG"
        settings.changed.emit()
        application.processEvents()
        if not combo.isVisible():
            print("после возврата на DEBUG список не появился")
            return 1

        # Пользователь выбрал защищённый сервер, но отказался от согласия.
        combo.setProperty("currentIndex", 1)
        QMetaObject.invokeMethod(combo, "activated", Q_ARG(int, 1))
        application.processEvents()
        if (
            diagnostic_dialog.addresses != [("мой", "Мой сервер", "wss://example.com/ws")]
            or diagnostic_dialog.debug_requests != [True]
        ):
            print("не показано согласие для DEBUG:", diagnostic_dialog.addresses)
            return 1
        rejected_index = combo.property("currentIndex")
        if watch.diagnostic_selections:
            print("отказ от согласия всё равно выбрал адресат")
            return 1

        dialog = build("dialogs/DiagnosticConsentDialog.qml")
        dialog.show("мой", "Мой сервер", "wss://example.com/ws", True)
        application.processEvents()
        allow = _find(dialog, "AppButton", "Разрешить")
        if len(allow) != 1:
            print("нет кнопки явного согласия")
            return 1
        _press(allow[0])
        application.processEvents()
        if watch.diagnostic_selections != ["мой"] or combo.property("currentIndex") != 1:
            print("принятое согласие не выбрало адресат:",
                  watch.diagnostic_selections, combo.property("currentIndex"),
                  combo.property("displayText"), watch.property("diagnosticServerId"),
                  combo.property("count"), qml_warnings[-5:])
            return 1
        selected = [str(item.property("text") or "") for item in _find(page, "QQuickText")]
        if not any("Выбран: Мой сервер" in text for text in selected):
            print("выбранный сервер не показан в настройках")
            return 1
        send = _find(page, "AppButton", "Отправить")
        if len(send) != 1 or not send[0].isVisible():
            print("у выбранного DEBUG-сервера нет ручной отправки")
            return 1
        _press(send[0])
        application.processEvents()
        if watch.manual_diagnostic_sends != 1:
            print("ручная отправка не дошла до контроллера")
            return 1
        if not any("Сохранено" in str(item.property("text") or "")
                   for item in _find(page, "QQuickText")):
            print("настройки не показали состояние ручного отчёта")
            return 1
        settings._values["advanced"]["log_level"] = "INFO"
        settings.changed.emit()
        application.processEvents()
        if send[0].isVisible():
            print("ручная отправка доступна при INFO")
            return 1
        settings._values["advanced"]["log_level"] = "DEBUG"
        settings.changed.emit()
        application.processEvents()
        if not send[0].isVisible():
            print("ручная отправка не вернулась при DEBUG")
            return 1
        remove = _find(page, "AppButton", "Удалить")
        if len(remove) != 1 or not remove[0].isVisible():
            print("нет кнопки удаления выбранного адресата")
            return 1
        _press(remove[0])
        application.processEvents()
        if watch.diagnostics_cleared != 1 or combo.property("currentIndex") != 0:
            print("удаление не сбросило выбор:",
                  watch.diagnostics_cleared, combo.property("currentIndex"))
            return 1
        if rejected_index != 0:
            print("отказ от согласия оставил ложный выбор:", rejected_index)
            return 1
        watch.setDiagnosticConsent("мой", True)
        prior_dialogs = len(diagnostic_dialog.addresses)
        combo.setProperty("currentIndex", 1)
        QMetaObject.invokeMethod(combo, "activated", Q_ARG(int, 1))
        application.processEvents()
        if (
            watch.diagnostic_selections != ["мой", "мой"]
            or len(diagnostic_dialog.addresses) != prior_dialogs
            or combo.property("currentIndex") != 1
        ):
            print("сервер с согласием не выбирается напрямую")
            return 1
        return 0

    if case == "нет-трея-настройка-закрытия":
        settings._values["general"]["close_action"] = "tray"
        settings.changed.emit()
        page = build("pages/SettingsPage.qml")
        application.processEvents()
        if page.metaObject().indexOfProperty("trayAvailable") < 0:
            print("SettingsPage не принимает доступность системного трея")
            return 1
        combos = _find(page, "AppComboBox")
        choices = [item for item in combos if item.property("valueRole") == "value"
                   and item.property("count") == 3
                   and item.property("displayText") == "Свернуть в трей"]
        if not choices:
            print("не найден выбор закрытия:",
                  [(item.property("count"), item.property("displayText"))
                   for item in combos])
            return 1
        combo = choices[0]
        if combo.property("displayText") != "Свернуть в трей":
            print("при доступном трее прежний выбор не показан:",
                  combo.property("displayText"))
            return 1
        page.setProperty("trayAvailable", False)
        application.processEvents()
        if combo.property("count") != 2 or combo.property("displayText") != "Закрыть приложение":
            print("без трея предложено свёртывание или показан старый выбор:",
                  combo.property("count"), combo.property("displayText"))
            return 1
        page.setProperty("trayAvailable", True)
        application.processEvents()
        if combo.property("count") != 3 or combo.property("displayText") != "Свернуть в трей":
            print("после возвращения трея выбор не восстановлен:",
                  combo.property("count"), combo.property("displayText"))
            return 1
        return 0

    if case == "нет-трея-диалог-закрытия":
        component = QQmlComponent(engine)
        component.setData(
            b'import QtQuick\nimport QtQuick.Window\nimport "dialogs"\n'
            b'Window { width: 700; height: 500; visible: true; '
            b'CloseDialog { objectName: "closeDialog" } }',
            QUrl.fromLocalFile(str(qml_root() / "tray-close-probe.qml")),
        )
        built.append(component)
        window = component.create()
        if window is None:
            print("окно диалога не собралось:",
                  [error.toString() for error in component.errors()])
            return 1
        built.append(window)
        dialog = window.findChild(QObject, "closeDialog")
        if dialog is None:
            print("диалог не найден в окне")
            return 1
        dialog.open()
        dialog.setProperty("trayAvailable", False)
        application.processEvents()
        minimize = _find(dialog, "AppButton", "Свернуть в трей")
        quit_button = _find(dialog, "AppButton", "Закрыть приложение")
        if len(minimize) != 1 or len(quit_button) != 1:
            print("в диалоге нет ожидаемых действий закрытия")
            return 1
        if minimize[0].isVisible() or not quit_button[0].isVisible():
            print("без трея диалог предлагает невыполнимое свёртывание:",
                  dialog.property("trayAvailable"), minimize[0].isVisible(),
                  quit_button[0].isVisible(), qml_warnings[-5:])
            return 1
        texts = [str(item.property("text") or "") for item in _find(dialog, "QQuickText")]
        if any("Свернуть приложение" in text for text in texts):
            print("без трея пояснение всё ещё предлагает свёртывание")
            return 1
        dialog.setProperty("trayAvailable", True)
        application.processEvents()
        if not minimize[0].isVisible():
            print("при доступном трее кнопка свёртывания не вернулась")
            return 1
        return 0

    if case == "выгрузка-логов-своего-сервера":
        # В модели сразу свой и чужой сервер. Проверяем видимость обеих
        # кнопок и настоящий сигнал на карточке своего сервера.
        page = build("pages/ServersPage.qml")
        application.processEvents()
        cards = [card for card in _find(page, "Card") if card.objectName() == "serverCard"]
        if len(cards) != 2:
            print("не видны обе карточки серверов:", len(cards))
            return 1
        own_button = _find(cards[0], "AppButton", "Логи")
        guest_button = _find(cards[1], "AppButton", "Логи")
        if len(own_button) != 1 or not own_button[0].isVisible():
            print("у своего сервера нет видимой кнопки логов")
            return 1
        if len(guest_button) != 1 or guest_button[0].isVisible():
            print("у чужого сервера доступна выгрузка логов")
            return 1
        _press(own_button[0])
        application.processEvents()
        if logs_dialog.hosts != ["example.com"]:
            print("кнопка не открыла журнал своего сервера:", logs_dialog.hosts)
            return 1

        dialog = build("dialogs/ServerLogsDialog.qml", extra="installer")
        dialog.show("example.com")
        application.processEvents()
        secrets = [field for field in _find(dialog, "AppTextField")
                   if field.objectName() == "secretField"]
        export = _find(dialog, "AppButton", "Выгрузить")
        if len(secrets) != 1 or len(export) != 1:
            print("нет поля пароля или кнопки выгрузки")
            return 1
        if export[0].property("enabled"):
            print("журнал можно выгрузить без пароля")
            return 1
        secrets[0].setProperty("text", "учебный-пароль")
        application.processEvents()
        if not export[0].property("enabled"):
            print("пароль введён, но выгрузка недоступна")
            return 1
        _press(export[0])
        application.processEvents()
        if installer.log_downloads != [("example.com", "root", "учебный-пароль", 22)]:
            print("выгрузка не дошла до установщика:", installer.log_downloads)
            return 1
        installer.logsReady.emit("/tmp/MDA server logs/watchsync.log")
        application.processEvents()
        if secrets[0].property("text") or not dialog.property("savedPath"):
            print("пароль не очищен или путь готового журнала не показан")
            return 1
        return 0

    print("неизвестный случай:", case)
    return 1


if __name__ == "__main__":
    sys.exit(_run(sys.argv[1]))
