"""Совместимость с Python 3.10 — тем, что стоит на VPS.

Разработка идёт на 3.12, сервер живёт на 3.10, и часть различий между ними
поведенческим тестом не поймать вовсе: на 3.12 обе ветки выглядят
одинаково рабочими. Такие различия проверяются по исходнику.
"""

from __future__ import annotations

import ast
from pathlib import Path

SOURCE = Path(__file__).resolve().parents[1] / "app" / "main.py"


def _names(node: ast.AST) -> list[str]:
    """Имена, перечисленные в ``except`` или ``suppress``."""
    if isinstance(node, ast.Name):
        return [node.id]
    if isinstance(node, ast.Attribute):
        return [f"{_names(node.value)[0]}.{node.attr}" if _names(node.value) else node.attr]
    if isinstance(node, ast.Tuple):
        return [name for item in node.elts for name in _names(item)]
    return []


def _handled_names() -> list[tuple[int, str]]:
    """Все имена исключений из ``except`` и ``contextlib.suppress``."""
    tree = ast.parse(SOURCE.read_text(encoding="utf-8"))
    found: list[tuple[int, str]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.ExceptHandler) and node.type is not None:
            found.extend((node.lineno, name) for name in _names(node.type))
        if isinstance(node, ast.Call):
            callee = node.func
            is_suppress = (
                isinstance(callee, ast.Attribute) and callee.attr == "suppress"
            ) or (isinstance(callee, ast.Name) and callee.id == "suppress")
            if is_suppress:
                found.extend(
                    (node.lineno, name) for item in node.args for name in _names(item)
                )
    return found


def test_timeouts_are_caught_by_the_asyncio_class_not_the_builtin():
    """Ключевое требование: отказ ``asyncio.wait_for`` действительно ловится.

    До Python 3.11 ``asyncio.TimeoutError`` и встроенный ``TimeoutError`` —
    разные классы, и встроенный не ловит первый вовсе. На 3.10, которая
    стоит на сервере, это отменяет разом три защиты: пропуск переставшего
    читать участника в рассылке, закрытие соединения без приветствия и
    остановку замершей загрузки. На 3.12 классы совпали, поэтому обычным
    тестом разницы не увидеть — сверяем по исходнику.
    """
    bare = [line for line, name in _handled_names() if name == "TimeoutError"]

    assert not bare, (
        f"{SOURCE.name}: строки {bare} ловят встроенный TimeoutError. "
        "На Python 3.10 он не ловит отказ asyncio.wait_for — "
        "пишите asyncio.TimeoutError."
    )


def test_the_asyncio_class_is_actually_used():
    """Защита самого теста: он бесполезен, если таймауты вообще не ловятся."""
    names = [name for _line, name in _handled_names()]

    assert names.count("asyncio.TimeoutError") >= 3
