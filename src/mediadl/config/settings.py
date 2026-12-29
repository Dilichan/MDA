"""Настройки приложения на Pydantic с сохранением в JSON (раздел 23 ТЗ).

Файл настроек лежит в каталоге данных приложения. Секреты (пароль прокси)
хранятся локально и никогда не попадают в лог или отчёт об ошибке.
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import re
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field, PrivateAttr, field_validator

from mediadl.config.defaults import (
    ACCENT_MODE_VALUES,
    LANGUAGE_VALUES,
    OVERLAY_MAX_HEIGHT,
    OVERLAY_MAX_WIDTH,
    OVERLAY_MIN_HEIGHT,
    OVERLAY_MIN_WIDTH,
    PULSE_SECONDS_MAX,
    PULSE_SECONDS_MIN,
    THEME_VALUES,
)
from mediadl.utils import paths, state_file
from mediadl.utils.coercion import coerce_value, kind_of

log = logging.getLogger(__name__)

# Как называется сервер, которому имени не дали. Так подписывает перенос
# старой настройки и так же — кнопка «Поставить свой».
DEFAULT_SERVER_NAME = "Мой сервер"

# Версия файла настроек. Поднимается, когда прежний файл нужно поправить
# перед чтением, — например убрать из него отменённые поля.
SETTINGS_VERSION = 17

# Автоскрытие на паузе должно быть и быстрым, и не случайным.
# Меньше пяти секунд выглядит как пропавшее окно, больше часа — как
# неработающая настройка. Границы одни для модели и интерфейса.
AUTO_HIDE_PAUSE_MIN_SECONDS = 5
AUTO_HIDE_PAUSE_MAX_SECONDS = 60 * 60

# Поля, которых больше нет. Их значение не читал никто, но в файле они
# лежали и в интерфейсе выглядели рычагами. Вычищаются при чтении, чтобы не
# всплыли снова: pydantic лишние ключи молча игнорирует, и без уборки они
# пережили бы любое число обновлений.
RETIRED_KEYS: dict[str, tuple[str, ...]] = {
    # `check_updates_on_start` проверял только версию yt-dlp, обновить
    # которую из приложения было нечем: в собранной версии он приходит
    # установщиком.
    "general": (
        "legal_notice_accepted", "minimize_to_tray", "check_updates_on_start",
    ),
    # Число потоков, повторы, тайм-аут и шаблон имени задаёт приложение:
    # выставить их осмысленно можно, только зная устройство yt-dlp.
    "download": (
        "confirm_before_queue", "max_concurrent",
        "retries", "fragment_retries", "socket_timeout", "filename_template",
    ),
    "video": ("preferred_codec",),
    "audio": ("embed_tags",),
    # `diagnostic_logging` стал следовать за уровнем DEBUG, а не жить
    # отдельным флажком рядом с ним.
    "advanced": ("ytdlp_auto_update_check", "diagnostic_logging", "skipped_version"),
    "window": ("maximized",),
    # Потолок качества просмотра. В комнате все смотрят один ролик, и
    # разное качество у участников архитектура не предполагает: место в
    # комнате и мощности сервера ограничены.
    "watch": ("max_height",),
    # Импорт cookies.txt убран: расширение, выгрузка, выбор файла — это
    # делает тот, кто и так знает, что такое cookies. Остался выбор
    # браузера; профиль браузера не выбирался нигде.
    "cookies": ("browser_profile", "file_imported", "file_imported_at", "use_file"),
    # `user_agent` подменял собой тот, что yt-dlp выбирает под каждый
    # видеосервис, а `timeout` — невидимое поле — перебивал видимый
    # «Тайм-аут соединения» из раздела «Загрузка».
    #
    # Прокси убран сознательно: настраивать его никто не станет, а лечит
    # он то же, что и системный VPN, — и душат прокси наравне с самими
    # видеосервисами. Пароль от него заодно перестал лежать на диске.
    "network": (
        "user_agent", "timeout",
        "proxy_type", "proxy_host", "proxy_port", "proxy_username", "proxy_password",
    ),
}

# Что случилось при чтении настроек до того, как заработал журнал.
_LOAD_NOTES: list[str] = []


def take_load_notes() -> list[str]:
    """Забрать сообщения о чтении настроек и очистить список.

    Их записывает в журнал подготовка приложения — сразу после того, как
    журнал настроен по этим самым настройкам.
    """
    notes = list(_LOAD_NOTES)
    _LOAD_NOTES.clear()
    return notes


class GeneralSettings(BaseModel):
    language: str = "ru"
    theme: str = "system"                 # system / light / dark
    theme_pack: str = "default"           # каталог набора оформления
    accent_color: str = "#4F7CFF"
    # Что делает акцентный цвет: стоит на месте, идёт по кругу или дышит.
    accent_mode: str = "static"           # static / rgb / pulse
    # Сколько секунд занимает вдох и выдох пульсации вместе.
    accent_pulse_seconds: float = 2.4
    autostart_with_windows: bool = False
    # Что делать при закрытии окна — единственное решение про трей. Значок в
    # области уведомлений показывается всегда, когда система его даёт: он же
    # способ вернуть спрятанное окно.
    close_action: str = "ask"             # tray / exit / ask
    show_completion_notification: bool = True
    download_directory: str = ""
    # Показывать ли в настройках расширенные строки. Живёт в файле, а не в
    # памяти: тот, кому они нужны, включает их один раз, а не каждый запуск.
    show_advanced_settings: bool = False
    # Последняя версия, чью заметку человек уже видел. Это служебное
    # состояние, не настройка интерфейса: по нему новый выпуск показывается
    # ровно один раз, а по клику на номер остаётся доступен всегда.
    release_notes_seen_version: str = ""

    @field_validator("theme")
    @classmethod
    def _check_theme(cls, value: str) -> str:
        return value if value in THEME_VALUES else "system"

    @field_validator("language")
    @classmethod
    def _check_language(cls, value: str) -> str:
        return value if value in LANGUAGE_VALUES else "ru"

    @field_validator("accent_pulse_seconds")
    @classmethod
    def _clamp_pulse(cls, value: float) -> float:
        return max(PULSE_SECONDS_MIN, min(PULSE_SECONDS_MAX, value))

    @field_validator("accent_mode")
    @classmethod
    def _check_accent_mode(cls, value: str) -> str:
        return value if value in ACCENT_MODE_VALUES else "static"

    @field_validator("accent_color")
    @classmethod
    def _check_accent_color(cls, value: str) -> str:
        """Цвет приходит из палитры, а палитра — из чужого диалога.

        Кривая строка в QML не ошибка, а прозрачный цвет: интерфейс
        остаётся без акцента, и понять, почему, неоткуда.
        """
        cleaned = value.strip()
        if re.fullmatch(r"#[0-9a-fA-F]{6}", cleaned):
            return cleaned
        return "#4F7CFF"

    def resolved_download_dir(self) -> Path:
        if self.download_directory:
            return Path(self.download_directory)
        return paths.default_download_dir()


class DownloadSettings(BaseModel):
    """Что пользователь решает про загрузку.

    Число потоков, повторы, тайм-аут и шаблон имени сюда не входят: их
    задаёт приложение (``config/defaults.py``). Выставить их осмысленно,
    не зная устройства yt-dlp, нельзя, а неудачное значение оборачивается
    отказом у пользователя — и связать одно с другим ему нечем.

    Ограничение скорости осталось: оно не про устройство приложения, а про
    то, отдавать ли ему весь канал.
    """

    speed_limit_kib: int = 0              # 0 = без ограничения
    conflict_policy: str = "rename"
    write_thumbnail: bool = False
    write_description: bool = False
    embed_metadata: bool = True
    embed_thumbnail: bool = True
    monitor_clipboard: bool = False
    keep_partial_on_cancel: bool = False


class VideoSettings(BaseModel):
    container: str = "mp4"
    prefer_original: bool = True
    default_height: int = 0               # 0 = оригинал
    allow_transcode: bool = False
    allow_upscale: bool = False
    add_padding: bool = False
    prefer_hdr: bool = True
    hardware_acceleration: str = "auto"
    faststart: bool = True


class AudioSettings(BaseModel):
    format: str = "mp3"
    bitrate: str = "original"
    normalize: bool = False
    embed_cover: bool = True


class SubtitleSettings(BaseModel):
    enabled: bool = False
    languages: list[str] = Field(default_factory=lambda: ["ru", "en"])
    include_automatic: bool = False
    format: str = "srt"
    embed: bool = False
    burn_in: bool = False


class CookieSettings(BaseModel):
    browser: str = ""                     # пусто = не использовать
    # Файл cookies.txt, выгруженный расширением браузера. Он равноправен
    # чтению у браузера, а не запасной: Chrome не отдаёт свою базу, пока
    # открыт, а Edge не отдаёт её вовсе — шифрует по-новому.
    file: str = ""


class NetworkSettings(BaseModel):
    force_ipv4: bool = False


class AdvancedSettings(BaseModel):
    ffmpeg_path: str = ""
    ffprobe_path: str = ""
    log_level: str = "INFO"
    log_max_bytes: int = 5 * 1024 * 1024
    log_backup_count: int = 5
    ytdlp_extra_args: str = ""

    @property
    def diagnostic_logging(self) -> bool:
        """Подробности yt-dlp пишутся вместе с уровнем DEBUG.

        Отдельным переключателем это была вторая настройка про то же самое:
        человек ставил DEBUG, просил у него вывод yt-dlp — и не получал,
        потому что рядом стоял выключенный флажок.
        """
        return self.log_level == "DEBUG"


class ServerEntry(BaseModel):
    """Один сервер комнат в списке пользователя.

    Общего сервера у приложения нет: каждый разворачивает свой и зовёт
    друзей ссылкой. Отпечаток заполнен, когда сертификат самоподписанный, —
    тогда доверять серверу можно только по нему.
    """

    id: str = ""
    name: str = ""
    url: str = ""
    fingerprint: str = ""
    # Поставлен кнопкой «создать свой»: такой можно переустановить и
    # обновить прямо из приложения.
    mine: bool = False
    # Согласие действует только для этого сервера; при смене выбранного
    # сервера отчёты не уходят другому владельцу VPS.
    diagnostics_consent: bool = False
    analytics_consent: bool = False
    analytics_pseudonym: str = ""
    analytics_destination: str = ""

    @field_validator("analytics_consent", mode="before")
    @classmethod
    def explicit_analytics_consent(cls, value: Any) -> bool:
        return value is True

    @field_validator("analytics_pseudonym")
    @classmethod
    def clean_analytics_pseudonym(cls, value: str) -> str:
        value = value.strip()
        if len(value) > 64 or (value and not value.isprintable()):
            raise ValueError("Invalid analytics pseudonym")
        return value

    @field_validator("analytics_destination")
    @classmethod
    def clean_analytics_destination(cls, value: str) -> str:
        return value if re.fullmatch(r"[0-9a-f]{64}", value) else ""


class WatchSettings(BaseModel):
    """Совместный просмотр: серверы, комната, оверлей, горячие клавиши."""

    # Серверы комнат. Список пуст, пока человек не добавил свой или чужой:
    # общего сервера нет, и подставлять сюда чужой адрес значило бы решать
    # за него, кому доверять. Через сервер идут только коды и команды —
    # видео передаётся мимо, поэтому нагрузки он почти не создаёт.
    servers: list[ServerEntry] = Field(default_factory=list)
    current_server: str = ""
    # Явно выбранный адресат диагностики. Не зависит от комнаты/сервера
    # просмотра и не восстанавливается из их последнего состояния.
    diagnostics_server: str = ""
    display_name: str = ""                # пусто = имя пользователя Windows
    last_room_code: str = ""
    auto_join_last: bool = False
    # Только комната: разрешение скачивания ссылок и подготовки своих файлов.
    allow_1440p: bool = False
    # Новая комната видна всем на сохранённом сервере, пока хозяин явно не
    # сделает её приватной. Тогда случайный код используется как пароль.
    room_private: bool = False

    # Оверлей.
    # Окно проигрывателя. 480×270 годилось подглядывать за роликом рядом
    # с игрой, а смотреть кино в нём нельзя: на экране это спичечный
    # коробок. Размер запоминается, так что человек ставит свой один раз.
    overlay_width: int = 960
    overlay_height: int = 540
    overlay_x: int = -1                   # -1 = правый нижний угол
    overlay_y: int = -1
    overlay_opacity: float = 0.9
    click_through: bool = True
    volume: int = 60
    # Пауза обычно значит, что человек вернулся к игре или работе. Окно
    # поверх всего тогда уходит само; на «Играть» оно уже возвращается.
    auto_hide_on_pause: bool = True
    auto_hide_pause_seconds: int = 30

    # Куда выводить звук плеера. Пусто — как решит система: при смене
    # устройства в Windows звук уходит следом. Выбранное имя хранится как
    # есть — его понимает mpv, а не Windows, и подменять его нечем.
    audio_device: str = ""

    # Включать следующий ролик, когда доиграл текущий. Плейлист без этого
    # ведёт себя как список файлов, а не как плейлист, но выключить нужно
    # уметь: с одним роликом в списке автопереход возвращает к началу, а в
    # комнате следующий ролик открывает хозяин, и подхват его опережал бы.
    autoplay_next: bool = True
    # Чем сортировать выбранную папку: имя, дата или размер. Выбирают его
    # один раз, а папок за вечер много — значит, помним. Значения те же,
    # что у плеера (`watch/playlist.ORDERS`).
    folder_order: str = "name"

    # Горячие клавиши. Пустая строка отключает сочетание.
    hotkey_play_pause: str = "Ctrl+Alt+Space"
    hotkey_volume_up: str = "Ctrl+Alt+Up"
    hotkey_volume_down: str = "Ctrl+Alt+Down"
    hotkey_toggle_overlay: str = "Ctrl+Alt+H"
    hotkey_toggle_clicks: str = "Ctrl+Alt+M"
    # Перемотка на десять секунд: то, чем пользуются чаще всего, — «не
    # расслышал» и «пропусти заставку».
    hotkey_seek_back: str = "Ctrl+Alt+Left"
    hotkey_seek_forward: str = "Ctrl+Alt+Right"
    # Из полного экрана нужно чем-то выйти: кнопка «Во весь экран» живёт в
    # окне приложения, а оно в этот момент закрыто самим плеером.
    hotkey_full_screen: str = "Ctrl+Alt+Enter"

    @field_validator("overlay_opacity")
    @classmethod
    def _clamp_opacity(cls, value: float) -> float:
        # Ниже 20% окно превращается в невидимое, и пользователь решает,
        # что приложение сломалось.
        return max(0.2, min(1.0, value))

    @field_validator("volume")
    @classmethod
    def _clamp_volume(cls, value: int) -> int:
        return max(0, min(100, value))

    @field_validator("auto_hide_pause_seconds")
    @classmethod
    def _clamp_auto_hide_pause(cls, value: int) -> int:
        return max(
            AUTO_HIDE_PAUSE_MIN_SECONDS,
            min(AUTO_HIDE_PAUSE_MAX_SECONDS, value),
        )

    @field_validator("overlay_width")
    @classmethod
    def _clamp_width(cls, value: int) -> int:
        return max(OVERLAY_MIN_WIDTH, min(OVERLAY_MAX_WIDTH, value))

    @field_validator("overlay_height")
    @classmethod
    def _clamp_height(cls, value: int) -> int:
        return max(OVERLAY_MIN_HEIGHT, min(OVERLAY_MAX_HEIGHT, value))

    def resolved_name(self) -> str:
        """Имя, под которым нас видят в комнате."""
        if self.display_name.strip():
            return self.display_name.strip()

        import getpass

        try:
            return getpass.getuser() or "Гость"
        except (OSError, KeyError):
            return "Гость"


class WindowState(BaseModel):
    width: int = 1180
    height: int = 800
    x: int = -1
    y: int = -1
    # Боковое меню, свёрнутое руками. Пусто — решает ширина окна: на
    # узком экране меню сворачивается само.
    sidebar_collapsed: bool = False


class AppSettings(BaseModel):
    """Корневая модель настроек."""

    # Старая версия приложения может прочитать известную ей часть файла из
    # будущего, но не имеет права записывать её обратно: pydantic отбросит
    # незнакомые поля, и обычное закрытие превратится в потерю настроек.
    # Путь приватный — это состояние сеанса, а не часть формата JSON.
    _newer_settings_path: Path | None = PrivateAttr(default=None)
    _persist_request: Callable[[AppSettings], int] | None = PrivateAttr(default=None)

    version: int = SETTINGS_VERSION
    general: GeneralSettings = Field(default_factory=GeneralSettings)
    download: DownloadSettings = Field(default_factory=DownloadSettings)
    video: VideoSettings = Field(default_factory=VideoSettings)
    audio: AudioSettings = Field(default_factory=AudioSettings)
    subtitles: SubtitleSettings = Field(default_factory=SubtitleSettings)
    cookies: CookieSettings = Field(default_factory=CookieSettings)
    network: NetworkSettings = Field(default_factory=NetworkSettings)
    advanced: AdvancedSettings = Field(default_factory=AdvancedSettings)
    watch: WatchSettings = Field(default_factory=WatchSettings)
    window: WindowState = Field(default_factory=WindowState)

    # ------------------------------------------------------------ загрузка

    @staticmethod
    def _note(message: str, *args: Any) -> None:
        """Запомнить и записать: журнал в этот момент может быть не настроен.

        Уровень и размер журнала берутся из этих же настроек, поэтому
        читаются они раньше него. Сообщение о сбросе уходило в никуда —
        пользователь терял настройки, и в журнале об этом не было ни строки.
        """
        text = message % args if args else message
        _LOAD_NOTES.append(text)
        log.warning(text)

    @classmethod
    def load(cls, path: Path | None = None) -> AppSettings:
        target = path or paths.settings_path()
        if not target.exists():
            settings = cls()
            settings.save(target)
            return settings
        try:
            raw = json.loads(state_file.read_text(target))
            if not isinstance(raw, dict):
                raise ValueError("корень настроек должен быть объектом")

            old_version = int(raw.get("version") or 1)
            if old_version > SETTINGS_VERSION:
                cls._note(
                    "Настройки созданы более новой версией приложения "
                    "(формат %s, поддерживается %s). Файл оставлен без изменений; "
                    "настройки этого запуска не будут сохранены.",
                    old_version,
                    SETTINGS_VERSION,
                )
                try:
                    settings = cls.model_validate(raw)
                except ValueError as invalid:
                    settings = cls._recover(raw, invalid)
                # Даже восстановление отдельных известных разделов не даёт
                # права понизить номер формата и стереть незнакомые данные.
                settings.version = old_version
                settings._newer_settings_path = target.resolve(strict=False)
                return settings

            migrated = old_version < SETTINGS_VERSION
            if old_version < 2:
                watch = raw.get("watch")
                if isinstance(watch, dict):
                    # Старый автоматический вход открывал оверлей при каждом
                    # запуске. Код комнаты остаётся, но вход теперь ручной.
                    watch["auto_join_last"] = False
            if old_version < 12:
                watch = raw.get("watch")
                # Прежнее окно 480×270 никто не выбирал — таким оно было по
                # умолчанию. Кто менял размер руками, тот его и оставит.
                if isinstance(watch, dict) and (
                    watch.get("overlay_width"), watch.get("overlay_height")
                ) == (480, 270):
                    watch["overlay_width"] = 960
                    watch["overlay_height"] = 540
            if old_version < 14:
                watch = raw.get("watch")
                if isinstance(watch, dict):
                    # Новое поведение включено по умолчанию и для тех,
                    # кто обновился: через полминуты паузы окно уходит,
                    # а кнопка «Играть» возвращает его.
                    watch.setdefault("auto_hide_on_pause", True)
                    watch.setdefault("auto_hide_pause_seconds", 30)
            if old_version < 17:
                watch = raw.get("watch")
                if isinstance(watch, dict) and isinstance(watch.get("servers"), list):
                    for entry in watch["servers"]:
                        if isinstance(entry, dict):
                            entry["analytics_consent"] = False
                            entry["analytics_pseudonym"] = ""
                            entry["analytics_destination"] = ""
            if old_version < 11:
                watch = raw.get("watch")
                if isinstance(watch, dict):
                    # Адрес сервера был один и лежал в настройках. Теперь их
                    # список, а выбор живёт в главном меню — но тот, что
                    # человек уже вписал, обязан пережить обновление.
                    address = str(watch.pop("server_url", "") or "").strip()
                    if address and not watch.get("servers"):
                        watch["servers"] = [{
                            "id": "первый",
                            "name": DEFAULT_SERVER_NAME,
                            "url": address,
                        }]
                        watch["current_server"] = "первый"
            if migrated:
                # Настройки, которые не читал никто. Пока они лежали в файле,
                # каждая выглядела рычагом: «Сохранять теги» пользователь
                # переключал, а работала на самом деле «Записывать метаданные
                # в файл» из другого раздела.
                #
                # Уборка идёт на любом переходе версии, а не с конкретной:
                # иначе каждое новое имя в RETIRED_KEYS требовало бы своей
                # ветки, а забытая ветка оставляла бы ключ в файле навсегда.
                for group, keys in RETIRED_KEYS.items():
                    section = raw.get(group)
                    if isinstance(section, dict):
                        for key in keys:
                            section.pop(key, None)
            raw["version"] = SETTINGS_VERSION

            try:
                settings = cls.model_validate(raw)
            except ValueError as invalid:
                settings = cls._recover(raw, invalid)
                migrated = True
            if migrated:
                settings.save(target)
            return settings
        except (OSError, json.JSONDecodeError, ValueError) as exc:
            cls._note(
                "Файл настроек не прочитан (%s), взяты значения по умолчанию; "
                "прежний файл сохранён рядом как settings.broken.json", exc,
            )
            backup = target.with_suffix(".broken.json")
            with contextlib.suppress(OSError):
                state_file.replace(target, backup)
            settings = cls()
            settings.save(target)
            return settings

    @classmethod
    def _recover(cls, raw: dict[str, Any], failure: ValueError) -> AppSettings:
        """Собрать настройки из уцелевших разделов.

        Одно испорченное поле сбрасывало весь файл: пользователь терял
        папку загрузок, прокси, оформление и подключённые cookies из-за
        числа, которое перестало проходить проверку. Раздел с ошибкой
        возвращается к значениям по умолчанию, остальные остаются как были.
        """
        cls._note("Настройки частично повреждены (%s), восстанавливаю по разделам", failure)

        healthy: dict[str, Any] = {}
        for name in cls.model_fields:
            if name not in raw:
                continue
            try:
                cls.model_validate({name: raw[name]})
            except ValueError:
                cls._note("Раздел настроек «%s» сброшен к значениям по умолчанию", name)
                continue
            healthy[name] = raw[name]

        try:
            return cls.model_validate(healthy)
        except ValueError:
            # Разделы по отдельности проходят, а вместе — нет: такого быть
            # не должно, но терять данные молча нельзя.
            log.error("Уцелевшие разделы настроек не сложились, беру значения по умолчанию")
            return cls()

    def save(self, path: Path | None = None) -> None:
        """Synchronous standalone/migration API; runtime uses request_save."""
        self.save_snapshot(path).write()

    def save_snapshot(self, path: Path | None = None) -> SettingsSnapshot:
        """Capture values without letting a writer observe later mutations."""
        return SettingsSnapshot(
            path or paths.settings_path(),
            self.model_dump_json(indent=2),
            self._newer_settings_path,
        )

    def bind_persistence(self, request: Callable[[AppSettings], int]) -> None:
        if self._persist_request is not None:
            raise RuntimeError("Settings already have a persistence owner")
        self._persist_request = request

    def request_save(self) -> int:
        """Request runtime durability: positive revision, -1 rejected, 0 sync."""
        if self._persist_request is not None:
            return self._persist_request(self)
        return 0 if self.save_snapshot().write() else -1

    # ------------------------------------------------------------ доступ по пути

    def get_path(self, dotted: str) -> Any:
        """``settings.get_path("download.max_concurrent")``."""
        node: Any = self
        for part in dotted.split("."):
            node = getattr(node, part)
        return node

    def set_path(self, dotted: str, value: Any) -> bool:
        """Установить значение по пути. Возвращает ``True``, если оно изменилось."""
        parts = dotted.split(".")
        node: Any = self
        for part in parts[:-1]:
            node = getattr(node, part)
        leaf = parts[-1]
        if not hasattr(node, leaf):
            raise AttributeError(f"Неизвестная настройка: {dotted}")

        current = getattr(node, leaf)
        coerced = _coerce(value, current)
        if coerced == current:
            return False
        setattr(node, leaf, coerced)
        # Повторная валидация ветки, чтобы сработали ограничители.
        node.__init__(**node.model_dump())  # type: ignore[misc]
        # Это два способа получить субтитры в результате, а не два
        # независимых флажка. Последний включённый способ побеждает:
        # иначе интерфейс позволял включить оба, а воркер молча выбирал
        # «встроить» и игнорировал «наложить».
        if bool(coerced) and dotted == "subtitles.embed":
            self.subtitles.burn_in = False
        elif bool(coerced) and dotted == "subtitles.burn_in":
            self.subtitles.embed = False
        return True

    def reset(self) -> AppSettings:
        """Сбросить всё, кроме папки загрузок, cookies и серверов комнат.

        Серверы — не параметр, а данные человека: свой сервер он ставил на
        VPS, у самоподписанного доверие держится на запомненном отпечатке.
        Сброс стирал их вместе с остальным, и вернуть сервер можно было
        только заново — с адресом, который никто не помнит.
        """
        fresh = AppSettings()
        fresh.general.download_directory = self.general.download_directory
        fresh.general.release_notes_seen_version = self.general.release_notes_seen_version
        fresh.cookies = self.cookies
        fresh.window = self.window
        fresh.watch.servers = self.watch.servers
        fresh.watch.current_server = self.watch.current_server
        return fresh


@dataclass(frozen=True, slots=True)
class SettingsSnapshot:
    target: Path
    payload: str
    protected_path: Path | None = None

    def write(self) -> bool:
        """Publish one complete snapshot; False never acknowledges durability."""
        target = self.target
        if self.protected_path is not None and target.resolve(strict=False) == self.protected_path:
            log.debug("Файл настроек более новой версии не перезаписывается")
            return False
        # Unique even among concurrent standalone saves in the same process.
        temporary: Path | None = None
        try:
            import tempfile

            target.parent.mkdir(parents=True, exist_ok=True)
            descriptor, name = tempfile.mkstemp(prefix=f".{target.name}-", dir=target.parent)
            temporary = Path(name)
            with os.fdopen(descriptor, "w", encoding="utf-8") as saved:
                saved.write(self.payload)
                saved.flush()
                os.fsync(saved.fileno())
            state_file.replace(temporary, target)
            return True
        except OSError as exc:
            log.error("Не удалось сохранить настройки: %s", exc)
            return False
        finally:
            if temporary is not None:
                with contextlib.suppress(OSError):
                    temporary.unlink(missing_ok=True)


def _coerce(value: Any, current: Any) -> Any:
    """Привести значение из интерфейса к типу поля; негодное оставляет прежнее."""
    try:
        return coerce_value(value, kind_of(current))
    except (TypeError, ValueError):
        return current
