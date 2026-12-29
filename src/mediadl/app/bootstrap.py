"""Инициализация приложения до создания окна.

Порядок: каталоги → логирование → очистка временных файлов → база данных →
проверка внешних инструментов.
"""

from __future__ import annotations

import logging
import os
import shutil
import sys
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from mediadl import __version__
from mediadl.app import hardening
from mediadl.config.settings import AppSettings, take_load_notes
from mediadl.database.connection import Database, get_database
from mediadl.downloader import ytdlp_cli
from mediadl.services import crash_reports, machine
from mediadl.utils import paths, processes
from mediadl.utils.logging import setup_logging

log = logging.getLogger(__name__)

# Что показать вместо версии, когда программы нет. Одно слово на два
# экрана: «О программе» и «Настройки» берут его отсюда.
NO_VERSION = "не установлен"

# Предупреждение о недостающем FFmpeg. Именем, а не строкой: его же
# приходится потом убирать из списка, когда FFmpeg поставили из
# интерфейса, — и убирали его поиском по куску текста, написанному в
# другом месте файла. Правка одной половины оставила бы предупреждение
# на экране навсегда.
NO_FFMPEG_WARNING = (
    "FFmpeg не найден. Объединение видео и аудио, перекодирование и "
    "извлечение звука будут недоступны."
)

# yt-dlp приезжает с установщиком; нет её — установка повреждена.
NO_YTDLP_WARNING = "yt-dlp не найдена — скачивание недоступно. Переустановите приложение."


@dataclass(slots=True)
class BootstrapResult:
    settings: AppSettings
    database: Database
    log_path: Path
    ffmpeg_path: Path | None
    ffprobe_path: Path | None
    ytdlp_version: str = ""
    warnings: list[str] = field(default_factory=list)

    @property
    def ffmpeg_available(self) -> bool:
        return self.ffmpeg_path is not None

    @property
    def ytdlp_version_text(self) -> str:
        """Версия для экрана. Её показывают «О программе» и «Настройки».

        Оба брали её одинаковым выражением с одинаковой припиской — и
        разошлись бы ровно тогда, когда приписку решат смягчить.
        """
        return self.ytdlp_version or NO_VERSION

    def refresh_tools(self, *, cancelled: Callable[[], bool] | None = None) -> bool:
        """Перечитать пути к FFmpeg и FFprobe и версию yt-dlp.

        Зовётся после обновления компонентов: оно идёт уже после подготовки,
        и без этого «О программе» до перезапуска показывало бы прежнюю
        версию yt-dlp, а оборванная копия в bin/ — ложное «yt-dlp не
        найдена, переустановите», хотя её тут же убрали и поставочная
        работает.
        """
        ffmpeg_path = paths.find_binary("ffmpeg", self.settings.advanced.ffmpeg_path or None)
        ffprobe_path = paths.find_binary("ffprobe", self.settings.advanced.ffprobe_path or None)
        ytdlp_version = ytdlp_cli.version(cancelled=cancelled)
        if cancelled is not None and cancelled():
            return self.ffmpeg_available
        self.ffmpeg_path = ffmpeg_path
        self.ffprobe_path = ffprobe_path
        self.ytdlp_version = ytdlp_version

        if self.ffmpeg_path is not None:
            log.info("FFmpeg найден: %s", self.ffmpeg_path)
            self.warnings = [w for w in self.warnings if w != NO_FFMPEG_WARNING]

        if self.ytdlp_version:
            self.warnings = [w for w in self.warnings if w != NO_YTDLP_WARNING]
        elif NO_YTDLP_WARNING not in self.warnings:
            self.warnings.append(NO_YTDLP_WARNING)
        return self.ffmpeg_available


def bootstrap() -> BootstrapResult:
    """Подготовить окружение и вернуть общие объекты приложения."""
    data_dir = paths.app_data_dir()

    settings = AppSettings.load()

    log_path = setup_logging(
        level=settings.advanced.log_level,
        max_bytes=settings.advanced.log_max_bytes,
        backup_count=settings.advanced.log_backup_count,
        to_console=not paths.is_frozen(),
        archive=True,
    )

    log.info("=" * 72)
    # Число рядом с версией — то, что человек ждёт до первого окна: пока
    # распакуется упаковщик и загрузятся Python с библиотеками Qt, своих
    # окон у приложения нет вовсе. Без него спорить о «долго открывается»
    # нечем.
    log.info("MDA %s запускается (от запуска процесса: %s мс)",
             __version__, processes.age_ms())
    crash_reports.keep_fault_log(log_path.parent)

    # Настройки читаются раньше журнала — иначе неоткуда взять уровень и
    # размер файла. Всё, что случилось при чтении, попадает в журнал здесь.
    for note in take_load_notes():
        log.warning("Настройки: %s", note)
    log.info("Python %s | %s", sys.version.split()[0], sys.platform)
    log.info("Каталог данных: %s", data_dir)
    log.info("Режим: %s", "portable" if paths.is_portable() else "обычный")
    hardening.log_report(log)

    # Справка о машине: жалобы приходят про связку, а не про приложение,
    # и «чёрные полосы на втором мониторе» без неё разбирать нечем.
    for line in machine.describe():
        log.info("%s", line)

    crash_reports.report_previous_crashes_async()

    warnings: list[str] = []

    # The profile lease is held by main(): only the previous process may
    # have left these durable filesystem intents, never a live GUI worker.
    recover_files()

    # Скачанные для просмотра копии удаляются сразу после просмотра, но
    # упавшее приложение убрать за собой не успевает. Подбираем здесь:
    # ролики весят гигабайты, и это чужой диск.
    from mediadl.watch.local_copy import sweep_orphans

    sweep_orphans()

    # Той же уборки заслуживают заготовки личного видео для комнаты: они
    # не возобновляются после перезапуска и без этого ждали бы сутки.
    from mediadl.watch.personal_video import sweep_upload_leftovers

    sweep_upload_leftovers()

    # Копии файла cookies для yt-dlp убираются после каждого запуска, но
    # упавшее приложение убрать их не успело: это чужие секреты на диске.
    from mediadl.downloader.ytdlp_cli import sweep_cookie_copies

    sweep_cookie_copies()

    # Сертификаты серверов раньше складывались на диск для yt-dlp. Он их
    # всё равно не читал, и складывать больше нечего — но у тех, кто уже
    # ставил свой сервер, каталог остался. Убираем: за ним больше никто
    # не следит, а лежать без хозяина он будет вечно.
    stale_certificates = paths.app_data_dir() / "серверы"
    if stale_certificates.is_dir():
        shutil.rmtree(stale_certificates, ignore_errors=True)

    database = get_database()

    ffmpeg_path = paths.find_binary("ffmpeg", settings.advanced.ffmpeg_path or None)
    ffprobe_path = paths.find_binary("ffprobe", settings.advanced.ffprobe_path or None)

    if ffmpeg_path:
        log.info("FFmpeg: %s", ffmpeg_path)
    else:
        log.warning(NO_FFMPEG_WARNING)
        warnings.append(NO_FFMPEG_WARNING)

    if not ffprobe_path:
        log.warning("FFprobe не найден — анализ локальных файлов будет ограничен")

    # Версию спрашиваем у самой программы: она лежит отдельным файлом и
    # обновляется без нас, так что вписать её в приложение нечем.
    ytdlp_version = ytdlp_cli.version()
    if ytdlp_version:
        log.info("yt-dlp: %s", ytdlp_version)
    else:
        log.error(NO_YTDLP_WARNING)
        warnings.append(NO_YTDLP_WARNING)

    _ensure_download_dir(settings, warnings)

    return BootstrapResult(
        settings=settings,
        database=database,
        log_path=log_path,
        ffmpeg_path=ffmpeg_path,
        ffprobe_path=ffprobe_path,
        ytdlp_version=ytdlp_version,
        warnings=warnings,
    )


def recover_files() -> bool:
    """Finish owned filesystem intents while the caller holds the profile lease."""
    from mediadl.media.conversion_recovery import records_root, sweep_conversion_parts
    from mediadl.utils.processes import recover_media_profiles
    from mediadl.utils.publication import recover_publications
    from mediadl.utils.publication_journal import journal_root

    recover_publications()
    sweep_conversion_parts()
    profiles_complete = recover_media_profiles()
    try:
        complete = profiles_complete and all(
            not any(root.glob("*.json")) and not any(root.glob("*.tmp"))
            for root in (journal_root(), records_root())
        )
    except OSError:
        complete = False
    if not complete:
        log.warning("Остались записи восстановления файлов; удалять данные пока нельзя")
    return complete


def _ensure_download_dir(settings: AppSettings, warnings: list[str]) -> None:
    target = settings.general.resolved_download_dir()
    try:
        target.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        message = f"Не удалось создать папку загрузок «{target}»: {exc}"
        log.error(message)
        warnings.append(message)
        return
    if not os.access(target, os.W_OK):
        message = f"Нет прав на запись в папку загрузок «{target}»"
        log.error(message)
        warnings.append(message)


def shutdown(result: BootstrapResult, *, save_settings: bool = True) -> bool:
    """Корректное завершение: сохранить настройки, закрыть базу."""
    success = True
    if save_settings:
        try:
            result.settings.save()
        except Exception as exc:
            log.error("Не удалось сохранить настройки при выходе: %s", exc)
            success = False
    try:
        success = result.database.close() and success
    except Exception as exc:
        log.error("Не удалось закрыть базу при выходе: %s", exc)
        success = False
    if success:
        log.info("MDA завершил работу")
    else:
        log.error("Завершение хранилища MDA подтвердило отказ")
    from mediadl.services.statistics import close_archive

    # A diagnostic failure does not veto exit; a live worker still owns data.
    success = close_archive() and success
    return success
