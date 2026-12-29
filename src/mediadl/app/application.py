"""Создание Qt-приложения, QML-движка и регистрация контроллеров."""

from __future__ import annotations

import contextlib
import logging
import os
import signal
import sys
import threading
import time
import weakref
from collections.abc import Callable, Iterator
from typing import TYPE_CHECKING

from PySide6.QtCore import (
    QCoreApplication,
    QEvent,
    QEventLoop,
    QObject,
    QSocketNotifier,
    Qt,
    QThreadPool,
    QTimer,
    QUrl,
)
from PySide6.QtGui import QGuiApplication, QIcon, QWindow
from PySide6.QtQml import (
    QQmlApplicationEngine,
    QQmlEngine,
    qmlRegisterSingletonType,
)

from mediadl import APP_DISPLAY_NAME, APP_NAME, ORG_NAME, __version__
from mediadl.app import hardening
from mediadl.app.bootstrap import BootstrapResult, shutdown
from mediadl.services import graphics, machine, qt_network
from mediadl.services.power import PowerSaver
from mediadl.services.resource_monitor import ResourceMonitor
from mediadl.services.system_sleep import SystemSleepMonitor
from mediadl.utils import paths

if TYPE_CHECKING:
    from mediadl.services.component_update import Release
    from mediadl.services.settings_persistence import SettingsPersistence
    from mediadl.ui.controllers.startup_controller import StartupController
    from mediadl.ui.controllers.theme_controller import ThemeController
    from mediadl.watch.room_client import RoomClient

log = logging.getLogger(__name__)
DIAGNOSTIC_IDLE_DELAY_MS = 5_000
SHUTDOWN_DEADLINE_MS = 30_000

# Кадр иногда приходит позже загрузки разметки. После срока сообщаем об
# отказе, если окно видимо, вместо того чтобы оставлять человека в пустоте.
SPLASH_LAST_CALL_MS = 10_000


class _QuitGuard(QObject):
    """Run the drain before Qt exits all nested loops; swallow repeat quit."""

    def __init__(self, owner: Application, app: QCoreApplication) -> None:
        super().__init__(app)
        self._owner = weakref.ref(owner)

    def eventFilter(self, watched: QObject, event: QEvent) -> bool:
        owner = self._owner()
        if (
            owner is not None and watched is owner._app
            and event.type() == QEvent.Type.Quit and not owner._quit_allowed
        ):
            if owner._closing:
                return True
            owner._on_quit()
        return False


def configure_high_dpi() -> None:
    """Корректная работа при масштабировании 100 / 125 / 150 / 200 %."""
    QGuiApplication.setHighDpiScaleFactorRoundingPolicy(
        Qt.HighDpiScaleFactorRoundingPolicy.PassThrough
    )
    QCoreApplication.setAttribute(Qt.ApplicationAttribute.AA_UseHighDpiPixmaps, True)


def configure_graphics() -> str:
    """Выбрать способ отрисовки под здешнее железо. Возвращает вариант.

    Отдельно от ``configure_high_dpi``: тут нужен каталог данных, а спуск
    по лестнице вариантов должен случиться до создания приложения — то
    есть раньше, чем настроен журнал. Записывает выбор вызывающий.

    Вне Windows тоже: без выбора Python ни разу не импортировал бы
    QtQuick, окно приходило бы простым ``QWindow`` — без ``frameSwapped``
    и без освобождения графики в трее, — а спуска к программной отрисовке
    после сбоев не было бы вовсе.
    """
    if hardening.requires_software_graphics():
        # FPS Monitor уже работал, когда MDA впервые внесла себя в его
        # список исключений, либо список оказался недоступен. Не даём его
        # D3D-перехватчику ещё одного шанса упасть внутри нашего процесса.
        # В состояние лестницы это не записывается: после выключения
        # надстройки приложение обязано вернуться на видеокарту.
        graphics.apply(graphics.SOFTWARE)
        return "software (безопасный запуск при активном FPS Monitor)"
    api, reason = graphics.choose()
    graphics.apply(api)
    # Попытку здесь не засчитываем: Qt поднимает и служба Gaming Mode, и
    # второй запуск, который отдаст окно владельцу. Кадра у них не бывает
    # никогда — см. `Application._count_graphics_attempt`.
    return f"{api} ({reason})"


@contextlib.contextmanager
def watching_qml_errors(engine: QQmlApplicationEngine) -> Iterator[list[str]]:
    """Копить жалобы Qt на разметку, пока окно собирается.

    Qt печатает их на stderr, а у собранного приложения stderr нет: в
    журнале оставалась одна строка «Не удалось создать главное окно», и
    почему — не знал никто. Настоящая причина занимает три строки:

        Main.qml: Type AppIcon unavailable
        components/AppIcon.qml: Type Icons unavailable
        themes/Icons.qml: Type Theme unavailable

    Только пока собирается — потому и распорядителем. Дальше привязки
    жалуются на каждый пересчёт: сборщик, оставленный подключённым, к концу
    вечера держал бы в памяти столько строк, сколько раз пересчиталась
    сломанная привязка, и никто бы их не прочитал.
    """
    said: list[str] = []

    def collect(errors: list) -> None:
        said.extend(item.toString() for item in errors)

    engine.warnings.connect(collect)
    try:
        yield said
    finally:
        engine.warnings.disconnect(collect)


def _wake_qt_on_signals(app: QCoreApplication) -> None:
    """Будить цикл Qt сигналом, а не ждать следующего Python-кода.

    Обработчик сигнала Python исполняет, только когда интерпретатор получает
    управление, а цикл Qt спит в C++. SIGTERM службы ждал ближайшего
    таймера с Python-слотом: в замере 14.10.2026 от 1 до 53 с, и всё это
    время `systemctl stop` и окно, которому служба уступает замок, ждали.
    Сигнал пишет байт в канал (`set_wakeup_fd`), QSocketNotifier будит
    цикл, и Python сразу вызывает обработчик. Тот же приём у qutebrowser
    (`misc/crashsignal.py`). Служба работает только на Linux.
    """
    if sys.platform == "win32":
        return
    read_fd, write_fd = os.pipe()
    for descriptor in (read_fd, write_fd):
        os.set_blocking(descriptor, False)
    notifier = QSocketNotifier(read_fd, QSocketNotifier.Type.Read, app)

    def drain() -> None:
        # Прочитать — значит дать Python управление: обработчик уже вызван.
        with contextlib.suppress(OSError):
            while os.read(read_fd, 64):
                pass

    notifier.activated.connect(drain)
    signal.set_wakeup_fd(write_fd)


class Application:
    """Владелец Qt-приложения, движка QML и контроллеров."""

    def __init__(self, boot: BootstrapResult | None = None) -> None:
        self._boot = boot
        self._controllers: dict[str, QObject] = {}
        self._services: dict[str, object] = {}
        self._engine: QQmlApplicationEngine | None = None
        self._app: QGuiApplication | None = None
        self._power: PowerSaver | None = None
        self._window: QObject | None = None
        self._graphics_api = ""
        self._graphics_confirmed = False
        self._startup_frame_failed = False
        self._theme: ThemeController | None = None
        self._startup: StartupController | None = None
        self._splash: QObject | None = None
        # Движок окна ожидания держим до конца работы: снос окна QML на
        # ходу освобождает цепочку кадров D3D11 под руками у главного
        # окна, и драйвер видеокарты от этого падал.
        self._splash_engine: QQmlApplicationEngine | None = None
        self._background_updates: tuple[Release, ...] = ()
        self._closing = False
        self._quit_allowed = False
        self._shutdown_complete = False
        self._quit_guard: _QuitGuard | None = None
        self._settings_store: SettingsPersistence | None = None
        self._shutdown_preservation: contextlib.ExitStack | None = None
        self._storage_close_job: QObject | None = None
        self._sleep_monitor: SystemSleepMonitor | None = None
        self._diagnostic_client: RoomClient | None = None
        self._diagnostic_target: tuple[str, str, str] | None = None
        self._diagnostic_upload_hold = threading.Event()
        self._diagnostic_sleeping = False
        self._diagnostic_idle_timer: QTimer | None = None
        self._sync_diagnostic_priority: Callable[[], None] | None = None

    @property
    def qt_app(self) -> QGuiApplication | None:
        return self._app

    def attach(self, boot: BootstrapResult) -> None:
        """Отдать результат подготовки.

        Qt поднимается раньше неё: проверка на второй запуск идёт до того,
        как подготовка возьмётся убирать временные файлы — иначе второй
        экземпляр успевал бы удалить файлы первого ещё до отказа.
        """
        if self._closing:
            raise RuntimeError("Закрывающееся приложение не принимает подготовку")
        self._boot = boot

    # ------------------------------------------------------------ создание

    def create(self, argv: list[str]) -> QGuiApplication:
        if self._app is not None:
            return self._app

        configure_high_dpi()
        # Qt поднимается раньше журнала (замок на второй запуск проверяется
        # до подготовки), поэтому выбранный способ отрисовки запоминаем и
        # записываем в журнал позже — эта строка первой нужна поддержке,
        # когда приложение не открывается.
        self._graphics_api = configure_graphics()

        app = QGuiApplication(argv)
        app.setApplicationName(APP_NAME)
        app.setApplicationDisplayName(APP_DISPLAY_NAME)
        app.setOrganizationName(ORG_NAME)
        app.setApplicationVersion(__version__)
        if sys.platform == "linux":
            app.setDesktopFileName("mda")
        app.setQuitOnLastWindowClosed(False)  # трей продолжает работу

        # PNG гарантированно читается Qt на Linux и попадает в AppImage.
        # ICO оставляем Windows, где он также совпадает со значком exe.
        icon_name = "app.ico" if sys.platform == "win32" else "app.png"
        icon_path = paths.resources_root() / "icons" / icon_name
        if icon_path.exists():
            app.setWindowIcon(QIcon(str(icon_path)))

        # Мониторы — здесь: раньше Qt их не отдаёт, а позже сюда доходят
        # не все пути (живые проверки поднимают приложение без `run`).
        for line in machine.screen_lines(app.screens()):
            log.info("%s", line)

        self._app = app
        self._quit_guard = _QuitGuard(self, app)
        app.installEventFilter(self._quit_guard)
        # Installed before the first startup worker or nested event loop.
        app.aboutToQuit.connect(self._on_quit)
        return app

    def build_controllers(self) -> dict[str, QObject]:
        """Создать контроллеры и связать их между собой."""
        from mediadl.downloader.metadata_service import MetadataService
        from mediadl.queue.manager import QueueManager
        from mediadl.services import diagnostics
        from mediadl.services.clipboard import ClipboardMonitor
        from mediadl.services.cookies import CookieService
        from mediadl.services.settings_persistence import SettingsPersistence
        from mediadl.services.vps_install import VpsInstaller
        from mediadl.ui.controllers.achievement_controller import AchievementController
        from mediadl.ui.controllers.app_controller import AppController
        from mediadl.ui.controllers.converter_controller import ConverterController
        from mediadl.ui.controllers.history_controller import HistoryController
        from mediadl.ui.controllers.link_controller import LinkController
        from mediadl.ui.controllers.player_controller import PlayerController
        from mediadl.ui.controllers.queue_controller import QueueController
        from mediadl.ui.controllers.settings_controller import SettingsController
        from mediadl.ui.controllers.statistics_controller import StatisticsController
        from mediadl.ui.controllers.update_controller import DOWNLOADING, UpdateController
        from mediadl.ui.controllers.watch_controller import WatchController

        if self._boot is None:
            raise RuntimeError("Контроллеры создаются без подготовки окружения")
        boot = self._boot
        settings = boot.settings
        if self._closing:
            raise RuntimeError("Контроллеры не создаются во время завершения")
        if self._settings_store is None:
            self._settings_store = SettingsPersistence(settings, self._app)
        # Publish ownership before constructing the next dependency: a later
        # constructor may fail after this owner has already started workers.
        self._services["settings_store"] = self._settings_store

        cookie_service = CookieService(settings)
        self._services["cookies"] = cookie_service
        metadata_service = MetadataService(settings, cookie_service)
        self._services["metadata"] = metadata_service
        queue_manager = QueueManager(settings, cookie_service, boot)
        self._services["queue_manager"] = queue_manager

        app_controller = AppController(boot, settings_store=self._settings_store)
        self._controllers["app"] = app_controller
        theme_controller = self.theme()
        self._controllers["theme"] = theme_controller
        converter_controller = ConverterController(settings, boot)
        self._controllers["converter"] = converter_controller
        self._services["converter"] = converter_controller
        link_controller = LinkController(metadata_service, settings, boot)
        self._controllers["link"] = link_controller
        queue_controller = QueueController(queue_manager, settings)
        self._controllers["queue"] = queue_controller
        history_controller = HistoryController(settings)
        self._controllers["history"] = history_controller
        settings_controller = SettingsController(
            settings, cookie_service, boot, queue=queue_manager,
            settings_store=self._settings_store,
        )
        self._controllers["settings"] = settings_controller
        statistics_controller = StatisticsController(settings)
        self._controllers["statistics"] = statistics_controller
        settings_controller.settingsChanged.connect(statistics_controller.updatePresentation)
        queue_manager.historyPersisted.connect(statistics_controller.refresh)
        achievement_controller = AchievementController(settings)
        self._controllers["achievement"] = achievement_controller
        queue_manager.historyPersisted.connect(achievement_controller.check)
        clipboard_monitor = ClipboardMonitor(settings)
        self._controllers["clipboard"] = clipboard_monitor
        watch_controller = WatchController(settings, cookie_service, boot)
        self._controllers["watch"] = watch_controller
        session_ending = getattr(app_controller, "sessionEndingDetected", None)
        if session_ending is not None:
            session_ending.connect(self.prepare_room_handoff)
        normal_quit = getattr(app_controller, "normalQuitRequested", None)
        if normal_quit is not None:
            normal_quit.connect(watch_controller.cancel_handoff)
        player_controller = PlayerController(settings, cookie_service, boot)
        self._controllers["player"] = player_controller
        from mediadl.services.playback_inhibit import PlaybackInhibitor

        self._services["playback_inhibit"] = PlaybackInhibitor(self._app)
        watch_controller.playbackChanged.connect(self._sync_playback_inhibit)
        player_controller.playbackChanged.connect(self._sync_playback_inhibit)
        update_controller = UpdateController()
        self._controllers["update"] = update_controller

        # Обработчик журнала может вызваться из любого потока. Он читает
        # только готовый снимок, а не свойства QObject вне потока Qt.
        diagnostic_binding = [watch_controller.diagnostic_destination()]
        diagnostic_seen: list[object] = [object()]
        reporter = diagnostics.DiagnosticReporter(lambda: diagnostic_binding[0])
        self._services["diagnostics"] = reporter
        resources = ResourceMonitor()
        self._services["resources"] = resources

        def sync_resources() -> None:
            resources.set_enabled(settings.advanced.diagnostic_logging)

        settings_controller.settingsChanged.connect(sync_resources)
        sync_resources()

        diagnostic_idle_timer = QTimer(watch_controller)
        diagnostic_idle_timer.setSingleShot(True)
        diagnostic_idle_timer.setInterval(DIAGNOSTIC_IDLE_DELAY_MS)
        self._diagnostic_idle_timer = diagnostic_idle_timer

        def diagnostic_busy() -> bool:
            # Сеть для просмотра и загрузок важнее журнала. Передаём фоновому
            # потоку только Event, не сами QObject. Снимки продолжают
            # сохраняться на диск; после простоя очередь возобновляется.
            return bool(
                self._diagnostic_sleeping
                or getattr(queue_manager, "running_count", 0)
                # Сеть нужна идущему просмотру. Стоящая комната (пауза,
                # доигранный ролик) снимки не держит: прежде отчёты всего
                # вечера в комнате доходили до сервера только после выхода.
                or getattr(watch_controller, "roomRunning", False)
                # При reconnect inRoom уже False, но место и синхронизация
                # ещё ожидают восстановления: HTTP-журнал здесь лишний.
                or (
                    getattr(watch_controller, "roomReserved", False)
                    and not getattr(watch_controller, "inRoom", False)
                )
                or getattr(watch_controller, "downloading", False)
                or getattr(watch_controller, "publishing", False)
                or getattr(player_controller, "downloading", False)
                or getattr(update_controller, "state", "") == DOWNLOADING
            )

        def release_diagnostic_priority() -> None:
            if diagnostic_busy():
                self._diagnostic_upload_hold.set()
                return
            self._diagnostic_upload_hold.clear()
            flush_soon = getattr(reporter, "flush_soon", None)
            if callable(flush_soon):
                flush_soon()

        def sync_diagnostic_priority() -> None:
            # У одной законченной задачи может сразу начаться следующая.
            # Короткое окно простоя не даёт пакету вклиниться между ними.
            self._diagnostic_upload_hold.set()
            if diagnostic_busy():
                diagnostic_idle_timer.stop()
            else:
                diagnostic_idle_timer.start()

        self._sync_diagnostic_priority = sync_diagnostic_priority
        diagnostic_idle_timer.timeout.connect(release_diagnostic_priority)
        set_send_allowed = getattr(reporter, "set_send_allowed", None)
        if callable(set_send_allowed):
            set_send_allowed(lambda: not self._diagnostic_upload_hold.is_set())
        for owner, signal_name in (
            (queue_manager, "taskUpdated"),
            (queue_manager, "queueChanged"),
            (watch_controller, "roomChanged"),
            (watch_controller, "roomRunningChanged"),
            (watch_controller, "downloadChanged"),
            (watch_controller, "publishingChanged"),
            (player_controller, "downloadChanged"),
            (update_controller, "stateChanged"),
        ):
            signal = getattr(owner, signal_name, None)
            if signal is not None:
                signal.connect(sync_diagnostic_priority)
        sync_diagnostic_priority()

        def sync_diagnostics() -> None:
            if self._closing:
                return
            destination: diagnostics.Destination | None
            selected = next(
                (
                    entry for entry in settings.watch.servers
                    if entry.id == settings.watch.diagnostics_server
                    and entry.diagnostics_consent and entry.url.startswith("wss://")
                ),
                None,
            )
            if selected is not None:
                if self._diagnostic_client is None:
                    from mediadl.watch.room_client import RoomClient

                    self._diagnostic_client = RoomClient(watch_controller)
                    self._diagnostic_client.credentialsChanged.connect(sync_diagnostics)
                    self._diagnostic_client.connectionChanged.connect(sync_diagnostics)
                key = (selected.id, selected.url, selected.fingerprint)
                if key != self._diagnostic_target:
                    if self._diagnostic_target is not None:
                        self._diagnostic_client.close()
                    self._diagnostic_target = key
                    self._diagnostic_client.open(selected.url, "Диагностика", selected.fingerprint)
                destination = diagnostics.Destination(
                    selected.id, selected.url, selected.fingerprint,
                    token=self._diagnostic_client.upload_token,
                    consent=True,
                    connected=self._diagnostic_client.connected,
                    debug_logs=settings.advanced.diagnostic_logging,
                )
            else:
                if self._diagnostic_client is not None and self._diagnostic_target is not None:
                    self._diagnostic_target = None
                    self._diagnostic_client.close()
                destination = None
            diagnostic_binding[0] = destination
            if destination != diagnostic_seen[0]:
                diagnostic_seen[0] = destination
                reporter.update(destination)

        watch_controller.diagnosticsChanged.connect(sync_diagnostics)
        watch_controller.diagnosticsRevoked.connect(reporter.revoke)
        settings_controller.settingsChanged.connect(sync_diagnostics)
        set_delivery_callback = getattr(reporter, "set_delivery_callback", None)
        report_delivered = getattr(watch_controller, "diagnosticReportDelivered", None)
        if callable(set_delivery_callback) and report_delivered is not None:
            set_delivery_callback(report_delivered.emit)
        set_save_callback = getattr(reporter, "set_save_callback", None)
        report_saved = getattr(watch_controller, "diagnosticReportSaved", None)
        if callable(set_save_callback) and report_saved is not None:
            set_save_callback(report_saved.emit)

        def send_diagnostic_now() -> None:
            snapshot_now = getattr(reporter, "snapshot_now", None)
            if not callable(snapshot_now):
                return
            try:
                report_id = snapshot_now()
            except OSError as exc:
                log.warning("Ручной отчёт не сохранён: %s", type(exc).__name__)
                report_id = ""
            watch_controller.diagnostic_submission(report_id)

        send_requested = getattr(watch_controller, "diagnosticSendRequested", None)
        if send_requested is not None:
            send_requested.connect(send_diagnostic_now)
        for controller in (watch_controller, player_controller):
            sync_player_logging = getattr(controller, "sync_player_logging", None)
            if callable(sync_player_logging):
                settings_controller.settingsChanged.connect(sync_player_logging)
        sync_diagnostics()
        diagnostic_pulse = getattr(reporter, "pulse", None)
        if callable(diagnostic_pulse):
            diagnostic_timer = QTimer(watch_controller)
            diagnostic_timer.setInterval(60_000)
            diagnostic_timer.timeout.connect(diagnostic_pulse)
            diagnostic_timer.start()

        # Законченная задача обновляет историю и счётчик на боковой панели.
        history_controller.follow(queue_manager)
        settings_controller.themeInvalidated.connect(app_controller.systemThemeChanged)

        # QML хранит все страницы в StackLayout. Невидимая страница всё
        # равно пересчитывает привязки при изменении модели и может заказать
        # кадр; очередь публикует снимки только там, где их действительно
        # показывают («Загрузка» и «Очередь»).
        def present_queue_page() -> None:
            queue_controller.setPresented(
                app_controller.currentRoute in {"download", "queue"}
            )

        app_controller.currentPageChanged.connect(present_queue_page)
        present_queue_page()

        # Переназначенная клавиша начинает работать сразу, а не со
        # следующего запуска: система помнит зарегистрированные сочетания,
        # а не записанные в настройках.
        settings_controller.hotkeysChanged.connect(watch_controller.reinstallHotkeys)
        settings_controller.hotkeysChanged.connect(player_controller.reinstallHotkeys)
        # Переключатель и срок автоскрытия относятся к обоим окнам. Они
        # применяются к уже поставленному на паузу ролику сразу, а не после
        # следующего доклада процесса проигрывателя.
        settings_controller.settingsChanged.connect(watch_controller.refreshPauseAutoHide)
        settings_controller.settingsChanged.connect(player_controller.refreshPauseAutoHide)

        self._vps_installer = VpsInstaller()
        self._vps_installer.ownerSnapshotReady.connect(self._on_owner_snapshot)

        return self._controllers

    def _on_owner_snapshot(self, snapshot: dict) -> None:
        if self._closing:
            return
        from mediadl.services.statistics import get_archive

        archive = get_archive()
        if archive is not None and not archive.record_owner_snapshot(snapshot):
            log.debug("Owner analytics snapshot admission declined")

    def _sync_playback_inhibit(self) -> None:
        owner = self._services.get("playback_inhibit")
        if owner is not None:
            owner.set_active(  # type: ignore[attr-defined]
                not self._closing and not self._diagnostic_sleeping
                and any(bool(getattr(self._controllers.get(name), "playing", False))
                        for name in ("player", "watch"))
            )

    def _start_sleep_monitor(self, app: QGuiApplication) -> None:
        monitor = SystemSleepMonitor(app)
        monitor.suspending.connect(self._on_system_suspend)
        monitor.resumed.connect(self._on_system_resume)
        self._sleep_monitor = monitor
        if not monitor.start(app):
            log.warning("Системные события сна недоступны в этом сеансе")

    def _on_system_suspend(self) -> None:
        if self._closing:
            return
        self._diagnostic_sleeping = True
        self._sync_playback_inhibit()
        self._diagnostic_upload_hold.set()
        if self._diagnostic_idle_timer is not None:
            self._diagnostic_idle_timer.stop()
        for name, target in (
            ("queue", self._services.get("queue_manager")),
            ("watch", self._controllers.get("watch")),
            ("player", self._controllers.get("player")),
            ("diagnostics", self._diagnostic_client),
        ):
            if target is None:
                continue
            try:
                target.system_suspend()  # type: ignore[attr-defined]
            except Exception:
                log.exception("Не удалось остановить %s перед сном", name)

    def _on_system_resume(self) -> None:
        if self._closing:
            return
        # Каждый владелец заново проверяет свой внешний сосед: старый TCP,
        # PID или BrowserView может выглядеть живым после пробуждения.
        for name, target in (
            ("watch", self._controllers.get("watch")),
            ("player", self._controllers.get("player")),
            ("queue", self._services.get("queue_manager")),
            ("diagnostics", self._diagnostic_client),
        ):
            if target is None:
                continue
            try:
                target.system_resume()  # type: ignore[attr-defined]
            except Exception:
                log.exception("Не удалось восстановить %s после сна", name)
        bridge = self._services.get("local_api")
        if bridge is not None:
            try:
                bridge.reset_clients()  # type: ignore[attr-defined]
            except Exception:
                log.exception("Не удалось сбросить соединения Decky после сна")
        self._diagnostic_sleeping = False
        self._sync_playback_inhibit()
        if self._sync_diagnostic_priority is not None:
            self._sync_diagnostic_priority()

    def theme(self) -> ThemeController:
        """Оформление. Одно на оба окна: ожидания и главное.

        Окно ожидания показывается до создания контроллеров, но красится
        тем же набором: два набора разошлись бы в цвете, и человек увидел
        бы, как приложение меняет облик на глазах.
        """
        from mediadl.ui.controllers.theme_controller import ThemeController

        if self._theme is None:
            if self._boot is None:
                raise RuntimeError("Оформление создаётся без подготовки окружения")
            self._theme = ThemeController(self._boot.settings)
            # Синглтоном, а не свойством контекста: Theme.qml — тоже
            # синглтон, а до свойств контекста синглтоны не дотягиваются.
            # Имя типа — строкой. Заглушки PySide6 обещают bytes, но
            # настоящий вызов их отвергает: «called with wrong argument
            # values».
            #
            # Обратным вызовом, а не готовым экземпляром. Движков за запуск
            # бывает два — окно обновления и главное, — а
            # `qmlRegisterSingletonInstance` отдаёт экземпляр первому
            # спросившему и отвечает второму «must only be accessed from one
            # engine». `ThemeSource` пропадает, следом становятся
            # недоступны `Theme` и `Icons`, и главное окно не собирается
            # вовсе: приложение падало на запуске у каждого, кому приехало
            # обновление компонентов.
            #
            # Владение остаётся за нами: иначе движок окна обновления,
            # уходя, удалил бы оформление вместе с собой.
            # Замыкание — на само оформление, а не на `self`: реестр типов
            # QML живёт до конца процесса, и приложение осталось бы в нём
            # вместе со всеми контроллерами и службами.
            theme = self._theme
            QQmlEngine.setObjectOwnership(theme, QQmlEngine.ObjectOwnership.CppOwnership)
            qmlRegisterSingletonType(  # type: ignore[call-overload]
                ThemeController,
                "MdaTheme",
                1,
                0,
                "ThemeSource",
                lambda _engine: theme,
            )
        return self._theme

    def update_components(self) -> None:
        """Обновить обязательные компоненты до запуска приложения.

        Именно до: пока окна нет и проигрыватель не загружен, FFmpeg,
        libmpv и yt-dlp никто не держит — их можно просто заменить.
        Только явно необязательный Deno разрешено обновлять в фоне.

        Окна не будет вовсе, если обновлять нечего: показывать полосу ради
        секундной проверки — значит задерживать человека ни за чем.
        """
        if not self._closing:
            self._update_from_sources()

    def _update_from_sources(self) -> None:
        """Спросить об обновлениях и поставить их, не морозя окно ожидания.

        И вопрос, и загрузка идут в рабочем потоке: источников четыре, у
        каждого свой потолок ответа (`component_update.ANSWER_TIMEOUT`), и
        на молчащей сети это больше минуты — а окно всё это время должно
        жить.
        """
        startup = self.startup()

        waiting = QEventLoop()
        startup.finished.connect(waiting.quit)
        try:
            startup.start(self._ask_and_install)
            if not self._closing:
                waiting.exec()
        finally:
            startup.finished.disconnect(waiting.quit)
        if not self._closing and isinstance(startup.result, tuple):
            self._background_updates = startup.result

    def _ask_and_install(self, stop: threading.Event) -> tuple[Release, ...]:
        """Что обновилось у издателей и что из этого поставить. Рабочий поток."""
        from mediadl.services import component_update
        from mediadl.ui.controllers import startup_controller as words

        startup = self._startup
        if startup is None:
            raise RuntimeError("Подготовка компонентов запущена без владельца StartupController")
        startup.say(words.CHECKING, words.SHARE_CHECKING, stop=stop)
        try:
            if stop.is_set():
                return ()
            # Disk cleanup and version queries also belong to this worker.
            component_update.drop_broken()
            releases = component_update.what_is_new(stop=stop)
            if stop.is_set() or not releases:
                return ()
            log.info("Найдены обновления компонентов: %s",
                     ", ".join(f"{item.name} {item.version}" for item in releases))
            required = [item for item in releases if component_update.blocks_startup(item)]
            background = tuple(item for item in releases if not component_update.blocks_startup(item))
            if required:
                log.info("До главного окна обновляются: %s",
                         ", ".join(item.name for item in required))
                startup.install(required, stop=stop)
            if stop.is_set():
                return ()
            return background
        except Exception:
            if not stop.is_set():
                log.exception("Спросить о свежих компонентах не вышло")
            return ()
        finally:
            if not stop.is_set() and self._boot is not None:
                self._boot.refresh_tools(cancelled=stop.is_set)

    def _start_background_component_updates(self) -> None:
        """Начать только необязательные обновления после первого окна."""
        releases, self._background_updates = self._background_updates, ()
        if self._closing or not releases:
            return

        def install(stop: threading.Event) -> None:
            from mediadl.services import component_update

            for release in releases:
                if stop.is_set():
                    return
                if component_update.blocks_startup(release):
                    # Защита последней границы: ошибочная классификация не
                    # должна отправить важный компонент в фон молча.
                    log.error("Обязательное обновление %s не отправлено в фон", release.name)
                    continue
                component_update.install(release, stop=stop)

        self.startup().start(install)

    # ------------------------------------------------------- окно ожидания

    def startup(self) -> StartupController:
        """Мост к окну ожидания. Живёт и без окна: слова уходят в никуда."""
        from mediadl.ui.controllers.startup_controller import StartupController

        if self._startup is None:
            self._startup = StartupController()
        return self._startup

    def open_startup_window(self) -> QObject | None:
        """Показать окно ожидания. Оно одно на всё, что идёт до приложения.

        Открывается сразу после подготовки — раньше нельзя, оформление
        читается из настроек, — и держится до готовности главного окна.
        До него человек несколько секунд смотрел в пустой экран и не знал,
        запустилось ли хоть что-нибудь.
        """
        # Оформление — раньше, чем в процессе появится первый движок. Это
        # не про порядок внутри окна: движок, живой в момент регистрации,
        # ломает `Theme.qml` всему процессу — и себе, и созданным после
        # него, и созданным после его смерти («Cannot assign object of type
        # "QtObject" to property of type "QObject*"»).
        theme = self.theme()
        startup = self.startup()

        engine = QQmlApplicationEngine()
        qt_network.configure_qml_engine(engine)
        engine.addImportPath(str(paths.qml_root()))
        engine.rootContext().setContextProperty("startupController", startup)
        engine.rootContext().setContextProperty("themeController", theme)
        with watching_qml_errors(engine) as complaints:
            engine.load(QUrl.fromLocalFile(str(paths.qml_root() / "SplashWindow.qml")))
            if not engine.rootObjects():
                for line in complaints:
                    log.error("Разметка: %s", line)
                log.warning("Окно ожидания не собралось — запускаюсь без него")
                return None

        window = engine.rootObjects()[0]
        window.setProperty("startup", startup)
        self._splash_engine = engine
        self._splash = window
        return window

    def close_startup_window(self, *, immediate: bool = False) -> None:
        """Убрать окно ожидания. Главное окно к этому времени уже на экране.

        Прячем, но не сносим. Движок QML держит своё окно, а его снос —
        это освобождение цепочки кадров D3D11 в ту самую секунду, когда
        главное окно только начало рисовать: драйвер AMD падал с
        нарушением доступа, и приложение уезжало на программную отрисовку.
        Спрятанное окно не стоит ничего и уходит вместе с приложением.
        """
        window, self._splash = self._splash, None
        if window is None:
            return
        if not immediate:
            from mediadl.ui.controllers import startup_controller as words

            self.startup().say(words.READY, words.SHARE_READY)
        leave = getattr(window, "leave" if immediate else "finish", None)
        if callable(leave):
            leave()
        else:
            window.setProperty("visible", False)

    def load_qml(self) -> QQmlApplicationEngine:
        self.theme()

        engine = QQmlApplicationEngine()
        qt_network.configure_qml_engine(engine)
        root = paths.qml_root()
        engine.addImportPath(str(root))

        context = engine.rootContext()
        for name, controller in self._controllers.items():
            context.setContextProperty(f"{name}Controller", controller)
        # Установщик сервера стоит рядом с контроллерами, а не среди них:
        # он ничего не показывает и живёт ровно на время одной установки.
        context.setContextProperty("vpsInstaller", self._vps_installer)
        # «Видно ли окно прямо сейчас» — одно правило: разметка читает его
        # отсюда, а не считает своё из свойств окна.
        self._power = PowerSaver(parent=self._app)
        context.setContextProperty("powerSaver", self._power)
        context.setContextProperty("resourcesPath", QUrl.fromLocalFile(str(paths.resources_root())).toString())

        engine.objectCreationFailed.connect(self._on_creation_failed)

        main_qml = root / "Main.qml"
        if not main_qml.exists():
            raise FileNotFoundError(f"Не найден Main.qml: {main_qml}")

        log.info("Загрузка интерфейса: %s", main_qml)
        with watching_qml_errors(engine) as complaints:
            engine.load(QUrl.fromLocalFile(str(main_qml)))

            if not engine.rootObjects():
                for line in complaints:
                    log.error("Разметка: %s", line)
                raise RuntimeError("Не удалось создать главное окно (ошибка в QML)")

        window = engine.rootObjects()[0]
        self._window = window

        # Показанный кадр — доказательство, что выбранный способ отрисовки
        # работает на этой машине.
        frame = getattr(window, "frameSwapped", None)
        if frame is not None:
            frame.connect(self._on_frame)

        # Чистый выход не считается отказом драйвера. Исключение — срок
        # первого кадра уже вышел при видимом окне: такой отказ нельзя
        # записывать как успешную отрисовку на следующем запуске.
        if self._app is not None:
            self._app.aboutToQuit.connect(self._on_clean_exit)

        # Свёрнутое окно не должно занимать ни памяти, ни потоков, ни
        # внимания процессора.
        assert self._power is not None
        self._power.attach(window)
        self._power.paceChanged.connect(
            self._controllers["queue"].setPace  # type: ignore[attr-defined]
        )

        self._engine = engine
        return engine

    @staticmethod
    def _on_creation_failed(url: QUrl) -> None:
        log.error("Ошибка создания QML-объекта: %s", url.toString())

    def show_window(self) -> None:
        """Показать окно по просьбе второго запуска.

        Окно могло быть свёрнуто в трей — тогда его вообще нет на экране,
        и повторный запуск с ярлыка обязан вернуть именно его, а не поднять
        второе приложение.
        """
        if self._closing:
            return
        if self._window is None:
            # Приложение ещё только запускается: показывать нечего, кроме
            # окна ожидания. У него нет кнопки на панели задач, и без этой
            # ветки второй щелчок по ярлыку во время долгого обновления
            # компонентов не давал вообще ничего — как будто не запустилось.
            splash = self._splash
            if splash is not None:
                splash.setProperty("visible", True)
                raise_it = getattr(splash, "requestActivate", None)
                if callable(raise_it):
                    raise_it()
            return
        # `restoreFromTray` — функция QML: она умеет и достать окно из трея,
        # и развернуть свёрнутое. Зовём её напрямую — PySide отдаёт методы
        # метаобъекта обычными атрибутами.
        #
        # Через `QMetaObject.invokeMethod` этот вызов ронял приложение.
        # Заглушки типов PySide знают у него только `bytes`, и mypy требовал
        # именно их — а сама библиотека на `bytes` перегрузку не подбирает и
        # бросает ValueError. Второй запуск с ярлыка не показывал ничего и
        # оставлял в журнале CRITICAL: подсказка типов сама завела в ошибку.
        restore = getattr(self._window, "restoreFromTray", None)
        if callable(restore):
            restore()
            return

        # Показать окно всё равно нужно: иначе повторный запуск выглядит
        # как «ничего не произошло».
        log.warning("Окно не откликнулось на просьбу показаться, показываю напрямую")
        self._window.setProperty("visible", True)

    def _on_frame(self) -> None:
        """Отрисовка работает. Флагом, а не отключением сигнала.

        ``frameSwapped`` приходит на каждый кадр, а PySide6 не отключает
        замыкание по ссылке — попытка давала RuntimeWarning, обработчик
        оставался висеть и трогал файл шестьдесят раз в секунду.
        """
        if self._graphics_confirmed:
            return
        self._startup_frame_failed = False
        self._graphics_confirmed = True
        graphics.confirm_working()
        # Окно ожидания уходит по первому нарисованному кадру главного, а
        # не по концу сборки разметки: между этими мгновениями окно уже
        # есть, но ещё пустое, и человек увидел бы пустоту.
        self.close_startup_window()
        # Модальное окно заметок открывается только после настоящего кадра:
        # раньше оно оказывалось бы под стартовым окном. Нулевой таймер не
        # меняет дерево QML прямо из обработчика отрисовки.
        controller = self._controllers.get("app")
        request_notes = getattr(controller, "request_release_notes_if_needed", None)

        def show_startup_dialog() -> None:
            notes_opened = bool(request_notes()) if callable(request_notes) else False
            # Не складываем два модальных окна друг на друга. Если заметка
            # выпуска открылась, QML попросит Decky после её закрытия.
            if not notes_opened:
                request_decky = getattr(controller, "requestDeckyPluginIfNeeded", None)
                if callable(request_decky):
                    request_decky()

        QTimer.singleShot(0, show_startup_dialog)

    def _on_clean_exit(self) -> None:
        """Чистый выход не считается сбоем графики, кроме отказа первого кадра."""
        if self._startup_frame_failed or (self._closing and not self._shutdown_complete):
            return
        self._on_frame()

    def _on_startup_frame_timeout(self) -> None:
        """Не прятать заставку, пока видимое главное окно ещё не нарисовано."""
        if self._graphics_confirmed:
            return
        window = self._window
        if window is not None and (
            window.property("visible") is False
            or window.property("visibility") == QWindow.Visibility.Minimized
        ):
            # Системное сворачивание не даст кадра; окно доступно через
            # трей или панель задач, заставка ему уже не нужна.
            self.close_startup_window(immediate=True)
            return
        self._startup_frame_failed = True
        log.error("Главное окно не показало первый кадр за %.0f с", SPLASH_LAST_CALL_MS / 1000)
        if self._splash is not None:
            self.startup().fail("Главное окно не открылось. Закройте MDA и запустите снова.")

    # ------------------------------------------------------------ запуск

    def run(self, argv: list[str] | None = None) -> int:
        if self._boot is None:
            raise RuntimeError("Приложение запускается без подготовки окружения")
        boot = self._boot

        app = self.create(argv if argv is not None else sys.argv)
        if self._graphics_api:
            log.info("Отрисовка: %s", self._graphics_api)
        self._count_graphics_attempt()

        # Первым делом — окно ожидания: дальше идут секунды, за которые на
        # экране не появлялось ничего, и человек не знал, запустилось ли
        # приложение вообще.
        self.open_startup_window()

        # Обязательные компоненты обновляются до всего остального: дальше
        # их начнут держать — проигрыватель загрузит библиотеку, очередь
        # запустит yt-dlp, — и заменить файл будет уже нечем. Необязательные
        # компоненты явно отделены и могут обновиться после первого окна.
        self.update_components()
        if self._closing:
            return 0 if self._shutdown_complete else 1

        self.build_controllers()
        self._start_sleep_monitor(app)

        # Смена системной темы Windows на лету.
        app_controller = self._controllers["app"]
        try:
            app.styleHints().colorSchemeChanged.connect(
                lambda _scheme: app_controller.systemThemeChanged()  # type: ignore[attr-defined]
            )
        except (AttributeError, RuntimeError):
            log.debug("Сигнал colorSchemeChanged недоступен в этой версии Qt")

        from mediadl.ui.controllers import startup_controller as words

        self.startup().say(words.OPENING, words.SHARE_OPENING)
        # Окно ожидания должно успеть перерисоваться: следом идёт сборка
        # разметки, на время которой цикл событий встанет.
        app.processEvents()

        # Окно ожидания уходит в любом случае: даже если разметка не
        # собралась, оно не должно остаться висеть поверх окна с ошибкой.
        # На пути отказа — немедленно: цикла событий дальше не будет.
        try:
            self.load_qml()
        except BaseException:
            self.close_startup_window(immediate=True)
            raise
        # К этому месту все обязательные обновления уже установлены.
        # Необязательные стартуют лишь после создания главного окна.
        self._start_background_component_updates()
        self.startup().say(words.READY, words.SHARE_READY)
        # При отказе видимой графики оставляем человеку понятный экран с
        # выходом; скрытое или свёрнутое окно не удерживает заставку.
        QTimer.singleShot(SPLASH_LAST_CALL_MS, self._on_startup_frame_timeout)

        # Настройка на старте: мониторинг буфера обмена.
        clipboard = self._controllers["clipboard"]
        if boot.settings.download.monitor_clipboard:
            clipboard.start()  # type: ignore[attr-defined]

        # Незаконченные задачи прошлого сеанса — обратно в очередь, на паузе:
        # окно обновления обещает, что начатые загрузки сохранятся, а без
        # этого вызова очередь после каждого перезапуска была пустой, и
        # каталоги задач с недокачанным не убирал никто.
        self._controllers["queue"].restorePending()  # type: ignore[attr-defined]

        # О новой версии спрашиваем, когда окно уже у человека перед глазами.
        self._controllers["update"].check_soon()  # type: ignore[attr-defined]

        QTimer.singleShot(0, self._controllers["watch"].restore_handoff)  # type: ignore[attr-defined]

        log.info("Главное окно создано, вход в цикл событий")
        result = app.exec()
        return result or int(self._closing and not self._shutdown_complete)

    @staticmethod
    def _count_graphics_attempt() -> None:
        """Засчитать попытку отрисовки — только запуску, который покажет окна.

        Раньше её засчитывал каждый подъём Qt. Служба Gaming Mode и второй
        запуск, отдавший окно владельцу, не рисуют ни кадра и не доходят до
        сброса чистым выходом — и два таких запуска подряд спускали
        приложение на ступень ниже навсегда: Steam Deck после пары входов в
        Gaming Mode рисовал интерфейс процессором, Windows после двух
        щелчков по ярлыку уходила с Direct3D на OpenGL.

        Ступень спрашиваем у самого Qt: она уже выставлена, и спрашивать её
        у файла состояния значило бы гадать после спуска.
        """
        if hardening.requires_software_graphics():
            # Временная программная отрисовка из-за FPS Monitor — не ступень
            # лестницы, и счёт её не касается.
            return
        api = graphics.applied()
        if api:
            graphics.remember_attempt(api)

    def run_service(self, argv: list[str] | None = None) -> int:
        """Запустить ядро без QML для управления из плагина Decky."""
        if self._boot is None:
            raise RuntimeError("Служба запускается без подготовки окружения")
        app = self.create(argv if argv is not None else sys.argv)
        self.build_controllers()
        self._start_sleep_monitor(app)

        # Модель нужна клиенту API, хотя страницы QML у службы нет.
        self._controllers["queue"].setPresented(True)  # type: ignore[attr-defined]
        self._controllers["queue"].restorePending()  # type: ignore[attr-defined]

        # Забронировать восстановление до открытия API: первый запрос Decky
        # не должен успеть создать другую комнату поверх сохранённой.
        self._controllers["watch"].restore_handoff()  # type: ignore[attr-defined]

        from mediadl.ui.bridge import LocalApiBridge

        bridge = LocalApiBridge(self._controllers, app)
        if not bridge.start():
            raise RuntimeError("Не удалось открыть локальный API Decky")
        self._services["local_api"] = bridge
        def stop_service(_number: int, _frame: object) -> None:
            QTimer.singleShot(0, app.quit)

        for number in (signal.SIGINT, signal.SIGTERM):
            with contextlib.suppress(ValueError, OSError):
                signal.signal(number, stop_service)
        _wake_qt_on_signals(app)
        log.info("Служба MDA готова, вход в цикл событий")
        result = app.exec()
        return result or int(self._closing and not self._shutdown_complete)

    def prepare_room_handoff(self) -> bool:
        """Уступить комнату новому процессу только с подтверждением сервера."""
        if self._closing:
            return False
        if sys.platform == "win32":
            return True
        watch = self._controllers.get("watch")
        if watch is None:
            return True
        prepared = watch.prepare_handoff()  # type: ignore[attr-defined]
        if not prepared:
            log.warning("Передача комнаты не подтверждена; участник остаётся здесь")
        return bool(prepared)

    def shutdown(self) -> bool:
        """Drain owned resources, including a failed startup before Qt exec."""
        self._on_quit()
        return self._shutdown_complete

    def _on_quit(self) -> None:
        if self._closing:
            return
        self._closing = True
        try:
            self._shutdown_complete = self._shutdown_owned_resources()
        except Exception:
            log.exception("Завершение приложения прервано; освобождение ресурсов не подтверждено")
        finally:
            self._quit_allowed = True

    def _shutdown_owned_resources(self) -> bool:
        self._background_updates = ()
        log.info("Завершение работы приложения")
        # Both playback controllers share the global copy cache. The lease
        # must outlive their shutdown calls and every deferred cleanup.
        preservation = self._shutdown_preservation = contextlib.ExitStack()
        watch = self._controllers.get("watch")
        if watch is not None:
            preservation.enter_context(watch.preserve_handoff_copy())  # type: ignore[attr-defined]
        installer = getattr(self, "_vps_installer", None)
        owners = list({id(owner): owner for owner in (
            *self._controllers.values(), *self._services.values(),
            self._startup, self._theme, installer,
        ) if owner is not None}.values())
        for owner in owners:
            seal = getattr(owner, "seal_shutdown", None)
            if callable(seal):
                seal()
        if self._sleep_monitor is not None:
            self._sleep_monitor.stop()
        if self._diagnostic_idle_timer is not None:
            self._diagnostic_idle_timer.stop()
        self._diagnostic_upload_hold.set()
        if self._window is not None:
            self._window.setProperty("visible", False)
        bridge = self._services.get("local_api")
        if bridge is not None:
            try:
                bridge.close()  # type: ignore[attr-defined]
            except Exception:
                log.exception("Ошибка остановки локального API")
        queue = self._services.get("queue_manager")
        if queue is not None:
            queue.begin_shutdown()  # type: ignore[attr-defined]
        if installer is not None:
            installer.shutdown()
        for name in ("app", "link", "history", "settings", "statistics", "achievement", "update"):
            controller = self._controllers.get(name)
            if controller is not None:
                controller.shutdown()  # type: ignore[attr-defined]
        if self._startup is not None:
            self._startup.shutdown()
        resources = self._services.get("resources")
        if resources is not None:
            resources.begin_shutdown()  # type: ignore[attr-defined]
        reporter = self._services.get("diagnostics")
        if reporter is not None:
            reporter.begin_shutdown()  # type: ignore[attr-defined]
        if self._diagnostic_client is not None:
            self._diagnostic_client.close()
        # Движок окна ожидания не сносим вовсе. `deleteLater` на выходе
        # исполняется сразу после возврата из цикла событий — при живом
        # главном окне и живой цепочке кадров D3D11, то есть ровно тем
        # способом, от которого падал драйвер видеокарты. Процесс всё
        # равно завершается: спрятанное окно уходит вместе с ним.
        for label, owner, method in (
            ("конвертера", self._services.get("converter"), "shutdown"),
            ("мониторинга буфера", self._controllers.get("clipboard"), "stop"),
            ("совместного просмотра", self._controllers.get("watch"), "shutdown"),
            ("проигрывателя", self._controllers.get("player"), "shutdown"),
        ):
            if owner is not None:
                try:
                    getattr(owner, method)()
                except Exception as exc:
                    log.error("Ошибка остановки %s: %s", label, exc)
        if self._boot is not None and self._settings_store is None:
            from mediadl.services.settings_persistence import SettingsPersistence

            self._settings_store = SettingsPersistence(self._boot.settings, self._app)
        if self._settings_store is not None:
            self._settings_store.begin_shutdown()
            owners.append(self._settings_store)
        if not self._drain_workers(owners):
            # Retain the handoff lease and DB on failure. Never close storage
            # under a live writer or claim an incomplete drain succeeded.
            return False
        success = True
        if self._settings_store is not None and not self._settings_store.saved:
            log.error("Последние настройки не сохранены; завершение записи подтвердило отказ")
            success = False
        if watch is not None and not bool(getattr(watch, "handoff_flushed", True)):
            log.error("Последняя запись билета перехода не подтверждена; завершение имеет ошибку")
            success = False
        if self._boot is not None:
            from mediadl.services.background_jobs import LatestJob

            finalizer = LatestJob(self._app)
            self._storage_close_job = finalizer
            finished = threading.Event()
            closed = [False]
            boot = self._boot

            def close_storage(_stop: threading.Event) -> None:
                try:
                    # The settings writer has already acknowledged its final
                    # snapshot. No competing synchronous settings save.
                    closed[0] = shutdown(boot, save_settings=False)
                except Exception:
                    log.exception("Ошибка закрытия хранилища")
                finally:
                    finished.set()

            finalizer.submit(close_storage)
            if not self._wait_shutdown(
                lambda: finished.is_set() and finalizer.idle, "закрытие хранилища",
            ):
                return False
            success = success and closed[0]
        preservation.close()
        self._shutdown_preservation = None
        return success

    def _drain_workers(self, owners: list[object]) -> bool:
        """Wait with Qt alive; owned pools and queued replies remain observable."""
        from mediadl.services.background_jobs import LatestJob

        def drained() -> bool:
            if not all(bool(getattr(owner, "drained", True)) for owner in owners):
                return False
            # Retired players may delete their Qt children after their own
            # physical barrier. Inspect the current ownership tree, never
            # wrappers cached before that acknowledged retirement.
            jobs: dict[int, LatestJob] = {}
            pools: dict[int, QThreadPool] = {}
            for owner in owners:
                if isinstance(owner, LatestJob):
                    jobs[id(owner)] = owner
                if isinstance(owner, QThreadPool):
                    pools[id(owner)] = owner
                if isinstance(owner, QObject):
                    for job in owner.findChildren(LatestJob):
                        jobs[id(job)] = job
                    for pool in owner.findChildren(QThreadPool):
                        pools[id(pool)] = pool
            return (
                all(job.idle for job in jobs.values())
                and all(pool.waitForDone(0) for pool in pools.values())
            )

        return self._wait_shutdown(drained, "фоновые задачи")

    def _wait_shutdown(self, ready: Callable[[], bool], label: str) -> bool:
        """A deadline reports failure; it never stands in for physical exit."""
        try:
            if ready():
                return True
        except Exception:
            log.exception("Ошибка проверки завершения %s", label)
            return False
        if QCoreApplication.instance() is None:
            log.error("Невозможно дождаться завершения %s без цикла Qt", label)
            return False
        loop = QEventLoop()
        timer = QTimer()
        timer.setInterval(20)
        deadline = time.monotonic() + SHUTDOWN_DEADLINE_MS / 1000
        complete = False
        failed = False

        def check() -> None:
            nonlocal complete, failed
            try:
                complete = ready()
            except Exception:
                log.exception("Ошибка проверки завершения %s", label)
                failed = True
            if complete or failed or time.monotonic() >= deadline:
                loop.quit()

        timer.timeout.connect(check)
        timer.start()
        try:
            loop.exec()
        finally:
            timer.stop()
        if not complete and not failed:
            log.error("Завершение %s превысило предел; фактический выход не подтверждён", label)
        return complete
