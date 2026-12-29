"""Каким yt-dlp работает приложение.

yt-dlp живёт отдельной программой, как FFmpeg и Deno: он приходит с
установщиком и обновляется сам, не дожидаясь новой сборки приложения.
Отсюда два файла с одним именем — поставочный и обновлённый, — и вопрос
«каким работать» должен решаться в одном месте.

Два места разошлись бы ровно тогда, когда одно из них обновилось, а
другое нет: разбор ссылки шёл бы новым yt-dlp, а скачивание старым, и
понять это было бы нечем.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

from mediadl.services import components
from mediadl.utils import paths


@pytest.fixture
def places(tmp_path: Path, monkeypatch) -> tuple[Path, Path]:
    """Где приложение ищет компоненты: сначала обновлённое, потом поставочное.

    Порядок — из utils/paths._candidate_binary_dirs, одного на все четыре
    компонента; здесь только два каталога вместо настоящих.
    """
    updated, shipped = tmp_path / "bin", tmp_path / "поставка"
    monkeypatch.setattr(paths, "_candidate_binary_dirs", lambda: [updated, shipped])
    monkeypatch.setattr(paths.shutil, "which", lambda _name: None)
    return updated, shipped


# Имя исполняемого файла по правилу системы: у Windows — с `.exe`, у Linux —
# без. Так же его ищет `utils/paths.find_binary`: файл другой системы
# запустить нельзя, и брать его приложение не должно.
YTDLP_FILE = "yt-dlp.exe" if os.name == "nt" else "yt-dlp"
FOREIGN_YTDLP_FILE = "yt-dlp" if os.name == "nt" else "yt-dlp.exe"


def put(directory: Path, name: str = YTDLP_FILE) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    target = directory / name
    target.write_bytes(b"MZ")
    target.chmod(0o755)
    return target.resolve()


class TestWhichYtdlpRuns:
    def test_the_updated_one_wins(self, places):
        """Ключевое требование: обновлённый сильнее поставочного.

        Иначе обновление ничего не меняет: приложение продолжает звать
        тот файл, что пришёл с установщиком, и человек ждёт исправлений,
        которых у него нет.
        """
        updated, shipped = places
        put(shipped)
        newest = put(updated)

        assert components.ytdlp_path() == newest

    def test_without_an_update_the_shipped_one_runs(self, places):
        """Обновления ещё не было — работает то, что принёс установщик."""
        _updated, shipped = places
        delivered = put(shipped)

        assert components.ytdlp_path() == delivered

    def test_nothing_at_all_is_an_honest_none(self, places):
        """Файла нет нигде — это ответ «нет», а не выдуманный путь."""
        assert components.ytdlp_path() is None

    def test_a_file_of_the_other_system_is_not_taken(self, places):
        """Ключевое требование: yt-dlp другой системы — не наш, даже если лежит на месте.

        Рабочая копия общая: в `vendor/` под Linux лежит `yt-dlp.exe` с
        машины сборки Windows. Возьми его приложение — каждая загрузка
        падала бы на запуске чужого исполняемого файла.
        """
        updated, shipped = places
        put(updated, FOREIGN_YTDLP_FILE)
        put(shipped, FOREIGN_YTDLP_FILE)

        assert components.ytdlp_path() is None

    def test_the_rule_is_not_written_twice(self):
        """Правило «обновлённый сильнее» живёт в utils/paths, и только там."""
        root = Path(__file__).resolve().parents[2]
        source = (root / "src" / "mediadl" / "services" / "components.py").read_text(
            encoding="utf-8"
        )

        assert '"bin"' not in source
        assert "find_binary(\"yt-dlp\")" in source


class TestTheComponentIsPartOfTheDelivery:
    """yt-dlp едет с установщиком, а не скачивается при первом запуске.

    Обновление — дело фоновое и необязательное: без сети приложение
    обязано работать сразу после установки.
    """

    def test_the_manifest_describes_it(self):
        import json

        root = Path(__file__).resolve().parents[2]
        manifest = json.loads(
            (root / "packaging" / "components.json").read_text(encoding="utf-8")
        )
        described = {item["name"]: item for item in manifest["components"]}

        assert "yt-dlp" in described, "компонент не описан — сборка его не возьмёт"
        assert described["yt-dlp"]["files"][0]["target"] == "yt-dlp/yt-dlp.exe"

    def test_the_build_puts_it_next_to_the_application(self):
        root = Path(__file__).resolve().parents[2]
        spec = (root / "packaging" / "mda.spec").read_text(encoding="utf-8")

        # Список файлов сборка берёт из манифеста; файл описан там с местом назначения.
        import json

        manifest = json.loads((root / "packaging" / "components.json").read_text(encoding="utf-8"))
        described = {item["name"]: item for item in manifest["components"]}
        assert described["yt-dlp"]["destination"] == "yt-dlp", "в сборку файл не попадает"
        assert 'json.loads((ROOT / "packaging" / "components.json")' in spec

    @staticmethod
    def _described() -> dict:
        import json

        root = Path(__file__).resolve().parents[2]
        manifest = json.loads((root / "packaging" / "components.json").read_text(encoding="utf-8"))
        return {item["name"]: item for item in manifest["components"]}["yt-dlp"]

    def test_the_application_looks_where_the_build_puts_it(self, tmp_path: Path, monkeypatch):
        """Каталог поиска и каталог сборки — одно и то же место.

        Разъехавшись, они дают файл, который есть, но которого приложение
        не видит: молчаливый отказ вместо понятного.

        Из исходников файл лежит там, куда его кладёт `fetch_components`:
        каталог из `target` описи — в `vendor/` на Windows, в `vendor-linux/`
        вне Windows, где `vendor/` занят Windows-сборками общей рабочей
        копии. Проверяется договор, а не написание строки в `paths.py`.
        """
        folder = Path(self._described()["files"][0]["target"]).parent
        checkout = tmp_path / "рабочая копия"
        vendor = checkout / ("vendor" if sys.platform == "win32" else "vendor-linux")
        monkeypatch.setattr(paths, "project_root", lambda: checkout)
        monkeypatch.delattr(sys, "frozen", raising=False)
        monkeypatch.setattr(paths.shutil, "which", lambda _name: None)
        fetched = put(vendor / folder)

        assert components.ytdlp_path() == fetched

    def test_the_built_application_looks_where_the_build_puts_it(
        self, tmp_path: Path, monkeypatch
    ):
        """В собранном приложении файл лежит в `destination` описи внутри `_internal`."""
        destination = self._described()["destination"]
        program = tmp_path / "MDA"
        bundle = program / "_internal"
        monkeypatch.setattr(paths, "project_root", lambda: tmp_path / "исходников нет")
        monkeypatch.setattr(sys, "frozen", True, raising=False)
        monkeypatch.setattr(sys, "_MEIPASS", str(bundle), raising=False)
        monkeypatch.setattr(sys, "executable", str(program / "MDA.exe"))
        monkeypatch.setattr(paths.shutil, "which", lambda _name: None)
        shipped = put(bundle / destination)

        assert components.ytdlp_path() == shipped


class TestThePythonPackageIsGone:
    """yt-dlp внутри приложения быть не должно — ни строкой импорта.

    Она приходит отдельным .exe со своими зависимостями внутри и
    обновляется сама. Вернись импорт — приложение снова держалось бы за
    внутренности библиотеки, а обновлять пришлось бы сборкой.

    Проверка нужна именно как проверка: импорт вернуть легко и незаметно,
    достаточно одной строки в новом модуле. Сборка при этом не упадёт —
    пакет всё ещё стоит в окружении разработчика.
    """

    def test_the_application_never_imports_it(self):
        import ast

        root = Path(__file__).resolve().parents[2]
        guilty: list[str] = []
        for path in sorted((root / "src" / "mediadl").rglob("*.py")):
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
            for node in ast.walk(tree):
                names: list[str] = []
                if isinstance(node, ast.Import):
                    names = [alias.name for alias in node.names]
                elif isinstance(node, ast.ImportFrom):
                    names = [node.module or ""]
                if any(name.split(".")[0] in ("yt_dlp", "yt_dlp_ejs") for name in names):
                    guilty.append(str(path.relative_to(root)))

        assert guilty == [], f"пакет yt-dlp снова внутри приложения: {guilty}"

    def test_the_build_leaves_it_out(self):
        root = Path(__file__).resolve().parents[2]
        spec = (root / "packaging" / "mda.spec").read_text(encoding="utf-8")

        assert '"yt_dlp"' in spec, "пакет не исключён из сборки"
        assert "collect_submodules(\"yt_dlp" not in spec

    def test_it_is_not_a_dependency_of_the_application(self):
        root = Path(__file__).resolve().parents[2]
        project = (root / "pyproject.toml").read_text(encoding="utf-8")
        block = project[project.index("dependencies = ["):]
        block = block[: block.index("]")]

        assert "yt-dlp" not in block, "yt-dlp снова числится пакетом приложения"
