"""Битрейт ↔ размер файла ↔ длительность.

Одно правило на оценку размера у загрузчика и на лестницу качества
комнаты. Формула тривиальна, но именно поэтому её переписывали в каждом
месте заново — и одно из них уже учитывало контейнер, а другое нет.
"""

from __future__ import annotations


def bytes_for(kbps: float, seconds: float) -> int:
    """Сколько байт занимает поток такого битрейта за столько секунд."""
    return int(kbps * 1000 / 8 * seconds)


def kbps_for(size_bytes: float, seconds: float) -> int:
    """Какой битрейт даёт файл такого размера на такой длительности."""
    return int(size_bytes * 8 / 1000 / max(seconds, 0.001))


def seconds_for(size_bytes: float, kbps: float) -> float:
    """Сколько секунд такого битрейта помещается в столько байт."""
    return size_bytes * 8 / 1000 / max(kbps, 0.001)
