"""Пересобрать встроенный шрифт значков из полного Material Symbols Outlined.

Во встроенном наборе оформления лежит не весь шрифт (около 10 МБ), а только
значки, которые называет ``theme.json``. Добавили значок в ``Icons.qml`` и
``theme.json`` — пересоберите шрифт этим скриптом, иначе вместо значка на
экране будет квадратик (проверяет ``test_theme_pack.py``).

Кодовые точки — из Material Symbols, а не из старого Material Icons: у
одних и тех же имён они разные (``group``: U+EA21 против U+E7EF). Справка —
файл ``.codepoints`` рядом со шрифтом в репозитории google/material-design-icons.

Нужен fontTools (только машине разработчика, в сборку не попадает)::

    .venv\\Scripts\\python.exe -m pip install fonttools
    .venv\\Scripts\\python.exe scripts\\build_icon_font.py ^
        "путь\\MaterialSymbolsOutlined[FILL,GRAD,opsz,wght].ttf"

Шрифт остаётся переменным: оси толщины и заливки сохраняются.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
THEME = ROOT / "src" / "mediadl" / "resources" / "themes" / "default" / "theme.json"
TARGET = THEME.parent / "fonts" / "material-symbols-outlined.ttf"


def theme_codepoints(theme: Path = THEME) -> dict[str, int]:
    """Имя значка → кодовая точка, как их называет встроенный набор."""
    glyphs = json.loads(theme.read_text(encoding="utf-8"))["icons"]["glyphs"]
    return {name: ord(value) for name, value in glyphs.items() if len(value) == 1}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("source", type=Path, help="полный MaterialSymbolsOutlined[...].ttf")
    parser.add_argument("--output", type=Path, default=TARGET)
    arguments = parser.parse_args(argv)

    from fontTools import subset
    from fontTools.ttLib import TTFont

    wanted = theme_codepoints()
    source_map = TTFont(arguments.source).getBestCmap()
    missing = sorted(name for name, code in wanted.items() if code not in source_map)
    if missing:
        print("В полном шрифте нет значков: " + ", ".join(missing), file=sys.stderr)
        return 1

    options = subset.Options()
    options.layout_features = []      # имена-лигатуры не нужны: значки по кодовой точке
    options.name_IDs = ["*"]          # оставить название и лицензию шрифта
    options.notdef_outline = True
    font = TTFont(arguments.source)
    subsetter = subset.Subsetter(options)
    subsetter.populate(unicodes=sorted(set(wanted.values())))
    subsetter.subset(font)
    arguments.output.parent.mkdir(parents=True, exist_ok=True)
    font.save(arguments.output)

    built = TTFont(arguments.output).getBestCmap()
    absent = sorted(name for name, code in wanted.items() if code not in built)
    if absent:
        print("После сборки нет значков: " + ", ".join(absent), file=sys.stderr)
        return 1
    print(f"Шрифт значков: {len(wanted)} значков, {arguments.output.stat().st_size} байт")
    return 0


if __name__ == "__main__":
    sys.exit(main())
