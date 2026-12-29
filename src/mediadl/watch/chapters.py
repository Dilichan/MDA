"""Главы ролика: какие есть в файле, где какая и как называются.

Главы берутся из самого файла — своих глав и закладок приложение не
заводит. Их разбирает mpv, процесс проигрывателя пересылает их
приложению, а лента перемотки ставит засечки и называет главу под мышью.

Модуль чистый — ни Qt, ни mpv, — поэтому проверяется тестами целиком.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from typing import Any, NamedTuple

from mediadl.watch.protocol import clean_number, clean_text

# Главы едут одним сообщением процесса проигрывателя, а у него предел
# `player_ipc.MAX_LINE_BYTES`. Сто глав по восемьдесят знаков укладываются
# в него даже целиком из четырёхбайтовых знаков. Больше сотни засечек на
# ленте всё равно сливаются в сплошную полосу.
MAX_CHAPTERS = 100
MAX_TITLE = 80

# Имена, которые ставят сами программы, когда человек главу не назвал:
# «Chapter 01», «Глава 1», время начала вроде «00:12:30.000» — и
# «(unnamed)», которым mpv называет безымянную главу MKV (у MP4 он
# отдаёт пустое имя; видно только на настоящем mpv, `checks.tracks`).
_NAMELESS = re.compile(
    r"(?:chapter|глава)\s*\d*|\d{1,2}(?::\d{2}){1,2}(?:[.,]\d+)?|\(unnamed\)",
    re.IGNORECASE,
)


class Chapter(NamedTuple):
    """Глава: с какой секунды начинается и как названа в файле."""

    start: float
    title: str

    def fields(self) -> dict[str, Any]:
        """Поля для сообщения — тем же именам, что и на входе."""
        return {"start": self.start, "title": self.title}


def clean_chapters(value: Any) -> list[Chapter]:
    """Главы из чужих рук — по порядку времени и в допустимых пределах.

    Одна чистка на всю цепочку mpv → процесс → приложение: то, что назвал
    mpv, и то, что пришло по сокету, проходят её одинаково.
    """
    if not isinstance(value, list):
        return []
    found: dict[float, str] = {}
    for item in value:
        if not isinstance(item, dict):
            continue
        start = clean_number(item.get("start"), -1.0)
        if start < 0:
            continue
        # Две главы с одного места — одна засечка; остаётся первая.
        found.setdefault(round(start, 3), clean_text(item.get("title"), MAX_TITLE))
    return [Chapter(start, title) for start, title in sorted(found.items())][:MAX_CHAPTERS]


def chapter_name(chapters: Sequence[Chapter], index: int) -> str:
    """Как глава называется на экране.

    Безымянную главу программа записи называет сама — «Chapter 01» или
    временем начала. Человеку это ничего не говорит, и он видит «Глава 1»:
    номер по порядку в ролике.
    """
    title = chapters[index].title
    if not title or _NAMELESS.fullmatch(title):
        return f"Глава {index + 1}"
    return title


def chapter_marks(chapters: Sequence[Chapter]) -> list[dict[str, Any]]:
    """Засечки ленты: где начинается каждая глава и как она зовётся на экране."""
    return [
        {"start": chapter.start, "name": chapter_name(chapters, index)}
        for index, chapter in enumerate(chapters)
    ]


def name_at(marks: Sequence[Any], seconds: float) -> str:
    """Имя главы, в которой лежит эта секунда, — по засечкам ленты.

    Засечки приходят обратно из разметки, поэтому чужое в них пропускается,
    а не роняет подпись. Пусто — глав нет или секунда раньше первой.
    """
    name = ""
    for mark in marks:
        if not isinstance(mark, dict):
            continue
        start = clean_number(mark.get("start"), -1.0)
        if start < 0:
            continue
        if start > seconds:
            break
        name = str(mark.get("name") or "")
    return name
