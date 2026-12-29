"""Шаблоны имён файлов и санитизация под Windows (разделы 24–25 ТЗ)."""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Collection
from pathlib import Path
from typing import Any

# Символы, запрещённые в именах файлов Windows.
_FORBIDDEN_CHARS = '<>:"/\\|?*'
_FORBIDDEN_RE = re.compile(r'[<>:"/\\|?*\x00-\x1f]')

# Зарезервированные имена устройств Windows (регистр не важен, с любым расширением).
_RESERVED_NAMES = frozenset(
    {"CON", "PRN", "AUX", "NUL"}
    | {f"COM{i}" for i in range(1, 10)}
    | {f"LPT{i}" for i in range(1, 10)}
)

# Максимальная длина основы имени. Полный путь Windows ограничен 260 символами,
# оставляем запас на каталог, суффиксы вида " (1)" и расширение.
MAX_STEM_LENGTH = 150

# Тот же предел в единицах UTF-16 — ими меряет имя NTFS (не больше 255).
# Буква вида 𝐀 из «красивых» подписей рилсов — одна буква для Python, но две
# единицы для NTFS: название в 150 таких букв давало 300, и ролик, скачанный
# целиком, не сохранялся — вдобавок под видом «нет прав на запись». Запас —
# под временное имя загрузки (ещё 27), суффикс « (1)» и расширение.
MAX_STEM_UTF16 = 200

# Предел всего пути, пока в Windows не включены длинные пути (по умолчанию
# выключены): MAX_PATH = 260 вместе с завершающим нулём. Путь длиннее система
# отвергает как «не удаётся найти указанный путь». Основа в 200 единиц влезала
# в имя, но в папку загрузок по умолчанию у учётной записи «Пользователь» весь
# путь уже не влезал.
MAX_PATH_UTF16 = 259

# На сколько имя вырастает после выбора основы: « [video]» у отдельных
# дорожек, « (9999)» при совпадении, язык субтитров вроде «.zh-Hans-orig» с
# расширением и временное имя публикации `.{имя}.{задача}.mda-part`.
NAME_GROWTH_UTF16 = 64

# Меньше основу не режем даже в очень глубокой папке: имя из пары букв
# ничего не скажет, а путь там не влезет всё равно.
MIN_STEM_UTF16 = 16

# Предел имени на ext4, btrfs и xfs — 255 **байт** UTF-8, а не букв:
# кириллица занимает два байта, «красивые» буквы и эмодзи — четыре.
# Название из 150 кириллических букв на Linux не сохранялось вовсе
# («File name too long»). Правило одно на все системы: имена одинаковые
# везде, а файл, перенесённый на телефон или флешку с ext4, не теряется.
MAX_NAME_BYTES = 255

# Сколько байт остаётся основе: хвост имени (NAME_GROWTH_UTF16) — латиница
# и цифры, байт на знак.
MAX_STEM_BYTES = MAX_NAME_BYTES - NAME_GROWTH_UTF16

AVAILABLE_TOKENS: tuple[str, ...] = (
    "title", "author", "platform", "id", "date", "resolution",
    "width", "height", "fps", "format", "ext", "playlist", "playlist_index",
    "duration", "quality",
)

DEFAULT_TEMPLATE = "{title}"

_TOKEN_RE = re.compile(r"\{(\w+)\}")


class ConflictPolicy:
    """Поведение при совпадении имени файла."""

    ASK = "ask"
    RENAME = "rename"
    OVERWRITE = "overwrite"
    SKIP = "skip"

    ALL = (ASK, RENAME, OVERWRITE, SKIP)
    # Что вправе ответить окно на вопрос о совпавшем имени: всё, кроме
    # «спросить». Список настроек и ответы окна берутся отсюда же.
    ANSWERS = (RENAME, OVERWRITE, SKIP)


def sanitize_component(value: str, *, replacement: str = "") -> str:
    """Очистить строку для использования как часть имени файла.

    Удаляет запрещённые символы, управляющие коды, схлопывает пробелы,
    убирает завершающие пробелы и точки.
    """
    if not value:
        return ""

    text = unicodedata.normalize("NFC", str(value))
    text = _FORBIDDEN_RE.sub(replacement, text)
    # Неразрывные пробелы и прочие «невидимки» → обычный пробел.
    text = re.sub("[\u00a0\u1680\u2000-\u200f\u2028-\u202f\u205f-\u206f\u3000\ufeff]", " ", text)
    text = re.sub(r"\s+", " ", text).strip()
    # Windows не допускает завершающих точек и пробелов.
    text = text.rstrip(" .")
    return text


def fit_stem(
    text: str,
    max_length: int = MAX_STEM_LENGTH,
    max_units: int = MAX_STEM_UTF16,
    max_bytes: int = MAX_STEM_BYTES,
) -> str:
    """Обрезать основу имени по буквам, единицам UTF-16 и байтам UTF-8.

    Python режет строку по буквам и суррогатную пару не разорвёт: буква вне
    основной плоскости для него одна, но NTFS считает её за две, а ext4 —
    за четыре байта.
    """
    text = text[:max_length]
    units = size = 0
    for index, letter in enumerate(text):
        units += 2 if ord(letter) > 0xFFFF else 1
        size += len(letter.encode("utf-8"))
        if units > max_units or size > max_bytes:
            return text[:index]
    return text


def stem_room(directory: Path) -> int:
    """Сколько единиц UTF-16 остаётся основе имени файла в папке ``directory``.

    Предел имени NTFS и предел всего пути вместе: чем глубже папка, тем
    короче основа, и самый длинный файл рядом с роликом — временный или
    субтитры отдельных дорожек — всё равно влезает в MAX_PATH.
    """
    folder = len(str(directory.absolute()).encode("utf-16-le")) // 2
    room = MAX_PATH_UTF16 - folder - 1 - NAME_GROWTH_UTF16
    return max(MIN_STEM_UTF16, min(MAX_STEM_UTF16, room))


def is_reserved(stem: str) -> bool:
    return stem.split(".")[0].strip().upper() in _RESERVED_NAMES


def sanitize_filename(
    name: str,
    *,
    max_length: int = MAX_STEM_LENGTH,
    max_units: int = MAX_STEM_UTF16,
    max_bytes: int = MAX_STEM_BYTES,
    fallback: str = "media",
) -> str:
    """Полная санитизация основы имени файла (без расширения)."""
    cleaned = sanitize_component(name)

    if not cleaned:
        cleaned = fallback

    if is_reserved(cleaned):
        cleaned = f"_{cleaned}"

    fitted = fit_stem(cleaned, max_length, max_units, max_bytes)
    if fitted != cleaned:
        cleaned = fitted.rstrip(" .")
        if not cleaned:
            cleaned = fallback

    cleaned = cleaned.rstrip(" .")
    return cleaned or fallback


def without_extension(name: str, known: Collection[str]) -> str:
    """Имя без расширения — только если это расширение из ``known``.

    ``Path(name).stem`` режет по последней точке любое окончание: «Лекция
    12.05.2026» становилась «Лекция 12.05», «Выпуск 3.5» — «Выпуск 3».
    """
    stem, dot, suffix = name.rpartition(".")
    if dot and stem and suffix.lower() in {extension.lower() for extension in known}:
        return stem
    return name


def sanitize_relative_path(value: str) -> str:
    """Очистить относительный путь (для плейлистов: ``Плейлист/Видео``).

    Защита от path traversal: ``..`` и абсолютные пути отбрасываются.
    """
    parts: list[str] = []
    for raw in re.split(r"[\\/]+", value):
        piece = sanitize_component(raw)
        if not piece or piece in {".", ".."}:
            continue
        if is_reserved(piece):
            piece = f"_{piece}"
        parts.append(fit_stem(piece))
    return "/".join(parts)


def apply_template(template: str, values: dict[str, Any]) -> str:
    """Подставить значения в шаблон имени.

    Неизвестные переменные заменяются пустой строкой (не ломают имя).
    Пустые значения не оставляют висящих разделителей вида ``" - "``.
    """
    if not template.strip():
        template = DEFAULT_TEMPLATE

    def substitute(match: re.Match[str]) -> str:
        key = match.group(1)
        raw = values.get(key)
        if raw is None:
            return ""
        return sanitize_component(str(raw))

    result = _TOKEN_RE.sub(substitute, template)

    # Схлопнуть разделители, оставшиеся от пустых переменных.
    result = re.sub(r"\[\s*\]|\(\s*\)|\{\s*\}", "", result)
    result = re.sub(r"(\s*[-–—_·]\s*){2,}", " - ", result)
    result = re.sub(r"^\s*[-–—_·]+\s*", "", result)
    result = re.sub(r"\s*[-–—_·]+\s*$", "", result)
    result = re.sub(r"\s{2,}", " ", result).strip()

    return sanitize_filename(result)


def build_template_values(
    *,
    title: str | None = None,
    author: str | None = None,
    platform: str | None = None,
    media_id: str | None = None,
    upload_date: str | None = None,
    width: int | None = None,
    height: int | None = None,
    fps: float | None = None,
    container: str | None = None,
    playlist: str | None = None,
    playlist_index: int | None = None,
    duration: float | None = None,
    quality: str | None = None,
) -> dict[str, Any]:
    """Собрать словарь переменных шаблона из метаданных."""
    resolution = ""
    if width and height:
        resolution = f"{width}x{height}"
    elif height:
        resolution = f"{height}p"

    fps_value = ""
    if fps:
        fps_value = str(int(fps)) if float(fps).is_integer() else f"{fps:.2f}".rstrip("0").rstrip(".")

    duration_value = ""
    if duration:
        total = int(duration)
        duration_value = f"{total // 60:02d}-{total % 60:02d}"

    return {
        "title": title or "",
        "author": author or "",
        "platform": platform or "",
        "id": media_id or "",
        "date": (upload_date or "")[:8],
        "resolution": resolution,
        "width": width or "",
        "height": height or "",
        "fps": fps_value,
        "format": (container or "").lstrip("."),
        "ext": (container or "").lstrip("."),
        "playlist": playlist or "",
        "playlist_index": f"{playlist_index:03d}" if playlist_index else "",
        "duration": duration_value,
        "quality": quality or "",
    }


def resolve_output_path(
    directory: Path,
    stem: str,
    extension: str,
    policy: str = ConflictPolicy.RENAME,
    *,
    taken: Collection[Path] = (),
    prepared_stem: bool = False,
) -> tuple[Path, bool]:
    """Вычислить итоговый путь с учётом политики конфликтов.

    ``taken`` — имена, которых на диске ещё нет, но они уже чьи-то: файл
    под ними как раз записывается. Для политики они заняты так же, как
    лежащие файлы.

    ``prepared_stem`` сохраняет уже подготовленное полное имя публикации:
    повторная обрезка основы может потерять языковую метку субтитров.

    Возвращает ``(путь, нужно_ли_пропустить)``.
    """
    ext = extension if extension.startswith(".") else f".{extension}"
    safe_stem = stem if prepared_stem else sanitize_filename(stem)
    candidate = directory / f"{safe_stem}{ext}"

    def busy(path: Path) -> bool:
        return path in taken or path.exists()

    if not busy(candidate):
        return candidate, False

    if policy == ConflictPolicy.OVERWRITE:
        return candidate, False
    if policy == ConflictPolicy.SKIP:
        return candidate, True

    # RENAME и ASK (после подтверждения) — подобрать свободное имя.
    for index in range(1, 10_000):
        alternative = directory / f"{safe_stem} ({index}){ext}"
        if not busy(alternative):
            return alternative, False
    return directory / f"{safe_stem} ({id(candidate)}){ext}", False


def validate_template(template: str) -> str | None:
    """Проверить шаблон. Возвращает текст ошибки или ``None``."""
    if not template.strip():
        return "Шаблон не может быть пустым"

    unknown = [t for t in _TOKEN_RE.findall(template) if t not in AVAILABLE_TOKENS]
    if unknown:
        return "Неизвестные переменные: " + ", ".join(f"{{{t}}}" for t in unknown)

    stripped = _TOKEN_RE.sub("", template)
    bad = [ch for ch in stripped if ch in _FORBIDDEN_CHARS]
    if bad:
        return "Недопустимые символы: " + " ".join(sorted(set(bad)))

    if not _TOKEN_RE.search(template):
        return "Шаблон должен содержать хотя бы одну переменную, например {title}"

    return None


# Так yt-dlp называет субтитры рядом с роликом: ``media.ru.srt``,
# ``media.en-US.vtt``. Язык — второй кусок с конца, и только если он похож
# на языковую метку: иначе «Название.ролика.srt» отдало бы «ролика».
_LANGUAGE_TAG = re.compile(r"[A-Za-z]{2,3}(?:-[A-Za-z0-9]{2,8})?")


def subtitle_tag(path: Path) -> str:
    """Полная языковая метка из имени: ``media.en-US.srt`` → ``en-US``.

    Нужна имени отдельного файла: если отбросить регион, выбранные вместе
    ``en`` и ``en-US`` получат одно имя и одна дорожка затрёт другую.
    """
    parts = path.name.split(".")
    if len(parts) < 3:
        return ""
    candidate = parts[-2]
    return candidate if _LANGUAGE_TAG.fullmatch(candidate) else ""


def subtitle_language(path: Path) -> str:
    """Базовый язык субтитров по имени файла: ``media.ru.srt`` → ``ru``.

    Одно место на этот разбор: воркер подписывает им файлы рядом с роликом,
    а конвертер — дорожки внутри контейнера. Две реализации уже разошлись:
    одна брала ``stem[-3:]`` и писала в контейнер язык ``.ru``.

    Регион отбрасывается: контейнеру и плееру нужен язык, а ``en-US`` они
    прочли бы как незнакомый.
    """
    tag = subtitle_tag(path)
    return tag.split("-", 1)[0].lower() if tag else ""


# Двухбуквенный код (ISO 639-1) → трёхбуквенный (ISO 639-2/T). Список
# закрытый: языки, на которых видеосервисы отдают субтитры.
_THREE_LETTER = {
    "af": "afr", "am": "amh", "ar": "ara", "az": "aze", "be": "bel", "bg": "bul",
    "bn": "ben", "bs": "bos", "ca": "cat", "cs": "ces", "cy": "cym", "da": "dan",
    "de": "deu", "el": "ell", "en": "eng", "eo": "epo", "es": "spa", "et": "est",
    "eu": "eus", "fa": "fas", "fi": "fin", "fr": "fra", "ga": "gle", "gl": "glg",
    "he": "heb", "hi": "hin", "hr": "hrv", "hu": "hun", "hy": "hye", "id": "ind",
    "is": "isl", "it": "ita", "ja": "jpn", "ka": "kat", "kk": "kaz", "km": "khm",
    "kn": "kan", "ko": "kor", "ky": "kir", "lo": "lao", "lt": "lit", "lv": "lav",
    "mk": "mkd", "ml": "mal", "mn": "mon", "mr": "mar", "ms": "msa", "my": "mya",
    "ne": "nep", "nl": "nld", "no": "nor", "pa": "pan", "pl": "pol", "pt": "por",
    "ro": "ron", "ru": "rus", "si": "sin", "sk": "slk", "sl": "slv", "sq": "sqi",
    "sr": "srp", "sv": "swe", "sw": "swa", "ta": "tam", "te": "tel", "th": "tha",
    "tl": "tgl", "tr": "tur", "uk": "ukr", "ur": "urd", "uz": "uzb", "vi": "vie",
    "zh": "zho",
}


def three_letter_language(code: str) -> str:
    """Код языка для контейнеров семейства MP4: ``ru`` → ``rus``.

    MP4 и MOV пишут язык дорожки тремя буквами и двухбуквенный код молча
    выбрасывают: встроенные субтитры оставались вовсе без подписи, и в
    плеере вместо «Русские» и «English» человек видел «Track 1» и
    «Track 2». В MKV подписи были правильные — оттого и не замечали.

    Незнакомый код возвращается как есть: хуже, чем было, не станет, а
    угадывать за человека нечего.
    """
    return _THREE_LETTER.get(code.lower(), code)
