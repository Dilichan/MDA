"""Окно видео комнаты в Gaming Mode: место и размер выбирает человек, панели Steam их не ломают.

Отзыв владельца 15.10.2026, Steam Deck, Gaming Mode. Видео комнаты идёт
поверх игры в окне BrowserView. Человек нажимает «…», справа открывается
меню быстрого доступа Steam (QAM), и видео «уезжает вниз». Прежде ширина
картинки была 42 % *свободной* ширины, а картинка прижималась к нижнему
правому углу: открытая QAM сужала свободную область, картинка уменьшалась,
и её верх опускался. Выбрать место и размер окна в плагине было нельзя.

Где правка: `linux/decky/src/geometry.ts` (`roomWindowBounds`, раскладка
`Layout`, `cleanLayout`, `nextPosition`), `roomWindow.tsx` (раскладка в
состоянии окна и в `localStorage`), `index.tsx` (кнопка места и ползунок
размера в комнате).

Исполняется настоящий TypeScript: исходник транспилируется компилятором
`linux/decky/node_modules/typescript` (каталог задаёт `MDA_TYPESCRIPT_ROOT`,
как в соседних проверках Decky) и выполняется в Node VM. Подменены только
Steam (главное окно, BrowserView, деревья навигации панелей), React и
`localStorage` — по договору Web Storage.

Экран — 854×534: главное окно Steam на Deck при масштабе интерфейса 1,5.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest

from tests.unit.decky_frontend_test_sources import (
    decky_frontend_sources,  # noqa: F401
    typescript_package,
)

ROOT = Path(__file__).resolve().parents[2]
DECKY = ROOT / "linux" / "decky" / "src"
NODE = shutil.which("node")
TYPESCRIPT_ROOT = Path(os.environ.get("MDA_TYPESCRIPT_ROOT", ROOT))
TYPESCRIPT = typescript_package(TYPESCRIPT_ROOT)


@pytest.fixture(scope="module", autouse=True)
def exact_frontend(request):
    global DECKY
    previous = DECKY
    DECKY = request.getfixturevalue("decky_frontend_sources")
    try:
        yield
    finally:
        DECKY = previous

pytestmark = pytest.mark.skipif(
    NODE is None or not TYPESCRIPT.exists(),
    reason="нужны Node.js и TypeScript, чтобы выполнить код плагина Decky",
)

# Предохранитель на запуск node: сам прогон — доли секунды.
NODE_FUSE_SECONDS = 60

SCREEN = {"x": 0, "y": 0, "width": 854, "height": 534}
MARGIN = 20
QAM_WIDTH = 300
NAV_WIDTH = 300
# Панели стоят у своих краёв, как их описывает roomWindow.readObstacles.
QAM = {"x": 854 - QAM_WIDTH, "y": 0, "width": QAM_WIDTH, "height": 534}
NAV = {"x": 0, "y": 0, "width": NAV_WIDTH, "height": 534}
# Экранная клавиатура Deck — нижние 45 % экрана.
KEYBOARD = {"x": 0, "y": 294, "width": 854, "height": 240}

POSITIONS = (
    "bottom-right", "bottom-left", "top-left", "top-right",
)
DEFAULT_LAYOUT = {"position": "bottom-right", "size": 0.42}
MIN_SIZE, MAX_SIZE = 0.3, 0.6
# Картинка 16:9 шириной в долю ширины ЭКРАНА 854 (Math.round, как в JS).
PICTURE = {0.3: (256, 144), 0.42: (359, 202), 0.6: (512, 288)}
# Прежнее окно по умолчанию без панелей: 42 % ширины, нижний правый угол,
# поля по 20 px. Расчёт старого roomWindowBounds.
PREVIOUS_DEFAULT = {"x": 475, "y": 312, "width": 359, "height": 202}


def _panels(*, nav=None, qam=None, keyboard=None) -> dict[str, Any]:
    return {"nav": nav, "qam": qam, "keyboard": keyboard}


NO_PANELS = _panels()


def _js(value: Any) -> str:
    """Значение Python как литерал JavaScript."""
    return json.dumps(value, ensure_ascii=False)


def _bounds(panels: dict[str, Any], layout: dict[str, Any] | None = None,
            screen: dict[str, int] = SCREEN, fullscreen: bool = False) -> str:
    arguments = [_js(screen), _js(panels), _js(fullscreen)]
    if layout is not None:
        arguments.append(_js(layout))
    return f"roomWindowBounds({', '.join(arguments)})"


def _inner(panels: dict[str, Any], screen: dict[str, int] = SCREEN) -> dict[str, int]:
    """Свободная от панелей часть экрана минус поля — независимый расчёт проверки."""
    left = panels["nav"]["x"] + panels["nav"]["width"] if panels["nav"] else screen["x"]
    right = panels["qam"]["x"] if panels["qam"] else screen["x"] + screen["width"]
    bottom = panels["keyboard"]["y"] if panels["keyboard"] else screen["y"] + screen["height"]
    return {
        "x": left + MARGIN, "y": screen["y"] + MARGIN,
        "width": right - left - 2 * MARGIN, "height": bottom - screen["y"] - 2 * MARGIN,
    }


def _inside(rect: dict[str, int], area: dict[str, int]) -> bool:
    return (
        rect["x"] >= area["x"] and rect["y"] >= area["y"]
        and rect["x"] + rect["width"] <= area["x"] + area["width"]
        and rect["y"] + rect["height"] <= area["y"] + area["height"]
    )


def _assert_placed(rect: dict[str, int], position: str, inner: dict[str, int], where: str) -> None:
    """Картинка внутри свободной области с полями, у края выбранного места, иначе посередине."""
    assert _inside(rect, inner), f"{where} — вне свободной области с полями {inner}"
    right, bottom = rect["x"] + rect["width"], rect["y"] + rect["height"]
    center_x, center_y = rect["x"] + rect["width"] / 2, rect["y"] + rect["height"] / 2
    if position.endswith("left"):
        assert rect["x"] == inner["x"], f"{where} — не у левого края"
    elif position.endswith("right"):
        assert right == inner["x"] + inner["width"], f"{where} — не у правого края"
    else:
        assert abs(center_x - (inner["x"] + inner["width"] / 2)) <= 1, (
            f"{where} — не посередине по горизонтали"
        )
    if position.startswith("top"):
        assert rect["y"] == inner["y"], f"{where} — не у верхнего края"
    elif position.startswith("bottom"):
        assert bottom == inner["y"] + inner["height"], f"{where} — не у нижнего края"
    else:
        assert abs(center_y - (inner["y"] + inner["height"] / 2)) <= 1, (
            f"{where} — не посередине по вертикали"
        )


def _node(harness: str, *arguments: str, stdin: str = "") -> Any:
    # The VM reports the exact files it was given, including immutable TEMP
    # origins on a reverse check; compiler/tooling stays outside that archive.
    wrapper = r"""
const __fs = require('node:fs'), __crypto = require('node:crypto');
const __write = process.stdout.write.bind(process.stdout);
process.stdout.write = value => __write(JSON.stringify({result: JSON.parse(value),
  origins: process.argv.slice(2).map(file => ({path: __fs.realpathSync(file),
    sha256: __crypto.createHash('sha256').update(__fs.readFileSync(file)).digest('hex')}))}));
"""
    done = subprocess.run(
        [NODE or "node", "-e", wrapper + harness, *arguments], input=stdin, capture_output=True,
        text=True, encoding="utf-8", errors="replace", timeout=NODE_FUSE_SECONDS, check=False,
    )
    assert done.returncode == 0, f"код плагина не выполнился в node: {done.stderr[-3000:]}"
    report = json.loads(done.stdout)
    assert report["origins"] == [
        {"path": str(Path(file).resolve()), "sha256": hashlib.sha256(Path(file).read_bytes()).hexdigest()}
        for file in arguments[1:]
    ]
    return report["result"]


# ---------------------------------------------------------------- geometry.ts

_GEOMETRY_HARNESS = r"""
const fs = require('node:fs');
const vm = require('node:vm');
const ts = require(process.argv[1]);
const module = { exports: {} };
vm.runInNewContext(ts.transpileModule(fs.readFileSync(process.argv[2], 'utf8'), {
  compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2020 },
}).outputText, { module, exports: module.exports });
// Каждое выражение видит экспорт модуля под его собственными именами.
const names = Object.keys(module.exports);
const values = names.map(name => module.exports[name]);
const results = JSON.parse(fs.readFileSync(0, 'utf8')).map(expression => {
  try {
    const value = new Function(...names, `return (${expression});`)(...values);
    return { value: value === undefined ? null : value };
  } catch (error) {
    return { error: String(error) };
  }
});
process.stdout.write(JSON.stringify(results));
"""


def _evaluate(*expressions: str) -> list[Any]:
    """Значения выражений над экспортом настоящего `geometry.ts`."""
    results = _node(
        _GEOMETRY_HARNESS, str(TYPESCRIPT), str(DECKY / "geometry.ts"),
        stdin=json.dumps(list(expressions), ensure_ascii=False),
    )
    for expression, result in zip(expressions, results, strict=True):
        assert "error" not in result, f"{expression}: {result['error']}"
    return [result["value"] for result in results]


def test_quick_access_menu_moves_picture_aside_without_shrinking_or_lowering_it():
    """Ключевое требование: открытая QAM сдвигает картинку влево, не уменьшая и не опуская её.

    Человек смотрит видео комнаты поверх игры и нажимает «…». Прежде
    картинка 359×202 сжималась до 240×135, а её верх опускался с 312 до
    379 px — видео «уезжало вниз». Теперь размер и высота над нижним краем
    прежние, картинка только отходит от панели и под неё не заходит.
    """
    closed, opened = _evaluate(_bounds(NO_PANELS), _bounds(_panels(qam=QAM)))

    assert (opened["width"], opened["height"]) == (closed["width"], closed["height"]), (
        f"с открытой QAM картинка {opened['width']}×{opened['height']} вместо "
        f"{closed['width']}×{closed['height']}: панель уменьшает видео"
    )
    assert opened["y"] == closed["y"], (
        f"с открытой QAM верх картинки на {opened['y']} px вместо {closed['y']}: "
        "видео уезжает вниз"
    )
    assert opened["x"] + opened["width"] <= QAM["x"] - MARGIN, (
        f"правый край картинки {opened['x'] + opened['width']} заходит под QAM "
        f"(её левый край {QAM['x']}, поле {MARGIN})"
    )
    assert opened["x"] < closed["x"], "картинка не отошла от открытой QAM"
    assert _inside(opened, _inner(_panels(qam=QAM))), f"картинка вне свободной области: {opened}"


@pytest.mark.parametrize(
    "panels", [NO_PANELS, _panels(qam=QAM)], ids=["без панелей", "открыта QAM"],
)
def test_every_position_puts_picture_at_its_edge_inside_the_free_area(panels):
    """Ключевое требование: четыре угла — внутри свободной области.

    Человек кнопкой «Окно: …» выбирает место. Картинка стоит у выбранного
    угла или стороны свободной области с полями по 20 px, по другой оси —
    посередине. Размер — выбранная доля ширины экрана и от места не зависит;
    пока картинка помещается, его не меняет и открытая QAM.
    """
    cases = [(position, size) for position in POSITIONS for size in PICTURE]
    known, *rects = _evaluate(
        "POSITIONS",
        *(_bounds(panels, {"position": position, "size": size}) for position, size in cases),
    )
    inner = _inner(panels)

    assert sorted(known) == sorted(POSITIONS), f"модуль знает места {known}"
    for (position, size), rect in zip(cases, rects, strict=True):
        where = f"место {position}, размер {size}: {rect}"
        assert (rect["width"], rect["height"]) == PICTURE[size], (
            f"{where} — ожидалась картинка {PICTURE[size][0]}×{PICTURE[size][1]}"
        )
        _assert_placed(rect, position, inner, where)
    for size in PICTURE:
        places = {
            tuple(rect.values())
            for (_position, chosen), rect in zip(cases, rects, strict=True) if chosen == size
        }
        assert len(places) == len(POSITIONS), f"размер {size}: места совпадают"


@pytest.mark.parametrize(
    ("panels", "size"),
    [
        (_panels(nav=NAV, qam=QAM), 0.42),
        (_panels(keyboard=KEYBOARD), 0.6),
        (_panels(nav=NAV, qam=QAM, keyboard=KEYBOARD), 0.6),
    ],
    ids=["QAM и главное меню", "клавиатура и крупное окно", "все панели"],
)
def test_picture_shrinks_keeping_16_9_when_free_area_is_smaller(panels, size):
    """Ключевое требование: если свободная область меньше картинки, картинка уменьшается и видна целиком.

    Открыты QAM справа и главное меню слева (или экранная клавиатура под
    крупным окном): свободной области с полями не хватает выбранному
    размеру. Картинка сохраняет 16:9, занимает всю ширину или высоту, что
    кончилась раньше, и ни в каком месте не заходит под панели.
    """
    inner = _inner(panels)
    wanted_width, wanted_height = PICTURE[size]
    assert wanted_width > inner["width"] or wanted_height > inner["height"], (
        "условие сценария: картинка должна не помещаться"
    )
    rects = _evaluate(*(
        _bounds(panels, {"position": position, "size": size}) for position in POSITIONS
    ))

    for position, rect in zip(POSITIONS, rects, strict=True):
        where = f"место {position}: {rect}, свободно с полями {inner}"
        assert rect["width"] > 0 and rect["height"] > 0, f"{where} — картинка пропала"
        assert _inside(rect, inner), f"{where} — картинка видна не целиком"
        assert abs(rect["width"] / rect["height"] - 16 / 9) < 0.01, f"{where} — не 16:9"
        assert rect["width"] == inner["width"] or rect["height"] == inner["height"], (
            f"{where} — картинка уменьшена сильнее, чем нужно"
        )


def test_clean_layout_turns_any_stored_value_into_an_allowed_layout():
    """Ключевое требование: сохранённая раскладка любого вида даёт допустимое место и размер.

    Значение приходит из `localStorage` — после старой версии, ручной
    правки или сбоя там может быть что угодно. Неизвестное место — нижний
    правый угол, нечисловой размер — 0,42, размер за пределами — в пределах
    0,3–0,6 (какой именно, не важно). Годная часть значения сохраняется.
    """
    corner, share = DEFAULT_LAYOUT["position"], DEFAULT_LAYOUT["size"]
    # Значение в хранилище → поля, которые однозначно известны.
    garbage = {
        "null": DEFAULT_LAYOUT, "undefined": DEFAULT_LAYOUT, '"строка"': DEFAULT_LAYOUT,
        "42": DEFAULT_LAYOUT, "[]": DEFAULT_LAYOUT, "{}": DEFAULT_LAYOUT,
        '{position: "__proto__"}': DEFAULT_LAYOUT,
        '{position: "middle", size: 0.5}': {"position": corner, "size": 0.5},
        '{position: 5, size: 0.45}': {"position": corner, "size": 0.45},
        '{position: "toString", size: 0.4}': {"position": corner, "size": 0.4},
        '{position: "top-left", size: NaN}': {"position": "top-left", "size": share},
        '{position: "top-left", size: "0.5"}': {"position": "top-left", "size": share},
        'JSON.parse(\'{"position": "left", "size": null}\')': {"position": "bottom-left", "size": share},
        '{position: "top", size: Infinity}': {"position": "top-right"},
        '{position: "bottom", size: 10}': {"position": "bottom-right"},
        '{position: "bottom", size: -1}': {"position": "bottom-right"},
    }
    valid = [{"position": position, "size": size} for position in POSITIONS for size in PICTURE]
    results = _evaluate(
        *(f"cleanLayout({value})" for value in garbage),
        *(f"cleanLayout({_js(layout)})" for layout in valid),
    )

    for (value, known), layout in zip(garbage.items(), results[:len(garbage)], strict=True):
        where = f"cleanLayout({value}) = {layout}"
        assert layout["position"] in POSITIONS, f"{where} — недопустимое место"
        assert isinstance(layout["size"], int | float), f"{where} — размер не число"
        assert MIN_SIZE <= layout["size"] <= MAX_SIZE, f"{where} — размер вне 0,3–0,6"
        for field, wanted in known.items():
            assert layout[field] == wanted, f"{where} — ожидалось {field}={wanted}"
    assert results[len(garbage):] == valid, "допустимая раскладка изменилась при проверке"


@pytest.mark.parametrize("stored, corner", [
    ("bottom-right", "bottom-right"), ("bottom-left", "bottom-left"),
    ("top-left", "top-left"), ("top-right", "top-right"),
    ("top", "top-right"), ("bottom", "bottom-right"),
    ("left", "bottom-left"), ("right", "bottom-right"),
])
def test_eight_stored_positions_migrate_to_four_without_losing_size(stored, corner):
    assert _evaluate(f"cleanLayout({_js({'position': stored, 'size': 0.55})})") == [
        {"position": corner, "size": 0.55},
    ]


def test_place_button_order_visits_all_four_corners_and_returns():
    """Ключевое требование: кнопка места по кругу проходит четыре угла и возвращается.

    Выпадающего списка нет — окно видео рисуется поверх меню Steam и
    закрыло бы его. Значит, любое место достижимо нажатиями одной кнопки.
    """
    walk, steps = _evaluate(
        '(() => { const seen = []; let place = "bottom-right";'
        " for (let i = 0; i < 4; i++) { place = nextPosition(place); seen.push(place); }"
        " return seen; })()",
        f"{_js(list(POSITIONS))}.map(place => nextPosition(place))",
    )

    assert walk == [*POSITIONS[1:], POSITIONS[0]], f"за четыре нажатия пройдены места {walk}"
    assert walk[-1] == "bottom-right", f"четвёртое нажатие привело в {walk[-1]}, а не в начало"
    assert all(after in POSITIONS and after != before
               for before, after in zip(POSITIONS, steps, strict=True)), (
        f"нажатие не меняет место или ведёт в неизвестное: "
        f"{dict(zip(POSITIONS, steps, strict=True))}"
    )


def test_unknown_layout_never_puts_picture_outside_the_free_area():
    """Ключевое требование: даже с мусорной раскладкой окно видео стоит в свободной области."""
    panels = _panels(qam=QAM)
    rects = _evaluate(
        _bounds(panels, {"position": "nowhere", "size": 99}),
        f"roomWindowBounds({_js(SCREEN)}, {_js(panels)}, false, {{size: NaN}})",
    )
    for rect in rects:
        assert _inside(rect, _inner(panels)), f"окно вне свободной области: {rect}"
        assert rect["width"] > 0 and rect["height"] > 0, f"окно пропало: {rect}"


@pytest.mark.parametrize(
    ("screen", "expected"),
    [
        (SCREEN, PREVIOUS_DEFAULT),
        ({"x": 0, "y": 0, "width": 1280, "height": 800},
         {"x": 722, "y": 477, "width": 538, "height": 303}),
    ],
    ids=["Deck 854×534", "внешний экран 1280×800"],
)
def test_default_layout_without_panels_keeps_the_previous_window(screen, expected):
    """Ключевое требование: без панелей окно по умолчанию стоит там же и того же размера, что прежде.

    Человек, который ничего не выбирал, после обновления видит окно на
    старом месте: 42 % ширины, нижний правый угол, поля 20 px.
    """
    implicit, explicit = _evaluate(
        _bounds(NO_PANELS, screen=screen),
        _bounds(NO_PANELS, DEFAULT_LAYOUT, screen=screen),
    )

    assert implicit == expected, f"окно по умолчанию {implicit}, прежде было {expected}"
    assert explicit == expected, f"раскладка по умолчанию даёт {explicit}, прежде {expected}"


# ---------------------------------------------------------------- roomWindow.tsx и index.tsx

_ROOM_HARNESS = r"""
const fs = require('node:fs');
const vm = require('node:vm');
const [tsPath, geometryPath, roomPath, indexPath] = process.argv.slice(1);
const ts = require(tsPath);
const compile = file => ts.transpileModule(fs.readFileSync(file, 'utf8'), { compilerOptions: {
  module: ts.ModuleKind.CommonJS, jsx: ts.JsxEmit.ReactJSX, target: ts.ScriptTarget.ES2020,
}}).outputText;

function load(code, globals, modules) {
  const module = { exports: {} };
  vm.runInNewContext(code, { ...globals, module, exports: module.exports, console,
    require(name) {
      if (Object.prototype.hasOwnProperty.call(modules, name)) return modules[name];
      throw Error('unexpected module ' + name);
    },
  });
  return module.exports;
}

const geometry = load(compile(geometryPath), {}, {});
const roomCode = compile(roomPath);
const panelCode = compile(indexPath) + '\nmodule.exports.__Content = Content;';
const URL = 'http://127.0.0.1/room/layout';

// localStorage по договору Web Storage: хранит строки, на отсутствующий ключ
// отвечает null. Объект без JSON превращается в "[object Object]", как в Steam.
function webStorage(entries = {}) {
  const items = new Map(Object.entries(entries));
  return {
    items,
    get length() { return items.size; },
    key(index) { return [...items.keys()][index] ?? null; },
    getItem(key) { key = String(key); return items.has(key) ? items.get(key) : null; },
    setItem(key, value) { items.set(String(key), String(value)); },
    removeItem(key) { items.delete(String(key)); },
    clear() { items.clear(); },
  };
}

// Новый экземпляр модуля окна — то же, что перезапуск плагина или Steam:
// память модуля пропадает, остаётся только localStorage. `storage` —
// описание свойства window.localStorage; null — свойства нет вовсе.
function roomInstance(storage) {
  const view = {
    bounds: [], LoadURL() {}, SetVisible() {}, Destroy() {},
    SetBounds(...rect) { view.bounds.push(rect); },
  };
  // Открытые панели Steam: id дерева навигации → ширина его окна.
  const panels = new Map();
  const tree = (id, width) => ({ id, m_Root: { m_element: { ownerDocument: { defaultView: {
    outerWidth: width, outerHeight: 0, document: { hidden: false },
  } } } } });
  const window = {
    Router: { WindowStore: { GamepadUIMainWindowInstance: {
      BrowserWindow: { innerWidth: 854, innerHeight: 534 },
      CreateBrowserView: () => view,
    } } },
    setInterval() { return 1; }, clearInterval() {},
  };
  if (storage) Object.defineProperty(window, 'localStorage', storage);
  const slots = [], effects = [];
  let index = 0, stateless = false;
  const react = {
    useState(initial) {
      const value = () => typeof initial === 'function' ? initial() : initial;
      if (stateless) return [value(), () => {}];
      const slot = index++;
      if (!(slot in slots)) slots[slot] = value();
      return [slots[slot], next => {
        slots[slot] = typeof next === 'function' ? next(slots[slot]) : next;
      }];
    },
    useRef(initial) {
      const slot = index++;
      if (!(slot in slots)) slots[slot] = { current: initial };
      return slots[slot];
    },
    useEffect(effect) { if (!stateless) effects.push(effect); },
  };
  const exports = load(roomCode, { window }, {
    '@decky/ui': {
      findModuleChild: () => undefined,
      getGamepadNavigationTrees: () => [...panels].map(([id, width]) => tree(id, width)),
    },
    react, 'react/jsx-runtime': { jsx: () => null, jsxs: () => null }, './geometry': geometry,
  });
  // Отрисовка без своих ячеек: компонент, подписанный на окно, видит текущее состояние.
  const fresh = draw => { stateless = true; try { return draw(); } finally { stateless = false; } };
  return {
    exports, view, panels, fresh,
    state: () => fresh(() => exports.useRoomWindowState()),
    // Глобальный хост: несколько отрисовок подряд со всеми эффектами.
    render() {
      for (let pass = 0; pass < 3; pass++) {
        index = 0; effects.length = 0;
        exports.RoomWindowHost({ room: { playerUrl: URL, visible: true } });
        effects.forEach(effect => effect());
      }
      return view.bounds.at(-1) ?? null;
    },
  };
}

const out = {};
function step(name, action) {
  try { out[name] = action() ?? null; }
  catch (error) { out[name] = { error: String(error) }; }
}

// Окно поверх игры: открывается и закрывается QAM, меняется раскладка.
const host = roomInstance({ value: webStorage() });
step('hostDefault', () => { host.exports.setRoomWindow(URL, true, false); return host.render(); });
step('hostQam', () => { host.panels.set('QuickAccess-NA', 300); return host.render(); });
step('hostQamClosed', () => { host.panels.delete('QuickAccess-NA'); return host.render(); });
step('hostTopLeft', () => {
  host.exports.setRoomLayout({ position: 'top-left', size: 0.5 });
  return host.render();
});
step('hostTopLeftQam', () => { host.panels.set('QuickAccess-NA', 300); return host.render(); });
step('hostFullscreen', () => { host.exports.setRoomFullScreen(true); return host.render(); });
step('hostWindowAgain', () => { host.exports.setRoomFullScreen(false); return host.render(); });

// Выбор переживает перезапуск плагина.
const shared = webStorage();
const first = roomInstance({ value: shared });
step('initial', () => first.state().layout);
step('chosen', () => {
  first.exports.setRoomLayout({ position: 'top-left', size: 0.5 });
  return first.state().layout;
});
step('stored', () => Object.fromEntries(shared.items));
step('reloaded', () => roomInstance({ value: shared }).state().layout);
step('keptAfterClose', () => {
  first.exports.setRoomWindow(URL, true, false);
  first.exports.closeRoomWindow();
  return first.state().layout;
});
step('garbageChoice', () => {
  first.exports.setRoomLayout({ position: 'nowhere', size: 5 });
  return { state: first.state().layout, stored: Object.fromEntries(shared.items) };
});

// Испорченное значение под тем ключом, который выбрал сам модуль.
const key = [...shared.items.keys()][0] ?? 'mda.roomWindow.layout';
step('corrupted', () => [
  '{not json', '"строка"', '42', '[]', 'null', '[object Object]',
  '{"position":"nowhere","size":"big"}',
].map(raw => {
  try { return { raw, layout: roomInstance({ value: webStorage({ [key]: raw }) }).state().layout ?? null }; }
  catch (error) { return { raw, error: String(error) }; }
}));
step('blockedStorage', () => {
  const blocked = roomInstance({ get() { throw new Error('SecurityError: localStorage недоступен'); } });
  const before = blocked.state().layout;
  blocked.exports.setRoomLayout({ position: 'left', size: 0.35 });
  return { before, after: blocked.state().layout };
});
step('absentStorage', () => roomInstance(null).state().layout);
step('fullStorage', () => {
  const full = webStorage();
  full.setItem = () => { throw new Error('QuotaExceededError'); };
  const instance = roomInstance({ value: full });
  instance.exports.setRoomLayout({ position: 'right', size: 0.55 });
  return instance.state().layout;
});

// Панель MDA в меню быстрого доступа: кнопка места и ползунок размера.
step('panel', () => {
  const storage = webStorage();
  const room = roomInstance({ value: storage });
  const jsx = (type, props) => ({ type, props });
  let hook = 0;
  const panelReact = {
    useState(initial) {
      return [typeof initial === 'function' ? initial() : initial, () => {}];
    },
    useEffect() {},
  };
  const panel = load(panelCode, {}, {
    '@decky/ui': {
      ButtonItem: 'ButtonItem', PanelSection: 'PanelSection',
      PanelSectionRow: 'PanelSectionRow', SliderField: 'SliderField',
      ToggleField: 'ToggleField', TextField: 'TextField',
      staticClasses: { Title: 'title' },
    },
    '@decky/api': {
      callable: () => async () => ({}), definePlugin: fn => fn,
      routerHook: { addGlobalComponent() {}, removeGlobalComponent() {} },
    },
    react: panelReact, 'react/jsx-runtime': { jsx, jsxs: jsx, Fragment: 'Fragment' },
    'react-icons/fa': { FaUsers: 'FaUsers' }, './roomWindow': room.exports, './geometry': geometry,
    './status': { useStatus: () => ({room: {inRoom: true, playerUrl: URL,
      visible: true, canControl: true}}), refreshStatus: async () => {},
      setStatusPage() {}, stopStatus() {}, callAction: async () => true, setRoomVolume() {} },
  });
  const text = value => typeof value === 'string' ? value
    : Array.isArray(value) ? value.map(text).join('')
    : value?.props ? text(value.props.children) : '';
  const elements = (node, found = []) => {
    if (Array.isArray(node)) node.forEach(child => elements(child, found));
    else if (node?.props) { found.push(node); elements(node.props.children, found); }
    return found;
  };
  const render = () => {
    hook = 0;
    const all = elements(room.fresh(() => panel.__Content()));
    // «Окно: <место>»; не путать с «Окно поверх игры» во весь экран.
    const place = all.find(item => item.type === 'ButtonItem'
      && text(item.props.children).startsWith('Окно:'));
    const size = all.find(item => item.type === 'SliderField');
    if (!place) throw Error('в комнате нет кнопки места окна');
    if (!size) throw Error('в комнате нет ползунка размера окна');
    return { place, size };
  };
  const result = { labels: [], positions: [] };
  let view = render();
  result.windowControls = { place: view.place.props.disabled, size: view.size.props.disabled };
  // Полный круг и ещё одно нажатие: ползунок дальше меняет не место по умолчанию.
  for (let press = 0; press <= 5; press++) {
    result.labels.push(text(view.place.props.children));
    result.positions.push(room.state().layout.position);
    if (press < 5) { view.place.props.onClick(); view = render(); }
  }
  const slider = view.size.props;
  result.slider = { label: slider.label, min: slider.min, max: slider.max,
    step: slider.step, value: slider.value };
  view.size.props.onChange(55);
  result.afterSlider = room.state().layout;
  view = render();
  result.sliderValue = view.size.props.value;
  result.stored = Object.fromEntries(storage.items);
  // Тот же модуль окна, что у кнопок: выбор из панели доходит до BrowserView.
  room.exports.setRoomWindow(URL, true, false);
  result.hostBounds = room.render();
  room.exports.setRoomFullScreen(true);
  view = render();
  result.fullscreenControls = { place: view.place.props.disabled, size: view.size.props.disabled };
  return result;
});

(async () => {
  // Ответы опроса службы, начатого до смены раскладки и полного экрана,
  // приходят позже них и публикуют состояние комнаты поверх выбора.
  await new Promise(resolve => setImmediate(resolve));
  step('hostAfterPolls', () => ({ layout: host.state().layout, bounds: host.render() }));
  process.stdout.write(JSON.stringify(out));
})().catch(error => { process.stderr.write(String(error && error.stack || error)); process.exit(2); });
"""

LAYOUT_KEY = "mda.roomWindow.layout"


@pytest.fixture(scope="module")
def room() -> dict[str, Any]:
    """Наблюдения одного прогона настоящих `roomWindow.tsx` и `index.tsx` в node."""
    return _node(
        _ROOM_HARNESS, str(TYPESCRIPT), str(DECKY / "geometry.ts"),
        str(DECKY / "roomWindow.tsx"), str(DECKY / "index.tsx"),
    )


def _seen(room: dict[str, Any], name: str) -> Any:
    value = room[name]
    assert not (isinstance(value, dict) and "error" in value), f"{name}: {value['error']}"
    return value


def _rect(x: int, y: int, width: int, height: int) -> list[int]:
    """Аргументы BrowserView.SetBounds."""
    return [x, y, width, height]


def test_room_window_over_game_keeps_its_size_and_height_when_quick_access_opens(room):
    """Ключевое требование: окно BrowserView поверх игры не уменьшается и не опускается при открытии QAM.

    Тот же сценарий владельца, но через настоящий глобальный хост окна:
    Steam сообщает ширину QAM деревом навигации `QuickAccess-NA`, хост
    передаёт место в `BrowserView.SetBounds`. Закрыли QAM — окно на прежнем
    месте.
    """
    default = _rect(**PREVIOUS_DEFAULT)
    assert _seen(room, "hostDefault") == default, "окно по умолчанию стоит не на прежнем месте"
    opened = _seen(room, "hostQam")
    assert opened[2:] == default[2:], (
        f"с открытой QAM окно {opened[2]}×{opened[3]} вместо {default[2]}×{default[3]}"
    )
    assert opened[1] == default[1], (
        f"с открытой QAM верх окна на {opened[1]} px вместо {default[1]}: видео уезжает вниз"
    )
    assert opened[0] + opened[2] <= QAM["x"] - MARGIN, f"окно {opened} заходит под QAM"
    assert _seen(room, "hostQamClosed") == default, "после закрытия QAM окно не вернулось"


def test_room_window_over_game_stands_where_the_person_chose(room):
    """Ключевое требование: хост ставит BrowserView по выбранной раскладке, полноэкранный режим её не учитывает.

    Человек выбрал верхний левый угол и половину ширины экрана: окно
    427×240 у верхнего левого поля, и открытая QAM его не трогает. Во весь
    экран окно занимает свободную от QAM часть; обратно — снова выбранное.
    Ответы опроса службы, начатого раньше выбора, выбор не сбрасывают.
    """
    chosen = _rect(MARGIN, MARGIN, 427, 240)
    assert _seen(room, "hostTopLeft") == chosen, "хост не применил выбранную раскладку"
    assert _seen(room, "hostTopLeftQam") == chosen, "открытая QAM сдвинула окно в углу слева"
    assert _seen(room, "hostFullscreen") == _rect(0, 0, QAM["x"], 534), (
        "во весь экран окно не заняло свободную от QAM часть"
    )
    assert _seen(room, "hostWindowAgain") == chosen, "после выхода из полного экрана раскладка потеряна"
    after = _seen(room, "hostAfterPolls")
    assert after == {"layout": {"position": "top-left", "size": 0.5}, "bounds": chosen}, (
        f"ответы опроса службы, пришедшие после выбора, сбросили раскладку: {after}"
    )


def test_layout_choice_survives_plugin_restart_through_web_storage(room):
    """Ключевое требование: выбранные место и размер переживают перезапуск плагина и Steam.

    Decky держит `localStorage` общего JS-контекста Steam. Новый экземпляр
    модуля окна — как после перезапуска — читает выбор обратно. Закрытие
    комнаты выбор не сбрасывает, а мусорный выбор сохраняется уже
    проверенным.
    """
    assert _seen(room, "initial") == DEFAULT_LAYOUT, "без сохранённого выбора раскладка не та"
    chosen = {"position": "top-left", "size": 0.5}
    assert _seen(room, "chosen") == chosen, "выбор не дошёл до состояния окна"
    stored = _seen(room, "stored")
    assert list(stored) == [LAYOUT_KEY], f"выбор сохранён под ключами {list(stored)}"
    assert isinstance(stored[LAYOUT_KEY], str), "localStorage хранит только строки"
    assert json.loads(stored[LAYOUT_KEY]) == chosen, f"сохранено {stored[LAYOUT_KEY]!r}"
    assert _seen(room, "reloaded") == chosen, "после перезапуска плагина выбор потерян"
    assert _seen(room, "keptAfterClose") == chosen, "закрытие комнаты сбросило выбор окна"
    garbage = _seen(room, "garbageChoice")
    saved = json.loads(garbage["stored"][LAYOUT_KEY])
    for layout in (garbage["state"], saved):
        assert layout["position"] in POSITIONS, f"мусорное место принято: {layout}"
        assert MIN_SIZE <= layout["size"] <= MAX_SIZE, f"мусорный размер принят: {layout}"


def test_broken_or_unavailable_storage_gives_the_default_layout(room):
    """Ключевое требование: испорченное или недоступное хранилище не роняет плагин.

    Испорченная запись — раскладка по умолчанию. Хранилище запрещено или
    переполнено — плагин загружается, а выбор действует до перезапуска Steam.
    """
    for case in _seen(room, "corrupted"):
        assert "error" not in case, f"запись {case['raw']!r} уронила модуль окна: {case['error']}"
        assert case["layout"] == DEFAULT_LAYOUT, (
            f"запись {case['raw']!r} дала раскладку {case['layout']}"
        )
    blocked = _seen(room, "blockedStorage")
    assert blocked["before"] == DEFAULT_LAYOUT, f"без хранилища раскладка {blocked['before']}"
    assert blocked["after"] == {"position": "bottom-left", "size": 0.35}, (
        f"без хранилища выбор не действует: {blocked['after']}"
    )
    assert _seen(room, "absentStorage") == DEFAULT_LAYOUT, "без localStorage раскладка не та"
    assert _seen(room, "fullStorage") == {"position": "bottom-right", "size": 0.55}, (
        "переполненное хранилище отменило выбор"
    )


def test_panel_place_button_and_size_slider_change_the_room_window(room):
    """Ключевое требование: в комнате кнопка «Окно: …» перебирает места, ползунок «Размер окна» меняет размер.

    Человек в меню быстрого доступа нажимает кнопку места четыре раза —
    надпись и место меняются каждый раз и возвращаются к началу; ещё одно
    нажатие — снова второе место. Ползунок от 0,3 до 0,6 с шагом 0,05 задаёт
    долю ширины экрана и не трогает выбранное место; выбор доходит до
    хранилища и до окна BrowserView. Во весь экран оба элемента выключены.
    """
    panel = _seen(room, "panel")
    assert panel["windowControls"] == {"place": False, "size": False}, (
        f"в окне поверх игры элементы выключены: {panel['windowControls']}"
    )
    positions, labels = panel["positions"], panel["labels"]
    assert positions[0] == DEFAULT_LAYOUT["position"], f"начальное место {positions[0]}"
    assert positions[:4] == list(POSITIONS), f"кнопка прошла места {positions}"
    assert positions[4:] == positions[:2], f"после полного круга места {positions[4:]}"
    assert len(set(labels[:4])) == 4 and labels[4:] == labels[:2], (
        f"надпись кнопки не следует за местом: {labels}"
    )
    slider = panel["slider"]
    assert slider == {"label": "Размер окна", "min": MIN_SIZE * 100, "max": MAX_SIZE * 100, "step": 1,
                      "value": DEFAULT_LAYOUT["size"] * 100}, f"ползунок {slider}"
    chosen = {"position": positions[5], "size": 0.55}
    assert panel["afterSlider"] == chosen, f"ползунок дал раскладку {panel['afterSlider']}"
    assert panel["sliderValue"] == 55, "ползунок не показывает выбранный размер в процентах"
    assert json.loads(panel["stored"][LAYOUT_KEY]) == chosen, "выбор из панели не сохранён"
    # 0,55 ширины экрана 854 — картинка 470×264 на выбранном месте.
    left, top, width, height = panel["hostBounds"]
    window = {"x": left, "y": top, "width": width, "height": height}
    where = f"окно BrowserView после выбора {chosen}: {window}"
    assert (width, height) == (470, 264), f"{where} — размер из панели не дошёл до окна"
    _assert_placed(window, chosen["position"], _inner(NO_PANELS), where)
    assert panel["fullscreenControls"] == {"place": True, "size": True}, (
        f"во весь экран элементы раскладки включены: {panel['fullscreenControls']}"
    )
