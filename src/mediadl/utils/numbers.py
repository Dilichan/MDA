"""Число из чужого JSON — или ``None``.

yt-dlp и FFprobe отдают поля то числом, то строкой, то ``null``. Булево
и отрицательное для размера, битрейта, длительности и ширины кадра — не
значение, а мусор: отрицательный битрейт из битого потока доходил до
выбора качества как настоящий.

Бесконечность — тоже мусор, и она опаснее прочего: ``json.loads("1e400")``
разбирается в ``inf``, а ``int`` от неё бросает ``OverflowError``, которую
никто не ждёт. Разбор ссылки обрывался отказом «Не удалось выполнить
операцию». Ту же ловушку в сообщениях комнаты закрывает
``protocol.clean_count``.
"""

from __future__ import annotations

import math


def as_int(value: object) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError, OverflowError):
        return None
    if not math.isfinite(number):
        return None
    result = int(number)
    return result if result >= 0 else None


def as_float(value: object) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        result = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError, OverflowError):
        return None
    if not math.isfinite(result):
        return None
    return result if result >= 0 else None
