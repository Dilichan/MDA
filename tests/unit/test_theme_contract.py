"""Договор между разметкой, темой и набором оформления.

Три стороны обязаны совпадать:

* разметка просит `Theme.spacingLarge` — такое свойство должно быть в `Theme.qml`;
* `Theme.qml` читает `pack.metrics.spacingLarge` — такой ключ должен быть в `theme.json`;
* разметка просит `Icons.play` — такой глиф должен быть в наборе.

Расхождение не ломает ни ruff, ни mypy, ни запуск: QML подставляет
`undefined`, отступ молча становится нулём, иконка — пустотой. Так в
`PlayerPage` полгода жил `Theme.spacingMedium`, которого никогда не было.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from mediadl.config.theme import load_pack
from mediadl.utils.paths import qml_root

THEME_QML = qml_root() / "themes" / "Theme.qml"
ICONS_QML = qml_root() / "themes" / "Icons.qml"

_DECLARED = re.compile(r"^\s*(?:readonly\s+)?property\s+\w+\s+(\w+)\s*:", re.MULTILINE)
_FUNCTION = re.compile(r"^\s*function\s+(\w+)\s*\(", re.MULTILINE)


def declared(path: Path) -> set[str]:
    text = path.read_text(encoding="utf-8")
    return set(_DECLARED.findall(text)) | set(_FUNCTION.findall(text))


def used(singleton: str) -> dict[str, list[str]]:
    """Где и что просят у синглтона: имя -> файлы."""
    pattern = re.compile(rf"\b{singleton}\.(\w+)")
    found: dict[str, list[str]] = {}
    for path in sorted(qml_root().rglob("*.qml")):
        if path.parent.name == "themes":
            continue
        for name in pattern.findall(path.read_text(encoding="utf-8")):
            found.setdefault(name, []).append(path.name)
    return found


def _relative_luminance(value: str) -> float:
    """WCAG 2.x relative luminance for an opaque ``#RRGGBB`` color."""

    def linear(channel: int) -> float:
        normalized = channel / 255
        return (
            normalized / 12.92
            if normalized <= 0.04045
            else ((normalized + 0.055) / 1.055) ** 2.4
        )

    red, green, blue = (int(value[index : index + 2], 16) for index in (1, 3, 5))
    return 0.2126 * linear(red) + 0.7152 * linear(green) + 0.0722 * linear(blue)


class TestThemeProperties:
    def test_every_requested_property_exists(self):
        """Ключевое требование: `Theme.чегоНет` не должен молча стать нулём."""
        known = declared(THEME_QML)
        missing = {
            name: sorted(set(files))
            for name, files in used("Theme").items()
            if name not in known
        }

        assert not missing, f"нет таких свойств у Theme: {missing}"

    def test_filled_badges_choose_a_contrasting_foreground(self):
        badge = (qml_root() / "components" / "Badge.qml").read_text(encoding="utf-8")

        assert "Theme.contrastForeground(accentColor)" in badge
        assert "filled ? Theme.accentForeground" not in badge

    def test_black_or_white_meets_wcag_for_every_theme_badge_color(self):
        """Статусы и пользовательские акценты должны читаться в filled Badge."""
        colors = load_pack().tokens()["colors"]
        candidates = [item["value"] for item in colors["accentPresets"]]
        for side in ("dark", "light"):
            candidates.extend(
                colors[side][name] for name in ("success", "warning", "danger", "info")
            )

        failures: list[tuple[str, float]] = []
        for value in candidates:
            luminance = _relative_luminance(value)
            best = max(1.05 / (luminance + 0.05), (luminance + 0.05) / 0.05)
            if best < 4.5:
                failures.append((value, best))

        assert not failures, f"цвета не достигают контраста 4.5: {failures}"


class TestIconNames:
    def test_every_requested_icon_exists(self):
        known = declared(ICONS_QML)
        missing = {
            name: sorted(set(files))
            for name, files in used("Icons").items()
            if name not in known
        }

        assert not missing, f"нет таких иконок: {missing}"

    def test_every_icon_name_has_a_glyph(self):
        """Имя иконки без глифа — пустое место на экране."""
        pack = load_pack()
        # Служебные свойства словаря, а не иконки.
        service = {"glyphs", "files", "family", "available", "recolor", "glyph", "source"}
        names = declared(ICONS_QML) - service

        missing = sorted(name for name in names if name not in pack.icons.glyphs)

        assert not missing, f"в наборе нет глифов: {missing}"

    def test_pack_has_no_glyphs_nobody_asks_for(self):
        """Лишний глиф — след переименования, которое сделали наполовину."""
        pack = load_pack()
        service = {"glyphs", "files", "family", "available", "recolor", "glyph", "source"}
        names = declared(ICONS_QML) - service

        extra = sorted(set(pack.icons.glyphs) - names)

        assert not extra, f"глифы, которых никто не просит: {extra}"


class TestPackKeys:
    """Theme.qml читает набор через pack.<группа>.<ключ> — ключи должны быть."""

    @pytest.mark.parametrize("group", ["colors", "type", "metrics", "motion", "fonts"])
    def test_every_key_theme_reads_is_in_the_pack(self, group):
        text = THEME_QML.read_text(encoding="utf-8")
        wanted = set(re.findall(rf"\bpack\.{group}\.(\w+)", text))
        available = set(load_pack().tokens()[group])

        missing = sorted(wanted - available)

        assert not missing, f"в theme.json нет ключей {group}: {missing}"


class TestPackDecidesTheLook:
    """Оформление приходит из набора, а не из разметки.

    Художник кладёт папку рядом с настройками и ждёт, что поменяется всё
    приложение. Любое число, оставленное в разметке, — это место, которое
    его набор не тронет: где-то останется прежний отступ, прежний радиус,
    прежний кегль. Заметить такое можно только глазами и только на своём
    наборе, поэтому проверяется списком свойств.

    Числами задаётся форма самого элемента (полоска, кружок, ширина
    переключателя) — она не про оформление и остаётся прежней при любом
    наборе. Ноль и единица разрешены: «нет отступа» и волосок в точку.
    """

    # Свойства, которые всегда про оформление: их значения живут в наборе.
    DESIGN = re.compile(
        r"^\s*(?:radius|spacing|padding|font\.pixelSize|border\.width"
        r"|[\w.]*[Mm]argins?)\s*:\s*(\d+)\s*$",
        re.MULTILINE,
    )

    def test_no_design_numbers_in_markup(self):
        offenders: list[str] = []
        for path in sorted(qml_root().rglob("*.qml")):
            if path.parent.name == "themes":
                continue
            for line_number, line in enumerate(
                path.read_text(encoding="utf-8").split("\n"), start=1
            ):
                match = self.DESIGN.match(line)
                if match and int(match.group(1)) > 1:
                    offenders.append(f"{path.name}:{line_number} — {line.strip()}")

        assert not offenders, (
            "оформление задано числом, набор оформления это не изменит:\n  "
            + "\n  ".join(offenders)
        )

    def test_no_colours_in_markup(self):
        """Цвет числом — самое заметное: чужой набор с ним не сойдётся."""
        offenders: list[str] = []
        colour = re.compile(r'"#[0-9a-fA-F]{3,8}"')
        for path in sorted(qml_root().rglob("*.qml")):
            if path.parent.name == "themes":
                continue
            for line_number, line in enumerate(
                path.read_text(encoding="utf-8").split("\n"), start=1
            ):
                if colour.search(line):
                    offenders.append(f"{path.name}:{line_number} — {line.strip()}")

        assert not offenders, "цвет задан числом:\n  " + "\n  ".join(offenders)


class TestArtistIsNotLeftAlone:
    """Кнопка «Открыть папку наборов» не должна приводить в пустоту.

    Художнику там нужно с чего-то начать: инструкция и образец со всеми
    значениями. Без них он видит пустой каталог и остаётся с догадкой, что
    в нём должно лежать.
    """

    def test_guide_and_sample_appear(self, tmp_path, monkeypatch):
        from mediadl.config import theme as theme_module

        monkeypatch.setattr(theme_module.paths, "themes_dir", lambda: tmp_path)
        theme_module.publish_guide()

        guide = tmp_path / theme_module.GUIDE_NAME
        sample = tmp_path / theme_module.SAMPLE_NAME
        assert guide.is_file(), "инструкции нет в папке наборов"
        assert sample.is_file(), "образца нет в папке наборов"

    def test_sample_is_the_real_pack(self, tmp_path, monkeypatch):
        """Образец — сам встроенный набор, а не рассказ о нём.

        Отдельная копия разошлась бы с приложением на первом же новом
        значении, и художник рисовал бы по устаревшему списку.
        """
        import json

        from mediadl.config import theme as theme_module

        monkeypatch.setattr(theme_module.paths, "themes_dir", lambda: tmp_path)
        theme_module.publish_guide()

        sample = json.loads(
            (tmp_path / theme_module.SAMPLE_NAME).read_text(encoding="utf-8")
        )
        builtin = json.loads(
            (theme_module.builtin_dir() / "theme.json").read_text(encoding="utf-8")
        )
        assert sample == builtin

    def test_artist_files_are_left_alone(self, tmp_path, monkeypatch):
        """В папке лежит чужая работа — трогаем только своё."""
        from mediadl.config import theme as theme_module

        monkeypatch.setattr(theme_module.paths, "themes_dir", lambda: tmp_path)
        own = tmp_path / "ночь"
        own.mkdir()
        (own / "theme.json").write_text('{"name": "ночь"}', encoding="utf-8")

        theme_module.publish_guide()

        assert (own / "theme.json").read_text(encoding="utf-8") == '{"name": "ночь"}'


class TestGuideShowsTheRealDesign:
    """В инструкции — нынешнее оформление, а не выдуманное.

    Художнику нужно знать, от чего он отталкивается. Цифры, списанные
    один раз руками, разойдутся с набором на первой же правке палитры, и
    он будет рисовать по несуществующему оформлению.
    """

    @staticmethod
    def guide() -> str:
        from mediadl.config import theme as theme_module

        return (
            theme_module.paths.resources_root() / "themes" / theme_module.GUIDE_NAME
        ).read_text(encoding="utf-8")

    def test_real_colours_are_quoted(self):
        pack = load_pack()
        text = self.guide()

        for value in (pack.colors.accent, pack.colors.dark.background,
                      pack.colors.dark.surface, pack.colors.light.surface):
            assert value in text, f"в инструкции нет нынешнего цвета {value}"

    def test_boundary_is_stated(self):
        """Что набор не меняет — сказано прямо, а не умолчанием."""
        text = self.guide()

        assert "Чего набор не меняет" in text
        for missing in ("расположение блоков", "начертание", "тени"):
            assert missing in text, f"в инструкции не сказано про «{missing}»"


def contrast(one: str, two: str) -> float:
    """Отношение контраста двух непрозрачных цветов по WCAG."""
    bright, dim = sorted(
        (_relative_luminance(one), _relative_luminance(two)), reverse=True
    )
    return (bright + 0.05) / (dim + 0.05)


class TestWeightComesFromThePack:
    def test_font_weight_is_not_written_by_hand(self):
        """Начертание — тоже оформление.

        Пока полужирный писался именем Qt, набор не мог сделать интерфейс
        ни легче, ни тяжелее: лёгкая тема оставалась с жирными
        заголовками, а брутальная — с обычными.
        """
        offenders: list[str] = []
        for path in sorted(qml_root().rglob("*.qml")):
            if path.parent.name == "themes":
                continue
            for line_number, line in enumerate(
                path.read_text(encoding="utf-8").split("\n"), start=1
            ):
                if "font.weight" in line and "Theme." not in line:
                    offenders.append(f"{path.name}:{line_number} — {line.strip()}")

        assert not offenders, "начертание задано мимо набора: " + "; ".join(offenders)


class TestExamplesWork:
    """Примеры в поставке — рабочие наборы, а не картинки в инструкции.

    Художник открывает их, выбирает в приложении и правит на месте.
    Пример, переставший грузиться после правки модели набора, приведёт
    ровно к тому, чего мы обещали избежать: к вопросу «а почему у меня не
    работает».

    Что примеры не ломают разметку, проверяется живьём:
    ``python -m checks.pages --pack брутализм``.
    """

    @staticmethod
    def examples() -> list[Path]:
        from mediadl.config import theme as theme_module

        root = (
            theme_module.paths.resources_root() / "themes" / theme_module.EXAMPLES_DIR
        )
        return sorted(folder for folder in root.iterdir() if folder.is_dir())

    @staticmethod
    def merged(folder: Path):
        import json

        from mediadl.config.theme import ThemePack, _merge, builtin_dir

        builtin = json.loads((builtin_dir() / "theme.json").read_text(encoding="utf-8"))
        raw = json.loads((folder / "theme.json").read_text(encoding="utf-8"))
        return ThemePack.model_validate(_merge(builtin, raw))

    def test_examples_are_shipped(self):
        assert len(self.examples()) >= 3, "примеров стало меньше трёх"

    def test_every_example_loads_completely(self):
        for folder in self.examples():
            pack = self.merged(folder)
            assert pack.name == folder.name
            assert pack.title and pack.description

    def test_every_example_is_readable(self):
        """То же требование, что и к встроенному: контраст не ниже 4,5:1."""
        failures: list[str] = []
        for folder in self.examples():
            pack = self.merged(folder)
            for side_name in ("dark", "light"):
                side = getattr(pack.colors, side_name)
                for background in (side.background, side.surface):
                    ratio = contrast(side.text, background)
                    if ratio < 4.5:
                        failures.append(
                            f"{folder.name}/{side_name}: {side.text} на "
                            f"{background} — {ratio:.1f}"
                        )

        assert not failures, "в примере не читается текст: " + "; ".join(failures)

    def test_examples_differ_from_the_builtin(self):
        """Пример, повторяющий встроенный набор, ничему не учит."""
        from mediadl.config.theme import load_pack

        builtin = load_pack()
        for folder in self.examples():
            assert self.merged(folder).colors.accent != builtin.colors.accent, folder.name
