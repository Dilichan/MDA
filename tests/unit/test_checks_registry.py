"""Новая живая проверка попадает в сборку сама.

Проверки вписывались в сборщик руками, и новая туда просто не попадала:
файл лежит в ``checks/``, а гоняется только если о нём вспомнили. Узнать
об этом можно было бы лишь от пользователя, у которого сломалось то, что
проверка ловила.

Теперь список собирает ``checks/registry.py``, обходя каталог, а каждая
проверка объявляет свой уровень у себя. Этот тест стережёт объявление:
без него новая проверка молча не гонялась бы.
"""

from __future__ import annotations

import ast
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from checks import registry  # noqa: E402


class TestEveryCheckDeclaresItself:
    def test_no_check_is_left_undeclared(self):
        """Ключевое требование: забыть объявление нельзя.

        Уровень решает, попадёт ли проверка в сборку. Без него она не
        попадёт никуда — и это самый тихий вид поломки: всё зелёное,
        потому что никто ничего не проверял.
        """
        undeclared = [
            name for name, (level, _args) in registry.all_checks().items()
            if level is None
        ]

        assert not undeclared, (
            f"проверки без BUILD_CHECK: {undeclared}. Объявите уровень "
            f"(fast / full / manual) — см. checks/registry.py."
        )

    def test_levels_are_from_the_known_set(self):
        wrong = {
            name: level for name, (level, _args) in registry.all_checks().items()
            if level not in registry.LEVELS
        }

        assert not wrong, f"неизвестные уровни: {wrong}, допустимы {registry.LEVELS}"

    def test_registry_finds_the_checks_that_exist(self):
        """Список идёт от каталога, а не от захардкоженного перечня."""
        found = set(registry.all_checks())
        on_disk = {
            path.stem for path in registry.CHECKS_DIR.glob("*.py")
            if path.stem not in registry.NOT_A_CHECK
        }

        assert found == on_disk


class TestWhatTheBuildRuns:
    def test_fast_level_is_not_empty(self):
        """Пустой список означал бы сборку без единой живой проверки."""
        assert registry.commands("fast")

    def test_full_includes_everything_fast(self):
        """Полный прогон обязан быть надмножеством быстрого.

        Иначе перед раздачей людям проверялось бы меньше, чем в обычной
        сборке, — ровно наоборот тому, что нужно.
        """
        fast = {tuple(item) for item in registry.commands("fast")}
        full = {tuple(item) for item in registry.commands("full")}

        assert fast <= full

    def test_manual_checks_never_reach_the_build(self):
        """Им нужен живой сервер, файл от пользователя или тихая машина.

        Попади они в сборку — она падала бы у любого, кто собирает без
        доступа к серверу.
        """
        manual = {
            name for name, (level, _args) in registry.all_checks().items()
            if level == "manual"
        }
        # Сверяются имена модулей целиком, а не подстрока командной строки:
        # иначе ручная `player` «находилась» внутри быстрой `player_hidden`.
        planned = {item[1] for item in registry.commands("full")}

        for name in manual:
            assert f"checks.{name}" not in planned, f"{name} не должна попадать в сборку"

    @pytest.mark.parametrize("level", ["fast", "full"])
    def test_commands_are_runnable_module_calls(self, level):
        for command in registry.commands(level):
            assert command[0] == "-m"
            assert command[1].startswith("checks.")


class TestTheBuildScriptUsesTheRegistry:
    def test_build_does_not_list_checks_by_hand(self):
        """Ключевое требование: список в одном месте, а не в двух.

        Пропиши сборщик проверки списком — он разъедется с каталогом на
        первой же новой, и заметить это будет нечем.
        """
        script = (ROOT / "scripts" / "build.ps1").read_text(encoding="utf-8")

        assert "checks.registry" in script, "сборщик не спрашивает реестр"

        # Комментарии выбрасываем: в них проверки называть можно и нужно —
        # там объясняется, почему одни в сборку входят, а другие нет.
        # Запрещён именно исполняемый вызов.
        code = "\n".join(
            line.split("#", 1)[0] for line in script.split("\n")
        )

        for name in registry.all_checks():
            assert f"checks.{name}" not in code, (
                f"сборщик вызывает checks.{name} напрямую — список должен "
                "приходить из реестра"
            )


class TestTheChecksAskForControllersThatExist:
    """Живая проверка зовёт контроллеры по имени — имена должны быть.

    `checks/monkey.py` обезвреживает то, что вредит машине, и берёт
    контроллеры из словаря по строке. Убранная служба обновлений оставила
    там `controllers["updates"]`, и сборка встала на живой проверке —
    после того, как полторы тысячи тестов прошли зелёными. Ни ruff, ни
    mypy строку в словаре не видят.
    """

    def asked_names(self) -> set[str]:
        import ast

        source = (ROOT / "checks" / "monkey.py").read_text(encoding="utf-8")
        found: set[str] = set()
        for node in ast.walk(ast.parse(source)):
            if not isinstance(node, ast.Subscript):
                continue
            value = node.value
            if not isinstance(value, ast.Name) or value.id != "controllers":
                continue
            key = node.slice
            if isinstance(key, ast.Constant) and isinstance(key.value, str):
                found.add(key.value)
        return found

    def known_names(self) -> set[str]:
        import ast

        source = (ROOT / "src" / "mediadl" / "app" / "application.py").read_text(
            encoding="utf-8"
        )
        found: set[str] = set()
        for owner in ast.parse(source).body:
            if not isinstance(owner, ast.ClassDef) or owner.name != "Application":
                continue
            for method in owner.body:
                if not isinstance(method, ast.FunctionDef) or method.name != "build_controllers":
                    continue
                # Each owner is published as it is constructed, so partial
                # startup can drain the owners accepted before a failure.
                for node in ast.walk(method):
                    if not isinstance(node, ast.Assign):
                        continue
                    for target in node.targets:
                        if (isinstance(target, ast.Subscript)
                                and isinstance(target.value, ast.Attribute)
                                and target.value.attr == "_controllers"
                                and isinstance(target.value.value, ast.Name)
                                and target.value.value.id == "self"
                                and isinstance(target.slice, ast.Constant)
                                and isinstance(target.slice.value, str)):
                            found.add(target.slice.value)
        return found

    def test_every_asked_controller_is_built(self):
        known = self.known_names()

        assert known, "словарь контроллеров не нашёлся — проверка вхолостую"
        assert self.asked_names() <= known, (
            f"живая проверка зовёт то, чего нет: {sorted(self.asked_names() - known)}"
        )

    def test_unknown_controller_request_is_rejected(self, monkeypatch):
        unknown = "__missing_controller_for_guard__"
        assert unknown not in self.known_names()
        demanded = self.asked_names() | {unknown}
        monkeypatch.setattr(self, "asked_names", lambda: demanded)

        with pytest.raises(AssertionError, match=unknown):
            self.test_every_asked_controller_is_built()


class TestThePageListIsOne:
    """Страницы приложения перечислены в стендах один раз и совпадают с ним."""

    CHECKS = Path(__file__).resolve().parents[2] / "checks"

    def pages_in_common(self) -> list:
        tree = ast.parse((self.CHECKS / "common.py").read_text(encoding="utf-8"))
        for node in tree.body:
            if isinstance(node, ast.Assign) and any(
                isinstance(target, ast.Name) and target.id == "PAGES" for target in node.targets
            ):
                return list(ast.literal_eval(node.value))
        raise AssertionError("в checks/common.py нет PAGES")

    def test_the_list_matches_the_application(self):
        """Ключевое требование: стенды обходят столько страниц, сколько их есть.

        Списков было три, и один отстал: hardware.py обходил семь страниц
        из восьми и никогда не открывал «Сервера» — ни при программной
        отрисовке, ни при масштабе 150 %, ни в глубоком пути с кириллицей.
        """
        from mediadl.ui.controllers.app_controller import PAGE_COUNT

        pages = self.pages_in_common()

        assert [index for index, _name in pages] == list(range(PAGE_COUNT))

    @pytest.mark.parametrize("stand", ["pages.py", "monkey.py", "hardware.py"])
    def test_no_stand_keeps_its_own_copy(self, stand):
        source = (self.CHECKS / stand).read_text(encoding="utf-8")

        assert "PAGES = (" not in source, f"{stand} завёл свой список страниц"
        assert "range(7)" not in source
        assert "PAGES" in source


class TestTheStandsShareTheirScaffolding:
    """Подъём приложения, сборщик жалоб и прозрачное окно — в common."""

    CHECKS = Path(__file__).resolve().parents[2] / "checks"

    @pytest.mark.parametrize("stand", ["pages.py", "monkey.py", "hardware.py", "idle.py", "accent.py"])
    def test_no_stand_raises_the_application_itself(self, stand):
        """Ключевое требование: приложение поднимается одним путём.

        В пяти стендах порядок был переписан заново, и в одном уже пропал
        configure_high_dpi — стенд проверял не то приложение, что у людей.
        """
        source = (self.CHECKS / stand).read_text(encoding="utf-8")

        assert "application.build_controllers()" not in source, stand
        assert "qInstallMessageHandler(" not in source, stand
        assert "def load_transparent" not in source, stand
        assert "start_application(" in source, stand

    def test_process_metrics_live_in_one_module(self):
        """leaks импортировал idle — стенд исполнял стенд ради двух функций."""
        leaks = (self.CHECKS / "leaks.py").read_text(encoding="utf-8")

        assert "from checks.idle import" not in leaks
        assert "def handle_count" not in leaks
        assert (self.CHECKS / "metrics.py").is_file()


class TestTheStandsSpeakTheApplicationsWords:
    CHECKS = Path(__file__).resolve().parents[2] / "checks"

    def test_the_waiting_stage_is_the_applications_constant(self):
        """Ключевое требование: стенд сторожит смысл, а не набранный заново текст."""
        from mediadl.watch.upload_queue import WAIT_STAGES

        source = (self.CHECKS / "room_space.py").read_text(encoding="utf-8")

        for words in WAIT_STAGES.values():
            assert f'"{words}"' not in source, words
        assert "NO_SLOT_STAGE" in source

    def test_junk_links_are_one_table(self):
        room = (self.CHECKS / "room.py").read_text(encoding="utf-8")
        player = (self.CHECKS / "player.py").read_text(encoding="utf-8")

        assert "JUNK_LINKS" in room and "JUNK_LINKS" in player
        assert "file:///C:/Windows/win.ini" not in room + player

    def test_ytdlp_is_run_the_way_the_application_runs_it(self):
        source = (self.CHECKS / "ytdlp.py").read_text(encoding="utf-8")

        assert "subprocess.run(" not in source
        assert "ytdlp_cli.run(" in source

    def test_quality_table_asks_the_application_for_the_split(self):
        source = (self.CHECKS / "quality.py").read_text(encoding="utf-8")

        # Раскладку и порог отказа таблица получает одним вызовом — тем же,
        # каким пользуется подготовка ролика.
        assert "plan_encode(" in source
        assert "bitrate_split(" not in source
        assert "total - audio - 24" not in source
