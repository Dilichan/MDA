"""Пользователь, который жмёт всё подряд.

Обычные тесты нажимают то, что задумано, и в том порядке, в каком
задумано. Пользователь так не делает: он тыкает в кнопку до того, как
приложение ответило, вставляет в поле ссылки путь к файлу, дважды подряд
удаляет одно и то же и переключает разделы в середине загрузки.

Стенд поднимает **настоящее** приложение и шлёт ему **настоящие**
события мыши и клавиатуры — через хит-тест, MouseArea и обработчики, как
это делает Windows. Ищет не «правильно ли посчитано», а «переживёт ли»:
жалобы QML, исключения в Python, зависшее окно, испорченные настройки.

Что обезвреживается перед прогоном (иначе проверка вредит машине,
а не программе):

* открытие папок и файлов в проводнике — иначе полсотни окон Explorer;
* проверка обновлений — иначе стенд ходит в сеть на каждом клике;
* запуск окна проигрывателя — оно живёт отдельным процессом со своим
  окном поверх остальных; настоящий проигрыватель проверяет
  ``checks/player.py``.

Всё остальное — настоящее: база, настройки, очередь, разбор ссылок.
Данные лежат во временном каталоге и удаляются в конце.

Обход дерева идёт и по визуальным потомкам: строки списка Qt подвешивает
к содержимому визуально, не меняя владельца QObject. Обычный обход по
``children()`` не видит ни одной строки — а это кнопки «отменить»,
«повторить» и «удалить запись», половина приложения.

Запуск::

    .venv\\Scripts\\python.exe -m checks.monkey
    .venv\\Scripts\\python.exe -m checks.monkey --clicks 400 --seed 7
    .venv\\Scripts\\python.exe -m checks.monkey --visible
"""

from __future__ import annotations

import argparse
import os
import random
import sys
import traceback
from pathlib import Path

from checks.common import (  # isort: skip
    PAGES,
    SANDBOX,
    Loop,
    QmlComplaints,
    Report,
    centre,
    start_application,
    clip_with_tracks,
    components_present,
    gone,
    offspring,
    walk,
)

from PySide6.QtCore import (  # isort: skip
    QEvent,
    QObject,
    QPointF,
    Qt,
)
from PySide6.QtGui import QKeyEvent, QMouseEvent  # isort: skip

# Уровень для сборщика (см. checks/registry.py).
# Случайный ввод по всему интерфейсу; опасное обезврежено.
BUILD_CHECK = "fast"
BUILD_ARGS = ['--clicks', '200']



# По этим классам узнаём, во что можно ткнуть.
CLICKABLE = ("Button", "CheckBox", "Switch", "ComboBox", "Slider", "Badge")
EDITABLE = ("TextField", "TextInput", "TextArea")

# Строки, на которых ломаются поля ввода. Каждая — чей-то реальный случай.
RUBBISH = (
    "",
    " ",
    "а" * 4000,
    "https://" + "x" * 2000,
    "../../../windows/system32",
    "C:\\Windows\\System32\\config\\SAM",
    "<script>alert(1)</script>",
    "'; DROP TABLE downloads; --",
    "\x00\x01\x02",
    "%s%n%d",
    "😀🎬🔥",
    "file:///etc/passwd",
    "javascript:alert(1)",
    "\n\r\t",
    "-1",
    "99999999999999999999",
    "NaN",
    "https://youtu.be/../../..",
)

# Ответы, которые может прислать разметка окна дорожек. Список приходит
# из QML, а там лежит то, что положил делегат: пусто, если строки ещё не
# построены, чужая длина, если список сменился под рукой, и просто
# мусор, если привязка сломалась. Номер, которого у файла нет, — самый
# опасный: FFmpeg с `?` уберёт дорожку вовсе, и в комнату уедет немое
# видео, без единой ошибки по дороге.
JUNK_ANSWERS = (
    [],
    [0],
    [-1, -1],
    ["", None],
    ["ноль", "один"],
    [999, 999],
    [0.5, 1.5],
    [True, False],
    [0] * 50,
    ["'; DROP TABLE downloads; --"],
    [float("nan")],
    [10 ** 30],
)

KEYS = (
    Qt.Key.Key_Return,
    Qt.Key.Key_Escape,
    Qt.Key.Key_Tab,
    Qt.Key.Key_Space,
    Qt.Key.Key_Delete,
    Qt.Key.Key_Down,
    Qt.Key.Key_Up,
    Qt.Key.Key_Backspace,
)


def usable(item: QObject) -> bool:
    """Виден, включён и занимает место — по такому пользователь и кликнет."""
    if gone(item):
        return False
    if item.property("visible") is not True or item.property("enabled") is False:
        return False
    width = item.property("width")
    height = item.property("height")
    return bool(width and height and width > 1 and height > 1)


def controls(root: QObject, kinds: tuple[str, ...]) -> list[QObject]:
    found = []
    for item in walk(root, only_visible=True):
        name = item.metaObject().className()
        if any(kind in name for kind in kinds) and usable(item):
            found.append(item)
    return found


class Hand:
    """Мышь и клавиатура поверх настоящего окна."""

    def __init__(self, application, window, loop: Loop) -> None:
        self.application = application
        self.window = window
        self.loop = loop

    def click(self, item: QObject, settle: float = 0.05) -> None:
        if gone(item):
            return
        point = QPointF(*centre(item))
        if not (0 <= point.x() <= self.window.property("width")
                and 0 <= point.y() <= self.window.property("height")):
            return
        global_point = self.window.mapToGlobal(point.toPoint())
        for kind in (QEvent.Type.MouseButtonPress, QEvent.Type.MouseButtonRelease):
            self.application.sendEvent(
                self.window,
                # Вариант только с localPos устарел в Qt 6: явные scene/global
                # координаты сохраняют проверку пригодной для следующих Qt.
                QMouseEvent(kind, point, point, global_point, Qt.MouseButton.LeftButton,
                            Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier),
            )
        self.loop.pump(settle)

    def key(self, code: Qt.Key, settle: float = 0.02) -> None:
        for kind in (QEvent.Type.KeyPress, QEvent.Type.KeyRelease):
            self.application.sendEvent(
                self.window, QKeyEvent(kind, code, Qt.KeyboardModifier.NoModifier)
            )
        self.loop.pump(settle)

    def type_into(self, item: QObject, text: str) -> None:
        if gone(item):
            return
        item.setProperty("text", text)
        self.loop.pump(0.02)

    def dismiss_popups(self, root: QObject) -> None:
        """Закрыть всплывшее: иначе оно перекроет следующие клики."""
        for item in walk(root):
            name = item.metaObject().className()
            if ("Popup" in name or "Dialog" in name or "Menu" in name) and \
                    item.property("visible") is True:
                item.setProperty("visible", False)
        self.loop.pump(0.05)


def realize_lists(root: QObject, loop: Loop) -> int:
    """Дать спискам построить строки и вернуть, сколько их получилось.

    Строки — это кнопки «отменить», «повторить», «удалить запись»: без них
    стенд не видит и половины приложения.
    """
    from PySide6.QtCore import QMetaObject

    views = [item for item in walk(root)
             if "ListView" in item.metaObject().className()
             and item.property("visible") is True]
    for view in views:
        QMetaObject.invokeMethod(view, "forceLayout")
    loop.pump(0.4)

    # Строки — дети contentItem списка. Считать по имени класса нельзя:
    # «Delegate» есть и во внутренностях выпадающих списков.
    rows = 0
    for view in views:
        content = view.property("contentItem")
        if content is None:
            continue
        rows += sum(1 for child in offspring(content)
                    if (child.property("height") or 0) > 1)
    return rows


def defuse(controllers: dict) -> list[str]:
    """Обезвредить то, что вредит машине, а не проверяет программу."""
    disabled = []

    app_controller = type(controllers["app"])
    for name in ("openPath", "revealInExplorer", "openLogsFolder"):
        if hasattr(app_controller, name):
            setattr(app_controller, name, lambda *_args, **_kw: True)
            disabled.append(name)

    from mediadl.watch import player_proxy

    player_proxy.PlayerProcess.start = lambda *_args, **_kw: False
    disabled.append("PlayerProcess.start")

    return disabled


def populate(controllers: dict, report: Report) -> None:
    """Заселить приложение данными.

    На пустом приложении жать почти нечего: списки скрыты, кнопки задач и
    записей не существуют. Пользователь же приходит к программе, когда в
    ней уже что-то есть, — и ломается она именно там.
    """
    from mediadl.database.history_repository import HistoryRepository

    history = HistoryRepository()
    for index in range(12):
        history.add({
            "source_url": f"https://example.com/watch?v={index}",
            "normalized_url": f"https://example.com/watch?v={index}",
            "title": ("Очень длинное название ролика " * 6) if index == 3
                     else f"Ролик {index}",
            "author": "Автор" if index % 2 else "",
            "platform": "YouTube" if index % 3 else "VK",
            "media_type": "audio_only" if index % 4 == 0 else "video_audio",
            "resolution": "1920 × 1080",
            # Файла нет на диске — это обычное дело: его удалили после скачивания.
            "file_path": f"C:\\нет\\файла\\{index}.mp4",
            "file_size": index * 1024 * 1024,
            "status": "failed" if index % 5 == 0 else "completed",
            "error": "Не удалось скачать" if index % 5 == 0 else "",
        })

    # Очередь ставится на паузу до наполнения: иначе стенд полезет в сеть
    # качать несуществующие ссылки, а проверяем мы интерфейс.
    queue = controllers["queue"]
    if not queue.property("paused"):
        queue.togglePauseAll()

    manager = queue._manager  # единственный путь к очереди
    added = 0
    for index in range(6):
        # Адрес заведомо мёртвый и локальный: если стенд нажмёт
        # «Продолжить», очередь честно попробует качать и честно
        # провалится — мгновенно и никуда не выходя из машины.
        task_id, _message = manager.add(
            f"http://127.0.0.1:9/queue/{index}", allow_duplicate=True
        )
        if task_id:
            added += 1

    controllers["history"].refresh()
    report.note(f"засеяно: записей истории 12, задач очереди {added}")


def ask_about_tracks(target, clip: Path, loop: Loop) -> bool:
    """Задать вопрос о дорожках и дождаться, пока файл разберут.

    Разбор идёт FFprobe в рабочем потоке: без ожидания стенд жал бы по
    пустому окну и ничего бы не проверил.
    """
    # Дело получает то, что осталось в окне: лишний ролик там можно убрать.
    # Стенду оно не нужно — важен сам вопрос.
    target._ask_about_tracks([clip], lambda _kept: None)
    return loop.wait_for(lambda: bool(target._clips), 30.0)


def track_question(controllers, window, hand, loop, report, clip: Path) -> list[str]:
    """Окно выбора дорожек под пользователем, который жмёт всё подряд.

    Спрашивают двое — «Плеер» и «Совместный просмотр», — а отвечает
    разметка списком номеров. Проверяется не то, что ответ верный, а то,
    что приложение переживёт любой: мусор в списке, чужую длину, ответ
    без вопроса, отмену после ответа и вторую отмену подряд.

    Отдельно проверяется, что выбор вне списка не становится ответом.
    Номер, которого у файла нет, уходит дальше молча: mpv его не
    применит, а FFmpeg уберёт дорожку — и в комнату уедет немое видео.
    """
    import random as _random

    broken: list[str] = []
    for name in ("player", "watch"):
        target = controllers[name]
        if not ask_about_tracks(target, clip, loop):
            broken.append(f"{name}: файл не разобрался за 30 с")
            continue

        rows = target.trackClips
        if not rows or not rows[0].get("audio"):
            broken.append(f"{name}: в окне нет дорожек — жать не по чему")
            continue

        # Окно уже открылось по сигналу: жмём в него вслепую, как человек.
        for _ in range(40):
            targets = controls(window, CLICKABLE)
            if not targets:
                break
            try:
                hand.click(_random.choice(targets), settle=0.01)
            except Exception as exc:
                broken.append(f"{name}: клик в окне -> {type(exc).__name__}: {exc}")
                break

        # Ответы вразнобой: ответ без вопроса, две отмены подряд, мусор.
        def answer_with_junk(who=target) -> None:
            who.chooseTracks(
                list(_random.choice(JUNK_ANSWERS)), list(_random.choice(JUNK_ANSWERS))
            )

        def ask_again(who=target) -> None:
            ask_about_tracks(who, clip, loop)

        def refuse_with_junk(who=target) -> None:
            who.refuseSubtitles(list(_random.choice(JUNK_ANSWERS)))

        # «Не добавлять» и «Вернуть» — и по строке, которой нет.
        def toggle_with_junk(who=target) -> None:
            who.keepTrackClip(_random.choice((-1, 0, 7)), _random.choice((True, False)))

        actions = (
            answer_with_junk,
            refuse_with_junk,
            toggle_with_junk,
            target.cancelTracks,
            ask_again,
        )
        for step in range(40):
            action = _random.choice(actions)
            try:
                action()
            except Exception as exc:
                broken.append(f"{name}: ответ {step} -> {type(exc).__name__}: {exc}")
                break
            loop.pump(0.01)

        # Выбор вне списка не должен становиться ответом.
        ask_about_tracks(target, clip, loop)
        target.chooseTracks([999], [999])
        known = {track["value"] for track in rows[0]["audio"]}
        answer = target._subtitles.audio_of(clip)
        if answer is not None and answer not in known:
            broken.append(f"{name}: дорожкой стал номер {answer}, которого нет")
        text_known = {track["value"] for track in rows[0]["subtitles"]}
        text_answer = target._subtitles.subtitles_of(clip)
        if text_answer is not None and text_answer not in text_known:
            broken.append(f"{name}: субтитрами стал номер {text_answer}, которого нет")

        target.cancelTracks()
        hand.dismiss_popups(window)

    report.check("окно дорожек пережило случайные ответы", not broken,
                 "; ".join(broken[:3]))
    return broken


def alive(window: QObject, controllers: dict, loop: Loop) -> bool:
    """Окно и контроллеры ещё отвечают."""
    loop.pump(0.1)
    return (window.property("width") is not None
            and controllers["app"].property("currentPage") is not None)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--clicks", type=int, default=300,
                        help="сколько случайных кликов сделать")
    parser.add_argument("--seed", type=int, default=0,
                        help="зерно случайности: с ним прогон повторяется")
    parser.add_argument("--width", type=int, default=1180)
    parser.add_argument("--height", type=int, default=800)
    parser.add_argument("--visible", action="store_true",
                        help="показать окно на экране: видно, куда стенд жмёт")
    arguments = parser.parse_args()

    if arguments.visible:
        # Снимаем, а не «не ставим»: значение могло прийти из окружения,
        # и тогда окно молча осталось бы невидимым.
        os.environ.pop("QT_QPA_PLATFORM", None)
    else:
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

    random.seed(arguments.seed)
    report = Report("Пользователь жмёт всё подряд")
    watcher = QmlComplaints()

    def prepare(_boot) -> None:
        # Диалоги выбора файла — только свои, не системные. Системный открывает
        # собственный цикл событий: стенд ткнул бы в «Выбрать файл» и завис бы
        # навсегда, ожидая, пока кто-то нажмёт «Отмена».
        from PySide6.QtCore import QCoreApplication

        QCoreApplication.setAttribute(Qt.ApplicationAttribute.AA_DontUseNativeDialogs, True)

    def before_window(controllers) -> None:
        disabled = defuse(controllers)
        report.note(f"обезврежено: {', '.join(disabled)}")
        report.note("окно: " + ("настоящее, на экране" if arguments.visible
                                else "без экрана (offscreen)"))

    stand = start_application(prepare=prepare, before_window=before_window)
    controllers, qt, window = stand.controllers, stand.qt, stand.window

    boot = stand.boot

    engine = stand.engine
    window.setProperty("width", arguments.width)
    window.setProperty("height", arguments.height)

    loop = Loop()
    hand = Hand(qt, window, loop)
    loop.pump(1)
    watcher.take()

    populate(controllers, report)
    loop.pump(0.5)
    watcher.take()

    navigate = controllers["app"].navigate
    failures: list[str] = []

    def note_complaints(where: str) -> None:
        fresh = watcher.take()
        if fresh:
            failures.append(f"{where}: {fresh[0]}")

    # ------------------------------------------------------------ по разу
    report.section("Каждая кнопка по разу")

    for index, title in PAGES:
        navigate(index)
        loop.pump(0.3)
        rows = realize_lists(window, loop)
        watcher.take()

        pressed = 0
        for number, item in enumerate(controls(window, CLICKABLE)):
            try:
                hand.click(item)
                pressed += 1
            except Exception:
                failures.append(f"{title}: {traceback.format_exc(limit=2)}")
            # Всплывшее закрываем не после каждого клика: обход дерева
            # дороже самого клика, а перекрыть экран успевает не всякое.
            if number % 5 == 0:
                hand.dismiss_popups(window)

        fresh = watcher.take()
        report.check(f"«{title}»: нажато {pressed}"
                     + (f", строк списка {rows}" if rows else "")
                     + ", приложение живо",
                     alive(window, controllers, loop) and not fresh,
                     "; ".join(fresh[:2]))

    # ------------------------------------------------------------ мусор
    report.section("Мусор в поля ввода")

    for index, title in PAGES:
        navigate(index)
        loop.pump(0.2)
        watcher.take()

        fields = controls(window, EDITABLE)
        for item in fields:
            for text in RUBBISH:
                try:
                    hand.type_into(item, text)
                    hand.key(Qt.Key.Key_Return)
                except Exception:
                    failures.append(f"{title}: {traceback.format_exc(limit=2)}")
            hand.type_into(item, "")

        fresh = watcher.take()
        if fields:
            report.check(f"«{title}»: {len(fields)} полей пережили мусор",
                         alive(window, controllers, loop) and not fresh,
                         "; ".join(fresh[:2]))

    # ------------------------------------------------------------ вслепую
    report.section(f"Случайные клики ({arguments.clicks})")

    clicked = 0
    targets: list[QObject] = []
    for step in range(arguments.clicks):
        if step % 25 == 0:
            navigate(random.choice(PAGES)[0])
            loop.pump(0.05)
            targets = []

        # Список целей пересобирается не на каждый клик: обход дерева
        # дороже самого клика, а за десяток нажатий страница меняется мало.
        if not targets or step % 10 == 0:
            targets = controls(window, CLICKABLE + EDITABLE)
        if not targets:
            continue
        item = random.choice(targets)
        try:
            if random.random() < 0.2:
                hand.key(random.choice(KEYS))
            else:
                hand.click(item, settle=0.01)
            clicked += 1
        except Exception:
            failures.append(f"случайный клик {step}: {traceback.format_exc(limit=2)}")
            break

        if step % 40 == 0:
            hand.dismiss_popups(window)

    report.check(f"сделано {clicked} случайных действий, приложение живо",
                 alive(window, controllers, loop))
    note_complaints("случайные клики")

    # ------------------------------------------------------------ строки
    #
    # Кнопки внутри строк списка стенду недоступны: без окна на экране
    # ListView не создаёт делегаты. Зато доступны сами операции — а это
    # ровно то, что делает пользователь, тыкая в строки: удаляет одно и
    # то же дважды, отменяет уже отменённое, жмёт «повторить» у задачи,
    # которой уже нет.
    report.section("Действия над строками, в том числе бессмысленные")

    queue = controllers["queue"]
    history = controllers["history"]
    player = controllers["player"]
    watch = controllers["watch"]

    task_ids = [queue._manager.task_ids()[0]] if hasattr(queue._manager, "task_ids") else []
    junk_ids = ["", " ", "нет такого", "0", "-1", "'; DROP TABLE downloads; --",
                "ф" * 500, "../../secret"]

    operations = [
        ("очередь: переключить", queue.toggleTask),
        ("очередь: убрать", queue.remove),
        ("история: удалить запись", history.deleteRecord),
        ("история: скопировать ссылку", history.copyUrl),
        ("плеер: включить элемент", player.playItem),
        ("плеер: убрать элемент", player.removeItem),
        ("комната: убрать из очереди", watch.removeFromQueue),
    ]

    broken = []
    for name, operation in operations:
        for value in [*task_ids, *junk_ids, *task_ids]:
            try:
                operation(value)
            except Exception as exc:
                broken.append(f"{name}({value!r}) -> {type(exc).__name__}: {exc}")
        loop.pump(0.05)

    report.check("операции над строками не падают на мусоре", not broken,
                 "; ".join(broken[:3]))

    for name, operation in (("очередь: очистить завершённые", queue.clearFinished),
                            ("очередь: пауза", queue.togglePauseAll),
                            ("история: очистить", history.clearHistory),
                            ("плеер: очистить плейлист", player.clearPlaylist),
                            ("плеер: стоп", player.stop),
                            ("плеер: дальше", player.playNext),
                            ("плеер: назад", player.playPrevious)):
        try:
            for _ in range(3):
                operation()
        except Exception as exc:
            broken.append(f"{name} -> {type(exc).__name__}: {exc}")

    report.check("трижды подряд по каждой общей кнопке", not broken,
                 "; ".join(broken[:3]))
    note_complaints("действия над строками")

    # ------------------------------------------------------------ дорожки
    report.section("Окно выбора дорожек")

    clip = SANDBOX / "две-дорожки.mkv"
    if not components_present():
        report.note("компонентов нет — окно дорожек не проверяется")
    else:
        trouble = clip_with_tracks(clip, seconds=4)
        if report.check("ролик с двумя озвучками собран", not trouble, trouble):
            failures.extend(
                track_question(controllers, window, hand, loop, report, clip)
            )
            note_complaints("окно дорожек")

    # ------------------------------------------------------------ метание
    report.section("Метание между разделами")

    for step in range(200):
        navigate(random.randrange(len(PAGES)))
        if step % 20 == 0:
            loop.pump(0.02)

    loop.pump(0.5)
    report.check("двести переключений подряд, приложение живо",
                 alive(window, controllers, loop))
    note_complaints("переключение разделов")

    # ------------------------------------------------------------ итог
    report.section("Что осталось после")

    settings = boot.settings
    report.check("настройки не испорчены",
                 settings.download.speed_limit_kib >= 0
                 and bool(settings.general.theme),
                 f"предел скорости {settings.download.speed_limit_kib}, "
                 f"тема {settings.general.theme!r}")
    report.check("страница в допустимых пределах",
                 0 <= controllers["app"].property("currentPage") < len(PAGES))

    for problem in failures[:10]:
        report.check("без жалоб и исключений", False, problem)

    if not failures:
        report.check("без жалоб QML и исключений Python", True)

    engine.deleteLater()
    return report.finish()


if __name__ == "__main__":
    sys.exit(main())
