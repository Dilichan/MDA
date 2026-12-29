"""Значение из интерфейса — в тип поля.

QML отдаёт строки и числа, поле модели ждёт bool, int, float, список или
строку. Правило одно на настройки и на параметры задачи: две копии
разошлись бы на первом же новом слове для «да» — и один и тот же
переключатель читался бы по-разному в настройках и в задаче.
"""

from __future__ import annotations

from typing import Any

# Что из строки считается «да». Всё остальное — «нет».
TRUTHY_WORDS = frozenset({"1", "true", "да", "yes", "on"})


def coerce_value(value: Any, kind: type) -> Any:
    """Привести ``value`` к ``kind``; негодное — ``ValueError`` или ``TypeError``."""
    if kind is bool:
        if isinstance(value, str):
            return value.strip().lower() in TRUTHY_WORDS
        return bool(value)
    if kind is int:
        return int(float(value))
    if kind is float:
        return float(value)
    if kind is list:
        if isinstance(value, str):
            return [item.strip() for item in value.split(",") if item.strip()]
        return list(value)
    if kind is str:
        return str(value)
    return value


def kind_of(current: Any) -> type:
    """Тип поля по его нынешнему значению; ``bool`` раньше ``int`` — он его подкласс."""
    for kind in (bool, int, float, list, str):
        if isinstance(current, kind):
            return kind
    return object
