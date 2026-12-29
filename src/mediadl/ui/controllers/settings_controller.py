"""Контроллер экрана настроек."""

from __future__ import annotations

import contextlib
import json
import logging
import os
import subprocess
import sys
from pathlib import Path
from threading import Event
from typing import TYPE_CHECKING, Any

from PySide6.QtCore import (
    Property,
    QObject,
    QTimer,
    Signal,
    Slot,
)

from mediadl import APP_NAME
from mediadl.app import single_instance
from mediadl.config.defaults import (
    ACCENT_MODES,
    AUDIO_BITRATES,
    AUDIO_FORMATS,
    BROWSERS,
    CLOSE_ACTIONS,
    CONFLICT_POLICIES,
    HARDWARE_ENCODERS,
    HOTKEY_ACTIONS,
    LANGUAGES,
    LOG_LEVELS,
    SUBTITLE_FORMATS,
    THEMES,
    VIDEO_CONTAINERS,
)
from mediadl.config.settings import (
    AUTO_HIDE_PAUSE_MAX_SECONDS,
    AUTO_HIDE_PAUSE_MIN_SECONDS,
    AppSettings,
)
from mediadl.media.hardware_encoder import detector_for
from mediadl.services import cleanup, component_update, installer
from mediadl.services import cookies as cookies_service
from mediadl.services.cleanup import cache_report, clear_all_caches
from mediadl.services.cookies import CookieService
from mediadl.ui.controllers.background import LatestJob
from mediadl.utils import desktop_entry, paths, processes
from mediadl.utils.formatting import format_size
from mediadl.utils.logging import set_level
from mediadl.watch import hotkeys, local_copy, personal_video

if TYPE_CHECKING:
    from mediadl.app.bootstrap import BootstrapResult
    from mediadl.services.settings_persistence import SettingsPersistence

log = logging.getLogger(__name__)

_AUTOSTART_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
_AUTOSTART_NAME = "MDA"

# Запись прежнего имени приложения. Она указывает на снятый обновлением
# файл, и Windows при каждом входе показывала бы ошибку запуска.
_LEGACY_AUTOSTART_NAME = "MediaDownloader"

# Подпись переключателя: «вместе с Windows» под Linux была бы неправдой.
AUTOSTART_LABEL = (
    "Запускать вместе с Windows" if sys.platform == "win32" else "Запускать при входе в систему"
)


class SettingsController(QObject):
    """Чтение и запись настроек из QML."""

    settingsChanged = Signal()
    themeInvalidated = Signal()
    cookieStatusChanged = Signal()
    cookieAnswerChanged = Signal()
    # Из рабочего потока проверки cookies — в поток интерфейса: номер
    # проверки, читаются ли, ответ словами, объявлять ли его уведомлением.
    _cookiesChecked = Signal(int, bool, str, bool)
    _cookieFileReady = Signal(int, object, bool, str)
    _cookieCleanupReady = Signal(int, object, object)
    hotkeysChanged = Signal()
    notice = Signal(str, str)
    encodersChanged = Signal()
    maintenanceChanged = Signal()
    _maintenanceReady = Signal(str, int, object)
    _maintenanceFailed = Signal(str, int)

    # Уйти совсем, ничего не спрашивая. Обычный выход спрашивает, свернуть
    # ли в трей; на удалении этот вопрос выглядел недоделкой — и, что хуже,
    # оставлял приложение работать. Деинсталлятор в это время не мог убрать
    # файлы, которые оно держит, и заканчивал словами «часть элементов не
    # удалось удалить».
    quitRequested = Signal()

    def __init__(
        self,
        settings: AppSettings,
        cookies: CookieService,
        boot: BootstrapResult,
        parent: QObject | None = None,
        *,
        queue: Any = None,
        settings_store: SettingsPersistence | None = None,
    ) -> None:
        super().__init__(parent)
        self._settings = settings
        self._cookies = cookies
        self._boot = boot
        # Нужна только очистке кеша: узнать, чьи временные файлы ещё в деле.
        self._queue = queue
        self._detector = detector_for(boot.ffmpeg_path)
        # Проверка cookies — запуск yt-dlp на секунды: в потоке интерфейса
        # окно замирало. Одна за раз, ответ приходит сигналом.
        self._cookie_answer = ""
        self._cookie_checking = False
        # Номер последней просьбы о cookies. Ответ проверки, заказанной до
        # смены выбора, — о прошлом: его не показываем.
        self._cookie_round = 0
        self._cookie_jobs = LatestJob(self)
        self._cookie_store = settings_store
        self._cookie_durable_file = settings.cookies.file
        self._cookie_waiting_files: dict[Path, int] = {}
        self._cookie_retired: set[Path] = set()
        self._cookie_confirmation: tuple[int, int, str] | None = None
        self._cookie_working = False
        self._cookie_cleanup_round = 0
        self._cookie_cleanup_pending = False
        self._cookie_cleanup_failed = False
        self._shutdown_started = False
        self._cookie_shutdown_timer = QTimer(self)
        self._cookie_shutdown_timer.setInterval(25)
        self._cookie_shutdown_timer.timeout.connect(self._finish_cookie_shutdown)
        self._cache_jobs = LatestJob(self)
        self._hardware_jobs = LatestJob(self)
        self._cache_sizes: dict[str, str] = {}
        self._cache_round = 0
        self._cache_cleaning = False
        self._hardware_busy = False
        self._hardware_loaded = False
        self._detected_encoders: list[dict[str, Any]] = []
        self._closing = False
        self._maintenanceReady.connect(self._on_maintenance_ready)
        self._maintenanceFailed.connect(self._on_maintenance_failed)
        self._cookiesChecked.connect(self._on_cookies_checked)
        self._cookieFileReady.connect(self._on_cookie_file_ready)
        self._cookieCleanupReady.connect(self._on_cookie_cleanup_ready)
        if settings_store is not None:
            settings_store.committed.connect(self._on_cookie_settings_saved)
            settings_store.failed.connect(self._on_cookie_settings_failed)
        self._queue_cookie_cleanup()

    # ------------------------------------------------------------ универсальный доступ

    @Slot(str, result="QVariant")
    def get(self, path: str) -> Any:
        try:
            return self._settings.get_path(path)
        except AttributeError:
            log.warning("Запрошена неизвестная настройка: %s", path)
            return None

    @Slot(str, "QVariant")
    def set(self, path: str, value: Any) -> None:
        if self._closing:
            return
        try:
            changed = self._settings.set_path(path, value)
        except AttributeError:
            log.warning("Попытка записать неизвестную настройку: %s", path)
            return

        if not changed:
            return

        self._settings.request_save()
        self.settingsChanged.emit()
        self._react(path, value)

    def _react(self, path: str, value: Any) -> None:
        """Побочные эффекты изменения конкретных настроек."""
        if path == "general.theme":
            self.themeInvalidated.emit()
        elif path == "advanced.log_level":
            set_level(str(value))
            log.info("Уровень логирования: %s", value)
        elif path == "general.autostart_with_windows":
            self._switch_autostart(bool(value))
        elif path == "video.hardware_acceleration":
            self.encodersChanged.emit()

    # ------------------------------------------------------------ быстрые свойства

    @Property(str, notify=settingsChanged)
    def downloadDirectory(self) -> str:
        return str(self._settings.general.resolved_download_dir())

    @Property(bool, notify=settingsChanged)
    def showAdvanced(self) -> bool:
        """Показывать ли расширенные строки настроек.

        Отдельным свойством, а не через ``get("general.show_advanced_settings")``:
        на него подписана каждая расширенная строка страницы, а привязка в QML
        обновляется только по сигналу свойства.
        """
        return self._settings.general.show_advanced_settings

    @Property(str, notify=settingsChanged)
    def closeAction(self) -> str:
        return self._settings.general.close_action

    @Property(bool, notify=settingsChanged)
    def showCompletionNotification(self) -> bool:
        return self._settings.general.show_completion_notification

    @Property(bool, notify=settingsChanged)
    def monitorClipboard(self) -> bool:
        return self._settings.download.monitor_clipboard

    @Property("QVariantMap", notify=settingsChanged)
    def values(self) -> dict[str, Any]:
        """Все настройки одним словарём — QML читает их напрямую."""
        return self._settings.model_dump(mode="json")

    @Property(int, constant=True)
    def autoHidePauseMinSeconds(self) -> int:
        return AUTO_HIDE_PAUSE_MIN_SECONDS

    @Property(int, constant=True)
    def autoHidePauseMaxSeconds(self) -> int:
        return AUTO_HIDE_PAUSE_MAX_SECONDS

    @Property(str, constant=True)
    def autostartLabel(self) -> str:
        return AUTOSTART_LABEL

    # ------------------------------------------------------------ справочники

    @Property("QVariantList", constant=True)
    def containerChoices(self) -> list[dict[str, str]]:
        return _pairs(VIDEO_CONTAINERS)

    @Property("QVariantList", constant=True)
    def audioFormatChoices(self) -> list[dict[str, str]]:
        return _pairs(AUDIO_FORMATS)

    @Property("QVariantList", constant=True)
    def audioBitrateChoices(self) -> list[dict[str, str]]:
        return _pairs(AUDIO_BITRATES)

    @Property("QVariantList", constant=True)
    def hardwareChoices(self) -> list[dict[str, str]]:
        return _pairs(HARDWARE_ENCODERS)

    @Property("QVariantList", constant=True)
    def browserChoices(self) -> list[dict[str, str]]:
        """Только те браузеры, которые на этой машине есть.

        Список из девяти, восьми из которых у человека нет, — это не
        выбор, а угадайка: он ткнёт в первый попавшийся и получит отказ
        уже в середине загрузки.
        """
        installed = set(cookies_service.installed_browsers())
        return _pairs(
            tuple(
                (value, label) for value, label in BROWSERS
                if not value or value in installed
            )
        )

    @Property("QVariantList", constant=True)
    def conflictChoices(self) -> list[dict[str, str]]:
        return _pairs(CONFLICT_POLICIES)

    @Property("QVariantList", constant=True)
    def closeChoices(self) -> list[dict[str, str]]:
        return _pairs(CLOSE_ACTIONS)

    @Property("QVariantList", constant=True)
    def themeChoices(self) -> list[dict[str, str]]:
        return _pairs(THEMES)

    @Property("QVariantList", constant=True)
    def languageChoices(self) -> list[dict[str, str]]:
        return _pairs(LANGUAGES)

    @Property("QVariantList", constant=True)
    def subtitleFormatChoices(self) -> list[dict[str, str]]:
        return _pairs(SUBTITLE_FORMATS)

    @Property("QVariantList", constant=True)
    def accentModeChoices(self) -> list[dict[str, str]]:
        return _pairs(ACCENT_MODES)

    @Property("QStringList", constant=True)
    def logLevels(self) -> list[str]:
        return list(LOG_LEVELS)

    # ------------------------------------------------------------ папка загрузок

    @Slot(str, result=bool)
    def setDownloadDirectory(self, path: str) -> bool:
        if self._closing or not path.strip():
            return False

        directory = paths.local_path(path)
        try:
            directory.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            self.notice.emit(f"Не удалось создать папку: {exc}", "error")
            return False

        if not os.access(directory, os.W_OK):
            self.notice.emit("Нет прав на запись в выбранную папку", "error")
            return False

        self._settings.general.download_directory = str(directory)
        self._settings.request_save()
        self.settingsChanged.emit()
        self.notice.emit("Папка загрузок изменена", "success")
        return True

    # ------------------------------------------------------------ горячие клавиши

    @Property("QVariantList", notify=hotkeysChanged)
    def hotkeyRows(self) -> list[dict[str, str]]:
        """Действия, их сочетания и то, что в итоге получилось занять."""
        watch = self._settings.watch
        return [
            {"action": action, "label": label, "combination": getattr(watch, field)}
            for action, field, label, _short in HOTKEY_ACTIONS
        ]

    @Slot(int, int, result=str)
    def formatHotkey(self, key: int, modifiers: int) -> str:
        """Нажатие в окне настроек → строка сочетания. Пусто — так нельзя."""
        return hotkeys.from_qt(key, modifiers)

    @Slot(str, str, result=str)
    def setHotkey(self, action: str, combination: str) -> str:
        """Назначить сочетание действию. Возвращает ответ человеку.

        Часть сочетаний занята чужими программами — у одного из трёх
        участников вечера четырьмя из семи распоряжался кто-то другой, и
        выбора у него не было никакого.
        """
        if self._closing:
            return ""
        field = next((f for a, f, _l, _s in HOTKEY_ACTIONS if a == action), "")
        if not field:
            return "Неизвестное действие"

        text = combination.strip()
        try:
            hotkeys.parse_hotkey(text)
        except hotkeys.HotkeyError as error:
            return str(error)

        watch = self._settings.watch
        for other, other_field, label, _short in HOTKEY_ACTIONS:
            if other != action and getattr(watch, other_field).lower() == text.lower():
                return f"Это сочетание уже занято действием «{label}»"

        setattr(watch, field, text)
        self._settings.request_save()
        self.hotkeysChanged.emit()
        self.settingsChanged.emit()
        log.info("Сочетание для «%s»: %s", action, text)
        return ""

    # ------------------------------------------------------------ cookies

    @Property(str, notify=cookieStatusChanged)
    def cookieStatus(self) -> str:
        return self._cookies.status().summary

    @Property(bool, notify=cookieStatusChanged)
    def hasCookies(self) -> bool:
        return self._cookies.has_cookies

    @Property(str, notify=cookieAnswerChanged)
    def cookieAnswer(self) -> str:
        return self._cookie_answer

    @Property(bool, notify=cookieAnswerChanged)
    def cookieChecking(self) -> bool:
        return self._cookie_checking

    @Slot(str, result=bool)
    def setCookieBrowser(self, browser: str) -> bool:
        if self._closing:
            return False
        before = (self._settings.cookies.browser, self._settings.cookies.file)
        ok, message, revision = self._cookies.choose_browser(browser)
        if not ok:
            self.notice.emit(message, "warning")
            return False
        if revision < 0:
            self._settings.cookies.browser, self._settings.cookies.file = before
            self.notice.emit("Не удалось сохранить выбор cookies", "error")
            return False
        number = self._forget_pending_check()
        if self._closing or number != self._cookie_round:
            return True
        self._retire_cookie_file(before[1])
        if revision == 0:
            self._cookie_durable_file = ""
        self.cookieStatusChanged.emit()
        if self._closing or number != self._cookie_round:
            return True
        self.settingsChanged.emit()
        if self._closing or number != self._cookie_round:
            return True
        chosen = self._settings.cookies.browser
        if chosen:
            # Отказ проверки здесь не ошибка приложения, а положение дел:
            # браузер открыт или шифрует cookies по-новому. Выбор при этом
            # остаётся — человек закроет браузер, и всё заработает.
            self._check_in_background(chosen, announce=True)
            return True
        self._cookie_confirmation = (
            self._cookie_round, revision, cookies_service.COOKIE_DISABLED_MESSAGE,
        )
        self._cookie_checking = True
        self._set_cookie_answer("Отключаю cookies…")
        self._queue_cookie_cleanup()
        return True

    @Slot(str, result=bool)
    def setCookieFile(self, url: str) -> bool:
        """Accept an import request; success is announced only after its ACK."""
        if self._closing:
            return False
        if len(self._cookie_waiting_files) >= 32 or len(self._cookie_retired) >= 64:
            self.notice.emit("Дождитесь сохранения предыдущего файла cookies", "warning")
            return False
        path = paths.local_path(url)
        number = self._forget_pending_check()
        if self._closing or number != self._cookie_round:
            return True
        target = self._cookies.new_file_target()
        self._cookie_working = True
        self._cookie_checking = True

        def work(stop: Event) -> None:
            try:
                ok, message = cookies_service.copy_cookie_file(
                    path, target, cancelled=stop.is_set,
                )
            except Exception:
                log.exception("Импорт cookies сорвался")
                ok, message = False, "Не удалось импортировать cookies"
            self._cookieFileReady.emit(number, target, ok, message)

        self._cookie_jobs.submit(work)
        self._set_cookie_answer("Читаю файл cookies…")
        return True

    @Slot(result=bool)
    def forgetCookies(self) -> bool:
        return self.setCookieBrowser("")

    @Slot()
    def checkCookies(self) -> None:
        """Проверить выбранный источник cookies прямо сейчас; ответ — в `cookieAnswer`."""
        if self._closing or self._cookie_working:
            return
        status = self._cookies.status()
        if status.file:
            number = self._forget_pending_check()
            if self._closing or number != self._cookie_round:
                return
            source = Path(status.file)
            self._cookie_working = True
            self._cookie_checking = True

            def work(stop: Event) -> None:
                if stop.is_set():
                    return
                try:
                    exists = source.is_file()
                except OSError:
                    log.warning("Не удалось проверить локальный файл cookies")
                    exists = False
                message = (
                    "Файл cookies на месте" if exists
                    else "Файл cookies пропал — выберите его заново"
                )
                self._cookiesChecked.emit(number, exists, message, False)

            self._cookie_jobs.submit(work)
            self._set_cookie_answer("Проверяю файл cookies…")
        elif not status.browser:
            # Слова про «не используются» знает сама служба cookies.
            self._set_cookie_answer(status.summary)
        else:
            self._check_in_background(status.browser, announce=False)

    def _check_in_background(self, browser: str, *, announce: bool) -> None:
        if self._closing:
            return
        self._cookie_round += 1
        number = self._cookie_round
        payload = self._settings.model_dump_json()
        self._cookie_working = True
        self._cookie_checking = True

        def work(stop: Event) -> None:
            try:
                works, message = self._cookies.check_browser(
                    browser, cancelled=stop.is_set, settings_payload=payload,
                )
            except Exception:
                log.exception("Проверка cookies браузера %s сорвалась", browser)
                works, message = False, "Проверить cookies не удалось — подробности в журнале"
            self._cookiesChecked.emit(number, works, message, announce)

        self._cookie_jobs.submit(work)
        self._set_cookie_answer(f"Читаю cookies браузера {browser}…")

    def _forget_pending_check(self, *, announce: bool = True) -> int:
        """Выбор cookies сменился: ответ идущей проверки — уже о прошлом."""
        self._cookie_round += 1
        number = self._cookie_round
        self._cookie_jobs.cancel()
        self._cookie_working = False
        self._cookie_confirmation = None
        if self._cookie_checking:
            self._cookie_checking = False
            self._cookie_answer = ""
            if announce:
                self.cookieAnswerChanged.emit()
        return number

    def seal_shutdown(self) -> None:
        """Close admission before signals; final cleanup belongs to shutdown."""
        if self._closing:
            return
        self._closing = True
        self._forget_pending_check(announce=False)

    def shutdown(self) -> None:
        self.seal_shutdown()
        if self._shutdown_started:
            return
        self._shutdown_started = True
        self._cache_jobs.shutdown()
        self._hardware_jobs.shutdown()
        self._cookie_shutdown_timer.start()
        self._queue_cookie_cleanup()

    @property
    def drained(self) -> bool:
        return (
            self._shutdown_started and not self._cookie_shutdown_timer.isActive()
            and not self._cookie_cleanup_pending and self._cookie_jobs.idle
            and self._cache_jobs.idle and self._hardware_jobs.idle
        )

    @property
    def cookieCleanupFailed(self) -> bool:
        return self._cookie_cleanup_failed

    def _cookie_keep(self) -> frozenset[Path]:
        # Pending settings bytes can still become durable after a newer
        # selection. Keep those paths until the serial settings ACK passes them.
        keep = set(self._cookie_waiting_files)
        for value in (self._settings.cookies.file, self._cookie_durable_file):
            if value:
                keep.add(Path(value))
        return frozenset(keep)

    def _retire_cookie_file(self, file: str | Path) -> None:
        if file and cookies_service.managed_cookie_file(Path(file), self._cookies.store):
            self._cookie_retired.add(Path(file))

    def _queue_cookie_cleanup(self) -> None:
        if self._cookie_working:
            return
        self._cookie_cleanup_round += 1
        number = self._cookie_cleanup_round
        self._cookie_cleanup_pending = True
        store, retired, keep = self._cookies.store, tuple(self._cookie_retired), self._cookie_keep()

        def work(_stop: Event) -> None:
            # Purge is an obligation. A newer check/import may supersede a
            # queued request, but cannot interrupt an already started cleanup.
            try:
                removed, failed = cookies_service.clean_cookie_files(store, retired, keep)
            except Exception:
                log.exception("Очистка локальных копий cookies сорвалась")
                removed, failed = (), retired
            self._cookieCleanupReady.emit(number, removed, failed)

        self._cookie_jobs.submit(work)

    @Slot(int, object, bool, str)
    def _on_cookie_file_ready(self, number: int, target: Path, ok: bool, message: str) -> None:
        if self._closing or number != self._cookie_round:
            self._retire_cookie_file(target)
            if not self._cookie_working:
                self._queue_cookie_cleanup()
            return
        self._cookie_working = False
        self._cookie_checking = False
        if not ok:
            self._set_cookie_answer(message)
            if not self._closing and number == self._cookie_round:
                self.notice.emit(message or "Импорт cookies отменён", "error")
            self._retire_cookie_file(target)
            self._queue_cookie_cleanup()
            return
        before = (self._settings.cookies.browser, self._settings.cookies.file)
        revision = self._cookies.use_file(target)
        if revision < 0:
            self._settings.cookies.browser, self._settings.cookies.file = before
            self._retire_cookie_file(target)
            self._set_cookie_answer("Не удалось сохранить выбор cookies")
            self.notice.emit(self._cookie_answer, "error")
        else:
            self._retire_cookie_file(before[1])
            if revision:
                self._cookie_waiting_files[target] = revision
            else:
                self._cookie_durable_file = str(target)
            self._cookie_confirmation = (number, revision, message)
            self._cookie_checking = True
            self._set_cookie_answer("Сохраняю выбор cookies…" if revision else message)
            self.cookieStatusChanged.emit()
            self.settingsChanged.emit()
        self._queue_cookie_cleanup()

    @Slot(int, object, object)
    def _on_cookie_cleanup_ready(
        self, number: int, removed: tuple[Path, ...], failed: tuple[Path, ...],
    ) -> None:
        self._cookie_retired.difference_update(removed)
        self._cookie_retired.update(failed)
        self._cookie_cleanup_failed = bool(failed)
        if number != self._cookie_cleanup_round:
            return
        self._cookie_cleanup_pending = False
        if not self._closing:
            if failed:
                self.notice.emit("Не удалось удалить старую копию cookies", "warning")
            self._announce_cookie_confirmation()

    def _announce_cookie_confirmation(self) -> None:
        pending = self._cookie_confirmation
        if pending is None or self._closing or self._cookie_cleanup_pending:
            return
        number, revision, message = pending
        if number != self._cookie_round:
            return
        if revision and (
            self._cookie_store is None or self._cookie_store.durable_revision < revision
        ):
            return
        self._cookie_confirmation = None
        self._cookie_checking = False
        self._set_cookie_answer(message)
        if not self._closing and number == self._cookie_round and not self._cookie_cleanup_failed:
            self.notice.emit(message, "success")

    @Slot(int)
    def _on_cookie_settings_saved(self, revision: int) -> None:
        assert self._cookie_store is not None
        snapshot = self._cookie_store.durable_snapshot
        if snapshot is None:
            return
        self._cookie_durable_file = str(json.loads(snapshot.payload)["cookies"]["file"])
        for path, requested in tuple(self._cookie_waiting_files.items()):
            if requested <= revision:
                del self._cookie_waiting_files[path]
                if str(path) != self._cookie_durable_file:
                    self._retire_cookie_file(path)
        self._queue_cookie_cleanup()

    @Slot(int)
    def _on_cookie_settings_failed(self, revision: int) -> None:
        pending = self._cookie_confirmation
        if pending is not None and pending[1] == revision and not self._closing:
            self._cookie_confirmation = None
            self._cookie_checking = False
            message = "Не удалось сохранить выбор cookies"
            self._set_cookie_answer(message)
            if pending[0] == self._cookie_round and not self._closing:
                self.notice.emit(message, "error")

    def _finish_cookie_shutdown(self) -> None:
        if self._cookie_cleanup_pending or not self._cookie_jobs.idle:
            return
        if self._cookie_store is not None and not self._cookie_store.drained:
            return
        if self._cookie_waiting_files:
            # A physically drained settings writer can no longer publish a
            # superseded snapshot. Retire its file even if the final write
            # failed; current and actually durable files remain protected.
            for path in self._cookie_waiting_files:
                self._retire_cookie_file(path)
            self._cookie_waiting_files.clear()
            self._queue_cookie_cleanup()
            return
        self._cookie_shutdown_timer.stop()
        self._cookie_jobs.shutdown()

    @Slot(int, bool, str, bool)
    def _on_cookies_checked(self, number: int, works: bool, message: str, announce: bool) -> None:
        if self._closing or number != self._cookie_round:
            # Человек успел выбрать другой браузер или файл: старый ответ
            # перебил бы свежий — и словами, и уведомлением.
            return
        self._cookie_working = False
        self._cookie_checking = False
        self._set_cookie_answer(message)
        self.cookieStatusChanged.emit()
        if announce and not self._closing and number == self._cookie_round:
            self.notice.emit(message, "success" if works else "warning")
        self._queue_cookie_cleanup()

    def _set_cookie_answer(self, text: str) -> None:
        self._cookie_answer = text
        self.cookieAnswerChanged.emit()

    # ------------------------------------------------------------ аппаратное ускорение

    @Property("QVariantList", notify=encodersChanged)
    def detectedEncoders(self) -> list[dict[str, Any]]:
        if not self._boot.ffmpeg_available:
            return []
        if not self._hardware_loaded:
            self._hardware_loaded = True
            self._start_hardware_check(test=False)
        return self._detected_encoders

    @Property(bool, notify=maintenanceChanged)
    def hardwareChecking(self) -> bool:
        return self._hardware_busy

    @Property(bool, notify=maintenanceChanged)
    def cacheCleaning(self) -> bool:
        return self._cache_cleaning

    @Slot(result=str)
    def testHardwareEncoder(self) -> str:
        """Проверить выбранный энкодер и вернуть сообщение для пользователя."""
        if self._closing:
            return ""
        if not self._boot.ffmpeg_available:
            self.notice.emit("FFmpeg не найден — проверка невозможна", "warning")
            return "FFmpeg не найден — проверка невозможна"

        if self._hardware_busy:
            return "Проверка уже идёт"
        self._start_hardware_check(test=True)
        return "Проверяю энкодер…"

    def _start_hardware_check(self, *, test: bool) -> None:
        if self._closing:
            return
        preference = self._settings.video.hardware_acceleration
        self._hardware_busy = True
        self.maintenanceChanged.emit()

        def work(stop: Event) -> None:
            try:
                rows = [
                    {"kind": cap.kind, "label": cap.label, "available": cap.available}
                    for cap in self._detector.detect(stop=stop)
                ]
                message = ""
                if test and not stop.is_set():
                    encoder, warning = self._detector.resolve(preference, "h264", stop=stop)
                    message = warning or f"Будет использоваться энкодер: {encoder}"
                if not stop.is_set():
                    self._maintenanceReady.emit("hardware", 0, (rows, message, preference))
            except Exception:
                if not stop.is_set():
                    log.exception("Проверка аппаратного энкодера сорвалась")
                    self._maintenanceFailed.emit("hardware", 0)
        self._hardware_jobs.submit(work)

    # ------------------------------------------------------------ сведения и обслуживание

    @Property(str, constant=True)
    def ffmpegPath(self) -> str:
        return str(self._boot.ffmpeg_path) if self._boot.ffmpeg_path else "не найден"

    @Property(str, constant=True)
    def ffprobePath(self) -> str:
        return str(self._boot.ffprobe_path) if self._boot.ffprobe_path else "не найден"

    @Property(str, constant=True)
    def ytdlpVersion(self) -> str:
        return self._boot.ytdlp_version_text

    @Property(str, constant=True)
    def logPath(self) -> str:
        return str(self._boot.log_path)

    @Property(str, constant=True)
    def dataPath(self) -> str:
        return str(paths.app_data_dir())

    @Slot(result="QVariantMap")
    def cacheSizes(self) -> dict[str, str]:
        if not self._cache_cleaning and not self._closing:
            self._cache_round += 1
            number = self._cache_round
            def work(stop: Event) -> None:
                try:
                    report = cache_report(stopped=stop.is_set)
                    if not stop.is_set():
                        self._maintenanceReady.emit("sizes", number, report)
                except Exception:
                    if not stop.is_set():
                        log.exception("Размеры кеша прочитать не удалось")
                        self._maintenanceFailed.emit("sizes", number)
            self._cache_jobs.submit(work)
        return dict(self._cache_sizes)

    @Slot(result=str)
    def clearCaches(self) -> str:
        if self._cache_cleaning or self._closing:
            return "Очистка уже идёт"
        # Незавершённые загрузки и скачанный для просмотра ролик очистка
        # обходит: пользователь просит освободить место, а не уронить то,
        # что прямо сейчас качается или играет.
        keep = list(self._queue.busy_task_ids) if self._queue is not None else []
        keep.append(local_copy.copies_root().name)
        # Ролик комнаты, который докачивается прямо сейчас, пишет сюда же:
        # очистка сносила его из-под загрузки.
        keep.append(local_copy.partials_root().name)
        # Фоновое обновление компонентов тоже пишет сюда: очистка сносила
        # скачанное из-под него, и обновление молча откатывалось.
        keep.append(component_update.work_root().name)
        # Ролик, который прямо сейчас готовится для комнаты или ждёт места
        # на сервере, — тоже не мусор: какие заготовки наши, знает тот, кто
        # их делает.
        keep.extend(personal_video.own_preparations())
        self._cache_cleaning = True
        self._cache_round += 1
        number = self._cache_round
        self.maintenanceChanged.emit()

        def protected(path: Path) -> bool:
            # QueueManager owns task directories, including a new/retried
            # task created after the request. Startup sweeps its dead work.
            return (cleanup.looks_like_task_dir(path.name)
                    or cleanup.is_own(path, personal_video.UPLOAD_DIR_PREFIX))

        def work(stop: Event) -> None:
            try:
                freed = clear_all_caches(keep, protected=protected, stopped=stop.is_set)
                if not stop.is_set():
                    self._maintenanceReady.emit("clear", number, freed)
            except Exception:
                if not stop.is_set():
                    log.exception("Очистка кеша сорвалась")
                    self._maintenanceFailed.emit("clear", number)
        self._cache_jobs.submit(work)
        return "Очищаю кеш…"

    def _on_maintenance_ready(self, kind: str, number: int, value: Any) -> None:
        if self._closing or (kind != "hardware" and number != self._cache_round):
            return
        if kind == "hardware":
            self._hardware_busy = False
            self._detected_encoders, message, preference = value
            self.encodersChanged.emit()
            if message and preference == self._settings.video.hardware_acceleration:
                self.notice.emit(message, "info")
        elif kind == "clear":
            self._cache_cleaning = False
            self._cache_sizes = {}
            self.notice.emit(f"Освобождено {format_size(value)}", "success")
        elif kind == "sizes":
            self._cache_sizes = {key: format_size(size) for key, size in value.items()}
        self.maintenanceChanged.emit()

    def _on_maintenance_failed(self, kind: str, number: int) -> None:
        if self._closing or (kind != "hardware" and number != self._cache_round):
            return
        if kind == "hardware":
            self._hardware_busy = False
        elif kind == "clear":
            self._cache_cleaning = False
        self.maintenanceChanged.emit()
        self.notice.emit("Не удалось завершить операцию — подробности в журнале", "warning")

    @Slot(str, result=bool)
    def setFfmpegPath(self, path: str) -> bool:
        if self._closing:
            return False
        cleaned = str(paths.local_path(path)) if path.strip() else ""
        if cleaned and not Path(cleaned).exists():
            self.notice.emit("Указанный путь не существует", "error")
            return False
        self._settings.advanced.ffmpeg_path = cleaned
        self._settings.request_save()
        self.settingsChanged.emit()
        self.notice.emit("Путь к FFmpeg сохранён. Перезапустите приложение.", "info")
        return True

    @Slot()
    def resetSettings(self) -> None:
        if self._closing:
            return
        autostart_before = self._settings.general.autostart_with_windows
        fresh = self._settings.reset()
        for field in fresh.model_fields:
            setattr(self._settings, field, getattr(fresh, field))
        self._settings.request_save()
        self.settingsChanged.emit()
        self.themeInvalidated.emit()
        # Сброс меняет и то, что уже работает по настройкам. Без этого
        # переключатель автозапуска стоял выключенным, а запись в реестре
        # оставалась; страница клавиш показывала прежние сочетания, и
        # работали тоже прежние — до перезапуска.
        if self._settings.general.autostart_with_windows != autostart_before:
            self._switch_autostart(self._settings.general.autostart_with_windows)
        set_level(self._settings.advanced.log_level)
        self.hotkeysChanged.emit()
        self.encodersChanged.emit()
        self.notice.emit("Настройки сброшены к значениям по умолчанию", "success")

    # ------------------------------------------------------------ удаление

    @Property(bool, constant=True)
    def canUninstall(self) -> bool:
        """Есть ли что запускать. Из исходников удалять нечего."""
        return installer.uninstaller() is not None

    @Slot(bool)
    def uninstall(self, purge: bool) -> None:
        """Запустить удаление приложения и уйти с дороги.

        Кнопка нужна потому, что найти деинсталлятор человеку негде:
        установка идёт в профиль, а не в «Program Files», и в «Параметрах →
        Приложения» его ищут не все.

        Спрашивает приложение — и об удалении, и о данных, — а платформенный
        деинсталлятор работает молча. На Linux он также снимает ярлык,
        пользовательскую службу и установленный MDA-плагин Decky.

        ``purge`` — удалять ли настройки, историю и cookies. Скачанные
        файлы не трогаются никогда: они лежат в папке загрузок.
        """
        if self._closing:
            return
        program = installer.uninstaller()
        if program is None:
            self.notice.emit(
                "Удаление доступно только у установленного приложения", "warning"
            )
            return

        # Заявление «наши файлы заняты» снимается до запуска: иначе
        # деинсталлятор ответил бы нам нашим же «закройте MDA». Дождётся
        # он нас по номеру процесса — это точнее любого мьютекса.
        single_instance.stop_telling_the_installer()

        command = installer.uninstall_command(program, purge=purge, pid=os.getpid())
        try:
            # Деинсталлятор — системная оболочка: библиотеки AppImage в её
            # LD_LIBRARY_PATH могли бы не дать ей запуститься вовсе.
            subprocess.Popen(command, cwd=str(program.parent), env=processes.foreign_env())
        except OSError as error:
            log.error("Деинсталлятор не запустился: %s", error)
            self.notice.emit("Не удалось запустить удаление приложения", "error")
            return

        log.info("Запущено удаление приложения (данные %s)",
                 "удаляются" if purge else "остаются")
        self.quitRequested.emit()

    # ------------------------------------------------------------ автозапуск

    def _switch_autostart(self, enabled: bool) -> None:
        """Применить автозапуск; не вышло — вернуть переключатель к правде.

        Настройка к этому мгновению уже сохранена. Оставь её как есть после
        отказа — страница показывала бы «включено», а запускаться вместе с
        системой было бы нечему.
        """
        if self._apply_autostart(enabled):
            return
        self._settings.general.autostart_with_windows = not enabled
        self._settings.request_save()
        self.settingsChanged.emit()

    def _apply_autostart(self, enabled: bool) -> bool:
        """Включить или выключить автозапуск. ``False`` — не вышло."""
        if sys.platform.startswith("linux"):
            return self._apply_xdg_autostart(enabled)
        if sys.platform != "win32":
            return True
        try:
            import winreg
        except ImportError:
            return True

        try:
            key = winreg.OpenKey(
                winreg.HKEY_CURRENT_USER, _AUTOSTART_KEY, 0, winreg.KEY_SET_VALUE
            )
        except OSError as exc:
            log.warning("Нет доступа к разделу автозапуска: %s", exc)
            self.notice.emit("Не удалось изменить автозапуск", "error")
            return False

        with key:
            with contextlib.suppress(OSError):
                winreg.DeleteValue(key, _LEGACY_AUTOSTART_NAME)
            try:
                if enabled:
                    target = (
                        f'"{sys.executable}"'
                        if getattr(sys, "frozen", False)
                        else f'"{sys.executable}" -m mediadl.app.main'
                    )
                    winreg.SetValueEx(key, _AUTOSTART_NAME, 0, winreg.REG_SZ, target)
                    log.info("Автозапуск включён")
                else:
                    try:
                        winreg.DeleteValue(key, _AUTOSTART_NAME)
                        log.info("Автозапуск выключен")
                    except FileNotFoundError:
                        pass
            except OSError as exc:
                log.warning("Не удалось изменить автозапуск: %s", exc)
                self.notice.emit("Не удалось изменить автозапуск", "error")
                return False
        return True

    def _apply_xdg_autostart(self, enabled: bool) -> bool:
        """Автозапуск Linux: ярлык в ``~/.config/autostart`` по XDG.

        Его читают KDE, GNOME, Xfce и рабочий стол Steam Deck. Файл
        пишется целиком во временный рядом и лишь потом встаёт на место:
        обрезанный ярлык рабочий стол молча пропустил бы.
        """
        entry = paths.autostart_entry()
        staged = entry.with_name(f".{entry.name}.tmp")
        try:
            if enabled:
                entry.parent.mkdir(parents=True, exist_ok=True)
                staged.write_text(
                    desktop_entry.entry_text(name=APP_NAME, command=paths.relaunch_command()),
                    encoding="utf-8",
                )
                staged.replace(entry)
                log.info("Автозапуск включён")
            else:
                entry.unlink(missing_ok=True)
                log.info("Автозапуск выключен")
        except OSError as exc:
            # Недописанный ярлык рядом не оставляем: рабочий стол его не
            # читает, а человеку он только мусор в настройках.
            with contextlib.suppress(OSError):
                staged.unlink(missing_ok=True)
            log.warning("Не удалось изменить автозапуск: %s", exc)
            self.notice.emit("Не удалось изменить автозапуск", "error")
            return False
        return True


def _pairs(items: tuple[tuple[str, str], ...]) -> list[dict[str, str]]:
    return [{"value": value, "label": label} for value, label in items]
