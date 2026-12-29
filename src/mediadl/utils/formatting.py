"""Человекочитаемое форматирование размеров, скорости, времени (раздел 37 ТЗ)."""

from __future__ import annotations

_SIZE_UNITS = ("Б", "КБ", "МБ", "ГБ", "ТБ")


def _decimal(value: float, digits: int) -> str:
    """Число с запятой в качестве десятичного разделителя."""
    return f"{value:.{digits}f}".replace(".", ",")


def format_size(num_bytes: float | None) -> str:
    """``1300000`` → ``1,24 МБ``. Для неизвестного значения — прочерк."""
    if num_bytes is None or num_bytes < 0:
        return "—"
    size = float(num_bytes)
    if size < 1024:
        return f"{int(size)} Б"
    index = 0
    while size >= 1024 and index < len(_SIZE_UNITS) - 1:
        size /= 1024.0
        index += 1
    digits = 2 if size < 10 else (1 if size < 100 else 0)
    return f"{_decimal(size, digits)} {_SIZE_UNITS[index]}"


def format_speed(bytes_per_second: float | None) -> str:
    """``8800000`` → ``8,4 МБ/с``.

    У скорости один знак после запятой: она меняется каждую секунду,
    и второй знак только мельтешит в интерфейсе.
    """
    if not bytes_per_second or bytes_per_second <= 0:
        return "—"

    size = float(bytes_per_second)
    if size < 1024:
        return f"{int(size)} Б/с"

    index = 0
    while size >= 1024 and index < len(_SIZE_UNITS) - 1:
        size /= 1024.0
        index += 1

    digits = 1 if size < 100 else 0
    return f"{_decimal(size, digits)} {_SIZE_UNITS[index]}/с"


def format_eta(seconds: float | None) -> str:
    """``134`` → ``2 минуты 14 секунд``."""
    if seconds is None or seconds < 0:
        return "—"
    total = round(seconds)
    if total < 1:
        return "меньше секунды"

    hours, remainder = divmod(total, 3600)
    minutes, secs = divmod(remainder, 60)

    parts: list[str] = []
    if hours:
        parts.append(f"{hours} {_plural(hours, 'час', 'часа', 'часов')}")
    if minutes:
        parts.append(f"{minutes} {_plural(minutes, 'минута', 'минуты', 'минут')}")
    if secs and not hours:
        parts.append(f"{secs} {_plural(secs, 'секунда', 'секунды', 'секунд')}")
    return " ".join(parts) if parts else "меньше секунды"


def format_seconds(seconds: float, *, signed: bool = False) -> str:
    """Секунды с десятой: ``3.24`` → ``3,2 с``, со знаком — ``+0,4 с``.

    Для строк состояния плеера: запас буфера и расхождение с комнатой.
    Они шли точкой в обход этого модуля, и «запас 3.2 с» стояло в одной
    строке с «сеть 1,2 МБ/с» — два десятичных разделителя рядом.
    """
    text = f"{seconds:+.1f}" if signed else f"{seconds:.1f}"
    return text.replace(".", ",") + " с"


def format_duration(seconds: float | None) -> str:
    """Длительность ролика в виде ``00:47`` или ``1:12:05``."""
    if seconds is None or seconds < 0:
        return "—"
    total = round(seconds)
    hours, remainder = divmod(total, 3600)
    minutes, secs = divmod(remainder, 60)
    if hours:
        return f"{hours}:{minutes:02d}:{secs:02d}"
    return f"{minutes:02d}:{secs:02d}"


def format_bitrate(kbits: float | None) -> str:
    """``1234.5`` (кбит/с) → ``1,2 Мбит/с``."""
    if not kbits or kbits <= 0:
        return "—"
    if kbits >= 1000:
        return f"{_decimal(kbits / 1000, 1)} Мбит/с"
    return f"{round(kbits)} кбит/с"


def format_resolution(width: int | None, height: int | None) -> str:
    """``1080 × 1920`` — полное разрешение, а не только высота (раздел 28)."""
    if not width or not height:
        if height:
            return f"{height}p"
        return "—"
    return f"{width} × {height}"


def format_resolution_labeled(width: int | None, height: int | None) -> str:
    """Для горизонтальных видео добавляет привычное ``1080p``."""
    base = format_resolution(width, height)
    if width and height and width > height:
        return f"{base} · {height}p"
    return base


def orientation_of(width: int | None, height: int | None) -> str:
    """``vertical`` / ``horizontal`` / ``square`` / ``unknown``."""
    if not width or not height:
        return "unknown"
    if height > width:
        return "vertical"
    if width > height:
        return "horizontal"
    return "square"


ORIENTATION_LABELS = {
    "vertical": "вертикальное",
    "horizontal": "горизонтальное",
    "square": "квадратное",
    "unknown": "неизвестно",
}


def orientation_label(orientation: str) -> str:
    return ORIENTATION_LABELS.get(orientation, "неизвестно")




def format_date(compact: str | None) -> str:
    """``20260804`` → ``04.08.2026``."""
    if not compact:
        return ""
    digits = "".join(ch for ch in compact if ch.isdigit())
    if len(digits) != 8:
        return compact
    return f"{digits[6:8]}.{digits[4:6]}.{digits[0:4]}"


def _plural(number: int, one: str, few: str, many: str) -> str:
    """Русские окончания: 1 минута, 2 минуты, 5 минут."""
    n = abs(number) % 100
    if 11 <= n <= 14:
        return many
    n %= 10
    if n == 1:
        return one
    if 2 <= n <= 4:
        return few
    return many


def plural(number: int, one: str, few: str, many: str) -> str:
    """Публичная обёртка над склонением (используется контроллерами интерфейса)."""
    return _plural(number, one, few, many)
