"""Стоянка спрятанного окна проигрывателя: туда и обратно.

Пока оверлей спрятан, сторож не запрещает mpv показ окна (запрет ронял
проигрыватель, см. `TestTheHiddenWindowIsParkedNotForbidden`), а увозит
показанное окно за экраны, на `PARKING_SPOT`. Отсюда два требования.

Первое: «Показать» возвращает окно со стоянки туда, где его оставил
человек. Окно на стоянке выглядит потерянным, и `_return_to_screen`
поставил бы его посередине экрана, переписав выбор человека.

Второе: оконная процедура делает это с настоящим окном Windows. Разбор
исходника видит вызов сторожа, но не видит, послушается ли Windows
поправленного WINDOWPOS. Поэтому окно здесь настоящее, а проверка идёт
отдельным процессом. Окно стоит за экранами с первой секунды и живёт на
своём, нигде не показанном рабочем столе Windows
(`tests/unit/private_desktop.py`): даже показанное, оно не попадает на стол
человека, и прогон тестов не создаёт там ни одного окна.
"""

from __future__ import annotations

import ctypes
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from PySide6.QtCore import QCoreApplication

# `mediadl` импортируется внутри функций: этот же файл запускается
# отдельным процессом, и там `src` попадает в пути импорта только в
# `main()`. Импорт в шапке взял бы чужую копию пакета, если она есть.

TIMEOUT_SEC = 60

# Флаги WINDOWPOS, которые понимает заглушка, — значения Windows.
SWP_NOSIZE = 0x0001
SWP_NOMOVE = 0x0002
SWP_SHOWWINDOW = 0x0040
SWP_HIDEWINDOW = 0x0080

# Монитор, который видит заглушка: (x, y, ширина, высота).
SCREEN = (0, 0, 1920, 1080)

# Место окна, выбранное человеком.
CHOSEN = {"x": 300, "y": 200, "width": 640, "height": 360}


class User32ByContract:
    """user32 для одного окна: место и видимость ведёт так же, как Windows.

    MoveWindow ставит окно, GetWindowRect отдаёт, где оно стоит, ShowWindow
    с SW_HIDE прячет, а с любой другой командой показывает. SetWindowPos
    слушается SWP_NOMOVE, SWP_NOSIZE, SWP_SHOWWINDOW и SWP_HIDEWINDOW.

    Оконная процедура здесь не вызывается, и это верно для этого случая:
    `_set_visible(True)` меняет `_visible` до первого обращения к окну, а
    настоящая процедура WINDOWPOS желанного окна не трогает.
    """

    def __init__(self, place: tuple[int, int, int, int], *, shown: bool) -> None:
        self.place = place
        self.shown = shown

    def IsIconic(self, _window) -> int:
        return 0

    def IsWindowVisible(self, _window) -> int:
        return int(self.shown)

    def GetWindowRect(self, _window, pointer) -> int:
        rect = pointer._obj
        x, y, width, height = self.place
        rect.left, rect.top, rect.right, rect.bottom = x, y, x + width, y + height
        return 1

    def MoveWindow(self, _window, x, y, width, height, _repaint) -> int:
        self.place = (int(x), int(y), int(width), int(height))
        return 1

    def ShowWindow(self, _window, command) -> int:
        was_shown = self.shown
        self.shown = int(command) != 0
        return int(was_shown)

    def SetWindowPos(self, _window, _after, x, y, width, height, flags) -> int:
        old_x, old_y, old_width, old_height = self.place
        if not flags & SWP_NOMOVE:
            old_x, old_y = int(x), int(y)
        if not flags & SWP_NOSIZE:
            old_width, old_height = int(width), int(height)
        self.place = (old_x, old_y, old_width, old_height)
        if flags & SWP_SHOWWINDOW:
            self.shown = True
        elif flags & SWP_HIDEWINDOW:
            self.shown = False
        return 1

    def GetSystemMetrics(self, index) -> int:
        # SM_XVIRTUALSCREEN, SM_YVIRTUALSCREEN, SM_CXVIRTUALSCREEN, SM_CYVIRTUALSCREEN
        return dict(zip((76, 77, 78, 79), SCREEN, strict=True))[int(index)]


def parking_spot() -> tuple[int, int]:
    """Куда сторож увозит показанное окно, пока оверлей спрятан.

    Имя читается мягко: на коде до стоянки его нет, и обратный ход должен
    упасть на поведении — окно вернулось не туда, — а не на импорте.
    Запасное значение — та же точка, куда Windows убирает свёрнутые окна.
    """
    from mediadl.watch import player_host

    return getattr(player_host, "PARKING_SPOT", (-32000, -32000))


def parked_host(monkeypatch, user32: User32ByContract, geometry: dict[str, int]):
    """Процесс проигрывателя, у которого окно найдено, а оверлей спрятан."""
    from mediadl.watch import player_host

    monkeypatch.setattr(player_host, "sys", SimpleNamespace(platform="win32"))
    monkeypatch.setattr(ctypes, "windll", SimpleNamespace(user32=user32), raising=False)

    QCoreApplication.instance() or QCoreApplication([])
    # Приложение на другом конце канала молчит: связь не нужна.
    from tests.unit.player_fakes import detached_host

    host = detached_host("проверка", player_host.PlayerHost)
    host._window = 0x1234
    # Проигрыватель создан: без него `_apply_geometry` не делает ничего.
    # Сам он здесь не вызывается — окно двигается через user32.
    host._player = SimpleNamespace(shutdown=lambda: None)
    host._visible = False
    host._geometry = dict(geometry)
    return host


@pytest.mark.usefixtures("player_host_owners")
class TestShowingAParkedWindow:
    """«Показать» возвращает окно со стоянки на место, выбранное человеком."""

    def test_the_window_comes_back_to_the_place_the_human_chose(self, monkeypatch):
        """Ключевое требование: не на середину экрана, а туда, где оставили.

        Размер на стоянке — тот, что выбрал mpv. Возвращается и место, и
        размер человека.
        """
        user32 = User32ByContract((*parking_spot(), 1280, 720), shown=True)
        host = parked_host(monkeypatch, user32, CHOSEN)

        host._set_visible(True)

        assert user32.place == (300, 200, 640, 360), (
            f"окно вернулось не туда, где его оставил человек: {user32.place}"
        )
        assert user32.shown
        assert host._geometry == CHOSEN, "место человека переписано"

    def test_without_a_known_place_the_window_comes_to_the_middle(self, monkeypatch):
        """Места человека ещё нет — работает обычный возврат потерянного окна."""
        user32 = User32ByContract((*parking_spot(), 640, 360), shown=True)
        host = parked_host(monkeypatch, user32, {})

        host._set_visible(True)

        # Посередине экрана 1920×1080, размер прежний.
        assert user32.place == (640, 360, 640, 360), user32.place
        assert user32.shown
        assert host._geometry == {"x": 640, "y": 360, "width": 640, "height": 360}

    def test_a_window_already_in_its_place_is_shown_where_it_stands(self, monkeypatch):
        """Спрятанное окно уже стоит на месте человека — показ его не двигает."""
        user32 = User32ByContract((300, 200, 640, 360), shown=False)
        host = parked_host(monkeypatch, user32, CHOSEN)

        host._set_visible(True)

        assert user32.place == (300, 200, 640, 360)
        assert user32.shown


@pytest.mark.skipif(sys.platform != "win32", reason="оконная процедура Windows")
def test_the_window_procedure_parks_a_real_window():
    """Ключевое требование на настоящем окне: mpv видит своё окно сразу,
    а на мониторе человека оно не оказывается."""
    completed = subprocess.run(
        [sys.executable, str(Path(__file__).resolve())],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=TIMEOUT_SEC,
        env={**os.environ, "PYTHONIOENCODING": "utf-8"},
        creationflags=subprocess.CREATE_NO_WINDOW,
    )

    assert completed.returncode == 0, completed.stdout + completed.stderr


# --------------------------------------------------------------- отдельный процесс


def main() -> int:
    from ctypes import wintypes

    root = Path(__file__).resolve().parents[2]
    sys.path.insert(0, str(root / "src"))
    sys.path.insert(0, str(root))

    # Сначала свой рабочий стол, потом окна: окно сообщений QCoreApplication
    # и проверочное окно создаются там, где живёт поток. Не вышло — отказ,
    # а не окно на столе человека.
    from tests.unit.private_desktop import enter_private_desktop, on_person_desktop

    desktop, problem = enter_private_desktop()
    if not desktop:
        print("свой рабочий стол не создан:", problem)
        return 1

    from mediadl.watch.player_host import PlayerHost

    parking = parking_spot()

    sw_hide, sw_showna = 0, 8
    ws_popup = 0x80000000
    ws_ex_toolwindow, ws_ex_noactivate = 0x00000080, 0x08000000
    swp_quietly = 0x0001 | 0x0004 | 0x0010  # NOSIZE | NOZORDER | NOACTIVATE

    # Свой экземпляр user32: типы аргументов живут на объекте функции, а
    # общий `ctypes.windll.user32` настраивает под себя проигрыватель.
    user32 = ctypes.WinDLL("user32")
    user32.CreateWindowExW.restype = wintypes.HWND
    user32.CreateWindowExW.argtypes = [
        wintypes.DWORD, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD,
        ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
        wintypes.HWND, wintypes.HMENU, wintypes.HINSTANCE, wintypes.LPVOID,
    ]
    user32.MonitorFromWindow.restype = ctypes.c_void_p
    user32.MonitorFromWindow.argtypes = [wintypes.HWND, wintypes.DWORD]
    user32.SetWindowPos.argtypes = [
        wintypes.HWND, wintypes.HWND, ctypes.c_int, ctypes.c_int,
        ctypes.c_int, ctypes.c_int, wintypes.UINT,
    ]

    QCoreApplication([])
    from tests.unit.player_fakes import detached_host

    host = detached_host("проверка", PlayerHost)

    # Окно с первой секунды за экранами и без кнопки в панели задач: даже
    # сломанный сторож не покажет его человеку.
    handle = user32.CreateWindowExW(
        ws_ex_toolwindow | ws_ex_noactivate, "STATIC", "MDA: стоянка окна",
        ws_popup, -25000, -25000, 320, 180, None, None, None, None,
    )
    if not handle:
        print("окно не создалось")
        return 1
    window = wintypes.HWND(handle)
    if on_person_desktop(int(handle)) is not False:
        print("окно на столе человека или стол не проверить")
        user32.DestroyWindow(window)
        return 1

    def where() -> tuple[int, int]:
        rect = wintypes.RECT()
        user32.GetWindowRect(window, ctypes.byref(rect))
        return rect.left, rect.top

    def on_a_monitor() -> bool:
        return bool(user32.MonitorFromWindow(window, 0))  # MONITOR_DEFAULTTONULL

    problems: list[str] = []
    host._window = int(handle)
    host._visible = False
    host._install_window_hit_test()
    if not host._original_wndproc:
        print("оконная процедура не подменилась — проверка прошла бы вхолостую")
        return 1
    if user32.IsWindowVisible(window) or where() != (-25000, -25000):
        print("окно не родилось спрятанным за экранами — проверка вхолостую")
        return 1

    # Круг mpv (`window_resize` в w32_common.c): показать, спросить, видно
    # ли окно, и если нет — показать снова и вызвать себя.
    limit = 50
    calls = 0

    def window_resize() -> None:
        nonlocal calls
        calls += 1
        user32.ShowWindow(window, sw_showna)
        if not user32.IsWindowVisible(window) and calls < limit:
            window_resize()

    window_resize()
    if calls != 1:
        problems.append(f"mpv показывал окно {calls} раз и не увидел его")
    if where() != parking:
        problems.append(f"показанное окно не на стоянке: {where()}")
    if on_a_monitor():
        problems.append("показанное окно на мониторе человека")

    # Видимое окно двигают без показа: оно остаётся на стоянке.
    user32.SetWindowPos(window, None, -20000, -20000, 0, 0, swp_quietly)
    if where() != parking:
        problems.append(f"видимое окно уехало со стоянки: {where()}")

    # Спрятанное окно двигают — оно встаёт куда просили.
    user32.ShowWindow(window, sw_hide)
    if user32.IsWindowVisible(window):
        problems.append("SW_HIDE не спрятал окно")
    user32.SetWindowPos(window, None, -21000, -21000, 0, 0, swp_quietly)
    if where() != (-21000, -21000):
        problems.append(f"спрятанное окно не встало куда просили: {where()}")

    # Желанное окно показывается там, где стоит.
    host._visible = True
    user32.ShowWindow(window, sw_showna)
    if not user32.IsWindowVisible(window) or where() != (-21000, -21000):
        problems.append(f"желанное окно показано не на своём месте: {where()}")
    user32.ShowWindow(window, sw_hide)

    host._restore_window_hit_test()
    user32.DestroyWindow(window)

    for problem in problems:
        print(problem)
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
