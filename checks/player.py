"""Отказоустойчивость «Плеера»: настоящие файлы, настоящий процесс, злой зритель.

Проверяется не задуманный сценарий, а то, что происходит при мусоре на
входе и при действиях не в том порядке: удалить играющее, очистить список
посреди просмотра, застучать по «дальше», подсунуть `file://` и пустую
папку, убить процесс плеера.

Так была найдена поломка, которую не увидели 663 обычных теста: файл
открывался, окно показывалось, а видео стояло на нуле — mpv всегда
открывает файл на паузе, и снимать её было некому.

Запуск::

    .venv\\Scripts\\python.exe -m checks.player "C:\\Видео\\Сезон 1" https://youtu.be/...

Появится маленькое окно плеера в углу экрана — так и должно быть.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from checks.common import (  # isort: skip
    answer_track_questions,
    JUNK_LINKS,
    Loop,
    Report,
    register_shutdown_cleanup,
    require_components,
    SANDBOX,
)

from mediadl.config.settings import AppSettings  # isort: skip
from mediadl.services.cookies import CookieService  # isort: skip
from mediadl.ui.controllers.player_controller import PlayerController  # isort: skip
from mediadl.watch.playlist import scan_folder  # isort: skip

# Уровень для сборщика (см. checks/registry.py).
# Нужны папка с видео и ссылка от пользователя.
BUILD_CHECK = "manual"

# Removing the first and then a non-current last item requires three clips.
MIN_CLIPS = 3

# Цикл перетаскивания окна мышью: взялся — тащил — отпустил. Приложение
# узнаёт по концу цикла, что место выбрал человек, а не mpv.
WM_ENTERSIZEMOVE = 0x0231
WM_EXITSIZEMOVE = 0x0232


def move_window(handle: int, x: int, y: int, width: int, height: int) -> None:
    """Подвинуть чужое окно — то же самое делает mpv при открытии файла."""
    import ctypes
    from ctypes import wintypes

    ctypes.windll.user32.MoveWindow(
        wintypes.HWND(handle), x, y, width, height, True
    )


def drag_window(handle: int, x: int, y: int, width: int, height: int) -> None:
    """Перетащить окно так, как это делает человек мышью.

    Одного MoveWindow мало: им же двигает окно mpv, и приложение обязано
    различать их. Настоящее перетаскивание — цикл сообщений Windows:
    начинается ``WM_ENTERSIZEMOVE`` и кончается ``WM_EXITSIZEMOVE``.
    Без начала жест неправдив: пока человек «держит» окно, слежка за
    местом обязана молчать, и проверить это можно, только подняв флаг
    той же дорогой, какой его поднимает Windows.
    """
    import ctypes
    from ctypes import wintypes

    user32 = ctypes.windll.user32
    user32.SendMessageW(wintypes.HWND(handle), WM_ENTERSIZEMOVE, 0, 0)
    move_window(handle, x, y, width, height)
    user32.SendMessageW(wintypes.HWND(handle), WM_EXITSIZEMOVE, 0, 0)


def double_click_at(x: int, y: int) -> None:
    """Двойной щелчок настоящей мышью — путь человека целиком.

    SendMessage с готовым WM_NCLBUTTONDBLCLK прошёл бы и там, где
    Windows такого сообщения не породит: без бита CS_DBLCLKS у класса
    окна двойного щелчка не существует. Настоящие нажатия проверяют и
    попадание, и класс окна, и обработчик.
    """
    import ctypes

    user32 = ctypes.windll.user32
    down, up = 0x0002, 0x0004  # MOUSEEVENTF_LEFTDOWN / LEFTUP
    user32.SetCursorPos(x, y)
    for _ in range(2):
        user32.mouse_event(down, 0, 0, 0, 0)
        user32.mouse_event(up, 0, 0, 0, 0)


def press_escape() -> None:
    """Esc с настоящей клавиатуры: уходит в окно, у которого фокус."""
    import ctypes

    user32 = ctypes.windll.user32
    vk_escape, key_up = 0x1B, 0x0002
    user32.keybd_event(vk_escape, 0, 0, 0)
    user32.keybd_event(vk_escape, 0, key_up, 0)


def turn_wheel(direction: int) -> None:
    """Крутнуть настоящее колесо мыши там, где стоит указатель."""
    import ctypes

    wheel = 0x0800  # MOUSEEVENTF_WHEEL
    ctypes.windll.user32.mouse_event(wheel, 0, 0, direction * 120, 0)


def cursor_position() -> tuple[int, int]:
    import ctypes
    from ctypes import wintypes

    point = wintypes.POINT()
    ctypes.windll.user32.GetCursorPos(ctypes.byref(point))
    return (point.x, point.y)


def set_cursor(x: int, y: int) -> None:
    """Вернуть указатель туда, где он был до проверки."""
    import ctypes

    ctypes.windll.user32.SetCursorPos(x, y)


def monitor_rect(handle: int) -> tuple[int, int, int, int]:
    """Монитор, на котором стоит окно: (x, y, ширина, высота)."""
    import ctypes
    from ctypes import wintypes

    class MonitorInfo(ctypes.Structure):
        _fields_ = [
            ("cbSize", wintypes.DWORD),
            ("rcMonitor", wintypes.RECT),
            ("rcWork", wintypes.RECT),
            ("dwFlags", wintypes.DWORD),
        ]

    user32 = ctypes.windll.user32
    monitor = user32.MonitorFromWindow(wintypes.HWND(handle), 2)  # ближайший
    info = MonitorInfo()
    info.cbSize = ctypes.sizeof(MonitorInfo)
    if not user32.GetMonitorInfoW(monitor, ctypes.byref(info)):
        return (0, 0, 0, 0)
    rect = info.rcMonitor
    return (rect.left, rect.top, rect.right - rect.left, rect.bottom - rect.top)


def window_rect(handle: int) -> tuple[int, int, int, int]:
    import ctypes
    from ctypes import wintypes

    rect = wintypes.RECT()
    if not ctypes.windll.user32.GetWindowRect(wintypes.HWND(handle), ctypes.byref(rect)):
        return (0, 0, 0, 0)
    return (rect.left, rect.top, rect.right - rect.left, rect.bottom - rect.top)


def parse_arguments() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("folder", type=Path, help="папка с видеофайлами")
    parser.add_argument("link", help="ссылка на видео для проверки разбора")
    return parser.parse_args()


def main() -> int:
    arguments = parse_arguments()
    arguments.folder = arguments.folder.resolve()
    report = Report("Отказоустойчивость «Плеера»")
    if not require_components(report):
        return report.finish()
    if not arguments.folder.is_dir():
        report.check("папка существует", False, str(arguments.folder))
        return report.finish()
    candidates = scan_folder(arguments.folder)
    if not report.check("в папке достаточно роликов для полного сценария",
                        len(candidates) >= MIN_CLIPS,
                        f"нужно хотя бы {MIN_CLIPS}, найдено {len(candidates)}"):
        return report.finish()

    # Экран нужен настоящий: полный экран считается от экранов Qt, а у
    # консольного QCoreApplication экранов нет — «весь экран» был бы
    # выдуман из запасного прямоугольника 1920×1080.
    from PySide6.QtGui import QGuiApplication

    QGuiApplication.instance() or QGuiApplication([])

    loop = Loop()
    settings = AppSettings.load()
    # Окно маленькое и в углу: проверка не должна закрывать собой экран.
    settings.watch.overlay_x, settings.watch.overlay_y = 40, 40
    settings.watch.overlay_width, settings.watch.overlay_height = 480, 270
    settings.watch.volume = 0
    # Жесты мышью ловит только не-сквозное окно — как у человека, который
    # выключил сквозные клики, чтобы взяться за окно.
    settings.watch.click_through = False

    control = PlayerController(settings, CookieService(settings), object())
    register_shutdown_cleanup(control, loop)
    notices: list[tuple[str, str]] = []
    control.notice.connect(lambda text, kind: notices.append((text, kind)))

    def titles() -> list[str]:
        return [row["title"] for row in control.playlist]

    def current() -> str:
        return next((row["title"] for row in control.playlist if row["current"]), "")

    def last_kind() -> str:
        return notices[-1][1] if notices else ""

    # На вопрос о дорожках отвечает разметка, а здесь её нет: без ответа
    # ролики не добавляются вовсе, и стенд проверял бы пустой плейлист.
    answer_track_questions(control)

    # ------------------------------------------------------------ обычный ход

    report.section("Папка и порядок")
    control.addFolder(arguments.folder.as_uri())
    # Разбор дорожек идёт FFprobe в рабочем потоке: у сезона это секунда
    # с лишним, и до ответа плейлист пуст.
    loop.wait_for(lambda: bool(control.playlist), 60)
    names = titles()
    report.check("папка добавилась", bool(names), "в папке не нашлось видео")
    if not report.check("после разбора осталось достаточно роликов",
                        len(names) >= MIN_CLIPS,
                        f"нужно хотя бы {MIN_CLIPS}, осталось {len(names)}"):
        return report.finish()

    report.check("порядок как в проводнике", names == sorted(names, key=natural), str(names[:3]))
    report.check("первая пошла сама", loop.wait_for(lambda: current() == names[0], 30), current())
    report.check("видео действительно играет", loop.wait_for(lambda: control.position > 0.5, 40),
                 f"позиция {control.position}")
    report.check("окно показано", control.overlayVisible)

    if len(names) > 4:
        report.section("Переходы")
        control.playNext()
        report.check("вперёд", loop.wait_for(lambda: current() == names[1], 30), current())
        control.playPrevious()
        report.check("назад", loop.wait_for(lambda: current() == names[0], 30), current())
        control.playItem(control.playlist[4]["id"])
        report.check("клик по списку", loop.wait_for(lambda: current() == names[4], 30), current())
        report.check("плеер снова играет", loop.wait_for(lambda: control.position > 0.5, 40))

    # ------------------------------------------------------------ место окна

    report.section("Место окна")
    handle = control._player.window_handle if control._player else 0
    if sys.platform != "win32" or not handle:
        report.note("окна нет — проверять место нечем")
    else:
        loop.pump(2.0)
        chosen = (620, 320, 520, 300)
        drag_window(handle, *chosen)
        loop.pump(2.0)
        report.check("окно послушалось мыши", window_rect(handle) == chosen,
                     str(window_rect(handle)))
        report.check(
            "новое место запомнено",
            (settings.watch.overlay_x, settings.watch.overlay_y) == chosen[:2],
            f"в настройках {(settings.watch.overlay_x, settings.watch.overlay_y)}",
        )

        # А вот сдвиг без жеста — это самодеятельность mpv: так он
        # распоряжается окном при открытии файла. Место человека сильнее.
        move_window(handle, 20, 20, 640, 360)
        loop.pump(2.0)
        report.check("чужой сдвиг окна отменён", window_rect(handle) == chosen,
                     f"ждали {chosen}, стало {window_rect(handle)}")
        report.check(
            "чужой сдвиг ничего не переписал",
            (settings.watch.overlay_x, settings.watch.overlay_y) == chosen[:2],
            f"в настройках {(settings.watch.overlay_x, settings.watch.overlay_y)}",
        )

        control.playNext()
        loop.wait_for(lambda: control.position > 0.5, 40)
        loop.pump(2.0)
        report.check("смена ролика окно не сдвинула", window_rect(handle) == chosen,
                     f"было {chosen}, стало {window_rect(handle)}")

        # ---------------------------------------------------- полный экран

        report.section("Полный экран")
        mouse = cursor_position()
        center = (chosen[0] + chosen[2] // 2, chosen[1] + chosen[3] // 2)
        screen = monitor_rect(handle)

        double_click_at(*center)
        report.check(
            "двойной щелчок развернул окно",
            loop.wait_for(lambda: window_rect(handle) == screen, 10),
            f"экран {screen}, окно {window_rect(handle)}",
        )
        double_click_at(*center)
        report.check(
            "двойной щелчок вернул окно обратно",
            loop.wait_for(lambda: window_rect(handle) == chosen, 10),
            f"ждали {chosen}, стало {window_rect(handle)}",
        )

        double_click_at(*center)
        loop.wait_for(lambda: window_rect(handle) == screen, 10)
        # Esc жмут не задумываясь — раньше двойного щелчка и сочетаний.
        press_escape()
        report.check(
            "Esc вернул окно из полного экрана",
            loop.wait_for(lambda: window_rect(handle) == chosen, 10),
            f"ждали {chosen}, стало {window_rect(handle)}",
        )
        report.check(
            "полный экран не записался как выбор человека",
            (settings.watch.overlay_x, settings.watch.overlay_y) == chosen[:2],
            f"в настройках {(settings.watch.overlay_x, settings.watch.overlay_y)}",
        )

        # ------------------------------------------------- колесо над окном

        report.section("Колесо над окном")
        set_cursor(*center)
        before = control.volume
        turn_wheel(1)
        report.check(
            "колесо от себя прибавило громкость",
            loop.wait_for(lambda: control.volume > before, 5),
            f"громкость была {before}, осталась {control.volume}",
        )
        louder = control.volume
        turn_wheel(-1)
        report.check(
            "колесо к себе убавило",
            loop.wait_for(lambda: control.volume < louder, 5),
            f"громкость была {louder}, осталась {control.volume}",
        )
        set_cursor(*mouse)

    # ------------------------------------------------------------ мусор

    report.section("Мусор на входе")
    size = control.playlistCount
    for label, value in (*JUNK_LINKS, ("пустая строка отклонена", "")):
        notices.clear()
        control.addLink(value)
        loop.pump(0.2)
        report.check(label, control.playlistCount == size and last_kind() == "warning")

    notices.clear()
    control.addFile((SANDBOX / "нет такого.mkv").as_uri())
    loop.pump(0.2)
    report.check("несуществующий файл отклонён", control.playlistCount == size)

    note = SANDBOX / "заметки.txt"
    note.write_text("не видео", encoding="utf-8")
    notices.clear()
    control.addFile(note.as_uri())
    loop.pump(0.2)
    report.check("файл не того типа отклонён",
                 control.playlistCount == size and last_kind() == "warning")

    empty = SANDBOX / "пусто"
    empty.mkdir(exist_ok=True)
    notices.clear()
    control.addFolder(empty.as_uri())
    loop.pump(0.2)
    report.check("пустая папка не ломает список",
                 control.playlistCount == size and last_kind() == "warning")
    report.check("играющее не сбилось от мусора", current() != "", current())

    # ------------------------------------------------------------ не тот порядок

    report.section("Действия не в том порядке")
    for _ in range(10):
        control.playNext()
    loop.pump(1.0)
    report.check("спам «дальше» не роняет", control.playlistCount == size)

    control.playItem(control.playlist[0]["id"])
    loop.wait_for(lambda: current() == names[0], 30)
    for _ in range(5):
        control.playItem(control.playlist[0]["id"])
    loop.pump(1.0)
    report.check("повторный клик по играющей не роняет", current() == names[0])

    control.seekTo(-100.0)
    loop.pump(0.5)
    report.check("отрицательная перемотка обработана", control.position >= 0.0)
    control.seekTo(10_000_000.0)
    loop.pump(1.0)
    report.check("перемотка за край не роняет", control.playlistCount == size)

    report.section("Удаление во время просмотра")
    control.playItem(control.playlist[0]["id"])
    loop.wait_for(lambda: current() == names[0], 30)
    control.removeItem(control.playlist[0]["id"])
    report.check("удалили играющую — пошла следующая",
                 loop.wait_for(lambda: current() == names[1], 30), current())
    report.check("список стал короче", control.playlistCount == size - 1)

    playing = current()
    control.removeItem(control.playlist[-1]["id"])
    loop.pump(0.5)
    report.check("удаление не играющей не сбивает просмотр", current() == playing)

    report.section("Очистка и пустой список")
    control.clearPlaylist()
    loop.pump(1.0)
    report.check("список пуст", control.playlistCount == 0)
    report.check("окно спрятано", not control.overlayVisible)
    control.playNext()
    control.playPrevious()
    control.togglePlayback()
    control.stop()
    control.seekTo(5)
    loop.pump(0.5)
    report.check("команды при пустом списке не роняют", control.playlistCount == 0)

    # ------------------------------------------------------------ ссылка

    report.section("Ссылка")
    notices.clear()
    control.addLink(arguments.link)
    report.check("ссылка попала в список", control.playlistCount == 1)
    report.check("загрузка завершилась", loop.wait_for(lambda: not control.downloading, 90))
    report.check("ссылка заиграла", loop.wait_for(lambda: control.position > 0.5, 60),
                 f"позиция {control.position}, сообщение: {notices[-1] if notices else '—'}")

    report.section("Сортировка на ходу")
    control.addFolder(arguments.folder.as_uri())
    loop.wait_for(lambda: control.playlistCount > 1, 20)
    playing = current()
    control.setOrder("size")
    loop.pump(0.5)
    report.check("порядок сменился", control.order == "size")
    report.check("ссылка осталась впереди", control.playlist[0]["kind"] == "link")
    report.check("играющее не потерялось", current() == playing,
                 f"было «{playing}», стало «{current()}»")

    # ------------------------------------------------------------ падение

    report.section("Падение процесса плеера")
    control.playItem(control.playlist[1]["id"])
    # Отдельной строкой: не заигравшая серия раньше всплывала ниже, как
    # «плеер не продолжил после падения», — и искали не там. Причиной был
    # доклад, отставший от команды открыть новый файл.
    report.check("выбранная серия заиграла", loop.wait_for(lambda: control.position > 0.5, 40),
                 f"позиция {control.position}")
    notices.clear()
    process = control._player._process if control._player else None
    if process is not None:
        process.kill()
    report.check("приложение пережило падение",
                 loop.wait_for(lambda: any(kind in ("warning", "error") for _t, kind in notices), 30),
                 "о падении не сообщили")
    report.check("плеер поднялся и продолжил",
                 loop.wait_for(lambda: control.position > 0.5, 60), f"позиция {control.position}")

    return report.finish()


def natural(name: str) -> tuple[object, ...]:
    """Тот же порядок, что и в плейлисте: «Серия 2» перед «Серия 10»."""
    from mediadl.watch.playlist import natural_key

    return natural_key(name)


if __name__ == "__main__":
    sys.exit(main())
