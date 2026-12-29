"""Все страницы в настоящем приложении: собираются, видны, одинаковы.

Обычный тест собирает страницу с заглушкой вместо контроллера. Здесь
поднимается **настоящее** приложение со своей базой, настройками и всеми
контроллерами, а потом обходятся все разделы бокового меню.

Отвечает на три вопроса:

* не ругается ли QML — ошибки привязок это предупреждения, а не ошибки,
  и молча превращают надпись в пустоту;
* не схлопнулось ли что-то в ноль — ``Card`` берёт высоту от страницы, и
  забытая высота даёт пустой экран без единой жалобы;
* одинаковы ли поля у страниц — разъехавшиеся отступы видит любой
  пользователь, а ни один тест логики их не заметит.

Окно не показывается: платформа ``offscreen``. Данные — во временном
каталоге, настоящие не трогаются.

Запуск::

    .venv\\Scripts\\python.exe -m checks.pages
    .venv\\Scripts\\python.exe -m checks.pages --width 1180 --height 800
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import threading
import time

import psutil

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from checks.common import (  # isort: skip
    PAGES,
    Loop,
    QmlComplaints,
    Report,
    block,
    rectangle,
    start_application,
    walk,
)

from PySide6.QtCore import QObject  # isort: skip

# Уровень для сборщика (см. checks/registry.py).
# Обход всех страниц без сети и без компонентов — секунды.
BUILD_CHECK = "fast"
BUILD_ARGS = ['--width', '900']



# Ниже этого страница считается схлопнувшейся: один заголовок занимает
# около 90 точек, всё остальное было бы невидимым.
MIN_CONTENT_HEIGHT = 140

# Насколько элементу позволено выступать за правый край. Тень и обводка
# рисуются за границей элемента, поэтому пара точек — не заезд.
OVERFLOW_SLACK = 4.0

# Служебные элементы Qt, которые рисуют тень и размытие. Они намеренно
# шире своего владельца — тень уходит за его край, — и пользователь их не
# нажимает. Считать их заездом значило бы получить сбой на каждой странице
# с карточкой.
INTERNAL_ITEMS = ("QGfxSourceProxy", "QQuickShaderEffect")

# Насколько пустому экрану позволено разойтись с центром страницы. Он
# центрирует себя сам — но только пока умеет растянуться: выровненные по
# центру дети не дают колонке расти, и «центр» превращается в центр самой
# широкой строки у левого края. На экране это видно сразу, а ни одна
# проверка логики этого не заметит.
OFF_CENTER_SLACK = 8.0


def overlap(first: QObject, second: QObject) -> bool:
    """Пересекаются ли два элемента на экране."""
    left, top, width, height = rectangle(first)
    other_left, other_top, other_width, other_height = rectangle(second)
    return (left < other_left + other_width and other_left < left + width
            and top < other_top + other_height and other_top < top + height)


def inside(holder: QObject, item: QObject) -> bool:
    """Помещается ли элемент в границы своего хозяина."""
    if holder is None:
        return False
    left, top, width, height = rectangle(holder)
    other_left, other_top, other_width, other_height = rectangle(item)
    return (other_left >= left - OVERFLOW_SLACK
            and other_top >= top - OVERFLOW_SLACK
            and other_left + other_width <= left + width + OVERFLOW_SLACK
            and other_top + other_height <= top + height + OVERFLOW_SLACK)


def boxes(first: QObject, second: QObject) -> str:
    return f"{rectangle(first)} и {rectangle(second)}"


def sidebar_of(window: QObject) -> QObject | None:
    """Само боковое меню: кнопка не должна выходить за его край."""
    mark = window.findChild(QObject, "appMark")
    holder = mark.parentItem() if mark is not None else None
    while holder is not None and not holder.metaObject().className().startswith(
        "QQuickRectangle"
    ):
        holder = holder.parentItem()
    return holder


def visual_children(item: QObject):
    """Элементы страницы с геометрией — включая строки списков."""
    for child in walk(item):
        if child.property("height") is not None:
            yield child, 0


def measure(page: QObject) -> dict:
    """Что видно на странице: высота содержимого, левое поле и заезды вправо."""
    tallest = 0.0
    left = None
    collapsed: list[str] = []
    overflowing: list[str] = []
    off_center: list[str] = []
    limit = float(page.property("width") or 0)

    for child, _depth in visual_children(page):
        if child.property("visible") is not True:
            continue
        height = float(child.property("height") or 0)
        name = child.metaObject().className()

        if name.startswith("Card") and height == 0:
            collapsed.append(name)
        tallest = max(tallest, height)

        # Уехавшее вправо содержимое пользователь видит обрезанным: кнопка
        # есть, а нажать её нечем. RowLayout не переносит строки, и на узком
        # окне элементы с заданной шириной просто выходят за край.
        width = float(child.property("width") or 0)
        if limit > 0 and width > 0 and height > 0 and not name.startswith(INTERNAL_ITEMS):
            spot = child.mapToItem(page, 0, 0)
            right = spot.x() + width
            if right > limit + OVERFLOW_SLACK:
                # Координата по вертикали — чтобы найти виновника в разметке:
                # имён у элементов QML нет, а класс у половины одинаковый.
                overflowing.append(
                    f"{name} на {right - limit:.0f} точек (y={spot.y():.0f}, "
                    f"ширина {width:.0f})"
                )

        if name.startswith("EmptyState") and limit > 0 and width > 0:
            spot = child.mapToItem(page, 0, 0)
            middle = spot.x() + width / 2
            if abs(middle - limit / 2) > OFF_CENTER_SLACK:
                off_center.append(
                    f"центр {middle:.0f} вместо {limit / 2:.0f} (ширина {width:.0f})"
                )

        # Левое поле берём у шапки: она есть на каждой странице и всегда
        # прижата к левому краю содержимого.
        if name.startswith("PageHeader"):
            position = child.mapToItem(page, 0, 0)
            left = round(position.x())

    return {"height": tallest, "left": left, "collapsed": collapsed,
            "overflowing": overflowing, "off_center": off_center}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--width", type=int, default=1180)
    parser.add_argument("--height", type=int, default=800)
    parser.add_argument("--pack", default="", help="набор оформления для обхода")
    parser.add_argument("--startup-modals", action="store_true",
                        help="проверить только приоритет диалогов при первом запуске версии")
    arguments = parser.parse_args()

    report = Report("Страницы приложения")
    complaints = QmlComplaints()
    reads = {"history": 0, "archive": 0}
    read_pause = [None]
    saved_folder = [""]

    def before_window(controllers) -> None:
        statistics = controllers["statistics"]
        for name, owner in (("history", statistics._repository), ("archive", statistics._archive)):
            original = owner.snapshot

            def measured(*args, _name=name, _original=original, **kwargs):
                reads[_name] += 1
                pause = read_pause[0]
                if _name == "history" and pause is not None:
                    pause[0].set()
                    if not pause[1].wait(5):
                        raise TimeoutError("controlled dashboard read was not released")
                return _original(*args, **kwargs)

            owner.snapshot = measured

    def prepare(boot) -> None:
        from mediadl import __version__
        from mediadl.database.local_progress import LocalProgressRepository

        # This scenario controls ReleaseNotes explicitly below; its independent
        # startup test covers the automatic first launch presentation.
        if not arguments.startup_modals:
            boot.settings.general.release_notes_seen_version = __version__
        folder = boot.database.path.parent / "SavedFolder"
        folder.mkdir()
        LocalProgressRepository(boot.database).remember_folder(str(folder))
        saved_folder[0] = folder.as_uri()
        # Чужой набор оформления — это другие размеры, другие скругления и
        # другие начертания. Схлопнуться от них не должно ничего.
        if arguments.pack:
            boot.settings.general.theme_pack = arguments.pack
            report.note(f"набор оформления: {arguments.pack}")

        from mediadl.database.history_repository import HistoryRepository

        HistoryRepository(boot.database).add({
            "source_url": "https://example.invalid/check-statistics", "title": "Statistics fixture",
            "status": "completed", "file_size": 1024**3, "duration": 120, "media_type": "audio_only",
        })
        # Real observer -> existing archive worker -> real dashboard reader.
        # No player, polling loop or user profile is needed to seed evidence.
        from mediadl.services.statistics import get_archive
        from mediadl.watch.analytics import PlaybackObserver, PlaybackSample

        archive = get_archive()
        clock = [1000.0]
        observer = PlaybackObserver(level=lambda: 20, now=lambda: clock[0])
        for position in range(91):
            clock[0] += 1
            observer.observe(PlaybackSample("isolated-pages-fixture", 1, position, 100,
                                            int(clock[0] * 1000), True, False), room=True, content_id="c" * 64)
        clock[0] += 1
        observer.observe(PlaybackSample("isolated-pages-fixture", 1, 100, 100,
                                        int(clock[0] * 1000), True, True, ended=True), room=True, content_id="c" * 64)
        report.check("данные просмотра сохранены настоящим worker",
                     observer.flush() and archive is not None and archive.drain(5))
        report.check("продолжение просмотра сохранено типизированным событием",
                     archive is not None and archive.record_feature("local_resume", 1, event_id="c" * 32)
                     and archive.drain(5))

    stand = start_application(prepare=prepare, before_window=before_window)
    controllers, window = stand.controllers, stand.window

    engine = stand.engine
    window.setProperty("width", arguments.width)
    window.setProperty("height", arguments.height)

    loop = Loop()
    if arguments.startup_modals:
        report.section("Порядок модальных окон при обновлении")
        achievement_dialog = window.findChild(QObject, "achievementDialog")
        release_dialog = window.findChild(QObject, "releaseNotesDialog")
        available = achievement_dialog is not None and release_dialog is not None
        report.check("оба настоящих AppDialog созданы в Main", available)
        if available:
            startup_trace = []

            def startup_state(*_args):
                startup_trace.append({"release": release_dialog.property("visible"),
                                      "achievement": achievement_dialog.property("visible"),
                                      "releaseOpened": release_dialog.property("opened"),
                                      "achievementOpened": achievement_dialog.property("opened")})

            release_dialog.visibleChanged.connect(startup_state)
            achievement_dialog.visibleChanged.connect(startup_state)
            startup_state()
            release_shown = loop.wait_for(lambda: release_dialog.property("opened") is True, 5)
            loop.pump(.5)
            startup_state()
            report.check("заметка выпуска открывается раньше ожидающей награды",
                         release_shown and achievement_dialog.property("visible") is False
                         and not any(row["release"] and row["achievement"] for row in startup_trace),
                         json.dumps(startup_trace))
            report.check("ожидающая награда не читает dashboard при запуске",
                         reads == {"history": 0, "archive": 0})
            release_dialog.close()
            report.check("после заметки выпуска открывается сохранённая новая награда",
                         loop.wait_for(lambda: achievement_dialog.property("opened") is True
                                       and release_dialog.property("visible") is False, 5))
            achievement_dialog.close()
            release_dialog.visibleChanged.disconnect(startup_state)
            achievement_dialog.visibleChanged.disconnect(startup_state)
        return report.finish()
    loop.pump(1)

    report.section("Новые достижения вне страницы статистики")
    achievement = controllers.get("achievement")
    achievement_dialog = window.findChild(QObject, "achievementDialog")
    report.check("новое достижение использует отдельный модальный AppDialog",
                 achievement is not None and achievement_dialog is not None
                 and achievement_dialog.property("modal") is True)
    if achievement is not None and achievement_dialog is not None:
        from mediadl.services.statistics import get_archive

        def notice():
            value = achievement_dialog.property("notice")
            return value.toVariant() if hasattr(value, "toVariant") else value

        modal_trace = []

        def observe_modal():
            modal_trace.append({"pending": achievement.pending.get("id"),
                                "notice": notice().get("id"), "opened": achievement_dialog.property("opened"),
                                "visible": achievement_dialog.property("visible"),
                                "blockers": achievement._blockers, "canPresent": achievement.canPresent})

        achievement.changed.connect(observe_modal)

        first_shown = loop.wait_for(lambda: achievement_dialog.property("opened") is True
                                   and bool(achievement.pending), 5)
        report.check("новая награда открылась до создания страницы статистики",
                     first_shown and reads == {"history": 0, "archive": 0})
        if first_shown:
            current = dict(notice())
            fixture_archive = get_archive()
            report.check("новая награда во время открытого окна записана",
                         fixture_archive is not None
                         and fixture_archive.record_feature("cache_hit", 123, event_id="d" * 32)
                         and fixture_archive.drain(5))
            achievement.check()
            loop.wait_for(lambda: not achievement._scheduled and achievement._jobs.idle, 3)
            report.check("открытое окно не заменяет награду при следующем событии",
                         notice() == current and achievement.pending == current)
        expected_notices = {row["id"] for row in controllers["statistics"]._repository.pending_notifications()}
        fixture_archive = get_archive()
        if fixture_archive is not None:
            expected_notices.update(row["id"] for row in fixture_archive.pending_notifications())
        shown = []
        while len(shown) < min(40, len(expected_notices)):
            ready = loop.wait_for(lambda: achievement_dialog.property("opened") is True
                                 and notice().get("id", "") not in shown, 5)
            if not ready:
                break
            identity = notice().get("id", "")
            if not identity or identity in shown:
                break
            shown.append(identity)
            achievement_dialog.close()
            if not loop.wait_for(lambda identity=identity: achievement.pending.get("id") != identity, 5):
                break
        report.check("награды показываются последовательно и подтверждаются один раз",
                     bool(shown) and "download.first" in shown and "A53" in shown
                     and set(shown) == expected_notices
                     and not achievement.pending and len(shown) == len(set(shown))
                     and loop.wait_for(lambda: achievement_dialog.property("visible") is False, 3),
                     json.dumps({"shown": shown, "expected": sorted(expected_notices),
                                 "visibleModals": [{"name": item.objectName(), "type": item.metaObject().className(),
                                                    "registered": item.property("_achievementBlockingRegistered")}
                                                   for item in window.findChildren(QObject)
                                                   if item.property("modal") is True and item.property("visible") is True],
                                 "last": modal_trace[-12:]}, ensure_ascii=False))
        controller = controllers["app"]
        release_dialog = window.findChild(QObject, "releaseNotesDialog")
        controller.openReleaseNotes()
        blocker_open = release_dialog is not None and loop.wait_for(
            lambda: release_dialog.property("opened") is True, 3)
        fixture_archive = get_archive()
        added = bool(fixture_archive and fixture_archive.record_feature("reconnect_restore", 1, event_id="e" * 32)
                     and fixture_archive.drain(5))
        pending = added and loop.wait_for(lambda: bool(achievement.pending), 5)
        report.check("другой AppDialog удерживает новое достижение в очереди",
                     blocker_open and pending and not achievement.canPresent
                     and achievement_dialog.property("visible") is False)
        if release_dialog is not None:
            release_dialog.close()
        report.check("закрытие другого AppDialog показывает ожидающую награду",
                     loop.wait_for(lambda: achievement_dialog.property("opened") is True, 5))
        # This event earns one ordinary award, so its one close must drain it.
        if achievement_dialog.property("opened") is True:
            achievement_dialog.close()
            report.check("закрытое уведомление освобождает общий modal owner",
                         loop.wait_for(lambda: not achievement.pending
                                       and achievement_dialog.property("visible") is False
                                       and not achievement._scheduled and achievement._jobs.idle, 5))

    controller = controllers["app"]
    stack = window.findChild(QObject, "pageStack")
    if not report.check("список страниц найден", stack is not None):
        return report.finish()

    # Дети StackLayout в порядке объявления — это и есть страницы.
    screens = [child for child in stack.children()
               if child.metaObject().className().endswith(("Page", "_QML_0"))
               or "Page" in child.metaObject().className()]

    # Страница собирается при первом открытии. Восемь сразу стоили около
    # полутора секунд до появления окна — это видно только на живом
    # запуске, заглушка о времени сборки не знает ничего.
    # `item` есть только у ленивой обёртки: у страницы, собранной сразу,
    # такого свойства нет вовсе, и «собрано ноль» означало бы обратное —
    # что собраны все восемь.
    holders = [child for child in screens if child.property("item") is not None]
    lazy = [child for child in screens if child.metaObject().className().startswith("LazyPage")]
    report.check("на запуске собрана одна страница", len(holders) == 1 and len(lazy) == len(screens),
                 f"страниц по требованию {len(lazy)} из {len(screens)}, собрано {len(holders)}")

    report.section("Сборка страниц")
    measured: dict[str, dict] = {}

    for index, title in PAGES:
        before = len(complaints)
        controller.navigate(index)
        loop.pump(1)
        if title == "Плеер":
            player = controllers["player"]
            report.check("PlayerPage читает последнюю папку без автозапуска", loop.wait_for(
                lambda player=player: player.lastFolder == saved_folder[0], 5,
            ) and player.playlistCount == 0 and player._player is None)

        page = screens[index] if index < len(screens) else window
        fresh = complaints[before:]
        report.check(f"«{title}» без жалоб QML", not fresh,
                     "; ".join(fresh[:3]))

        numbers = measure(page)
        measured[title] = numbers
        report.check(f"«{title}» не схлопнулась",
                     numbers["height"] >= MIN_CONTENT_HEIGHT,
                     f"самое высокое {numbers['height']:.0f} точек")
        report.check(f"«{title}» помещается по ширине",
                     not numbers["overflowing"],
                     "; ".join(numbers["overflowing"][:3]))
        report.check(f"«{title}» без нулевых карточек", not numbers["collapsed"],
                     ", ".join(numbers["collapsed"]))
        report.check(f"«{title}»: пустой экран по центру",
                     not numbers["off_center"], "; ".join(numbers["off_center"]))

    # Exercise the owned-server action row, including the new statistics
    # action, with the real settings/model/QML at the compact release width.
    # Insert after startup, so no discovery request is scheduled for a fixture.
    from mediadl.config.settings import ServerEntry

    watch = controllers["watch"]
    watch._settings.watch.servers.append(ServerEntry(
        id="isolated-owned-server", name="Проверочный сервер", mine=True,
        url="wss://example.invalid", diagnostics_consent=True,
    ))
    watch.serversChanged.emit()
    controller.navigate(7)
    loop.pump(0.3)
    server_page = screens[7]
    server_cards = [child for child in walk(server_page) if child.objectName() == "serverCard"]
    server_numbers = measure(server_page)
    report.check("действия своего сервера помещаются на компактной странице",
                 len(server_cards) == 1 and not server_numbers["overflowing"]
                 and not server_numbers["collapsed"],
                 f"cards={len(server_cards)}, collapsed={server_numbers['collapsed']}; "
                 + "; ".join(server_numbers["overflowing"][:3]))
    report.check("статистика доступна в действиях своего сервера",
                 any(child.property("text") == "Статистика" and child.property("visible") is True
                     for child in walk(server_page)))
    watch._settings.watch.servers.clear()
    watch.serversChanged.emit()

    # Половина страницы настроек скрыта под «Показать расширенные», а
    # `measure` пропускает невидимое: без второго прохода эти строки не
    # обмеряются ни разу, и заезд вправо в них виден только пользователю.
    report.section("Настройки с расширенными строками")
    before = len(complaints)
    controllers["settings"].set("general.show_advanced_settings", True)
    controller.navigate(3)
    loop.pump(1)

    page = screens[3] if len(screens) > 3 else window
    fresh = complaints[before:]
    report.check("расширенные строки без жалоб QML", not fresh, "; ".join(fresh[:3]))

    numbers = measure(page)
    report.check("расширенные строки помещаются по ширине",
                 not numbers["overflowing"], "; ".join(numbers["overflowing"][:3]))
    report.check("расширенные строки без нулевых карточек",
                 not numbers["collapsed"], ", ".join(numbers["collapsed"]))
    report.note(f"с расширенными страница выросла до {numbers['height']:.0f} точек")

    report.section("Статистика и достижения")
    settings_page = page.property("item") or page
    before = len(complaints)
    settings_page.setProperty("settingsGroup", "statistics")
    statistics = controllers.get("statistics")
    ready = statistics is not None and loop.wait_for(
        lambda: not statistics.busy and len(statistics.snapshot.get("cards", [])) == 6, 10,
    )
    report.check("статистика прочитана настоящим контроллером", ready)
    panel = settings_page.findChild(QObject, "statisticsPanel")
    report.check("панель статистики видна", panel is not None and panel.property("visible") is True)
    loop.pump(0.2)
    numbers = measure(page)
    report.check("статистика без жалоб QML", not complaints[before:], "; ".join(complaints[before:][:3]))
    report.check("статистика помещается по ширине", not numbers["overflowing"],
                 "; ".join(numbers["overflowing"][:3]))
    report.check("статистика без нулевых карточек", not numbers["collapsed"],
                 ", ".join(numbers["collapsed"]))
    if ready:
        report.check("сохранённая загрузка попала в статистику",
                     statistics.snapshot.get("downloads") == 1
                     and statistics.snapshot.get("bytes") == 1024**3)
        storage = "".join(statistics.snapshot.get("storage", "").split())
        report.check("архив показывает порог 100000 без срока и размера",
                     "100000" in storage and "16МиБ" not in storage and "30дней" not in storage,
                     statistics.snapshot.get("storage", ""))
        report.check("достижения и последний год представлены",
                     len(statistics.snapshot.get("achievements", [])) >= 4
                     and len(statistics.snapshot.get("days", [])) == 365)
        report.check("просмотр и достижения прочитаны из SQLite",
                     statistics.snapshot["archive"]["playback"].get("watched") == 90
                     and statistics.snapshot["archive"]["playback"].get("completed") == 1
                     and len(statistics.snapshot.get("watchDays", [])) == 365
                     and sum(row["count"] for row in statistics.snapshot["watchDays"]) == 1.5)
        report.check("продолжения просмотра прочитаны из SQLite в карточку",
                     statistics.snapshot["archive"]["playback"].get("local_resumes") == 1
                     and any(card["title"] == "Продолжений просмотра" and card["value"] == "1"
                             for group in statistics.snapshot["groups"] for card in group["cards"]))
        personal = next(group for group in statistics.snapshot["groups"] if group["id"] == 1)
        content_cards = {card["title"]: card for card in personal["cards"]}
        report.check("устойчивое покрытие и уникальный финал прочитаны из SQLite",
                     statistics.snapshot["archive"]["content"]["covered"] == 90
                     and statistics.snapshot["archive"]["content"]["completions"] == 1
                     and content_cards["Уникальное покрытие"]["value"] == "01:30"
                     and content_cards["Разных досмотров"]["value"] == "1")
        report.check("54 награды сохраняют условия content-учёта, комнат и собственных серверов",
                     len(statistics.snapshot["achievements"]) == 54
                     and any(row["id"] == "A01" and row["earned"] for row in statistics.snapshot["achievements"])
                     and any(row["id"] == "A06" and not row["earned"] for row in statistics.snapshot["achievements"]))

        def visible_words():
            return {str(item.property("text")) for item in walk(panel, only_visible=True)
                    if item.property("text") is not None}

        old_theme = controllers["settings"].get("general.theme")
        for theme_name in ("light", "dark"):
            controllers["settings"].set("general.theme", theme_name)
            loop.wait_for(lambda: not statistics.busy, 3)
            before_toggle_reads = dict(reads)
            controllers["settings"].set("general.show_advanced_settings", False)
            basic = loop.wait_for(
                lambda: not statistics.busy and "Качество" not in visible_words()
                and not {"Средняя нагрузка CPU", "Средняя память"} & visible_words(), 2,
            )
            report.check(f"{theme_name}: основная статистика скрывает технические подробности",
                         basic and controllers["settings"].showAdvanced is False)
            report.check(f"{theme_name}: сворачивание подробностей не перечитывает БД",
                         reads == before_toggle_reads, f"{before_toggle_reads} -> {reads}")
            layout_ready = loop.wait_for(
                lambda: not measure(page)["overflowing"] and not measure(page)["collapsed"], 2,
            )
            numbers = measure(page)
            report.check(f"{theme_name}: основная статистика помещается на узком окне",
                         layout_ready and not numbers["overflowing"] and not numbers["collapsed"],
                         "; ".join(numbers["overflowing"][:3] + numbers["collapsed"][:3]))
            controllers["settings"].set("general.show_advanced_settings", True)
            panel.setProperty("selectedGroup", 6)
            report.check(f"{theme_name}: прежняя кнопка раскрывает технические подробности",
                         loop.wait_for(lambda: not statistics.busy
                                       and {"Качество", "Средняя нагрузка CPU", "Средняя память"}
                                       <= visible_words(), 2))
            report.check(f"{theme_name}: раскрытие подробностей не перечитывает БД",
                         reads == before_toggle_reads, f"{before_toggle_reads} -> {reads}")
            panel.setProperty("selectedGroup", 3)
            report.check(f"{theme_name}: качество доступно в расширенном представлении",
                         loop.wait_for(lambda: "Среднее рассогласование" in visible_words(), 2))
            before_toggle_reads = dict(reads)
            controllers["settings"].set("general.show_advanced_settings", False)
            report.check(f"{theme_name}: скрытие текущего качества выбирает основную группу",
                         loop.wait_for(lambda: panel.property("selectedGroup") == 6
                                       and "Качество" not in visible_words(), 2)
                         and reads == before_toggle_reads)
            controllers["settings"].set("general.show_advanced_settings", True)
        controllers["settings"].set("general.theme", old_theme)
        for index, title, expected_count in ((0, "Загрузки", 3), (1, "Просмотр", 25),
                                             (2, "Комнаты", 14), (3, "Качество", 8),
                                             (4, "Кеш и возврат", 6), (5, "Мои серверы", 4), (6, "Общее", 3)):
            panel.setProperty("selectedGroup", index)
            loop.pump(0.1)
            active = panel.property("activeCards")
            active = active.toVariant() if hasattr(active, "toVariant") else active
            numbers = measure(page)
            report.check(f"группа {title} показывает карточки без жалоб QML",
                         isinstance(active, list) and len(active) == expected_count
                         and not complaints[before:] and not numbers["overflowing"]
                         and not numbers["collapsed"], "; ".join(complaints[before:][:3]))

        from PySide6.QtGui import QAccessible

        def award_delegate(identity):
            for item in walk(panel):
                data = item.property("modelData")
                data = data.toVariant() if hasattr(data, "toVariant") else data
                if isinstance(data, dict) and data.get("id") == identity:
                    return item
            return None

        def award_texts(item):
            visible = []
            exposed = []
            for child in (item, *walk(item)):
                value = child.property("text")
                if value and child.property("visible") is not False:
                    visible.append(str(value))
                for name in ("tooltip", "name", "description"):
                    value = child.property(name)
                    if isinstance(value, str):
                        exposed.append(value)
                interface = QAccessible.queryAccessibleInterface(child)
                if interface is not None:
                    exposed.extend(interface.text(kind) for kind in (
                        QAccessible.Text.Name, QAccessible.Text.Description,
                        QAccessible.Text.Value, QAccessible.Text.Help,
                    ))
            return visible, " ".join(exposed + visible)

        for identity, group in (("secret.watch.encore", 1), ("secret.cache.return", 4)):
            panel.setProperty("selectedGroup", group)
            loop.pump(0.1)
            row = award_delegate(identity)
            report.check(f"{identity}: название скрытой награды представлено", row is not None)
            if row is not None:
                visible, exposed = award_texts(row)
                report.check(f"{identity}: условие скрыто в тексте и accessibility",
                             "Условие скрыто" in visible and "Секретное" in visible
                             and not any(token in exposed.lower() for token in (
                                 "%", "пятнадцать", "900", "используйте готовую копию", "восстановите видео",
                             )), exposed)
        from mediadl.services.statistics import get_archive

        archive = get_archive()
        special_recorded = archive is not None and archive.record_feature("cache_hit", 123, event_id="a" * 32)
        special_recorded = bool(special_recorded and archive.record_feature("sleep_recovery", 2, event_id="b" * 32)
                                and archive.drain(5))
        statistics.refresh()
        report.check("особая награда открывается подтверждёнными событиями", special_recorded and loop.wait_for(
            lambda: not statistics.busy and any(row.get("id") == "secret.cache.return" and row["earned"]
                                               for row in statistics.snapshot["achievements"]), 3,
        ))
        for level in ("INFO", "WARNING"):
            controllers["settings"].set("advanced.log_level", level)
            loop.pump(0.1)
            row = award_delegate("secret.cache.return")
            visible, exposed = award_texts(row) if row is not None else ([], "")
            report.check(f"{level}: открытая особая награда показывает своё условие",
                         "Особое достижение" in visible
                         and "Используйте готовую копию и восстановите видео после сна" in exposed)
            ordinary = award_delegate("A53")
            special_title = next((item for item in walk(row) if "Невидимая страховка" in str(item.property("text") or "")), None) if row else None
            ordinary_title = next((item for item in walk(ordinary)
                                   if item.property("text") == "Уже на месте"), None) if ordinary else None
            report.check(f"{level}: открытая скрытая награда ярче обычной",
                         special_title is not None and ordinary_title is not None
                         and str(special_title.property("text")).startswith("✦")
                         and special_title.property("color") != ordinary_title.property("color"))
        controllers["settings"].set("advanced.log_level", "INFO")
        panel.setProperty("selectedGroup", 0)
        from mediadl.database.history_repository import HistoryRepository

        history = HistoryRepository()
        history.delete_many([record.id for record in history.find_all()])
        statistics.refresh()
        report.check("очистка истории сохраняет достижения", loop.wait_for(
            lambda: not statistics.busy and statistics.snapshot.get("downloads") == 1
            and statistics.snapshot["achievements"][0]["earned"]
            and statistics.snapshot["achievements"][3]["earned"], 5,
        ) and history.count() == 0)
        for level, enabled in (("WARNING", False), ("DEBUG", True)):
            controllers["settings"].set("advanced.log_level", level)
            report.check(f"карточки учитывают {level}", loop.wait_for(
                lambda enabled=enabled: not statistics.busy
                and all(card["enabled"] is enabled for card in statistics.snapshot["cards"][3:]), 5,
            ))
        controllers["settings"].set("advanced.log_level", "INFO")

        # The timer is deliberately shortened only for the hidden gate. A
        # stopped timer must stay stopped even when its usual deadline passes.
        # Resource samples use a single Qt event loop, not a busy pump.
        process = psutil.Process()
        metrics = []
        from PySide6.QtGui import QWindow

        def idle_sample(state):
            before_reads = dict(reads)
            before_cpu = process.cpu_times()
            before_io = process.io_counters()
            before_rss = process.memory_info().rss
            started = time.monotonic()
            block(1.0)
            elapsed = time.monotonic() - started
            after_cpu = process.cpu_times()
            after_io = process.io_counters()
            metrics.append({
                "state": state, "seconds": elapsed,
                "cpu_percent_one_core": 100 * (after_cpu.user + after_cpu.system
                                                - before_cpu.user - before_cpu.system) / elapsed,
                "rss_bytes": process.memory_info().rss,
                "rss_delta_bytes": process.memory_info().rss - before_rss,
                "read_operations": after_io.read_count - before_io.read_count,
                "read_bytes": after_io.read_bytes - before_io.read_bytes,
                "dashboard_reads": {name: reads[name] - before_reads[name] for name in reads},
            })

        idle_sample("visible-statistics")
        # Keep a real dashboard job in flight while hiding its QML panel.
        # This proves the running busy indicator actually stops, rather than
        # merely finding no animation on an already idle screen.
        entered, release_read = threading.Event(), threading.Event()
        read_pause[0] = (entered, release_read)
        statistics.refresh()
        report.check("ожидающий snapshot действительно запустил чтение", loop.wait_for(entered.is_set, 3))
        loop.pump(0.1)
        running_before_hide = [child for child in walk(panel)
                               if "Animation" in child.metaObject().className()
                               and child.property("running") is True]
        report.check("видимая панель анимирует реальное ожидание", bool(running_before_hide))
        hidden_at = time.monotonic()
        window.setVisibility(QWindow.Visibility.Minimized)
        loop.pump(0.1)
        report.check("сворачивание останавливает уже запущенную анимацию",
                     all(child.property("running") is False for child in running_before_hide
                         if child.metaObject().className() != "QQuickColorAnimation"),
                     "; ".join(f"{child.metaObject().className()} duration={child.property('duration')} "
                               f"parent={child.parent().metaObject().className() if child.parent() else '-'}"
                               for child in running_before_hide if child.property("running") is True
                               and child.metaObject().className() != "QQuickColorAnimation"))
        # Existing AppButton color transitions have a bounded 120 ms tail.
        # They must finish within their own duration plus 50 ms; the new
        # statistics transitions and the infinite loader stop immediately.
        colors = [child for child in running_before_hide
                  if child.metaObject().className() == "QQuickColorAnimation"]
        color_deadline = max((int(child.property("duration")) for child in colors), default=0) / 1000 + 0.05
        block(max(0, color_deadline - (time.monotonic() - hidden_at)))
        report.check("конечные цвета кнопок завершаются в границе своей длительности",
                     all(child.property("running") is False for child in colors),
                     json.dumps([{"type": child.metaObject().className(),
                                  "duration": child.property("duration"),
                                  "running": child.property("running"),
                                  "target": child.property("target").objectName()
                                  if child.property("target") is not None else ""}
                                 for child in colors if child.property("running") is True]))
        release_read.set()
        read_pause[0] = None
        report.check("отменённое чтение физически завершилось", loop.wait_for(lambda: statistics._jobs.idle, 3))
        old_interval = statistics._timer.interval()
        statistics._timer.setInterval(50)
        original_watched = statistics.snapshot["archive"]["playback"]["watched"]
        from PySide6.QtCore import QTimer

        from mediadl.services.statistics import get_archive
        from mediadl.watch.analytics import PlaybackObserver, PlaybackSample

        archive = get_archive()
        background_batches, background_reports = [], []

        def accept_background(batch):
            admitted = archive is not None and archive.record_playback(batch)
            if admitted:
                background_batches.append(batch)
            return admitted

        background = PlaybackObserver(submit=accept_background, level=lambda: 20)
        media_started = time.monotonic()

        def background_report():
            now = time.monotonic()
            background.observe(PlaybackSample("isolated-background-fixture", 1, now - media_started,
                                               100, int(now * 1000), True, False))
            background.flush()
            background_reports.append(now)

        # A controlled source supplies accepted samples at the existing player
        # report rate. Flushing each report is a conservative writer load;
        # production normally flushes a cumulative batch every fifteen seconds.
        background_report()
        feed = QTimer()
        feed.setInterval(250)
        feed.timeout.connect(background_report)
        feed.start()
        for state, visibility in (("minimized", QWindow.Visibility.Minimized),
                                  ("hidden", QWindow.Visibility.Hidden)):
            window.setVisibility(visibility)
            loop.pump(0.1)
            before_reads = dict(reads)
            before_reports = len(background_reports)
            for advanced in (False, True, False, True):
                controllers["settings"].set("general.show_advanced_settings", advanced)
            for _ in range(3):
                statistics.refresh()
            idle_sample(state)
            metrics[-1]["playback_reports"] = len(background_reports) - before_reports
            report.check(f"{state}: наблюдения просмотра продолжаются во время замера",
                         metrics[-1]["playback_reports"] >= 3)
            report.check(f"{state}: нет чтения и фонового таймера статистики",
                         reads == before_reads and not statistics._timer.isActive()
                         and panel.property("presented") is False and not statistics.busy)
            running = [child.metaObject().className() for child in walk(panel)
                       if "Animation" in child.metaObject().className()
                       and child.property("running") is True]
            report.check(f"{state}: анимации панели остановлены", not running, ", ".join(running))

        feed.stop()
        report.check("фоновые пакеты сохранены тем же worker",
                     background.flush() and archive is not None and archive.drain(5)
                     and bool(background_batches))
        background_watched = background_batches[-1]["watched"] if background_batches else 0

        # Recording uses the existing archive worker while the screen is
        # hidden, and becomes visible only when the page is presented again.
        hidden_clock = [2000.0]
        observer = PlaybackObserver(level=lambda: 20, now=lambda: hidden_clock[0])
        for position in (0, 1):
            hidden_clock[0] += 1
            observer.observe(PlaybackSample("isolated-hidden-fixture", 1, position, 100,
                                            int(hidden_clock[0] * 1000), True, False))
        archive = get_archive()
        report.check("скрытая страница продолжает сохранять просмотр",
                     observer.flush() and archive is not None and archive.drain(5))
        statistics._timer.setInterval(old_interval)
        window.showNormal()
        window.requestActivate()
        report.check("возврат к странице читает накопленный скрытый просмотр", loop.wait_for(
            lambda: not statistics.busy and panel.property("presented") is True
            and abs(statistics.snapshot["archive"]["playback"]["watched"]
                    - original_watched - background_watched - 1) < 0.001, 5,
        ))
        print("STATISTICS_METRICS=" + json.dumps(metrics, separators=(",", ":")))
    settings_page.setProperty("settingsGroup", "general")
    loop.pump(0.1)
    if statistics is not None:
        statistics.refresh()
        report.check("скрытая статистика не начинает чтение", not statistics.busy)

    # Набор меняют на ходу, а не при запуске: пересчитывается всё сразу —
    # цвета, отступы, начертания, размеры полей. Окно при этом двигаться не
    # должно. Оно было привязано к отступу из набора, и смена оформления
    # схлопывала растянутое пользователем окно до стартового размера.
    report.section("Смена набора на ходу")
    theme = controllers["theme"]
    before_size = (window.property("width"), window.property("height"))
    for pack in [item["name"] for item in theme.property("packs")]:
        before = len(complaints)
        theme.setProperty("pack", pack)
        loop.pump(0.8)
        fresh = complaints[before:]
        report.check(f"«{pack}» встаёт без жалоб", not fresh, "; ".join(fresh[:3]))

        numbers = measure(screens[3] if len(screens) > 3 else window)
        report.check(f"«{pack}» ничего не схлопнул", not numbers["collapsed"],
                     ", ".join(numbers["collapsed"]))

    after_size = (window.property("width"), window.property("height"))
    report.check("окно осталось прежнего размера", before_size == after_size,
                 f"было {before_size[0]}×{before_size[1]}, "
                 f"стало {after_size[0]}×{after_size[1]}")

    # Кнопка «свернуть меню» и знак приложения живут в одной шапке. У
    # свёрнутого меню места рядом со знаком нет, и кнопка наезжала прямо
    # на него: разметка при этом верна, жалоб QML нет — видно только
    # глазами. Меряем оба состояния.
    report.section("Боковое меню")

    mark = window.findChild(QObject, "appMark")
    fold = window.findChild(QObject, "sidebarFold")
    if report.check("знак и кнопка сворачивания найдены",
                    mark is not None and fold is not None):
        for collapsed, name in ((False, "развёрнутое"), (True, "свёрнутое")):
            controllers["settings"].set("window.sidebar_collapsed", collapsed)
            # Кнопка едет с той же анимацией, что и ширина меню: меряем
            # после того, как движение кончилось.
            loop.pump(1)
            report.check(f"{name} меню: кнопка не наезжает на знак",
                         not overlap(mark, fold), boxes(mark, fold))
            report.check(f"{name} меню: кнопку видно целиком",
                         inside(sidebar_of(window), fold),
                         boxes(sidebar_of(window), fold))
        controllers["settings"].set("window.sidebar_collapsed", False)
        loop.pump(0.5)

    report.section("Одинаковые поля")
    lefts = {title: numbers["left"] for title, numbers in measured.items()
             if numbers["left"] is not None}
    for title, value in lefts.items():
        report.note(f"{title}: левое поле {value}")

    if lefts:
        report.check("левое поле одинаково у всех страниц",
                     len(set(lefts.values())) == 1,
                     f"разные значения: {sorted(set(lefts.values()))}")

    engine.deleteLater()
    return report.finish()


if __name__ == "__main__":
    sys.exit(main())
