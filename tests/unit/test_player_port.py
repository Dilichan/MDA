"""Все, кто изображает проигрыватель, зовутся одинаково.

Сеанс комнаты работает не с ``MpvPlayer``, а с ``PlayerPort`` — и в
приложении ему достаётся ``PlayerProcess``, переходник через сокет.
Когда у ``seek`` появился ``exact``, его добавили настоящему плееру и
переходнику, а стоявшую тогда между ними обёртку с разбором ссылки
забыли: перемотка в комнате падала ``TypeError`` на каждое нажатие.

Mypy этого не увидел. Единственное место, где несовпадение заметно, —
создание сеанса в контроллере, а у ``mediadl.ui.controllers.*`` код
``arg-type`` отключён осознанно (стабы PySide). Ни одна другая проверка
туда не смотрит.

Заглушки проверяются наравне с рабочим кодом: заглушка, которая приняла
вызов, какой настоящий объект уже не принимает, не показывает поломку, а
прячет её. Так же молча разъехались переходник живой проверки
``checks/playback.py`` и подделка плеера в тестах.
"""

from __future__ import annotations

import ast
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
PORT_SOURCE = ROOT / "src" / "mediadl" / "watch" / "session.py"
PORT_NAME = "PlayerPort"

# Где ищем тех, кто изображает проигрыватель: рабочий код, живые проверки
# и тесты. Заглушка обязана повторять договор, а не удобство.
SEARCHED = (ROOT / "src" / "mediadl", ROOT / "checks", ROOT / "tests")

# Сколько имён протокола должен объявить класс, чтобы считаться
# проигрывателем. Пять — по самой скупой подделке в тестах: остальное она
# держит полями, а не методами. Ниже пяти под мерку попадает контроллер
# воспроизведения, который проигрывателем не притворяется.
ENOUGH_MEMBERS = 5


def _accepts(mine: ast.arguments, port: ast.arguments) -> str | None:
    """Пройдёт ли вызов протокола. Не «подписи равны», а «вызов проходит».

    Лишний параметр с умолчанием законен: ``load`` у настоящих плееров
    берёт ещё адрес звука и заголовки, а сеанс зовёт его одним адресом.
    Незаконно обратное — протокол передаёт то, чего у метода нет.
    """
    ours = [a.arg for a in (*mine.posonlyargs, *mine.args)]
    theirs = [a.arg for a in (*port.posonlyargs, *port.args)]
    if ours[: len(theirs)] != theirs and not mine.vararg:
        return f"по порядку {ours} вместо {theirs}"

    filled = len(mine.defaults)
    without_default = len(ours) - filled
    if without_default > len(theirs) and not mine.vararg:
        return f"{ours[len(theirs)]} обязателен, а сеанс его не передаёт"

    if mine.kwarg:
        return None
    ours_kw = {a.arg: value is not None for a, value in
               zip(mine.kwonlyargs, mine.kw_defaults, strict=True)}
    for arg, has_default in zip(port.kwonlyargs, port.kw_defaults, strict=True):
        if arg.arg not in ours_kw:
            return f"нет {arg.arg}"
        if has_default is not None and not ours_kw[arg.arg]:
            return f"{arg.arg} без умолчания, а протокол разрешает не передавать"
    return None


def _is_property(node: ast.FunctionDef | ast.AsyncFunctionDef) -> bool:
    names = {
        d.id if isinstance(d, ast.Name) else getattr(d, "attr", "")
        for d in node.decorator_list
    }
    return bool(names & {"property", "cached_property"})


def _methods(node: ast.ClassDef) -> dict[str, ast.FunctionDef | ast.AsyncFunctionDef]:
    return {
        child.name: child
        for child in node.body
        if isinstance(child, ast.FunctionDef | ast.AsyncFunctionDef)
    }


def _port() -> dict[str, ast.FunctionDef | ast.AsyncFunctionDef]:
    tree = ast.parse(PORT_SOURCE.read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.ClassDef) and node.name == PORT_NAME:
            return _methods(node)
    raise AssertionError(f"В {PORT_SOURCE.name} больше нет класса {PORT_NAME}")


def _pretenders() -> list[tuple[Path, ast.ClassDef]]:
    port = _port()
    found: list[tuple[Path, ast.ClassDef]] = []
    for root in SEARCHED:
        for path in sorted(root.rglob("*.py")):
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
            for node in ast.walk(tree):
                if not isinstance(node, ast.ClassDef) or node.name == PORT_NAME:
                    continue
                mine = _methods(node)
                if len(mine.keys() & port.keys()) >= ENOUGH_MEMBERS:
                    found.append((path, node))
    return found


class TestEveryPretenderRepeatsTheContract:
    def test_the_search_finds_the_real_ones(self):
        """Проверка обязана кого-то находить, иначе она проходит впустую."""
        names = {node.name for _path, node in _pretenders()}

        assert {"MpvPlayer", "PlayerProcess"} <= names, names

    def test_calls_look_the_same_everywhere(self):
        """Ключевое требование: вызов одинаков у настоящих и у заглушек.

        Разъехавшийся вызов даёт ``TypeError`` только у того, кому
        досталась обёртка, — то есть у пользователя, а не на прогоне.
        """
        port = _port()
        drifted = []
        for path, node in _pretenders():
            for name, method in _methods(node).items():
                wanted = port.get(name)
                if wanted is None:
                    continue
                reason = _accepts(method.args, wanted.args)
                if reason is not None:
                    drifted.append(
                        f"{path.relative_to(ROOT)}: {node.name}.{name}"
                        f"({ast.unparse(method.args)}) — {reason}"
                    )
                elif _is_property(wanted) and not _is_property(method):
                    drifted.append(
                        f"{path.relative_to(ROOT)}: {node.name}.{name}"
                        f" — метод, а у {PORT_NAME} это свойство"
                    )

        assert not drifted, "Вызов разъехался с протоколом:\n" + "\n".join(drifted)
