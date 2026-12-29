"""Ярлык freedesktop.org (``.desktop``): строка запуска и текст файла.

Формат — Desktop Entry Specification. Ярлык нужен автозапуску
(``~/.config/autostart``), а затем и меню приложений
(``~/.local/share/applications``); правила записи у них одни, и держать их
надо в одном месте: путь с пробелом, кавычкой или знаком ``%``, записанный
без них, запускает не то или не запускает ничего — молча.
"""

from __future__ import annotations

import re
from collections.abc import Sequence

# Знаки, из-за которых аргумент берётся в кавычки (спецификация, раздел
# «The Exec key»).
_RESERVED = frozenset(" \t\n\"'\\><~|&;$*?#()`")

# Внутри кавычек эти четыре знака пишутся с обратной косой.
_QUOTED_ESCAPE = re.compile(r'(["`$\\])')


def exec_value(command: Sequence[str]) -> str:
    """Значение ключа ``Exec``: аргументы по правилам спецификации.

    Сначала правила самого Exec: ``%`` — начало подстановки (``%f``,
    ``%u``) и пишется ``%%``, аргумент с особыми знаками — в кавычках.
    Потом правила любой строки ярлыка: обратная коса удваивается ещё раз.
    Поэтому одна обратная коса в пути становится в файле четырьмя.
    """
    parts = []
    for argument in command:
        argument = argument.replace("%", "%%")
        if not argument or any(character in _RESERVED for character in argument):
            argument = '"' + _QUOTED_ESCAPE.sub(r"\\\1", argument) + '"'
        parts.append(argument)
    return _string_value(" ".join(parts))


def _string_value(text: str) -> str:
    """Строка ярлыка: обратная коса и управляющие знаки — escape-последовательностями."""
    return (
        text.replace("\\", "\\\\")
        .replace("\n", "\\n")
        .replace("\t", "\\t")
        .replace("\r", "\\r")
    )


def entry_text(*, name: str, command: Sequence[str], comment: str = "") -> str:
    """Текст ярлыка приложения, которое запускается командой ``command``."""
    lines = [
        "[Desktop Entry]",
        "Type=Application",
        f"Name={_string_value(name)}",
    ]
    if comment:
        lines.append(f"Comment={_string_value(comment)}")
    lines += [
        f"Exec={exec_value(command)}",
        "Terminal=false",
    ]
    return "\n".join(lines) + "\n"
