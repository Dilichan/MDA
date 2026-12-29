"""Linux: окно ролика, растянутое рукой, держит формат кадра.

Что видит человек. Steam Deck, Desktop Mode (KWin 6.4.3, Plasma Wayland),
окно плеера — Qt xcb под XWayland. Идёт ролик 480×360 (4:3). Человек тянет
край или угол окна, чтобы картинка стала больше. На Windows окно идёт за
рукой строго по формату кадра: каждый шаг подгоняет `WM_SIZING` через
`fit_to_aspect` (`watch/player_host.py`). На Linux `LinuxOverlayWindow` по
нажатию у края отдавал растягивание KWin (`startSystemResize`), а KWin 6
пропорций X11-окна не держит: `X11Window::constrainClientSize` проверяет
лишь min/max. Журнал Deck 15.10.2026: после ручного растягивания ролика 4:3
окна 515×380, 560×434, 778×591, 824×617 — вокруг кадра поля.

Стенд. Настоящий `PlayerHost` своим `_on_connected` создаёт настоящее
`LinuxOverlayWindow` на Qt xcb (в контейнере — Xvfb). Подменены только
libmpv (заглушка знает размер кадра `dwidth`/`dheight`, как настоящая после
открытия файла) и вывод кадра: окно создаётся с `render=False`, потому что
растягивание от OpenGL не зависит. Сокета к приложению нет: доклады
`PlayerHost._send` записываются в список. Нажатие, движения с зажатой
кнопкой и отпускание доставляются окну `QGuiApplication.sendEvent` с
глобальными координатами указателя — так X11 отдаёт их окну, пока кнопка
нажата (неявный захват указателя), даже за его краем.

Оконного менеджера в Xvfb нет. Прежний путь отдаёт жест KWin, которого
здесь нет, и окно за рукой не идёт; что сделал бы KWin, видно по журналу
Deck выше. Xvfb не заменяет проверку в KWin Wayland на Steam Deck
(`docs/DEVICE_CHECKS.md`).
"""

from __future__ import annotations

import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]

linux_only = pytest.mark.skipif(
    not sys.platform.startswith("linux"), reason="окно Qt xcb под X11 — только Linux",
)

# Ролики: размер кадра у mpv (`dwidth`, `dheight`) и окно, уже подогнанное
# под этот кадр автоподгонкой (x, y, ширина, высота).
FRAMES = {
    "4:3": ((480, 360), (300, 250, 480, 360)),
    "16:9": ((1920, 1080), (300, 250, 640, 360)),
    "2.39:1": ((1920, 804), (300, 250, 860, 360)),
    "9:16": ((1080, 1920), (300, 150, 270, 480)),
}

# Что тянут: (сторона по горизонтали, сторона по вертикали).
EDGES = {
    "right": ("right", None),
    "left": ("left", None),
    "bottom": (None, "bottom"),
    "bottom_right": ("right", "bottom"),
    "top_left": ("left", "top"),
}

# Рука увеличивает окно. Небольшой сдвиг поперёк края: человек не ведёт
# указатель по линейке.
GROW = {
    "right": (200, 37),
    "left": (-200, -29),
    "bottom": (23, 150),
    "bottom_right": (200, 60),
    "top_left": (-160, -40),
}

# Рука сжимает окно далеко за его минимальный размер.
SHRINK = {
    "right": (-700, 15),
    "bottom": (10, -700),
    "top_left": (700, 700),
}


def _run_case(name: str, *args: str) -> None:
    """Выполнить сценарий в отдельном процессе с QGuiApplication на xcb.

    В процессе pytest уже живёт offscreen-приложение других проверок, а
    окну X11 нужна своя платформа xcb — как у дочернего процесса плеера.
    """
    if not os.environ.get("DISPLAY"):
        pytest.skip("нужен X11-экран (xvfb-run)")
    env = os.environ.copy()
    # Образ проверок по умолчанию выбирает offscreen даже под xvfb-run.
    env["QT_QPA_PLATFORM"] = "xcb"
    env["PYTHONPATH"] = os.pathsep.join((
        str(ROOT), str(ROOT / "src"), env.get("PYTHONPATH", ""),
    ))
    call = ", ".join(repr(arg) for arg in args)
    result = subprocess.run(
        [sys.executable, "-c", (
            "from tests.regression import test_linux_aspect_resize_regression as checks; "
            f"checks.{name}({call})"
        )],
        env=env, capture_output=True, text=True, timeout=60, check=False,
    )
    assert result.returncode == 0, result.stderr[-6000:] or result.stdout


# ---------------------------------------------------------------- проверки


@linux_only
@pytest.mark.parametrize("edge", list(GROW))
@pytest.mark.parametrize("frame", ["4:3", "16:9"])
def test_dragged_edge_or_corner_keeps_frame_aspect(frame, edge):
    """(a) Окно идёт за рукой и на каждом шаге держит формат кадра.

    Тянутая сторона идёт за указателем, противоположная стоит на месте,
    размер после каждого шага — по формату ролика с точностью до 1 px.
    """
    _run_case("_exercise_grow", frame, edge)


@linux_only
def test_unknown_frame_aspect_leaves_resize_free():
    """(b) Формат кадра ещё неизвестен: окно тянется свободно, без подгонки."""
    _run_case("_exercise_unknown_frame")


@linux_only
def test_full_screen_window_does_not_resize_from_its_edge():
    """(c) Полный экран остаётся полным: нажатие у края его не растягивает."""
    _run_case("_exercise_full_screen")


@linux_only
@pytest.mark.parametrize("edge", list(SHRINK))
@pytest.mark.parametrize("frame", list(FRAMES))
def test_shrinking_stops_at_minimum_size_and_keeps_aspect(frame, edge):
    """(d) Сжатое рукой окно не становится меньше `minimumSize()`.

    Меньшее окно приложение всё равно не сохранит: `ipc.clean_geometry`
    поднимает доклад до 240×135, и при следующем ролике окно вернулось бы
    другим — с полями вокруг кадра. Формат держится и на пределе.
    """
    _run_case("_exercise_minimum", frame, edge)


@linux_only
def test_hand_paused_longer_than_gesture_guard_still_counts_as_user_resize():
    """(e) Рука замерла дольше сторожа жеста (5 с), не отпуская край, и продолжила.

    Изменение после паузы — тоже выбор человека: хост его запоминает и
    докладывает приложению.
    """
    _run_case("_exercise_pause_past_guard")


@linux_only
def test_manual_resize_through_player_host_keeps_aspect_and_ends_auto_fit():
    """(f) Ручное растягивание через `PlayerHost` выключает автоподгонку.

    Окно держит формат, место уходит приложению докладом WINDOW, а ролик
    другого формата больше не перекраивает окно, выбранное рукой.
    """
    _run_case("_exercise_host_forgets_auto_fit")


@linux_only
def test_release_right_after_last_step_reports_the_final_size():
    """(g) Задержал руку, дотянул рывком и сразу отпустил — запомнен последний размер.

    Окно ставит размер само (`setGeometry`), а X11 подтверждает его событием
    позже. Отпускание раньше подтверждения — обычное дело: тач Steam Deck
    отпускает сразу за последним движением, а KWin как оконный менеджер
    XWayland отвечает на запрос размера не мгновенно. Промежуточный размер
    приложение уже узнало за задержку руки; без последнего оно хранит
    промежуточный и при следующем ролике возвращает окно к нему.
    """
    _run_case("_exercise_quick_release")


# Коды края `WM_SIZING` из WinUser.h — то, что Windows кладёт в wParam.
_WINDOWS_WMSZ = {
    "LeftEdge": 1, "RightEdge": 2, "TopEdge": 3,
    "TopEdge|LeftEdge": 4, "TopEdge|RightEdge": 5, "BottomEdge": 6,
    "BottomEdge|LeftEdge": 7, "BottomEdge|RightEdge": 8,
}


@pytest.mark.parametrize("edges", list(_WINDOWS_WMSZ))
def test_qt_edges_map_to_the_wm_sizing_code_windows_sends(edges):
    """(f) Тянутые края Qt дают тот же код, что Windows отдаёт в `WM_SIZING`.

    Подгонку `fit_to_aspect` делит с Windows и Linux: на Linux края приходят
    как `Qt.Edge`, и без верного перевода угол считался бы стороной.
    """
    from PySide6.QtCore import Qt

    from mediadl.watch.player_host import wmsz_for_edges

    flags = Qt.Edge(0)
    for name in edges.split("|"):
        flags |= getattr(Qt.Edge, name)
    assert wmsz_for_edges(flags) == _WINDOWS_WMSZ[edges]


# ---------------------------------------------------------------- стенд
# Ниже — код дочернего процесса (`_run_case`). Импорты Qt внутри функций:
# модуль загружается и в процессе pytest, где QGuiApplication на xcb нет.


def _spin(app, predicate, seconds: float = 3.0) -> bool:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        app.processEvents()
        if predicate():
            return True
        time.sleep(0.01)
    app.processEvents()
    return bool(predicate())


def _rect(fields: dict[str, int]) -> tuple[int, int, int, int]:
    return fields["x"], fields["y"], fields["width"], fields["height"]


def _sides(rect: tuple[int, int, int, int]) -> dict[str, int]:
    x, y, width, height = rect
    return {"left": x, "top": y, "right": x + width, "bottom": y + height}


def _keeps_frame(rect: tuple[int, int, int, int], aspect: float) -> bool:
    """Размер окна по формату кадра с точностью до 1 px."""
    _x, _y, width, height = rect
    return abs(height - width / aspect) <= 1 or abs(width - height * aspect) <= 1


def _reports(sent) -> list[tuple[int, int, int, int]]:
    from mediadl.watch import player_ipc as ipc

    return [_rect(fields) for kind, fields in sent if kind == ipc.WINDOW]


def _grab_point(rect: tuple[int, int, int, int], edge: str) -> tuple[int, int]:
    """Точка внутри 14-пиксельной зоны тянутого края."""
    horizontal, vertical = EDGES[edge]
    x, y, width, height = rect
    px = {"left": x + 5, "right": x + width - 6, None: x + width // 2}[horizontal]
    py = {"top": y + 5, "bottom": y + height - 6, None: y + height // 2}[vertical]
    return px, py


class _Stand:
    """Настоящий `PlayerHost` с настоящим окном xcb и роликом заданного кадра."""

    def __init__(self, frame: tuple[int, int], rect: tuple[int, int, int, int]) -> None:
        from PySide6.QtGui import QGuiApplication

        from mediadl.watch import player_host
        from mediadl.watch import player_ipc as ipc
        from mediadl.watch.linux_window import LinuxOverlayWindow

        self.app = QGuiApplication.instance() or QGuiApplication([])
        assert self.app.platformName() == "xcb", self.app.platformName()

        class Signal:
            def connect(self, _slot) -> None:
                return None

        class Mpv:
            """libmpv после открытия файла: знает размер кадра."""

            alive = True
            _library = None
            _handle = 1
            size = frame

            def integer(self, name: str, default: int = 0) -> int:
                return {"dwidth": self.size[0], "dheight": self.size[1]}.get(name, default)

        class Player:
            ready = True

            def __init__(self, window_id, _parent, **options) -> None:
                assert window_id is None and options.get("vo") == "libmpv", options
                self._mpv = Mpv()
                self.failed = Signal()
                self.chaptersChanged = Signal()

            def load(self, *_args, **_kwargs) -> None:
                return None

            def shutdown(self) -> None:
                self._mpv.alive = False

        def window_without_frames(title, *, render=False, **contract):
            # Окно то же, что создаёт хост, со всеми его параметрами;
            # только кадров в нём не рисуют.
            return LinuxOverlayWindow(title, render=False, **contract)

        player_host.MpvPlayer = Player
        player_host.LinuxOverlayWindow = window_without_frames
        from tests.unit.player_fakes import detached_host

        self.host = detached_host("test", player_host.PlayerHost)
        self.sent: list = []
        self.host._send = lambda kind, **fields: self.sent.append((kind, fields))
        self.host._on_connected()
        # Опрос состояния здесь ведёт сама проверка (`_refresh_aspect`).
        self.host._state_timer.stop()
        self.window = self.host._linux_window
        assert self.window is not None, self.sent
        # Кому отдан жест у края: KWin (`startSystemResize`) или окну самому.
        self.system_resizes: list = []
        system_resize = self.window.startSystemResize

        def recorded_system_resize(edges):
            self.system_resizes.append(edges)
            return system_resize(edges)

        self.window.startSystemResize = recorded_system_resize

        # Приложение: окно принимает мышь, место и размер — автоподгонка.
        x, y, width, height = rect
        self.host._handle({"t": ipc.CLICKS, "click_through": False})
        self.host._handle({
            "t": ipc.GEOMETRY, "x": x, "y": y, "width": width, "height": height,
            "auto_size": True,
        })
        self.host._handle({"t": ipc.VISIBLE, "visible": True})
        assert _spin(self.app, self.window.isExposed), "окно плеера не показалось"
        # Опрос узнал формат кадра; автоподгонка ставит окно под него.
        self.host._refresh_aspect()
        assert _spin(self.app, lambda: self.rect() == _rect(self.host._geometry)), (
            self.rect(), self.host._geometry,
        )
        assert not _reports(self.sent), "окно доложено как выбранное рукой до жеста"
        self.aspect = frame[0] / frame[1] if frame[1] else 0.0

    def rect(self) -> tuple[int, int, int, int]:
        return self.window.geometry().getRect()

    def _mouse(self, kind, point, button, buttons) -> None:
        from PySide6.QtCore import QPointF, Qt
        from PySide6.QtGui import QGuiApplication, QMouseEvent

        # Положение в окне — от его места в момент события, как у X11.
        origin = self.window.geometry().topLeft()
        event = QMouseEvent(
            kind, QPointF(point[0] - origin.x(), point[1] - origin.y()),
            QPointF(*point), button, buttons, Qt.KeyboardModifier.NoModifier,
        )
        QGuiApplication.sendEvent(self.window, event)

    def drag(self, start, delta, *, steps: int = 4):
        """Нажать у края, вести указатель шагами и отпустить.

        После каждого шага рука ждёт, пока окно подтвердит размер, — как
        человек, который видит, что окно пошло за ней. Возвращает окно
        после каждого шага и точку, где отпустили.
        """
        from PySide6.QtCore import QEvent, Qt

        left = Qt.MouseButton.LeftButton
        self._mouse(QEvent.Type.MouseButtonPress, start, left, left)
        shapes = []
        point = start
        for step in range(1, steps + 1):
            point = (
                start[0] + round(delta[0] * step / steps),
                start[1] + round(delta[1] * step / steps),
            )
            self._mouse(QEvent.Type.MouseMove, point, Qt.MouseButton.NoButton, left)
            shapes.append(self.rect())
            _spin(self.app, lambda: _rect(self.host._geometry) == self.rect())
        self._mouse(QEvent.Type.MouseButtonRelease, point, left, Qt.MouseButton.NoButton)
        return shapes, point

    def settled(self) -> bool:
        """Жест улёгся: приложению доложен размер, который окно имеет."""
        return _spin(
            self.app,
            lambda: bool(_reports(self.sent)) and _reports(self.sent)[-1] == self.rect(),
        )

    def close(self) -> None:
        self.host.shutdown()


def _check_follows_hand(origin, final, start, point, edge, failures) -> None:
    """Тянутая сторона идёт за указателем, противоположная стоит на месте."""
    before, after = _sides(origin), _sides(final)
    horizontal, vertical = EDGES[edge]
    moved = [side for side in (horizontal, vertical) if side]
    pointer = {"left": point[0] - start[0], "right": point[0] - start[0],
               "top": point[1] - start[1], "bottom": point[1] - start[1]}
    follows = [abs(after[side] - before[side] - pointer[side]) <= 1 for side in moved]
    # За угол формат правит одну из сторон; к указателю привязана другая.
    if not any(follows):
        failures.append(
            f"тянутая сторона {'/'.join(moved)} не пошла за указателем: "
            f"было {origin}, стало {final}, указатель сдвинут на "
            f"{(point[0] - start[0], point[1] - start[1])}"
        )
    opposite = {"left": "right", "right": "left", "top": "bottom", "bottom": "top"}
    fixed = [opposite[side] for side in moved]
    if not horizontal:
        fixed.append("left")
    if not vertical:
        fixed.append("top")
    for side in fixed:
        if after[side] != before[side]:
            failures.append(f"сторона {side} уехала: было {origin}, стало {final}")


def _exercise_grow(frame_name: str, edge: str) -> None:
    stand = _Stand(*FRAMES[frame_name])
    try:
        origin = stand.rect()
        start = _grab_point(origin, edge)
        shapes, point = stand.drag(start, GROW[edge])
        assert shapes[-1] != origin, (
            f"окно {frame_name} не пошло за рукой от края {edge}: осталось {origin}; "
            f"жест отдан KWin (startSystemResize): {stand.system_resizes}"
        )
        failures: list[str] = []
        for number, shape in enumerate(shapes, 1):
            if not _keeps_frame(shape, stand.aspect):
                failures.append(f"шаг {number}: {shape[2]}×{shape[3]} не {frame_name}")
        assert stand.settled(), (
            f"размер не доложен приложению: окно {stand.rect()}, доклады {_reports(stand.sent)}"
        )
        final = stand.rect()
        if not _keeps_frame(final, stand.aspect):
            failures.append(f"итог {final[2]}×{final[3]} не {frame_name}")
        _check_follows_hand(origin, final, start, point, edge, failures)
        assert not failures, "\n".join([f"{frame_name}, край {edge}:", *failures])
    finally:
        stand.close()


def _exercise_unknown_frame() -> None:
    # Кадр ещё не известен: mpv не назвала размер, `_aspect` равен нулю.
    stand = _Stand((0, 0), (300, 250, 640, 360))
    try:
        assert stand.host._video_aspect() == 0
        origin = stand.rect()
        start = _grab_point(origin, "right")
        stand.drag(start, (150, 40))
        assert stand.settled(), (
            f"окно не пошло за рукой: {stand.rect()}, доклады {_reports(stand.sent)}"
        )
        assert stand.rect() == (300, 250, 790, 360), (
            "правый край при неизвестном формате меняет только ширину, "
            f"было {origin}, стало {stand.rect()}"
        )
        origin = stand.rect()
        start = _grab_point(origin, "bottom_right")
        stand.drag(start, (120, 70))
        assert stand.settled(), (stand.rect(), _reports(stand.sent))
        assert stand.rect() == (300, 250, 910, 430), (
            "угол при неизвестном формате идёт за рукой по обеим осям, "
            f"было {origin}, стало {stand.rect()}"
        )
    finally:
        stand.close()


def _exercise_full_screen() -> None:
    from PySide6.QtCore import Qt

    from mediadl.watch import player_ipc as ipc

    stand = _Stand(*FRAMES["4:3"])
    try:
        whole = stand.window.screen().geometry().getRect()
        x, y, width, height = whole
        stand.host._handle({"t": ipc.GEOMETRY, "x": x, "y": y, "width": width, "height": height})
        full_screen = Qt.WindowState.WindowFullScreen
        assert _spin(
            stand.app,
            lambda: bool(stand.window.windowState() & full_screen) and stand.rect() == whole,
        ), (stand.rect(), whole)
        start = _grab_point(whole, "right")
        stand.drag(start, (-300, 20))
        stand.app.processEvents()
        assert stand.rect() == whole, f"полный экран растянут рукой: {stand.rect()}"
        assert stand.window.windowState() & full_screen
        assert not _reports(stand.sent), _reports(stand.sent)
    finally:
        stand.close()


def _exercise_minimum(frame_name: str, edge: str) -> None:
    stand = _Stand(*FRAMES[frame_name])
    try:
        origin = stand.rect()
        least = stand.window.minimumSize()
        start = _grab_point(origin, edge)
        shapes, _point = stand.drag(start, SHRINK[edge])
        assert shapes[-1] != origin, (
            f"окно {frame_name} не пошло за рукой от края {edge}: осталось {origin}; "
            f"жест отдан KWin (startSystemResize): {stand.system_resizes}"
        )
        assert stand.settled(), (
            f"размер не доложен приложению: окно {stand.rect()}, доклады {_reports(stand.sent)}"
        )
        final = stand.rect()
        failures: list[str] = []
        if final[2] >= origin[2] and final[3] >= origin[3]:
            failures.append(f"окно не сжалось: было {origin}, стало {final}")
        for number, shape in enumerate(shapes, 1):
            if shape[2] < least.width() or shape[3] < least.height():
                failures.append(
                    f"шаг {number}: {shape[2]}×{shape[3]} меньше "
                    f"{least.width()}×{least.height()}"
                )
        if not _keeps_frame(final, stand.aspect):
            failures.append(f"итог {final[2]}×{final[3]} не {frame_name}")
        assert not failures, "\n".join([f"{frame_name}, край {edge}:", *failures])
    finally:
        stand.close()


def _exercise_pause_past_guard() -> None:
    from PySide6.QtCore import QEvent, Qt

    stand = _Stand(*FRAMES["4:3"])
    try:
        window = stand.window
        # Сторож жеста ждёт 5 с; здесь — 200 мс, пауза руки та же «дольше
        # сторожа». Запас против подтверждения X11, пришедшего не сразу.
        guard = window._gesture_guard
        guard.setInterval(200)
        fired: list[bool] = []
        guard.timeout.connect(lambda: fired.append(True))
        origin = stand.rect()
        start = _grab_point(origin, "right")
        left = Qt.MouseButton.LeftButton

        def move_to(dx: int, dy: int) -> None:
            stand._mouse(QEvent.Type.MouseMove, (start[0] + dx, start[1] + dy),
                         Qt.MouseButton.NoButton, left)
            _spin(stand.app, lambda: _rect(stand.host._geometry) == stand.rect())

        stand._mouse(QEvent.Type.MouseButtonPress, start, left, left)
        move_to(40, 5)
        move_to(80, 9)
        paused_at = stand.rect()
        assert paused_at != origin, f"окно не пошло за рукой: {origin}"
        # Рука замерла, край не отпущен: сторож закончил жест, а промежуточный
        # размер успел уйти приложению.
        assert _spin(stand.app, lambda: bool(fired) and bool(_reports(stand.sent))), (
            "проверка не про то: сторож жеста не сработал за паузу"
        )
        move_to(150, 14)
        move_to(220, 18)
        stand._mouse(QEvent.Type.MouseButtonRelease, (start[0] + 220, start[1] + 18),
                     left, Qt.MouseButton.NoButton)
        final = stand.rect()
        assert final != paused_at, f"после паузы окно не пошло за рукой: {final}"
        assert stand.settled(), (
            f"размер после паузы не записан как выбор человека: окно {final}, "
            f"хост помнит {_rect(stand.host._geometry)}, доклады {_reports(stand.sent)}"
        )
        assert _rect(stand.host._geometry) == final
        assert _keeps_frame(final, stand.aspect), final
        assert stand.host._auto_size_enabled is False
    finally:
        stand.close()


def _exercise_host_forgets_auto_fit() -> None:
    stand = _Stand(*FRAMES["4:3"])
    try:
        host = stand.host
        assert host._auto_size_enabled, "проверка не про то: автоподгонка не включена"
        origin = stand.rect()
        start = _grab_point(origin, "bottom_right")
        stand.drag(start, (160, 90))
        assert stand.rect() != origin, f"окно не пошло за рукой: {origin}"
        assert stand.settled(), (
            f"место не доложено приложению: окно {stand.rect()}, доклады {_reports(stand.sent)}"
        )
        final = stand.rect()
        assert _keeps_frame(final, stand.aspect), final
        assert all(_keeps_frame(report, stand.aspect) for report in _reports(stand.sent)), (
            _reports(stand.sent)
        )
        assert host._auto_size_enabled is False, "ручной размер оставил автоподгонку"
        assert host._user_moving is False
        assert _rect(host._geometry) == final

        # Следующий ролик — 16:9. Окно, выбранное рукой, остаётся как есть.
        host._player._mpv.size = (1920, 1080)
        host._refresh_aspect()
        stand.app.processEvents()
        assert stand.rect() == final and _rect(host._geometry) == final, (
            f"автоподгонка перекроила окно, выбранное рукой: {final} -> {stand.rect()}"
        )
    finally:
        stand.close()


def _exercise_quick_release() -> None:
    from PySide6.QtCore import QEvent, Qt

    stand = _Stand(*FRAMES["4:3"])
    try:
        origin = stand.rect()
        start = _grab_point(origin, "right")
        left = Qt.MouseButton.LeftButton
        stand._mouse(QEvent.Type.MouseButtonPress, start, left, left)
        stand._mouse(QEvent.Type.MouseMove, (start[0] + 100, start[1] + 6),
                     Qt.MouseButton.NoButton, left)
        assert _spin(stand.app, lambda: _rect(stand.host._geometry) == stand.rect())
        held_at = stand.rect()
        assert held_at != origin, f"окно не пошло за рукой: {origin}"
        # Рука задержалась на краю: приложение уже узнало этот размер.
        assert _spin(stand.app, lambda: bool(_reports(stand.sent))), (
            "проверка не про то: промежуточный размер не доложен за паузу"
        )
        # Последний рывок и сразу отпустил: отпускание пришло окну раньше,
        # чем X11 подтвердил размер последнего шага.
        point = (start[0] + 210, start[1] + 12)
        stand._mouse(QEvent.Type.MouseMove, point, Qt.MouseButton.NoButton, left)
        final = stand.rect()
        stand._mouse(QEvent.Type.MouseButtonRelease, point, left, Qt.MouseButton.NoButton)
        assert final != held_at, f"последний рывок не сдвинул край: {final}"
        assert _keeps_frame(final, stand.aspect), final
        assert stand.settled(), (
            f"окно стоит {stand.rect()}, а приложению доложено {_reports(stand.sent)[-1]}; "
            f"хост помнит {_rect(stand.host._geometry)} и вернёт окно к нему "
            "при следующем ролике"
        )
        assert stand.rect() == final
        assert _rect(stand.host._geometry) == final
    finally:
        stand.close()
