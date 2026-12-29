"""Проверки, которые не ловят ruff и mypy.

Что проверяется:

1. **BOM в PowerShell-скриптах.** Windows PowerShell 5.1 без BOM читает файл
   как Windows-1251: кириллица в сообщениях превращается в мусор, и скрипт
   падает с ошибкой разбора, ещё не начав выполняться.

1a. **Переводы строк в том, что уезжает на Linux.** Тот же вопрос с
   другой стороны: `.sh` с CRLF на Linux не работает вовсе — bash читает
   `\r` как часть команды и отвечает `$'\r': command not found`. Юнит
   systemd ломается тише и потому хуже: `\r` попадает **в значение**
   переменной, и служба падает на `Unknown level: 'INFO\r'`. Проверяется
   весь каталог `server/deploy`: файлы редактируются на Windows и уезжают
   на чужой VPS как есть.

2. **Дубликаты функций по имени.** Одно и то же имя в разных модулях почти
   всегда означает скопированный код. Исправление уезжает в одну копию,
   а ошибка остаётся во второй.

3. **Дубликаты по содержимому.** Функции с разными именами, но одинаковым
   телом — та же беда, только найти труднее.

   Смотрим на весь проект: приложение, сервер комнат, живые проверки и
   сами скрипты. Пока смотрели только в `src/mediadl`, в слепой зоне
   выросла вторая чистка доли выполнения — копии разошлись, и одна из
   них роняла участнику соединение на длинном числе.

   **Чего эта пара проверок не умеет:** видеть копию, переписанную
   другими словами. Ту самую чистку доли она не нашла бы и теперь — имена
   разные, тела похожи, но не совпадают. Пересказанная копия ловится
   только глазами и вот этим признаком: одинаковые строки, показанные
   человеку, в двух разных модулях. Не считайте зелёный прогон
   доказательством, что дубликатов нет.

4. **Совпадение копий протокола.** Приложение и сервер комнат говорят по
   одному протоколу, но живут на разных машинах, поэтому файл существует
   в двух экземплярах. Разъехавшиеся копии дают худший вид поломки: обе
   стороны работают, а понять друг друга не могут.

5. **Одинаковые слова в двух модулях.** Признак, по которому в этом
   проекте опознавались все найденные копии: пять совпавших слово в слово
   отказов выдали вторую реализацию разбора JSON, два предложения — вторую
   реализацию отказа сервера. Сверка имён и тел таких копий не видит.

6. **Платформа не протекает в нижние слои.** Приложение выходит под Windows
   и Linux. Стоимость переноса задаётся не количеством
   Windows-кода, а тем, где он лежит: собранный в названных модулях, он
   переписывается по списку, а расползшийся по разбору ссылок и очереди
   находится только отладчиком на чужой машине.

Запуск:
    python scripts/check_conventions.py
"""

from __future__ import annotations

import ast
import sys
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SOURCE = ROOT / "src" / "mediadl"
SCRIPTS = ROOT / "scripts"

# Где ищутся дубликаты. Сервер комнат и живые проверки — такой же код
# проекта: они читаются людьми, правятся вместе с приложением и точно так
# же обрастают вторыми копиями.
SEARCHED = (SOURCE, ROOT / "server" / "app", ROOT / "checks", SCRIPTS)

BOM = b"\xef\xbb\xbf"

# Файлы, которые обязаны совпадать байт в байт: (образец, копия).
MIRRORED_FILES = [
    (SOURCE / "watch" / "protocol.py", ROOT / "server" / "app" / "protocol.py"),
]

# Копии зеркал в поиск дубликатов не берутся: они обязаны совпадать, и это
# проверяется отдельно, побайтно. Иначе весь протокол приезжал бы сюда
# списком «дубликатов», в котором настоящую находку никто не разглядит.
MIRROR_COPIES = frozenset(copy for _original, copy in MIRRORED_FILES)

# Минимальный размер тела, при котором совпадение считается дубликатом.
# Короткие геттеры и заглушки совпадают законно.
MIN_BODY_STATEMENTS = 4

# Где ищутся одинаковые слова. Только Python: в разметке одинаковые
# подписи кнопок — обычное дело, у каждой кнопки своя.
SPOKEN_AREAS = (SOURCE, ROOT / "server" / "app")

# Короче этого совпадения ничего не значат: «Готово», «Отмена» и подобное
# повторяются по делу.
MIN_SPOKEN_LENGTH = 8

# Строки, которые повторяются законно. Каждая — с объяснением, почему это
# не дубликат. Список, который начинается длинным, длинным и остаётся:
# прежде чем добавить строку сюда, посмотрите, нельзя ли её убрать.
ALLOWED_REPEATED_TEXTS: dict[str, str] = {
    "загрузка": "форма счётчика в statistics_controller и имя временного архива в "
        "component_update: разные значения слова, не общая строка интерфейса или решение",
    "Система:": "две разные машины — своя в журнале и чужая при установке сервера",
    "Не удалось прочитать файл:":
        "разные файлы и разные операции: cookies и список ссылок. Общее решение "
        "за ними одно на два случая — абстракция под один известный случай",
}

# Слои, которые обязаны работать на выпускаемых системах. Интерфейс сюда
# не входит: платформенные различия принадлежат соответствующему слою,
# а общие правила должны работать без изменений.
PORTABLE_LAYERS = ("utils", "core", "config", "database", "queue", "downloader", "media")

# Модули этих слоёв, которым платформенное знать положено. Список короткий
# и должен таким остаться: каждая запись — работа при переносе.
PLATFORM_MODULES = frozenset({
    "utils/paths.py",        # LOCALAPPDATA и папка «Загрузки»
    "utils/logging.py",      # длина пути в журнале
    "utils/processes.py",    # дочерний процесс без окна консоли, приоритет
    "utils/windows_process_creation.py",  # общий Win32 CreateProcess/attribute/handle lifetime
    "utils/windows_media_sandbox.py",  # Win32 AppContainer, native handles и запуск кодека
    "utils/linux_media_sandbox.py",  # Landlock/seccomp helper и platform packaging paths
    "utils/publication.py",  # атомарный no-clobber: Windows rename / Linux renameat2
    "utils/sparse.py",       # разреженный файл NTFS
    "utils/state_file.py",   # замена и чтение без гонки совместного доступа Windows
})

# Признаки платформенного кода: имя модуля или начало обращения.
# `creationflags` — тоже платформенное: Windows-флаги запуска процесса.
# Просить их надо у `utils/processes`, а не передавать самому.
PLATFORM_MARKERS = (
    "sys.platform", "os.name", "winreg", "ctypes.windll", "wintypes", "creationflags",
)

# Имена, которые обязаны повторяться: методы Qt, протоколы Python,
# одинаковые по смыслу операции разных репозиториев.
ALLOWED_REPEATED_NAMES = frozenset({
    "__init__", "__enter__", "__exit__", "__postinit__",
    "run", "start", "stop", "cancel", "close", "open", "clear", "reset",
    "add", "get", "set", "remove", "delete", "count", "install", "shutdown",
    "refresh", "install_event_filter", "main", "data", "roleNames", "rowCount",
    "from_row", "to_dict", "label", "path", "available", "busy", "progress",
    "setSelected", "status", "version", "probe", "merge", "select",
    # Каждая живая проверка — отдельная программа со своими аргументами.
    "parse_arguments",
})

# Two native adapters implement the same MediaProbePolicy factory contract.
# Their APIs and bodies differ; a third module must still be reported.
# This exception affects names only, never the duplicate-body check.
ALLOWED_ADAPTER_NAME_PAIRS = {
    "popen_factory": frozenset({
        "src/mediadl/utils/windows_media_sandbox.py",
        "src/mediadl/utils/linux_media_sandbox.py",
    }),
}


@dataclass(slots=True)
class Function:
    name: str
    module: str
    line: int
    parent: str
    body_hash: str
    statements: int

    @property
    def location(self) -> str:
        where = f"{self.parent}.{self.name}" if self.parent else self.name
        return f"{self.module}:{self.line} ({where})"


# ---------------------------------------------------------------- сбор


class _Normalizer(ast.NodeTransformer):
    """Приводит тело функции к виду, не зависящему от имён переменных."""

    def visit_Name(self, node: ast.Name) -> ast.Name:
        return ast.copy_location(ast.Name(id="_", ctx=node.ctx), node)

    def visit_arg(self, node: ast.arg) -> ast.arg:
        return ast.copy_location(ast.arg(arg="_", annotation=None), node)


def _body_signature(node: ast.FunctionDef | ast.AsyncFunctionDef) -> tuple[str, int]:
    """Отпечаток тела функции без docstring и без имён переменных."""
    body = list(node.body)
    if body and isinstance(body[0], ast.Expr) and isinstance(body[0].value, ast.Constant):
        body = body[1:]  # docstring

    if not body:
        return "", 0

    module = ast.Module(body=[ast.fix_missing_locations(stmt) for stmt in body], type_ignores=[])
    normalized = _Normalizer().visit(module)
    ast.fix_missing_locations(normalized)
    return ast.dump(normalized, annotate_fields=False), len(body)


def searched_files() -> list[Path]:
    """Все файлы проекта, которые ищутся на дубликаты."""
    found: list[Path] = []
    for area in SEARCHED:
        if not area.is_dir():
            continue
        found.extend(
            path for path in area.rglob("*.py")
            if path not in MIRROR_COPIES and "__pycache__" not in path.parts
        )
    return found


def collect_functions() -> list[Function]:
    functions: list[Function] = []

    for path in sorted(searched_files()):
        try:
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        except (OSError, SyntaxError) as exc:
            print(f"Не удалось разобрать {path}: {exc}", file=sys.stderr)
            continue

        # Путь от корня проекта, а чужой — как есть: так проверку можно
        # натравить на временный каталог и убедиться, что она ловит.
        module = (
            path.relative_to(ROOT).as_posix() if path.is_relative_to(ROOT) else path.as_posix()
        )

        def visit(nodes: list[ast.stmt], parent: str, module: str = module) -> None:
            for node in nodes:
                if isinstance(node, ast.ClassDef):
                    visit(node.body, node.name, module)
                elif isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
                    body_hash, statements = _body_signature(node)
                    functions.append(
                        Function(
                            name=node.name,
                            module=module,
                            line=node.lineno,
                            parent=parent,
                            body_hash=body_hash,
                            statements=statements,
                        )
                    )

        visit(tree.body, "")

    return functions


# ---------------------------------------------------------------- проверки


def check_shell_line_endings() -> list[str]:
    """Всё, что уезжает на Linux, хранится с переводами строк LF.

    Редактируется оно на Windows, а исполняется на чужом VPS — и попадает
    туда как есть, файлом. CRLF ломает скрипт целиком и с первой строки:
    bash считает `\r` частью команды и сообщает `$'\r': command not
    found`. Юнит systemd ломается тише: `\r` уходит в значение
    переменной, и служба падает уже на старте с `Unknown level: 'INFO\r'`.

    Понять по такому сообщению, что дело в переводах строк, тяжело —
    особенно человеку, который просто нажал кнопку в приложении.
    """
    return line_ending_problems(ROOT / "server" / "deploy", ROOT)


def line_ending_problems(folder: Path, root: Path) -> list[str]:
    """Файлы каталога с CRLF. Вынесено отдельно, чтобы проверять и саму
    проверку: правило, которое никто не проверял, однажды перестаёт
    работать молча."""
    problems: list[str] = []
    for path in sorted(folder.rglob("*")):
        if not path.is_file() or b"\r\n" not in path.read_bytes():
            continue
        name = path.relative_to(root).as_posix() if path.is_relative_to(root) else path.name
        problems.append(f"{name}: переводы строк CRLF — на Linux это не запустится")
    return problems


# Команды, которые закрывают трубу, не дочитав до конца: левая сторона
# получает SIGPIPE, и под pipefail статус конвейера становится 141.
EARLY_EXIT_COMMANDS = ("grep -q", "grep -m", "head")


def check_pipefail_grep() -> list[str]:
    """`… | grep -q` под `set -o pipefail` — ловушка с обратным знаком.

    При **совпадении** grep выходит на первой же строке, левая сторона
    конвейера получает SIGPIPE, и статус всего конвейера становится 141.
    Условие `if … | grep -q …` уходит в else именно тогда, когда искомое
    нашлось.

    Стоило это рабочего снятия сервера: скрипт не находил свою же службу,
    писал «службы не было» и оставлял её в памяти — с занятым портом и
    удалёнными файлами. Ошибку не видно ни в выводе, ни в журнале.

    То же самое делает `| head`, только тише: при `PORT="$(… | head -1)"`
    скрипт не соврёт, а просто оборвётся на середине — и оборвётся не
    всегда, а когда левая сторона успеет дописать вторую строку.
    """
    return check_pipefail_grep_in(ROOT / "server" / "deploy")


def early_exit_in(pipeline: str) -> str:
    """Команда, обрывающая чтение, справа от `|`. Пусто — такой нет."""
    # `||` — не конвейер: подменяем его, чтобы не разрезать строку по нему.
    for part in pipeline.replace("||", "\0").split("|")[1:]:
        cleaned = part.strip()
        for name in EARLY_EXIT_COMMANDS:
            if cleaned == name or cleaned.startswith(f"{name} "):
                return name
    return ""


def check_pipefail_grep_in(folder: Path) -> list[str]:
    """То же правило на любом каталоге — так проверяется и сама проверка."""
    problems: list[str] = []
    for path in sorted(folder.rglob("*.sh")):
        text = path.read_text(encoding="utf-8")
        if "pipefail" not in text:
            continue
        for number, line in enumerate(text.splitlines(), start=1):
            stripped = line.strip()
            if stripped.startswith("#"):
                continue
            # `|| true` — честная страховка: неудача конвейера предусмотрена.
            if "|| true" in stripped or "|| :" in stripped:
                continue
            culprit = early_exit_in(stripped)
            if not culprit:
                continue
            name = path.relative_to(ROOT).as_posix() if path.is_relative_to(ROOT) else path.name
            problems.append(
                f"{name}:{number}: `| {culprit}` под pipefail — "
                f"обрыв трубы даст неудачу всего конвейера"
            )
    return problems


def check_powershell_bom() -> list[str]:
    problems: list[str] = []
    for path in sorted(SCRIPTS.glob("*.ps1")):
        if not path.read_bytes().startswith(BOM):
            problems.append(
                f"{path.relative_to(ROOT).as_posix()}: нет UTF-8 BOM — "
                f"Windows PowerShell 5.1 не прочитает кириллицу"
            )
    return problems


def check_mirrored_files() -> list[str]:
    """Копии, живущие на разных машинах, обязаны совпадать.

    Сервер комнат разворачивается отдельно от приложения, поэтому общий
    протокол существует в двух экземплярах. Синхронизировать их вручную
    невозможно — забывается на второй неделе, поэтому проверяем.
    """
    problems: list[str] = []
    for original, copy in MIRRORED_FILES:
        relative_copy = copy.relative_to(ROOT).as_posix()
        relative_original = original.relative_to(ROOT).as_posix()

        if not original.exists():
            problems.append(f"{relative_original}: образец не найден")
            continue
        if not copy.exists():
            problems.append(
                f"{relative_copy}: копия отсутствует\n"
                f"    Скопируйте {relative_original} на её место."
            )
            continue
        if original.read_bytes() != copy.read_bytes():
            problems.append(
                f"{relative_copy} разошлась с {relative_original}\n"
                f"    Скопируйте образец поверх копии: обе стороны обязаны "
                f"говорить на одном протоколе."
            )
    return problems


def check_duplicate_names(functions: list[Function]) -> list[str]:
    """Совпадающие имена у функций уровня модуля.

    Методы классов сознательно не проверяются: одноимённые свойства на разных
    классах — это обычный ООП. У Qt-контроллеров, например, у каждого есть
    свои `model` и `totalCount`, и так и должно быть. А вот две свободные
    функции с одним именем в разных модулях почти всегда означают, что вторую
    написали, не найдя первую.
    """
    by_name: dict[str, list[Function]] = defaultdict(list)
    for function in functions:
        if function.parent:  # метод класса
            continue
        if function.name in ALLOWED_REPEATED_NAMES or function.name.startswith("_"):
            continue
        by_name[function.name].append(function)

    problems: list[str] = []
    for name, group in sorted(by_name.items()):
        modules = {function.module for function in group}
        if modules == ALLOWED_ADAPTER_NAME_PAIRS.get(name) and len(group) == len(modules):
            continue
        if len(modules) > 1:
            places = ", ".join(function.location for function in group)
            problems.append(
                f"«{name}» определена в разных модулях: {places}\n"
                f"    Оставьте одну реализацию и импортируйте её."
            )
    return problems


def check_duplicate_bodies(functions: list[Function]) -> list[str]:
    by_body: dict[str, list[Function]] = defaultdict(list)
    for function in functions:
        if function.statements < MIN_BODY_STATEMENTS or not function.body_hash:
            continue
        by_body[function.body_hash].append(function)

    problems: list[str] = []
    for group in by_body.values():
        if len(group) < 2:
            continue
        # Перегрузки внутри одного класса — это не дубликат.
        if len({(f.module, f.parent) for f in group}) < 2:
            continue
        places = ", ".join(function.location for function in group)
        problems.append(
            f"одинаковое тело ({group[0].statements} строк) у: {places}\n"
            f"    Вынесите общий код в utils или в общий базовый класс."
        )
    return problems


def spoken_strings(path: Path) -> dict[str, int]:
    """Строки этого файла, обращённые к человеку. Docstring не в счёт.

    Docstring объясняют код, а не говорят с человеком: совпадение там
    означает похожую задачу, а не общую строку на экране.
    """
    try:
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    except (OSError, SyntaxError):
        return {}

    documentation: set[int] = set()
    for node in ast.walk(tree):
        if not isinstance(node, ast.Module | ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef):
            continue
        body = node.body
        if body and isinstance(body[0], ast.Expr) and isinstance(body[0].value, ast.Constant):
            documentation.add(id(body[0].value))

    found: dict[str, int] = defaultdict(int)
    for node in ast.walk(tree):
        if not isinstance(node, ast.Constant) or not isinstance(node.value, str):
            continue
        if id(node) in documentation:
            continue
        value = node.value.strip()
        if len(value) < MIN_SPOKEN_LENGTH or not any("а" <= ch.lower() <= "я" for ch in value):
            continue
        found[value] += 1
    return dict(found)


def check_repeated_texts() -> list[str]:
    """Одинаковая строка для человека в двух модулях.

    Это признак, по которому опознаются копии, невидимые для сверки имён
    и тел: код переписан другими словами, а слова на экране остались те
    же. Так нашлись и второй разбор JSON, и второй отказ сервера.
    """
    by_text: dict[str, set[str]] = defaultdict(set)
    for area in SPOKEN_AREAS:
        for path in sorted(area.rglob("*.py")):
            if path in MIRROR_COPIES or "__pycache__" in path.parts:
                continue
            module = (
                path.relative_to(ROOT).as_posix() if path.is_relative_to(ROOT) else path.name
            )
            for value in spoken_strings(path):
                by_text[value].add(module)

    problems: list[str] = []
    for value, modules in sorted(by_text.items()):
        if len(modules) < 2 or value in ALLOWED_REPEATED_TEXTS:
            continue
        problems.append(
            f"«{value}» встречается в: {', '.join(sorted(modules))}\n"
            f"    Одни и те же слова в двух модулях — это одно решение, "
            f"принятое дважды. Оставьте строку в одном месте или впишите её "
            f"в ALLOWED_REPEATED_TEXTS с объяснением."
        )
    return problems


def check_paths_imports(root: Path = SOURCE) -> list[str]:
    """Пути — только через модуль: ``from mediadl.utils import paths``.

    Импорт отдельной функции уже приводил к тому, что модуль расходился с
    остальным приложением в определении каталога: тесты и живые проверки
    подменяют ``paths.app_data_dir``, а модуль, взявший функцию по имени,
    подмены не видит и пишет в настоящий каталог пользователя.
    """
    problems: list[str] = []
    for path in sorted(root.rglob("*.py")):
        if path.name == "paths.py" and path.parent.name == "utils":
            continue
        for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            # Отступ не спасает: импорт внутри функции обходит правило так же.
            if line.lstrip().startswith("from mediadl.utils.paths import"):
                where = path.relative_to(ROOT).as_posix() if path.is_relative_to(ROOT) else str(path)
                problems.append(
                    f"{where}:{number}: {line.strip()}\n"
                    f"    Обращайтесь через модуль: from mediadl.utils import paths"
                )
    return problems


def check_pool_task_ownership(root: Path = SOURCE) -> list[str]:
    """Задачи QThreadPool удаляет Qt; снятие до старта — через utils/threads.

    PySide делает пул Python-родителем задачи при ``start()``. С
    ``setAutoDelete(False)`` связь не снималась никогда: каждая запущенная
    задача жила до разрушения пула вместе со всем, на что ссылалась, — в
    круге «локальная загрузка и отмена» это 15 описателей. Голый
    ``tryTake`` на уже удалённой задаче падает, а снятую не освобождает.
    """
    problems: list[str] = []
    for path in sorted(root.rglob("*.py")):
        # Корень — пакет mediadl, как у остальных правил этого файла.
        if path.relative_to(root).as_posix() == "utils/threads.py":
            continue
        for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            code = line.split("#", 1)[0]
            if "setAutoDelete(False)" in code or ".tryTake(" in code:
                where = path.relative_to(ROOT).as_posix() if path.is_relative_to(ROOT) else str(path)
                problems.append(
                    f"{where}:{number}: {line.strip()}\n"
                    f"    setAutoDelete(True), ссылку держит владелец; снять до "
                    f"старта — threads.take_queued"
                )
    return problems


def check_platform_leaks() -> list[str]:
    """Windows не должна протекать в слои, которые обязаны переехать.

    Проверяются только нижние слои. Интерфейс исключён намеренно:
    платформенные различия принадлежат соответствующему слою. А вот
    разбор ссылок, очередь и работа с диском обязаны запуститься на Linux без
    единой правки — иначе перенос перестаёт быть работой по списку.
    """
    problems: list[str] = []
    for layer in PORTABLE_LAYERS:
        for path in sorted((SOURCE / layer).rglob("*.py")):
            relative = path.relative_to(SOURCE).as_posix()
            if relative in PLATFORM_MODULES:
                continue
            text = path.read_text(encoding="utf-8")
            found = sorted({marker for marker in PLATFORM_MARKERS if marker in text})
            if found:
                problems.append(
                    f"{path.relative_to(ROOT).as_posix()}: платформенное в переносимом "
                    f"слое ({', '.join(found)})\n"
                    f"    Унесите в отдельный модуль и дайте ему отвечать «не умею» "
                    f"на чужой системе."
                )
    return problems


# ---------------------------------------------------------------- вывод


def check_empty_assertions() -> list[str]:
    """Проверки, которые не могут упасть.

    Такая живёт годами и даёт ложное спокойствие: прогон зелёный, а
    защищено ничего. В этом проекте уже писались `assert ... or True` и
    сравнение объекта с самим собой — обе прошли бы на любом коде.

    Ищется по разбору, а не поиском строки: `or True` встречается и в
    осмысленном выражении, но не в вершине assert.
    """
    problems: list[str] = []
    for path in sorted((ROOT / "tests").rglob("test_*.py")) + sorted(
        (ROOT / "server" / "tests").rglob("test_*.py")
    ):
        try:
            tree = ast.parse(path.read_text(encoding="utf-8"))
        except SyntaxError:
            continue
        for node in ast.walk(tree):
            if not isinstance(node, ast.Assert):
                continue
            where = f"{path.relative_to(ROOT).as_posix()}:{node.lineno}"
            reason = empty_assertion(node.test)
            if reason:
                problems.append(f"{where} — {reason}")
    return problems


def empty_assertion(test: ast.expr) -> str:
    """Почему это условие истинно всегда. Пусто — значит, проверка живая."""
    if isinstance(test, ast.Constant) and test.value:
        return "проверяется постоянная — падать нечему"
    if isinstance(test, ast.BoolOp) and isinstance(test.op, ast.Or):
        for value in test.values:
            if isinstance(value, ast.Constant) and value.value:
                return "в `or` стоит истина — всё выражение истинно всегда"
    if isinstance(test, ast.Compare) and len(test.ops) == 1:
        left, right = test.left, test.comparators[0]
        # Два одинаковых вызова — это проверка повторяемости, она живая:
        # `ключ(...) == ключ(...)` падает, если в ключ попало время или id.
        # А вот два одинаковых обращения к одному значению не падают никогда.
        calls = any(
            isinstance(node, ast.Call)
            for side in (left, right)
            for node in ast.walk(side)
        )
        if (
            not calls
            and ast.dump(left) == ast.dump(right)
            and isinstance(test.ops[0], ast.Eq | ast.Is)
        ):
            return "сравнение выражения с самим собой"
    return ""


def main() -> int:
    functions = collect_functions()

    sections = [
        ("Кодировка PowerShell-скриптов", check_powershell_bom()),
        ("Переводы строк в скриптах Linux", check_shell_line_endings()),
        ("Конвейеры с grep -q под pipefail", check_pipefail_grep()),
        ("Общие файлы приложения и сервера", check_mirrored_files()),
        ("Платформа в переносимых слоях", check_platform_leaks()),
        ("Пути через модуль utils/paths", check_paths_imports()),
        ("Задачи пула потоков Qt", check_pool_task_ownership()),
        ("Дубликаты функций по имени", check_duplicate_names(functions)),
        ("Дубликаты функций по содержимому", check_duplicate_bodies(functions)),
        ("Одинаковые слова в двух модулях", check_repeated_texts()),
        ("Проверки, которые не могут упасть", check_empty_assertions()),
    ]

    failed = False
    for title, problems in sections:
        if problems:
            failed = True
            print(f"\n{title}:")
            for problem in problems:
                print(f"  - {problem}")

    if failed:
        print(
            "\nПравила проекта — docs/CODEMAP.md и CLAUDE.md. "
            "Найдите существующую функцию, прежде чем писать новую."
        )
        return 1

    print(f"Соглашения соблюдены: проверено функций {len(functions)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
