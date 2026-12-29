"""Свойство контроллера обязано указывать на сигнал своего класса.

Наследование контроллеров появилось не сразу, и первая же попытка сослаться
в ``notify`` на сигнал родителя уронила приложение с access violation прямо
при загрузке интерфейса — до единой строчки в журнале. Ни ruff, ни mypy, ни
сборка страниц по отдельности этого не видят: метаобъект ломается только
когда QML начинает разбирать контроллер целиком.

Проверка статическая, поэтому дешёвая и срабатывает до запуска.
"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

CONTROLLERS = Path(__file__).resolve().parents[2] / "src" / "mediadl" / "ui" / "controllers"


def _own_signals(klass: ast.ClassDef) -> set[str]:
    names: set[str] = set()
    for node in klass.body:
        if not isinstance(node, ast.Assign) or not isinstance(node.value, ast.Call):
            continue
        called = node.value.func
        if isinstance(called, ast.Name) and called.id == "Signal":
            names.update(
                target.id for target in node.targets if isinstance(target, ast.Name)
            )
    return names


def _notified_signals(klass: ast.ClassDef) -> list[tuple[str, str]]:
    """Пары «свойство → имя сигнала из notify»."""
    found: list[tuple[str, str]] = []
    for node in klass.body:
        if not isinstance(node, ast.FunctionDef):
            continue
        for decorator in node.decorator_list:
            if not isinstance(decorator, ast.Call):
                continue
            called = decorator.func
            if not (isinstance(called, ast.Name) and called.id == "Property"):
                continue
            for keyword in decorator.keywords:
                if keyword.arg != "notify":
                    continue
                if isinstance(keyword.value, ast.Name):
                    found.append((node.name, keyword.value.id))
                elif isinstance(keyword.value, ast.Attribute):
                    # ``notify=Родитель.сигнал`` — как раз тот случай, ради
                    # которого проверка и написана.
                    owner = ast.unparse(keyword.value.value)
                    found.append((node.name, f"{owner}.{keyword.value.attr}"))
    return found


def _classes() -> list[tuple[str, ast.ClassDef]]:
    result: list[tuple[str, ast.ClassDef]] = []
    for path in sorted(CONTROLLERS.glob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        result.extend(
            (path.name, node) for node in tree.body if isinstance(node, ast.ClassDef)
        )
    return result


def test_there_are_controllers_to_look_at():
    """Проверка ниже разбирает найденные классы — и молчит, если их нет.

    Пустой набор параметров превращает её в пропуск, а пропуск в зелёном
    прогоне не виден. Сменился каталог контроллеров — узнаём здесь.
    """
    assert len(_classes()) >= 8, f"контроллеров найдено: {len(_classes())}"


@pytest.mark.parametrize("module, klass", _classes(), ids=lambda value: getattr(value, "name", value))
def test_property_notifies_a_signal_of_its_own_class(module: str, klass: ast.ClassDef):
    """Ключевое требование: иначе приложение падает при загрузке интерфейса."""
    own = _own_signals(klass)
    for prop, signal in _notified_signals(klass):
        assert signal in own, (
            f"{module}: свойство {klass.name}.{prop} ссылается на сигнал «{signal}», "
            f"которого нет в этом же классе. Свои сигналы: {sorted(own) or 'нет'}"
        )


def _slots_taking_bytes() -> list[tuple[str, str, ast.Call]]:
    """Слоты контроллеров, у которых параметр назван «*_bytes»."""
    found: list[tuple[str, str, ast.Call]] = []
    for module, klass in _classes():
        for node in klass.body:
            if not isinstance(node, ast.FunctionDef):
                continue
            takes_bytes = any(
                argument.arg.endswith("_bytes") for argument in node.args.args
            )
            if not takes_bytes:
                continue
            for decorator in node.decorator_list:
                if (
                    isinstance(decorator, ast.Call)
                    and isinstance(decorator.func, ast.Name)
                    and decorator.func.id == "Slot"
                ):
                    found.append((module, node.name, decorator))
    return found


def test_slots_carry_bytes_only_as_qint64():
    """Ключевое требование: байты не проходят через 32-битную границу.

    Слот, объявленный как ``int``, — C-шный, 32-битный. Вызов из QML
    превращает предел 4 ГБ в −294 967 296 (проверено запуском). Параметр,
    названный «*_bytes», обязан быть объявлен строкой «qint64».
    """
    slots = _slots_taking_bytes()
    assert slots, "не нашлось ни одного слота с байтами — проверка ослепла"
    for module, name, decorator in slots:
        declared = [
            item.value
            for item in decorator.args
            if isinstance(item, ast.Constant) and isinstance(item.value, str)
        ]
        assert "qint64" in declared, (
            f"{module}: слот {name} принимает байты через int — на вызове из "
            f"QML число больше двух гигабайт завернётся"
        )
