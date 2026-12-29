"""Построение карты кода — справочника по всем модулям и функциям проекта.

Зачем: чтобы найти нужную функцию, не нужно читать пятьдесят файлов. Карта
даёт полный список того, что уже написано, и не даёт написать это второй раз
под другим именем.

Формируется два файла:

* ``docs/CODEMAP.md``      — читаемый список для человека и ИИ-агента;
* ``docs/code_index.json`` — то же самое для поиска из скриптов.

Запуск:
    python scripts/index_code.py           создать карту
    python scripts/index_code.py --check    проверить, что карта не устарела
"""

from __future__ import annotations

import argparse
import ast
import json
import sys
from dataclasses import asdict, dataclass, field
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SOURCE = ROOT / "src" / "mediadl"
DOCS = ROOT / "docs"
CODEMAP = DOCS / "CODEMAP.md"
INDEX_JSON = DOCS / "code_index.json"

# Назначение пакетов — задаётся здесь, чтобы карта объясняла структуру,
# а не только перечисляла файлы.
PACKAGE_PURPOSE: dict[str, str] = {
    "app": "Запуск приложения: подготовка окружения, Qt, загрузка QML",
    "config": "Настройки и справочники допустимых значений",
    "core": "Модели данных, общие для всех слоёв",
    "database": "SQLite: схема, история загрузок, состояние очереди",
    "downloader": "yt-dlp: метаданные, выбор форматов, исполнение задачи",
    "media": "FFmpeg и FFprobe: объединение, преобразование, ускорение",
    "queue": "Очередь задач и защита от дубликатов",
    "services": "Побочные службы: cookies, буфер обмена, обновления, очистка",
    "ui": "Контроллеры и модели для QML",
    "utils": "Разбор ссылок, имена файлов, пути, форматирование, журнал",
}


@dataclass(slots=True)
class Symbol:
    name: str
    kind: str                    # function | method | class
    signature: str
    summary: str
    line: int
    parent: str = ""


@dataclass(slots=True)
class Module:
    path: str                    # mediadl/utils/paths.py
    package: str                 # utils
    summary: str
    symbols: list[Symbol] = field(default_factory=list)


# ---------------------------------------------------------------- разбор


def _first_line(node: ast.AST) -> str:
    """Первая строка docstring — короткое описание символа."""
    doc = ast.get_docstring(node)  # type: ignore[arg-type]
    if not doc:
        return ""
    for line in doc.strip().splitlines():
        cleaned = line.strip()
        if cleaned:
            return cleaned
    return ""


def _signature(node: ast.FunctionDef | ast.AsyncFunctionDef) -> str:
    """Сигнатура без аннотаций типов — коротко и читаемо."""
    args = node.args
    parts: list[str] = []

    for argument in args.posonlyargs + args.args:
        if argument.arg not in {"self", "cls"}:
            parts.append(argument.arg)
    if args.vararg:
        parts.append(f"*{args.vararg.arg}")
    if args.kwonlyargs:
        if not args.vararg:
            parts.append("*")
        parts.extend(argument.arg for argument in args.kwonlyargs)
    if args.kwarg:
        parts.append(f"**{args.kwarg.arg}")

    return f"{node.name}({', '.join(parts)})"


def _is_public(name: str) -> bool:
    return not name.startswith("_") or (name.startswith("__") and name.endswith("__"))


def parse_module(path: Path) -> Module | None:
    try:
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    except (OSError, SyntaxError) as exc:
        print(f"Пропущен {path}: {exc}", file=sys.stderr)
        return None

    relative = path.relative_to(SOURCE.parent).as_posix()
    package = path.relative_to(SOURCE).parts[0] if path.parent != SOURCE else ""

    module = Module(path=relative, package=package, summary=_first_line(tree))

    for node in tree.body:
        if isinstance(node, ast.ClassDef):
            module.symbols.append(
                Symbol(
                    name=node.name,
                    kind="class",
                    signature=node.name,
                    summary=_first_line(node),
                    line=node.lineno,
                )
            )
            for item in node.body:
                if isinstance(item, ast.FunctionDef | ast.AsyncFunctionDef) and _is_public(item.name):
                    module.symbols.append(
                        Symbol(
                            name=item.name,
                            kind="method",
                            signature=_signature(item),
                            summary=_first_line(item),
                            line=item.lineno,
                            parent=node.name,
                        )
                    )

        elif isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef) and _is_public(node.name):
            module.symbols.append(
                Symbol(
                    name=node.name,
                    kind="function",
                    signature=_signature(node),
                    summary=_first_line(node),
                    line=node.lineno,
                )
            )

    return module


def collect() -> list[Module]:
    modules: list[Module] = []
    for path in sorted(SOURCE.rglob("*.py")):
        if path.name == "__init__.py" and path.stat().st_size < 200:
            continue
        module = parse_module(path)
        if module is not None and module.symbols:
            modules.append(module)
    return modules


# ---------------------------------------------------------------- вывод


def render_markdown(modules: list[Module]) -> str:
    total_symbols = sum(len(m.symbols) for m in modules)

    lines: list[str] = [
        "# Карта кода",
        "",
        "Файл создаётся автоматически: `python scripts/index_code.py`.",
        "Править вручную бессмысленно — изменения затрутся.",
        "",
        "**Зачем нужен.** Прежде чем писать новую функцию, найдите её здесь —",
        "скорее всего, она уже есть. Дубликаты потом невозможно сопровождать:",
        "исправление уезжает в одну копию, а ошибка остаётся во второй.",
        "",
        f"Модулей: {len(modules)} · публичных символов: {total_symbols}",
        "",
        "## Как искать",
        "",
        "```bash",
        "# по названию",
        'grep -i "формат" docs/CODEMAP.md',
        "",
        "# по имени функции",
        'grep -n "format_size" docs/CODEMAP.md',
        "```",
        "",
    ]

    by_package: dict[str, list[Module]] = {}
    for module in modules:
        by_package.setdefault(module.package, []).append(module)

    for package in sorted(by_package, key=lambda name: (name == "", name)):
        title = package or "корень пакета"
        purpose = PACKAGE_PURPOSE.get(package, "")
        lines.append(f"## {title}")
        lines.append("")
        if purpose:
            lines.append(f"*{purpose}*")
            lines.append("")

        for module in by_package[package]:
            lines.append(f"### `{module.path}`")
            lines.append("")
            if module.summary:
                lines.append(module.summary)
                lines.append("")

            current_class = ""
            for symbol in module.symbols:
                if symbol.kind == "class":
                    current_class = symbol.name
                    summary = f" — {symbol.summary}" if symbol.summary else ""
                    lines.append(f"- **class `{symbol.name}`**{summary}")
                elif symbol.kind == "method":
                    if symbol.parent != current_class:
                        current_class = symbol.parent
                    summary = f" — {symbol.summary}" if symbol.summary else ""
                    lines.append(f"  - `{symbol.signature}`{summary}")
                else:
                    summary = f" — {symbol.summary}" if symbol.summary else ""
                    lines.append(f"- `{symbol.signature}`{summary}")
            lines.append("")

    return "\n".join(lines) + "\n"


def render_json(modules: list[Module]) -> str:
    payload = {
        "modules": [
            {
                "path": module.path,
                "package": module.package,
                "summary": module.summary,
                "symbols": [asdict(symbol) for symbol in module.symbols],
            }
            for module in modules
        ]
    }
    return json.dumps(payload, ensure_ascii=False, indent=2) + "\n"


# ---------------------------------------------------------------- точка входа


def main() -> int:
    parser = argparse.ArgumentParser(description="Карта кода проекта")
    parser.add_argument(
        "--check",
        action="store_true",
        help="только проверить, что карта соответствует коду (для CI)",
    )
    arguments = parser.parse_args()

    modules = collect()
    markdown = render_markdown(modules)
    index = render_json(modules)

    if arguments.check:
        stale: list[str] = []
        if not CODEMAP.exists() or CODEMAP.read_text(encoding="utf-8") != markdown:
            stale.append(str(CODEMAP.relative_to(ROOT)))
        if not INDEX_JSON.exists() or INDEX_JSON.read_text(encoding="utf-8") != index:
            stale.append(str(INDEX_JSON.relative_to(ROOT)))

        if stale:
            print("Карта кода устарела: " + ", ".join(stale))
            print("Выполните: python scripts/index_code.py")
            return 1

        print(f"Карта кода актуальна: модулей {len(modules)}")
        return 0

    DOCS.mkdir(parents=True, exist_ok=True)
    CODEMAP.write_text(markdown, encoding="utf-8")
    INDEX_JSON.write_text(index, encoding="utf-8")

    symbols = sum(len(m.symbols) for m in modules)
    print(f"Карта кода обновлена: модулей {len(modules)}, символов {symbols}")
    print(f"  {CODEMAP.relative_to(ROOT)}")
    print(f"  {INDEX_JSON.relative_to(ROOT)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
