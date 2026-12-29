"""Контроллер приложения: тема, окно, общие сведения, системные действия."""

from __future__ import annotations

import logging
import os
import shutil
import subprocess
import sys
import threading
from pathlib import Path
from typing import TYPE_CHECKING

from PySide6.QtCore import Property, QObject, Signal, Slot
from PySide6.QtGui import QGuiApplication

from mediadl import BUILD_DATE, BUILD_NUMBER, __version__, full_version
from mediadl.app.bootstrap import NO_FFMPEG_WARNING, BootstrapResult
from mediadl.config.defaults import (
    ACCENT_MODE_VALUES,
    LEGAL_NOTICE,
    PULSE_SECONDS_MAX,
    PULSE_SECONDS_MIN,
    THEME_VALUES,
)
from mediadl.release_notes import RenderedReleaseNote, render_release_note
from mediadl.services import decky_install, linux_integration
from mediadl.ui.controllers.background import LatestJob
from mediadl.utils import logging as app_logging
from mediadl.utils import paths, processes

if TYPE_CHECKING:
    from mediadl.services.settings_persistence import SettingsPersistence

log = logging.getLogger(__name__)

# Имена страниц в порядке StackLayout главного окна. QML переходит по
# именам: после перестановки страниц `navigate(5)` молча открывал бы уже
# другой раздел. Числовой `currentPage` остаётся договором со StackLayout
# и живыми стендами, которые обходят страницы по порядку.
#
# Раньше предел был вписан числом прямо в проверку, и добавленная страница
# просто не открывалась: переход отбрасывался молча, без ошибки в журнале.
PAGE_ROUTES = (
    "download",
    "queue",
    "history",
    "settings",
    "converter",
    "watch",
    "player",
    "servers",
)
PAGE_INDEX = {route: index for index, route in enumerate(PAGE_ROUTES)}
PAGE_COUNT = len(PAGE_ROUTES)


class AppController(QObject):
    """Связывает QML с настройками темы, окном и системными операциями."""

    darkModeChanged = Signal()
    accentColorChanged = Signal()
    themeModeChanged = Signal()
    currentPageChanged = Signal()
    startupWarning = Signal(str)
    ffmpegAvailabilityChanged = Signal()
    releaseNotesRequested = Signal()
    startupDialogsChanged = Signal()
    deckyPluginOfferRequested = Signal()
    deckyPluginStateChanged = Signal()
    sessionEndingDetected = Signal()
    normalQuitRequested = Signal()
    _deckyPluginFinished = Signal(object, bool, str)
    _deckyPluginRemoved = Signal(object, bool, str)

    def __init__(
        self, boot: BootstrapResult, parent: QObject | None = None, *,
        settings_store: SettingsPersistence | None = None,
    ) -> None:
        super().__init__(parent)
        self._boot = boot
        self._settings = boot.settings
        # Главный сценарий приложения — совместный просмотр. Если сервер
        # ещё не добавлен, сама страница комнаты объясняет это и ведёт в
        # раздел серверов; экран скачивания больше не перехватывает запуск.
        self._current_page = PAGE_INDEX["watch"]
        self._dark = self._resolve_dark(self._settings.general.theme)
        self._release_note: RenderedReleaseNote | None = render_release_note(__version__)
        self._decky_management = decky_install.detect_offer(include_current=True)
        self._decky_offer = self._decky_management
        if self._decky_offer is not None and not decky_install.needs_plugin(
            self._decky_offer.installed_version, self._decky_offer.version
        ):
            self._decky_offer = None
        self._decky_installed = bool(
            self._decky_management is not None
            and decky_install.managed_plugin(self._decky_management.homebrew)
        )
        self._decky_reinstall = False
        self._closing = False
        self._shutdown_started = False
        self._settings_store = settings_store
        self._release_note_save: tuple[int, str, str] | None = None
        self._startup_dialogs_pending = bool(
            (self._release_note is not None
             and self._settings.general.release_notes_seen_version != self._release_note.version)
            or self._decky_offer is not None
        )
        if settings_store is not None:
            settings_store.committed.connect(self._on_settings_committed)
            settings_store.failed.connect(self._on_settings_failed)
        self._decky_operation: object | None = None
        self._decky_jobs = LatestJob(self)
        self._decky_state = "offered" if self._decky_offer is not None else "hidden"
        self._decky_detail = self._decky_offer_detail()
        self._deckyPluginFinished.connect(self._finish_decky_install)
        self._deckyPluginRemoved.connect(self._finish_decky_uninstall)

    @Slot(result=bool)
    def sessionEnding(self) -> bool:
        """Отличить выход из сеанса от нажатия крестика в окне."""
        app = QGuiApplication.instance()
        ending = (
            isinstance(app, QGuiApplication) and app.isSavingSession()
        ) or linux_integration.desktop_session_ending()
        if ending and self is not None:
            self.sessionEndingDetected.emit()
        return ending

    @Slot()
    def cancelSessionHandoff(self) -> None:
        """Обычный выход отменяет подготовленную передачу комнаты."""
        self.normalQuitRequested.emit()

    # ------------------------------------------------------------ тема

    def _resolve_dark(self, mode: str) -> bool:
        if mode == "dark":
            return True
        if mode == "light":
            return False
        return self._system_prefers_dark()

    @staticmethod
    def _system_prefers_dark() -> bool:
        """Определить тему Windows: Qt 6.5+ отдаёт colorScheme, иначе — реестр."""
        if QGuiApplication.instance() is not None:
            try:
                from PySide6.QtCore import Qt

                # styleHints() — статический метод QGuiApplication.
                scheme = QGuiApplication.styleHints().colorScheme()
                if scheme == Qt.ColorScheme.Dark:
                    return True
                if scheme == Qt.ColorScheme.Light:
                    return False
            except (AttributeError, TypeError):
                pass

        if sys.platform == "win32":
            try:
                import winreg

                key = winreg.OpenKey(
                    winreg.HKEY_CURRENT_USER,
                    r"Software\Microsoft\Windows\CurrentVersion\Themes\Personalize",
                )
                with key:
                    value, _ = winreg.QueryValueEx(key, "AppsUseLightTheme")
                    return int(value) == 0
            except OSError:
                pass
        return True

    def _get_dark(self) -> bool:
        return self._dark

    darkMode = Property(bool, _get_dark, notify=darkModeChanged)

    def _get_theme_mode(self) -> str:
        return self._settings.general.theme

    def _set_theme_mode(self, mode: str) -> None:
        if self._closing or mode not in THEME_VALUES or mode == self._settings.general.theme:
            return
        self._settings.general.theme = mode
        self._settings.request_save()
        self.themeModeChanged.emit()
        self._apply_theme()

    themeMode = Property(str, _get_theme_mode, _set_theme_mode, notify=themeModeChanged)

    def _apply_theme(self) -> None:
        resolved = self._resolve_dark(self._settings.general.theme)
        if resolved != self._dark:
            self._dark = resolved
            self.darkModeChanged.emit()

    @Slot()
    def toggleTheme(self) -> None:
        """Быстрое переключение светлая ↔ тёмная."""
        self._set_theme_mode("light" if self._dark else "dark")

    @Slot()
    def systemThemeChanged(self) -> None:
        if self._closing:
            return
        if self._settings.general.theme == "system":
            self._apply_theme()

    def _get_accent(self) -> str:
        return self._settings.general.accent_color

    def _set_accent(self, value: str) -> None:
        if not self._closing and value and value != self._settings.general.accent_color:
            self._settings.general.accent_color = value
            self._settings.request_save()
            self.accentColorChanged.emit()

    accentColor = Property(str, _get_accent, _set_accent, notify=accentColorChanged)

    def _get_accent_mode(self) -> str:
        return self._settings.general.accent_mode

    def _set_accent_mode(self, value: str) -> None:
        if self._closing:
            return
        # Проверка здесь, а не только в модели: pydantic смотрит поля при
        # чтении файла, а присваивание из QML прошло бы мимо неё.
        if value not in ACCENT_MODE_VALUES:
            log.warning("Неизвестный режим акцента: %s", value)
            return
        if value != self._settings.general.accent_mode:
            self._settings.general.accent_mode = value
            self._settings.request_save()
            self.accentColorChanged.emit()

    accentMode = Property(str, _get_accent_mode, _set_accent_mode, notify=accentColorChanged)

    def _get_pulse(self) -> float:
        return self._settings.general.accent_pulse_seconds

    def _set_pulse(self, value: float) -> None:
        if self._closing:
            return
        seconds = max(PULSE_SECONDS_MIN, min(PULSE_SECONDS_MAX, float(value)))
        if abs(seconds - self._settings.general.accent_pulse_seconds) > 0.01:
            self._settings.general.accent_pulse_seconds = seconds
            self._settings.request_save()
            self.accentColorChanged.emit()

    accentPulseSeconds = Property(
        float, _get_pulse, _set_pulse, notify=accentColorChanged
    )

    # ------------------------------------------------------------ навигация

    def _get_page(self) -> int:
        return self._current_page

    def _set_page(self, index: int) -> None:
        if index != self._current_page and 0 <= index < PAGE_COUNT:
            from mediadl.services.diagnostics import record_action

            record_action(f"navigate.{PAGE_ROUTES[index]}")
            self._current_page = index
            self.currentPageChanged.emit()

    currentPage = Property(int, _get_page, _set_page, notify=currentPageChanged)

    @Property(str, notify=currentPageChanged)
    def currentRoute(self) -> str:
        return PAGE_ROUTES[self._current_page]

    @Slot(int)
    def navigate(self, index: int) -> None:
        self._set_page(index)

    @Slot(str)
    def navigateTo(self, route: str) -> None:
        """Открыть именованный раздел, не привязывая QML к его номеру."""
        index = PAGE_INDEX.get(route)
        if index is None:
            log.warning("Неизвестный раздел: %s", route)
            return
        self._set_page(index)

    # ------------------------------------------------------------ сведения

    @Property(str, constant=True)
    def appVersion(self) -> str:
        return __version__

    @Property(str, constant=True)
    def appFullVersion(self) -> str:
        """Версия с номером сборки — по ней видно, что именно у пользователя."""
        return full_version()

    @Property(str, constant=True)
    def buildNumber(self) -> str:
        return BUILD_NUMBER

    @Property(str, constant=True)
    def buildDate(self) -> str:
        return BUILD_DATE

    @Property(bool, constant=True)
    def releaseNotesAvailable(self) -> bool:
        return self._release_note is not None

    @Property(str, constant=True)
    def releaseNotesTitle(self) -> str:
        return self._release_note.title if self._release_note else ""

    @Property(str, constant=True)
    def releaseNotesBody(self) -> str:
        return self._release_note.body if self._release_note else ""

    @Property(str, constant=True)
    def releaseNotesStyle(self) -> str:
        return self._release_note.style if self._release_note else ""

    @Property(str, constant=True)
    def releaseNotesDate(self) -> str:
        return self._release_note.date if self._release_note else ""

    @Property(bool, notify=startupDialogsChanged)
    def startupDialogsPending(self) -> bool:
        return self._startup_dialogs_pending

    def _startup_dialog_presented(self) -> None:
        # Emitted after the synchronous QML open: the visible AppDialog then
        # owns the modal blocker. Before that, a settings commit may still be
        # pending and achievement notifications must not race the first frame.
        if self._startup_dialogs_pending:
            self._startup_dialogs_pending = False
            self.startupDialogsChanged.emit()

    def request_release_notes_if_needed(self) -> bool:
        """Показать заметку один раз после первого кадра новой версии."""
        note = self._release_note
        if (self._closing or self._release_note_save is not None or note is None
                or self._settings.general.release_notes_seen_version == note.version):
            return False
        # Отмечаем до показа: авария уже внутри открытого окна не должна
        # превращать его в вечное приветствие при каждом запуске.
        previous = self._settings.general.release_notes_seen_version
        self._settings.general.release_notes_seen_version = note.version
        revision = self._settings.request_save()
        if revision < 0:
            self._settings.general.release_notes_seen_version = previous
            return False
        if revision == 0:
            self.releaseNotesRequested.emit()
            self._startup_dialog_presented()
        else:
            self._release_note_save = (revision, previous, note.version)
        return True

    @Slot(int)
    def _on_settings_committed(self, revision: int) -> None:
        pending = self._release_note_save
        if self._closing or pending is None or revision < pending[0]:
            return
        self._release_note_save = None
        if self._settings.general.release_notes_seen_version == pending[2]:
            self.releaseNotesRequested.emit()
        self._startup_dialog_presented()

    @Slot(int)
    def _on_settings_failed(self, revision: int) -> None:
        pending, store = self._release_note_save, self._settings_store
        if (self._closing or pending is None or store is None
                or revision < pending[0] or revision < store.revision):
            return
        self._release_note_save = None
        if self._settings.general.release_notes_seen_version == pending[2]:
            self._settings.general.release_notes_seen_version = pending[1]
        self.requestDeckyPluginIfNeeded()

    @Slot()
    def openReleaseNotes(self) -> None:
        """Открыть текущую заметку вручную по клику на номер версии."""
        if self._release_note is not None:
            self.releaseNotesRequested.emit()

    # ------------------------------------------------------------ Decky Loader

    def _decky_offer_detail(self) -> str:
        offer = self._decky_offer
        if offer is None:
            return ""
        # Номер плагина совпадает с номером Linux-версии AppImage: без «было →
        # стало» это окно сразу после обновления приложения выглядит повтором
        # того же обновления (Steam Deck, 10.10.2026).
        if offer.update:
            versions = (
                f"Плагин MDA для Gaming Mode: установлен {offer.installed_version}, "
                f"в приложении — {offer.version}. Само приложение уже обновлено; "
            )
            action = "обновить"
        else:
            versions = f"Плагин MDA для Gaming Mode {offer.version} ещё не установлен. "
            action = "установить"
        return (
            f"{versions}MDA может {action} его через Decky Loader сама — скачивать "
            "архив и включать режим разработчика не нужно."
        )

    @Property(str, notify=deckyPluginStateChanged)
    def deckyPluginState(self) -> str:
        return self._decky_state

    @Property(str, notify=deckyPluginStateChanged)
    def deckyPluginDetail(self) -> str:
        return self._decky_detail

    @Property(bool, notify=deckyPluginStateChanged)
    def deckyPluginIsUpdate(self) -> bool:
        return bool(self._decky_offer and self._decky_offer.update)

    @Property(bool, notify=deckyPluginStateChanged)
    def deckyPluginIsReinstall(self) -> bool:
        return self._decky_reinstall

    @Property(bool, notify=deckyPluginStateChanged)
    def deckyPluginInstalled(self) -> bool:
        return self._decky_installed

    @Property(bool, notify=deckyPluginStateChanged)
    def deckyPluginBusy(self) -> bool:
        return self._decky_state in {"installing", "removing"}

    @Slot(result=bool)
    def requestDeckyPluginIfNeeded(self) -> bool:
        """Показать предложение только один раз за этот запуск."""
        if self._decky_state != "offered":
            self._startup_dialog_presented()
            return False
        offer = self._decky_offer
        if offer is not None:
            log.info(
                "Предложен плагин Decky: установлен %s, в приложении %s",
                offer.installed_version or "нет", offer.version,
            )
        self.deckyPluginOfferRequested.emit()
        self._startup_dialog_presented()
        return True

    @Slot()
    def laterDeckyPlugin(self) -> None:
        if self._decky_state == "offered":
            log.info("Установка плагина Decky отложена")
            self._decky_state = "hidden"
            self.deckyPluginStateChanged.emit()

    @Slot()
    def requestDeckyPluginReinstall(self) -> None:
        """Повторить установку по явному выбору человека, даже если версии равны."""
        if self._closing or not self._decky_installed or self.deckyPluginBusy or self._decky_management is None:
            return
        self._decky_offer = self._decky_management
        self._decky_reinstall = True
        self._decky_state = "offered"
        self._decky_detail = "MDA повторно установит встроенный плагин через Decky Loader."
        self.deckyPluginStateChanged.emit()
        self.deckyPluginOfferRequested.emit()

    @Slot()
    def installDeckyPlugin(self) -> None:
        offer = self._decky_offer
        if self._closing or offer is None or self.deckyPluginBusy:
            return
        operation = self._decky_operation = object()
        reinstall = self._decky_reinstall
        self._decky_state = "installing"
        self._decky_detail = "Передаём встроенный плагин Decky Loader…"
        self.deckyPluginStateChanged.emit()

        def work(stop: threading.Event) -> None:
            try:
                if reinstall and decky_install.managed_plugin(offer.homebrew):
                    decky_install.reinstall_plugin(offer, stop=stop)
                else:
                    decky_install.install_plugin(
                        decky_install.DeckyOffer(
                            offer.archive, offer.homebrew, offer.version,
                            "" if reinstall else offer.installed_version,
                        ), stop=stop,
                    )
            except Exception as exc:
                if stop.is_set():
                    return
                log.error("Плагин Decky не установлен: %s", exc, exc_info=True)
                self._deckyPluginFinished.emit(operation, False, str(exc))
            else:
                # Decky confirms files, not replacement of Steam's loaded JS.
                self._deckyPluginFinished.emit(
                    operation, True,
                    "Плагин MDA установлен. Перезапустите Steam, чтобы применить изменения.",
                )

        if not self._closing and self._decky_operation is operation:
            self._decky_jobs.submit(work)

    @Slot(object, bool, str)
    def _finish_decky_install(self, operation: object, success: bool, detail: str) -> None:
        if self._closing or self._decky_operation is not operation:
            return
        self._decky_operation = None
        self._decky_state = "installed" if success else "failed"
        self._decky_detail = detail
        self._decky_installed = bool(
            self._decky_management is not None
            and decky_install.managed_plugin(self._decky_management.homebrew)
        )
        self.deckyPluginStateChanged.emit()

    @Slot()
    def uninstallDeckyPlugin(self) -> None:
        """Удалить только наш плагин через Decky, не блокируя окно приложения."""
        offer = self._decky_management
        if self._closing or offer is None or not self._decky_installed or self.deckyPluginBusy:
            return
        operation = self._decky_operation = object()
        self._decky_state = "removing"
        self._decky_detail = "Удаляем плагин MDA из Decky Loader…"
        self.deckyPluginStateChanged.emit()

        def work(stop: threading.Event) -> None:
            try:
                decky_install.uninstall_plugin(offer.homebrew, stop=stop)
            except Exception as exc:
                if stop.is_set():
                    return
                log.error("Плагин Decky не удалён: %s", exc, exc_info=True)
                self._deckyPluginRemoved.emit(operation, False, str(exc))
            else:
                self._deckyPluginRemoved.emit(operation, True, "Плагин MDA удалён из Decky Loader.")

        if not self._closing and self._decky_operation is operation:
            self._decky_jobs.submit(work)

    @Slot(object, bool, str)
    def _finish_decky_uninstall(self, operation: object, success: bool, detail: str) -> None:
        if self._closing or self._decky_operation is not operation:
            return
        self._decky_operation = None
        self._decky_state = "removed" if success else "remove_failed"
        self._decky_detail = detail
        if success:
            self._decky_installed = False
            self._decky_offer = None
            self._decky_reinstall = False
        self.deckyPluginStateChanged.emit()

    def seal_shutdown(self) -> None:
        self._closing = True

    def shutdown(self) -> None:
        if self._shutdown_started:
            return
        self._shutdown_started = True
        self.seal_shutdown()
        self._release_note_save = None
        self._decky_operation = None
        self._decky_jobs.shutdown()

    @Property(str, constant=True)
    def ytdlpVersion(self) -> str:
        return self._boot.ytdlp_version_text

    @Property(str, notify=ffmpegAvailabilityChanged)
    def ffmpegPath(self) -> str:
        return str(self._boot.ffmpeg_path) if self._boot.ffmpeg_path else ""

    @Property(bool, notify=ffmpegAvailabilityChanged)
    def ffmpegAvailable(self) -> bool:
        return self._boot.ffmpeg_available

    @Slot()
    def toolsChanged(self) -> None:
        """Пути к внешним программам перечитаны — обновить интерфейс."""
        self.ffmpegAvailabilityChanged.emit()

    @Property(str, notify=ffmpegAvailabilityChanged)
    def missingComponents(self) -> str:
        """Чего не хватает из поставки. Пустая строка — всё на месте."""
        from mediadl.services import components

        return components.describe_missing()

    @Property(str, constant=True)
    def legalNotice(self) -> str:
        return LEGAL_NOTICE

    @Property(bool, constant=True)
    def isPortable(self) -> bool:
        return paths.is_portable()

    @Property(str, constant=True)
    def removableMediaUrl(self) -> str:
        """Первый подключённый накопитель для диалогов выбора папки."""
        media = paths.removable_media_dirs()
        if not media:
            return ""
        from PySide6.QtCore import QUrl

        return QUrl.fromLocalFile(str(media[0])).toString()

    @Property(str, constant=True)
    def pythonVersion(self) -> str:
        return sys.version.split()[0]

    @Property("QStringList", constant=True)
    def startupWarnings(self) -> list[str]:
        """Предупреждения запуска для всплывающих карточек.

        Отсутствие FFmpeg сюда не входит: о недостающих компонентах
        говорит отдельная карточка «переустановите приложение». Сравнение
        по имени, а не по куску текста — иначе правка слов оставила бы
        предупреждение на экране, как уже было.
        """
        return [warning for warning in self._boot.warnings if warning is not NO_FFMPEG_WARNING]

    # ------------------------------------------------------------ системные действия

    @Slot(str, result=bool)
    def openPath(self, path: str) -> bool:
        """Открыть файл или папку системным обработчиком."""
        if not path:
            return False
        target = Path(path)
        if not target.exists():
            log.warning("Путь не найден: %s", target)
            return False
        try:
            if sys.platform == "win32":
                os.startfile(str(target))
            else:
                processes.launch_detached(["xdg-open", str(target)])
        except OSError as exc:
            log.error("Не удалось открыть путь: %s", exc)
            return False
        return True

    @Slot(str, result=bool)
    def revealInExplorer(self, path: str) -> bool:
        """Открыть папку и выделить файл."""
        if not path:
            return False
        target = Path(path)
        if not target.exists():
            parent = target.parent
            return self.openPath(str(parent)) if parent.exists() else False
        if os.name != "nt":
            # Ответ ждут в своём потоке, а честное «нет» дать можно сразу:
            # без обеих программ открыть папку нечем.
            if not (shutil.which("dbus-send") or shutil.which("xdg-open")):
                log.error("Нечем открыть папку: нет ни dbus-send, ни xdg-open")
                return False
            threading.Thread(
                target=_show_in_file_manager, args=(target,), name="reveal", daemon=True
            ).start()
            return True
        try:
            # Аргументы передаются списком — строка пользователя не попадает в shell.
            subprocess.run(["explorer", "/select,", str(target)], check=False)
        except OSError as exc:
            log.error("Не удалось открыть проводник: %s", exc)
            return False
        return True

    @Slot(result=bool)
    def openLogsFolder(self) -> bool:
        return self.openPath(str(paths.logs_dir()))

    @Slot(int, result=str)
    def readLogTail(self, lines: int = 500) -> str:
        return app_logging.read_log_tail(lines)

    @Slot(str, result=str)
    def toLocalFile(self, url: str) -> str:
        # ``Path("")`` представляется как ``."``. Для QML пустая строка —
        # отдельное состояние («файл не выбран»), поэтому сохраняем её.
        return str(paths.local_path(url)) if url else ""

    @Slot(str, result=str)
    def toFileUrl(self, path: str) -> str:
        from PySide6.QtCore import QUrl

        if not path:
            return ""
        if path.startswith(("http://", "https://", "file:", "qrc:", "data:")):
            return path
        return QUrl.fromLocalFile(path).toString()


def _show_in_file_manager(target: Path) -> None:
    """Выделить файл в файловом менеджере вне Windows; не вышло — открыть папку.

    Выделять умеет только сам файловый менеджер, и спросить его можно по
    D-Bus: ``org.freedesktop.FileManager1`` понимают Dolphin, Nautilus, Nemo
    и Thunar. Ответа ждём в своём потоке — менеджер может ещё только
    запускаться. Адрес файла идёт закодированным: запятая в имени разбила
    бы список dbus-send на два файла.
    """
    try:
        done = subprocess.run(
            [
                "dbus-send", "--session", "--print-reply", "--reply-timeout=5000",
                "--dest=org.freedesktop.FileManager1", "/org/freedesktop/FileManager1",
                "org.freedesktop.FileManager1.ShowItems",
                f"array:string:{target.absolute().as_uri()}", "string:",
            ],
            capture_output=True,
            timeout=10,
            check=False,
            env=processes.foreign_env(),
        )
        if done.returncode == 0:
            return
        log.info("Файловый менеджер не выделил файл: %s",
                 done.stderr.decode("utf-8", "replace").strip()[:200])
    except (OSError, subprocess.SubprocessError) as exc:
        log.info("Файловый менеджер по D-Bus недоступен: %s", exc)
    try:
        processes.launch_detached(["xdg-open", str(target.parent)])
    except OSError as exc:
        log.error("Не удалось открыть папку: %s", exc)
