"""Наборы оформления: палитра, типографика, метрики и иконки.

Весь внешний вид приложения описан данными, а не кодом. Встроенный набор
лежит в ``resources/themes/default``, наборы пользователя — в каталоге
данных (``themes/<имя>``). Художнику и дизайнеру достаточно положить папку
рядом: пересборка приложения не нужна.

Набор может быть неполным. Он накладывается поверх встроенного, поэтому
файл из трёх строк — «поменять акцент и радиусы» — работает наравне с
полным. Это же спасает при обновлении приложения: набор, сделанный до
появления нового значения, не ломается, а получает встроенное.

Ошибка в наборе не должна оставлять пользователя без интерфейса. Любой
сбой разбора — это запись в журнал и встроенный набор на экране.
"""

from __future__ import annotations

import json
import logging
import re
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field, field_validator

from mediadl.utils import paths

log = logging.getLogger(__name__)

# Имя встроенного набора. Оно же — запасной вариант при любой ошибке.
BUILTIN_NAME = "default"

# Цвет в том виде, в каком его понимает Qt: #RGB, #RRGGBB, #AARRGGBB.
_COLOR = re.compile(r"^#(?:[0-9a-fA-F]{3}|[0-9a-fA-F]{6}|[0-9a-fA-F]{8})$")

# Расширения растровых и векторных файлов, которые Qt покажет без плагинов.
IMAGE_SUFFIXES = (".svg", ".png", ".jpg", ".jpeg", ".webp")
FONT_SUFFIXES = (".ttf", ".otf")


def _check_color(value: str) -> str:
    if not _COLOR.match(value):
        raise ValueError(f"цвет должен быть вида #RRGGBB, а не «{value}»")
    return value


class Surfaces(BaseModel):
    """Цвета одной стороны темы — светлой или тёмной."""

    background: str
    surface: str
    surfaceAlt: str
    surfaceHover: str
    elevated: str
    border: str
    borderStrong: str
    text: str
    textMuted: str
    textFaint: str
    success: str
    warning: str
    danger: str
    info: str

    @field_validator("*")
    @classmethod
    def _colors(cls, value: str) -> str:
        return _check_color(value)


class AccentPreset(BaseModel):
    value: str
    label: str

    @field_validator("value")
    @classmethod
    def _color(cls, value: str) -> str:
        return _check_color(value)


class Colors(BaseModel):
    accent: str
    accentForeground: str
    accentPresets: list[AccentPreset]
    dark: Surfaces
    light: Surfaces

    @field_validator("accent", "accentForeground")
    @classmethod
    def _colors(cls, value: str) -> str:
        return _check_color(value)


class Fonts(BaseModel):
    """Семейства шрифтов по убыванию предпочтения.

    Список, а не одно имя: шрифта может не оказаться на машине
    пользователя, и тогда берётся следующий.
    """

    text: list[str]
    display: list[str]
    # Технические сведения: журнал ошибки, аргументы, пути. Ровный
    # шаг важнее красоты, но выбирать его всё равно набору.
    mono: list[str]
    files: list[str] = Field(default_factory=list)


class Icons(BaseModel):
    font: list[str]
    glyphs: dict[str, str]
    # Красить картинки иконок в цвет темы. Для одноцветных контурных — да,
    # иначе они не потемнеют в светлой теме. Для многоцветных — нет.
    recolor: bool = True


class TypeScale(BaseModel):
    tiny: int
    small: int
    body: int
    medium: int
    large: int
    title: int
    display: int
    # Начертания. Числами, а не именами Qt: переменные шрифты понимают
    # любой вес, и набор вправе сделать интерфейс легче или тяжелее.
    weightRegular: int
    weightMedium: int
    weightBold: int

    @field_validator("tiny", "small", "body", "medium", "large", "title", "display")
    @classmethod
    def _sane_size(cls, value: int) -> int:
        if not 6 <= value <= 96:
            raise ValueError(f"размер шрифта {value} вне разумных границ")
        return value

    @field_validator("weightRegular", "weightMedium", "weightBold")
    @classmethod
    def _sane_weight(cls, value: int) -> int:
        """Шкала начертаний у шрифтов идёт от 100 до 900."""
        if not 100 <= value <= 900:
            raise ValueError(f"начертание {value} вне шкалы 100–900")
        return value


class Metrics(BaseModel):
    spacingTiny: int
    spacingSmall: int
    spacing: int
    spacingLarge: int
    spacingHuge: int
    radiusSmall: int
    radius: int
    radiusLarge: int
    radiusPill: int
    controlHeight: int
    controlHeightLarge: int
    sidebarWidth: int
    sidebarCollapsed: int
    iconSize: int
    # Толщина рамок и разделителей. Волосок в точку — не единственный
    # возможный вид: набору может понадобиться жирная обводка.
    borderWidth: int

    @field_validator("*")
    @classmethod
    def _sane(cls, value: int) -> int:
        if not 0 <= value <= 4000:
            raise ValueError(f"размер {value} вне разумных границ")
        return value


class Shadow(BaseModel):
    """Тень под карточками: размытие, смещение и заметность."""

    blur: float
    offsetY: int
    opacityDark: float
    opacityLight: float


class Motion(BaseModel):
    fast: int
    normal: int
    slow: int

    @field_validator("*")
    @classmethod
    def _sane(cls, value: int) -> int:
        if not 0 <= value <= 5000:
            raise ValueError(f"длительность {value} мс вне разумных границ")
        return value


class ThemePack(BaseModel):
    """Полный набор оформления — то, что видит интерфейс."""

    name: str = BUILTIN_NAME
    title: str = "Стандартный"
    author: str = ""
    description: str = ""
    colors: Colors
    fonts: Fonts
    icons: Icons
    type: TypeScale
    metrics: Metrics
    shadow: Shadow
    motion: Motion

    # Пути к файлам набора: заполняются загрузчиком, в JSON их нет.
    images: dict[str, str] = Field(default_factory=dict)
    iconFiles: dict[str, str] = Field(default_factory=dict)
    fontFiles: list[str] = Field(default_factory=list)

    def tokens(self) -> dict[str, Any]:
        """Плоское представление для QML."""
        return self.model_dump()


def builtin_dir() -> Path:
    return paths.resources_root() / "themes" / BUILTIN_NAME


# Что приложение кладёт художнику в папку наборов. Инструкция — чтобы
# было с чего начать, образец — чтобы видеть все значения разом.
GUIDE_NAME = "КАК СДЕЛАТЬ СВОЙ НАБОР.md"
SAMPLE_NAME = "образец.json"
EXAMPLES_DIR = "примеры"


def publish_guide() -> None:
    """Положить в папку наборов инструкцию и образец встроенного набора.

    Кнопка «Открыть папку наборов» приводит художника в пустой каталог, и
    дальше он остаётся один на один с догадкой, что там должно лежать.
    Поэтому папка не бывает пустой: в ней всегда есть, что прочитать.

    Файлы обновляются вместе с приложением — список значений в образце
    должен совпадать с тем, что приложение сейчас читает. Всё остальное в
    папке принадлежит художнику, и мы туда не лезем.
    """
    target = paths.themes_dir()
    sources = {
        GUIDE_NAME: paths.resources_root() / "themes" / GUIDE_NAME,
        SAMPLE_NAME: builtin_dir() / "theme.json",
    }

    for name, source in sources.items():
        if not source.is_file():
            log.warning("Нет файла для папки наборов: %s", source)
            continue
        destination = target / name
        try:
            fresh = source.read_bytes()
            # Перезаписываем только изменившееся: иначе каждый запуск
            # трогает файлы, за которыми следит проводник и антивирус.
            if destination.is_file() and destination.read_bytes() == fresh:
                continue
            destination.write_bytes(fresh)
            log.info("Обновлён файл в папке наборов: %s", name)
        except OSError as exc:
            log.warning("Не удалось положить %s в папку наборов: %s", name, exc)

    _publish_examples(target)


def _publish_examples(target: Path) -> None:
    """Разложить готовые наборы-примеры, если их там ещё нет.

    Пример нужен не для чтения, а чтобы его переделать: художник выбирает
    его в приложении, видит, что получилось, и правит на месте. Поэтому
    существующий пример не трогаем — в нём уже может быть его работа.
    """
    source_root = paths.resources_root() / "themes" / EXAMPLES_DIR
    if not source_root.is_dir():
        return

    for source in sorted(source_root.iterdir()):
        manifest = source / "theme.json"
        if not manifest.is_file():
            continue
        destination = target / source.name
        if destination.exists():
            continue
        try:
            destination.mkdir(parents=True, exist_ok=True)
            (destination / "theme.json").write_bytes(manifest.read_bytes())
            log.info("Положен набор-пример: %s", source.name)
        except OSError as exc:
            log.warning("Не удалось положить пример %s: %s", source.name, exc)


# Чем может сломаться набор пользователя. `RecursionError` — не `ValueError`:
# theme.json с вложенностью в тысячи уровней ронял разбор мимо всех
# `except`, и приложение не запускалось, пока такой набор выбран.
_BROKEN_PACK = (OSError, ValueError, RecursionError)


def _merge(base: dict[str, Any], patch: dict[str, Any]) -> dict[str, Any]:
    """Наложить набор пользователя на встроенный, вглубь по словарям.

    Списки заменяются целиком: половина списка предпочитаемых шрифтов или
    половина набора акцентов — не то, что имел в виду автор.
    """
    result = dict(base)
    for key, value in patch.items():
        current = result.get(key)
        if isinstance(current, dict) and isinstance(value, dict):
            result[key] = _merge(current, value)
        else:
            result[key] = value
    return result


def _read_json(path: Path) -> dict[str, Any]:
    with path.open(encoding="utf-8") as handle:
        data = json.load(handle)
    if not isinstance(data, dict):
        raise ValueError("theme.json должен содержать объект")
    return data


def _collect_files(folder: Path, suffixes: tuple[str, ...]) -> dict[str, Path]:
    """Файлы набора по имени без расширения.

    Имя проверяется целиком: `..` и разделители путей в него не попадают,
    потому что берётся `stem` уже найденного файла, а не строка из JSON.
    """
    if not folder.is_dir():
        return {}
    found: dict[str, Path] = {}
    for entry in sorted(folder.iterdir()):
        if entry.is_file() and entry.suffix.lower() in suffixes:
            found.setdefault(entry.stem, entry)
    return found


def _as_url(path: Path) -> str:
    return path.resolve().as_uri()


def _pack_dirs() -> list[Path]:
    """Каталоги, где ищутся наборы: встроенный и пользовательские."""
    dirs = [builtin_dir()]
    try:
        user_root = paths.themes_dir()
    except OSError:
        return dirs
    dirs.extend(sorted(entry for entry in user_root.iterdir() if entry.is_dir()))
    return dirs


def _describe(folder: Path) -> dict[str, Any] | None:
    manifest = folder / "theme.json"
    if not manifest.is_file():
        return None
    try:
        data = _read_json(manifest)
    except _BROKEN_PACK as exc:
        log.warning("Набор оформления %s пропущен: %s", folder.name, exc)
        return None
    return {
        "name": folder.name,
        "title": str(data.get("title") or folder.name),
        "author": str(data.get("author") or ""),
        "description": str(data.get("description") or ""),
        "builtin": folder == builtin_dir(),
    }


def available_packs() -> list[dict[str, Any]]:
    """Наборы, готовые к применению. Встроенный всегда первый."""
    packs = []
    seen: set[str] = set()
    for folder in _pack_dirs():
        described = _describe(folder)
        if described and described["name"] not in seen:
            seen.add(described["name"])
            packs.append(described)
    return packs


def _find_pack(name: str) -> Path | None:
    for folder in _pack_dirs():
        if folder.name == name and (folder / "theme.json").is_file():
            return folder
    return None


def load_pack(name: str = BUILTIN_NAME) -> ThemePack:
    """Собрать набор: встроенный плюс, если просят, набор пользователя.

    Возвращает работающий набор всегда. Сломанный набор пользователя — это
    предупреждение в журнале и встроенное оформление, а не пустое окно.
    """
    base = _read_json(builtin_dir() / "theme.json")
    folder = builtin_dir()

    if name and name != BUILTIN_NAME:
        found = _find_pack(name)
        if found is None:
            log.warning("Набор оформления «%s» не найден, беру встроенный", name)
        else:
            try:
                base = _merge(base, _read_json(found / "theme.json"))
                folder = found
            except _BROKEN_PACK as exc:
                log.warning("Набор оформления «%s» не прочитан: %s", name, exc)

    base["name"] = folder.name
    try:
        pack = ThemePack.model_validate(base)
    except _BROKEN_PACK as exc:
        log.warning("Набор оформления «%s» не прошёл проверку: %s", folder.name, exc)
        pack = ThemePack.model_validate(_read_json(builtin_dir() / "theme.json"))
        folder = builtin_dir()

    pack.iconFiles = {
        stem: _as_url(path)
        for stem, path in _collect_files(folder / "icons", IMAGE_SUFFIXES).items()
    }
    pack.images = {
        stem: _as_url(path)
        for stem, path in _collect_files(folder / "images", IMAGE_SUFFIXES).items()
    }
    # Встроенный шрифт значков — страховка Linux, где Windows-семейств
    # Segoe Fluent Icons и Segoe MDL2 Assets нет. Он нужен и пользовательским
    # наборам: неполный набор наследует glyphs из default и не должен терять
    # все кнопки только потому, что был выбран до загрузки встроенного набора.
    font_paths = list(_collect_files(builtin_dir() / "fonts", FONT_SUFFIXES).values())
    if folder != builtin_dir():
        font_paths.extend(_collect_files(folder / "fonts", FONT_SUFFIXES).values())
    pack.fontFiles = list(dict.fromkeys(_as_url(path) for path in font_paths))
    return pack
