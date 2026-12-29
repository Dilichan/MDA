"""Проверка внешних компонентов, входящих в поставку.

FFmpeg, проигрыватель и Deno кладёт рядом с приложением установщик — из интернета
приложение ничего не тянет. Модуль отвечает на один вопрос: всё ли на месте.

Смысл проверки не в установке, а в понятном сообщении. Если файл потеряется
(антивирус забрал в карантин, установка прервалась, кто-то запустил из
исходников), пользователь должен увидеть, чего именно не хватает, а не
загадочную ошибку в середине работы.
"""

from __future__ import annotations

import logging
import sys
from dataclasses import dataclass
from pathlib import Path

# Импорт модулем, а не отдельными функциями: каталог данных должен
# определяться там же, где его определяет остальное приложение.
from mediadl.utils import paths

log = logging.getLogger(__name__)

MPV_LIBRARY = "libmpv-2.dll" if sys.platform == "win32" else "libmpv.so.2"


@dataclass(frozen=True, slots=True)
class Component:
    """Внешний файл, без которого часть возможностей не работает."""

    key: str
    title: str
    path: Path | None
    needed_for: str

    @property
    def present(self) -> bool:
        return self.path is not None

    @property
    def location(self) -> str:
        return str(self.path) if self.path else ""


def ffmpeg_path() -> Path | None:
    return paths.find_binary("ffmpeg")


def ffprobe_path() -> Path | None:
    return paths.find_binary("ffprobe")


def mpv_library_path() -> Path | None:
    return paths.find_library(MPV_LIBRARY)


def deno_path() -> Path | None:
    return paths.find_binary("deno")


def ytdlp_path() -> Path | None:
    """Каким yt-dlp работать. Обновлённый сильнее поставочного.

    Правило «каким файлом компонента работать» одно на все четыре
    компонента и живёт в ``utils/paths._candidate_binary_dirs``; здесь
    оно не повторяется. Своя копия для yt-dlp давала тот же ответ ровно
    до первой правки одного из двух мест.
    """
    return paths.find_binary("yt-dlp")


# Чего не хватает для просмотра — одними словами везде: в самой
# библиотеке, в контроллере и на странице комнаты. Их было три копии, и
# правились бы они по одной.
NO_PLAYER = (
    "Проигрыватель не найден. Переустановите приложение — "
    "libmpv входит в установщик."
)


def inspect() -> list[Component]:
    """Состояние всех внешних компонентов."""
    return [
        Component("ffmpeg", "FFmpeg", ffmpeg_path(), "объединение видео со звуком"),
        Component("ffprobe", "FFprobe", ffprobe_path(), "определение параметров файла"),
        Component("mpv", "Проигрыватель", mpv_library_path(), "совместный просмотр"),
        Component("deno", "Deno", deno_path(), "получение потоков YouTube"),
    ]


def missing() -> list[Component]:
    """Компоненты, которых не хватает."""
    return [component for component in inspect() if not component.present]


def describe_missing() -> str:
    """Одна строка для журнала и для сообщения пользователю."""
    absent = missing()
    if not absent:
        return ""

    names = ", ".join(component.title for component in absent)
    return (
        f"Не найдены компоненты: {names}. "
        f"Переустановите приложение — они входят в установщик."
    )
