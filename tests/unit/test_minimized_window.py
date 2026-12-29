"""Свёрнутое окно — не потерянное.

Окно mpv создаётся свёрнутым, чтобы не мигнуть поверх игры. У свёрнутого
окна Windows отдаёт `GetWindowRect` = (-32000, -32000) и служебный размер:
проверка «не потерялось ли окно» принимала это за «окно за экраном»,
ставила его по центру с этим размером — и он уходил в настройки как выбор
человека. У пользователя каждый запуск начинался с окна 240×135, нижнего
предела приложения.

Окно здесь настоящее и родное для Windows, как у mpv: на платформе Qt
`offscreen` дескриптора не существует вовсе, и проверка прошла бы
вхолостую. Человеку оно не показывается. Прежде здесь было окно Qt,
показанное свёрнутым (`showMinimized`): свёрнутое видимое окно получает
кнопку на панели задач, и каждый прогон тестов мигал ею на рабочем столе
человека. Теперь окно создаётся свёрнутым сразу (`WS_MINIMIZE`) и без
`WS_VISIBLE`: Windows ставит его туда же, куда и видимое свёрнутое, —
(-32000, -32000) со служебным размером, а настоящее место хранит в
`rcNormalPosition`. Проверка требует и свёрнутости, и невидимости.
"""

from __future__ import annotations

import sys

import pytest

pytestmark = pytest.mark.skipif(
    sys.platform != "win32", reason="место свёрнутого окна — понятие Windows"
)

WS_OVERLAPPEDWINDOW = 0x00CF0000
WS_MINIMIZE = 0x20000000
# Где и каким окно создаётся: «выбор человека», который надо сохранить.
PLACE = (300, 200, 640, 360)


def _user32():
    import ctypes
    from ctypes import wintypes

    user32 = ctypes.WinDLL("user32", use_last_error=True)
    user32.CreateWindowExW.restype = wintypes.HWND
    user32.CreateWindowExW.argtypes = [
        wintypes.DWORD, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD,
        ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
        wintypes.HWND, wintypes.HMENU, wintypes.HINSTANCE, wintypes.LPVOID,
    ]
    user32.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
    user32.IsIconic.argtypes = [wintypes.HWND]
    user32.IsWindowVisible.argtypes = [wintypes.HWND]
    user32.DestroyWindow.argtypes = [wintypes.HWND]
    return user32


def test_a_minimized_window_keeps_its_real_place():
    """Ключевое требование: у свёрнутого окна спрашивают настоящее место."""
    import ctypes
    from ctypes import wintypes

    from mediadl.watch.player_host import on_screen, virtual_screen, window_place

    user32 = _user32()
    x, y, width, height = PLACE
    handle = user32.CreateWindowExW(
        0, "STATIC", "MDA test: minimized window", WS_OVERLAPPEDWINDOW | WS_MINIMIZE,
        x, y, width, height, None, None, None, None,
    )
    assert handle, f"окно не создано: ошибка {ctypes.get_last_error()}"
    try:
        assert not user32.IsWindowVisible(handle), "окно показано человеку"
        # То, ради чего всё: Windows держит свёрнутое окно за краем экрана.
        assert user32.IsIconic(handle), "окно не свернулось — проверка прошла бы вхолостую"
        raw = wintypes.RECT()
        assert user32.GetWindowRect(handle, ctypes.byref(raw))
        live = (raw.left, raw.top, raw.right - raw.left, raw.bottom - raw.top)
        assert live[0] <= -30000, f"окно не за краем — проверка прошла бы вхолостую: {live}"
        assert not on_screen(live, virtual_screen()), (
            f"свёрнутое окно сочтено видимым — проверка вхолостую: {live}"
        )

        place = window_place(int(handle))
        assert place is not None, "место окна не спросить вовсе"
        assert on_screen(place, virtual_screen()), (
            f"настоящее место окна сочтено «за экраном»: {place}"
        )
        assert place[2] >= 600 and place[3] >= 300, (
            f"размер окна потерян: {place} при заданных {width}×{height}"
        )
    finally:
        user32.DestroyWindow(handle)
