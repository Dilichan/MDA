"""Проверка соглашений сама должна быть проверена.

Правило, которое никто не проверял, однажды перестаёт срабатывать молча —
и хуже того: пока оно зелёное, все уверены, что защита есть. Здесь
проверяется то правило, которое уже один раз сломало установку на чужой
машине: переводы строк в том, что уезжает на Linux.
"""

from __future__ import annotations

import importlib.util
import io
import subprocess
import sys
import tarfile
from dataclasses import replace
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture(scope="module")
def checker():
    """Скрипт проверок лежит вне пакета — грузим его по пути."""
    path = ROOT / "scripts" / "check_conventions.py"
    spec = importlib.util.spec_from_file_location("check_conventions", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules["check_conventions"] = module
    spec.loader.exec_module(module)
    return module


class TestLineEndings:
    def test_crlf_is_caught(self, checker, tmp_path):
        """Ключевое требование: CRLF в скрипте для Linux виден проверке.

        Ровно этот случай стоил рабочего установщика: bash отвечал
        `$'\\r': command not found`, а systemd падал на `Unknown level:
        'INFO\\r'`. Файлы редактируются на Windows и уезжают на чужой VPS
        как есть, поэтому ловить это должен не человек.
        """
        (tmp_path / "install.sh").write_bytes(b"#!/bin/bash\r\necho hello\r\n")

        problems = checker.line_ending_problems(tmp_path, tmp_path)

        assert len(problems) == 1
        assert "install.sh" in problems[0]
        assert "CRLF" in problems[0]

    def test_lf_passes(self, checker, tmp_path):
        (tmp_path / "install.sh").write_bytes(b"#!/bin/bash\necho hello\n")
        (tmp_path / "unit.service").write_bytes(b"[Service]\nType=simple\n")

        assert checker.line_ending_problems(tmp_path, tmp_path) == []

    def test_it_looks_at_everything_that_travels(self, checker, tmp_path):
        """Не только `.sh`: юнит systemd ломается тише и потому хуже."""
        (tmp_path / "watchsync.service").write_bytes(b"[Service]\r\nEnvironment=A=1\r\n")

        problems = checker.line_ending_problems(tmp_path, tmp_path)

        assert len(problems) == 1
        assert "watchsync.service" in problems[0]

    def test_subfolders_are_not_forgotten(self, checker, tmp_path):
        (tmp_path / "вложенный").mkdir()
        (tmp_path / "вложенный" / "run.sh").write_bytes(b"echo\r\n")

        assert len(checker.line_ending_problems(tmp_path, tmp_path)) == 1

    def test_the_real_deploy_folder_is_clean(self, checker):
        """То же правило на настоящем каталоге — он уезжает людям."""
        assert checker.line_ending_problems(ROOT / "server" / "deploy", ROOT) == []


class TestPipefailTrap:
    """`… | grep -q` под pipefail уходит в else именно при совпадении."""

    def test_the_trap_is_caught(self, checker, tmp_path):
        """Ключевое требование: конвейер с grep -q виден проверке.

        Он стоил рабочего снятия сервера: скрипт не находил свою же
        службу, писал «службы не было» и оставлял её в памяти — с занятым
        портом и уже удалёнными файлами.
        """
        script = tmp_path / "uninstall.sh"
        script.write_text(
            """#!/usr/bin/env bash
set -euo pipefail
if systemctl list-unit-files | grep -q '^watchsync'; then echo yes; fi
""",
            encoding="utf-8",
        )

        problems = checker.check_pipefail_grep_in(tmp_path)

        assert len(problems) == 1
        assert "grep -q" in problems[0]

    def test_head_is_the_same_trap(self, checker, tmp_path):
        """`| head` обрывает левую сторону так же, только тише.

        `PORT="$(sed … | head -1)"` не соврёт, а уронит скрипт целиком —
        и уронит не всегда, а когда левая сторона успеет дописать вторую
        строку. Такое чинится не с первого раза, потому что не
        воспроизводится.
        """
        script = tmp_path / "uninstall.sh"
        script.write_text(
            """#!/usr/bin/env bash
set -euo pipefail
PORT="$(sed -n 's/^Port=//p' /etc/unit | head -1)"
""",
            encoding="utf-8",
        )

        problems = checker.check_pipefail_grep_in(tmp_path)

        assert len(problems) == 1
        assert "head" in problems[0]

    def test_a_guarded_pipeline_is_allowed(self, checker, tmp_path):
        """`|| true` — обрыв предусмотрен, а не забыт."""
        script = tmp_path / "install.sh"
        script.write_text(
            """#!/usr/bin/env bash
set -euo pipefail
ADDRESS="$(ip route get 1.1.1.1 | grep -oP 'src \\K[0-9.]+' | head -1 || true)"
""",
            encoding="utf-8",
        )

        assert checker.check_pipefail_grep_in(tmp_path) == []

    def test_an_or_does_not_look_like_a_pipe(self, checker, tmp_path):
        """`||` разрезать по `|` нельзя: получится конвейер из ничего."""
        script = tmp_path / "install.sh"
        script.write_text(
            """#!/usr/bin/env bash
set -euo pipefail
command -v head >/dev/null || echo "нет head"
""",
            encoding="utf-8",
        )

        assert checker.check_pipefail_grep_in(tmp_path) == []

    def test_a_script_without_pipefail_is_left_alone(self, checker, tmp_path):
        """Без pipefail ловушки нет: конвейер отдаёт статус grep."""
        script = tmp_path / "простой.sh"
        script.write_text(
            """#!/bin/sh
ls | grep -q x && echo yes
""",
            encoding="utf-8",
        )

        assert checker.check_pipefail_grep_in(tmp_path) == []

    def test_reading_a_file_directly_is_fine(self, checker, tmp_path):
        """`grep -q образец файл` — не конвейер, SIGPIPE взяться неоткуда."""
        script = tmp_path / "uninstall.sh"
        script.write_text(
            """#!/usr/bin/env bash
set -euo pipefail
if grep -q watchsync /etc/nginx/site; then echo yes; fi
""",
            encoding="utf-8",
        )

        assert checker.check_pipefail_grep_in(tmp_path) == []

    def test_the_real_scripts_are_clean(self, checker):
        assert checker.check_pipefail_grep() == []


class TestTheRuleIsWiredUp:
    def test_the_check_is_part_of_the_run(self, checker):
        """Функция без вызова — не правило, а забытый код."""
        source = (ROOT / "scripts" / "check_conventions.py").read_text(encoding="utf-8")

        assert "check_shell_line_endings()" in source
        assert callable(checker.check_shell_line_endings)


class TestEmptyAssertionsAreCaught:
    """Проверка, которая не может упасть, — это ложное спокойствие.

    Обе формы ниже уже писались в этом проекте: `assert ... or True` и
    сравнение выражения с самим собой. Прогон был зелёный, защищено —
    ничего.
    """

    def verdict(self, source: str) -> str:
        import ast

        from scripts.check_conventions import empty_assertion

        node = ast.parse(source).body[0]
        assert isinstance(node, ast.Assert)
        return empty_assertion(node.test)

    def test_a_constant_is_caught(self):
        assert self.verdict("assert True")

    def test_or_true_is_caught(self):
        """Ключевое требование: истина в `or` делает истинным всё."""
        assert self.verdict("assert value == other or True")

    def test_comparing_a_name_with_itself_is_caught(self):
        assert self.verdict("assert answer == answer")

    def test_two_equal_calls_are_left_alone(self):
        """Одинаковые вызовы — это проверка повторяемости, она живая.

        `ключ(настройки()) == ключ(настройки())` падает, если в ключ
        попало время, случайное число или адрес объекта.
        """
        assert not self.verdict("assert key(Options()) == key(Options())")

    def test_a_normal_assertion_is_left_alone(self):
        assert not self.verdict("assert left == right")
        assert not self.verdict("assert items")


class TestTheWholeProjectIsSearched:
    """Дубликаты ищутся не только в приложении.

    Пока смотрели в один `src/mediadl`, на сервере комнат выросла вторая
    чистка доли выполнения: копии разошлись, и одна из них роняла
    участнику соединение на длинном числе. Ни одна проверка этого не
    видела — туда просто не смотрели.
    """

    def test_the_server_and_the_live_checks_are_on_the_list(self, checker):
        searched = {path.as_posix() for path in checker.searched_files()}

        assert any("/server/app/" in path for path in searched)
        assert any("/checks/" in path for path in searched)
        assert any("/scripts/" in path for path in searched)
        assert any("/src/mediadl/" in path for path in searched)

    def test_the_mirrored_protocol_is_not_taken_for_a_duplicate(self, checker):
        """Копия протокола обязана совпадать — это проверяется отдельно.

        Возьми её поиск дубликатов, и весь протокол приехал бы списком
        «находок», в котором настоящую никто не разглядит.
        """
        searched = {path.as_posix() for path in checker.searched_files()}

        assert not any(path.endswith("server/app/protocol.py") for path in searched)
        assert any(path.endswith("src/mediadl/watch/protocol.py") for path in searched)

    def test_a_copy_outside_the_app_is_caught(self, checker, tmp_path, monkeypatch):
        """Ключевое требование: проверка падает на дубликате вне `src`."""
        (tmp_path / "первый.py").write_text("""
def sweep(root):
    total = 0
    seen = []
    for item in root:
        total += 1
        seen.append(item)
    return total
""", encoding="utf-8")
        (tmp_path / "второй.py").write_text("""
def wipe(folder):
    count = 0
    kept = []
    for entry in folder:
        count += 1
        kept.append(entry)
    return count
""", encoding="utf-8")
        monkeypatch.setattr(checker, "SEARCHED", (tmp_path,))

        problems = checker.check_duplicate_bodies(checker.collect_functions())

        assert problems, "одинаковые тела в чужом каталоге прошли незамеченными"
        assert "первый.py" in problems[0] and "второй.py" in problems[0]

    def test_the_real_project_is_clean(self, checker):
        functions = checker.collect_functions()

        assert checker.check_duplicate_names(functions) == []
        assert checker.check_duplicate_bodies(functions) == []


class TestTheSameWordsInTwoModules:
    """Одинаковая строка для человека в двух модулях — признак копии.

    Ни сверка имён, ни сверка тел копию, переписанную другими словами, не
    видят. А слова на экране при переписывании остаются те же: по пяти
    совпавшим отказам опозналась вторая реализация разбора JSON.
    """

    def repeated(self, checker, folder, monkeypatch) -> list[str]:
        monkeypatch.setattr(checker, "SPOKEN_AREAS", (folder,))
        return checker.check_repeated_texts()

    def test_a_repeated_line_is_caught(self, checker, tmp_path, monkeypatch):
        (tmp_path / "первый.py").write_text("""
NOTICE = "Сервер комнат недоступен"


def tell():
    return NOTICE
""", encoding="utf-8")
        (tmp_path / "второй.py").write_text("""
def complain():
    return "Сервер комнат недоступен"
""", encoding="utf-8")

        problems = self.repeated(checker, tmp_path, monkeypatch)

        assert len(problems) == 1
        assert "Сервер комнат недоступен" in problems[0]
        assert "первый.py" in problems[0] and "второй.py" in problems[0]

    def test_docstrings_do_not_count(self, checker, tmp_path, monkeypatch):
        """Пояснение к коду — не слова человеку: совпадение там законно."""
        (tmp_path / "первый.py").write_text("""
def one():
    '''Одинаковое пояснение к похожей задаче.'''
    return 1
""", encoding="utf-8")
        (tmp_path / "второй.py").write_text("""
def two():
    '''Одинаковое пояснение к похожей задаче.'''
    return 2
""", encoding="utf-8")

        assert self.repeated(checker, tmp_path, monkeypatch) == []

    def test_an_allowed_repeat_stays_quiet(self, checker, tmp_path, monkeypatch):
        allowed = next(iter(checker.ALLOWED_REPEATED_TEXTS))
        for name in ("первый.py", "второй.py"):
            (tmp_path / name).write_text(f"VALUE = {allowed!r}", encoding="utf-8")

        assert self.repeated(checker, tmp_path, monkeypatch) == []

    def test_every_allowance_carries_a_reason(self, checker):
        """Список разрешённого без объяснений превращается в свалку."""
        for value, reason in checker.ALLOWED_REPEATED_TEXTS.items():
            assert len(reason) > 20, value

    def test_short_words_are_left_alone(self, checker, tmp_path, monkeypatch):
        """«Готово» и «Отмена» повторяются по делу — у каждой кнопки своя."""
        for name in ("первый.py", "второй.py"):
            (tmp_path / name).write_text('VALUE = "Отмена"', encoding="utf-8")

        assert self.repeated(checker, tmp_path, monkeypatch) == []

    def test_the_real_project_says_things_once(self, checker):
        assert checker.check_repeated_texts() == []


class TestPathsGoThroughTheModule:
    """`from mediadl.utils.paths import x` запрещён вне utils/paths."""

    def test_a_named_import_is_caught(self, checker, tmp_path):
        """Ключевое требование: подмена `paths.app_data_dir` доходит до всех.

        Модуль, взявший функцию по имени, подмены не видит и в тесте пишет
        в настоящий каталог пользователя — так модуль уже расходился с
        остальным приложением в определении каталога.
        """
        guilty = tmp_path / "somewhere.py"
        guilty.write_text("from mediadl.utils.paths import app_data_dir\n", encoding="utf-8")

        problems = checker.check_paths_imports(tmp_path)

        assert len(problems) == 1
        assert "somewhere.py:1" in problems[0]

    def test_an_import_hidden_inside_a_function_is_caught(self, checker, tmp_path):
        """Две такие строки пережили первую проверку: она смотрела только колонку ноль."""
        guilty = tmp_path / "lazy.py"
        guilty.write_text(
            "def data():\n    from mediadl.utils.paths import app_data_dir\n    return app_data_dir()\n",
            encoding="utf-8",
        )

        assert len(checker.check_paths_imports(tmp_path)) == 1

    def test_the_module_import_is_fine(self, checker, tmp_path):
        (tmp_path / "fine.py").write_text("from mediadl.utils import paths\n", encoding="utf-8")

        assert checker.check_paths_imports(tmp_path) == []

    def test_the_real_project_is_clean(self, checker):
        assert checker.check_paths_imports() == []


class TestPoolTasksBelongToQt:
    """«Задачи пула потоков Qt»: ни ``setAutoDelete(False)``, ни голого ``tryTake``.

    С ``--foreign-thread-baseline-revision`` проверка грузится из той ревизии:
    обратный ход для пакета фоновых потоков Qt.
    """

    @pytest.fixture
    def checker(self, checker, request, tmp_path_factory):
        revision = request.config.getoption("--foreign-thread-baseline-revision")
        if not revision:
            yield checker
            return
        saved = ROOT / "tests" / ".pytest_cache" / f"foreign-thread-baseline-{revision}.tar"
        if saved.is_file():
            packed = saved.read_bytes()
        else:
            packed = subprocess.run(
                ["git", "archive", revision, "scripts/check_conventions.py"],
                cwd=ROOT, check=True, capture_output=True,
            ).stdout
        target = tmp_path_factory.mktemp("conventions-baseline")
        with tarfile.open(fileobj=io.BytesIO(packed)) as archive:
            archive.extract("scripts/check_conventions.py", target, filter="data")
        path = target / "scripts" / "check_conventions.py"
        spec = importlib.util.spec_from_file_location("check_conventions_baseline", path)
        assert spec is not None and spec.loader is not None
        module = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = module  # dataclasses look their module up here
        try:
            spec.loader.exec_module(module)
            yield module
        finally:
            sys.modules.pop(spec.name, None)

    def test_a_task_kept_from_qt_is_caught(self, checker, tmp_path):
        """Ключевое требование: пул не держит законченную задачу до выхода.

        PySide делает пул Python-родителем задачи; с ``setAutoDelete(False)``
        круг «загрузка и отмена» оставлял задачу, её ролик, сокет и 15
        описателей Semaphore.
        """
        (tmp_path / "worker.py").write_text(
            "class Worker:\n    def __init__(self):\n        self.setAutoDelete(False)\n",
            encoding="utf-8",
        )

        problems = checker.check_pool_task_ownership(tmp_path)

        assert len(problems) == 1
        assert "worker.py:3" in problems[0]

    def test_a_bare_try_take_is_caught(self, checker, tmp_path):
        """Голый ``tryTake`` на удалённой Qt задаче падает, а снятую не освобождает."""
        (tmp_path / "owner.py").write_text(
            "def cancel(self):\n"
            "    taken = self._task is not None and self._pool.tryTake(self._task)\n"
            "    return taken\n",
            encoding="utf-8",
        )

        problems = checker.check_pool_task_ownership(tmp_path)

        assert len(problems) == 1
        assert "owner.py:2" in problems[0]

    def test_each_violation_is_its_own_line(self, checker, tmp_path):
        (tmp_path / "both.py").write_text(
            "task.setAutoDelete(False)\nok = pool.tryTake(task)\n", encoding="utf-8",
        )
        (tmp_path / "nested").mkdir()
        (tmp_path / "nested" / "deep.py").write_text(
            "def stop(pool, job):\n    return pool.tryTake(job)\n", encoding="utf-8",
        )

        problems = checker.check_pool_task_ownership(tmp_path)

        assert len(problems) == 3
        joined = "\n".join(problems)
        assert "both.py:1" in joined and "both.py:2" in joined and "deep.py:2" in joined

    def test_comments_do_not_count(self, checker, tmp_path):
        """Пояснение, почему ``False`` убран, — не нарушение."""
        (tmp_path / "explained.py").write_text(
            "# setAutoDelete(False) не давал полезной защиты\n"
            "self.setAutoDelete(True)  # не self.setAutoDelete(False)\n"
            "pass  # пул сам снимет: pool.tryTake(task) здесь не нужен\n",
            encoding="utf-8",
        )

        assert checker.check_pool_task_ownership(tmp_path) == []

    def test_only_the_owner_module_may_take(self, checker, tmp_path):
        """Исключение — ровно ``utils/threads.py``, а не любой файл с таким именем."""
        body = "def take_queued(pool, task):\n    return pool.tryTake(task)\n"
        (tmp_path / "utils").mkdir()
        (tmp_path / "utils" / "threads.py").write_text(body, encoding="utf-8")
        (tmp_path / "watch").mkdir()
        (tmp_path / "watch" / "threads.py").write_text(body, encoding="utf-8")

        problems = checker.check_pool_task_ownership(tmp_path)

        assert len(problems) == 1
        assert "watch/threads.py:2" in problems[0].replace("\\", "/")

    def test_letting_qt_delete_the_task_is_fine(self, checker, tmp_path):
        (tmp_path / "fine.py").write_text(
            "self.setAutoDelete(True)\ntaken = take_queued(self._pool, task)\n",
            encoding="utf-8",
        )

        assert checker.check_pool_task_ownership(tmp_path) == []

    def test_a_violation_fails_the_conventions_run(self, checker, tmp_path, monkeypatch, capsys):
        """Правило входит в общий прогон соглашений, а не только существует."""
        (tmp_path / "kept.py").write_text("job.setAutoDelete(False)\n", encoding="utf-8")
        rule = checker.check_pool_task_ownership
        monkeypatch.setattr(checker, "check_pool_task_ownership", lambda: rule(tmp_path))

        assert checker.main() == 1
        printed = capsys.readouterr().out
        assert "Задачи пула потоков Qt" in printed
        assert "kept.py:1" in printed

    def test_the_real_project_is_clean(self, checker):
        assert checker.check_pool_task_ownership() == []


@pytest.fixture(scope="module")
def native_adapter_pair(checker):
    modules = {
        "src/mediadl/utils/linux_media_sandbox.py",
        "src/mediadl/utils/windows_media_sandbox.py",
    }
    pair = [function for function in checker.collect_functions()
            if function.name == "popen_factory" and function.module in modules and not function.parent]
    assert len(pair) == 2 and {function.module for function in pair} == modules
    return pair


class TestNativeAdapterNameScope:
    def test_actual_os_adapter_pair_has_one_contract_and_distinct_bodies(self, checker, native_adapter_pair):
        assert "popen_factory" not in checker.ALLOWED_REPEATED_NAMES
        assert checker.check_duplicate_names(native_adapter_pair) == []
        assert native_adapter_pair[0].body_hash != native_adapter_pair[1].body_hash
        assert checker.check_duplicate_bodies(native_adapter_pair) == []

    @pytest.mark.parametrize("third_module", [
        "src/mediadl/utils/other_media_sandbox.py", "other/utils/linux_media_sandbox.py",
    ])
    def test_third_module_cannot_borrow_the_pair_exception(self, checker, native_adapter_pair, third_module):
        third = replace(native_adapter_pair[0], module=third_module, line=1)
        problems = checker.check_duplicate_names([*native_adapter_pair, third])
        assert len(problems) == 1 and third_module in problems[0] and "popen_factory" in problems[0]

    def test_one_known_adapter_and_unrelated_module_still_conflict(self, checker, native_adapter_pair):
        third = replace(native_adapter_pair[1], module="src/mediadl/media/unrelated.py", line=1)
        assert len(checker.check_duplicate_names([native_adapter_pair[0], third])) == 1

    def test_matching_bodies_are_not_exempted_with_the_names(self, checker, native_adapter_pair):
        first = replace(native_adapter_pair[0], statements=checker.MIN_BODY_STATEMENTS)
        copied = replace(native_adapter_pair[1], body_hash=first.body_hash, statements=first.statements)
        assert checker.check_duplicate_names([first, copied]) == []
        assert len(checker.check_duplicate_bodies([first, copied])) == 1
