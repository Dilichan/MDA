"""Какие живые проверки гонит сборка. Список собирается сам.

Проверки вписывались в сборщик руками, и новая туда просто не попадала:
файл лежит в ``checks/``, запускается только если о нём вспомнили. Забыть
— вопрос времени, а узнать об этом можно лишь от пользователя.

Теперь каждая проверка объявляет о себе сама, двумя строками у себя
наверху::

    BUILD_CHECK = "fast"                    # или "full", или "manual"
    BUILD_ARGS = ["--width", "900"]         # необязательно

Значения:

``fast``
    Гоняется в каждой сборке. Работает без сети и без живого сервера,
    укладывается в пару минут.
``full``
    Только при ``build.ps1 -Full``: минуты работы. Для сборки, которую
    раздают людям.
``manual``
    В сборку не попадает никогда: нужен боевой сервер, файл от
    пользователя или тихая машина для замеров. Запускается руками.

Объявление обязательно: без него падает ``test_checks_registry`` — иначе
новая проверка молча не гонялась бы годами.

Запуск::

    .venv\\Scripts\\python.exe -m checks.registry --level fast
    .venv\\Scripts\\python.exe -m checks.registry --list
"""

from __future__ import annotations

import argparse
import ast
import sys
from pathlib import Path

CHECKS_DIR = Path(__file__).resolve().parent

# Модули без собственной проверки: общий код и этот файл.
NOT_A_CHECK = {"__init__", "common", "metrics", "registry", "sandbox"}

LEVELS = ("fast", "full", "manual")


def declared_level(source: Path) -> tuple[str | None, list[str]]:
    """Уровень и аргументы, объявленные модулем.

    Читается разбором исходника, а не импортом: импорт проверки поднимает
    Qt, подменяет каталог данных и стоит секунд, а нам нужны две строки.
    """
    tree = ast.parse(source.read_text(encoding="utf-8"))
    level: str | None = None
    arguments: list[str] = []

    for node in tree.body:
        if not isinstance(node, ast.Assign):
            continue
        for target in node.targets:
            if not isinstance(target, ast.Name):
                continue
            if target.id == "BUILD_CHECK" and isinstance(node.value, ast.Constant):
                level = str(node.value.value)
            elif target.id == "BUILD_ARGS":
                with_values = ast.literal_eval(node.value)
                arguments = [str(item) for item in with_values]

    return level, arguments


def all_checks() -> dict[str, tuple[str | None, list[str]]]:
    """Все проверки каталога: имя → (уровень, аргументы)."""
    found: dict[str, tuple[str | None, list[str]]] = {}
    for source in sorted(CHECKS_DIR.glob("*.py")):
        if source.stem in NOT_A_CHECK:
            continue
        found[source.stem] = declared_level(source)
    return found


def commands(level: str) -> list[list[str]]:
    """Что запускать на этом уровне. ``full`` включает в себя ``fast``."""
    wanted = {"fast"} if level == "fast" else {"fast", "full"}
    result: list[list[str]] = []
    for name, (declared, arguments) in all_checks().items():
        if declared in wanted:
            result.append(["-m", f"checks.{name}", *arguments])
    return result


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--level", choices=("fast", "full"), default="fast")
    parser.add_argument("--list", action="store_true",
                        help="показать все проверки и их уровни")
    arguments = parser.parse_args()

    if arguments.list:
        for name, (level, extra) in all_checks().items():
            tail = " " + " ".join(extra) if extra else ""
            print(f"{name:12} {level or 'НЕ ОБЪЯВЛЕН':10}{tail}")
        return 0

    # По строке на проверку: сборщик читает вывод и запускает их по очереди.
    for command in commands(arguments.level):
        print(" ".join(command))
    return 0


if __name__ == "__main__":
    sys.exit(main())
