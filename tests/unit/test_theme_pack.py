"""Загрузка наборов оформления.

Набор пишет человек, а не программа: там будут опечатки, забытые запятые
и цвета вида «синий». Ни одна из этих ошибок не должна оставить
пользователя без интерфейса — он получит встроенное оформление и строку
в журнале.
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

from mediadl.config.theme import (  # noqa: E402
    BUILTIN_NAME,
    available_packs,
    builtin_dir,
    load_pack,
)
from mediadl.utils import paths  # noqa: E402


@pytest.fixture
def packs_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Каталог наборов пользователя во временной папке."""
    folder = tmp_path / "themes"
    folder.mkdir()
    monkeypatch.setattr(paths, "themes_dir", lambda: folder)
    return folder


def write_pack(root: Path, name: str, data: dict | str) -> Path:
    folder = root / name
    folder.mkdir(parents=True, exist_ok=True)
    text = data if isinstance(data, str) else json.dumps(data, ensure_ascii=False)
    (folder / "theme.json").write_text(text, encoding="utf-8")
    return folder


class TestBuiltin:
    def test_loads_without_arguments(self):
        pack = load_pack()

        assert pack.name == BUILTIN_NAME
        assert pack.colors.dark.background.startswith("#")
        assert pack.metrics.radius > 0
        assert len(pack.icons.glyphs) > 30

    def test_is_always_available(self, packs_dir):
        names = [item["name"] for item in available_packs()]

        assert names[0] == BUILTIN_NAME

    def test_bundled_icon_font_contains_every_default_glyph(self):
        """Linux не должен зависеть от отсутствующих Windows-шрифтов Segoe.

        QFontDatabase меняет глобальное состояние Qt. Проверяем файл в
        отдельном процессе, иначе после тысяч предыдущих тестов драйвер
        шрифтов Windows иногда аварийно завершает весь pytest без отчёта.
        """
        completed = subprocess.run(
            [sys.executable, str(Path(__file__).resolve()), "--check-icon-font"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
        )

        assert completed.returncode == 0, completed.stdout + completed.stderr


class TestPartialPack:
    def test_three_lines_are_enough(self, packs_dir):
        """Ключевое требование: набор можно писать по частям.

        Иначе автору пришлось бы переписывать шесть десятков значений
        ради одного акцента, а при обновлении приложения — догонять
        каждое новое.
        """
        write_pack(packs_dir, "мой", {"title": "Мой", "colors": {"accent": "#FF0000"}})

        pack = load_pack("мой")

        assert pack.name == "мой"
        assert pack.colors.accent == "#FF0000"
        # Всё остальное досталось от встроенного.
        assert pack.colors.dark.background == load_pack().colors.dark.background
        assert len(pack.icons.glyphs) > 30

    def test_deep_keys_merge_one_by_one(self, packs_dir):
        write_pack(packs_dir, "мой", {"metrics": {"radius": 2}})

        pack = load_pack("мой")

        assert pack.metrics.radius == 2
        assert pack.metrics.radiusLarge == load_pack().metrics.radiusLarge

    def test_lists_are_replaced_whole(self, packs_dir):
        """Половина списка шрифтов — не то, что имел в виду автор."""
        write_pack(packs_dir, "мой", {"fonts": {"text": ["Comic Sans MS"]}})

        assert load_pack("мой").fonts.text == ["Comic Sans MS"]


class TestBrokenPack:
    @pytest.mark.parametrize(
        ("case", "content"),
        [
            ("сломанный JSON", "{ это не json"),
            ("не объект", "[1, 2, 3]"),
            ("цвет словами", '{"colors": {"accent": "синий"}}'),
            ("цвет без решётки", '{"colors": {"accent": "4F7CFF"}}'),
            ("отступ в километрах", '{"metrics": {"spacing": 99999}}'),
            ("шрифт в ноль", '{"type": {"body": 0}}'),
            ("группа не та", '{"colors": {"dark": "тёмная"}}'),
        ],
    )
    def test_falls_back_to_builtin(self, packs_dir, case, content):
        """Ключевое требование: ошибка в наборе не оставляет без интерфейса."""
        write_pack(packs_dir, "битый", content)

        pack = load_pack("битый")

        assert pack.name == BUILTIN_NAME, case
        assert pack.colors.accent == load_pack().colors.accent, case

    def test_missing_pack_falls_back(self, packs_dir):
        pack = load_pack("которого нет")

        assert pack.name == BUILTIN_NAME

    def test_folder_without_manifest_is_not_offered(self, packs_dir):
        (packs_dir / "просто папка").mkdir()

        names = [item["name"] for item in available_packs()]

        assert "просто папка" not in names

    def test_broken_pack_is_not_offered(self, packs_dir):
        write_pack(packs_dir, "битый", "{ нет")

        names = [item["name"] for item in available_packs()]

        assert "битый" not in names


class TestFiles:
    def test_icons_and_images_become_addresses(self, packs_dir):
        folder = write_pack(packs_dir, "свой", {"title": "Свой"})
        (folder / "icons").mkdir()
        (folder / "icons" / "play.svg").write_text("<svg/>", encoding="utf-8")
        (folder / "images").mkdir()
        (folder / "images" / "logo.png").write_bytes(b"")

        pack = load_pack("свой")

        assert pack.iconFiles["play"].startswith("file:")
        assert pack.iconFiles["play"].endswith("play.svg")
        assert "logo" in pack.images

    def test_alien_extensions_are_ignored(self, packs_dir):
        """В папке набора окажется и .psd, и .ai, и Thumbs.db."""
        folder = write_pack(packs_dir, "свой", {})
        (folder / "icons").mkdir()
        (folder / "icons" / "play.psd").write_bytes(b"")
        (folder / "icons" / "заметки.txt").write_text("", encoding="utf-8")

        assert load_pack("свой").iconFiles == {}

    def test_fonts_are_collected(self, packs_dir):
        folder = write_pack(packs_dir, "свой", {})
        (folder / "fonts").mkdir()
        (folder / "fonts" / "Inter.ttf").write_bytes(b"")

        files = load_pack("свой").fontFiles
        assert any(path.endswith("material-symbols-outlined.ttf") for path in files)
        assert any(path.endswith("Inter.ttf") for path in files)

    def test_builtin_pack_files_do_not_leak_into_user_pack(self, packs_dir):
        """Иконки берутся из того набора, который выбран, а не отовсюду."""
        write_pack(packs_dir, "пустой", {})

        assert load_pack("пустой").iconFiles == {}


class TestTokens:
    def test_every_group_reaches_qml(self):
        tokens = load_pack().tokens()

        for group in ("colors", "fonts", "icons", "type", "metrics", "motion"):
            assert group in tokens, group
        assert "iconFiles" in tokens
        assert "images" in tokens


def test_a_pack_nested_too_deep_falls_back_to_the_builtin(tmp_path, monkeypatch):
    """Ключевое требование: сломанный набор не оставляет человека без приложения.

    theme.json с вложенностью в тысячи уровней ронял разбор `RecursionError`,
    а тот не `ValueError` и проходил мимо всех `except`: приложение не
    запускалось, пока такой набор выбран в настройках.
    """
    from mediadl.config import theme as theme_module

    monkeypatch.setattr(theme_module.paths, "themes_dir", lambda: tmp_path)
    folder = tmp_path / "глубокий"
    folder.mkdir()
    (folder / "theme.json").write_text('{"a":' * 50_000 + "1" + "}" * 50_000, encoding="utf-8")

    pack = theme_module.load_pack("глубокий")

    assert pack.name == theme_module.BUILTIN_NAME, "приложение осталось бы без оформления"
    assert all(item["name"] != "глубокий" for item in theme_module.available_packs())


def _check_icon_font() -> int:
    """Изолированная проверка таблицы глифов для дочернего процесса."""
    from PySide6.QtGui import QFont, QFontDatabase, QGuiApplication, QRawFont

    application = QGuiApplication.instance() or QGuiApplication([])
    font_path = builtin_dir() / "fonts" / "material-symbols-outlined.ttf"
    font_id = QFontDatabase.addApplicationFont(str(font_path))
    if font_id < 0:
        print(f"Qt не принял шрифт: {font_path}")
        return 1
    families = QFontDatabase.applicationFontFamilies(font_id)
    if "Material Symbols Outlined" not in families:
        print(f"неожиданное семейство шрифта: {families}")
        return 1

    raw = QRawFont.fromFont(QFont("Material Symbols Outlined", 24))
    if not raw.isValid():
        print("Qt не смог создать QRawFont")
        return 1
    missing = []
    for name, glyph in load_pack().icons.glyphs.items():
        indexes = raw.glyphIndexesForString(glyph)
        if not indexes or indexes[0] == 0:
            missing.append(name)
    if missing:
        print("в шрифте нет глифов: " + ", ".join(missing))
        return 1

    application.quit()
    return 0


if __name__ == "__main__" and sys.argv[1:] == ["--check-icon-font"]:
    raise SystemExit(_check_icon_font())
