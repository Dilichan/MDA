"""Плейлист для просмотра без комнаты.

Комната хранит очередь у себя на сервере, потому что список общий и его
видят все. Здесь смотрит один человек, сервер не нужен, и список живёт
в приложении — но состоит из тех же по смыслу элементов: ссылка или файл.

Модуль намеренно ничего не знает ни про Qt, ни про сеть, ни про плеер:
здесь только порядок, сортировка и то, что играть следующим. Всё это
проверяется обычными тестами.
"""

from __future__ import annotations

import logging
import re
import uuid
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from mediadl.core.models import NO_TITLE
from mediadl.utils.formatting import format_size

log = logging.getLogger(__name__)

# Что открывает mpv. Список один на всё приложение: он же уходит в диалог
# выбора файла и по нему же просматривается папка. Три разошедшиеся копии
# уже приводили к тому, что файл можно выбрать, но нельзя проиграть.
VIDEO_SUFFIXES: frozenset[str] = frozenset({
    ".mp4", ".mkv", ".webm", ".mov", ".m4v", ".avi", ".wmv",
    ".flv", ".ts", ".mts", ".m2ts", ".mpg", ".mpeg", ".3gp", ".ogv",
})

# Субтитры, с которыми приложение умеет обращаться дёшево: текст
# перекладывается в контейнер и рисуется проигрывателем как есть.
# Картиночные (PGS, VobSub) сюда не входят намеренно — вжечь их в кадр
# можно только пережав всё видео, а качество ролика дороже.
#
# Список один на всё приложение: по нему решают и «спросить ли человека
# про субтитры» в плеере, и «везти ли дорожку на сервер» при подготовке
# ролика комнаты. Две копии разошлись бы, и вопрос задавался бы там, где
# ответ ни на что не влияет.
TEXT_SUBTITLE_CODECS: frozenset[str] = frozenset({
    "subrip", "srt", "ass", "ssa", "mov_text", "webvtt", "text",
})


# Сколько каналов — словами. «6 кан.» человек читает как задачу на
# арифметику, а «5.1» узнаёт сразу.
_CHANNEL_WORDS: dict[int, str] = {1: "моно", 2: "стерео", 6: "5.1", 8: "7.1"}


def track_label(title: str, language: str, ordinal: int, tail: str = "") -> str:
    """Как дорожка называется на экране — одинаково у звука и субтитров.

    Название есть почти всегда и различает дорожки лучше языка: у одного
    файла бывает две русские — «Надписи» и «Полные», «Дубляж» и
    «Оригинал». Пустая строка в списке — это строка, которую нельзя
    выбрать, поэтому безымянная дорожка зовётся своим номером.
    """
    parts = [
        part for part in (title.strip(), language.strip().upper(), tail.strip()) if part
    ]
    return " · ".join(parts) if parts else f"Дорожка {ordinal + 1}"


@dataclass(frozen=True, slots=True)
class AudioTrack:
    """Звуковая дорожка: как её зовут и как её просить.

    ``ordinal`` — который это звуковой поток в файле, считая с нуля.
    Именно так его понимают обе программы: mpv берёт `aid = ordinal + 1`,
    FFmpeg — `-map 0:a:<ordinal>`.
    """

    ordinal: int
    language: str = ""
    title: str = ""
    codec: str = ""
    channels: int = 0

    @property
    def label(self) -> str:
        """Как дорожка называется на экране.

        Каналы в подписи не украшение: у одной и той же озвучки бывает
        две дорожки — 5.1 для колонок и стерео для наушников, и
        различаются они только этим.
        """
        channels = _CHANNEL_WORDS.get(self.channels, "")
        if not channels and self.channels > 0:
            channels = f"{self.channels} кан."
        return track_label(self.title, self.language, self.ordinal, channels)


def audio_tracks(probe: object) -> list[AudioTrack]:
    """Звуковые дорожки файла по порядку.

    В отличие от субтитров отбора нет: играется всё, что мы вообще
    открыли. Дорожка, которую mpv не осилит, не откроется целиком — это
    не тот случай, о котором спрашивают человека.
    """
    found: list[AudioTrack] = []
    for ordinal, stream in enumerate(getattr(probe, "audio_streams", None) or []):
        found.append(
            AudioTrack(
                ordinal=ordinal,
                language=str(getattr(stream, "language", "") or ""),
                title=str(getattr(stream, "title", "") or ""),
                codec=str(getattr(stream, "codec", "") or "").strip().lower(),
                channels=int(getattr(stream, "channels", 0) or 0),
            )
        )
    return found


@dataclass(frozen=True, slots=True)
class SubtitleTrack:
    """Текстовая дорожка субтитров: как её зовут и как её просить.

    ``ordinal`` — который это поток субтитров в файле, считая с нуля и
    считая **все** дорожки, включая картиночные. Именно так его понимают
    обе программы: mpv берёт `sid = ordinal + 1`, FFmpeg — `-map
    0:s:<ordinal>`. Номер потока в контейнере для этого не годится: у
    файла с двумя звуковыми дорожками субтитры начинаются с четвёртого.
    """

    ordinal: int
    language: str = ""
    title: str = ""
    codec: str = ""

    @property
    def label(self) -> str:
        """Как дорожка называется на экране.

        Название есть почти всегда и различает дорожки лучше языка: у
        одного файла бывает две русские — «Надписи» и «Полные».
        """
        return track_label(self.title, self.language, self.ordinal)


def subtitle_tracks(probe: object) -> list[SubtitleTrack]:
    """Текстовые дорожки файла по порядку. Картиночные не в счёт.

    Их не показать дёшево: вжечь PGS или VobSub в кадр можно только
    пережав всё видео, а качество ролика дороже. Про то, чего мы не умеем
    сделать дёшево, человека не спрашивают.
    """
    found: list[SubtitleTrack] = []
    for ordinal, stream in enumerate(getattr(probe, "subtitles", None) or []):
        codec = str(getattr(stream, "codec", "")).strip().lower()
        if codec not in TEXT_SUBTITLE_CODECS:
            continue
        found.append(
            SubtitleTrack(
                ordinal=ordinal,
                language=str(getattr(stream, "language", "") or ""),
                title=str(getattr(stream, "title", "") or ""),
                codec=codec,
            )
        )
    return found

# Сколько файлов берём из папки за раз. Полсотни сериалов в одном каталоге
# не редкость, а вот десять тысяч — это уже не плейлист.
MAX_FOLDER_ITEMS = 500

ITEM_LINK = "link"
ITEM_FILE = "file"

ORDER_NAME = "name"
ORDER_DATE = "date"
ORDER_SIZE = "size"

ORDERS: tuple[tuple[str, str], ...] = (
    (ORDER_NAME, "По названию"),
    (ORDER_DATE, "По дате изменения"),
    (ORDER_SIZE, "По размеру"),
)

_NUMBER = re.compile(r"(\d+)")


def file_dialog_filter() -> str:
    """Строка фильтра для диалога выбора файла — из того же списка."""
    masks = " ".join(f"*{suffix}" for suffix in sorted(VIDEO_SUFFIXES))
    return f"Видео ({masks})"


def natural_key(name: str) -> tuple[Any, ...]:
    """«Серия 2» идёт перед «Серия 10», а не после.

    Обычная сортировка строк ставит десятую серию второй, и плейлист из
    сезона играется в бессмысленном порядке.
    """
    parts = _NUMBER.split(name.casefold())
    return tuple(int(part) if part.isdigit() else part for part in parts)


@dataclass(slots=True)
class PlaylistItem:
    """Один ролик: ссылка на страницу или файл на диске."""

    id: str
    kind: str
    source: str
    title: str = ""
    size: int = 0

    @property
    def is_file(self) -> bool:
        return self.kind == ITEM_FILE

    def payload(self, *, current: bool = False) -> dict[str, Any]:
        return {
            "id": self.id,
            "kind": self.kind,
            "title": self.title or self.source or NO_TITLE,
            "isLink": self.kind == ITEM_LINK,
            "detail": format_size(self.size) if self.size else "",
            "current": current,
        }


def _new_id() -> str:
    return uuid.uuid4().hex[:12]


def scan_folder(
    folder: Path, order: str = ORDER_NAME, *, stopped: Callable[[], bool] | None = None,
) -> list[Path]:
    """Видеофайлы папки в нужном порядке. Вложенные папки не трогаем.

    Обход вложенных каталогов подтянул бы вместе с сезоном все черновики
    и обложки, лежащие рядом; захочет — добавит папку отдельно.
    """
    try:
        entries = []
        for path in folder.iterdir():
            if stopped is not None and stopped():
                return []
            if path.is_file() and path.suffix.lower() in VIDEO_SUFFIXES:
                entries.append(path)
    except OSError as exc:
        log.warning("Папку не удалось прочитать: %s", exc)
        return []

    return sort_files(entries, order, stopped=stopped)[:MAX_FOLDER_ITEMS]


def _file_sort_key(
    path: Path, order: str, stopped: Callable[[], bool] | None = None,
) -> tuple[Any, ...]:
    if stopped is not None and stopped():
        raise InterruptedError("Playlist sorting cancelled")
    name = natural_key(path.name)
    if order in (ORDER_DATE, ORDER_SIZE):
        try:
            value = float(getattr(path.stat(), "st_mtime" if order == ORDER_DATE else "st_size"))
        except OSError:
            value = 0.0
        return value, name
    return name


def sort_files(
    paths: list[Path], order: str, *, stopped: Callable[[], bool] | None = None,
) -> list[Path]:
    """Упорядочить файлы. По умолчанию — по названию, как в проводнике."""
    return sorted(paths, key=lambda path: _file_sort_key(path, order, stopped))


def sort_items(
    items: list[PlaylistItem], order: str, *, stopped: Callable[[], bool] | None = None,
) -> list[PlaylistItem]:
    links = [entry for entry in items if not entry.is_file]
    files = [entry for entry in items if entry.is_file]
    return links + sorted(files, key=lambda entry: _file_sort_key(Path(entry.source), order, stopped))


@dataclass(slots=True)
class Playlist:
    """Список к просмотру и место в нём."""

    items: list[PlaylistItem] = field(default_factory=list)
    current_id: str = ""

    # ------------------------------------------------------------ состояние

    def __len__(self) -> int:
        return len(self.items)

    @property
    def current(self) -> PlaylistItem | None:
        return self.item(self.current_id)

    def item(self, item_id: str) -> PlaylistItem | None:
        return next((entry for entry in self.items if entry.id == item_id), None)

    def index_of(self, item_id: str) -> int:
        for position, entry in enumerate(self.items):
            if entry.id == item_id:
                return position
        return -1

    def payload(self) -> list[dict[str, Any]]:
        return [entry.payload(current=entry.id == self.current_id) for entry in self.items]

    # ------------------------------------------------------------ пополнение

    def add_link(self, url: str, title: str = "") -> PlaylistItem:
        item = PlaylistItem(id=_new_id(), kind=ITEM_LINK, source=url, title=title or url)
        self.items.append(item)
        return item

    def add_file(self, path: Path) -> PlaylistItem | None:
        """Добавить файл. Неподдерживаемый и несуществующий не берём."""
        if not path.is_file() or path.suffix.lower() not in VIDEO_SUFFIXES:
            return None
        try:
            size = path.stat().st_size
        except OSError:
            size = 0
        return self.add_verified_file(path, size)

    def add_verified_file(self, path: Path, size: int) -> PlaylistItem | None:
        """Append metadata already verified by the caller's disk worker."""
        if path.suffix.lower() not in VIDEO_SUFFIXES:
            return None
        item = PlaylistItem(
            id=_new_id(), kind=ITEM_FILE, source=str(path), title=path.stem, size=size
        )
        self.items.append(item)
        return item

    def add_files(self, paths: Iterable[Path]) -> list[PlaylistItem]:
        """Добавить уже найденные файлы в этом порядке.

        Папку сканирует тот, кто спрашивает человека о дорожках, — один
        раз, — и в список идёт ровно то, о чём спросили. Второй обход
        диска отдавал бы другой список, если папка успела измениться, и
        стоил бы сетевой папке ещё одного полного прохода.
        """
        added = [item for path in paths if (item := self.add_file(path))]
        log.info("Из папки добавлено роликов: %s", len(added))
        return added

    def add_folder(self, folder: Path, order: str = ORDER_NAME) -> list[PlaylistItem]:
        """Добавить все видео из папки в выбранном порядке."""
        return self.add_files(scan_folder(folder, order))

    # ------------------------------------------------------------ правка

    def remove(self, item_id: str) -> bool:
        item = self.item(item_id)
        if item is None:
            return False
        # Убираем играющий — место в списке не теряем: дальше пойдёт следующий.
        if item.id == self.current_id:
            following = self.after(item_id)
            self.current_id = following.id if following else ""
        self.items.remove(item)
        return True

    def move(self, item_id: str, position: int) -> bool:
        item = self.item(item_id)
        if item is None:
            return False
        self.items.remove(item)
        self.items.insert(max(0, min(position, len(self.items))), item)
        return True

    def clear(self) -> None:
        self.items.clear()
        self.current_id = ""

    def reorder(self, order: str) -> None:
        """Пересортировать файлы, оставив ссылки в их порядке.

        У ссылки нет ни размера, ни даты, поэтому сортировать её не по чему;
        они остаются впереди в том порядке, в каком их добавили.
        """
        self.items = sort_items(self.items, order)

    # ------------------------------------------------------------ переходы

    def after(self, item_id: str) -> PlaylistItem | None:
        position = self.index_of(item_id)
        if position < 0 or position + 1 >= len(self.items):
            return None
        return self.items[position + 1]

    def before(self, item_id: str) -> PlaylistItem | None:
        position = self.index_of(item_id)
        if position <= 0:
            return None
        return self.items[position - 1]

    def start(self, item_id: str = "") -> PlaylistItem | None:
        """Сделать текущим указанный элемент или первый в списке."""
        item = self.item(item_id) if item_id else (self.items[0] if self.items else None)
        self.current_id = item.id if item else ""
        return item

    def advance(self) -> PlaylistItem | None:
        """Перейти к следующему. ``None`` — плейлист кончился."""
        following = self.after(self.current_id) if self.current_id else None
        self.current_id = following.id if following else ""
        return following

    def retreat(self) -> PlaylistItem | None:
        previous = self.before(self.current_id) if self.current_id else None
        if previous is not None:
            self.current_id = previous.id
        return previous
